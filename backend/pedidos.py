from fastapi import APIRouter, HTTPException, UploadFile, File, Depends
from pydantic import BaseModel
from typing import Optional, List
from database import get_conn
import database as _database
from fastapi.responses import FileResponse
import corte_ano
from auth_utils import get_current_user, eh_vendedor, vendedor_dono
from rotas.producao import _reverter_estoque_producao, _registrar_estorno, _efeito_mov
from vendedores import vincular_pedido, vincular_pedidos_sem_vendedor, separar_nomes, juntar_nomes
import httpx
import os, re, tempfile, datetime
from html.parser import HTMLParser

router = APIRouter()

def verificar_permissao(modulo: str, acao: str, current_user: dict) -> bool:
    if current_user.get("role") == "gestor":
        return True
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT permitido FROM usuario_permissoes WHERE usuario_id = ? AND modulo = ? AND acao = ?",
            (current_user["id"], modulo, acao)
        ).fetchone()
        return bool(row and row["permitido"])
    finally:
        conn.close()


def exigir_permissao(modulo: str, acao: str, current_user: dict):
    if not verificar_permissao(modulo, acao, current_user):
        raise HTTPException(403, "Você não tem permissão para esta ação. Fale com o Gestor (Controle de Acesso).")


def exigir_gestor(current_user: dict):
    if current_user.get("role") != "gestor":
        raise HTTPException(403, "Acesso restrito ao perfil de Gestor.")


# ─── FLUXO PÓS-PRODUÇÃO ──────────────────────────────────────────────────────
# produzido ──(vendedor)──> aguardando_nf ──(expedição: NF)──> enviado ──> entregue (futuro)
#           └─(vendedor)──> aguardando_retirada ──(expedição: NF)──> retirado
STATUS_LIBERADOS = ("aguardando_nf", "aguardando_retirada")
STATUS_CONCLUIDOS = ("enviado", "retirado", "entregue")
STATUS_POS_PRODUCAO = ("produzido",) + STATUS_LIBERADOS + STATUS_CONCLUIDOS
STATUS_VALIDOS_PEDIDO = ["aberto", "em_producao"] + list(STATUS_POS_PRODUCAO) + ["em_estoque"]
# em_estoque: pedido produzido para ficar no estoque do cliente (não vai para vendedor/Expedição)


def _nome_usuario(current_user: dict) -> str:
    return current_user.get("nome") or current_user.get("username") or "sistema"


def _marcar_usuario_hist(conn, pedido_id: int, current_user: dict):
    """Grava quem fez a última mudança de status (o gatilho do banco cria a linha)."""
    conn.execute("""UPDATE pedidos_status_hist SET usuario = ?
                    WHERE id = (SELECT MAX(id) FROM pedidos_status_hist WHERE pedido_id = ?)
                      AND usuario IS NULL""", (_nome_usuario(current_user), pedido_id))


def _revenda_pendente(conn, pedido_id: int) -> int:
    return conn.execute("""
        SELECT COUNT(*) FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
        LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
        WHERE i.pedido_id = ? AND ec.tipo = 'revenda'
          AND (i.status IS NULL OR i.status != 'entregue')
    """, (pedido_id,)).fetchone()[0]


# Item com embalagem definida: tem caixas lançadas à mão OU o produto tem no cadastro
# medidas + peso da caixa e unidades por caixa (ou o item já está em caixas).
SQL_ITEM_COM_EMBALAGEM = """(
    EXISTS (SELECT 1 FROM pedidos_volumes v WHERE v.pedido_item_id = i.id)
    OR EXISTS (SELECT 1 FROM pedidos_volume_itens vi WHERE vi.pedido_item_id = i.id)
    OR EXISTS (SELECT 1 FROM estoque_produtos ep2 WHERE ep2.id = i.produto_id
               AND COALESCE(ep2.embalagem_comprimento,0) > 0 AND COALESCE(ep2.embalagem_largura,0) > 0
               AND COALESCE(ep2.embalagem_altura,0) > 0 AND COALESCE(ep2.embalagem_peso,0) > 0
               AND (COALESCE(ep2.embalagem_qtd,0) > 0 OR LOWER(COALESCE(i.unidade,'')) LIKE 'cx%'
                    OR LOWER(COALESCE(i.unidade,'')) LIKE 'caixa%')))"""


def _sql_embalagem_pendente(alias_pedido: str = "p") -> str:
    return f"""(SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = {alias_pedido}.id
                AND NOT {SQL_ITEM_COM_EMBALAGEM})"""


def _sql_revenda_pendente(alias_pedido: str = "p") -> str:
    return f"""(SELECT COUNT(*) FROM pedidos_itens i
                LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
                LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
                WHERE i.pedido_id = {alias_pedido}.id AND ec.tipo = 'revenda'
                  AND (i.status IS NULL OR i.status != 'entregue'))"""


def _embalagem_pendente(conn, pedido_id: int) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = ? AND NOT {SQL_ITEM_COM_EMBALAGEM}",
                        (pedido_id,)).fetchone()[0]


def _vendedor_desde(conn) -> str:
    """Data de corte (AAAA-MM-DD) configurada pelo Gestor: pedidos lançados antes
    dela não aparecem no portal do vendedor nem no aviso 'sem vendedor'."""
    row = conn.execute("SELECT valor FROM configuracoes WHERE chave='vendedor_mostrar_desde'").fetchone()
    v = (row["valor"] if row else "") or ""
    v = v.strip()[:10]
    return v if len(v) == 10 else ""


# Cliente novo = este é o PRIMEIRO pedido do cliente no sistema (entregas do estoque do
# cliente não contam). O selo aparece só nesse pedido; do segundo em diante, não.
def _sql_cliente_novo(a: str = "p") -> str:
    return f"""(CASE WHEN COALESCE({a}.origem_estoque_cliente,0) = 0 AND NOT EXISTS (
        SELECT 1 FROM pedidos px WHERE px.cliente_id = {a}.cliente_id AND px.id != {a}.id
          AND COALESCE(px.origem_estoque_cliente,0) = 0
          AND (COALESCE(px.created_at,'') < COALESCE({a}.created_at,'')
               OR (COALESCE(px.created_at,'') = COALESCE({a}.created_at,'') AND px.id < {a}.id))
    ) THEN 1 ELSE 0 END)"""


SQL_VALOR_PEDIDO = """(
    COALESCE((SELECT SUM(COALESCE(it.quantidade,0) * COALESCE(it.valor_unitario,0) - COALESCE(it.desconto,0))
              FROM pedidos_itens it WHERE it.pedido_id = p.id), 0)
    + COALESCE(p.acrescimo,0) + COALESCE(p.frete,0) - COALESCE(p.desconto_global,0))"""


class ClienteIn(BaseModel):
    cnpj: Optional[str] = None
    razao_social: str
    nome_fantasia: Optional[str] = None
    ie: Optional[str] = None
    email: Optional[str] = None
    telefone: Optional[str] = None
    cep: Optional[str] = None
    logradouro: Optional[str] = None
    numero: Optional[str] = None
    complemento: Optional[str] = None
    bairro: Optional[str] = None
    cidade: Optional[str] = None
    uf: Optional[str] = None
    observacoes: Optional[str] = None
    # 1 = cliente com estoque programado (deixamos estoque). None = não mexer.
    estoque_programado: Optional[int] = None
    # Rede / grupo (ex.: "Calebito"). None = não mexer; "" = tirar da rede.
    rede: Optional[str] = None

class ItemPedidoIn(BaseModel):
    id: Optional[int] = None  # id do item já existente (edição): permite atualizar em vez de recriar
    produto_id: Optional[int] = None
    descricao: str
    quantidade: float
    unidade: Optional[str] = "unidade"
    valor_unitario: Optional[float] = 0.0
    desconto: Optional[float] = 0.0
    insumo_vinculado_id: Optional[int] = None  # ex.: palmilha escolhida para este item, quando a categoria do produto exige

class ParcelaPedidoIn(BaseModel):
    forma_pagamento: Optional[str] = ""
    vencimento: Optional[str] = ""
    valor: float

class PedidoIn(BaseModel):
    numero_pedido: Optional[str] = None
    cliente_id: int
    prazo_entrega: Optional[str] = ""
    vendedor: Optional[str] = None
    observacoes: Optional[str] = None
    itens: List[ItemPedidoIn] = []
    # None = "não enviado": na edição (PUT) o valor atual é preservado em vez de zerado
    acrescimo: Optional[float] = None
    frete: Optional[float] = None
    desconto_global: Optional[float] = None
    parcelas: Optional[List[ParcelaPedidoIn]] = None
    precisa_pintura: Optional[bool] = False
    arquivo_token: Optional[str] = None     # arquivo original analisado na importação
    arquivo_nome: Optional[str] = None
    # Informações para a produção (saem em destaque na ficha). None = não enviado (mantém)
    info_producao: Optional[str] = None
    # Criação (PDV): produzir para o estoque do cliente — ao terminar a produção, o pedido
    # fica guardado no estoque do cliente em vez de ir para a Expedição
    para_estoque_cliente: Optional[bool] = None


def _gravar_info_producao(cur, pedido_id: int, texto: Optional[str], current_user: dict):
    if texto is None:
        return
    texto = (texto or "").strip()[:2000] or None
    cur.execute("""UPDATE pedidos SET info_observacao=?, info_atualizado_por=?,
                   info_atualizado_em=datetime('now','localtime') WHERE id=?""",
                (texto, current_user.get("nome") or current_user.get("username"), pedido_id))

class StatusItemIn(BaseModel):
    status: str
    qtd_produzida: Optional[float] = None
    split_if_partial: Optional[bool] = False

class SepararRevendaIn(BaseModel):
    marcar: bool = True

class ProgramarSeparacaoIn(BaseModel):
    itens_ids: List[int]
    data_programada: str

class MarcarSeparadoIn(BaseModel):
    marcar: bool = True


# ─── IMPORTAÇÃO DE PEDIDO POR ARQUIVO ────────────────────────────────────────

def _br_to_float(valor: str) -> float:
    """Converte números no padrão brasileiro: 3000,000 -> 3000.0; 1.234,56 -> 1234.56."""
    if valor is None:
        return 0.0
    v = str(valor).strip().replace("R$", "").replace(" ", "")
    if not v:
        return 0.0
    if "," in v:
        v = v.replace(".", "").replace(",", ".")
    try:
        return float(v)
    except Exception:
        return 0.0

def _date_br_to_iso(valor: str) -> Optional[str]:
    if not valor:
        return None
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", valor)
    if not m:
        return None
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"

def _clean_line(txt: str) -> str:
    return re.sub(r"\s+", " ", (txt or "").strip())

def _extract_text_from_file(path: str, filename: str) -> str:
    ext = os.path.splitext(filename or path)[1].lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except Exception:
            raise HTTPException(500, "Para importar PDF, instale a dependência pypdf: pip install pypdf")
        try:
            reader = PdfReader(path)
            pages = [(page.extract_text() or "") for page in reader.pages]
            text = "\n".join(pages).strip()
            if text:
                return text
            raise HTTPException(400, "O PDF parece ser escaneado/imagem. Envie JPG/PNG ou instale OCR/Tesseract para leitura de imagem.")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, f"Não foi possível ler o PDF: {e}")
    if ext in [".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"]:
        try:
            from PIL import Image
            import pytesseract
        except Exception:
            raise HTTPException(500, "Para importar imagens, instale pillow e pytesseract. Também é necessário instalar o Tesseract OCR no Windows.")
        try:
            img = Image.open(path)
            try:
                try:
                    return pytesseract.image_to_string(img, lang="por+eng")
                except Exception:
                    return pytesseract.image_to_string(img)
            except Exception as ocr_err:
                err_msg = str(ocr_err)
                if "tesseract is not installed" in err_msg.lower() or "not found" in err_msg.lower() or "no such file" in err_msg.lower():
                    raise HTTPException(400, "O Tesseract OCR não está instalado no servidor de produção (online). Para corrigir, execute no terminal do servidor: 'sudo apt-get update && sudo apt-get install -y tesseract-ocr' (Linux/Ubuntu) ou instale o Tesseract OCR e configure o PATH (Windows).")
                raise HTTPException(400, f"Erro no processamento OCR da imagem: {ocr_err}")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, f"Não foi possível ler a imagem: {e}")
    if ext in [".txt", ".csv"]:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read()
    raise HTTPException(400, "Formato não suportado. Use PDF, JPG, PNG, WEBP, BMP, TIFF, TXT ou CSV.")

def _parse_pedido_text(texto: str) -> dict:
    text = texto or ""
    norm = re.sub(r"[ \t]+", " ", text)
    lines = [_clean_line(l) for l in text.splitlines() if _clean_line(l)]

    numero = None
    m = re.search(r"C[oó]digo\s+do\s+Pedido\s*[:\-]?\s*(\d+)", norm, re.I)
    if not m:
        m = re.search(r"\bPedido\s*[:#\-]?\s*(\d{3,})", norm, re.I)
    if m:
        numero = m.group(1)

    data_iso = None
    for pat in [r"Data\s+de\s+Vencimento\s*[:\-]?\s*(\d{2}/\d{2}/\d{4})", r"Data\s+de\s+Lan[çc]amento\s*[:\-]?\s*(\d{2}/\d{2}/\d{4})"]:
        m = re.search(pat, norm, re.I)
        if m:
            data_iso = _date_br_to_iso(m.group(1))
            break
    if not data_iso:
        data_iso = datetime.date.today().isoformat()

    cliente_nome = None
    for line in lines:
        m = re.search(r"Cliente\s*:\s*(.+)", line, re.I)
        if m:
            cliente_nome = re.split(r"\s{2,}| Documento\s*:| Telefone\s*:| Celular\s*:", m.group(1), flags=re.I)[0].strip(" -")
            break

    documento = None
    m = re.search(r"Documento\s*:\s*([\d\.\-/]+)", norm, re.I)
    if m:
        documento = m.group(1).strip()

    telefone = None
    m = re.search(r"Celular\s*:\s*([+\d\s()\-.]+)", norm, re.I)
    if not m:
        m = re.search(r"Telefone\s*:\s*([+\d\s()\-.]+)", norm, re.I)
    if m:
        telefone = m.group(1).strip()

    vendedor = None
    pat_vendedor = r"\b(?:Vendedor(?:\s*Respons[aá]vel)?|Representante|Vend\b\.?|Contato\s+Venda|Emitido\s+por|Emissor|Consultor|Atendente)\s*[:\-]?\s*([^\n]+)"
    m = re.search(pat_vendedor, text, re.I)
    if m:
        bruto = m.group(1)
        limpo = re.split(r"\s{2,}|Pessoa\s+para\s+Contato\s*:|Documento\s*:|Telefone\s*:|Celular\s*:", bruto, flags=re.I)[0]
        vendedor = _clean_line(limpo)

    endereco = cidade = bairro = uf = None
    for line in lines:
        m_end = re.search(r"Endere[cç]o\s*:\s*(.*?)(?:\s+Bairro\s*:|$)", line, re.I)
        if m_end: endereco = m_end.group(1).strip()
        m_bairro = re.search(r"Bairro\s*:\s*(.*?)(?:\s+Cidade\s*:|\s+Estado\s*:|$)", line, re.I)
        if m_bairro: bairro = m_bairro.group(1).strip()
        m_cidade = re.search(r"Cidade\s*:\s*(.*?)(?:\s+Estado\s*:|$)", line, re.I)
        if m_cidade: cidade = m_cidade.group(1).strip()
        m_uf = re.search(r"Estado\s*:\s*([A-Z]{2}|[A-Za-zÀ-ÿ ]+)", line, re.I)
        if m_uf: uf = m_uf.group(1).strip()

    obs = None
    m = re.search(r"Observa[çc][aã]o\s*:\s*(.*?)(?:Sub\s*Total|Acr[eé]scimo|Frete|Valor\s+Total|Quantidade\s+Itens|$)", text, re.I|re.S)
    if m:
        obs = _clean_line(m.group(1))[:1000]

    itens = []
    unidade_pat = r"(?:und|unid|un|kg|g|litro|lt|l|metro|mt|m|caixa|cx|pacote|pct|pc|pç|par|pares)"
    stop_words = re.compile(r"^(Parcela|Forma de Pagamento|SubTotal|Acr[eé]scimo|Frete|Desconto|Valor Total|Quantidade Itens|Peso dos Produtos|Observa[çc][aã]o)", re.I)
    for line in lines:
        if stop_words.search(line):
            continue
        # Padrão mais comum do pedido: código + descrição + unidade + quantidade + valores
        m = re.match(rf"^\s*\d+\s+(.+?)\s+({unidade_pat})\s+([\d\.]+,\d{{3}}|\d+,\d{{3}}|\d+[\.,]?\d*)\b", line, re.I)
        if m:
            desc = _clean_line(m.group(1))
            unidade = m.group(2).lower()
            qtd = _br_to_float(m.group(3))
            # Evita capturar linhas que não sejam produto
            if desc and qtd > 0 and len(desc) >= 3 and not re.search(r"Valor Unit[aá]rio|Produto Descri", desc, re.I):
                itens.append({"descricao": desc[:250], "quantidade": qtd, "unidade": unidade})

    # Remove duplicidades exatas causadas por OCR
    unicos = []
    vistos = set()
    for item in itens:
        key = (item["descricao"].upper(), item["quantidade"], item["unidade"])
        if key not in vistos:
            vistos.add(key)
            unicos.append(item)

    faltando = []
    if not numero: faltando.append("código do pedido")
    if not cliente_nome: faltando.append("cliente")
    if not unicos: faltando.append("itens/quantidades")
    return {
        "numero_pedido": numero,
        "prazo_entrega": data_iso,
        "cliente": {
            "razao_social": cliente_nome or "Cliente importado sem nome",
            "nome_fantasia": None,
            "cnpj": documento,
            "telefone": telefone,
            "logradouro": endereco,
            "bairro": bairro,
            "cidade": cidade,
            "uf": uf,
        },
        "vendedor": vendedor,
        "observacoes": obs,
        "itens": unicos,
        "faltando": faltando,
    }


# ─── IMPORTAÇÃO ESPECÍFICA: PEDIDO DO SAC COMMERCE / SOFTLINE ─────────────────
# Esse PDF coloca cada rótulo e cada valor em linhas separadas; por isso usa um
# leitor próprio. A detecção é automática (mesmo botão de importar do sistema).

_UNIDADES_SAC = {"und", "unid", "un", "kg", "g", "litro", "lt", "l", "metro", "mt",
                 "m", "caixa", "cx", "pacote", "pct", "pc", "pç", "pçs", "milheiro",
                 "mil", "cento", "ct", "rolo", "fardo", "fd", "par", "pares"}

def _is_pedido_sac(texto: str) -> bool:
    t = (texto or "")
    if "softlinesistemas" in t.lower():
        return True
    tem_cod = bool(re.search(r"C[oó]digo do\s*\n?\s*Pedido", t, re.I))
    tem_lanc = bool(re.search(r"Data de Lan[çc]amento", t, re.I))
    return tem_cod and tem_lanc

def _sac_is_int(s): return bool(re.fullmatch(r"\d+", s.strip()))
def _sac_is_unidade(s): return s.strip().lower() in _UNIDADES_SAC
def _sac_is_numero(s): return bool(re.fullmatch(r"[\d.]*\d+(?:,\d+)?", s.strip()))
def _sac_is_money(s):
    s = s.strip()
    return s.startswith("R$") or bool(re.fullmatch(r"R?\$?\s*[\d.]*\d+,\d{2}", s))

def _sac_valor_apos(linhas, label, ate=None):
    """Retorna o primeiro valor não vazio APÓS uma linha-rótulo (rótulo e valor em linhas separadas)."""
    pat = re.compile(label, re.I)
    limite = len(linhas) if ate is None else ate
    for i in range(limite):
        if pat.search(linhas[i]):
            resto = re.sub(rf".*?{label}\s*:?\s*", "", linhas[i], flags=re.I).strip()
            if resto and not resto.endswith(":"):
                return resto
            for j in range(i + 1, min(i + 4, limite)):
                cand = linhas[j].strip()
                if cand and not cand.endswith(":") and not re.fullmatch(r"[A-Za-zÀ-ÿ ]+:", cand):
                    return cand
    return None

# Prazo de entrega padrão para pedidos importados do SAC: data do pedido + N dias
PRAZO_ENTREGA_PADRAO_DIAS = 15

def _sac_valores_item(qtd, valores):
    """Interpreta as colunas de valor da linha de item do PDF SAC:
    [Valor Unitário, Desconto, Valor Total]. Só devolve o que for coerente
    (qtd x unitário - desconto = total, com tolerância de centavos); se a conta
    não fechar, não inventa preço — o item segue o comportamento anterior."""
    if len(valores) < 3:
        return {}
    unit, desc, total = valores[0], valores[1], valores[2]
    if abs(qtd * unit - desc - total) <= 0.02:
        return {"valor_unitario": unit, "desconto": desc}
    if abs(qtd * unit - total) <= 0.02:
        return {"valor_unitario": unit, "desconto": 0.0}
    return {}


def _parse_pedido_sac(texto: str) -> dict:
    linhas = [l.strip() for l in (texto or "").splitlines()]
    linhas = [l for l in linhas if l != ""]
    full = "\n".join(linhas)

    idx_obs = next((i for i, l in enumerate(linhas) if re.match(r"Observa[çc][ãa]o\s*:", l, re.I)), len(linhas))

    numero = None
    m = re.search(r"C[oó]digo do\s+Pedido\s*:?\s*(\d+)", full, re.I)
    if not m:
        m = re.search(r"Pedido\s*\n?\s*:?\s*\n?\s*(\d{3,})", full, re.I)
    if m:
        numero = m.group(1)

    _lanc_iso = _date_br_to_iso(_sac_valor_apos(linhas, r"Data de Lan[çc]amento") or "")
    _base = datetime.date.fromisoformat(_lanc_iso) if _lanc_iso else datetime.date.today()
    data_iso = (_base + datetime.timedelta(days=PRAZO_ENTREGA_PADRAO_DIAS)).isoformat()

    cliente = _sac_valor_apos(linhas, r"Cliente", ate=idx_obs)

    documento = None
    d = _sac_valor_apos(linhas, r"Documento", ate=idx_obs)
    if d:
        md = re.search(r"[\d.\-/]{11,}", d)
        if md:
            documento = md.group(0)

    telefone = _sac_valor_apos(linhas, r"Celular", ate=idx_obs) or _sac_valor_apos(linhas, r"Telefone", ate=idx_obs)
    if telefone and telefone.lower().startswith("celular"):
        telefone = None

    endereco = _sac_valor_apos(linhas, r"Endere[çc]o", ate=idx_obs)
    bairro = _sac_valor_apos(linhas, r"Bairro", ate=idx_obs)
    cidade = _sac_valor_apos(linhas, r"Cidade", ate=idx_obs)
    uf = _sac_valor_apos(linhas, r"Estado", ate=idx_obs)
    if uf:
        mu = re.search(r"\b([A-Z]{2})\b", uf)
        uf = mu.group(1) if mu else uf

    email = None
    me = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", full)
    if me:
        email = me.group(0)
    cep = None
    mc = re.search(r"\b(\d{5})-?(\d{3})\b", full)
    if mc:
        cep = mc.group(1) + mc.group(2)

    vendedor = _sac_valor_apos(linhas, r"Vendedor")
    if vendedor and vendedor.lower().startswith("pessoa"):
        vendedor = None

    obs = None
    if idx_obs < len(linhas):
        partes = []
        primeira = re.sub(r".*?Observa[çc][ãa]o\s*:?\s*", "", linhas[idx_obs], flags=re.I).strip()
        if primeira:
            partes.append(primeira)
        for j in range(idx_obs + 1, min(idx_obs + 4, len(linhas))):
            if re.match(r"(Pessoa para Contato|Vendedor|SubTotal|Produto|Quantidade Itens)", linhas[j], re.I):
                break
            partes.append(linhas[j])
        obs = " ".join(partes).strip()[:1000] or None

    # ── ITENS (tabela com cada célula em uma linha) ──
    itens = []
    inicio = None
    for i, l in enumerate(linhas):
        if l.strip().lower() == "produto":
            janela = " ".join(linhas[i:i + 8]).lower()
            if "descri" in janela and "quantidade" in janela:
                for k in range(i + 1, min(i + 9, len(linhas))):
                    if linhas[k].strip().lower() == "valor total":
                        inicio = k + 1
                        break
                if inicio is None:
                    inicio = i + 7
                break
    if inicio is not None:
        # O bloco "Parcelas" pode vir ANTES ou DEPOIS da tabela de itens, conforme o
        # layout do PDF. O fim da região é o primeiro "Parcelas" (ou o rodapé do
        # Softline) que aparece DEPOIS do início da tabela — antes pegava o primeiro
        # "Parcelas" do documento e, quando ele vinha antes dos itens, a região ficava vazia.
        fim = next((i for i in range(inicio, len(linhas))
                    if linhas[i].strip().lower() == "parcelas"
                    or linhas[i].strip().lower().startswith("desenvolvido por")), len(linhas))
        regiao = linhas[inicio:fim]
        i = 0
        while i < len(regiao):
            if _sac_is_int(regiao[i]):
                codigo_sac = regiao[i].strip()   # 1ª coluna "Produto" = código do produto no SAC
                desc_parts = []
                j = i + 1
                while j < len(regiao) and not _sac_is_unidade(regiao[j]):
                    if _sac_is_int(regiao[j]) or _sac_is_money(regiao[j]):
                        break
                    desc_parts.append(regiao[j])
                    j += 1
                if j < len(regiao) and _sac_is_unidade(regiao[j]):
                    unidade = regiao[j].lower()
                    qtd_raw = regiao[j + 1] if j + 1 < len(regiao) else ""
                    if _sac_is_numero(qtd_raw):
                        desc = " ".join(desc_parts).strip()
                        i = j + 2
                        valores = []
                        while i < len(regiao) and _sac_is_money(regiao[i]):
                            valores.append(_br_to_float(regiao[i].replace("R$", "")))
                            i += 1
                        if desc:
                            item = {"descricao": desc[:250], "quantidade": _br_to_float(qtd_raw), "unidade": unidade,
                                    "codigo": codigo_sac}
                            item.update(_sac_valores_item(item["quantidade"], valores))
                            itens.append(item)
                        continue
            i += 1

    faltando = []
    if not numero:
        faltando.append("código do pedido")
    if not cliente:
        faltando.append("cliente")
    if not itens:
        faltando.append("itens/quantidades")
    return {
        "numero_pedido": numero,
        "prazo_entrega": data_iso,
        "cliente": {
            "razao_social": cliente or "Cliente importado sem nome",
            "nome_fantasia": None,
            "cnpj": documento,
            "email": email,
            "telefone": telefone,
            "cep": cep,
            "logradouro": endereco,
            "numero": None,
            "complemento": None,
            "bairro": bairro,
            "cidade": cidade,
            "uf": uf,
        },
        "vendedor": vendedor,
        "observacoes": obs,
        "itens": itens,
        "faltando": faltando,
    }


import re as _re

def _auto_vincular_itens(conn):
    """Tenta vincular automaticamente itens de pedido ao estoque por similaridade de nome."""
    itens = conn.execute("""
        SELECT pi.id, pi.descricao FROM pedidos_itens pi WHERE pi.produto_id IS NULL
    """).fetchall()
    if not itens:
        return

    produtos = conn.execute("SELECT id, nome, marca FROM estoque_produtos WHERE ativo=1").fetchall()

    def extrair_numero(s):
        nums = _re.findall(r'\d+', s)
        return set(nums)

    def normalizar(s):
        return _re.sub(r'[^A-Z0-9]', ' ', s.upper()).split()

    for item in itens:
        desc_palavras = normalizar(item['descricao'])
        desc_nums = extrair_numero(item['descricao'])
        melhor_id = None
        melhor_score = 0

        for p in produtos:
            prod_str = (p['nome'] or '') + ' ' + (p['marca'] or '')
            prod_palavras = normalizar(prod_str)
            prod_nums = extrair_numero(prod_str)

            # Score de palavras comuns
            inter = set(desc_palavras) & set(prod_palavras)
            score = len(inter) / max(len(set(desc_palavras)), 1)

            # Bonus se os números coincidem (tamanhos)
            if desc_nums and prod_nums and desc_nums & prod_nums:
                score += 0.4
            elif desc_nums and prod_nums and not (desc_nums & prod_nums):
                score -= 0.3  # Penalizar se números diferentes (tamanhos diferentes)

            if score > melhor_score and score >= 0.6:
                melhor_score = score
                melhor_id = p['id']

        if melhor_id:
            p_info = conn.execute("SELECT preco FROM estoque_produtos WHERE id = ?", (melhor_id,)).fetchone()
            p_price = p_info["preco"] if p_info else 0.0
            conn.execute("""
                UPDATE pedidos_itens 
                SET produto_id = ?, 
                    valor_unitario = CASE WHEN valor_unitario = 0.0 THEN ? ELSE valor_unitario END 
                WHERE id = ?
            """, (melhor_id, p_price, item['id']))

def _alertas_estoque_para_pedidos(cur, pedido_ids):
    """Para os produtos dos pedidos informados, compara o saldo com a demanda
    total de todos os pedidos abertos. Retorna a lista dos que vão faltar."""
    ids = [pid for pid in (pedido_ids or []) if pid]
    if not ids:
        return []
    placeholders = ",".join("?" * len(ids))
    prod_ids = [r["produto_id"] for r in cur.execute(
        f"""SELECT DISTINCT produto_id FROM pedidos_itens
            WHERE pedido_id IN ({placeholders}) AND produto_id IS NOT NULL""", ids).fetchall()]
    alertas = []
    for prod_id in prod_ids:
        prod = cur.execute("""
            SELECT ep.nome, ep.unidade, ec.tipo as categoria_tipo,
                   COALESCE(es.quantidade, 0) as saldo
            FROM estoque_produtos ep
            LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
            LEFT JOIN estoque_saldo es ON es.produto_id = ep.id
            WHERE ep.id = ?""", (prod_id,)).fetchone()
        if not prod:
            continue
        dem = cur.execute("""
            SELECT COALESCE(SUM(pi.quantidade - pi.qtd_produzida), 0) as total
            FROM pedidos_itens pi JOIN pedidos ped ON pi.pedido_id = ped.id
            WHERE pi.produto_id = ? AND ped.status != 'entregue'
              AND pi.quantidade > pi.qtd_produzida""", (prod_id,)).fetchone()
        total_demanda = dem["total"] or 0
        saldo = prod["saldo"] or 0
        if total_demanda > 0 and saldo < total_demanda:
            alertas.append({
                "produto": prod["nome"],
                "unidade": prod["unidade"] or "",
                "categoria_tipo": prod["categoria_tipo"] or "producao",
                "saldo": saldo,
                "demanda": total_demanda,
                "falta": total_demanda - saldo,
            })
    return alertas

_SUFIXOS_JURIDICOS = {"LTDA", "LTDA.", "EIRELI", "EPP", "ME", "MEI", "SA", "S/A",
                      "S.A", "S.A.", "CIA", "CIA.", "EI", "INC", "EIRL"}

def _abreviar_razao(razao: str) -> str:
    """Gera um nome curto a partir da razão social (sem sufixos jurídicos)."""
    if not razao:
        return ""
    tokens = re.split(r"\s+", razao.strip())
    out = []
    for t in tokens:
        tu = t.upper().strip(".,-/")
        if tu in _SUFIXOS_JURIDICOS:
            continue
        if t.strip() in ("-", "&", "/") and not out:
            continue
        out.append(t)
    s = " ".join(out).strip(" -,/&")
    if not s:
        s = razao.strip()
    return s[:60].rstrip()

async def _preparar_cliente_para_cadastro(c: dict) -> dict:
    """Para um cliente NOVO: busca os dados oficiais na Receita pelo CNPJ
    (como o botão 'buscar') e preenche o nome fantasia com a razão social
    abreviada quando a Receita/arquivo não trouxer fantasia."""
    final = dict(c or {})
    doc_limpo = ''.join(filter(str.isdigit, final.get("cnpj") or ""))
    if len(doc_limpo) == 14:
        receita = await _buscar_cnpj_dados(doc_limpo)
        if receita:
            # E-mail e telefone NÃO são sobrescritos: na Receita costumam ser do
            # escritório de contabilidade. Mantém-se sempre o que veio do pedido.
            for campo in ("razao_social", "nome_fantasia", "cep",
                          "logradouro", "numero", "complemento", "bairro", "cidade", "uf"):
                if receita.get(campo):
                    final[campo] = receita.get(campo)
    if not (final.get("razao_social") or "").strip():
        final["razao_social"] = "Cliente importado sem nome"
    if not (final.get("nome_fantasia") or "").strip():
        final["nome_fantasia"] = _abreviar_razao(final.get("razao_social") or "")
    final["cnpj"] = doc_limpo or final.get("cnpj")
    return final


async def _resolver_cliente_id(parsed: dict, cur) -> int:
    """Encontra (por CNPJ/razão social) ou cria o cliente do pedido. Reutilizado na importação em lote."""
    doc = parsed["cliente"].get("cnpj")
    doc_limpo = ''.join(filter(str.isdigit, doc)) if doc else ''
    cliente = None
    if doc_limpo:
        cliente = cur.execute("SELECT id FROM pedidos_clientes WHERE cnpj=? AND ativo=1", (doc_limpo,)).fetchone()
    if not cliente and parsed["cliente"].get("razao_social"):
        cliente = cur.execute(
            "SELECT id FROM pedidos_clientes WHERE UPPER(razao_social)=UPPER(?) AND ativo=1",
            (parsed["cliente"]["razao_social"],)).fetchone()
    if cliente:
        return cliente["id"]
    c = await _preparar_cliente_para_cadastro(parsed["cliente"])
    cur.execute("""INSERT INTO pedidos_clientes
        (cnpj, razao_social, nome_fantasia, email, telefone, cep, logradouro, numero, complemento, bairro, cidade, uf, observacoes)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (c.get("cnpj"), c.get("razao_social"), c.get("nome_fantasia"),
         c.get("email"), c.get("telefone"), c.get("cep"), c.get("logradouro"), c.get("numero"), c.get("complemento"),
         c.get("bairro"), c.get("cidade"), c.get("uf"), "Cadastrado automaticamente pela importação de pedido"))
    return cur.lastrowid


class _TabelaClientesHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.linhas = []
        self._linha = None
        self._cel = None
    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._linha = []
        elif tag == "td" and self._linha is not None:
            self._cel = []
    def handle_endtag(self, tag):
        if tag == "td" and self._cel is not None:
            self._linha.append("".join(self._cel).strip())
            self._cel = None
        elif tag == "tr" and self._linha is not None:
            self.linhas.append(self._linha)
            self._linha = None
    def handle_data(self, data):
        if self._cel is not None:
            self._cel.append(data)


def _cli_val(linha, idx, col):
    i = idx.get(col)
    if i is None or i >= len(linha):
        return None
    v = (linha[i] or "").strip()
    return v or None


def _col_idx(ref):
    letras = "".join(ch for ch in ref if ch.isalpha())
    n = 0
    for ch in letras:
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1 if n > 0 else 0


def _ler_xlsx(raw):
    import zipfile, io as _io
    from xml.etree import ElementTree as ET
    NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    z = zipfile.ZipFile(_io.BytesIO(raw))
    nomes = z.namelist()
    shared = []
    if "xl/sharedStrings.xml" in nomes:
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root:
            shared.append("".join((t.text or "") for t in si.iter(NS + "t")))
    sheets = sorted(n for n in nomes if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
    if not sheets:
        return []
    root = ET.fromstring(z.read(sheets[0]))
    linhas = []
    for row in root.iter(NS + "row"):
        celulas = {}
        maxi = -1
        pos = 0
        for c in row.findall(NS + "c"):
            ref = c.get("r") or ""
            ci = _col_idx(ref) if ref else pos
            pos = ci + 1
            t = c.get("t")
            v = c.find(NS + "v")
            val = ""
            if t == "s" and v is not None and v.text is not None:
                try:
                    val = shared[int(v.text)]
                except Exception:
                    val = ""
            elif t == "inlineStr":
                is_ = c.find(NS + "is")
                if is_ is not None:
                    val = "".join((tt.text or "") for tt in is_.iter(NS + "t"))
            elif v is not None:
                val = v.text or ""
            celulas[ci] = (val or "").strip()
            if ci > maxi:
                maxi = ci
        linha = [celulas.get(i, "") for i in range(maxi + 1)]
        if any(linha):
            linhas.append(linha)
    return linhas


def _ler_csv(texto):
    import csv, io as _io
    amostra = texto[:3000]
    delim = ";" if amostra.count(";") > amostra.count(",") else ","
    linhas = []
    for row in csv.reader(_io.StringIO(texto), delimiter=delim):
        if any((x or "").strip() for x in row):
            linhas.append([(x or "").strip() for x in row])
    return linhas


def _extrair_linhas(raw):
    if raw[:2] == bytes([0x50, 0x4B]):
        return _ler_xlsx(raw)
    if raw[:4] == bytes([0xD0, 0xCF, 0x11, 0xE0]):
        raise HTTPException(400, "Este arquivo e um Excel binario (.xls). Salve como .xlsx ou .csv (ou use o arquivo original exportado do sistema) e tente novamente.")
    try:
        texto = raw.decode("ISO-8859-1")
    except Exception:
        texto = raw.decode("utf-8", errors="replace")
    if "<td" in texto.lower():
        parser = _TabelaClientesHTML()
        parser.feed(texto)
        return [l for l in parser.linhas if l]
    if ("," in texto) or (";" in texto):
        return _ler_csv(texto)
    raise HTTPException(400, "Formato nao reconhecido. Envie o .xls exportado do sistema, ou um arquivo .xlsx/.csv.")


@router.post("/importar-clientes")
async def importar_clientes(file: UploadFile = File(...)):
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "Arquivo vazio")
    linhas = _extrair_linhas(raw)
    if len(linhas) < 2:
        raise HTTPException(400, "Nenhum cliente encontrado no arquivo (so cabecalho ou vazio).")
    cabecalho = linhas[0]
    idx = {nome: i for i, nome in enumerate(cabecalho)}
    if "Nome" not in idx:
        raise HTTPException(400, "Coluna 'Nome' nao encontrada. Verifique o arquivo exportado.")

    clientes = []
    for linha in linhas[1:]:
        nome = _cli_val(linha, idx, "Nome")
        if not nome:
            continue
        doc_raw = _cli_val(linha, idx, "Documento")
        doc = re.sub("[^0-9]", "", doc_raw) if doc_raw else None
        doc = doc or None
        tel = _cli_val(linha, idx, "Celular") or _cli_val(linha, idx, "Telefone")
        codigo = _cli_val(linha, idx, "Codigo")
        contato = _cli_val(linha, idx, "Contato")
        obs = ["Importado da planilha" + ((" (cod. origem %s)" % codigo) if codigo else "")]
        if contato:
            obs.append("Contato: %s" % contato)
        clientes.append({
            "cnpj": doc,
            "razao_social": nome,
            "nome_fantasia": _cli_val(linha, idx, "Fantasia"),
            "ie": _cli_val(linha, idx, "InscricaoEstadual"),
            "email": _cli_val(linha, idx, "Email"),
            "telefone": tel,
            "cep": _cli_val(linha, idx, "Cep"),
            "logradouro": _cli_val(linha, idx, "Endereco"),
            "numero": _cli_val(linha, idx, "Numero"),
            "complemento": _cli_val(linha, idx, "Complemento"),
            "bairro": _cli_val(linha, idx, "Bairro"),
            "cidade": _cli_val(linha, idx, "NomeCidade"),
            "uf": _cli_val(linha, idx, "Estado"),
            "observacoes": " - ".join(obs),
        })

    conn = get_conn()
    cur = conn.cursor()
    docs = set(r[0] for r in cur.execute("SELECT cnpj FROM pedidos_clientes WHERE cnpj IS NOT NULL AND cnpj <> ''").fetchall())
    nomes = set((r[0] or "").strip().upper() for r in cur.execute("SELECT razao_social FROM pedidos_clientes").fetchall())
    novos = []
    ja_existentes = 0
    dup_arquivo = 0
    vd = set()
    vn = set()
    for c in clientes:
        doc = c["cnpj"]
        nk = c["razao_social"].strip().upper()
        if doc and doc in docs:
            ja_existentes += 1
            continue
        if (not doc) and nk in nomes:
            ja_existentes += 1
            continue
        if doc and doc in vd:
            dup_arquivo += 1
            continue
        if (not doc) and nk in vn:
            dup_arquivo += 1
            continue
        if doc:
            vd.add(doc)
        else:
            vn.add(nk)
        novos.append(c)

    if novos:
        cur.executemany(
            "INSERT INTO pedidos_clientes (cnpj, razao_social, nome_fantasia, ie, email, telefone, cep, logradouro, numero, complemento, bairro, cidade, uf, observacoes, ativo) "
            "VALUES (:cnpj, :razao_social, :nome_fantasia, :ie, :email, :telefone, :cep, :logradouro, :numero, :complemento, :bairro, :cidade, :uf, :observacoes, 1)",
            novos
        )
        conn.commit()
    amostra = [{"razao_social": c["razao_social"], "cnpj": c["cnpj"], "cidade": c["cidade"], "uf": c["uf"]} for c in novos[:5]]
    conn.close()
    return {"lidos": len(clientes), "inseridos": len(novos), "ja_existentes": ja_existentes, "duplicados_arquivo": dup_arquivo, "amostra": amostra}


async def criar_pedido_de_arquivo(conn, caminho: str, nome: str, current_user: dict,
                                  resolver_item=None, parsed: Optional[dict] = None) -> dict:
    """Cria cliente + pedido + itens a partir de um PDF (mesma regra da importação em lote).
    resolver_item(item) -> produto_id | None | "pular": usado pelos Pedidos SAC para já ligar
    cada item ao produto certo do estoque (de-para) e deixar de fora os terceirizados. Não faz commit."""
    cur = conn.cursor()
    if parsed is None:
        texto = _extract_text_from_file(caminho, nome)
        parsed = _parse_pedido_sac(texto) if _is_pedido_sac(texto) else _parse_pedido_text(texto)
    numero = parsed.get("numero_pedido")
    if not numero:
        return {"status": "erro", "motivo": "Número do pedido não encontrado", "faltando": parsed.get("faltando", [])}
    existe = cur.execute("SELECT id FROM pedidos WHERE numero_pedido=?", (str(numero),)).fetchone()
    if existe:
        return {"status": "duplicado", "numero_pedido": numero, "pedido_id": existe["id"]}

    cliente_id = await _resolver_cliente_id(parsed, cur)
    cur.execute("""INSERT INTO pedidos
        (numero_pedido, cliente_id, prazo_entrega, vendedor, observacoes, status)
        VALUES (?,?,?,?,?,'aberto')""",
        (str(numero), cliente_id, parsed.get("prazo_entrega") or datetime.date.today().isoformat(),
         parsed.get("vendedor"), parsed.get("observacoes")))
    pedido_id = cur.lastrowid
    uid_vend = vincular_pedido(conn, pedido_id)
    vendedor_outro = None
    if current_user.get("role") == "comercial":
        if not uid_vend:
            # Vendedor importando: pedido sem vendedor reconhecido fica com quem importou
            cur.execute("UPDATE pedidos SET vendedor_usuario_id=? WHERE id=?", (current_user["id"], pedido_id))
        elif uid_vend != current_user["id"]:
            vendedor_outro = parsed.get("vendedor")
    qtd_itens = 0
    for it in parsed.get("itens", []):
        prod = resolver_item(it) if resolver_item else None
        if prod == "pular":
            continue
        descricao = it["descricao"]
        if isinstance(prod, tuple):          # (produto_id, nome limpo do estoque)
            prod, nome_limpo = prod
            descricao = nome_limpo or descricao
        cur.execute("""INSERT INTO pedidos_itens
            (pedido_id, produto_id, descricao, quantidade, unidade, valor_unitario, desconto, qtd_produzida, status)
            VALUES (?,?,?,?,?,?,?,0,'aberto')""",
            (pedido_id, prod, descricao, it["quantidade"], it.get("unidade") or "unidade",
             it.get("valor_unitario") or 0, it.get("desconto") or 0))
        qtd_itens += 1
    try:
        _vincular_original(conn, pedido_id, caminho, nome, eh_token=False)
    except Exception:
        pass
    return {"status": "criado", "numero_pedido": numero, "pedido_id": pedido_id,
            "cliente": parsed["cliente"].get("razao_social"), "vendedor_outro": vendedor_outro,
            "qtd_itens": qtd_itens, "faltando": parsed.get("faltando", [])}


@router.post("/importar-arquivos-lote")
async def importar_pedidos_lote(files: List[UploadFile] = File(...), current_user: dict = Depends(get_current_user)):
    """Importa vários PDFs de pedido de uma vez: cria cliente+pedido+itens, pula duplicados (por número) e devolve um resumo."""
    if not files:
        raise HTTPException(400, "Selecione ao menos um arquivo")
    resultados = []
    criados = duplicados = erros = 0
    criados_ids = []
    alertas = []
    conn = get_conn()
    try:
        cur = conn.cursor()
        for file in files:
            nome = file.filename or "arquivo"
            tmp_path = None
            try:
                suffix = os.path.splitext(nome)[1].lower()
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(await file.read())
                    tmp_path = tmp.name
                r = await criar_pedido_de_arquivo(conn, tmp_path, nome, current_user)
                r["arquivo"] = nome
                if r["status"] == "erro":
                    erros += 1
                    resultados.append(r)
                    continue
                if r["status"] == "duplicado":
                    duplicados += 1
                    resultados.append(r)
                    continue
                conn.commit()
                criados += 1
                criados_ids.append(r["pedido_id"])
                resultados.append(r)
            except Exception as e:
                conn.rollback()
                erros += 1
                resultados.append({"arquivo": nome, "status": "erro", "motivo": str(e)})
            finally:
                if tmp_path:
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass
        try:
            _auto_vincular_itens(conn)
            conn.commit()
        except Exception:
            conn.rollback()
        try:
            alertas = _alertas_estoque_para_pedidos(cur, criados_ids)
        except Exception:
            alertas = []
    finally:
        conn.close()
    return {
        "resumo": {"total": len(files), "criados": criados, "duplicados": duplicados, "erros": erros},
        "resultados": resultados,
        "alertas_estoque": alertas,
    }


@router.post("/importar-arquivo")
async def importar_pedido_arquivo(file: UploadFile = File(...)):
    return await _processar_arquivo_pedido(file)

# ─── ARQUIVO ORIGINAL DO PEDIDO IMPORTADO ────────────────────────────────────
# O PDF/planilha importado fica guardado em banco/pedidos_originais. O botão "PDF" abre o original
# (cópia perfeita do sistema de vendas); só pedidos sem original usam o PDF montado pelo sistema.
def _pasta_originais() -> str:
    pasta = os.path.join(os.path.dirname(os.path.abspath(_database.DB_PATH)), "pedidos_originais")
    os.makedirs(pasta, exist_ok=True)
    return pasta


def _guardar_original_tmp(caminho: str, nome: str) -> str:
    """Copia o arquivo analisado para a pasta com um nome provisório (token). Ao criar o pedido,
    o token vira o arquivo definitivo. Provisórios com mais de 2 dias são apagados."""
    import uuid, shutil, time
    pasta = _pasta_originais()
    agora = time.time()
    for n in os.listdir(pasta):
        if n.startswith("tmp_"):
            try:
                if agora - os.path.getmtime(os.path.join(pasta, n)) > 2 * 86400:
                    os.remove(os.path.join(pasta, n))
            except OSError:
                pass
    ext = (os.path.splitext(nome or "")[1] or ".pdf").lower()[:8]
    token = f"tmp_{uuid.uuid4().hex}{ext}"
    shutil.copyfile(caminho, os.path.join(pasta, token))
    return token


def _vincular_original(conn, pedido_id: int, origem: str, nome: str, eh_token: bool = True):
    """Grava o original no pedido. origem = token provisório (eh_token) ou caminho de um arquivo."""
    import shutil
    pasta = _pasta_originais()
    if eh_token:
        origem = os.path.basename(origem or "")
        if not origem.startswith("tmp_"):
            return False
        origem = os.path.join(pasta, origem)
    if not origem or not os.path.exists(origem):
        return False
    ext = (os.path.splitext(origem)[1] or ".pdf").lower()[:8]
    final = f"pedido_{pedido_id}_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}{ext}"
    antigo = conn.execute("SELECT arquivo_original FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if eh_token:
        shutil.move(origem, os.path.join(pasta, final))
    else:
        shutil.copyfile(origem, os.path.join(pasta, final))
    conn.execute("UPDATE pedidos SET arquivo_original=?, arquivo_original_nome=? WHERE id=?",
                 (final, (nome or final)[:200], pedido_id))
    if antigo and antigo["arquivo_original"] and antigo["arquivo_original"] != final:
        try:
            os.remove(os.path.join(pasta, os.path.basename(antigo["arquivo_original"])))
        except OSError:
            pass
    return True


async def _processar_arquivo_pedido(file: UploadFile):
    """Lógica de importação reutilizável — analisa o arquivo e retorna os dados para revisão."""
    if not file.filename:
        raise HTTPException(400, "Selecione um arquivo")
    suffix = os.path.splitext(file.filename)[1].lower()
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(await file.read())
        tmp_path = tmp.name
    try:
        try:
            texto = _extract_text_from_file(tmp_path, file.filename)
            if _is_pedido_sac(texto):
                parsed = _parse_pedido_sac(texto)
            else:
                parsed = _parse_pedido_text(texto)
        except Exception as e:
            print(f"[IMPORT_ERROR] Ocorreu um erro no processamento do arquivo: {e}")
            import traceback
            traceback.print_exc()
            raise HTTPException(400, f"Não foi possível ler o arquivo: {str(e)}")

        doc = parsed["cliente"].get("cnpj")
        doc_limpo = ''.join(filter(str.isdigit, doc)) if doc else ''
        cliente = None
        
        conn = get_conn()
        try:
            cur = conn.cursor()
            
            if doc_limpo:
                cliente = cur.execute("SELECT id FROM pedidos_clientes WHERE cnpj=? AND ativo=1", (doc_limpo,)).fetchone()
            if not cliente and parsed["cliente"].get("razao_social"):
                cliente = cur.execute("SELECT id FROM pedidos_clientes WHERE UPPER(razao_social)=UPPER(?) AND ativo=1", (parsed["cliente"]["razao_social"],)).fetchone()

            if cliente:
                cliente_id = cliente["id"]
            else:
                c = await _preparar_cliente_para_cadastro(parsed["cliente"])
                cur.execute("""INSERT INTO pedidos_clientes
                    (cnpj, razao_social, nome_fantasia, email, telefone, cep, logradouro, numero, complemento, bairro, cidade, uf, observacoes)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (c.get("cnpj"), c.get("razao_social"), c.get("nome_fantasia"), c.get("email"), c.get("telefone"), c.get("cep"), c.get("logradouro"), c.get("numero"), c.get("complemento"), c.get("bairro"), c.get("cidade"), c.get("uf"), "Cadastrado automaticamente pela importação de pedido"))
                cliente_id = cur.lastrowid
                conn.commit()
        finally:
            conn.close()
        
        try:
            token = _guardar_original_tmp(tmp_path, file.filename)
        except Exception:
            token = None
        return {
            "cliente_id": cliente_id,
            "dados_extraidos": parsed,
            "arquivo_token": token,
            "arquivo_nome": file.filename,
        }
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass

async def _buscar_cnpj_dados(cnpj: str) -> Optional[dict]:
    cnpj_limpo = ''.join(filter(str.isdigit, cnpj))
    if len(cnpj_limpo) != 14:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"https://receitaws.com.br/v1/cnpj/{cnpj_limpo}")
            data = r.json()
            if data.get("status") == "ERROR":
                return None
            return {
                "cnpj": cnpj_limpo,
                "razao_social": data.get("nome", ""),
                "nome_fantasia": data.get("fantasia", ""),
                "email": data.get("email", ""),
                "telefone": data.get("telefone", ""),
                "cep": data.get("cep", "").replace(".", "").replace("-", "").replace(" ", ""),
                "logradouro": data.get("logradouro", ""),
                "numero": data.get("numero", ""),
                "complemento": data.get("complemento", ""),
                "bairro": data.get("bairro", ""),
                "cidade": data.get("municipio", ""),
                "uf": data.get("uf", ""),
            }
    except Exception:
        return None

@router.get("/busca-cnpj/{cnpj}")
async def buscar_cnpj(cnpj: str):
    dados = await _buscar_cnpj_dados(cnpj)
    if not dados:
        raise HTTPException(404, "CNPJ não encontrado ou inválido")
    return dados

@router.get("/busca-cep/{cep}")
async def buscar_cep(cep: str):
    cep_limpo = ''.join(filter(str.isdigit, cep))
    if len(cep_limpo) != 8:
        raise HTTPException(400, "CEP inválido")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"https://viacep.com.br/ws/{cep_limpo}/json/")
            data = r.json()
            if data.get("erro"):
                raise HTTPException(404, "CEP não encontrado")
            return {
                "cep": cep_limpo,
                "logradouro": data.get("logradouro", ""),
                "bairro": data.get("bairro", ""),
                "cidade": data.get("localidade", ""),
                "uf": data.get("uf", ""),
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"Erro ao buscar CEP: {str(e)}")

# ─── CLIENTES ─────────────────────────────────────────────────────────────────

@router.get("/clientes")
def listar_clientes(busca: Optional[str] = None):
    conn = get_conn()
    query = """
        SELECT c.*,
               COUNT(p.id) as total_pedidos,
               MAX(p.created_at) as ultimo_pedido
        FROM pedidos_clientes c
        LEFT JOIN pedidos p ON p.cliente_id = c.id
        WHERE c.ativo = 1
    """
    params = []
    if busca:
        query += " AND (c.razao_social LIKE ? OR c.nome_fantasia LIKE ? OR c.cnpj LIKE ?)"
        params += [f"%{busca}%", f"%{busca}%", f"%{busca}%"]
    query += " GROUP BY c.id ORDER BY c.razao_social"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@router.get("/clientes/{id}")
def buscar_cliente(id: int):
    conn = get_conn()
    row = conn.execute("SELECT * FROM pedidos_clientes WHERE id=?", (id,)).fetchone()
    conn.close()
    if not row:
        raise HTTPException(404, "Cliente não encontrado")
    return dict(row)

@router.post("/clientes")
def criar_cliente(c: ClienteIn):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""INSERT INTO pedidos_clientes
        (cnpj, razao_social, nome_fantasia, ie, email, telefone,
         cep, logradouro, numero, complemento, bairro, cidade, uf, observacoes, estoque_programado)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (c.cnpj, c.razao_social, c.nome_fantasia, c.ie, c.email, c.telefone,
         c.cep, c.logradouro, c.numero, c.complemento, c.bairro, c.cidade, c.uf, c.observacoes,
         1 if c.estoque_programado else 0))
    id = cur.lastrowid
    if c.rede:
        conn.execute("UPDATE pedidos_clientes SET rede=? WHERE id=?", (_rede_nome(c.rede), id))
    conn.commit()
    conn.close()
    return {"id": id, "mensagem": "Cliente cadastrado"}

@router.put("/clientes/{id}")
def atualizar_cliente(id: int, c: ClienteIn):
    conn = get_conn()
    conn.execute("""UPDATE pedidos_clientes SET
        cnpj=?, razao_social=?, nome_fantasia=?, ie=?, email=?, telefone=?,
        cep=?, logradouro=?, numero=?, complemento=?, bairro=?, cidade=?, uf=?, observacoes=?
        WHERE id=?""",
        (c.cnpj, c.razao_social, c.nome_fantasia, c.ie, c.email, c.telefone,
         c.cep, c.logradouro, c.numero, c.complemento, c.bairro, c.cidade, c.uf, c.observacoes, id))
    if c.estoque_programado is not None:
        conn.execute("UPDATE pedidos_clientes SET estoque_programado=? WHERE id=?", (1 if c.estoque_programado else 0, id))
    if c.rede is not None:
        conn.execute("UPDATE pedidos_clientes SET rede=? WHERE id=?", (_rede_nome(c.rede), id))
    conn.commit()
    conn.close()
    return {"mensagem": "Cliente atualizado"}

@router.delete("/clientes/{id}")
def deletar_cliente(id: int):
    conn = get_conn()
    conn.execute("UPDATE pedidos_clientes SET ativo=0 WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"mensagem": "Cliente desativado"}

# ─── PEDIDOS ──────────────────────────────────────────────────────────────────

def _sql_marca_divergente(a: str) -> str:
    """Quantos produtos a Produção lançou para o pedido que NÃO estão nele (ex.: lançou
    ALTACOPO e o pedido é TOTALPLAST). Só enquanto o pedido está na produção: é o
    momento de confirmar a troca de marca, senão o estoque baixa da marca errada."""
    return f"""(CASE WHEN COALESCE({a}.status,'aberto') IN ('aberto','em_producao','produzido') THEN (
        SELECT COUNT(DISTINCT COALESCE(pdi.produto_estoque_id, pd.produto_estoque_id))
        FROM producao_diaria pd
        LEFT JOIN producao_diaria_itens pdi ON pdi.producao_diaria_id = pd.id
        WHERE pd.pedido_numero = {a}.numero_pedido
          AND COALESCE(pdi.produto_estoque_id, pd.produto_estoque_id) IS NOT NULL
          AND COALESCE(pdi.produto_estoque_id, pd.produto_estoque_id) NOT IN (
              SELECT pi2.produto_id FROM pedidos_itens pi2 WHERE pi2.pedido_id = {a}.id AND pi2.produto_id IS NOT NULL)
    ) ELSE 0 END)"""


def _produzido_por_produto(cur, numero_pedido):
    """Soma o que foi lançado na Produção para este pedido (pelo número), por produto."""
    rows = cur.execute("""
        SELECT COALESCE(pdi.produto_estoque_id, p.produto_estoque_id) AS produto_id,
               SUM(CASE WHEN pdi.id IS NULL THEN p.producao ELSE pdi.quantidade END) AS qtd
        FROM producao_diaria p
        LEFT JOIN producao_diaria_itens pdi ON pdi.producao_diaria_id = p.id
        WHERE p.pedido_numero = ?
        GROUP BY COALESCE(pdi.produto_estoque_id, p.produto_estoque_id)
    """, (str(numero_pedido),)).fetchall()
    return {r["produto_id"]: (r["qtd"] or 0) for r in rows if r["produto_id"]}


def _sincronizar_progresso_itens(cur, pedido_id):
    """Acerta o 'produzido' de cada item (qtd_produzida) pelo HISTÓRICO de produção.
    O progresso era um contador separado: excluir/editar um lançamento ou avançar o
    item na Fila não mexia nele (ou punha o total), e o pedido ficava como produzido
    sem ter sido. Só mexe em pedidos que ainda não saíram da produção.
    Retorna a lista do que mudou."""
    ped = cur.execute("SELECT numero_pedido, status FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if not ped or (ped["status"] or "aberto") not in ("aberto", "em_producao", "produzido"):
        return []
    feito = _produzido_por_produto(cur, ped["numero_pedido"])
    # o que saiu do estoque do cliente para este pedido (venda SAC / entrega) conta como já produzido
    try:
        for r in cur.execute("""SELECT produto_id, -SUM(quantidade) AS q FROM estoque_cliente_mov
                                WHERE pedido_id = ? AND quantidade < 0 AND produto_id IS NOT NULL
                                GROUP BY produto_id""", (pedido_id,)).fetchall():
            feito[r["produto_id"]] = feito.get(r["produto_id"], 0) + float(r["q"] or 0)
    except Exception:
        pass
    itens = cur.execute("""
        SELECT i.id, i.produto_id, i.descricao, i.quantidade, i.qtd_produzida, i.status
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON ep.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id
        WHERE i.pedido_id = ? AND (ec.tipo IS NULL OR ec.tipo != 'revenda')
        ORDER BY i.id
    """, (pedido_id,)).fetchall()
    mudou = []
    for it in itens:
        if not it["produto_id"]:
            continue
        qtd = it["quantidade"] or 0
        disponivel = feito.get(it["produto_id"], 0)
        novo_q = min(disponivel, qtd)
        feito[it["produto_id"]] = disponivel - novo_q   # mesmo produto em 2 linhas: distribui na ordem
        antigo_q = it["qtd_produzida"] or 0
        st = it["status"] or "aberto"
        if novo_q >= qtd and qtd > 0:
            novo_st = "produzido"
        elif novo_q <= 0:
            novo_st = "aberto"
        elif st == "produzido" and antigo_q < qtd:
            novo_st = "produzido"     # marcado como concluído de propósito com menos (ex.: faltou copo)
        else:
            novo_st = "em_producao"
        if st == "entregue":
            novo_st = "entregue"
        if novo_q != antigo_q or novo_st != st:
            cur.execute("UPDATE pedidos_itens SET qtd_produzida=?, status=? WHERE id=?", (novo_q, novo_st, it["id"]))
            mudou.append({"item_id": it["id"], "descricao": it["descricao"], "de": antigo_q, "para": novo_q,
                          "status_de": st, "status_para": novo_st})
    if mudou:
        _recalc_status_pedido(cur, pedido_id)
    return mudou


def sincronizar_progresso_por_numero(cur, numero_pedido):
    """Usado pela Produção depois de editar/excluir um lançamento."""
    if not numero_pedido:
        return
    for r in cur.execute("SELECT id FROM pedidos WHERE numero_pedido=?", (str(numero_pedido),)).fetchall():
        _sincronizar_progresso_itens(cur, r["id"])


def _item_eh_revenda(cur, produto_id):
    """Item de revenda (tampa etc.) não é produzido: é separado do estoque."""
    if not produto_id:
        return False
    r = cur.execute("""SELECT ec.tipo FROM estoque_produtos ep
                       LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id WHERE ep.id=?""", (produto_id,)).fetchone()
    return bool(r and r["tipo"] == "revenda")


def _recalc_status_pedido(cur, pedido_id):
    """Recalcula o status do pedido a partir do progresso real dos itens (qtd_produzida)."""
    # Obter status atual para preservar 'enviado' se for o caso
    pedido = cur.execute("SELECT * FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    current_status = pedido["status"] if pedido else "aberto"
    para_estoque = bool(pedido and "para_estoque_cliente" in pedido.keys() and pedido["para_estoque_cliente"])

    counts = cur.execute("""
        SELECT COUNT(*) as total,
               COUNT(CASE WHEN status='entregue' THEN 1 END) as entregues,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') THEN 1 END) as total_prod,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') AND (status IN ('produzido','entregue') OR (qtd_produzida >= quantidade AND quantidade > 0)) THEN 1 END) as produzidos,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') AND (qtd_produzida > 0 OR status IN ('em_producao','produzido','entregue')) THEN 1 END) as iniciados
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
        LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
        WHERE i.pedido_id=?
    """, (pedido_id,)).fetchone()
    total = counts["total"] or 0
    entregues = counts["entregues"] or 0
    total_prod = counts["total_prod"] or 0
    produzidos = counts["produzidos"] or 0
    iniciados = counts["iniciados"] or 0

    if total == 0:
        novo = 'aberto'
    elif entregues == total and total_prod > 0:
        # Todos os itens 'entregue' (fluxo antigo). Pedido SÓ de revenda não entra aqui: no item de
        # revenda, 'entregue' quer dizer SEPARADO — o pedido segue para o vendedor (Produzido).
        novo = 'entregue'
    elif current_status == 'entregue':
        novo = 'entregue'
    elif current_status == 'enviado':
        novo = 'enviado'
    elif current_status in ('aguardando_nf', 'aguardando_retirada', 'retirado'):
        novo = current_status
    elif total_prod == 0:
        novo = 'produzido'
    elif produzidos == total_prod:
        novo = 'produzido'
    elif iniciados > 0:
        novo = 'em_producao'
    else:
        novo = 'aberto'
    # Pedido para o estoque do cliente: terminou a produção → entra no estoque do cliente
    if para_estoque and novo in ('produzido', 'entregue') and current_status not in STATUS_LIBERADOS + STATUS_CONCLUIDOS:
        novo = 'em_estoque'
    cur.execute("UPDATE pedidos SET status=? WHERE id=?", (novo, pedido_id))
    if novo == 'em_estoque' and current_status != 'em_estoque':
        _entrada_estoque_cliente(cur, pedido_id)
    elif current_status == 'em_estoque' and novo != 'em_estoque':
        cur.execute("DELETE FROM estoque_cliente_mov WHERE pedido_id=? AND tipo='entrada'", (pedido_id,))
    _checar_bloqueio_revenda(cur, pedido_id, novo)
    return novo


def _entrada_estoque_cliente(cur, pedido_id):
    """Lança no estoque do cliente o que foi produzido no pedido (itens de produção; revenda fica de fora)."""
    ped = cur.execute("SELECT cliente_id, numero_pedido, COALESCE(para_estoque_cliente,0) AS pec FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if not ped:
        return
    # para_estoque_cliente = 2: guardado à mão pelo Gestor/Estoque — entra o pedido inteiro (revenda também)
    manual = ped["pec"] == 2
    cur.execute("DELETE FROM estoque_cliente_mov WHERE pedido_id=? AND tipo='entrada'", (pedido_id,))
    itens = cur.execute("""
        SELECT i.id, i.produto_id, i.descricao, i.quantidade, i.qtd_produzida, i.valor_unitario
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON ep.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id
        WHERE i.pedido_id = ? AND (? = 1 OR ec.tipo IS NULL OR ec.tipo != 'revenda')
    """, (pedido_id, 1 if manual else 0)).fetchall()
    for it in itens:
        qtd = float(it["qtd_produzida"] or 0) or float(it["quantidade"] or 0)
        if qtd <= 0:
            continue
        cur.execute("""INSERT INTO estoque_cliente_mov
                       (cliente_id, produto_id, descricao, tipo, quantidade, valor_unitario, pedido_id, pedido_item_id, usuario, observacao)
                       VALUES (?, ?, ?, 'entrada', ?, ?, ?, ?, ?, ?)""",
                    (ped["cliente_id"], it["produto_id"], _desc_estoque(it["descricao"]), qtd,
                     it["valor_unitario"] or 0, pedido_id, it["id"], "Manual" if manual else "Produção",
                     f"{'Guardado' if manual else 'Produzido'} no pedido {ped['numero_pedido']}"))


def _desc_estoque(d) -> str:
    return re.sub(r"\s+", " ", str(d or "").strip()).upper() or "(SEM DESCRIÇÃO)"


def _checar_bloqueio_revenda(cur, pedido_id, status):
    """Pedido produzido com revenda ainda por separar ou com item sem embalagem
    informada fica 'Aguardando separação/embalagem' (o vendedor vê, mas não consegue
    informar o frete). Quando tudo estiver ok, o pedido é liberado: registra no
    histórico (vira novidade para o vendedor) e a contagem de dias recomeça."""
    try:
        ped = cur.execute("SELECT COALESCE(revenda_bloqueado,0) AS bloq FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    except Exception:
        return  # banco ainda sem a coluna (migração não rodou)
    if not ped:
        return
    pend = (_revenda_pendente(cur, pedido_id) + _embalagem_pendente(cur, pedido_id)) if status == 'produzido' else 0
    if status == 'produzido' and pend > 0:
        if not ped["bloq"]:
            cur.execute("UPDATE pedidos SET revenda_bloqueado=1 WHERE id=?", (pedido_id,))
    elif ped["bloq"]:
        cur.execute("UPDATE pedidos SET revenda_bloqueado=0 WHERE id=?", (pedido_id,))
        if status == 'produzido':
            cur.execute("""INSERT INTO pedidos_status_hist (pedido_id, status_anterior, status, usuario)
                           VALUES (?, 'aguardando_separacao', 'produzido', 'Separação/embalagem')""", (pedido_id,))
            cur.execute("UPDATE pedidos SET status_desde=datetime('now','localtime') WHERE id=?", (pedido_id,))


@router.get("/")
def listar_pedidos(status: Optional[str] = None, cliente_id: Optional[int] = None,
                   current_user: dict = Depends(get_current_user)):
    # Vendedor (perfil Comercial) só enxerga os pedidos vinculados a ele
    so_do_vendedor = current_user.get("role") == "comercial"
    conn = get_conn()
    _ca = corte_ano.config(conn)
    query = """
        SELECT p.*,
               """ + corte_ano.sql_flag(conn, "p", _ca) + """ as proximo_ano,
               """ + corte_ano.sql_data_pedido(conn, "p") + """ as data_pedido_ref,
               c.razao_social as cliente_nome,
               c.nome_fantasia,
               COUNT(i.id) as total_itens,
               COUNT(CASE WHEN i.status = 'entregue' THEN 1 END) as itens_entregues,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') AND (i.status IN ('produzido','entregue')
                           OR (i.qtd_produzida >= i.quantidade AND i.quantidade > 0)) THEN 1 END) as itens_produzidos,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') AND (i.qtd_produzida > 0
                           OR i.status IN ('em_producao','produzido','entregue')) THEN 1 END) as itens_iniciados,
               COUNT(CASE WHEN (ec.tipo IS NULL OR ec.tipo != 'revenda') THEN 1 END) as total_itens_prod,
               COUNT(CASE WHEN ec.tipo = 'revenda' THEN 1 END) as itens_revenda,
               COUNT(CASE WHEN ec.tipo = 'revenda' AND (i.status IS NULL OR i.status != 'entregue') THEN 1 END) as revenda_pendentes,
               GROUP_CONCAT(DISTINCT pr.marca) as marcas,
               julianday(p.prazo_entrega) - julianday('now') as dias_restantes,
               uv.nome as vendedor_usuario_nome,
               """ + _sql_cliente_novo('p') + """ as cliente_novo,
               CASE WHEN p.status = 'produzido' THEN """ + _sql_embalagem_pendente('p') + """ ELSE 0 END as embalagem_pendentes,
               """ + _sql_marca_divergente('p') + """ as marca_divergente
        FROM pedidos p
        JOIN pedidos_clientes c ON p.cliente_id = c.id
        LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
        LEFT JOIN pedidos_itens i ON i.pedido_id = p.id
        LEFT JOIN estoque_produtos pr ON pr.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON pr.categoria_id = ec.id
        WHERE 1=1
    """
    params = []
    if status:
        query += " AND p.status = ?"
        params.append(status)
    if cliente_id:
        query += " AND p.cliente_id = ?"
        params.append(cliente_id)
    query += " GROUP BY p.id ORDER BY p.prazo_entrega ASC"
    if so_do_vendedor:
        desde = _vendedor_desde(conn)
        filtro_v = " AND p.vendedor_usuario_id = ? "
        params.append(current_user["id"])
        if desde:
            filtro_v += " AND date(p.created_at) >= ? "
            params.append(desde)
        query = query.replace(" GROUP BY p.id ", filtro_v + "GROUP BY p.id ", 1)
    rows = conn.execute(query, params).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = dict(r)
        tot = d.get("total_itens") or 0
        tot_prod = d.get("total_itens_prod") or 0
        prod_prod = d.get("itens_produzidos") or 0
        entr = d.get("itens_entregues") or 0
        ini_prod = d.get("itens_iniciados") or 0
        stored = d.get("status") or "aberto"
        if stored in STATUS_LIBERADOS + STATUS_CONCLUIDOS + ("em_estoque",):
            d["status_efetivo"] = stored
        elif tot > 0 and entr == tot:
            d["status_efetivo"] = "entregue"
        elif tot_prod == 0:
            d["status_efetivo"] = "produzido"
        elif prod_prod == tot_prod:
            d["status_efetivo"] = "produzido"
        elif ini_prod > 0:
            d["status_efetivo"] = "em_producao"
        else:
            d["status_efetivo"] = stored
        result.append(d)
    return result

@router.post("/resync-status")
def resync_status_pedidos():
    """Reconcilia o status de itens e pedidos a partir do progresso real (qtd_produzida).
    Corrige pedidos antigos que ficaram 'aberto' apesar de já produzidos."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""UPDATE pedidos_itens SET status='produzido'
                   WHERE qtd_produzida >= quantidade AND quantidade > 0 AND status NOT IN ('entregue')""")
    cur.execute("""UPDATE pedidos_itens SET status='em_producao'
                   WHERE qtd_produzida > 0 AND qtd_produzida < quantidade AND status='aberto'""")
    ped_ids = [r["id"] for r in cur.execute("SELECT id FROM pedidos").fetchall()]
    for pid in ped_ids:
        _recalc_status_pedido(cur, pid)
    conn.commit()
    conn.close()
    return {"mensagem": "Status sincronizado", "pedidos": len(ped_ids)}


# ─── VENDEDOR DO PEDIDO ──────────────────────────────────────────────────────

class AtribuirVendedorIn(BaseModel):
    usuario_id: int
    lembrar_nome: Optional[bool] = True


@router.get("/sem-vendedor")
def pedidos_sem_vendedor(current_user: dict = Depends(get_current_user)):
    """Pedidos em andamento cujo nome de vendedor não bateu com nenhum usuário."""
    exigir_gestor(current_user)
    conn = get_conn()
    try:
        rows = conn.execute("""
            SELECT p.id, p.numero_pedido, p.vendedor, p.status, p.prazo_entrega, p.created_at,
                   c.razao_social AS cliente_nome
            FROM pedidos p
            JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE p.vendedor_usuario_id IS NULL
              AND COALESCE(p.status, 'aberto') NOT IN ('enviado', 'retirado', 'entregue')
              AND (? = '' OR date(p.created_at) >= ?)
            ORDER BY p.created_at DESC, p.id DESC
        """, (_vendedor_desde(conn), _vendedor_desde(conn))).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.put("/{id}/vendedor")
def atribuir_vendedor(id: int, body: AtribuirVendedorIn, current_user: dict = Depends(get_current_user)):
    """Gestor atribui o vendedor do pedido. Com lembrar_nome, o nome que veio no
    pedido passa a ser reconhecido para esse usuário nas próximas importações
    (e os outros pedidos pendentes com o mesmo nome são vinculados na hora)."""
    exigir_gestor(current_user)
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, numero_pedido, vendedor, vendedor_usuario_id FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        usr = conn.execute("SELECT id, nome, COALESCE(vendedor_nomes,'') AS vendedor_nomes FROM usuarios WHERE id=? AND ativo=1",
                           (body.usuario_id,)).fetchone()
        if not usr:
            raise HTTPException(400, "Usuário não encontrado ou inativo")
        conn.execute("UPDATE pedidos SET vendedor_usuario_id=? WHERE id=?", (usr["id"], id))
        outros = 0
        nome_pdf = (ped["vendedor"] or "").strip()
        if body.lembrar_nome and nome_pdf:
            nomes = separar_nomes(usr["vendedor_nomes"]) + [nome_pdf]
            conn.execute("UPDATE usuarios SET vendedor_nomes=? WHERE id=?", (juntar_nomes(nomes), usr["id"]))
            outros = vincular_pedidos_sem_vendedor(conn)
        usuario = current_user.get("nome") or current_user.get("username") or "sistema"
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'atribuir_vendedor', 'pedidos', ?, ?, ?, ?)""",
                     (usuario, id, f"Vendedor do pedido '{ped['numero_pedido']}' atribuído a {usr['nome']}",
                      str(ped["vendedor_usuario_id"] or ""), str(usr["id"])))
        conn.commit()
        return {"mensagem": f"Pedido vinculado a {usr['nome']}", "outros_vinculados": outros}
    finally:
        conn.close()


# ─── VENDEDOR: MEUS PEDIDOS / DEFINIR ENVIO ─────────────────────────────────

class DefinirEnvioIn(BaseModel):
    modo: str  # 'transportadora' | 'retirada' | 'voltar'
    transportadora: Optional[str] = ""
    frete: Optional[float] = 0
    previsao_entrega: Optional[str] = ""
    retirada_prevista: Optional[str] = ""
    obs_vendedor: Optional[str] = ""
    cotacao_numero: Optional[str] = None   # nº da cotação da transportadora


class RetiradaIn(BaseModel):
    nota_fiscal: str
    data_retirada: Optional[str] = ""
    volumes: Optional[int] = 0
    obs: Optional[str] = ""


# ─── CADASTRO DE TRANSPORTADORAS ─────────────────────────────────────────────

class TransportadoraIn(BaseModel):
    nome: str
    cnpj: Optional[str] = ""
    telefone: Optional[str] = ""
    contato: Optional[str] = ""
    email: Optional[str] = ""
    site_rastreio: Optional[str] = ""
    observacoes: Optional[str] = ""
    ativo: Optional[int] = 1


class UnificarTranspIn(BaseModel):
    para_id: int


def _pode_editar_transportadoras(current_user: dict):
    if current_user.get("role") not in ("gestor", "expedicao"):
        raise HTTPException(403, "Só o Gestor ou a Expedição podem alterar o cadastro de transportadoras.")


@router.get("/transportadoras")
def listar_transportadoras(ativos: Optional[int] = 0, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        rows = conn.execute(f"""
            SELECT t.*,
                   (SELECT COUNT(*) FROM pedidos p WHERE p.transportadora = t.nome COLLATE NOCASE
                       AND p.status IN ('enviado','entregue')) AS envios,
                   (SELECT MAX(p.data_despacho) FROM pedidos p WHERE p.transportadora = t.nome COLLATE NOCASE
                       AND p.status IN ('enviado','entregue')) AS ultimo_envio,
                   (SELECT COALESCE(SUM(COALESCE(NULLIF(p.frete_pago,0), p.frete, 0)),0) FROM pedidos p
                     WHERE p.transportadora = t.nome COLLATE NOCASE AND p.status IN ('enviado','entregue')) AS total_frete
            FROM transportadoras t
            {"WHERE t.ativo = 1" if ativos else ""}
            ORDER BY t.ativo DESC, t.nome COLLATE NOCASE
        """).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/transportadoras")
def criar_transportadora(body: TransportadoraIn, current_user: dict = Depends(get_current_user)):
    _pode_editar_transportadoras(current_user)
    nome = " ".join((body.nome or "").split())
    if not nome:
        raise HTTPException(400, "Informe o nome da transportadora.")
    conn = get_conn()
    try:
        if conn.execute("SELECT 1 FROM transportadoras WHERE nome = ? COLLATE NOCASE", (nome,)).fetchone():
            raise HTTPException(400, "Já existe uma transportadora com esse nome.")
        cur = conn.execute("""INSERT INTO transportadoras (nome, cnpj, telefone, contato, email, site_rastreio, observacoes, ativo)
                              VALUES (?,?,?,?,?,?,?,?)""",
                           (nome, (body.cnpj or "").strip(), (body.telefone or "").strip(), (body.contato or "").strip(),
                            (body.email or "").strip(), (body.site_rastreio or "").strip(), (body.observacoes or "").strip(),
                            1 if body.ativo is None else int(body.ativo)))
        conn.commit()
        return {"id": cur.lastrowid, "mensagem": "Transportadora cadastrada"}
    finally:
        conn.close()


@router.put("/transportadoras/{tid}")
def atualizar_transportadora(tid: int, body: TransportadoraIn, current_user: dict = Depends(get_current_user)):
    """Edita o cadastro. Se o nome mudar, os pedidos com o nome antigo são atualizados junto."""
    _pode_editar_transportadoras(current_user)
    nome = " ".join((body.nome or "").split())
    if not nome:
        raise HTTPException(400, "Informe o nome da transportadora.")
    conn = get_conn()
    try:
        atual = conn.execute("SELECT * FROM transportadoras WHERE id=?", (tid,)).fetchone()
        if not atual:
            raise HTTPException(404, "Transportadora não encontrada")
        if conn.execute("SELECT 1 FROM transportadoras WHERE nome = ? COLLATE NOCASE AND id != ?", (nome, tid)).fetchone():
            raise HTTPException(400, "Já existe outra transportadora com esse nome. Use 'Unificar' para juntar as duas.")
        conn.execute("""UPDATE transportadoras SET nome=?, cnpj=?, telefone=?, contato=?, email=?, site_rastreio=?,
                        observacoes=?, ativo=? WHERE id=?""",
                     (nome, (body.cnpj or "").strip(), (body.telefone or "").strip(), (body.contato or "").strip(),
                      (body.email or "").strip(), (body.site_rastreio or "").strip(), (body.observacoes or "").strip(),
                      1 if body.ativo is None else int(body.ativo), tid))
        if atual["nome"] != nome:
            conn.execute("UPDATE pedidos SET transportadora=? WHERE transportadora = ? COLLATE NOCASE", (nome, atual["nome"]))
        conn.commit()
        return {"mensagem": "Transportadora atualizada"}
    finally:
        conn.close()


@router.post("/transportadoras/{tid}/unificar")
def unificar_transportadora(tid: int, body: UnificarTranspIn, current_user: dict = Depends(get_current_user)):
    """Junta duas transportadoras repetidas: os pedidos da 'tid' passam para a 'para_id'
    e o cadastro 'tid' é removido."""
    _pode_editar_transportadoras(current_user)
    if tid == body.para_id:
        raise HTTPException(400, "Escolha uma transportadora diferente.")
    conn = get_conn()
    try:
        de = conn.execute("SELECT * FROM transportadoras WHERE id=?", (tid,)).fetchone()
        para = conn.execute("SELECT * FROM transportadoras WHERE id=?", (body.para_id,)).fetchone()
        if not de or not para:
            raise HTTPException(404, "Transportadora não encontrada")
        n = conn.execute("UPDATE pedidos SET transportadora=? WHERE transportadora = ? COLLATE NOCASE",
                         (para["nome"], de["nome"])).rowcount
        conn.execute("DELETE FROM transportadoras WHERE id=?", (tid,))
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'unificar_transportadora', 'transportadoras', ?, ?, ?, ?)""",
                     (_nome_usuario(current_user), body.para_id, f"{n} pedido(s) passaram de '{de['nome']}' para '{para['nome']}'",
                      de["nome"], para["nome"]))
        conn.commit()
        return {"mensagem": f"Unificado: {n} pedido(s) passaram para {para['nome']}"}
    finally:
        conn.close()


# ─── PRAZOS DAS CORES / ACOMPANHAMENTO / ESTOQUE DOS CLIENTES ────────────────

def _prazos_parados(conn) -> dict:
    """Dias para o selo ficar amarelo / vermelho (configurável pelo Gestor)."""
    def ler(chave, padrao):
        r = conn.execute("SELECT valor FROM configuracoes WHERE chave=?", (chave,)).fetchone()
        try:
            v = int(float((r["valor"] if r else "") or padrao))
            return v if v >= 0 else padrao
        except (TypeError, ValueError):
            return padrao
    amarelo = ler("prazo_amarelo_dias", 2)
    vermelho = ler("prazo_vermelho_dias", 4)
    if vermelho < amarelo:
        vermelho = amarelo
    return {"amarelo": amarelo, "vermelho": vermelho,
            "cotacao_vencida": max(1, ler("cotacao_vencida_dias", 3)),
            "retirada_alerta": max(1, ler("retirada_alerta_dias", 15))}


@router.get("/prazos-parados")
def prazos_parados(current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        return {**_prazos_parados(conn), "mostrar_desde": _vendedor_desde(conn)}
    finally:
        conn.close()


def _parse_dt(s):
    if not s:
        return None
    try:
        return datetime.datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            return datetime.datetime.strptime(str(s)[:10], "%Y-%m-%d")
        except ValueError:
            return None


@router.get("/acompanhamento")
def acompanhamento(current_user: dict = Depends(get_current_user)):
    """Painel do Gestor: onde e com quem os pedidos pós-produção estão parados,
    valor pronto e não faturado e tempo médio de reação de cada vendedor."""
    exigir_gestor(current_user)
    conn = get_conn()
    try:
        desde = _vendedor_desde(conn)
        prazos = _prazos_parados(conn)
        rows = conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.status, p.status_desde, p.transportadora, p.retirada_prevista,
                   p.vendedor, p.vendedor_usuario_id, uv.nome AS vendedor_nome,
                   c.razao_social AS cliente_nome,
                   ({_sql_revenda_pendente('p')} + {_sql_embalagem_pendente('p')}) AS bloqueios,
                   CAST(julianday('now','localtime') - julianday(p.status_desde) AS INTEGER) AS dias_na_etapa,
                   {SQL_VALOR_PEDIDO} AS valor_total
            FROM pedidos p
            JOIN pedidos_clientes c ON c.id = p.cliente_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE p.status IN ('produzido','aguardando_nf','aguardando_retirada')
              AND (? = '' OR date(p.created_at) >= ?)
            ORDER BY p.status_desde ASC
        """, (desde, desde)).fetchall()
        pedidos = [dict(r) for r in rows]
        # Produzido com revenda por separar: etapa à parte, com o Estoque
        for p in pedidos:
            if p["status"] == "produzido" and p["bloqueios"]:
                p["status"] = "aguardando_separacao"
        responsavel = {"aguardando_separacao": "Estoque (separação/embalagem)", "produzido": "Vendedor",
                       "aguardando_nf": "Expedição", "aguardando_retirada": "Cliente (retirada)"}
        etapas = {}
        for st in ("aguardando_separacao", "produzido", "aguardando_nf", "aguardando_retirada"):
            lst = [p for p in pedidos if p["status"] == st]
            etapas[st] = {
                "qtd": len(lst),
                "valor": round(sum(p["valor_total"] or 0 for p in lst), 2),
                "mais_antigo_dias": max([p["dias_na_etapa"] or 0 for p in lst], default=0),
                "atrasados": sum(1 for p in lst if (p["dias_na_etapa"] or 0) >= prazos["vermelho"]),
                "responsavel": responsavel[st],
            }
        for p in pedidos:
            p["responsavel"] = responsavel[p["status"]]

        # Tempo médio (últimos 30 dias): Produzido → vendedor definir o envio, por vendedor;
        # e Aguardando NF/retirada → Expedição concluir.
        hist = conn.execute("""
            SELECT h.pedido_id, h.status_anterior, h.status, h.em, p.vendedor_usuario_id, uv.nome AS vendedor_nome
            FROM pedidos_status_hist h
            JOIN pedidos p ON p.id = h.pedido_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE h.em >= datetime('now','localtime','-60 days')
            ORDER BY h.pedido_id, h.id
        """).fetchall()
        entrou = {}
        por_vendedor = {}
        expedicao = []
        limite = datetime.datetime.now() - datetime.timedelta(days=30)
        for h in hist:
            em = _parse_dt(h["em"])
            if em is None:
                continue
            chave = (h["pedido_id"], h["status"])
            entrou[chave] = em
            inicio = entrou.get((h["pedido_id"], h["status_anterior"]))
            if not inicio or em < limite:
                continue
            dias = (em - inicio).total_seconds() / 86400
            if h["status_anterior"] == "produzido" and h["status"] in STATUS_LIBERADOS and h["vendedor_usuario_id"]:
                v = por_vendedor.setdefault(h["vendedor_usuario_id"], {"vendedor_nome": h["vendedor_nome"], "tempos": []})
                v["tempos"].append(dias)
            if h["status_anterior"] in STATUS_LIBERADOS and h["status"] in ("enviado", "retirado"):
                expedicao.append(dias)
        aguardando_por_vend = {}
        for p in pedidos:
            if p["status"] == "produzido" and p["vendedor_usuario_id"]:
                a = aguardando_por_vend.setdefault(p["vendedor_usuario_id"], {"vendedor_nome": p["vendedor_nome"], "qtd": 0})
                a["qtd"] += 1
        vendedores = []
        for uid in set(por_vendedor) | set(aguardando_por_vend):
            t = por_vendedor.get(uid, {}).get("tempos", [])
            vendedores.append({
                "vendedor_id": uid,
                "vendedor_nome": (por_vendedor.get(uid) or aguardando_por_vend.get(uid))["vendedor_nome"],
                "tempo_medio_dias": round(sum(t) / len(t), 1) if t else None,
                "liberados_30d": len(t),
                "aguardando_agora": aguardando_por_vend.get(uid, {}).get("qtd", 0),
            })
        vendedores.sort(key=lambda v: (v["tempo_medio_dias"] is None, -(v["tempo_medio_dias"] or 0)))
        sem_vendedor = conn.execute("""
            SELECT COUNT(*) FROM pedidos p
            WHERE p.vendedor_usuario_id IS NULL AND COALESCE(p.status,'aberto') NOT IN ('enviado','retirado','entregue')
              AND (? = '' OR date(p.created_at) >= ?)
        """, (desde, desde)).fetchone()[0]
        return {
            "prazos": prazos,
            "mostrar_desde": desde,
            "etapas": etapas,
            "valor_nao_faturado": round(sum(e["valor"] for e in etapas.values()), 2),
            "parados": pedidos[:40],
            "vendedores": vendedores,
            "expedicao_tempo_medio_dias": round(sum(expedicao) / len(expedicao), 1) if expedicao else None,
            "expedicao_concluidos_30d": len(expedicao),
            "sem_vendedor": sem_vendedor,
        }
    finally:
        conn.close()


# ─── ESTOQUE DO CLIENTE (copo personalizado guardado para o cliente) ─────────

class EntregaEstoqueItemIn(BaseModel):
    produto_id: Optional[int] = None
    descricao: str
    quantidade: float


class EntregaEstoqueIn(BaseModel):
    cliente_id: int
    itens: List[EntregaEstoqueItemIn]
    observacao: Optional[str] = ""


class AjusteEstoqueClienteIn(BaseModel):
    cliente_id: int
    produto_id: Optional[int] = None
    descricao: str
    quantidade: float          # + entra / - baixa
    observacao: Optional[str] = ""
    vendedor_usuario_id: Optional[int] = None   # saldo inicial: vendedor que vai ver este estoque


class ParaEstoqueIn(BaseModel):
    ativo: bool


def _pode_mexer_estoque_cliente(current_user: dict) -> bool:
    """Saldo inicial, baixa/entrada manual, excluir, trocar vendedor: só o gestor."""
    return current_user.get("role") == "gestor"


def _escopo_estoque_cliente(current_user: dict) -> str:
    """Quem vê o Estoque do Cliente: o gestor (tudo) e quem vende (só os clientes dele).
    O Estoque/Expedição não vê a tela: confirma a baixa da venda SAC na caixa Pedidos SAC."""
    if current_user.get("role") == "gestor":
        return "todos"
    if eh_vendedor(current_user):
        return "meus"
    raise HTTPException(403, "O estoque do cliente é visto só pelo gestor e pelos vendedores.")


# ── Rede: o estoque de um cliente que faz parte de uma rede é da REDE (qualquer unidade retira) ──
def _rede_do_cliente(conn, cliente_id) -> Optional[str]:
    try:
        r = conn.execute("SELECT rede FROM pedidos_clientes WHERE id=?", (cliente_id,)).fetchone()
    except Exception:
        return None
    v = " ".join(str((r["rede"] if r else "") or "").split())
    return v or None


def _dono_do_cliente(conn, cliente_id):
    """(dono, rede, ids): 'R:<REDE>' com todas as unidades da rede, ou 'C:<id>' só com o cliente."""
    rede = _rede_do_cliente(conn, cliente_id)
    if rede:
        ids = [r[0] for r in conn.execute("SELECT id FROM pedidos_clientes WHERE rede = ? COLLATE NOCASE", (rede,))]
        if cliente_id not in ids:
            ids.append(cliente_id)
        return f"R:{rede.upper()}", rede, ids
    return f"C:{cliente_id}", None, [cliente_id]


def _expandir_rede(conn, ids) -> set:
    """Clientes + as outras unidades das redes deles (o vendedor de uma unidade vê o estoque da rede)."""
    ids = set(ids or [])
    if not ids:
        return ids
    try:
        marc = ",".join("?" * len(ids))
        redes = {r[0] for r in conn.execute(
            f"SELECT DISTINCT UPPER(TRIM(rede)) FROM pedidos_clientes WHERE id IN ({marc}) AND COALESCE(TRIM(rede),'') <> ''",
            list(ids))}
        for rd in redes:
            ids |= {r[0] for r in conn.execute("SELECT id FROM pedidos_clientes WHERE UPPER(TRIM(rede)) = ?", (rd,))}
    except Exception:
        pass
    return ids


def _clientes_do_vendedor(conn, uid: int) -> set:
    """Clientes que o vendedor vê: os dos pedidos dele + os que o gestor ligou a ele no estoque do cliente
    + as outras unidades das redes desses clientes."""
    ids = {r[0] for r in conn.execute(
        "SELECT DISTINCT cliente_id FROM pedidos WHERE vendedor_usuario_id = ?", (uid,)).fetchall()}
    try:
        ids |= {r[0] for r in conn.execute(
            "SELECT DISTINCT cliente_id FROM estoque_cliente_mov WHERE vendedor_usuario_id = ?", (uid,)).fetchall()}
        ids |= {r[0] for r in conn.execute(
            "SELECT cliente_id FROM estoque_cliente_vendedor WHERE vendedor_usuario_id = ?", (uid,)).fetchall()}
        # cliente passado pelo gestor para outro vendedor sai da lista deste
        ids -= {r[0] for r in conn.execute(
            "SELECT cliente_id FROM estoque_cliente_vendedor WHERE vendedor_usuario_id IS NOT NULL AND vendedor_usuario_id <> ?",
            (uid,)).fetchall()}
    except Exception:
        pass
    return _expandir_rede(conn, ids)


def _pode_ver_dono(conn, current_user: dict, cliente_id: int) -> bool:
    if current_user.get("role") == "gestor":
        return True
    if not eh_vendedor(current_user):
        return False
    return cliente_id in _clientes_do_vendedor(conn, current_user["id"])


def _definir_vendedor_cliente(conn, cliente_id: int, vendedor_id: Optional[int], quem: str):
    conn.execute("""INSERT INTO estoque_cliente_vendedor (cliente_id, vendedor_usuario_id, alterado_por, alterado_em)
                    VALUES (?, ?, ?, datetime('now','localtime'))
                    ON CONFLICT(cliente_id) DO UPDATE SET vendedor_usuario_id=excluded.vendedor_usuario_id,
                        alterado_por=excluded.alterado_por, alterado_em=excluded.alterado_em""",
                 (cliente_id, vendedor_id, quem))


def _n_br(v) -> str:
    """1234.0 -> '1.234' (inteiro, milhar com ponto)."""
    try:
        return f"{float(v or 0):,.0f}".replace(",", ".")
    except (TypeError, ValueError):
        return str(v)


def _nome_cli(r) -> str:
    return (str(r["nome_fantasia"] or "").strip() or r["razao_social"] or "") if r else ""


def _origens_linha(conn, ids, produto_id, descricao) -> list:
    """Saldo por PEDIDO DE ORIGEM de uma linha do estoque (cliente ou rede + produto + descrição).
    Entradas: pedido de estoque produzido (uma origem por pedido) ou entrada manual (uma origem por lançamento).
    Saídas: a baixa que diz de qual pedido saiu desconta dele; as outras (entregas antigas, baixas
    manuais, exclusões) descontam na ordem de chegada (a mais antiga primeiro)."""
    ids = list(ids)
    if not ids:
        return []
    marc = ",".join("?" * len(ids))
    movs = conn.execute(f"""
        SELECT m.id, m.cliente_id, m.tipo, m.quantidade, m.pedido_id, m.origem_pedido_id, m.origem_mov_id,
               m.created_at, m.observacao, p.numero_pedido, c.razao_social, c.nome_fantasia
        FROM estoque_cliente_mov m
        LEFT JOIN pedidos p ON p.id = m.pedido_id
        JOIN pedidos_clientes c ON c.id = m.cliente_id
        WHERE m.cliente_id IN ({marc}) AND m.descricao = ? AND COALESCE(m.produto_id,0) = COALESCE(?,0)
        ORDER BY m.created_at, m.id""", ids + [descricao, produto_id]).fetchall()
    origens, por_pedido, por_mov = [], {}, {}
    for m in movs:
        q = float(m["quantidade"] or 0)
        if q <= 0:
            continue
        if m["tipo"] == "entrada" and m["pedido_id"]:
            o = por_pedido.get(m["pedido_id"])
            if not o:
                o = {"chave": f"P{m['pedido_id']}", "pedido_id": m["pedido_id"], "mov_id": None,
                     "numero_pedido": m["numero_pedido"], "cliente_id": m["cliente_id"], "unidade": _nome_cli(m),
                     "data": m["created_at"], "entrou": 0.0, "saiu": 0.0, "tipo": "pedido"}
                por_pedido[m["pedido_id"]] = o
                origens.append(o)
            o["entrou"] += q
        else:
            o = {"chave": f"M{m['id']}", "pedido_id": None, "mov_id": m["id"], "numero_pedido": None,
                 "cliente_id": m["cliente_id"], "unidade": _nome_cli(m), "data": m["created_at"],
                 "entrou": q, "saiu": 0.0, "tipo": "manual", "observacao": m["observacao"]}
            por_mov[m["id"]] = o
            origens.append(o)
    soltas = 0.0
    for m in movs:
        q = float(m["quantidade"] or 0)
        if q >= 0:
            continue
        o = por_pedido.get(m["origem_pedido_id"]) if m["origem_pedido_id"] else (
            por_mov.get(m["origem_mov_id"]) if m["origem_mov_id"] else None)
        if o:
            o["saiu"] += -q
        else:
            soltas += -q
    for o in origens:
        if soltas <= 1e-9:
            break
        t = min(max(o["entrou"] - o["saiu"], 0.0), soltas)
        o["saiu"] += t
        soltas -= t
    for o in origens:
        o["saldo"] = round(o["entrou"] - o["saiu"], 2)
        o["entrou"] = round(o["entrou"], 2)
        o["saiu"] = round(o["saiu"], 2)
    return origens


def _saldo_ids(conn, ids, produto_id, descricao) -> float:
    ids = list(ids)
    if not ids:
        return 0.0
    marc = ",".join("?" * len(ids))
    return float(conn.execute(f"""SELECT COALESCE(SUM(quantidade),0) FROM estoque_cliente_mov
                                  WHERE cliente_id IN ({marc}) AND descricao=? AND COALESCE(produto_id,0)=COALESCE(?,0)""",
                              ids + [descricao, produto_id]).fetchone()[0] or 0)


def _saldo_linha(conn, cliente_id, produto_id, descricao) -> float:
    """Saldo da linha no estoque do DONO do cliente (a rede inteira, se o cliente for de rede)."""
    return _saldo_ids(conn, _dono_do_cliente(conn, cliente_id)[2], produto_id, descricao)


def _minimos(conn) -> dict:
    try:
        return {(r["dono"], r["produto_id"] or 0, r["descricao"]): dict(r)
                for r in conn.execute("SELECT * FROM estoque_cliente_minimo")}
    except Exception:
        return {}


def _saldos_estoque_cliente(conn, cliente_ids=None) -> list:
    """Saldo por DONO (rede ou cliente) + produto + descrição, com consumo dos últimos 6 meses,
    cobertura, estoque mínimo e saldo por pedido de origem."""
    filtro, params = "", []
    if cliente_ids is not None:
        cliente_ids = _expandir_rede(conn, cliente_ids)
        if not cliente_ids:
            return []
        filtro = f"WHERE m.cliente_id IN ({','.join('?' * len(cliente_ids))})"
        params = list(cliente_ids)
    rows = conn.execute(f"""
        SELECT m.cliente_id, c.razao_social AS cliente_nome, c.nome_fantasia, TRIM(COALESCE(c.rede,'')) AS rede,
               m.produto_id, m.descricao, ep.nome AS produto_nome, ep.unidade,
               SUM(m.quantidade) AS saldo,
               SUM(CASE WHEN m.quantidade > 0 THEN m.quantidade ELSE 0 END) AS total_entradas,
               SUM(CASE WHEN m.tipo = 'entrega' AND m.created_at >= datetime('now','localtime','-6 months')
                        THEN -m.quantidade ELSE 0 END) AS saidas_6m,
               MIN(CASE WHEN m.tipo = 'entrega' AND m.created_at >= datetime('now','localtime','-6 months')
                        THEN m.created_at END) AS primeira_saida_6m,
               MAX(CASE WHEN m.tipo = 'entrega' THEN m.created_at END) AS ultima_entrega,
               MAX(CASE WHEN m.tipo = 'entrada' THEN m.created_at END) AS ultima_entrada,
               MAX(m.created_at) AS ultimo_mov
        FROM estoque_cliente_mov m
        JOIN pedidos_clientes c ON c.id = m.cliente_id
        LEFT JOIN estoque_produtos ep ON ep.id = m.produto_id
        {filtro}
        GROUP BY m.cliente_id, COALESCE(m.produto_id, 0), m.descricao
        ORDER BY c.razao_social, m.descricao
    """, params).fetchall()
    # junta as unidades da mesma rede numa linha só
    grupos = {}
    for r in rows:
        d = dict(r)
        rede = " ".join((d.get("rede") or "").split())
        dono = f"R:{rede.upper()}" if rede else f"C:{d['cliente_id']}"
        k = (dono, d["produto_id"] or 0, d["descricao"])
        g = grupos.get(k)
        if not g:
            g = dict(d)
            g.update({"dono": dono, "rede": rede or None, "_ids": {d["cliente_id"]}, "_ref": (d["ultima_entrada"] or "")})
            grupos[k] = g
            continue
        g["_ids"].add(d["cliente_id"])
        for f in ("saldo", "total_entradas", "saidas_6m"):
            g[f] = (g[f] or 0) + (d[f] or 0)
        for f in ("ultima_entrega", "ultima_entrada", "ultimo_mov"):
            if (d[f] or "") > (g[f] or ""):
                g[f] = d[f]
        if d["primeira_saida_6m"] and (not g["primeira_saida_6m"] or d["primeira_saida_6m"] < g["primeira_saida_6m"]):
            g["primeira_saida_6m"] = d["primeira_saida_6m"]
        if (d["ultima_entrada"] or "") > g["_ref"]:     # cliente de referência: o da última entrada
            g["_ref"] = d["ultima_entrada"] or ""
            g["cliente_id"] = d["cliente_id"]
    minimos = _minimos(conn)
    hoje = datetime.datetime.now()
    out = []
    for g in grupos.values():
        ids = g.pop("_ids")
        g.pop("_ref", None)
        if g["rede"]:
            g["unidades_ids"] = sorted(ids)
            g["cliente_nome"] = f"Rede {g['rede']}"
            g["nome_fantasia"] = None
        g["saldo"] = round(g["saldo"] or 0, 2)
        dias_hist = 180
        if g["primeira_saida_6m"]:
            ini = _parse_dt(g["primeira_saida_6m"])
            if ini:
                dias_hist = max(30, min(180, (hoje - ini).days or 1))
        media_dia = (g["saidas_6m"] or 0) / dias_hist if (g["saidas_6m"] or 0) > 0 else 0
        g["consumo_mensal"] = round(media_dia * 30, 1)
        g["cobertura_dias"] = int(g["saldo"] / media_dia) if media_dia > 0 and g["saldo"] > 0 else None
        ref = _parse_dt(g["ultima_entrega"] or g["ultima_entrada"])
        g["dias_parado"] = (hoje - ref).days if ref else None
        mn = minimos.get((g["dono"], g["produto_id"] or 0, g["descricao"]))
        g["minimo"] = (mn or {}).get("minimo") or 0
        g["reposicao_qtd"] = (mn or {}).get("reposicao") or 0
        g["abaixo_minimo"] = bool(g["minimo"]) and g["saldo"] <= g["minimo"]
        if g["saldo"] <= 0:
            g["situacao"] = "zerado"
        elif g["abaixo_minimo"]:
            g["situacao"] = "minimo"
        elif g["cobertura_dias"] is not None and g["cobertura_dias"] <= 30:
            g["situacao"] = "acabando"
        elif g["dias_parado"] is not None and g["dias_parado"] >= 60:
            g["situacao"] = "parado"
        else:
            g["situacao"] = "ok"
        g["origens"] = [o for o in _origens_linha(conn, ids, g["produto_id"], g["descricao"]) if o["saldo"] > 0] \
            if g["saldo"] > 0 else []
        out.append(g)
    out.sort(key=lambda x: ((x["cliente_nome"] or "").upper(), x["descricao"]))
    return out


def _reposicoes_pendentes(conn, donos=None) -> list:
    try:
        rows = conn.execute("""
            SELECT r.*, c.razao_social AS cliente_nome, c.nome_fantasia, p.numero_pedido AS origem_numero
            FROM estoque_cliente_reposicao r
            JOIN pedidos_clientes c ON c.id = r.cliente_id
            LEFT JOIN pedidos p ON p.id = r.origem_pedido_id
            WHERE r.status = 'pendente' ORDER BY r.id""").fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        d = dict(r)
        if donos is not None and d["dono"] not in donos:
            continue
        d["rede"] = (_rede_do_cliente(conn, d["cliente_id"]) or d["dono"][2:]) if d["dono"].startswith("R:") else None
        out.append(d)
    return out


def _checar_minimo(conn, cliente_id, produto_id, descricao, quem: str = "Sistema") -> Optional[str]:
    """Depois de uma saída: se o saldo do dono chegou no mínimo, cria a REPOSIÇÃO PENDENTE
    (o pedido só nasce quando o vendedor ou o gestor aprovar). Não duplica: nada se já houver
    reposição pendente ou pedido de estoque deste produto em produção. Não faz commit."""
    dono, rede, ids = _dono_do_cliente(conn, cliente_id)
    mn = conn.execute("""SELECT minimo, reposicao FROM estoque_cliente_minimo
                         WHERE dono=? AND COALESCE(produto_id,0)=COALESCE(?,0) AND descricao=?""",
                      (dono, produto_id, descricao)).fetchone()
    if not mn or (mn["minimo"] or 0) <= 0 or (mn["reposicao"] or 0) <= 0:
        return None
    saldo = _saldo_ids(conn, ids, produto_id, descricao)
    if saldo > (mn["minimo"] or 0) + 1e-9:
        return None
    if conn.execute("""SELECT 1 FROM estoque_cliente_reposicao WHERE dono=? AND COALESCE(produto_id,0)=COALESCE(?,0)
                       AND descricao=? AND status='pendente'""", (dono, produto_id, descricao)).fetchone():
        return None
    marc = ",".join("?" * len(ids))
    if conn.execute(f"""SELECT 1 FROM pedidos p JOIN pedidos_itens i ON i.pedido_id = p.id
                        WHERE p.cliente_id IN ({marc}) AND COALESCE(p.para_estoque_cliente,0) = 1
                          AND p.status IN ('aberto','em_producao') AND COALESCE(i.produto_id,0) = COALESCE(?,0)
                        LIMIT 1""", ids + [produto_id]).fetchone():
        return None
    mod = conn.execute(f"""SELECT m.pedido_id, m.cliente_id FROM estoque_cliente_mov m
                           WHERE m.cliente_id IN ({marc}) AND m.tipo = 'entrada' AND m.pedido_id IS NOT NULL
                             AND m.descricao = ? AND COALESCE(m.produto_id,0) = COALESCE(?,0)
                           ORDER BY m.id DESC LIMIT 1""", ids + [descricao, produto_id]).fetchone()
    cli_rep = mod["cliente_id"] if mod else cliente_id
    conn.execute("""INSERT INTO estoque_cliente_reposicao (dono, cliente_id, produto_id, descricao, saldo, minimo, quantidade,
                    origem_pedido_id, criado_por) VALUES (?,?,?,?,?,?,?,?,?)""",
                 (dono, cli_rep, produto_id, descricao, saldo, mn["minimo"], mn["reposicao"],
                  mod["pedido_id"] if mod else None, quem))
    quem_txt = f"Rede {rede}" if rede else (_nome_cli(conn.execute(
        "SELECT razao_social, nome_fantasia FROM pedidos_clientes WHERE id=?", (cliente_id,)).fetchone()))
    return (f"Estoque mínimo atingido ({quem_txt} · {descricao}: saldo {_n_br(saldo)}, mínimo {_n_br(mn['minimo'])}). "
            f"Reposição de {_n_br(mn['reposicao'])} aguardando aprovação do vendedor ou do gestor.")


def _estoque_ja_usado(conn, pedido_id) -> Optional[str]:
    """Pedido de estoque com saída ligada a ele (venda SAC) ou cujo saldo, tirada a entrada dele,
    ficaria negativo no dono (cliente ou rede): devolve a descrição do item; senão None."""
    r = conn.execute("SELECT descricao FROM estoque_cliente_mov WHERE origem_pedido_id=? LIMIT 1", (pedido_id,)).fetchone()
    if r:
        return r["descricao"]
    ped = conn.execute("SELECT cliente_id FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if not ped:
        return None
    ids = _dono_do_cliente(conn, ped["cliente_id"])[2]
    marc = ",".join("?" * len(ids))
    neg = conn.execute(f"""
        SELECT m.descricao FROM estoque_cliente_mov m
        WHERE m.cliente_id IN ({marc})
        GROUP BY COALESCE(m.produto_id,0), m.descricao
        HAVING SUM(CASE WHEN m.pedido_id = ? AND m.tipo = 'entrada' THEN 0 ELSE m.quantidade END) < 0
    """, ids + [pedido_id]).fetchone()
    return neg["descricao"] if neg else None


def baixar_estoque_cliente(cur, cliente_id, produto_id, descricao, quantidade, pedido_id, pedido_item_id,
                           origem_pedido_id=None, origem_mov_id=None, sac_venda=None, usuario="", observacao=""):
    """Saída do estoque do cliente/rede (venda SAC ou entrega). Não faz commit."""
    cur.execute("""INSERT INTO estoque_cliente_mov (cliente_id, produto_id, descricao, tipo, quantidade, pedido_id,
                   pedido_item_id, usuario, observacao, origem_pedido_id, origem_mov_id, sac_venda)
                   VALUES (?, ?, ?, 'entrega', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (cliente_id, produto_id, descricao, -abs(quantidade), pedido_id, pedido_item_id, usuario, observacao,
                 origem_pedido_id, origem_mov_id, sac_venda))


def cliente_por_documento(conn, doc, razao_social=None) -> Optional[int]:
    """Mesmo critério da importação do pedido (CNPJ/CPF; cadastro antigo sem o zero da frente; razão social)."""
    d = "".join(ch for ch in str(doc or "") if ch.isdigit())
    if d:
        variantes = {d, d.lstrip("0")}
        if len(d) in (13, 10):
            variantes.add("0" + d)
        marc = ",".join("?" * len(variantes))
        r = conn.execute(f"SELECT id FROM pedidos_clientes WHERE cnpj IN ({marc}) AND ativo=1 ORDER BY id LIMIT 1",
                         list(variantes)).fetchone()
        if r:
            return r["id"]
    if razao_social:
        r = conn.execute("SELECT id FROM pedidos_clientes WHERE UPPER(razao_social)=UPPER(?) AND ativo=1",
                         (razao_social,)).fetchone()
        if r:
            return r["id"]
    return None


def estoque_do_produto(conn, cliente_id, produto_id) -> dict:
    """Para a caixa do SAC: o que o cliente (ou a rede dele) tem guardado deste produto,
    por linha (descrição) e por pedido de origem."""
    dono, rede, ids = _dono_do_cliente(conn, cliente_id)
    marc = ",".join("?" * len(ids))
    linhas = []
    for r in conn.execute(f"""SELECT descricao, SUM(quantidade) AS saldo FROM estoque_cliente_mov
                              WHERE cliente_id IN ({marc}) AND COALESCE(produto_id,0) = COALESCE(?,0)
                              GROUP BY descricao HAVING SUM(quantidade) > 0 ORDER BY descricao""",
                          ids + [produto_id]).fetchall():
        origens = [o for o in _origens_linha(conn, ids, produto_id, r["descricao"]) if o["saldo"] > 0]
        linhas.append({"descricao": r["descricao"], "saldo": round(r["saldo"] or 0, 2), "origens": origens})
    return {"dono": dono, "rede": rede, "saldo": round(sum(l["saldo"] for l in linhas), 2), "linhas": linhas}


@router.get("/estoque-cliente")
def listar_estoque_cliente(cliente_id: Optional[int] = None, com_zerados: bool = False,
                           current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        escopo = _escopo_estoque_cliente(current_user)
        ids = None
        if escopo == "meus":
            ids = _clientes_do_vendedor(conn, current_user["id"])
        if cliente_id:
            alvo = set(_dono_do_cliente(conn, cliente_id)[2])
            ids = alvo if ids is None or cliente_id in ids else set()
        linhas = _saldos_estoque_cliente(conn, ids)
        if not com_zerados:
            linhas = [l for l in linhas if l["saldo"] > 0 or l.get("minimo")]
        # Pedidos em produção para o estoque (o que ainda vai entrar)
        filtro, params = "", []
        if ids is not None:
            ids = _expandir_rede(conn, ids)
            if not ids:
                return {"linhas": [], "a_caminho": [], "reposicoes": [], "pode_mexer": False}
            filtro = f"AND p.cliente_id IN ({','.join('?' * len(ids))})"
            params = list(ids)
        a_caminho = [dict(r) for r in conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.status, p.cliente_id, c.razao_social AS cliente_nome,
                   TRIM(COALESCE(c.rede,'')) AS rede
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE COALESCE(p.para_estoque_cliente,0) = 1 AND p.status IN ('aberto','em_producao') {filtro}
            ORDER BY p.id
        """, params).fetchall()]
        # Vendedor de cada cliente: o ligado à mão no estoque do cliente (saldo inicial) ou o do último pedido
        cids = {l["cliente_id"] for l in linhas} | {p["cliente_id"] for p in a_caminho}
        vend_cli = {}
        if cids:
            marc = ",".join("?" * len(cids))
            for r in conn.execute(f"""SELECT cliente_id, vendedor_usuario_id FROM pedidos
                                      WHERE vendedor_usuario_id IS NOT NULL AND id IN (SELECT MAX(id) FROM pedidos
                                        WHERE vendedor_usuario_id IS NOT NULL AND cliente_id IN ({marc}) GROUP BY cliente_id)""",
                                  list(cids)):
                vend_cli[r["cliente_id"]] = r["vendedor_usuario_id"]
            for r in conn.execute(f"""SELECT cliente_id, vendedor_usuario_id FROM estoque_cliente_mov
                                      WHERE vendedor_usuario_id IS NOT NULL AND id IN (SELECT MAX(id) FROM estoque_cliente_mov
                                        WHERE vendedor_usuario_id IS NOT NULL AND cliente_id IN ({marc}) GROUP BY cliente_id)""",
                                  list(cids)):
                vend_cli[r["cliente_id"]] = r["vendedor_usuario_id"]
            for r in conn.execute(f"""SELECT cliente_id, vendedor_usuario_id FROM estoque_cliente_vendedor
                                      WHERE cliente_id IN ({marc})""", list(cids)):
                if r["vendedor_usuario_id"]:
                    vend_cli[r["cliente_id"]] = r["vendedor_usuario_id"]
                else:
                    vend_cli.pop(r["cliente_id"], None)
        nomes_v = {r["id"]: r["nome"] for r in conn.execute("SELECT id, nome FROM usuarios")}
        vendedores = {}
        for cid, uid in vend_cli.items():
            vendedores[str(cid)] = {"id": uid, "nome": nomes_v.get(uid) or "—"}
        # unidades das redes (para escolher quem retira na entrega manual)
        unidades = {}
        for l in linhas:
            if l.get("rede") and l["dono"] not in unidades:
                unidades[l["dono"]] = [{"id": r["id"], "nome": _nome_cli(r), "razao_social": r["razao_social"]}
                                       for r in conn.execute("""SELECT id, razao_social, nome_fantasia FROM pedidos_clientes
                                                                WHERE rede = ? COLLATE NOCASE AND ativo = 1
                                                                ORDER BY razao_social""", (l["rede"],))]
        donos = None
        if escopo == "meus":
            donos = {l["dono"] for l in linhas} | {_dono_do_cliente(conn, c)[0] for c in (ids or set())}
        return {"linhas": linhas, "a_caminho": a_caminho, "pode_mexer": _pode_mexer_estoque_cliente(current_user),
                "pode_excluir": current_user.get("role") == "gestor",
                "pode_minimo": True, "pode_aprovar": True,
                "reposicoes": _reposicoes_pendentes(conn, donos),
                "unidades_rede": unidades,
                "vendedor_por_cliente": vendedores,
                "filtro_vendedor": escopo == "todos"}
    finally:
        conn.close()


@router.get("/estoque-cliente/historico")
def historico_estoque_cliente(cliente_id: int, descricao: str, produto_id: Optional[int] = None,
                              current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _escopo_estoque_cliente(current_user)
        if not _pode_ver_dono(conn, current_user, cliente_id):
            raise HTTPException(403, "Cliente não é seu.")
        ids = _dono_do_cliente(conn, cliente_id)[2]
        marc = ",".join("?" * len(ids))
        rows = conn.execute(f"""
            SELECT m.*, p.numero_pedido, p.status AS pedido_status, po.numero_pedido AS origem_numero,
                   COALESCE(NULLIF(TRIM(c.nome_fantasia),''), c.razao_social) AS unidade
            FROM estoque_cliente_mov m
            LEFT JOIN pedidos p ON p.id = m.pedido_id
            LEFT JOIN pedidos po ON po.id = m.origem_pedido_id
            JOIN pedidos_clientes c ON c.id = m.cliente_id
            WHERE m.cliente_id IN ({marc}) AND m.descricao = ? AND COALESCE(m.produto_id,0) = COALESCE(?,0)
            ORDER BY m.id DESC LIMIT 300
        """, ids + [descricao, produto_id]).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/estoque-cliente/entrega")
def criar_entrega_estoque_cliente(body: EntregaEstoqueIn, current_user: dict = Depends(get_current_user)):
    """Tira do estoque do cliente (ou da rede) e cria um pedido de entrega já pronto (status Produzido):
    segue o fluxo normal — embalagem → vendedor define frete/retirada → Expedição emite NF.
    body.cliente_id é QUEM RECEBE (numa rede, a unidade que retira)."""
    conn = get_conn()
    try:
        _escopo_estoque_cliente(current_user)
        if not _pode_ver_dono(conn, current_user, body.cliente_id):
            raise HTTPException(403, "Cliente não é seu.")
        itens = [i for i in body.itens if (i.quantidade or 0) > 0]
        if not itens:
            raise HTTPException(400, "Informe a quantidade de pelo menos um item.")
        cli = conn.execute("SELECT id, razao_social FROM pedidos_clientes WHERE id=?", (body.cliente_id,)).fetchone()
        if not cli:
            raise HTTPException(404, "Cliente não encontrado")
        for it in itens:
            saldo = _saldo_linha(conn, body.cliente_id, it.produto_id, it.descricao)
            if it.quantidade > saldo + 1e-9:
                raise HTTPException(400, f"Saldo insuficiente de {it.descricao}: tem {saldo:g}, pediu {it.quantidade:g}.")
        # Vendedor responsável: quem pediu (se vendedor) ou o do último pedido de estoque do cliente
        if current_user.get("role") == "comercial":
            vend_id, vend_nome = current_user["id"], _nome_usuario(current_user)
        else:
            ult = conn.execute("""SELECT p.vendedor_usuario_id, p.vendedor FROM pedidos p
                                  WHERE p.cliente_id=? AND p.vendedor_usuario_id IS NOT NULL
                                  ORDER BY COALESCE(p.para_estoque_cliente,0) DESC, p.id DESC LIMIT 1""",
                               (body.cliente_id,)).fetchone()
            vend_id = ult["vendedor_usuario_id"] if ult else None
            vend_nome = (ult["vendedor"] if ult else "") or ""
        seq = conn.execute("SELECT COUNT(*) FROM pedidos WHERE COALESCE(origem_estoque_cliente,0)=1").fetchone()[0] + 1
        numero = f"EST-{seq:04d}"
        while conn.execute("SELECT 1 FROM pedidos WHERE numero_pedido=?", (numero,)).fetchone():
            seq += 1
            numero = f"EST-{seq:04d}"
        usuario = _nome_usuario(current_user)
        cur = conn.cursor()
        cur.execute("""INSERT INTO pedidos (numero_pedido, cliente_id, prazo_entrega, vendedor, vendedor_usuario_id,
                       observacoes, status, origem_estoque_cliente)
                       VALUES (?, ?, date('now','localtime'), ?, ?, ?, 'produzido', 1)""",
                    (numero, body.cliente_id, vend_nome, vend_id,
                     ("Entrega do estoque do cliente. " + (body.observacao or "")).strip()))
        pid = cur.lastrowid
        avisos = []
        for it in itens:
            vu = conn.execute("""SELECT valor_unitario FROM estoque_cliente_mov
                                 WHERE cliente_id=? AND descricao=? AND COALESCE(produto_id,0)=COALESCE(?,0)
                                   AND tipo='entrada' ORDER BY id DESC LIMIT 1""",
                              (body.cliente_id, it.descricao, it.produto_id)).fetchone()
            cur.execute("""INSERT INTO pedidos_itens (pedido_id, produto_id, descricao, quantidade, unidade, status,
                           qtd_produzida, valor_unitario) VALUES (?, ?, ?, ?, 'un', 'produzido', ?, ?)""",
                        (pid, it.produto_id, it.descricao, it.quantidade, it.quantidade, (vu[0] if vu else 0) or 0))
            item_id = cur.lastrowid
            baixar_estoque_cliente(cur, body.cliente_id, it.produto_id, it.descricao, it.quantidade, pid, item_id,
                                   usuario=usuario, observacao=f"Entrega {numero}")
            a = _checar_minimo(conn, body.cliente_id, it.produto_id, it.descricao, usuario)
            if a:
                avisos.append(a)
        _marcar_usuario_hist(conn, pid, current_user)
        _checar_bloqueio_revenda(cur, pid, "produzido")
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'entrega_estoque_cliente', 'pedidos', ?, ?, '', '')""",
                     (usuario, pid, f"Entrega {numero} do estoque de {cli['razao_social']}"))
        conn.commit()
        return {"mensagem": f"Entrega {numero} criada. Ela segue para embalagem e frete.", "pedido_id": pid,
                "numero_pedido": numero, "avisos": avisos}
    finally:
        conn.close()


@router.post("/estoque-cliente/ajuste")
def ajustar_estoque_cliente(body: AjusteEstoqueClienteIn, current_user: dict = Depends(get_current_user)):
    """Baixa ou entrada manual (saldo inicial, perda, entrega feita por fora...)."""
    if not _pode_mexer_estoque_cliente(current_user):
        raise HTTPException(403, "Só o Gestor pode ajustar o estoque do cliente.")
    if not body.quantidade:
        raise HTTPException(400, "Informe a quantidade.")
    if not (body.observacao or "").strip():
        raise HTTPException(400, "Informe o motivo do ajuste.")
    conn = get_conn()
    try:
        if not conn.execute("SELECT 1 FROM pedidos_clientes WHERE id=?", (body.cliente_id,)).fetchone():
            raise HTTPException(404, "Cliente não encontrado")
        desc = _desc_estoque(body.descricao)
        if body.quantidade < 0:
            saldo = _saldo_linha(conn, body.cliente_id, body.produto_id, desc)
            if -body.quantidade > saldo + 1e-9:
                raise HTTPException(400, f"Saldo insuficiente: tem {saldo:g}.")
        conn.execute("""INSERT INTO estoque_cliente_mov (cliente_id, produto_id, descricao, tipo, quantidade, usuario, observacao,
                                                         vendedor_usuario_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                     (body.cliente_id, body.produto_id, desc, "baixa" if body.quantidade < 0 else "ajuste",
                      body.quantidade, _nome_usuario(current_user), body.observacao.strip(), body.vendedor_usuario_id))
        aviso = _checar_minimo(conn, body.cliente_id, body.produto_id, desc, _nome_usuario(current_user)) \
            if body.quantidade < 0 else None
        conn.commit()
        return {"mensagem": "Estoque do cliente atualizado", "avisos": [aviso] if aviso else []}
    finally:
        conn.close()


# ── Estoque mínimo e reposição ─────────────────────────────────────────────
class MinimoEstoqueIn(BaseModel):
    cliente_id: int                 # qualquer cliente do dono (numa rede, qualquer unidade)
    produto_id: Optional[int] = None
    descricao: str
    minimo: float = 0
    reposicao: float = 0


@router.post("/estoque-cliente/minimo")
def definir_minimo_estoque_cliente(body: MinimoEstoqueIn, current_user: dict = Depends(get_current_user)):
    """Vendedor ou gestor: estoque mínimo e quantidade de reposição de um item (por rede, ou por
    cliente sem rede). Mínimo 0 = sem controle. Se o saldo já estiver no mínimo, a reposição já fica pendente."""
    conn = get_conn()
    try:
        _escopo_estoque_cliente(current_user)
        if not _pode_ver_dono(conn, current_user, body.cliente_id):
            raise HTTPException(403, "Cliente não é seu.")
        if body.minimo < 0 or body.reposicao < 0:
            raise HTTPException(400, "Informe valores positivos.")
        if body.minimo > 0 and body.reposicao <= 0:
            raise HTTPException(400, "Informe a quantidade do pedido de reposição.")
        dono, rede, _ids = _dono_do_cliente(conn, body.cliente_id)
        desc = _desc_estoque(body.descricao)
        quem = _nome_usuario(current_user)
        if body.minimo <= 0:
            conn.execute("DELETE FROM estoque_cliente_minimo WHERE dono=? AND COALESCE(produto_id,0)=COALESCE(?,0) AND descricao=?",
                         (dono, body.produto_id, desc))
            aviso = None
        else:
            conn.execute("""INSERT INTO estoque_cliente_minimo (dono, produto_id, descricao, minimo, reposicao, atualizado_por, atualizado_em)
                            VALUES (?, ?, ?, ?, ?, ?, datetime('now','localtime'))
                            ON CONFLICT(dono, produto_id, descricao) DO UPDATE SET minimo=excluded.minimo,
                                reposicao=excluded.reposicao, atualizado_por=excluded.atualizado_por, atualizado_em=excluded.atualizado_em""",
                         (dono, body.produto_id, desc, body.minimo, body.reposicao, quem))
            if body.produto_id is None:   # UNIQUE não pega NULL: garante uma linha só
                conn.execute("""DELETE FROM estoque_cliente_minimo WHERE dono=? AND produto_id IS NULL AND descricao=?
                                AND id NOT IN (SELECT MAX(id) FROM estoque_cliente_minimo WHERE dono=? AND produto_id IS NULL AND descricao=?)""",
                             (dono, desc, dono, desc))
            aviso = _checar_minimo(conn, body.cliente_id, body.produto_id, desc, quem)
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'estoque_cliente_minimo', 'pedidos_clientes', ?, ?, '', ?)""",
                     (quem, body.cliente_id, f"{('Rede ' + rede) if rede else 'Cliente'} · {desc}",
                      f"mínimo {body.minimo:g} / reposição {body.reposicao:g}"))
        conn.commit()
        return {"mensagem": "Estoque mínimo salvo" if body.minimo > 0 else "Controle de mínimo desligado",
                "avisos": [aviso] if aviso else []}
    finally:
        conn.close()


class DecisaoReposicaoIn(BaseModel):
    quantidade: Optional[float] = None
    motivo: Optional[str] = ""


def _reposicao_para_decidir(conn, rid: int, current_user: dict):
    _escopo_estoque_cliente(current_user)
    r = conn.execute("SELECT * FROM estoque_cliente_reposicao WHERE id=?", (rid,)).fetchone()
    if not r:
        raise HTTPException(404, "Reposição não encontrada")
    if r["status"] != "pendente":
        raise HTTPException(400, "Esta reposição já foi decidida.")
    if not _pode_ver_dono(conn, current_user, r["cliente_id"]):
        raise HTTPException(403, "Cliente não é seu.")
    return r


@router.post("/estoque-cliente/reposicao/{rid}/aprovar")
def aprovar_reposicao(rid: int, body: DecisaoReposicaoIn, current_user: dict = Depends(get_current_user)):
    """Cria o pedido de reposição (REP-xxxx) marcado para o estoque do cliente, copiando cliente,
    vendedor, produto, descrição, preço e informações de produção do último pedido de estoque."""
    conn = get_conn()
    try:
        r = _reposicao_para_decidir(conn, rid, current_user)
        qtd = float(body.quantidade or r["quantidade"] or 0)
        if qtd <= 0:
            raise HTTPException(400, "Informe a quantidade.")
        mod = conn.execute("SELECT * FROM pedidos WHERE id=?", (r["origem_pedido_id"],)).fetchone() if r["origem_pedido_id"] else None
        item_mod = None
        if mod:
            for it in conn.execute("SELECT * FROM pedidos_itens WHERE pedido_id=? ORDER BY id", (mod["id"],)):
                if (it["produto_id"] or 0) == (r["produto_id"] or 0):
                    item_mod = it
                    if _desc_estoque(it["descricao"]) == r["descricao"]:
                        break
        seq = conn.execute("SELECT COUNT(*) FROM pedidos WHERE numero_pedido LIKE 'REP-%'").fetchone()[0] + 1
        numero = f"REP-{seq:04d}"
        while conn.execute("SELECT 1 FROM pedidos WHERE numero_pedido=?", (numero,)).fetchone():
            seq += 1
            numero = f"REP-{seq:04d}"
        rede = _rede_do_cliente(conn, r["cliente_id"]) if r["dono"].startswith("R:") else None
        obs = (f"Reposição do estoque do cliente{(' · Rede ' + rede) if rede else ''}: saldo {_n_br(r['saldo'])} "
               f"chegou no mínimo {_n_br(r['minimo'])}.")
        if mod:
            obs += f" Mesma arte do pedido {mod['numero_pedido']}."
        quem = _nome_usuario(current_user)
        cur = conn.cursor()
        cur.execute("""INSERT INTO pedidos (numero_pedido, cliente_id, prazo_entrega, vendedor, vendedor_usuario_id,
                       observacoes, status, para_estoque_cliente)
                       VALUES (?, ?, '', ?, ?, ?, 'aberto', 1)""",
                    (numero, r["cliente_id"], (mod["vendedor"] if mod else None),
                     (mod["vendedor_usuario_id"] if mod else None), obs))
        pid = cur.lastrowid
        if mod and "info_observacao" in mod.keys() and mod["info_observacao"]:
            cur.execute("UPDATE pedidos SET info_observacao=?, info_atualizado_por=?, info_atualizado_em=datetime('now','localtime') WHERE id=?",
                        (mod["info_observacao"], quem, pid))
        cur.execute("""INSERT INTO pedidos_itens (pedido_id, produto_id, descricao, quantidade, unidade, valor_unitario,
                       desconto, qtd_produzida, status) VALUES (?,?,?,?,?,?,0,0,'aberto')""",
                    (pid, r["produto_id"], (item_mod["descricao"] if item_mod else r["descricao"]), qtd,
                     (item_mod["unidade"] if item_mod else "un") or "un",
                     (item_mod["valor_unitario"] if item_mod else 0) or 0))
        _marcar_usuario_hist(conn, pid, current_user)
        cur.execute("""UPDATE estoque_cliente_reposicao SET status='aprovada', pedido_id=?, quantidade=?,
                       decidido_por=?, decidido_em=datetime('now','localtime') WHERE id=?""", (pid, qtd, quem, rid))
        cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'aprovar_reposicao', 'pedidos', ?, ?, '', ?)""",
                    (quem, pid, f"Reposição {numero} · {r['descricao']}", f"{qtd:g}"))
        conn.commit()
        return {"mensagem": f"Pedido de reposição {numero} criado ({_n_br(qtd)} un) e enviado para a produção.",
                "pedido_id": pid, "numero_pedido": numero}
    finally:
        conn.close()


@router.post("/estoque-cliente/reposicao/{rid}/recusar")
def recusar_reposicao(rid: int, body: DecisaoReposicaoIn, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _reposicao_para_decidir(conn, rid, current_user)
        motivo = (body.motivo or "").strip()
        if len(motivo) < 3:
            raise HTTPException(400, "Informe o motivo.")
        conn.execute("""UPDATE estoque_cliente_reposicao SET status='recusada', motivo=?, decidido_por=?,
                        decidido_em=datetime('now','localtime') WHERE id=?""", (motivo, _nome_usuario(current_user), rid))
        conn.commit()
        return {"mensagem": "Reposição recusada. Ela volta a ser sugerida na próxima saída que deixar o saldo no mínimo."}
    finally:
        conn.close()


class ItemSaldoIn(BaseModel):
    produto_id: Optional[int] = None
    descricao: str
    quantidade: float


class SaldoLoteIn(BaseModel):
    cliente_id: int
    itens: List[ItemSaldoIn]
    observacao: Optional[str] = ""
    vendedor_usuario_id: Optional[int] = None


@router.post("/estoque-cliente/saldo-lote")
def saldo_lote_estoque_cliente(body: SaldoLoteIn, current_user: dict = Depends(get_current_user)):
    """Saldo inicial com vários produtos de uma vez para o mesmo cliente (tudo ou nada)."""
    if not _pode_mexer_estoque_cliente(current_user):
        raise HTTPException(403, "Só o Gestor pode lançar no estoque do cliente.")
    if not (body.observacao or "").strip():
        raise HTTPException(400, "Informe o motivo.")
    itens = [i for i in body.itens if (i.descricao or "").strip() and (i.quantidade or 0) > 0]
    if not itens:
        raise HTTPException(400, "Informe pelo menos um produto com quantidade.")
    conn = get_conn()
    try:
        if not conn.execute("SELECT 1 FROM pedidos_clientes WHERE id=?", (body.cliente_id,)).fetchone():
            raise HTTPException(404, "Cliente não encontrado")
        usuario = _nome_usuario(current_user)
        if body.vendedor_usuario_id:
            _definir_vendedor_cliente(conn, body.cliente_id, body.vendedor_usuario_id, usuario)
        for i in itens:
            conn.execute("""INSERT INTO estoque_cliente_mov (cliente_id, produto_id, descricao, tipo, quantidade, usuario,
                                                             observacao, vendedor_usuario_id)
                            VALUES (?, ?, ?, 'ajuste', ?, ?, ?, ?)""",
                         (body.cliente_id, i.produto_id, _desc_estoque(i.descricao), i.quantidade, usuario,
                          body.observacao.strip(), body.vendedor_usuario_id))
        conn.commit()
        total = sum(i.quantidade for i in itens)
        return {"mensagem": f"{len(itens)} produto(s) lançado(s) · {total:,.0f} un".replace(",", ".")}
    finally:
        conn.close()


class VendedorClienteIn(BaseModel):
    cliente_id: int
    vendedor_usuario_id: Optional[int] = None


@router.post("/estoque-cliente/vendedor")
def trocar_vendedor_estoque_cliente(body: VendedorClienteIn, current_user: dict = Depends(get_current_user)):
    """Gestor/Estoque: define qual vendedor cuida do estoque deste cliente (quem vê no portal Comercial)."""
    if not _pode_mexer_estoque_cliente(current_user):
        raise HTTPException(403, "Sem permissão.")
    conn = get_conn()
    try:
        cli = conn.execute("SELECT razao_social FROM pedidos_clientes WHERE id=?", (body.cliente_id,)).fetchone()
        if not cli:
            raise HTTPException(404, "Cliente não encontrado")
        nome_v = None
        if body.vendedor_usuario_id:
            v = conn.execute("SELECT nome FROM usuarios WHERE id=?", (body.vendedor_usuario_id,)).fetchone()
            if not v:
                raise HTTPException(404, "Vendedor não encontrado")
            nome_v = v["nome"]
        quem = _nome_usuario(current_user)
        _definir_vendedor_cliente(conn, body.cliente_id, body.vendedor_usuario_id, quem)
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'vendedor_estoque_cliente', 'pedidos_clientes', ?, ?, '', ?)""",
                     (quem, body.cliente_id, f"Estoque de {cli['razao_social']}: vendedor", nome_v or "sem vendedor"))
        conn.commit()
        return {"mensagem": f"Vendedor do estoque de {cli['razao_social']}: {nome_v or 'nenhum'}"}
    finally:
        conn.close()


@router.get("/estoque-cliente/vendedores")
def vendedores_estoque_cliente(current_user: dict = Depends(get_current_user)):
    """Para o saldo inicial: lista de vendedores e o vendedor do último pedido de cada cliente."""
    if not _pode_mexer_estoque_cliente(current_user):
        raise HTTPException(403, "Sem permissão.")
    conn = get_conn()
    try:
        vend = [dict(r) for r in conn.execute("""SELECT id, nome FROM usuarios
                 WHERE ativo = 1 AND (role = 'comercial' OR COALESCE(tambem_vendedor, 0) = 1) ORDER BY nome""")]
        ult = {r["cliente_id"]: r["vendedor_usuario_id"] for r in conn.execute("""
                 SELECT cliente_id, vendedor_usuario_id FROM pedidos
                 WHERE vendedor_usuario_id IS NOT NULL AND id IN (SELECT MAX(id) FROM pedidos
                   WHERE vendedor_usuario_id IS NOT NULL GROUP BY cliente_id)""")}
        return {"vendedores": vend, "ultimo_vendedor": ult}
    finally:
        conn.close()


class ExcluirEstoqueClienteIn(BaseModel):
    cliente_id: int
    produto_id: Optional[int] = None
    descricao: str
    motivo: str


@router.post("/estoque-cliente/excluir")
def excluir_item_estoque_cliente(body: ExcluirEstoqueClienteIn, current_user: dict = Depends(get_current_user)):
    """Gestor: tira o item do estoque do cliente (lançado errado, em dobro, já resolvido por fora).
    Não apaga nada: grava uma saída do saldo inteiro com o motivo — a linha some da lista e o
    histórico (📜) mostra quem excluiu, quando e por quê."""
    if current_user.get("role") != "gestor":
        raise HTTPException(403, "Só o gestor pode excluir item do estoque do cliente.")
    motivo = (body.motivo or "").strip()
    if len(motivo) < 3:
        raise HTTPException(400, "Informe o motivo da exclusão.")
    conn = get_conn()
    try:
        desc = _desc_estoque(body.descricao)
        saldo = _saldo_linha(conn, body.cliente_id, body.produto_id, desc)
        if abs(saldo) < 1e-9:
            raise HTTPException(400, "Este item já está zerado.")
        usuario = _nome_usuario(current_user)
        conn.execute("""INSERT INTO estoque_cliente_mov (cliente_id, produto_id, descricao, tipo, quantidade, usuario, observacao)
                        VALUES (?, ?, ?, 'exclusao', ?, ?, ?)""",
                     (body.cliente_id, body.produto_id, desc, -saldo, usuario, "Excluído pelo gestor: " + motivo))
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'excluir_estoque_cliente', 'pedidos_clientes', ?, ?, ?, '0')""",
                     (usuario, body.cliente_id, f"{desc}: {motivo}", f"{saldo:g}"))
        conn.commit()
        return {"mensagem": f"Item excluído do estoque do cliente ({saldo:g} un)."}
    finally:
        conn.close()


@router.put("/{id}/para-estoque")
def marcar_para_estoque(id: int, body: ParaEstoqueIn, current_user: dict = Depends(get_current_user)):
    """Marca/desmarca o pedido como produção para o estoque do cliente."""
    if current_user.get("role") == "comercial" or not (
            current_user.get("role") == "gestor"
            or verificar_permissao("producao", "criar", current_user)
            or verificar_permissao("pedidos", "editar", current_user)):
        raise HTTPException(403, "Sem permissão para alterar o destino do pedido.")
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, status, COALESCE(para_estoque_cliente,0) AS pe, COALESCE(origem_estoque_cliente,0) AS oe FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        if ped["oe"]:
            raise HTTPException(400, "Este pedido já é uma entrega do estoque do cliente.")
        if bool(ped["pe"]) == bool(body.ativo):
            return {"mensagem": "Sem alteração", "status": ped["status"]}
        if ped["status"] in STATUS_LIBERADOS + STATUS_CONCLUIDOS:
            raise HTTPException(400, "O pedido já foi liberado para a Expedição — não dá mais para mudar o destino.")
        if not body.ativo and ped["status"] == "em_estoque":
            neg = _estoque_ja_usado(conn, id)
            if neg:
                raise HTTPException(400, f"Parte deste estoque ({neg}) já foi entregue — não dá para desmarcar.")
        cur = conn.cursor()
        cur.execute("UPDATE pedidos SET para_estoque_cliente=? WHERE id=?", (1 if body.ativo else 0, id))
        novo = _recalc_status_pedido(cur, id)
        _marcar_usuario_hist(conn, id, current_user)
        conn.commit()
        return {"mensagem": "Pedido marcado para o estoque do cliente" if body.ativo else "Pedido volta para entrega normal",
                "status": novo}
    finally:
        conn.close()


def _sem_repetir_novidades(rows):
    """Um aviso por pedido/etapa (ex.: produzido e depois liberado da separação de revenda)."""
    vistos, out = set(), []
    for r in rows:
        k = (r["pedido_id"], r["status"])
        if k in vistos:
            continue
        vistos.add(k)
        out.append(dict(r))
    return out


@router.get("/meus")
def meus_pedidos(current_user: dict = Depends(get_current_user)):
    """Pedidos do vendedor logado: em andamento + concluídos nos últimos 15 dias,
    e as novidades (produzido / enviado / retirado) desde o último 'marcar como visto'."""
    conn = get_conn()
    try:
        uid = current_user["id"]
        desde = _vendedor_desde(conn)
        _flag_ca = corte_ano.sql_flag(conn, "p")
        rows = conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.status, p.status_desde, p.prazo_entrega,
                   {_flag_ca} AS proximo_ano,
                   p.transportadora, p.frete, p.previsao_entrega, p.retirada_prevista,
                   p.cotacao_enviada_em, p.cotacao_enviada_por, p.cotacao_numero, p.cliente_id, p.created_at,
                   COALESCE(p.para_estoque_cliente,0) AS para_estoque_cliente,
                   {_sql_cliente_novo('p')} AS cliente_novo,
                   (SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = p.id) AS total_itens,
                   (SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = p.id AND i.status = 'entregue') AS itens_entregues,
                   (SELECT COUNT(*) FROM pedidos_itens i LEFT JOIN estoque_produtos ep2 ON ep2.id = i.produto_id
                      LEFT JOIN estoque_categorias ec2 ON ec2.id = ep2.categoria_id
                     WHERE i.pedido_id = p.id AND (ec2.tipo IS NULL OR ec2.tipo != 'revenda')
                       AND (i.qtd_produzida > 0 OR i.status IN ('em_producao','produzido','entregue'))) AS itens_iniciados,
                   p.obs_vendedor, p.observacoes AS obs_pedido, p.nota_fiscal, p.data_despacho, p.data_entrega, p.envio_definido_em,
                   COALESCE(p.origem_estoque_cliente,0) AS origem_estoque_cliente,
                   CASE WHEN p.nf_arquivo IS NOT NULL AND p.nf_arquivo != '' THEN 1 ELSE 0 END AS tem_nf_pdf, p.nf_chave,
                   CASE WHEN p.arquivo_original IS NOT NULL AND p.arquivo_original != '' THEN 1 ELSE 0 END AS tem_original,
                   (SELECT COUNT(*) FROM pedidos_artes pa WHERE pa.pedido_id = p.id) AS tem_arte,
                   c.razao_social AS cliente_nome, c.nome_fantasia,
                   CAST(julianday('now','localtime') - julianday(p.status_desde) AS INTEGER) AS dias_na_etapa,
                   julianday(p.prazo_entrega) - julianday('now') AS dias_restantes,
                   {SQL_VALOR_PEDIDO} AS valor_total,
                   (SELECT COUNT(*) FROM pedidos_itens i
                      LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
                      LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
                     WHERE i.pedido_id = p.id AND ec.tipo = 'revenda'
                       AND (i.status IS NULL OR i.status != 'entregue')) AS revenda_pendentes,
                   {_sql_embalagem_pendente('p')} AS embalagem_pendentes
            FROM pedidos p
            JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE p.vendedor_usuario_id = ?
              AND (? = '' OR date(p.created_at) >= ?)
              AND (COALESCE(p.status,'aberto') NOT IN ('enviado','retirado','entregue')
                   -- Concluídos: só os com data real de despacho/entrega nos últimos 15 dias
                   -- (pedidos antigos sem data ficam só na lista geral)
                   OR COALESCE(NULLIF(p.data_entrega,''), NULLIF(p.data_despacho,'')) >= date('now','localtime','-15 days'))
            ORDER BY p.status_desde ASC, p.id ASC
        """, (uid, desde, desde)).fetchall()
        visto = conn.execute("SELECT meus_pedidos_visto_em FROM usuarios WHERE id=?", (uid,)).fetchone()
        visto_em = visto["meus_pedidos_visto_em"] if visto else None
        novidades = conn.execute(f"""
            SELECT h.id, h.status, h.em, h.usuario, p.id AS pedido_id, p.numero_pedido, p.nota_fiscal,
                   c.razao_social AS cliente_nome
            FROM pedidos_status_hist h
            JOIN pedidos p ON p.id = h.pedido_id
            JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE p.vendedor_usuario_id = ?
              AND (? = '' OR date(p.created_at) >= ?)
              AND h.status IN ('produzido','enviado','retirado','em_estoque')
              AND NOT (h.status = 'produzido' AND p.status = 'produzido'
                       AND ({_sql_revenda_pendente('p')} + {_sql_embalagem_pendente('p')}) > 0)
              AND h.em > COALESCE(?, datetime('now','localtime','-3 days'))
            ORDER BY h.id DESC
            LIMIT 30
        """, (uid, desde, desde, visto_em)).fetchall()
        return {
            "pedidos": [dict(r) for r in rows],
            "novidades": _sem_repetir_novidades(novidades),
            "visto_em": visto_em,
            "mostrar_desde": desde,
            "prazos": _prazos_parados(conn),
        }
    finally:
        conn.close()


# ─── PORTAL DO VENDEDOR: histórico por mês, busca, "Meu mês", ficha do cliente ─
# O que é TRABALHO (pendente) vem do /meus; o HISTÓRICO vem por mês e por página,
# direto do servidor — a tela não precisa mais baixar todos os pedidos de uma vez.

STATUS_CONCL_SQL = "('enviado','retirado','entregue')"
SQL_DATA_CONCL = "COALESCE(NULLIF(p.data_entrega,''), NULLIF(p.data_despacho,''))"


def _mes_ok(mes: str) -> str:
    mes = (mes or "").strip()[:7]
    if len(mes) == 7 and mes[4] == "-" and mes[:4].isdigit() and mes[5:].isdigit():
        return mes
    return datetime.date.today().strftime("%Y-%m")


def _mes_anterior(mes: str) -> str:
    a, m = int(mes[:4]), int(mes[5:7])
    return f"{a - 1}-12" if m == 1 else f"{a}-{m - 1:02d}"


def _mes_somar(mes: str, n: int) -> str:
    a, m = int(mes[:4]), int(mes[5:7]) - 1 + n
    return f"{a + m // 12}-{m % 12 + 1:02d}"


def _campos_pedido_vendedor() -> str:
    return f"""p.id, p.numero_pedido, p.status, p.status_desde, p.prazo_entrega, p.transportadora, p.frete,
        p.previsao_entrega, p.retirada_prevista, p.cotacao_enviada_em, p.cotacao_numero, p.obs_vendedor, p.nota_fiscal,
        p.data_despacho, p.data_entrega, p.created_at, p.cliente_id,
        COALESCE(p.origem_estoque_cliente,0) AS origem_estoque_cliente,
        COALESCE(p.para_estoque_cliente,0) AS para_estoque_cliente,
        COALESCE(p.revenda_bloqueado,0) AS revenda_bloqueado,
        CASE WHEN p.nf_arquivo IS NOT NULL AND p.nf_arquivo != '' THEN 1 ELSE 0 END AS tem_nf_pdf, p.nf_chave,
        CASE WHEN p.arquivo_original IS NOT NULL AND p.arquivo_original != '' THEN 1 ELSE 0 END AS tem_original,
                   (SELECT COUNT(*) FROM pedidos_artes pa WHERE pa.pedido_id = p.id) AS tem_arte,
        c.razao_social AS cliente_nome, c.nome_fantasia,
        CAST(julianday('now','localtime') - julianday(p.status_desde) AS INTEGER) AS dias_na_etapa,
        julianday(p.prazo_entrega) - julianday('now') AS dias_restantes,
        {SQL_VALOR_PEDIDO} AS valor_total,
        {_sql_cliente_novo('p')} AS cliente_novo,
        (SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = p.id) AS total_itens,
        (SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = p.id AND i.status = 'entregue') AS itens_entregues,
        (SELECT COUNT(*) FROM pedidos_itens i WHERE i.pedido_id = p.id
            AND (i.qtd_produzida > 0 OR i.status IN ('em_producao','produzido','entregue'))) AS itens_iniciados"""


@router.get("/meus/historico")
def meus_historico(modo: str = "todos", mes: str = "", status: str = "", pagina: int = 1, por_pagina: int = 15,
                   current_user: dict = Depends(get_current_user)):
    """modo=concluidos → concluídos no mês (data de saída/entrega);
    modo=todos → lançados no mês, ou mes=3m: últimos 3 meses (com resumo por mês).
    Pedidos mais antigos que isso ficam no 'arquivo': escolhendo o mês ou pela busca."""
    uid = current_user["id"]
    pagina = max(1, int(pagina or 1))
    por_pagina = min(100, max(5, int(por_pagina or 15)))
    conn = get_conn()
    try:
        if modo == "concluidos":
            mes = _mes_ok(mes)
            data_ref = SQL_DATA_CONCL
            where = f"p.vendedor_usuario_id = ? AND p.status IN {STATUS_CONCL_SQL} AND substr({data_ref},1,7) = ?"
            params = [uid, mes]
        else:
            data_ref = "date(p.created_at)"
            if (mes or "3m") == "3m":
                ini = _mes_somar(datetime.date.today().strftime("%Y-%m"), -2) + "-01"
                where = "p.vendedor_usuario_id = ? AND date(p.created_at) >= ?"
                params = [uid, ini]
                mes = "3m"
            else:
                mes = _mes_ok(mes)
                where = "p.vendedor_usuario_id = ? AND substr(p.created_at,1,7) = ?"
                params = [uid, mes]
            if status:
                where += " AND COALESCE(p.status,'aberto') = ?"
                params.append(status)
        base = f"FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id WHERE {where}"
        grupos = [dict(r) for r in conn.execute(f"""
            SELECT substr({data_ref},1,7) AS mes, COUNT(*) AS qtd, SUM({SQL_VALOR_PEDIDO}) AS valor
            {base} GROUP BY substr({data_ref},1,7) ORDER BY 1 DESC""", params).fetchall()]
        total = sum(g["qtd"] for g in grupos)
        itens = [dict(r) for r in conn.execute(f"""
            SELECT {_campos_pedido_vendedor()}, substr({data_ref},1,10) AS data_ref
            {base} ORDER BY {data_ref} DESC, p.id DESC LIMIT ? OFFSET ?""",
            params + [por_pagina, (pagina - 1) * por_pagina]).fetchall()]
        remessas = []
        if modo == "concluidos":
            try:
                from rotas.remessas import _listar_remessas
                remessas = _listar_remessas(conn, """p.vendedor_usuario_id = ? AND r.status IN ('enviado','retirado')
                    AND substr(COALESCE(r.data_despacho, r.concluido_em, r.criado_em),1,7) = ?""", (uid, mes))
            except Exception:
                remessas = []
        return {"modo": modo, "mes": mes, "pagina": pagina, "por_pagina": por_pagina, "total": total,
                "valor_total": sum((g["valor"] or 0) for g in grupos), "grupos": grupos,
                "itens": itens, "remessas": remessas}
    finally:
        conn.close()


@router.get("/meus/busca")
def meus_busca(q: str = "", current_user: dict = Depends(get_current_user)):
    """Busca do topo do portal: nº do pedido, cliente ou NF, em QUALQUER mês (inclusive o arquivo)."""
    q = (q or "").strip()
    if len(q) < 2:
        return {"itens": [], "remessas": []}
    uid = current_user["id"]
    like = f"%{q}%"
    conn = get_conn()
    try:
        itens = [dict(r) for r in conn.execute(f"""
            SELECT {_campos_pedido_vendedor()}
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE p.vendedor_usuario_id = ?
              AND (p.numero_pedido LIKE ? OR c.razao_social LIKE ? OR c.nome_fantasia LIKE ? OR p.nota_fiscal LIKE ?)
            ORDER BY p.id DESC LIMIT 60""", (uid, like, like, like, like)).fetchall()]
        try:
            from rotas.remessas import _listar_remessas
            remessas = _listar_remessas(conn, """p.vendedor_usuario_id = ? AND r.status != 'cancelada'
                AND (p.numero_pedido LIKE ? OR c.razao_social LIKE ? OR r.nota_fiscal LIKE ?)""", (uid, like, like, like))[:30]
        except Exception:
            remessas = []
        return {"itens": itens, "remessas": remessas}
    finally:
        conn.close()


def _numeros_mes(conn, uid, mes: str) -> dict:
    """Vendido (lançado), produzido, faturado (saiu) e clientes novos de um vendedor no mês."""
    v = conn.execute(f"""SELECT COUNT(*) AS qtd, COALESCE(SUM({SQL_VALOR_PEDIDO}),0) AS valor,
                                COALESCE(SUM({_sql_cliente_novo('p')}),0) AS novos
                         FROM pedidos p WHERE p.vendedor_usuario_id = ? AND COALESCE(p.origem_estoque_cliente,0) = 0
                           AND substr(p.created_at,1,7) = ?""", (uid, mes)).fetchone()
    pr = conn.execute(f"""SELECT COUNT(*) AS qtd, COALESCE(SUM({SQL_VALOR_PEDIDO}),0) AS valor FROM pedidos p
                          WHERE p.vendedor_usuario_id = ? AND COALESCE(p.origem_estoque_cliente,0) = 0
                            AND p.id IN (SELECT h.pedido_id FROM pedidos_status_hist h
                                         WHERE h.status IN ('produzido','em_estoque') AND substr(h.em,1,7) = ?)""",
                       (uid, mes)).fetchone()
    f = conn.execute(f"""SELECT COUNT(*) AS qtd, COALESCE(SUM({SQL_VALOR_PEDIDO}),0) AS valor FROM pedidos p
                         WHERE p.vendedor_usuario_id = ? AND p.status IN {STATUS_CONCL_SQL}
                           AND substr({SQL_DATA_CONCL},1,7) = ?""", (uid, mes)).fetchone()
    return {"mes": mes, "vendido": {"qtd": v["qtd"], "valor": v["valor"]}, "clientes_novos": v["novos"],
            "produzido": {"qtd": pr["qtd"], "valor": pr["valor"]}, "faturado": {"qtd": f["qtd"], "valor": f["valor"]}}


@router.get("/meus/mes")
def meu_mes(mes: str = "", current_user: dict = Depends(get_current_user)):
    """Card 'Meu mês' do vendedor: números do mês e do mês anterior, e os clientes novos."""
    mes = _mes_ok(mes)
    uid = current_user["id"]
    conn = get_conn()
    try:
        novos = [dict(r) for r in conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.created_at, p.status, p.cliente_id, c.razao_social AS cliente_nome,
                   {SQL_VALOR_PEDIDO} AS valor_total
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            WHERE p.vendedor_usuario_id = ? AND substr(p.created_at,1,7) = ? AND {_sql_cliente_novo('p')} = 1
            ORDER BY p.created_at DESC""", (uid, mes)).fetchall()]
        return {"atual": _numeros_mes(conn, uid, mes), "anterior": _numeros_mes(conn, uid, _mes_anterior(mes)),
                "novos": novos}
    finally:
        conn.close()


@router.get("/clientes/{cid}/ficha")
def ficha_cliente(cid: int, current_user: dict = Depends(get_current_user)):
    """Histórico do cliente: pedidos, totais e o estoque guardado. O vendedor vê só os pedidos dele."""
    conn = get_conn()
    try:
        cli = conn.execute("SELECT * FROM pedidos_clientes WHERE id=?", (cid,)).fetchone()
        if not cli:
            raise HTTPException(404, "Cliente não encontrado")
        where, params = "p.cliente_id = ?", [cid]
        if current_user.get("role") == "comercial":
            where += " AND p.vendedor_usuario_id = ?"
            params.append(current_user["id"])
        peds = [dict(r) for r in conn.execute(f"""
            SELECT {_campos_pedido_vendedor()}, uv.nome AS vendedor_nome
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE {where} ORDER BY p.created_at DESC, p.id DESC LIMIT 300""", params).fetchall()]
        vendas = [p for p in peds if not p["origem_estoque_cliente"]]
        datas = sorted(str(p["created_at"] or "")[:10] for p in vendas if p["created_at"])
        total = sum(p["valor_total"] or 0 for p in vendas)
        estoque = []
        try:
            _ids_e = _dono_do_cliente(conn, cid)[2]     # cliente de rede: o estoque é da rede
            estoque = [dict(r) for r in conn.execute(f"""
                SELECT descricao, produto_id, SUM(quantidade) AS saldo FROM estoque_cliente_mov
                WHERE cliente_id IN ({",".join("?" * len(_ids_e))}) GROUP BY produto_id, descricao HAVING SUM(quantidade) > 0
                ORDER BY descricao""", _ids_e).fetchall()]
        except Exception:
            pass
        c = dict(cli)
        return {"cliente": {k: c.get(k) for k in ("id", "razao_social", "nome_fantasia", "cnpj", "cidade", "uf",
                                                    "telefone", "email", "contato")},
                "resumo": {"pedidos": len(vendas), "valor_total": total, "ticket_medio": (total / len(vendas)) if vendas else 0,
                           "primeiro": datas[0] if datas else None, "ultimo": datas[-1] if datas else None},
                "pedidos": peds, "estoque": estoque}
    finally:
        conn.close()


def _rede_nome(v) -> Optional[str]:
    """Nome da rede padronizado: sem espaços sobrando; vazio = sem rede."""
    v = " ".join(str(v or "").split())
    return v or None


@router.get("/redes")
def listar_redes(current_user: dict = Depends(get_current_user)):
    """Redes cadastradas (clientes com várias unidades) e quantas unidades cada uma tem."""
    conn = get_conn()
    try:
        return [dict(r) for r in conn.execute("""
            SELECT rede, COUNT(*) AS unidades FROM pedidos_clientes
            WHERE ativo = 1 AND COALESCE(TRIM(rede),'') <> ''
            GROUP BY rede COLLATE NOCASE ORDER BY rede COLLATE NOCASE""").fetchall()]
    finally:
        conn.close()


@router.get("/redes/sugestao")
def sugerir_rede(termo: str, current_user: dict = Depends(get_current_user)):
    """Unidades que PARECEM ser da rede: o termo no nome, no e-mail, nas observações
    dos pedidos ou no nome do cliente no SAC. O gestor confirma antes de gravar."""
    termo = " ".join((termo or "").split())
    if len(termo) < 3:
        raise HTTPException(400, "Digite pelo menos 3 letras do nome da rede")
    like = f"%{termo}%"
    conn = get_conn()
    try:
        motivos = {}
        def marca(sql, params, motivo):
            for (cid,) in conn.execute(sql, params).fetchall():
                if cid:
                    motivos.setdefault(cid, [])
                    if motivo not in motivos[cid]:
                        motivos[cid].append(motivo)
        marca("SELECT id FROM pedidos_clientes WHERE ativo=1 AND (razao_social LIKE ? OR nome_fantasia LIKE ?)", [like, like], "nome")
        marca("SELECT id FROM pedidos_clientes WHERE ativo=1 AND rede LIKE ?", [like], "já está na rede")
        marca("SELECT id FROM pedidos_clientes WHERE ativo=1 AND email LIKE ?", [like], "e-mail")
        marca("SELECT DISTINCT cliente_id FROM pedidos WHERE observacoes LIKE ? OR info_observacao LIKE ?", [like, like], "observação do pedido")
        try:
            marca("""SELECT DISTINCT pe.cliente_id FROM sac_vendas s JOIN pedidos pe ON pe.id = s.pedido_id
                     WHERE s.cliente LIKE ?""", [like], "nome no SAC")
        except Exception:
            pass
        if not motivos:
            return {"termo": termo, "clientes": []}
        marc = ",".join("?" * len(motivos))
        out = []
        for r in conn.execute(f"""
            SELECT c.id, c.razao_social, c.nome_fantasia, c.cnpj, c.cidade, c.uf, c.email, c.rede,
                   (SELECT COUNT(*) FROM pedidos p WHERE p.cliente_id = c.id) AS pedidos,
                   (SELECT MAX(p.numero_pedido) FROM pedidos p WHERE p.cliente_id = c.id) AS ultimo_pedido
            FROM pedidos_clientes c WHERE c.ativo = 1 AND c.id IN ({marc})
            ORDER BY c.razao_social""", list(motivos)).fetchall():
            d = dict(r)
            d["motivos"] = motivos.get(d["id"], [])
            # forte = nome/e-mail/nome no SAC/já na rede; fraco = só observação do pedido (pode ser outro cliente citado)
            d["forte"] = any(m in ("nome", "e-mail", "nome no SAC", "já está na rede") for m in d["motivos"])
            out.append(d)
        return {"termo": termo, "clientes": out}
    finally:
        conn.close()


class RedeCnpjsIn(BaseModel):
    texto: str   # CNPJs/CPFs colados (um por linha, com ou sem pontuação)


@router.post("/redes/por-cnpj")
def rede_por_cnpj(body: RedeCnpjsIn, current_user: dict = Depends(get_current_user)):
    """Acha os clientes cadastrados a partir de uma lista de CNPJs/CPFs colada pelo gestor
    (ex.: a lista de documentos das unidades Calebito). Devolve os encontrados e os que
    não têm cadastro no sistema."""
    import re as _re
    docs, vistos = [], set()
    for bruto in _re.split(r"[\n;,\t]+|\s{2,}", body.texto or ""):
        d = _re.sub(r"\D", "", bruto)
        if len(d) in (13, 10):          # zero da frente perdido na planilha
            d = "0" + d
        if len(d) in (11, 14) and d not in vistos:
            vistos.add(d)
            docs.append((bruto.strip(), d))
    if not docs:
        raise HTTPException(400, "Nenhum CNPJ ou CPF válido no texto")
    conn = get_conn()
    try:
        por_doc = {}
        for r in conn.execute("""
            SELECT c.id, c.razao_social, c.nome_fantasia, c.cnpj, c.cidade, c.uf, c.email, c.rede,
                   (SELECT COUNT(*) FROM pedidos p WHERE p.cliente_id = c.id) AS pedidos,
                   (SELECT MAX(p.numero_pedido) FROM pedidos p WHERE p.cliente_id = c.id) AS ultimo_pedido
            FROM pedidos_clientes c WHERE c.ativo = 1 AND COALESCE(c.cnpj,'') <> ''""").fetchall():
            d = "".join(ch for ch in str(r["cnpj"]) if ch.isdigit())
            if len(d) in (13, 10):      # cadastro salvo sem o zero da frente
                d = "0" + d
            if d:
                por_doc.setdefault(d, []).append(dict(r))
        achados, faltando, ids = [], [], set()
        for bruto, d in docs:
            lst = por_doc.get(d, [])
            if not lst:
                faltando.append(bruto)
            for c in lst:
                if c["id"] not in ids:
                    ids.add(c["id"])
                    achados.append({**c, "motivos": ["CNPJ da lista"], "forte": True})
        return {"clientes": sorted(achados, key=lambda c: c["razao_social"] or ""), "nao_encontrados": faltando,
                "total_lista": len(docs)}
    finally:
        conn.close()


class RedeDefinirIn(BaseModel):
    rede: str
    cliente_ids: List[int] = []      # ficam na rede
    remover_ids: List[int] = []      # saem da rede


@router.post("/redes/definir")
def definir_rede(body: RedeDefinirIn, current_user: dict = Depends(get_current_user)):
    """Grava quais clientes são unidades da rede. Quem edita clientes pode usar."""
    if current_user.get("role") != "gestor" and not verificar_permissao("pedidos", "editar", current_user):
        raise HTTPException(403, "Sem permissão para editar clientes")
    rede = _rede_nome(body.rede)
    if not rede:
        raise HTTPException(400, "Informe o nome da rede")
    conn = get_conn()
    try:
        for cid in set(body.cliente_ids):
            conn.execute("UPDATE pedidos_clientes SET rede=? WHERE id=?", (rede, cid))
        for cid in set(body.remover_ids) - set(body.cliente_ids):
            conn.execute("UPDATE pedidos_clientes SET rede=NULL WHERE id=? AND rede = ? COLLATE NOCASE", (cid, rede))
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM pedidos_clientes WHERE ativo=1 AND rede = ? COLLATE NOCASE", (rede,)).fetchone()[0]
        return {"mensagem": f"Rede {rede}: {n} unidade(s)", "rede": rede, "unidades": n}
    finally:
        conn.close()


def _producao_clientes(conn, ids, ini, fim, current_user):
    """Lançamentos da Produção Diária (pela data da produção) dos pedidos destes clientes."""
    filtro_vend, pv = "", []
    if current_user.get("role") == "comercial":
        filtro_vend, pv = " AND pe.vendedor_usuario_id = ?", [current_user["id"]]
    marc = ",".join("?" * len(ids))
    lanc = [dict(r) for r in conn.execute(f"""
        SELECT pd.id AS lancamento_id, pd.data, pe.id AS pedido_id, pe.numero_pedido,
               pe.cliente_id, COALESCE(NULLIF(TRIM(cl.nome_fantasia),''), cl.razao_social) AS unidade,
               col.nome AS operador, m.nome AS maquina,
               COALESCE(pdi.produto_estoque_id, pd.produto_estoque_id) AS produto_id,
               COALESCE(ep.nome, '(produto não informado)') AS produto,
               CASE WHEN pdi.id IS NULL THEN pd.producao ELSE pdi.quantidade END AS quantidade
        FROM producao_diaria pd
        JOIN pedidos pe ON pe.numero_pedido = TRIM(pd.pedido_numero)
        JOIN pedidos_clientes cl ON cl.id = pe.cliente_id
        LEFT JOIN producao_diaria_itens pdi ON pdi.producao_diaria_id = pd.id
        LEFT JOIN estoque_produtos ep ON ep.id = COALESCE(pdi.produto_estoque_id, pd.produto_estoque_id)
        LEFT JOIN colaboradores col ON col.id = pd.colaborador_id
        LEFT JOIN maquinas m ON m.id = pd.maquina_id
        WHERE pe.cliente_id IN ({marc}) AND date(pd.data) BETWEEN date(?) AND date(?){filtro_vend}
        ORDER BY pd.data, pe.numero_pedido, pd.id""", list(ids) + [ini, fim] + pv).fetchall()]
    for l in lanc:
        l["quantidade"] = float(l["quantidade"] or 0)
    return lanc


@router.get("/producao-clientes")
def producao_por_cliente(cid: Optional[int] = None, rede: Optional[str] = None, incluir_rede: bool = True,
                         ini: Optional[str] = None, fim: Optional[str] = None,
                         current_user: dict = Depends(get_current_user)):
    """Produção de um cliente — ou de todas as unidades da rede dele — num período, pela
    DATA DA PRODUÇÃO (lançamentos ligados aos pedidos pelo número do pedido).
    Também lista os pedidos do período SEM produção lançada, para conferência.
    O vendedor (Comercial) vê só os pedidos dele."""
    from datetime import date
    hoje = date.today()
    ini = (ini or hoje.replace(day=1).isoformat())[:10]
    fim = (fim or hoje.isoformat())[:10]
    if fim < ini:
        ini, fim = fim, ini
    conn = get_conn()
    try:
        cli = None
        if cid:
            cli = conn.execute("SELECT id, razao_social, nome_fantasia, cnpj, cidade, uf, rede FROM pedidos_clientes WHERE id=?",
                               (cid,)).fetchone()
            if not cli:
                raise HTTPException(404, "Cliente não encontrado")
            cli = dict(cli)
            if incluir_rede and _rede_nome(cli.get("rede")):
                rede = cli["rede"]
            else:
                rede = None
        rede = _rede_nome(rede)
        if rede:
            unidades = [dict(r) for r in conn.execute("""
                SELECT id, razao_social, nome_fantasia, cnpj, cidade, uf FROM pedidos_clientes
                WHERE ativo = 1 AND rede = ? COLLATE NOCASE ORDER BY razao_social""", (rede,)).fetchall()]
            if cid and not any(u["id"] == cid for u in unidades):
                unidades.append({k: cli[k] for k in ("id", "razao_social", "nome_fantasia", "cnpj", "cidade", "uf")})
            if not unidades:
                raise HTTPException(404, "Rede sem unidades")
        elif cli:
            unidades = [{k: cli[k] for k in ("id", "razao_social", "nome_fantasia", "cnpj", "cidade", "uf")}]
        else:
            raise HTTPException(400, "Escolha o cliente ou a rede")
        ids = [u["id"] for u in unidades]
        lanc = _producao_clientes(conn, ids, ini, fim, current_user)

        por_produto, por_pedido, por_unid, dias = {}, {}, {}, set()
        for l in lanc:
            dias.add(str(l["data"])[:10])
            g = por_produto.setdefault(l["produto"], {"produto": l["produto"], "quantidade": 0.0, "pedidos": set()})
            g["quantidade"] += l["quantidade"]
            g["pedidos"].add(l["numero_pedido"])
            por_pedido[l["pedido_id"]] = por_pedido.get(l["pedido_id"], 0.0) + l["quantidade"]
            u = por_unid.setdefault(l["cliente_id"], {"quantidade": 0.0, "pedidos": set()})
            u["quantidade"] += l["quantidade"]
            u["pedidos"].add(l["numero_pedido"])

        sql_ped = """
            SELECT p.id, p.numero_pedido, p.created_at, p.status, p.cliente_id,
                   COALESCE(NULLIF(TRIM(cl.nome_fantasia),''), cl.razao_social) AS unidade,
                   (SELECT COALESCE(SUM(i.quantidade),0) FROM pedidos_itens i
                     LEFT JOIN estoque_produtos e2 ON e2.id = i.produto_id
                     LEFT JOIN estoque_categorias c2 ON c2.id = e2.categoria_id
                     WHERE i.pedido_id = p.id AND COALESCE(c2.tipo,'') <> 'revenda') AS qtd_pedida,
                   (SELECT COALESCE(SUM(i.qtd_produzida),0) FROM pedidos_itens i
                     LEFT JOIN estoque_produtos e3 ON e3.id = i.produto_id
                     LEFT JOIN estoque_categorias c3 ON c3.id = e3.categoria_id
                     WHERE i.pedido_id = p.id AND COALESCE(c3.tipo,'') <> 'revenda') AS qtd_produzida_total
            FROM pedidos p JOIN pedidos_clientes cl ON cl.id = p.cliente_id """
        pedidos = []
        if por_pedido:
            marc = ",".join("?" * len(por_pedido))
            for r in conn.execute(sql_ped + f"WHERE p.id IN ({marc}) ORDER BY p.numero_pedido", list(por_pedido)).fetchall():
                d = dict(r)
                d["data_pedido"] = str(d.pop("created_at") or "")[:10]
                d["produzido_periodo"] = por_pedido[d["id"]]
                pedidos.append(d)

        # Pedidos lançados no período que NÃO têm nenhuma produção lançada com o número deles
        # (produzido sem lançamento, ou lançado com outro número) — para conferência.
        filtro_vend, pv = "", []
        if current_user.get("role") == "comercial":
            filtro_vend, pv = " AND p.vendedor_usuario_id = ?", [current_user["id"]]
        marc = ",".join("?" * len(ids))
        sem_lanc = []
        for r in conn.execute(sql_ped + f"""
                WHERE p.cliente_id IN ({marc}) AND date(p.created_at) BETWEEN date(?) AND date(?)
                  AND p.status NOT IN ('cancelado','orcamento')
                  AND COALESCE(p.origem_estoque_cliente,0) = 0{filtro_vend}
                  AND NOT EXISTS (SELECT 1 FROM producao_diaria pd WHERE TRIM(pd.pedido_numero) = p.numero_pedido)
                ORDER BY p.numero_pedido""", ids + [ini, fim] + pv).fetchall():
            d = dict(r)
            d["data_pedido"] = str(d.pop("created_at") or "")[:10]
            if float(d.get("qtd_pedida") or 0) > 0:
                sem_lanc.append(d)

        unid_out = []
        for u in unidades:
            x = por_unid.get(u["id"])
            unid_out.append({**u, "quantidade": x["quantidade"] if x else 0.0, "pedidos": len(x["pedidos"]) if x else 0})
        unid_out.sort(key=lambda u: (-u["quantidade"], u["razao_social"] or ""))
        prods = sorted(({"produto": g["produto"], "quantidade": g["quantidade"], "pedidos": len(g["pedidos"])}
                        for g in por_produto.values()), key=lambda g: -g["quantidade"])
        return {
            "cliente": cli, "rede": rede, "ini": ini, "fim": fim, "unidades": unid_out,
            "resumo": {"total": sum(l["quantidade"] for l in lanc), "pedidos": len(por_pedido),
                       "dias": len(dias), "lancamentos": len({l["lancamento_id"] for l in lanc}),
                       "unidades": len(unidades), "unidades_com_producao": len(por_unid)},
            "por_produto": prods, "pedidos": pedidos, "lancamentos": lanc, "sem_lancamento": sem_lanc,
        }
    finally:
        conn.close()


@router.get("/clientes/{cid}/producao")
def producao_do_cliente(cid: int, ini: Optional[str] = None, fim: Optional[str] = None, incluir_rede: bool = True,
                        current_user: dict = Depends(get_current_user)):
    return producao_por_cliente(cid=cid, incluir_rede=incluir_rede, ini=ini, fim=fim, current_user=current_user)


@router.get("/clientes-novos")
def clientes_novos(mes: str = "", current_user: dict = Depends(get_current_user)):
    """Painel do Gestor: clientes que fizeram o PRIMEIRO pedido no mês, por vendedor, e a série dos últimos 6 meses."""
    if current_user.get("role") != "gestor" and not verificar_permissao("pedidos", "ver", current_user):
        raise HTTPException(403, "Sem permissão")
    mes = _mes_ok(mes)
    so_meus = current_user.get("role") == "comercial"
    filtro = " AND p.vendedor_usuario_id = ?" if so_meus else ""
    extra = [current_user["id"]] if so_meus else []
    conn = get_conn()
    try:
        lista = [dict(r) for r in conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.created_at, p.status, p.cliente_id, c.razao_social AS cliente_nome,
                   c.cidade, c.uf, COALESCE(uv.nome, p.vendedor, '—') AS vendedor_nome, {SQL_VALOR_PEDIDO} AS valor_total
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE substr(p.created_at,1,7) = ? AND {_sql_cliente_novo('p')} = 1 {filtro}
            ORDER BY p.created_at DESC""", [mes] + extra).fetchall()]
        por_vendedor = {}
        for x in lista:
            v = por_vendedor.setdefault(x["vendedor_nome"], {"vendedor": x["vendedor_nome"], "qtd": 0, "valor": 0})
            v["qtd"] += 1
            v["valor"] += x["valor_total"] or 0
        ini = _mes_somar(mes, -5)
        serie_rows = {r["mes"]: r["qtd"] for r in conn.execute(f"""
            SELECT substr(p.created_at,1,7) AS mes, COUNT(*) AS qtd FROM pedidos p
            WHERE substr(p.created_at,1,7) BETWEEN ? AND ? AND {_sql_cliente_novo('p')} = 1 {filtro}
            GROUP BY 1""", [ini, mes] + extra).fetchall()}
        serie = [{"mes": _mes_somar(ini, k), "qtd": serie_rows.get(_mes_somar(ini, k), 0)} for k in range(6)]
        return {"mes": mes, "clientes": lista, "por_vendedor": sorted(por_vendedor.values(), key=lambda v: -v["qtd"]),
                "serie": serie}
    finally:
        conn.close()


# ─── LIMPEZA DE PEDIDOS ANTIGOS (Gestor) ─────────────────────────────────────
# Pedidos de antes do sistema que ficaram parados no meio do fluxo: o Gestor marca em lote como entregues.

class LimpezaIn(BaseModel):
    ids: List[int]
    data_entrega: Optional[str] = ""


@router.get("/limpeza/candidatos")
def limpeza_candidatos(antes: str = "", current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "gestor":
        raise HTTPException(403, "Só o Gestor faz a limpeza de pedidos antigos")
    conn = get_conn()
    try:
        antes = (antes or "").strip()[:10] or _vendedor_desde(conn) or datetime.date.today().isoformat()
        rows = conn.execute(f"""
            SELECT p.id, p.numero_pedido, p.status, p.created_at, p.status_desde, c.razao_social AS cliente_nome,
                   COALESCE(uv.nome, p.vendedor, '—') AS vendedor_nome, {SQL_VALOR_PEDIDO} AS valor_total,
                   CAST(julianday('now','localtime') - julianday(p.status_desde) AS INTEGER) AS dias_na_etapa
            FROM pedidos p JOIN pedidos_clientes c ON c.id = p.cliente_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE COALESCE(p.status,'aberto') NOT IN ('enviado','retirado','entregue','em_estoque')
              AND date(p.created_at) < ?
            ORDER BY p.created_at ASC LIMIT 1000""", (antes,)).fetchall()
        return {"antes": antes, "pedidos": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.post("/limpeza/marcar-entregue")
def limpeza_marcar_entregue(body: LimpezaIn, current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "gestor":
        raise HTTPException(403, "Só o Gestor faz a limpeza de pedidos antigos")
    data_ent = (body.data_entrega or "").strip()[:10] or datetime.date.today().isoformat()
    conn = get_conn()
    try:
        feitos = 0
        for pid in body.ids[:1000]:
            ped = conn.execute("SELECT status FROM pedidos WHERE id=?", (pid,)).fetchone()
            if not ped or (ped["status"] or "aberto") in ("enviado", "retirado", "entregue", "em_estoque"):
                continue
            conn.execute("UPDATE pedidos SET status='entregue', data_entrega=? WHERE id=?", (data_ent, pid))
            _marcar_usuario_hist(conn, pid, current_user)
            conn.execute("UPDATE pedidos_itens SET status='entregue' WHERE pedido_id=?", (pid,))
            try:
                conn.execute("""UPDATE pedidos_remessas SET status='cancelada', status_desde=datetime('now','localtime')
                                WHERE pedido_id=? AND status IN ('aguardando_cliente','aguardando_nf','aguardando_retirada')""", (pid,))
            except Exception:
                pass
            feitos += 1
        if feitos:
            conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                            VALUES (?, 'limpeza_pedidos', 'pedidos', NULL, ?, '', 'entregue')""",
                         (_nome_usuario(current_user), f"{feitos} pedido(s) antigo(s) marcados como entregues na limpeza"))
        conn.commit()
        return {"mensagem": f"{feitos} pedido(s) marcados como entregues.", "feitos": feitos}
    finally:
        conn.close()


@router.post("/{id}/guardar-estoque-cliente")
def guardar_no_estoque_cliente(id: int, current_user: dict = Depends(get_current_user)):
    """Gestor / Estoque / Expedição: manda um pedido PRONTO inteiro para o estoque do cliente
    (sem a Produção ter marcado o check). Entram todos os itens, revenda também."""
    if not (current_user.get("role") == "gestor" or verificar_permissao("estoque", "movimentar", current_user)
            or verificar_permissao("expedicao", "despachar", current_user)):
        raise HTTPException(403, "Só o Gestor, o Estoque ou a Expedição podem guardar o pedido no estoque do cliente")
    conn = get_conn()
    cur = conn.cursor()
    try:
        ped = cur.execute("SELECT id, numero_pedido, status, nota_fiscal, data_despacho FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        st_ant = ped["status"] or "aberto"
        # Entregue sem NF (marcado à mão / limpeza / sistema antigo) que na verdade está guardado aqui: só o Gestor
        entregue_sem_nf = st_ant == "entregue" and not (ped["nota_fiscal"] or "").strip() and not (ped["data_despacho"] or "").strip()
        if entregue_sem_nf and current_user.get("role") != "gestor":
            raise HTTPException(403, "Pedido marcado como Entregue: só o Gestor pode passar para o estoque do cliente.")
        if st_ant != "produzido" and not entregue_sem_nf:
            raise HTTPException(400, "Só dá para guardar no estoque do cliente um pedido PRODUZIDO (pronto e ainda sem frete/retirada) "
                                     "ou, pelo Gestor, um Entregue sem nota fiscal.")
        if _revenda_pendente(conn, id) > 0:
            raise HTTPException(400, "Separe primeiro os itens de revenda deste pedido.")
        if cur.execute("SELECT 1 FROM pedidos_remessas WHERE pedido_id=? AND status != 'cancelada'", (id,)).fetchone():
            raise HTTPException(400, "Este pedido já tem envio parcial (remessa). Cancele a remessa antes.")
        if entregue_sem_nf:
            cur.execute("UPDATE pedidos SET data_entrega=NULL WHERE id=?", (id,))
        cur.execute("""UPDATE pedidos SET para_estoque_cliente=2, status='em_estoque', revenda_bloqueado=0,
                       transportadora=NULL, frete=0, previsao_entrega=NULL, retirada_prevista=NULL, cotacao_numero=NULL,
                       cotacao_enviada_em=NULL, cotacao_enviada_por=NULL WHERE id=?""", (id,))
        _marcar_usuario_hist(conn, id, current_user)
        _entrada_estoque_cliente(cur, id)
        n = cur.execute("SELECT COUNT(*) FROM estoque_cliente_mov WHERE pedido_id=? AND tipo='entrada'", (id,)).fetchone()[0]
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'guardar_estoque_cliente', 'pedidos', ?, ?, ?, 'em_estoque')""",
                     (_nome_usuario(current_user), id, f"Pedido {ped['numero_pedido']} guardado no estoque do cliente ({n} item(ns))", st_ant))
        conn.commit()
        return {"mensagem": f"Pedido {ped['numero_pedido']} guardado no estoque do cliente ({n} item(ns)). O vendedor faz as entregas pela aba Estoque dos meus clientes."}
    finally:
        conn.close()


@router.get("/{id}/arquivo-original")
def ver_arquivo_original(id: int, current_user: dict = Depends(get_current_user)):
    """Abre o arquivo original importado (cópia perfeita do pedido do sistema de vendas)."""
    conn = get_conn()
    try:
        ped = conn.execute("SELECT arquivo_original, arquivo_original_nome, numero_pedido, vendedor_usuario_id FROM pedidos WHERE id=?", (id,)).fetchone()
    finally:
        conn.close()
    if not ped:
        raise HTTPException(404, "Pedido não encontrado")
    if current_user.get("role") == "comercial" and ped["vendedor_usuario_id"] != current_user["id"]:
        raise HTTPException(403, "Pedido de outro vendedor")
    caminho = os.path.join(_pasta_originais(), os.path.basename(ped["arquivo_original"] or ""))
    if not ped["arquivo_original"] or not os.path.exists(caminho):
        raise HTTPException(404, "Este pedido não tem o arquivo original guardado")
    ext = os.path.splitext(caminho)[1].lower()
    tipos = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xls": "application/vnd.ms-excel",
             ".csv": "text/csv", ".txt": "text/plain"}
    nome = ped["arquivo_original_nome"] or f"Pedido_{ped['numero_pedido']}{ext}"
    return FileResponse(caminho, media_type=tipos.get(ext, "application/octet-stream"),
                        headers={"Content-Disposition": f'inline; filename="{os.path.basename(nome)}"'})


@router.post("/{id}/arquivo-original")
async def anexar_arquivo_original(id: int, arquivo: UploadFile = File(...), current_user: dict = Depends(get_current_user)):
    """Anexa (ou troca) o PDF original de um pedido — para pedidos importados antes de o sistema guardar o arquivo."""
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, vendedor_usuario_id FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        role = current_user.get("role")
        if role == "comercial":
            if ped["vendedor_usuario_id"] != current_user["id"]:
                raise HTTPException(403, "Pedido de outro vendedor")
        elif role != "gestor" and not verificar_permissao("pedidos", "editar", current_user):
            raise HTTPException(403, "Sem permissão")
        dados = await arquivo.read()
        if not dados:
            raise HTTPException(400, "Arquivo vazio")
        if len(dados) > 25 * 1024 * 1024:
            raise HTTPException(400, "Arquivo muito grande (máx. 25 MB)")
        ext = (os.path.splitext(arquivo.filename or "")[1] or ".pdf").lower()
        if ext not in (".pdf", ".png", ".jpg", ".jpeg", ".xlsx", ".xls", ".csv", ".txt"):
            raise HTTPException(400, "Envie o pedido em PDF (ou imagem/planilha)")
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(dados)
            tmp_path = tmp.name
        try:
            _vincular_original(conn, id, tmp_path, arquivo.filename, eh_token=False)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        conn.commit()
        return {"mensagem": "Pedido original anexado. O botão PDF agora abre este arquivo."}
    finally:
        conn.close()


@router.post("/meus/visto")
def meus_pedidos_visto(current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        conn.execute("UPDATE usuarios SET meus_pedidos_visto_em = datetime('now','localtime') WHERE id=?",
                     (current_user["id"],))
        conn.commit()
        return {"mensagem": "ok"}
    finally:
        conn.close()


# ─── PRODUTO PRODUZIDO QUE NÃO ESTAVA NO PEDIDO: INCLUIR ─────────────────────

class IncluirProduzidoIn(BaseModel):
    produto_id: int


@router.post("/{id}/incluir-produto-produzido")
def incluir_produto_produzido(id: int, body: IncluirProduzidoIn, current_user: dict = Depends(get_current_user)):
    """Produção lançada com um produto que não está no pedido (⚠ Fora do pedido) e que REALMENTE
    faz parte da venda: inclui o item no pedido com a quantidade já produzida. O estoque não muda
    (a baixa já foi feita no lançamento); só o pedido passa a ter o item."""
    if current_user.get("role") == "comercial" or not (
            current_user.get("role") == "gestor" or verificar_permissao("pedidos", "editar", current_user)):
        raise HTTPException(403, "Só o gestor (ou quem edita pedidos) inclui item no pedido.")
    conn = get_conn()
    try:
        cur = conn.cursor()
        ped = cur.execute("SELECT id, numero_pedido FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        if cur.execute("SELECT 1 FROM pedidos_itens WHERE pedido_id=? AND produto_id=?", (id, body.produto_id)).fetchone():
            raise HTTPException(400, "Este produto já está no pedido.")
        prod = cur.execute("SELECT id, nome, preco FROM estoque_produtos WHERE id=?", (body.produto_id,)).fetchone()
        if not prod:
            raise HTTPException(404, "Produto não encontrado no estoque.")
        qtd = cur.execute("""SELECT COALESCE(SUM(i.quantidade), 0) FROM producao_diaria_itens i
                             JOIN producao_diaria pd ON pd.id = i.producao_diaria_id
                             WHERE pd.pedido_numero = ? AND i.produto_estoque_id = ?""",
                          (ped["numero_pedido"], body.produto_id)).fetchone()[0] or 0
        if qtd <= 0:
            raise HTTPException(400, "Não há produção deste produto lançada no pedido.")
        cur.execute("""INSERT INTO pedidos_itens (pedido_id, produto_id, descricao, quantidade, unidade,
                       valor_unitario, desconto, qtd_produzida, status)
                       VALUES (?, ?, ?, ?, 'unidade', ?, 0, 0, 'aberto')""",
                    (id, prod["id"], prod["nome"], qtd, prod["preco"] or 0))
        cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'incluir_produto_produzido', 'pedidos', ?, ?, '', ?)""",
                    (_nome_usuario(current_user), id,
                     f"Pedido {ped['numero_pedido']}: incluído {prod['nome']} (estava fora do pedido)", f"{qtd:g}"))
        _sincronizar_progresso_itens(cur, id)
        _recalc_status_pedido(cur, id)
        conn.commit()
        return {"mensagem": f"{prod['nome']} incluído no pedido {ped['numero_pedido']} com {qtd:,.0f} un.".replace(",", ".")}
    finally:
        conn.close()


# ─── TROCA DE PRODUTO (MARCA) NA PRODUÇÃO JÁ LANÇADA ─────────────────────────

class TrocarProdutoProducaoIn(BaseModel):
    de_produto_id: int
    para_produto_id: int


@router.post("/{id}/trocar-produto-producao")
def trocar_produto_producao(id: int, body: TrocarProdutoProducaoIn, current_user: dict = Depends(get_current_user)):
    """O item do pedido mudou de produto (ex.: ALTACOPO → RIOPLASTIC) depois da produção lançada.
    Passa os lançamentos de produção DESTE pedido do produto antigo para o novo: devolve ao estoque do
    produto antigo o que foi baixado (produção, perdas, sobras) e baixa do novo, mantendo o vínculo com o
    lançamento (editar/excluir a produção depois continua revertendo certo)."""
    if current_user.get("role") == "comercial" or not (
            current_user.get("role") == "gestor"
            or verificar_permissao("producao", "editar", current_user)
            or verificar_permissao("pedidos", "editar", current_user)):
        raise HTTPException(403, "Sem permissão para corrigir a produção.")
    de, para = body.de_produto_id, body.para_produto_id
    if de == para:
        raise HTTPException(400, "Escolha um produto diferente.")
    conn = get_conn()
    try:
        ped = conn.execute("SELECT numero_pedido FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        prods = {r["id"]: r for r in conn.execute("SELECT id, nome FROM estoque_produtos WHERE id IN (?, ?)", (de, para)).fetchall()}
        if de not in prods or para not in prods:
            raise HTTPException(400, "Produto não encontrado no estoque.")
        lancs = conn.execute("SELECT id, produto_estoque_id FROM producao_diaria WHERE pedido_numero = ?",
                             (ped["numero_pedido"],)).fetchall()
        alterados, qtd_total, sem_vinculo = 0, 0.0, 0
        cur = conn.cursor()

        def _saldo(pid):
            r = cur.execute("SELECT quantidade FROM estoque_saldo WHERE produto_id=?", (pid,)).fetchone()
            if r is None:
                cur.execute("INSERT INTO estoque_saldo (produto_id, quantidade) VALUES (?, 0)", (pid,))
                return 0.0
            return r["quantidade"] or 0

        from datetime import date as _date
        hoje = str(_date.today())
        usuario = _nome_usuario(current_user)
        num = ped["numero_pedido"]
        for l in lancs:
            tem_item = cur.execute("SELECT 1 FROM producao_diaria_itens WHERE producao_diaria_id=? AND produto_estoque_id=?",
                                   (l["id"], de)).fetchone()
            if not tem_item and l["produto_estoque_id"] != de:
                continue
            movs = cur.execute("""SELECT * FROM estoque_movimentacoes
                                  WHERE producao_diaria_id=? AND produto_id=? ORDER BY id""", (l["id"], de)).fetchall()
            if movs:
                # Com rastro no extrato (antes só trocava o produto da linha, e as duas marcas
                # ficavam com o extrato sem explicação):
                #  • marca antiga: as movimentações saem e entra UMA linha de estorno (devolvido);
                #  • marca nova: as mesmas movimentações são lançadas de novo, com o saldo dela,
                #    ainda ligadas ao lançamento (editar/excluir depois continua revertendo certo).
                efeito = sum(_efeito_mov(m) for m in movs)
                dt_prod = "/".join(reversed(str(movs[0]["data"] or "")[:10].split("-")))
                for m in movs:
                    cur.execute("DELETE FROM estoque_movimentacoes WHERE id=?", (m["id"],))
                _registrar_estorno(cur, de, efeito,
                                   f"🔁 Troca de marca · pedido {num}: passou para {prods[para]['nome']}",
                                   usuario, f"Produção de {dt_prod} (lançamento #{l['id']})", hoje)
                for m in movs:
                    ef = _efeito_mov(m)
                    s_para = _saldo(para)
                    novo = max(0, s_para + ef)
                    cur.execute("""INSERT INTO estoque_movimentacoes
                                   (produto_id, tipo, quantidade, saldo_anterior, saldo_posterior, motivo, tipo_perda,
                                    responsavel, observacao, data, producao_diaria_id, pedido_numero)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (para, m["tipo"], m["quantidade"], s_para, novo,
                                 f"{m['motivo'] or 'Produção'} · 🔁 troca de marca (era {prods[de]['nome']})",
                                 m["tipo_perda"], m["responsavel"],
                                 ((m["observacao"] + " · ") if m["observacao"] else "") + f"produção de {dt_prod}, trocada por {usuario}",
                                 hoje, l["id"], m["pedido_numero"] if "pedido_numero" in m.keys() else num))
                    cur.execute("UPDATE estoque_saldo SET quantidade=?, ultima_atualizacao=datetime('now') WHERE produto_id=?",
                                (novo, para))
                qtd_total += -efeito
            else:
                sem_vinculo += 1
            cur.execute("UPDATE producao_diaria_itens SET produto_estoque_id=? WHERE producao_diaria_id=? AND produto_estoque_id=?",
                        (para, l["id"], de))
            if l["produto_estoque_id"] == de:
                cur.execute("UPDATE producao_diaria SET produto_estoque_id=? WHERE id=?", (para, l["id"]))
            alterados += 1
        if not alterados:
            raise HTTPException(400, f"Nenhum lançamento de produção deste pedido usa {prods[de]['nome']}.")
        cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'trocar_produto_producao', 'pedidos', ?, ?, ?, ?)""",
                    (_nome_usuario(current_user), id,
                     f"Pedido {ped['numero_pedido']}: {alterados} lançamento(s) de produção trocados de produto",
                     prods[de]["nome"], prods[para]["nome"]))
        _sincronizar_progresso_itens(cur, id)
        conn.commit()
        msg = f"{alterados} lançamento(s) passaram de {prods[de]['nome']} para {prods[para]['nome']}"
        if qtd_total:
            msg += f"; estoque acertado ({qtd_total:g} devolvidos ao produto antigo e baixados do novo)"
        if sem_vinculo:
            msg += f". {sem_vinculo} lançamento(s) antigo(s) sem vínculo de estoque: confira o saldo manualmente"
        return {"mensagem": msg, "lancamentos": alterados, "quantidade": qtd_total, "sem_vinculo": sem_vinculo}
    finally:
        conn.close()


# ─── PDF DA NOTA FISCAL ──────────────────────────────────────────────────────

NF_MAX_BYTES = 10 * 1024 * 1024


def _pasta_nf() -> str:
    pasta = os.path.join(os.path.dirname(os.path.abspath(_database.DB_PATH)), "notas_fiscais")
    os.makedirs(pasta, exist_ok=True)
    return pasta


def _pode_anexar_nf(current_user: dict) -> bool:
    return current_user.get("role") == "gestor" or verificar_permissao("expedicao", "despachar", current_user)


def _ler_numero_nf(caminho: str) -> str:
    """Tenta achar o número da NF no PDF (DANFE): pela chave de acesso (44 dígitos,
    nNF nas posições 26–34) ou por 'Nº 000.123.456'. Vazio se não achar."""
    try:
        from pypdf import PdfReader
        texto = "\n".join((pg.extract_text() or "") for pg in PdfReader(caminho).pages[:2])
    except Exception:
        return ""
    so_digitos = re.sub(r"[ .\-]", "", texto)
    m = re.search(r"(?<!\d)(\d{2}\d{4}\d{14}55\d{3}(\d{9})\d{10})(?!\d)", so_digitos)
    if m:
        return str(int(m.group(2)))
    m = re.search(r"N[º°oO]\.?\s*:?\s*(\d{3}\.?\d{3}\.?\d{3}|\d{1,9})", texto)
    if m:
        return str(int(re.sub(r"\D", "", m.group(1))))
    return ""


def _ler_chave_nf(caminho: str) -> str:
    """Chave de acesso da NF-e (44 dígitos) lida do PDF do DANFE. Vazio se não achar."""
    try:
        from pypdf import PdfReader
        texto = "\n".join((pg.extract_text() or "") for pg in PdfReader(caminho).pages[:2])
    except Exception:
        return ""
    so_digitos = re.sub(r"[ .\-\n\r\t]", "", texto)
    # cUF(2) AAMM(4) CNPJ(14) modelo 55/65(2) série(3) nNF(9) tpEmis+cNF(9) DV(1)
    for m in re.finditer(r"(?<!\d)(\d{20}(?:55|65)\d{22})(?!\d)", so_digitos):
        chave = m.group(1)
        if _dv_chave_ok(chave):
            return chave
    m = re.search(r"(?<!\d)(\d{20}(?:55|65)\d{22})(?!\d)", so_digitos)
    return m.group(1) if m else ""


def _dv_chave_ok(chave: str) -> bool:
    """Confere o dígito verificador (módulo 11) da chave de acesso."""
    if len(chave) != 44 or not chave.isdigit():
        return False
    pesos, soma = [2, 3, 4, 5, 6, 7, 8, 9], 0
    for i, d in enumerate(reversed(chave[:43])):
        soma += int(d) * pesos[i % 8]
    resto = soma % 11
    dv = 0 if resto in (0, 1) else 11 - resto
    return dv == int(chave[43])


@router.post("/{id}/nf-arquivo")
async def anexar_nf_arquivo(id: int, arquivo: UploadFile = File(...), current_user: dict = Depends(get_current_user)):
    if not _pode_anexar_nf(current_user):
        raise HTTPException(403, "Só a Expedição (ou o Gestor) anexa a nota fiscal.")
    dados = await arquivo.read()
    if not dados.startswith(b"%PDF"):
        raise HTTPException(400, "Envie o PDF da nota fiscal.")
    if len(dados) > NF_MAX_BYTES:
        raise HTTPException(400, "Arquivo maior que 10 MB.")
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, nf_arquivo FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        nome = f"{id}_{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"
        caminho = os.path.join(_pasta_nf(), nome)
        with open(caminho, "wb") as f:
            f.write(dados)
        antigo = ped["nf_arquivo"]
        chave = _ler_chave_nf(caminho)
        conn.execute("""UPDATE pedidos SET nf_arquivo=?, nf_arquivo_nome=?, nf_arquivo_em=datetime('now','localtime'),
                        nf_arquivo_por=?, nf_chave=? WHERE id=?""",
                     (nome, (arquivo.filename or "nota-fiscal.pdf")[:120], _nome_usuario(current_user), chave or None, id))
        conn.commit()
        if antigo and antigo != nome:
            try:
                os.remove(os.path.join(_pasta_nf(), os.path.basename(antigo)))
            except OSError:
                pass
        return {"mensagem": "Nota fiscal anexada", "numero_nf": _ler_numero_nf(caminho),
                "nome": arquivo.filename or "nota-fiscal.pdf", "chave": chave}
    finally:
        conn.close()


@router.get("/{id}/nf-arquivo")
def ver_nf_arquivo(id: int, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        ped = conn.execute("SELECT vendedor_usuario_id, nf_arquivo, nota_fiscal, numero_pedido FROM pedidos WHERE id=?", (id,)).fetchone()
    finally:
        conn.close()
    if not ped:
        raise HTTPException(404, "Pedido não encontrado")
    if current_user.get("role") == "comercial" and ped["vendedor_usuario_id"] != current_user["id"]:
        raise HTTPException(403, "Este pedido não é seu.")
    if not ped["nf_arquivo"]:
        raise HTTPException(404, "Este pedido ainda não tem o PDF da nota fiscal.")
    caminho = os.path.join(_pasta_nf(), os.path.basename(ped["nf_arquivo"]))
    if not os.path.isfile(caminho):
        raise HTTPException(404, "Arquivo da nota fiscal não encontrado no servidor.")
    nome = f"NF-{ped['nota_fiscal'] or ped['numero_pedido']}.pdf"
    return FileResponse(caminho, media_type="application/pdf", filename=nome,
                        headers={"Content-Disposition": f'inline; filename="{nome}"'})


@router.delete("/{id}/nf-arquivo")
def remover_nf_arquivo(id: int, current_user: dict = Depends(get_current_user)):
    if not _pode_anexar_nf(current_user):
        raise HTTPException(403, "Só a Expedição (ou o Gestor) remove a nota fiscal.")
    conn = get_conn()
    try:
        ped = conn.execute("SELECT nf_arquivo FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        conn.execute("UPDATE pedidos SET nf_arquivo=NULL, nf_arquivo_nome=NULL, nf_arquivo_em=NULL, nf_arquivo_por=NULL, nf_chave=NULL WHERE id=?", (id,))
        conn.commit()
        if ped["nf_arquivo"]:
            try:
                os.remove(os.path.join(_pasta_nf(), os.path.basename(ped["nf_arquivo"])))
            except OSError:
                pass
        return {"mensagem": "PDF da nota fiscal removido"}
    finally:
        conn.close()


# ─── DADOS PARA COTAÇÃO DE FRETE (CAIXAS, PESO, CUBAGEM) ────────────────────

class VolumeIn(BaseModel):
    pedido_item_id: Optional[int] = None
    pedido_itens_ids: Optional[List[int]] = None   # vários itens na mesma caixa
    descricao: Optional[str] = ""
    tipo: Optional[str] = "caixa"     # caixa | saco | envelope | pacote | fardo
    qtd_caixas: float = 1
    comprimento: float = 0
    largura: float = 0
    altura: float = 0
    peso_caixa: float = 0


def _acesso_pedido_cotacao(conn, pedido_id: int, current_user: dict, editar: bool = False):
    ped = conn.execute("SELECT id, numero_pedido, vendedor_usuario_id, status FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if not ped:
        raise HTTPException(404, "Pedido não encontrado")
    role = current_user.get("role")
    dono = ped["vendedor_usuario_id"] == current_user.get("id")
    if role == "comercial" and not dono:
        raise HTTPException(403, "Este pedido não é seu.")
    if editar and not _pode_lancar_caixas(current_user):
        raise HTTPException(403, "As caixas do pedido são informadas pelo Estoque ou pela Expedição.")
    return ped


def _pode_lancar_caixas(current_user: dict) -> bool:
    """Embalagem é informada por quem separa/embala: Gestor, Estoque (movimentar) e Expedição (despachar).
    O vendedor só consulta."""
    role = current_user.get("role")
    if role == "gestor":
        return True
    if role == "comercial":
        return False
    return (verificar_permissao("estoque", "movimentar", current_user)
            or verificar_permissao("expedicao", "despachar", current_user))


def _eh_caixa(unidade: str) -> bool:
    u = (unidade or "").strip().lower()
    return u.startswith("cx") or u.startswith("caixa")


def _cubagem_m3(qtd, c, l, a) -> float:
    return (qtd or 0) * (c or 0) * (l or 0) * (a or 0) / 1_000_000.0


DIVISOR_CUBAGEM_PADRAO = 6000.0


def _divisor_cubagem(conn) -> float:
    """Fator das transportadoras: peso cubado (kg) = A x L x C (cm) / divisor. Padrão 6.000;
    o gestor muda em Dados da Empresa."""
    try:
        r = conn.execute("SELECT valor FROM configuracoes WHERE chave = 'empresa_frete_divisor'").fetchone()
        v = float(str(r["valor"]).replace(",", ".")) if r and str(r["valor"] or "").strip() else 0
        return v if v > 0 else DIVISOR_CUBAGEM_PADRAO
    except Exception:
        return DIVISOR_CUBAGEM_PADRAO


def _peso_cubado(m3: float, divisor: float) -> float:
    return round((m3 or 0) * 1_000_000.0 / divisor, 2)


def _remessado_por_item(conn, pedido_id: int, incluir_pendentes: bool = True) -> dict:
    """Quantidade de cada item que já saiu (ou está reservada) em remessas parciais."""
    try:
        sts = ("aguardando_cliente", "aguardando_nf", "aguardando_retirada", "enviado", "retirado") if incluir_pendentes else ("enviado", "retirado")
        rows = conn.execute(f"""SELECT ri.pedido_item_id, SUM(ri.quantidade) AS q FROM pedidos_remessa_itens ri
                               JOIN pedidos_remessas r ON r.id = ri.remessa_id
                               WHERE r.pedido_id = ? AND r.status IN ({','.join('?' * len(sts))})
                               GROUP BY ri.pedido_item_id""", (pedido_id, *sts)).fetchall()
        return {r["pedido_item_id"]: r["q"] or 0 for r in rows}
    except Exception:
        return {}


def _calcular_cotacao(conn, id: int, qtd_por_item: dict = None, usar_manuais: bool = True) -> dict:
    """Núcleo do cálculo de caixas/peso/cubagem. qtd_por_item (item_id → quantidade) troca a quantidade
    do item (remessa parcial, ou o saldo que falta enviar); item com 0 fica de fora."""
    divisor = _divisor_cubagem(conn)
    import math
    _itens_db = conn.execute("""
        SELECT i.id, i.descricao, i.quantidade, i.unidade, i.produto_id,
               ep.nome AS produto_nome, ep.codigo AS produto_codigo,
               COALESCE(ep.embalagem_qtd,0) AS emb_qtd, COALESCE(ep.embalagem_comprimento,0) AS emb_c,
               COALESCE(ep.embalagem_largura,0) AS emb_l, COALESCE(ep.embalagem_altura,0) AS emb_a,
               COALESCE(ep.embalagem_peso,0) AS emb_peso, ec.tipo AS categoria_tipo
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON ep.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id
        WHERE i.pedido_id = ? ORDER BY i.id
    """, (id,)).fetchall()
    itens = []
    for _r in _itens_db:
        _d = dict(_r)
        if qtd_por_item is not None:
            _d["quantidade"] = qtd_por_item.get(_d["id"], 0)
            if not _d["quantidade"]:
                continue
        itens.append(_d)
    manuais = [dict(r) for r in conn.execute(
        "SELECT * FROM pedidos_volumes WHERE pedido_id=? ORDER BY id", (id,)).fetchall()] if usar_manuais else []
    # Itens de cada caixa manual (uma caixa pode levar vários itens juntos)
    for m in manuais:
        ids = {r[0] for r in conn.execute("SELECT pedido_item_id FROM pedidos_volume_itens WHERE volume_id=?", (m["id"],)).fetchall()}
        if m["pedido_item_id"]:
            ids.add(m["pedido_item_id"])
        m["itens_ids"] = sorted(ids)
    if qtd_por_item is not None:
        _ids = {i["id"] for i in itens}
        manuais = [m for m in manuais if not m["itens_ids"] or any(x in _ids for x in m["itens_ids"])]
    itens_com_manual = {x for m in manuais for x in m["itens_ids"]}

    linhas, avisos = [], []
    tot_cx = tot_peso = tot_m3 = 0.0
    for it in itens:
        nome = it["descricao"] or it["produto_nome"] or "Item"
        base = {"item_id": it["id"], "descricao": nome, "quantidade": it["quantidade"] or 0,
                "unidade": it["unidade"] or "", "revenda": it["categoria_tipo"] == "revenda"}
        if it["id"] in itens_com_manual:
            linhas.append({**base, "origem": "manual"})
            continue
        qtd = float(it["quantidade"] or 0)
        tem_medida = it["emb_c"] > 0 and it["emb_l"] > 0 and it["emb_a"] > 0
        if _eh_caixa(it["unidade"]):
            caixas_exatas = qtd
        elif it["emb_qtd"] > 0:
            caixas_exatas = qtd / it["emb_qtd"]
        else:
            caixas_exatas = None
        if caixas_exatas is None or not tem_medida or not it["emb_peso"]:
            falta = []
            if not it["produto_id"]:
                falta.append("item sem produto vinculado")
            else:
                if caixas_exatas is None:
                    falta.append("unidades por caixa")
                if not tem_medida:
                    falta.append("medidas da caixa")
                if not it["emb_peso"]:
                    falta.append("peso")
            linhas.append({**base, "origem": "sem_dados", "falta": falta})
            avisos.append(f"{nome}: falta {', '.join(falta)} — cadastre no produto ou lance as caixas.")
            continue
        caixas = math.ceil(round(caixas_exatas, 6))
        # Peso proporcional: a última caixa pode ir incompleta
        peso = round(caixas_exatas * it["emb_peso"], 2)
        m3 = _cubagem_m3(caixas, it["emb_c"], it["emb_l"], it["emb_a"])
        tot_cx += caixas; tot_peso += peso; tot_m3 += m3
        linhas.append({**base, "origem": "cadastro", "unid_por_caixa": it["emb_qtd"],
                       "caixas": caixas, "comprimento": it["emb_c"], "largura": it["emb_l"],
                       "altura": it["emb_a"], "peso_caixa": it["emb_peso"],
                       "peso_total": peso, "cubagem_m3": round(m3, 4), "peso_cubado_kg": _peso_cubado(m3, divisor)})
    for m in manuais:
        q = m["qtd_caixas"] or 0
        peso = round(q * (m["peso_caixa"] or 0), 2)
        m3 = _cubagem_m3(q, m["comprimento"], m["largura"], m["altura"])
        m["peso_total"] = peso
        m["cubagem_m3"] = round(m3, 4)
        m["peso_cubado_kg"] = _peso_cubado(m3, divisor)
        tot_cx += q; tot_peso += peso; tot_m3 += m3
    return {
        "itens": linhas, "manuais": manuais, "avisos": avisos,
        "completo": not any(l["origem"] == "sem_dados" for l in linhas),
        "totais": {"caixas": round(tot_cx, 2), "peso_kg": round(tot_peso, 2), "cubagem_m3": round(tot_m3, 4),
                   "peso_cubado_kg": _peso_cubado(tot_m3, divisor), "divisor_cubagem": divisor,
                   # a transportadora cobra pelo MAIOR entre o peso real e o cubado
                   "peso_frete_kg": max(round(tot_peso, 2), _peso_cubado(tot_m3, divisor))},
    }


@router.get("/{id}/cotacao")
def dados_cotacao(id: int, current_user: dict = Depends(get_current_user)):
    """Caixas, peso e cubagem do pedido para o vendedor cotar o frete.
    Cada item é calculado pelo cadastro do produto (unidades por caixa + medidas e peso
    da caixa fechada). Caixas lançadas à mão e ligadas a um item substituem o cálculo
    daquele item; lançamentos sem item são somados à parte. Com remessas parciais,
    calcula só o saldo que ainda falta enviar."""
    conn = get_conn()
    try:
        ped = _acesso_pedido_cotacao(conn, id, current_user)
        remessado = _remessado_por_item(conn, id)
        qtd = None
        if remessado:
            qtd = {r["id"]: max(0, (r["quantidade"] or 0) - remessado.get(r["id"], 0))
                   for r in conn.execute("SELECT id, quantidade FROM pedidos_itens WHERE pedido_id=?", (id,)).fetchall()}
        d = _calcular_cotacao(conn, id, qtd)
        d.update({"pedido_id": id, "numero_pedido": ped["numero_pedido"], "pode_editar": _pode_lancar_caixas(current_user),
                  "saldo_restante": bool(remessado)})
        return d
    finally:
        conn.close()


@router.post("/{id}/volumes")
def lancar_volume(id: int, v: VolumeIn, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _acesso_pedido_cotacao(conn, id, current_user, editar=True)
        tipo = (v.tipo or "caixa").strip().lower()
        if tipo not in ("caixa", "saco", "envelope", "pacote", "fardo"):
            tipo = "caixa"
        nome_t = {"caixa": "caixa", "saco": "saco", "envelope": "envelope", "pacote": "pacote", "fardo": "fardo"}[tipo]
        # Saco e envelope: a espessura é opcional (entra um valor pequeno para a cubagem)
        if tipo in ("saco", "envelope") and (v.altura or 0) <= 0:
            v.altura = 2 if tipo == "saco" else 1
        if (v.qtd_caixas or 0) <= 0:
            raise HTTPException(400, f"Informe a quantidade de {nome_t}s.")
        if (v.comprimento or 0) <= 0 or (v.largura or 0) <= 0 or (v.altura or 0) <= 0:
            raise HTTPException(400, f"Informe as medidas do {nome_t}." if tipo != "caixa" else "Informe comprimento, largura e altura da caixa.")
        if (v.peso_caixa or 0) <= 0:
            raise HTTPException(400, f"Informe o peso de cada {nome_t}.")
        ids = list(dict.fromkeys([x for x in (v.pedido_itens_ids or []) if x] or ([v.pedido_item_id] if v.pedido_item_id else [])))
        for iid in ids:
            ok = conn.execute("SELECT 1 FROM pedidos_itens WHERE id=? AND pedido_id=?", (iid, id)).fetchone()
            if not ok:
                raise HTTPException(400, "Item não pertence a este pedido.")
        cur = conn.cursor()
        cur.execute("""INSERT INTO pedidos_volumes (pedido_id, pedido_item_id, descricao, qtd_caixas,
                        comprimento, largura, altura, peso_caixa, usuario, tipo) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (id, ids[0] if ids else None, (v.descricao or "").strip(), v.qtd_caixas,
                     v.comprimento, v.largura, v.altura, v.peso_caixa, _nome_usuario(current_user), tipo))
        vid = cur.lastrowid
        for iid in ids:
            cur.execute("INSERT OR IGNORE INTO pedidos_volume_itens (volume_id, pedido_item_id) VALUES (?,?)", (vid, iid))
        st = conn.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone()["status"]
        _checar_bloqueio_revenda(conn, id, st)
        conn.commit()
        return {"mensagem": "Caixas lançadas"}
    finally:
        conn.close()


@router.delete("/{id}/volumes/{vid}")
def excluir_volume(id: int, vid: int, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _acesso_pedido_cotacao(conn, id, current_user, editar=True)
        cur = conn.execute("DELETE FROM pedidos_volumes WHERE id=? AND pedido_id=?", (vid, id))
        if cur.rowcount == 0:
            raise HTTPException(404, "Lançamento não encontrado")
        conn.execute("DELETE FROM pedidos_volume_itens WHERE volume_id=?", (vid,))
        st = conn.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone()["status"]
        _checar_bloqueio_revenda(conn, id, st)
        conn.commit()
        return {"mensagem": "Lançamento excluído"}
    finally:
        conn.close()


@router.post("/{id}/definir-envio")
def definir_envio(id: int, body: DefinirEnvioIn, current_user: dict = Depends(get_current_user)):
    return _definir_envio(id, body, current_user, False)


def _definir_envio(id: int, body: DefinirEnvioIn, current_user: dict, _autorizando: bool = False):
    """Vendedor informa como o pedido produzido vai sair:
    - transportadora + frete combinado → Aguardando NF (entra na fila da Expedição);
    - retirada pelo cliente → Aguardando retirada;
    - voltar → Produzido (desfaz a escolha enquanto a Expedição não concluiu)."""
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, status, numero_pedido, vendedor_usuario_id FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        eh_gestor = current_user.get("role") == "gestor"
        if not eh_gestor and ped["vendedor_usuario_id"] != current_user["id"]:
            raise HTTPException(403, "Só o vendedor deste pedido (ou o Gestor) pode definir o envio.")
        if ped["status"] not in ("produzido",) + STATUS_LIBERADOS:
            if ped["status"] in STATUS_CONCLUIDOS:
                raise HTTPException(400, "Este pedido já foi concluído pela Expedição.")
            raise HTTPException(400, "O pedido ainda não foi produzido.")
        usuario = _nome_usuario(current_user)
        modo = (body.modo or "").strip().lower()
        if modo in ("transportadora", "retirada") and _remessado_por_item(conn, id):
            restante = sum(max(0, (r["quantidade"] or 0) - _remessado_por_item(conn, id).get(r["id"], 0))
                           for r in conn.execute("SELECT id, quantidade FROM pedidos_itens WHERE pedido_id=?", (id,)).fetchall())
            if restante <= 0:
                raise HTTPException(400, "Todo o pedido já está em remessas parciais; não há saldo para enviar.")
        if modo in ("transportadora", "retirada") and ped["status"] == "produzido":
            if _revenda_pendente(conn, id) > 0:
                raise HTTPException(400, "Este pedido tem itens de revenda ainda não separados. "
                                         "Ele será liberado para o frete assim que a separação for concluída.")
            if _embalagem_pendente(conn, id) > 0:
                raise HTTPException(400, "A embalagem deste pedido ainda não foi informada pelo Estoque/Expedição. "
                                         "Ele será liberado para o frete assim que as caixas forem informadas.")
        if modo == "transportadora" and ped["status"] == "produzido" and not eh_gestor and not _autorizando:
            raise HTTPException(400, "Envie a cotação ao cliente e, quando ele autorizar, clique em "
                                     "'Cliente autorizou' para o pedido seguir para a Expedição.")
        if modo == "transportadora":
            transp = (body.transportadora or "").strip()
            if not transp:
                raise HTTPException(400, "Informe a transportadora.")
            cad = conn.execute("SELECT nome FROM transportadoras WHERE nome = ? COLLATE NOCASE AND ativo = 1",
                               (transp,)).fetchone()
            if not cad:
                raise HTTPException(400, "Escolha uma transportadora cadastrada.")
            transp = cad["nome"]
            conn.execute("""UPDATE pedidos SET status='aguardando_nf', transportadora=?, frete=?,
                            previsao_entrega=?, retirada_prevista=NULL, obs_vendedor=?,
                            envio_definido_em=datetime('now','localtime'), envio_definido_por=?
                            WHERE id=?""",
                         (transp, float(body.frete or 0), (body.previsao_entrega or "").strip(),
                          (body.obs_vendedor or "").strip(), usuario, id))
            if body.cotacao_numero is not None:
                conn.execute("UPDATE pedidos SET cotacao_numero=? WHERE id=?", ((body.cotacao_numero or "").strip()[:60], id))
            novo = "aguardando_nf"
        elif modo == "retirada":
            conn.execute("""UPDATE pedidos SET status='aguardando_retirada', transportadora=NULL, frete=0,
                            cotacao_enviada_em=NULL, cotacao_enviada_por=NULL,
                            previsao_entrega=NULL, retirada_prevista=?, obs_vendedor=?,
                            envio_definido_em=datetime('now','localtime'), envio_definido_por=?
                            WHERE id=?""",
                         ((body.retirada_prevista or "").strip() or None, (body.obs_vendedor or "").strip(), usuario, id))
            novo = "aguardando_retirada"
        elif modo == "voltar":
            conn.execute("""UPDATE pedidos SET status='produzido', transportadora=NULL, frete=0,
                            previsao_entrega=NULL, retirada_prevista=NULL,
                            envio_definido_em=NULL, envio_definido_por=NULL,
                            cotacao_enviada_em=NULL, cotacao_enviada_por=NULL,
                            cotacao_autorizada_em=NULL, cotacao_autorizada_por=NULL WHERE id=?""", (id,))
            novo = "produzido"
        else:
            raise HTTPException(400, "Modo inválido. Use 'transportadora', 'retirada' ou 'voltar'.")
        _marcar_usuario_hist(conn, id, current_user)
        conn.commit()
        msgs = {"aguardando_nf": "Enviado para a Expedição (aguardando NF)",
                "aguardando_retirada": "Enviado para a Expedição (aguardando retirada)",
                "produzido": "Pedido voltou para aguardando vendedor"}
        return {"mensagem": msgs[novo], "status": novo}
    finally:
        conn.close()


# ─── Autorização do frete pelo cliente ──────────────────────────────────────
# 1) vendedor envia a cotação (transportadora + frete) → pedido continua Produzido,
#    na seção "Aguardando autorização do cliente";
# 2) cliente autoriza → vendedor (ou Gestor) clica "Cliente autorizou" → Aguardando NF (Expedição).

def _ped_para_cotacao(conn, id: int, current_user: dict):
    ped = conn.execute("SELECT * FROM pedidos WHERE id=?", (id,)).fetchone()
    if not ped:
        raise HTTPException(404, "Pedido não encontrado")
    if current_user.get("role") != "gestor" and ped["vendedor_usuario_id"] != current_user["id"]:
        raise HTTPException(403, "Só o vendedor deste pedido (ou o Gestor) pode mexer na cotação.")
    if ped["status"] != "produzido":
        raise HTTPException(400, "A cotação só pode ser enviada/autorizada com o pedido produzido e ainda com o vendedor.")
    return ped


@router.post("/{id}/enviar-cotacao")
def enviar_cotacao(id: int, body: DefinirEnvioIn, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _ped_para_cotacao(conn, id, current_user)
        if _revenda_pendente(conn, id) > 0:
            raise HTTPException(400, "Este pedido tem itens de revenda ainda não separados.")
        if _embalagem_pendente(conn, id) > 0:
            raise HTTPException(400, "A embalagem deste pedido ainda não foi informada pelo Estoque/Expedição.")
        rem = _remessado_por_item(conn, id)
        if rem:
            restante = sum(max(0, (r["quantidade"] or 0) - rem.get(r["id"], 0))
                           for r in conn.execute("SELECT id, quantidade FROM pedidos_itens WHERE pedido_id=?", (id,)).fetchall())
            if restante <= 0:
                raise HTTPException(400, "Todo o pedido já está em remessas parciais; não há saldo para enviar.")
        transp = (body.transportadora or "").strip()
        cad = conn.execute("SELECT nome FROM transportadoras WHERE nome = ? COLLATE NOCASE AND ativo = 1", (transp,)).fetchone() if transp else None
        if not cad:
            raise HTTPException(400, "Escolha uma transportadora cadastrada.")
        conn.execute("""UPDATE pedidos SET transportadora=?, frete=?, previsao_entrega=?, retirada_prevista=NULL, obs_vendedor=?,
                        cotacao_numero=?, cotacao_enviada_em=datetime('now','localtime'), cotacao_enviada_por=?,
                        cotacao_autorizada_em=NULL, cotacao_autorizada_por=NULL WHERE id=?""",
                     (cad["nome"], float(body.frete or 0), (body.previsao_entrega or "").strip(),
                      (body.obs_vendedor or "").strip(), (body.cotacao_numero or "").strip()[:60] or None,
                      _nome_usuario(current_user), id))
        conn.commit()
        return {"mensagem": "Cotação registrada. Quando o cliente autorizar, clique em 'Cliente autorizou' para ir à Expedição."}
    finally:
        conn.close()


@router.post("/{id}/autorizar-cotacao")
def autorizar_cotacao(id: int, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        ped = _ped_para_cotacao(conn, id, current_user)
        if not ped["cotacao_enviada_em"] or not ped["transportadora"]:
            raise HTTPException(400, "Este pedido não tem cotação enviada ao cliente.")
        body = DefinirEnvioIn(modo="transportadora", transportadora=ped["transportadora"], frete=ped["frete"] or 0,
                              previsao_entrega=ped["previsao_entrega"] or "", obs_vendedor=ped["obs_vendedor"] or "",
                              cotacao_numero=ped["cotacao_numero"])
    finally:
        conn.close()
    r = _definir_envio(id, body, current_user, True)
    conn = get_conn()
    try:
        conn.execute("UPDATE pedidos SET cotacao_autorizada_em=datetime('now','localtime'), cotacao_autorizada_por=? WHERE id=?",
                     (_nome_usuario(current_user), id))
        conn.commit()
    finally:
        conn.close()
    return {"mensagem": "Cliente autorizou: pedido enviado para a Expedição (aguardando NF)", "status": r.get("status")}


@router.post("/{id}/cancelar-cotacao")
def cancelar_cotacao(id: int, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        _ped_para_cotacao(conn, id, current_user)
        conn.execute("""UPDATE pedidos SET transportadora=NULL, frete=0, previsao_entrega=NULL, cotacao_numero=NULL,
                        cotacao_enviada_em=NULL, cotacao_enviada_por=NULL WHERE id=?""", (id,))
        conn.commit()
        return {"mensagem": "Cotação cancelada; o pedido voltou para 'Aguardando você'."}
    finally:
        conn.close()


@router.post("/{id}/retirar")
def registrar_retirada(id: int, body: RetiradaIn, current_user: dict = Depends(get_current_user)):
    """Expedição lança a NF e conclui a retirada pelo cliente."""
    exigir_permissao("expedicao", "despachar", current_user)
    conn = get_conn()
    try:
        ped = conn.execute("SELECT id, status FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        permitidos = ("aguardando_retirada",)
        if current_user.get("role") == "gestor":
            permitidos = permitidos + ("produzido",)
        if ped["status"] not in permitidos:
            raise HTTPException(400, "Este pedido não está aguardando retirada.")
        if not (body.nota_fiscal or "").strip():
            raise HTTPException(400, "Informe o número da nota fiscal.")
        pend = _revenda_pendente(conn, id)
        if pend > 0:
            raise HTTPException(400, f"Ha {pend} item(ns) de revenda/tampa pendente(s) de separacao. Separe antes de liberar a retirada.")
        data_ret = (body.data_retirada or "").strip() or datetime.datetime.now().strftime("%Y-%m-%d")
        conn.execute("""UPDATE pedidos SET status='retirado', nota_fiscal=?, volumes=?, obs_envio=?,
                        data_despacho=?, transportadora=COALESCE(NULLIF(transportadora,''),'Retirada pelo cliente'),
                        concluido_por=? WHERE id=?""",
                     (body.nota_fiscal.strip(), int(body.volumes or 0), (body.obs or "").strip(),
                      data_ret, _nome_usuario(current_user), id))
        _marcar_usuario_hist(conn, id, current_user)
        conn.commit()
        return {"mensagem": "Retirada registrada", "status": "retirado"}
    finally:
        conn.close()


@router.get("/alertas/resumo")
def alertas_pedidos():
    conn = get_conn()
    _fora = corte_ano.sql_fora_atraso(conn, "p")
    # Mesma regra do card "Pedidos Críticos" do Dashboard: um pedido já
    # produzido ou enviado só conta como vencido/urgente se ainda tiver
    # item de revenda (tampa etc.) pendente de separação. Sem isso, esse
    # badge (menu lateral) e o banner da Fila de Produção ficavam contando
    # pedidos que na prática não têm mais nada pendente.
    filtro_produzido_enviado = """
        AND (
            p.status NOT IN ('produzido','aguardando_nf','aguardando_retirada','enviado','retirado')
            OR EXISTS (
                SELECT 1 FROM pedidos_itens pi
                JOIN estoque_produtos ep ON pi.produto_id = ep.id
                JOIN estoque_categorias ec ON ep.categoria_id = ec.id
                WHERE pi.pedido_id = p.id AND ec.tipo = 'revenda'
                  AND pi.quantidade > pi.qtd_produzida
            )
        )
    """
    vencidos = conn.execute(f"""
        SELECT COUNT(*) FROM pedidos p
        WHERE p.status NOT IN ('entregue')
        AND julianday(p.prazo_entrega) < julianday('now')
        {filtro_produzido_enviado}{_fora}
    """).fetchone()[0]
    urgentes = conn.execute(f"""
        SELECT COUNT(*) FROM pedidos p
        WHERE p.status NOT IN ('entregue')
        AND julianday(p.prazo_entrega) - julianday('now') BETWEEN 0 AND 3
        {filtro_produzido_enviado}{_fora}
    """).fetchone()[0]
    em_aberto = conn.execute("""
        SELECT COUNT(*) FROM pedidos WHERE status = 'aberto'
    """).fetchone()[0]
    rows = conn.execute(f"""
        SELECT p.numero_pedido, c.razao_social as cliente,
               p.prazo_entrega, p.status,
               CAST(julianday(p.prazo_entrega) - julianday('now') AS INTEGER) as dias_restantes
        FROM pedidos p
        JOIN pedidos_clientes c ON p.cliente_id = c.id
        WHERE p.status NOT IN ('entregue')
        AND julianday(p.prazo_entrega) - julianday('now') <= 3
        {filtro_produzido_enviado}{_fora}
        ORDER BY p.prazo_entrega ASC
        LIMIT 5
    """).fetchall()
    conn.close()
    return {
        "vencidos": vencidos,
        "urgentes": urgentes,
        "em_aberto": em_aberto,
        "lista_urgentes": [dict(r) for r in rows]
    }

# ─── FILA PRODUÇÃO ───────────────────────────────────────────────────────────

@router.get("/fila/producao")
def fila_producao(status: Optional[str] = None):
    conn = get_conn()
    query = """
        SELECT i.*,
               p.numero_pedido, p.prazo_entrega, p.vendedor,
               """ + corte_ano.sql_flag(conn, "p") + """ as proximo_ano,
               c.razao_social as cliente_nome,
               CAST(julianday(p.prazo_entrega) - julianday('now') AS INTEGER) as dias_restantes,
               ep.nome as produto_nome_estoque
        FROM pedidos_itens i
        JOIN pedidos p ON i.pedido_id = p.id
        JOIN pedidos_clientes c ON p.cliente_id = c.id
        LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
        LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
        WHERE p.status NOT IN ('produzido', 'aguardando_nf', 'aguardando_retirada', 'enviado', 'retirado', 'entregue')
          AND (ec.tipo IS NULL OR ec.tipo != 'revenda')
          AND p.id IN (
              SELECT i2.pedido_id
              FROM pedidos_itens i2
              LEFT JOIN estoque_produtos ep2 ON i2.produto_id = ep2.id
              LEFT JOIN estoque_categorias ec2 ON ep2.categoria_id = ec2.id
              WHERE (ec2.tipo IS NULL OR ec2.tipo != 'revenda')
              GROUP BY i2.pedido_id
              HAVING COUNT(*) > COUNT(CASE WHEN i2.status IN ('produzido','entregue')
                                           OR (i2.qtd_produzida >= i2.quantidade AND i2.quantidade > 0)
                                          THEN 1 END)
          )
    """
    params = []
    if status:
        query += " AND i.status = ?"
        params.append(status)
    query += " ORDER BY p.prazo_entrega ASC, i.id ASC"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@router.post("/programar-separacao")
def programar_separacao(body: ProgramarSeparacaoIn, current_user: dict = Depends(get_current_user)):
    """Cria entradas de programação (data prevista) para os itens informados,
    permitindo que o estoque antecipe a separação. Não mexe em máquina,
    colaborador nem em producao_diaria — é só um aviso antecipado.
    Bloqueia duplicidade: item que já está com separação pendente não pode
    ser reprogramado até ser marcado como separado."""
    if not body.itens_ids:
        raise HTTPException(400, "Informe ao menos um item")
    hoje = datetime.date.today().isoformat()
    if (body.data_programada or "") < hoje:
        raise HTTPException(400, "A data programada não pode ser no passado")
    conn = get_conn()
    cur = conn.cursor()
    criados = 0
    duplicados = []
    usuario = current_user.get("nome") or current_user.get("username") or "sistema"
    for item_id in body.itens_ids:
        item = cur.execute("SELECT id, quantidade, descricao, status_separacao FROM pedidos_itens WHERE id=?", (item_id,)).fetchone()
        if not item:
            continue
        if item["status_separacao"] == "pendente":
            duplicados.append({"id": item_id, "descricao": item["descricao"]})
            continue
        cur.execute("""INSERT INTO producao_programada (pedido_item_id, data_programada, quantidade_programada)
                       VALUES (?, ?, ?)""", (item_id, body.data_programada, item["quantidade"]))
        cur.execute("UPDATE pedidos_itens SET status_separacao='pendente' WHERE id=?", (item_id,))
        cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'programar_separacao', 'pedidos_itens', ?, ?, ?, ?)""",
                    (usuario, item_id, f"Item '{item['descricao']}' programado para {body.data_programada}",
                     item["status_separacao"] or "", "pendente"))
        criados += 1
    conn.commit()
    conn.close()
    if criados == 0 and duplicados:
        raise HTTPException(409, "Todos os itens selecionados já estão programados, aguardando separação")
    return {
        "mensagem": "Programação enviada para separação",
        "itens_programados": criados,
        "itens_duplicados": duplicados,
    }

@router.get("/separacao")
def listar_separacao(incluir_separados: bool = False):
    """Lista de itens programados para o estoque, ordenada pela data programada
    mais próxima. Por padrão só mostra o que ainda está pendente de separação."""
    conn = get_conn()
    query = """
        SELECT pp.id as programacao_id, pp.data_programada, pp.quantidade_programada,
               i.id as item_id, i.descricao, i.quantidade, i.status_separacao,
               p.id as pedido_id, p.numero_pedido,
               c.razao_social as cliente_nome
        FROM producao_programada pp
        JOIN pedidos_itens i ON i.id = pp.pedido_item_id
        JOIN pedidos p ON p.id = i.pedido_id
        JOIN pedidos_clientes c ON c.id = p.cliente_id
    """
    if not incluir_separados:
        query += " WHERE i.status_separacao != 'separado' OR i.status_separacao IS NULL"
    query += " ORDER BY pp.data_programada ASC, pp.id ASC"
    rows = conn.execute(query).fetchall()
    conn.close()
    return [dict(r) for r in rows]

@router.delete("/itens/{id}/programacao")
def cancelar_programacao_item(id: int, current_user: dict = Depends(get_current_user)):
    """Cancela a programação de separação de um item (uso para corrigir testes
    ou desfazer um envio por engano). Remove os registros de producao_programada
    e volta o item ao estado 'nunca programado'. Não mexe em estoque nem em
    producao_diaria — o pedido/item em si não é afetado."""
    conn = get_conn()
    item = conn.execute("SELECT id, descricao, status_separacao FROM pedidos_itens WHERE id=?", (id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(404, "Item do pedido não encontrado")
    usuario = current_user.get("nome") or current_user.get("username") or "sistema"
    conn.execute("DELETE FROM producao_programada WHERE pedido_item_id=?", (id,))
    conn.execute("UPDATE pedidos_itens SET status_separacao=NULL WHERE id=?", (id,))
    conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                   VALUES (?, 'cancelar_programacao', 'pedidos_itens', ?, ?, ?, ?)""",
                (usuario, id, f"Programação cancelada para o item '{item['descricao']}'", item["status_separacao"] or "", ""))
    conn.commit()
    conn.close()
    return {"mensagem": "Programação cancelada"}

@router.post("/itens/{id}/marcar-separado")
def marcar_item_separado(id: int, body: MarcarSeparadoIn, current_user: dict = Depends(get_current_user)):
    """Marca (ou desfaz) a separação de um item de produção para o estoque.
    Não gera movimentação de estoque — a baixa continua acontecendo somente
    no lançamento da produção diária."""
    conn = get_conn()
    item = conn.execute("SELECT id, descricao, status_separacao FROM pedidos_itens WHERE id=?", (id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(404, "Item do pedido não encontrado")
    novo_status = "separado" if body.marcar else "pendente"
    usuario = current_user.get("nome") or current_user.get("username") or "sistema"
    conn.execute("UPDATE pedidos_itens SET status_separacao=? WHERE id=?", (novo_status, id))
    conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                   VALUES (?, ?, 'pedidos_itens', ?, ?, ?, ?)""",
                (usuario, "marcar_separado" if body.marcar else "desfazer_separado", id,
                 f"Item '{item['descricao']}'", item["status_separacao"] or "", novo_status))
    conn.commit()
    conn.close()
    return {"mensagem": "Item marcado como separado" if body.marcar else "Marcação desfeita", "status_separacao": novo_status}

# ─── RELATÓRIO DE PEDIDOS EM ABERTO ──────────────────────────────────────────
# Fica antes de GET /{id} para a rota não ser confundida com um id de pedido.

def _status_efetivo_rel(stored, itens):
    """Mesma regra da lista de Pedidos (listar_pedidos), calculada a partir dos itens."""
    stored = stored or "aberto"
    if stored in STATUS_LIBERADOS + STATUS_CONCLUIDOS + ("em_estoque",):
        return stored
    tot = len(itens)
    prod = [i for i in itens if not i["revenda"]]
    entr = sum(1 for i in itens if i["status"] == "entregue")
    feitos = sum(1 for i in prod if i["status"] in ("produzido", "entregue")
                 or (i["quantidade"] > 0 and i["produzida"] >= i["quantidade"]))
    iniciados = sum(1 for i in prod if i["produzida"] > 0
                    or i["status"] in ("em_producao", "produzido", "entregue"))
    if tot > 0 and entr == tot:
        return "entregue"
    if not prod or feitos == len(prod):
        return "produzido"
    if iniciados > 0:
        return "em_producao"
    return stored


# ─── CORTE DE ANO ("📅 Pedidos para o próximo ano") ──────────────────────────
class CorteAnoIn(BaseModel):
    ativo: bool = False
    corte: Optional[str] = ""
    inicio: Optional[str] = ""
    rotulo: Optional[str] = ""


@router.get("/corte-ano")
def ver_corte_ano(current_user: dict = Depends(get_current_user)):
    """Configuração do corte + quantos pedidos em aberto estão em cada grupo (todos os perfis veem)."""
    conn = get_conn()
    try:
        cfg = corte_ano.config(conn)
        cfg["pode_editar"] = current_user.get("role") == "gestor"
        cfg["pode_excecao"] = verificar_permissao("pedidos", "editar", current_user)
        if cfg["vigente"]:
            f = corte_ano.sql_flag(conn, "p", cfg)
            r = conn.execute(f"""SELECT SUM(CASE WHEN {f} = 1 THEN 1 ELSE 0 END) AS proximo,
                                        SUM(CASE WHEN {f} = 0 THEN 1 ELSE 0 END) AS agora,
                                        SUM(CASE WHEN COALESCE(p.corte_excecao,'') <> '' THEN 1 ELSE 0 END) AS excecoes
                                 FROM pedidos p WHERE p.status IN ('aberto','em_producao')""").fetchone()
            cfg["contagem"] = {k: (r[k] or 0) for k in ("proximo", "agora", "excecoes")}
        return cfg
    finally:
        conn.close()


@router.put("/corte-ano")
def salvar_corte_ano(body: CorteAnoIn, current_user: dict = Depends(get_current_user)):
    exigir_gestor(current_user)
    corte = corte_ano._data_ok(body.corte)
    inicio = corte_ano._data_ok(body.inicio)
    if body.ativo and not corte:
        raise HTTPException(400, "Informe a data de corte.")
    if (body.corte or "").strip() and not corte or (body.inicio or "").strip() and not inicio:
        raise HTTPException(400, "Data inválida.")
    if corte and inicio and inicio <= corte:
        raise HTTPException(400, "O início da produção precisa ser depois da data de corte.")
    rotulo = " ".join((body.rotulo or "").split())[:30]
    conn = get_conn()
    try:
        antes = corte_ano.config(conn)
        for k, v in (("corte_ano_ativo", "1" if body.ativo else "0"), ("corte_ano_data", corte),
                     ("corte_ano_inicio", inicio), ("corte_ano_rotulo", rotulo)):
            if conn.execute("SELECT 1 FROM configuracoes WHERE chave=?", (k,)).fetchone():
                conn.execute("UPDATE configuracoes SET valor=? WHERE chave=?", (v, k))
            else:
                conn.execute("INSERT INTO configuracoes (chave, valor) VALUES (?, ?)", (k, v))
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'corte_ano', 'configuracoes', 0, 'Corte de ano', ?, ?)""",
                     (_nome_usuario(current_user),
                      f"{'ligado' if antes['ativo'] else 'desligado'} {antes['corte']} → {antes['inicio']}",
                      f"{'ligado' if body.ativo else 'desligado'} {corte} → {inicio}"))
        conn.commit()
        return {"mensagem": "Corte de ano salvo", **corte_ano.config(conn)}
    finally:
        conn.close()


class CorteExcecaoIn(BaseModel):
    acao: str            # 'agora' | 'proximo' | 'limpar'
    motivo: Optional[str] = ""


@router.post("/{id}/corte-excecao")
def excecao_corte_ano(id: int, body: CorteExcecaoIn, current_user: dict = Depends(get_current_user)):
    """⏩ Produzir agora (pedido depois do corte) ou 📅 Passar para o próximo ano (pedido antes do corte).
    'limpar' volta a valer a regra pela data do SAC."""
    if not verificar_permissao("pedidos", "editar", current_user):
        raise HTTPException(403, "Sem permissão para mudar o pedido de grupo.")
    if body.acao not in ("agora", "proximo", "limpar"):
        raise HTTPException(400, "Ação inválida.")
    motivo = (body.motivo or "").strip()
    if body.acao != "limpar" and len(motivo) < 3:
        raise HTTPException(400, "Informe o motivo.")
    conn = get_conn()
    try:
        cfg = corte_ano.config(conn)
        if not cfg["vigente"]:
            raise HTTPException(400, "O corte de ano não está ligado.")
        ped = conn.execute("SELECT id, numero_pedido, corte_excecao FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        quem = _nome_usuario(current_user)
        if body.acao == "limpar":
            conn.execute("""UPDATE pedidos SET corte_excecao=NULL, corte_excecao_motivo=NULL, corte_excecao_por=?,
                            corte_excecao_em=datetime('now','localtime') WHERE id=?""", (quem, id))
        else:
            conn.execute("""UPDATE pedidos SET corte_excecao=?, corte_excecao_motivo=?, corte_excecao_por=?,
                            corte_excecao_em=datetime('now','localtime') WHERE id=?""", (body.acao, motivo, quem, id))
        txt = {"agora": "Produzir agora", "proximo": f"Passar para {cfg['rotulo']}", "limpar": "Voltar à regra da data"}[body.acao]
        conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                        VALUES (?, 'corte_excecao', 'pedidos', ?, ?, ?, ?)""",
                     (quem, id, f"Pedido {ped['numero_pedido']}: {txt}" + (f" — {motivo}" if motivo else ""),
                      ped["corte_excecao"] or "", "" if body.acao == "limpar" else body.acao))
        conn.commit()
        flag = conn.execute(f"SELECT {corte_ano.sql_flag(conn, 'p', cfg)} FROM pedidos p WHERE p.id=?", (id,)).fetchone()[0]
        return {"mensagem": f"Pedido {ped['numero_pedido']}: {txt}.", "proximo_ano": bool(flag)}
    finally:
        conn.close()


@router.get("/relatorio-abertos")
def relatorio_pedidos_abertos(status: Optional[str] = "aberto,em_producao",
                              vendedor_id: Optional[int] = None,
                              prazo_ate: Optional[str] = None,
                              grupo: Optional[str] = None,
                              current_user: dict = Depends(get_current_user)):
    """Relatório de pedidos em aberto (gestor e produção).
    status: lista separada por vírgula, comparada com o status efetivo (o mesmo da lista
    de Pedidos). Vendedor do perfil Comercial só recebe os próprios pedidos."""
    from datetime import date
    filtro = [x.strip() for x in (status or "").split(",") if x.strip()]
    if not filtro:
        filtro = ["aberto", "em_producao"]
    hoje = date.today()
    conn = get_conn()
    try:
        _ca = corte_ano.config(conn)
        sql = """
            SELECT p.id, p.numero_pedido, p.status, p.prazo_entrega, p.created_at,
                   """ + corte_ano.sql_flag(conn, "p", _ca) + """ AS proximo_ano,
                   """ + corte_ano.sql_data_pedido(conn, "p") + """ AS data_pedido_ref,
                   p.vendedor, p.vendedor_usuario_id, uv.nome AS vendedor_usuario_nome,
                   p.prioridade_status, p.info_observacao,
                   c.razao_social AS cliente_nome, c.nome_fantasia,
                   (SELECT COUNT(*) FROM pedidos_artes a WHERE a.pedido_id = p.id) AS qtd_artes,
                   (SELECT COUNT(*) FROM sac_vendas s WHERE s.pedido_id = p.id) AS do_sac
            FROM pedidos p
            JOIN pedidos_clientes c ON c.id = p.cliente_id
            LEFT JOIN usuarios uv ON uv.id = p.vendedor_usuario_id
            WHERE COALESCE(p.status,'aberto') != 'entregue'
        """
        params = []
        if current_user.get("role") == "comercial":
            sql += " AND p.vendedor_usuario_id = ?"
            params.append(current_user["id"])
            desde = _vendedor_desde(conn)
            if desde:
                sql += " AND date(p.created_at) >= ?"
                params.append(desde)
        elif vendedor_id:
            sql += " AND p.vendedor_usuario_id = ?"
            params.append(vendedor_id)
        if prazo_ate:
            sql += " AND date(p.prazo_entrega) <= date(?)"
            params.append(prazo_ate)
        if grupo in ("agora", "proximo") and _ca["vigente"]:
            sql += f" AND {corte_ano.sql_flag(conn, 'p', _ca)} = {1 if grupo == 'proximo' else 0}"
        try:
            peds = conn.execute(sql + " ORDER BY p.prazo_entrega ASC, p.numero_pedido", params).fetchall()
        except Exception:
            # Banco antigo sem pedidos_artes/sac_vendas: segue sem essas duas colunas
            sql2 = sql.replace("(SELECT COUNT(*) FROM pedidos_artes a WHERE a.pedido_id = p.id)", "0") \
                      .replace("(SELECT COUNT(*) FROM sac_vendas s WHERE s.pedido_id = p.id)", "0")
            peds = conn.execute(sql2 + " ORDER BY p.prazo_entrega ASC, p.numero_pedido", params).fetchall()

        ids = [r["id"] for r in peds]
        itens_por = {}
        if ids:
            marc = ",".join("?" * len(ids))
            for r in conn.execute(f"""
                SELECT i.pedido_id, i.descricao, i.quantidade, COALESCE(i.qtd_produzida,0) AS produzida,
                       i.unidade, COALESCE(i.status,'aberto') AS status,
                       CASE WHEN ec.tipo = 'revenda' THEN 1 ELSE 0 END AS revenda
                FROM pedidos_itens i
                LEFT JOIN estoque_produtos pr ON pr.id = i.produto_id
                LEFT JOIN estoque_categorias ec ON ec.id = pr.categoria_id
                WHERE i.pedido_id IN ({marc}) ORDER BY i.pedido_id, i.id""", ids).fetchall():
                d = dict(r)
                d["quantidade"] = float(d["quantidade"] or 0)
                d["produzida"] = float(d["produzida"] or 0)
                if d["status"] == "entregue" or (d["revenda"] and d["status"] in ("produzido", "entregue")):
                    d["falta"] = 0.0
                else:
                    d["falta"] = max(0.0, d["quantidade"] - d["produzida"])
                itens_por.setdefault(d["pedido_id"], []).append(d)
        vendedores = [] if current_user.get("role") == "comercial" else [dict(r) for r in conn.execute(
            """SELECT DISTINCT u.id, u.nome FROM pedidos p JOIN usuarios u ON u.id = p.vendedor_usuario_id
               WHERE COALESCE(p.status,'aberto') != 'entregue' ORDER BY u.nome""")]
    finally:
        conn.close()

    pedidos, por_produto = [], {}
    resumo = {"pedidos": 0, "atrasados": 0, "vence_3d": 0, "falta_produzir": 0.0, "itens_pendentes": 0,
              "proximo_ano": 0}
    for r in peds:
        itens = itens_por.get(r["id"], [])
        st = _status_efetivo_rel(r["status"], itens)
        if st not in filtro:
            continue
        try:
            dias = (date.fromisoformat(str(r["prazo_entrega"])[:10]) - hoje).days
        except Exception:
            dias = None
        conta_prazo = st not in ("em_estoque",) + STATUS_POS_PRODUCAO
        prox = bool(r["proximo_ano"])
        qtd_total = sum(i["quantidade"] for i in itens)
        qtd_feita = sum(min(i["produzida"], i["quantidade"]) for i in itens if not i["revenda"])
        qtd_prod = sum(i["quantidade"] for i in itens if not i["revenda"])
        falta = sum(i["falta"] for i in itens if not i["revenda"])
        pedidos.append({
            "id": r["id"], "numero_pedido": r["numero_pedido"],
            "cliente": r["nome_fantasia"] or r["cliente_nome"], "razao_social": r["cliente_nome"],
            "vendedor": r["vendedor_usuario_nome"] or r["vendedor"] or "",
            "data_pedido": str(r["data_pedido_ref"] or r["created_at"] or "")[:10], "prazo": str(r["prazo_entrega"] or "")[:10],
            "proximo_ano": prox,
            "dias": dias if conta_prazo else None, "status": st,
            "prioridade": r["prioridade_status"] == "aprovada",
            "origem": "SAC" if r["do_sac"] else "Manual", "tem_arte": bool(r["qtd_artes"]),
            "observacao": r["info_observacao"] or "",
            "qtd_total": qtd_total, "falta": falta,
            "pct": round(100 * qtd_feita / qtd_prod) if qtd_prod else 100,
            "itens": [{k: i[k] for k in ("descricao", "quantidade", "produzida", "falta", "unidade", "status", "revenda")}
                      for i in itens],
        })
        resumo["pedidos"] += 1
        if prox:
            resumo["proximo_ano"] += 1
        elif conta_prazo and dias is not None:
            if dias < 0:
                resumo["atrasados"] += 1
            elif dias <= 3:
                resumo["vence_3d"] += 1
        resumo["falta_produzir"] += falta
        for i in itens:
            if i["revenda"] or i["falta"] <= 0:
                continue
            resumo["itens_pendentes"] += 1
            chave = (i["descricao"] or "").strip().upper()
            g = por_produto.setdefault(chave, {"descricao": (i["descricao"] or "").strip(), "falta": 0.0,
                                               "pedidos": 0, "prazo_mais_proximo": None})
            g["falta"] += i["falta"]
            g["pedidos"] += 1
            pz = str(r["prazo_entrega"] or "")[:10]
            if pz and (g["prazo_mais_proximo"] is None or pz < g["prazo_mais_proximo"]):
                g["prazo_mais_proximo"] = pz

    def _ordem(p):
        return (p["proximo_ano"], p["dias"] is None, p["dias"] if p["dias"] is not None else 0, p["numero_pedido"] or "")
    pedidos.sort(key=_ordem)
    return {
        "gerado_em": __import__("datetime").datetime.now().strftime("%d/%m/%Y %H:%M"),
        "filtro_status": filtro, "resumo": resumo, "pedidos": pedidos, "vendedores": vendedores,
        "corte_ano": _ca,
        "por_produto": sorted(por_produto.values(), key=lambda g: (g["prazo_mais_proximo"] or "9999", -g["falta"])),
    }


@router.get("/{id}")
def buscar_pedido(id: int, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    pedido = conn.execute("""
        SELECT p.*, """ + corte_ano.sql_flag(conn, "p") + """ as proximo_ano,
               """ + corte_ano.sql_data_pedido(conn, "p") + """ as data_pedido_ref,
               c.razao_social as cliente_nome, c.nome_fantasia,
               c.cnpj as cliente_cnpj, c.telefone as cliente_telefone,
               c.cep as cliente_cep, c.logradouro as cliente_logradouro,
               c.numero as cliente_numero, c.complemento as cliente_complemento,
               c.bairro as cliente_bairro, c.cidade as cliente_cidade, c.uf as cliente_uf,
               c.email as cliente_email, COALESCE(c.estoque_programado,0) as cliente_estoque_programado,
               julianday(p.prazo_entrega) - julianday('now') as dias_restantes
        FROM pedidos p
        JOIN pedidos_clientes c ON p.cliente_id = c.id
        WHERE p.id=?
    """, (id,)).fetchone()
    if not pedido:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    if current_user.get("role") == "comercial" and pedido["vendedor_usuario_id"] != current_user["id"]:
        conn.close()
        raise HTTPException(403, "Este pedido não é seu.")
    itens = conn.execute("""
        SELECT i.*, ep.nome as produto_nome, ep.codigo as produto_codigo, ec.tipo as categoria_tipo
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON i.produto_id = ep.id
        LEFT JOIN estoque_categorias ec ON ep.categoria_id = ec.id
        WHERE i.pedido_id=?
        ORDER BY i.id
    """, (id,)).fetchall()
    parcelas = conn.execute("""
        SELECT id, forma_pagamento, vencimento, valor
        FROM pedidos_parcelas
        WHERE pedido_id = ?
        ORDER BY id
    """, (id,)).fetchall()
    conn.close()
    result = dict(pedido)
    result["itens"] = [dict(i) for i in itens]
    result["parcelas"] = [dict(pa) for pa in parcelas]
    return result

_RE_TAMANHO_COPO = _re.compile(r"(\d+(?:[.,]\d+)?)\s*(ml|oz)\b", _re.IGNORECASE)

def _tamanho_do_nome(nome: str) -> str:
    """Extrai o tamanho do copo (ex.: '300 ml') do nome do produto."""
    m = _RE_TAMANHO_COPO.search(nome or "")
    return f"{m.group(1)} {m.group(2).lower()}" if m else ""

@router.post("/{id}/sincronizar-producao")
def sincronizar_producao(id: int, current_user: dict = Depends(get_current_user)):
    """Botão 'Acertar pelo histórico': o progresso dos itens passa a ser o que foi lançado na Produção."""
    if current_user.get("role") == "comercial" or not (
        verificar_permissao("producao", "editar", current_user) or verificar_permissao("pedidos", "editar", current_user)):
        raise HTTPException(403, "Sem permissão para acertar a produção do pedido")
    conn = get_conn()
    cur = conn.cursor()
    ped = cur.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone()
    if not ped:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    if (ped["status"] or "aberto") not in ("aberto", "em_producao", "produzido"):
        conn.close()
        raise HTTPException(400, "Este pedido já saiu da produção (frete/NF definidos) — não dá para acertar por aqui.")
    mudou = _sincronizar_progresso_itens(cur, id)
    novo = cur.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone()["status"]
    conn.commit()
    conn.close()
    return {"mensagem": ("Progresso acertado pelo histórico de produção" if mudou else "Já estava certo"),
            "itens": mudou, "status": novo}


@router.get("/{id}/historico-producao")
def historico_producao_pedido(id: int):
    """Lançamentos de produção vinculados a este pedido (pelo número), com
    operador, máquina, data e PRODUTO (nome, marca e tamanho extraído do nome) —
    mais um resumo por produto (pedido x produzido x falta) para conferência.
    Lançamentos multi-produto (producao_diaria_itens) viram uma linha por produto."""
    conn = get_conn()
    pedido = conn.execute("SELECT numero_pedido FROM pedidos WHERE id=?", (id,)).fetchone()
    if not pedido:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    lancamentos = conn.execute("""
        SELECT p.id, p.data,
               COALESCE(pdi.produto_estoque_id, p.produto_estoque_id) as produto_id,
               CASE WHEN pdi.id IS NULL THEN p.producao ELSE pdi.quantidade END as producao,
               CASE WHEN pdi.id IS NULL THEN p.perda_quantidade ELSE pdi.perda_quantidade END as perda_quantidade,
               CASE WHEN pdi.id IS NULL THEN p.sobra_quantidade ELSE pdi.sobra_quantidade END as sobra_quantidade,
               c.nome as colaborador_nome, m.nome as maquina_nome,
               ep.nome as produto_nome, ep.marca as produto_marca
        FROM producao_diaria p
        JOIN colaboradores c ON c.id = p.colaborador_id
        JOIN maquinas m ON m.id = p.maquina_id
        LEFT JOIN producao_diaria_itens pdi ON pdi.producao_diaria_id = p.id
        LEFT JOIN estoque_produtos ep ON ep.id = COALESCE(pdi.produto_estoque_id, p.produto_estoque_id)
        WHERE p.pedido_numero = ?
        ORDER BY p.data ASC, p.id ASC, pdi.id ASC
    """, (pedido["numero_pedido"],)).fetchall()
    itens = conn.execute("""
        SELECT i.produto_id, SUM(i.quantidade) as pedido, ep.nome as produto_nome, ep.marca as produto_marca,
               MAX(CASE WHEN ec.tipo = 'revenda' THEN 1 ELSE 0 END) as revenda,
               SUM(CASE WHEN i.status = 'entregue' THEN i.quantidade ELSE 0 END) as separado
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON ep.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id
        WHERE i.pedido_id = ?
        GROUP BY i.produto_id
        ORDER BY MIN(i.id)
    """, (id,)).fetchall()
    conn.close()

    resultado = []
    for l in lancamentos:
        d = dict(l)
        d["produto_tamanho"] = _tamanho_do_nome(d.get("produto_nome"))
        resultado.append(d)

    # Resumo por produto: o que foi pedido x o que já foi produzido (e perdido)
    resumo = {}
    for it in itens:
        resumo[it["produto_id"]] = {
            "produto_id": it["produto_id"], "produto_nome": it["produto_nome"],
            "produto_marca": it["produto_marca"], "produto_tamanho": _tamanho_do_nome(it["produto_nome"]),
            "pedido": it["pedido"] or 0, "produzido": 0, "perda": 0, "sobra": 0, "fora_do_pedido": False,
            "revenda": bool(it["revenda"]),
            "separado": it["separado"] or 0,   # revenda não é produzida: é separada do estoque
        }
    for l in resultado:
        r = resumo.get(l["produto_id"])
        if r is None:  # produziu um produto que não está no pedido: destaca pra conferência
            r = resumo[l["produto_id"]] = {
                "produto_id": l["produto_id"], "produto_nome": l["produto_nome"],
                "produto_marca": l["produto_marca"], "produto_tamanho": l["produto_tamanho"],
                "pedido": 0, "produzido": 0, "perda": 0, "sobra": 0, "fora_do_pedido": True,
            }
        r["produzido"] += l["producao"] or 0
        r["perda"] += l["perda_quantidade"] or 0
        r["sobra"] += l["sobra_quantidade"] or 0
    resumo_lista = []
    for r in resumo.values():
        r["falta"] = max((r["pedido"] or 0) - r["produzido"], 0)
        r["excedente"] = max(r["produzido"] - (r["pedido"] or 0), 0) if r["pedido"] else 0
        resumo_lista.append(r)

    total_produzido = sum((l["producao"] or 0) for l in resultado)
    # Progresso gravado nos itens x histórico: se não bate, a tela oferece "Acertar pelo histórico"
    conn = get_conn()
    prog = {r["produto_id"]: r for r in conn.execute("""
        SELECT i.produto_id, SUM(COALESCE(i.qtd_produzida,0)) AS gravado
        FROM pedidos_itens i
        LEFT JOIN estoque_produtos ep ON ep.id = i.produto_id
        LEFT JOIN estoque_categorias ec ON ec.id = ep.categoria_id
        WHERE i.pedido_id = ? AND i.produto_id IS NOT NULL AND (ec.tipo IS NULL OR ec.tipo != 'revenda')
        GROUP BY i.produto_id""", (id,)).fetchall()}
    st_ped = (conn.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone() or {"status": ""})["status"]
    conn.close()
    divergente = False
    for r in resumo_lista:
        g = prog.get(r["produto_id"])
        if g is None or r.get("revenda"):
            continue
        r["gravado"] = g["gravado"] or 0
        esperado = min(r["produzido"], r["pedido"] or 0)
        if r["gravado"] != esperado:
            r["divergente"] = True
            divergente = True
    return {"numero_pedido": pedido["numero_pedido"], "lancamentos": resultado,
            "resumo": resumo_lista, "total_produzido": total_produzido,
            "divergente": divergente and (st_ped or "aberto") in ("aberto", "em_producao", "produzido")}

@router.post("/")
def criar_pedido(p: PedidoIn, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    cur = conn.cursor()
    if not p.numero_pedido or not str(p.numero_pedido).strip():
        last = cur.execute("SELECT numero_pedido FROM pedidos WHERE numero_pedido GLOB '[0-9]*' ORDER BY CAST(numero_pedido AS INTEGER) DESC LIMIT 1").fetchone()
        if last and last[0].isdigit():
            p.numero_pedido = str(int(last[0]) + 1)
        else:
            p.numero_pedido = "1"
    dup = cur.execute("SELECT id FROM pedidos WHERE numero_pedido=?", (str(p.numero_pedido),)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, f"Pedido número {p.numero_pedido} já existe (pedido #{dup['id']}).")
    cur.execute("""INSERT INTO pedidos
        (numero_pedido, cliente_id, prazo_entrega, vendedor, observacoes, acrescimo, frete, desconto_global, status, precisa_pintura)
        VALUES (?,?,?,?,?,?,?,?,'aberto',?)""",
        (p.numero_pedido, p.cliente_id, (p.prazo_entrega or ""), p.vendedor, p.observacoes, p.acrescimo or 0, p.frete or 0, p.desconto_global or 0, 1 if p.precisa_pintura else 0))
    pedido_id = cur.lastrowid
    _gravar_info_producao(cur, pedido_id, p.info_producao, current_user)
    if p.para_estoque_cliente:
        # Mesma regra do botão da Produção (PUT /{id}/para-estoque): vendedor não marca
        if current_user.get("role") == "comercial" or not (
                current_user.get("role") == "gestor"
                or verificar_permissao("producao", "criar", current_user)
                or verificar_permissao("pedidos", "editar", current_user)
                or verificar_permissao("pedidos", "criar", current_user)):
            conn.close()
            raise HTTPException(403, "Sem permissão para mandar o pedido para o estoque do cliente.")
        cur.execute("UPDATE pedidos SET para_estoque_cliente=1 WHERE id=?", (pedido_id,))
    if not vincular_pedido(conn, pedido_id) and current_user.get("role") == "comercial":
        # Vendedor cadastrando/importando: sem vendedor reconhecido, o pedido fica com ele
        cur.execute("UPDATE pedidos SET vendedor_usuario_id=? WHERE id=?", (current_user["id"], pedido_id))
    for item in p.itens:
        vunit = item.valor_unitario or 0.0
        if vunit == 0.0 and item.produto_id:
            p_info = cur.execute("SELECT preco FROM estoque_produtos WHERE id=?", (item.produto_id,)).fetchone()
            if p_info:
                vunit = p_info["preco"] or 0.0
        cur.execute("""INSERT INTO pedidos_itens
            (pedido_id, produto_id, descricao, quantidade, unidade, valor_unitario, desconto, insumo_vinculado_id, qtd_produzida, status)
            VALUES (?,?,?,?,?,?,?,?,0,'aberto')""",
            (pedido_id, item.produto_id, item.descricao, item.quantidade, item.unidade, vunit, item.desconto or 0, item.insumo_vinculado_id))
    if p.parcelas:
        for parc in p.parcelas:
            cur.execute("""INSERT INTO pedidos_parcelas
                (pedido_id, forma_pagamento, vencimento, valor)
                VALUES (?,?,?,?)""",
                (pedido_id, (parc.forma_pagamento or ""), (parc.vencimento or ""), parc.valor or 0))
    _auto_vincular_itens(conn)
    alertas = _alertas_estoque_para_pedidos(cur, [pedido_id])
    if p.arquivo_token:
        try:
            _vincular_original(conn, pedido_id, p.arquivo_token, p.arquivo_nome)
        except Exception:
            pass
    conn.commit()
    conn.close()
    return {"id": pedido_id, "numero_pedido": p.numero_pedido, "mensagem": "Pedido criado",
            "para_estoque_cliente": bool(p.para_estoque_cliente), "alertas_estoque": alertas}

def _vendedor_pode_mexer(cur, ped, id: int, current_user: dict, acao: str):
    """Vendedor (Comercial) só edita/exclui o próprio pedido, ainda Aberto e sem produção lançada."""
    if ped["vendedor_usuario_id"] != current_user["id"]:
        raise HTTPException(403, "Este pedido não é seu.")
    if (ped["status"] or "aberto") != "aberto":
        raise HTTPException(400, f"Só é possível {acao} pedidos ainda em aberto. Peça ao Gestor.")
    if cur.execute("SELECT 1 FROM producao_diaria WHERE pedido_numero=? LIMIT 1", (ped["numero_pedido"],)).fetchone() \
       or cur.execute("SELECT 1 FROM pedidos_itens WHERE pedido_id=? AND COALESCE(qtd_produzida,0) > 0 LIMIT 1", (id,)).fetchone():
        raise HTTPException(400, f"Este pedido já tem produção lançada. Peça ao Gestor para {acao}.")


@router.put("/{id}")
def atualizar_pedido(id: int, p: PedidoIn, current_user: dict = Depends(get_current_user)):
    conn = get_conn()
    cur = conn.cursor()
    atual = cur.execute("SELECT * FROM pedidos WHERE id=?", (id,)).fetchone()
    if not atual:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    if current_user.get("role") == "comercial":
        try:
            _vendedor_pode_mexer(cur, atual, id, current_user, "editar")
        except HTTPException:
            conn.close()
            raise
    numero_antigo = atual["numero_pedido"]
    if not p.numero_pedido or not str(p.numero_pedido).strip():
        last = cur.execute("SELECT numero_pedido FROM pedidos WHERE numero_pedido GLOB '[0-9]*' AND id<>? ORDER BY CAST(numero_pedido AS INTEGER) DESC LIMIT 1", (id,)).fetchone()
        if last and last[0].isdigit():
            p.numero_pedido = str(int(last[0]) + 1)
        else:
            p.numero_pedido = "1"
    p.numero_pedido = str(p.numero_pedido).strip()
    dup = cur.execute("SELECT id FROM pedidos WHERE numero_pedido=? AND id<>?", (p.numero_pedido, id)).fetchone()
    if dup:
        conn.close()
        raise HTTPException(400, f"Pedido número {p.numero_pedido} já existe (pedido #{dup['id']}).")

    # Campos financeiros não enviados (None) mantêm o valor atual — antes eram zerados.
    acrescimo = atual["acrescimo"] if p.acrescimo is None else p.acrescimo
    frete = atual["frete"] if p.frete is None else p.frete
    desconto_global = atual["desconto_global"] if p.desconto_global is None else p.desconto_global
    cur.execute("""UPDATE pedidos SET
        numero_pedido=?, cliente_id=?, prazo_entrega=?, vendedor=?, observacoes=?, acrescimo=?, frete=?, desconto_global=?, precisa_pintura=?
        WHERE id=?""",
        (p.numero_pedido, p.cliente_id, (p.prazo_entrega or ""), p.vendedor, p.observacoes, acrescimo or 0, frete or 0, desconto_global or 0, 1 if p.precisa_pintura else 0, id))
    # Vendedor: se o nome mudou, refaz o vínculo; senão mantém (inclusive atribuição manual)
    if (atual["vendedor"] or "").strip() != (p.vendedor or "").strip():
        vincular_pedido(conn, id, forcar=True)
    else:
        vincular_pedido(conn, id)

    # Produção, pintura e movimentações de estoque se ligam ao pedido pelo NÚMERO:
    # se o número mudou, migra os vínculos para não deixar histórico órfão.
    if numero_antigo and numero_antigo != p.numero_pedido:
        for tabela in ("producao_diaria", "producao_pintura", "estoque_movimentacoes"):
            cur.execute(f"UPDATE {tabela} SET pedido_numero=? WHERE pedido_numero=?", (p.numero_pedido, numero_antigo))

    # Itens: atualiza os existentes NO LUGAR (preserva id, status, qtd_produzida,
    # status_separacao e programação de separação), insere os novos e remove só os
    # que saíram do pedido. Antes tudo era apagado e recriado.
    existentes = {r["id"]: r for r in cur.execute("SELECT * FROM pedidos_itens WHERE pedido_id=?", (id,)).fetchall()}
    usados = set()

    def _achar_existente(item):
        if item.id and item.id in existentes and item.id not in usados:
            return item.id
        # Cliente que não enviou o id: casa por descrição, na ordem (aguenta itens repetidos)
        chave = (item.descricao or "").strip().upper()
        for eid, r in existentes.items():
            if eid not in usados and (r["descricao"] or "").strip().upper() == chave:
                return eid
        return None

    reabrir = []   # itens concluídos que receberam complemento
    for item in p.itens:
        eid = _achar_existente(item)
        vunit = item.valor_unitario or 0.0
        if eid is not None:
            usados.add(eid)
            if vunit == 0.0:
                vunit = existentes[eid]["valor_unitario"] or 0.0
        if vunit == 0.0 and item.produto_id:
            p_info = cur.execute("SELECT preco FROM estoque_produtos WHERE id=?", (item.produto_id,)).fetchone()
            if p_info:
                vunit = p_info["preco"] or 0.0
        if eid is not None:
            cur.execute("""UPDATE pedidos_itens SET
                produto_id=?, descricao=?, quantidade=?, unidade=?, valor_unitario=?, desconto=?, insumo_vinculado_id=?
                WHERE id=?""",
                (item.produto_id, item.descricao, item.quantidade, item.unidade, vunit, item.desconto or 0, item.insumo_vinculado_id, eid))
            # Complemento: aumentou a quantidade de um item de produção que já estava concluído
            # (produzido/entregue) → o item volta para produção para aceitar o lançamento do restante.
            ant = existentes[eid]
            nova_q = item.quantidade or 0
            if (nova_q > (ant["quantidade"] or 0) and nova_q > (ant["qtd_produzida"] or 0)
                    and ant["status"] in ("produzido", "entregue") and not _item_eh_revenda(cur, item.produto_id)):
                cur.execute("UPDATE pedidos_itens SET status=? WHERE id=?",
                            ("em_producao" if (ant["qtd_produzida"] or 0) > 0 else "aberto", eid))
                reabrir.append(f"{item.descricao}: {(ant['quantidade'] or 0):g} → {nova_q:g}")
        else:
            cur.execute("""INSERT INTO pedidos_itens
                (pedido_id, produto_id, descricao, quantidade, unidade, valor_unitario, desconto, insumo_vinculado_id, qtd_produzida, status)
                VALUES (?,?,?,?,?,?,?,?,0,'aberto')""",
                (id, item.produto_id, item.descricao, item.quantidade, item.unidade, vunit, item.desconto or 0, item.insumo_vinculado_id))

    removidos = [eid for eid in existentes if eid not in usados]
    for eid in removidos:
        # programação de separação aponta pro item (FK sem CASCADE): sai junto com ele
        cur.execute("DELETE FROM producao_programada WHERE pedido_item_id=?", (eid,))
        cur.execute("DELETE FROM pedidos_itens WHERE id=?", (eid,))

    # Parcelas: só substitui se vieram no payload.
    if p.parcelas is not None:
        cur.execute("DELETE FROM pedidos_parcelas WHERE pedido_id=?", (id,))
        for parc in p.parcelas:
            cur.execute("""INSERT INTO pedidos_parcelas
                (pedido_id, forma_pagamento, vencimento, valor)
                VALUES (?,?,?,?)""",
                (id, (parc.forma_pagamento or ""), (parc.vencimento or ""), parc.valor or 0))

    _gravar_info_producao(cur, id, p.info_producao, current_user)
    _auto_vincular_itens(conn)
    msg = "Pedido atualizado"
    if reabrir:
        # Pedido já concluído (produzido, na expedição ou entregue) volta para produção por causa do complemento
        st_ant = atual["status"]
        if st_ant not in ("aberto", "em_producao"):
            cur.execute("UPDATE pedidos SET status='em_producao' WHERE id=?", (id,))
        try:
            cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                           VALUES (?, 'complemento_pedido', 'pedidos', ?, ?, ?, 'em_producao')""",
                        (current_user.get("nome") or current_user.get("usuario") or "", id,
                         f"Pedido {p.numero_pedido}: " + "; ".join(reabrir), st_ant))
        except Exception:
            pass
        msg = "Pedido atualizado — complemento: o pedido voltou para produção para lançar o restante"
    _recalc_status_pedido(cur, id)
    conn.commit()
    conn.close()
    return {"mensagem": msg}

class DespachoIn(BaseModel):
    transportadora: Optional[str] = ""
    nota_fiscal: Optional[str] = ""
    rastreio: Optional[str] = ""
    volumes: Optional[int] = 0
    previsao_entrega: Optional[str] = ""
    frete: Optional[float] = 0
    frete_pago: Optional[float] = 0
    obs_envio: Optional[str] = ""
    data_despacho: Optional[str] = ""
    # Endereço de entrega deste pedido (None = não mexer)
    entrega_cep: Optional[str] = None
    entrega_logradouro: Optional[str] = None
    entrega_numero: Optional[str] = None
    entrega_complemento: Optional[str] = None
    entrega_bairro: Optional[str] = None
    entrega_cidade: Optional[str] = None
    entrega_uf: Optional[str] = None
    atualizar_cadastro_cliente: Optional[bool] = False

class EntregaIn(BaseModel):
    data_entrega: Optional[str] = ""

@router.post("/{id}/despachar")
def despachar_pedido(id: int, body: DespachoIn, current_user: dict = Depends(get_current_user)):
    """Expedição lança a NF e conclui o envio por transportadora.
    Só vale para pedido liberado pelo vendedor (Aguardando NF) ou para corrigir
    um já enviado. O Gestor pode despachar direto um Produzido, como exceção."""
    exigir_permissao("expedicao", "despachar", current_user)
    data_desp = (body.data_despacho or "").strip() or datetime.datetime.now().strftime("%Y-%m-%d")
    conn = get_conn()
    ped = conn.execute("SELECT id, status FROM pedidos WHERE id=?", (id,)).fetchone()
    if not ped:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    permitidos = ("aguardando_nf", "enviado")
    if current_user.get("role") == "gestor":
        permitidos = permitidos + ("produzido",)
    if ped["status"] not in permitidos:
        conn.close()
        if ped["status"] == "produzido":
            raise HTTPException(400, "Este pedido ainda aguarda o vendedor informar a transportadora e o frete.")
        raise HTTPException(400, "Este pedido não está liberado para despacho.")
    if not (body.nota_fiscal or "").strip():
        conn.close()
        raise HTTPException(400, "Informe o número da nota fiscal.")
    if not (body.transportadora or "").strip():
        conn.close()
        raise HTTPException(400, "Informe a transportadora.")
    # Bloqueia despacho se houver itens de revenda (tampas) ainda nao separados
    pend = _revenda_pendente(conn, id)
    if pend > 0:
        conn.close()
        raise HTTPException(400, f"Ha {pend} item(ns) de revenda/tampa pendente(s) de separacao. Separe antes de despachar.")
    conn.execute(
        """UPDATE pedidos SET transportadora=?, nota_fiscal=?, rastreio=?, volumes=?,
           previsao_entrega=?, frete=?, frete_pago=?, obs_envio=?, data_despacho=?, status='enviado'
           WHERE id=?""",
        ((body.transportadora or "").strip(), (body.nota_fiscal or "").strip(),
         (body.rastreio or "").strip(), int(body.volumes or 0),
         (body.previsao_entrega or "").strip(), float(body.frete or 0), float(body.frete_pago or 0),
         (body.obs_envio or "").strip(), data_desp, id))
    if ped["status"] != "enviado":
        conn.execute("UPDATE pedidos SET concluido_por=? WHERE id=?", (_nome_usuario(current_user), id))
        _marcar_usuario_hist(conn, id, current_user)

    campos_end = ("cep", "logradouro", "numero", "complemento", "bairro", "cidade", "uf")
    if any(getattr(body, "entrega_" + c) is not None for c in campos_end):
        end = {c: (getattr(body, "entrega_" + c) or "").strip() for c in campos_end}
        end["cep"] = "".join(ch for ch in end["cep"] if ch.isdigit())
        end["uf"] = end["uf"].upper()[:2]
        conn.execute("""UPDATE pedidos SET entrega_cep=?, entrega_logradouro=?, entrega_numero=?,
                        entrega_complemento=?, entrega_bairro=?, entrega_cidade=?, entrega_uf=? WHERE id=?""",
                     (end["cep"], end["logradouro"], end["numero"], end["complemento"],
                      end["bairro"], end["cidade"], end["uf"], id))
        if body.atualizar_cadastro_cliente:
            ped = conn.execute("SELECT cliente_id, numero_pedido FROM pedidos WHERE id=?", (id,)).fetchone()
            if ped:
                conn.execute("""UPDATE pedidos_clientes SET cep=?, logradouro=?, numero=?, complemento=?,
                                bairro=?, cidade=?, uf=? WHERE id=?""",
                             (end["cep"], end["logradouro"], end["numero"], end["complemento"],
                              end["bairro"], end["cidade"], end["uf"], ped["cliente_id"]))
                usuario = current_user.get("nome") or current_user.get("username") or "sistema"
                conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                               VALUES (?, 'atualizar_endereco', 'pedidos_clientes', ?, ?, '', ?)""",
                             (usuario, ped["cliente_id"],
                              f"Endereço do cliente atualizado no despacho do pedido '{ped['numero_pedido']}'",
                              f"{end['logradouro']}, {end['numero']} - {end['bairro']} - {end['cidade']}/{end['uf']} - CEP {end['cep']}"))
    conn.commit(); conn.close()
    return {"mensagem": "Pedido despachado", "status": "enviado"}

@router.post("/{id}/confirmar-entrega")
def confirmar_entrega(id: int, body: EntregaIn, current_user: dict = Depends(get_current_user)):
    exigir_permissao("expedicao", "despachar", current_user)
    data_ent = (body.data_entrega or "").strip() or datetime.datetime.now().strftime("%Y-%m-%d")
    conn = get_conn()
    ped = conn.execute("SELECT status FROM pedidos WHERE id=?", (id,)).fetchone()
    if not ped:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    if ped["status"] != "enviado" and current_user.get("role") != "gestor":
        conn.close()
        raise HTTPException(400, "Só pedidos enviados podem ser confirmados como entregues.")
    conn.execute("UPDATE pedidos SET status='entregue', data_entrega=? WHERE id=?", (data_ent, id))
    _marcar_usuario_hist(conn, id, current_user)
    conn.execute("UPDATE pedidos_itens SET status='entregue' WHERE pedido_id=?", (id,))
    conn.commit(); conn.close()
    return {"mensagem": "Entrega confirmada", "status": "entregue"}

@router.post("/{id}/desfazer-despacho")
def desfazer_despacho(id: int, current_user: dict = Depends(get_current_user)):
    """Desfaz a conclusão feita pela Expedição:
    - enviado  → volta para Aguardando NF (mantém transportadora/frete do vendedor);
    - retirado → volta para Aguardando retirada.
    Pedidos despachados antes do fluxo novo (sem frete definido pelo vendedor)
    voltam para Produzido, como era antes."""
    exigir_permissao("expedicao", "desfazer", current_user)
    conn = get_conn()
    ped = conn.execute("SELECT id, status, numero_pedido, envio_definido_em FROM pedidos WHERE id=?", (id,)).fetchone()
    if not ped:
        conn.close()
        raise HTTPException(404, "Pedido não encontrado")
    if ped["status"] not in ("enviado", "retirado"):
        conn.close()
        raise HTTPException(400, "Só é possível desfazer pedidos enviados ou retirados.")
    if ped["status"] == "retirado":
        novo = "aguardando_retirada"
        conn.execute("""UPDATE pedidos SET status=?, nota_fiscal=NULL, volumes=NULL, obs_envio=NULL,
                        data_despacho=NULL, concluido_por=NULL WHERE id=?""", (novo, id))
    elif ped["envio_definido_em"]:
        novo = "aguardando_nf"
        conn.execute("""UPDATE pedidos SET status=?, nota_fiscal=NULL, rastreio=NULL, volumes=NULL,
                        frete_pago=0, obs_envio=NULL, data_despacho=NULL, concluido_por=NULL WHERE id=?""", (novo, id))
    else:
        novo = "produzido"
        conn.execute("""UPDATE pedidos SET status=?, transportadora=NULL, nota_fiscal=NULL,
                        rastreio=NULL, volumes=NULL, frete=0, frete_pago=0, obs_envio=NULL,
                        data_despacho=NULL, previsao_entrega=NULL, concluido_por=NULL WHERE id=?""", (novo, id))
    _marcar_usuario_hist(conn, id, current_user)
    conn.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                   VALUES (?, 'desfazer_despacho', 'pedidos', ?, ?, ?, ?)""",
                (_nome_usuario(current_user), id, f"Conclusão desfeita do pedido '{ped['numero_pedido']}'", ped["status"], novo))
    conn.commit()
    conn.close()
    return {"mensagem": "Desfeito — o pedido voltou para a fila da Expedição", "status": novo}

@router.put("/{id}/status")
def atualizar_status_pedido(id: int, body: StatusItemIn, current_user: dict = Depends(get_current_user)):
    validos = STATUS_VALIDOS_PEDIDO
    if body.status not in validos:
        raise HTTPException(400, f"Status inválido. Use: {validos}")
    if body.status in STATUS_LIBERADOS + STATUS_CONCLUIDOS:
        exigir_gestor(current_user)
    conn = get_conn()
    conn.execute("UPDATE pedidos SET status=? WHERE id=?", (body.status, id))
    _marcar_usuario_hist(conn, id, current_user)
    conn.commit()
    conn.close()
    return {"mensagem": "Status atualizado"}

@router.delete("/{id}")
def deletar_pedido(id: int, current_user = Depends(get_current_user)):
    conn = get_conn()
    try:
        cur = conn.cursor()

        # 1. Buscar o pedido (número para o histórico do estoque)
        ped = cur.execute("SELECT numero_pedido, status, vendedor_usuario_id FROM pedidos WHERE id=?", (id,)).fetchone()
        if not ped:
            raise HTTPException(404, "Pedido não encontrado")
        numero_pedido = ped["numero_pedido"]

        # 2. Permissão: quem tem "excluir pedidos" exclui; o vendedor (Comercial ou marcado
        #    "Também é vendedor") exclui o PRÓPRIO pedido em aberto sem precisar dela.
        tem_perm = current_user.get("role") == "gestor" or verificar_permissao("pedidos", "deletar", current_user)
        modo_vendedor = current_user.get("role") == "comercial" or (not tem_perm and vendedor_dono(current_user, ped))
        if not tem_perm and not modo_vendedor:
            raise HTTPException(403, "Você não tem permissão para excluir pedidos.")

        # Vendedor: só o próprio pedido, ainda Aberto e sem produção lançada.
        if modo_vendedor:
            if ped["vendedor_usuario_id"] != current_user["id"]:
                raise HTTPException(403, "Este pedido não é seu.")
            eh_entrega_estoque = cur.execute("SELECT COALESCE(origem_estoque_cliente,0) FROM pedidos WHERE id=?", (id,)).fetchone()[0]
            if eh_entrega_estoque:
                if ped["status"] != "produzido":
                    raise HTTPException(400, "Esta entrega já foi liberada para a Expedição. Volte o envio antes de excluir.")
            elif (ped["status"] or "aberto") != "aberto":
                raise HTTPException(400, "Só é possível excluir pedidos ainda em aberto. Peça ao Gestor.")
            if not eh_entrega_estoque and (
                    cur.execute("SELECT 1 FROM producao_diaria WHERE pedido_numero=? LIMIT 1", (numero_pedido,)).fetchone()
                    or cur.execute("SELECT 1 FROM pedidos_itens WHERE pedido_id=? AND COALESCE(qtd_produzida,0) > 0 LIMIT 1", (id,)).fetchone()):
                raise HTTPException(400, "Este pedido já tem produção lançada. Peça ao Gestor para excluir.")

        # 3. Excluir lançamentos de produção vinculados a este pedido (pelo número),
        # revertendo a baixa/sobra/perda de estoque de cada um. Sem isso, o produto
        # ficava "preso" fora do estoque e o operador precisava caçar e apagar
        # cada lançamento manualmente depois de excluir o pedido.
        lancamentos = cur.execute(
            "SELECT id FROM producao_diaria WHERE pedido_numero = ?", (numero_pedido,)
        ).fetchall()
        for lanc in lancamentos:
            lanc_id = lanc["id"]
            _reverter_estoque_producao(cur, lanc_id, _nome_usuario(current_user), f"excluído junto com o pedido {numero_pedido}")
            cur.execute("DELETE FROM producao_diaria_itens WHERE producao_diaria_id = ?", (lanc_id,))
            cur.execute("DELETE FROM producao_diaria WHERE id = ?", (lanc_id,))

        # 4. Buscar todos os itens do pedido que estão com status 'entregue' (separados) e possuem produto_id
        itens_com_estoque = cur.execute("""
            SELECT i.produto_id, i.quantidade, ep.nome as produto_nome
            FROM pedidos_itens i
            JOIN estoque_produtos ep ON i.produto_id = ep.id
            WHERE i.pedido_id = ? AND i.status = 'entregue'
        """, (id,)).fetchall()

        # 5. Devolver a quantidade ao estoque de cada item
        from datetime import date
        for item in itens_com_estoque:
            produto_id = item["produto_id"]
            qtd = item["quantidade"] or 0.0
            if qtd <= 0:
                continue
                
            # Obter saldo atual
            row_saldo = cur.execute("SELECT quantidade FROM estoque_saldo WHERE produto_id=?", (produto_id,)).fetchone()
            saldo_anterior = row_saldo["quantidade"] if row_saldo else 0.0
            saldo_posterior = saldo_anterior + qtd
            
            # Registrar movimentação de entrada (estorno)
            motivo = f"Estorno exclusão pedido {numero_pedido}"
            cur.execute("""
                INSERT INTO estoque_movimentacoes
                (produto_id, tipo, quantidade, saldo_anterior, saldo_posterior, motivo, data)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (produto_id, "saida" if qtd < 0 else "entrada", abs(qtd), saldo_anterior, saldo_posterior, motivo, str(date.today())))
            
            # Atualizar saldo
            if row_saldo:
                cur.execute("""
                    UPDATE estoque_saldo 
                    SET quantidade=?, ultima_atualizacao=datetime('now') 
                    WHERE produto_id=?
                """, (saldo_posterior, produto_id))
            else:
                cur.execute("""
                    INSERT INTO estoque_saldo (produto_id, quantidade) 
                    VALUES (?, ?)
                """, (produto_id, saldo_posterior))

        # 6. Excluir o pedido e suas dependências
        cur.execute("""DELETE FROM producao_programada WHERE pedido_item_id IN
                       (SELECT id FROM pedidos_itens WHERE pedido_id=?)""", (id,))
        cur.execute("DELETE FROM pedidos_parcelas WHERE pedido_id=?", (id,))
        cur.execute("DELETE FROM pedidos_itens WHERE pedido_id=?", (id,))
        cur.execute("DELETE FROM pedidos_status_hist WHERE pedido_id=?", (id,))
        cur.execute("DELETE FROM pedidos_volume_itens WHERE volume_id IN (SELECT id FROM pedidos_volumes WHERE pedido_id=?)", (id,))
        cur.execute("DELETE FROM pedidos_volumes WHERE pedido_id=?", (id,))
        _orig = cur.execute("SELECT arquivo_original FROM pedidos WHERE id=?", (id,)).fetchone()
        if _orig and _orig["arquivo_original"]:
            try:
                os.remove(os.path.join(_pasta_originais(), os.path.basename(_orig["arquivo_original"])))
            except OSError:
                pass
        for _r in cur.execute("SELECT nf_arquivo FROM pedidos_remessas WHERE pedido_id=? AND nf_arquivo IS NOT NULL", (id,)).fetchall():
            try:
                os.remove(os.path.join(_pasta_nf(), os.path.basename(_r["nf_arquivo"])))
            except OSError:
                pass
        cur.execute("DELETE FROM pedidos_remessa_itens WHERE remessa_id IN (SELECT id FROM pedidos_remessas WHERE pedido_id=?)", (id,))
        cur.execute("DELETE FROM pedidos_remessas WHERE pedido_id=?", (id,))
        # Estoque do cliente: entrega excluída devolve o saldo; pedido de origem excluído tira a entrada
        if cur.execute("SELECT 1 FROM estoque_cliente_mov WHERE pedido_id=? AND tipo='entrada' LIMIT 1", (id,)).fetchone():
            neg = _estoque_ja_usado(conn, id)
            if neg:
                raise HTTPException(400, f"Não dá para excluir: parte deste estoque ({neg}) já foi entregue ao cliente.")
        cur.execute("DELETE FROM estoque_cliente_mov WHERE pedido_id=?", (id,))
        nf_pdf = cur.execute("SELECT nf_arquivo FROM pedidos WHERE id=?", (id,)).fetchone()
        cur.execute("DELETE FROM pedidos WHERE id=?", (id,))
        cur.execute("""INSERT INTO auditoria (usuario, acao, entidade, entidade_id, descricao, valor_anterior, valor_novo)
                       VALUES (?, 'excluir_pedido', 'pedidos', ?, ?, ?, '')""",
                    (_nome_usuario(current_user), id, f"Pedido '{numero_pedido}' excluído", ped["status"] or ""))
        
        conn.commit()
        if nf_pdf and nf_pdf["nf_arquivo"]:
            try:
                os.remove(os.path.join(_pasta_nf(), os.path.basename(nf_pdf["nf_arquivo"])))
            except OSError:
                pass
    finally:
        conn.close()
    return {"mensagem": "Pedido removido"}


# ─── ITENS ────────────────────────────────────────────────────────────────────

@router.put("/itens/{id}/status")
def atualizar_status_item(id: int, body: StatusItemIn):
    validos = ["aberto", "em_producao", "produzido", "enviado", "entregue"]
    if body.status not in validos:
        raise HTTPException(400, f"Status inválido. Use: {validos}")
    conn = get_conn()
    cur = conn.cursor()
    
    item = cur.execute("SELECT * FROM pedidos_itens WHERE id=?", (id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(404, "Item do pedido não encontrado")
        
    pid = item["pedido_id"]
    
    # Produção parcial NÃO divide mais o item em duas linhas: a linha mantém a
    # quantidade original do pedido e só acumula qtd_produzida (o detalhe de cada
    # dia fica no histórico de produção). Dividir alterava o pedido original e as
    # linhas novas nasciam sem valor, desconto e insumo vinculado.
    # `split_if_partial` continua aceito só por compatibilidade com telas antigas.
    if body.qtd_produzida is not None:
        cur.execute("UPDATE pedidos_itens SET status=?, qtd_produzida=? WHERE id=?",
                    (body.status, body.qtd_produzida, id))
    else:
        cur.execute("UPDATE pedidos_itens SET status=? WHERE id=?", (body.status, id))

    # Recalcular status do pedido pai
    item = cur.execute("SELECT pedido_id FROM pedidos_itens WHERE id=?", (id,)).fetchone()
    if item:
        pid = item["pedido_id"]
        _recalc_status_pedido(cur, pid)

    conn.commit()
    conn.close()
    return {"mensagem": "Item atualizado"}

@router.post("/itens/{id}/separar-revenda")
def separar_revenda_item(id: int, body: SepararRevendaIn):
    """Marca um item de revenda como Separado/Entregue (ou desfaz), dando baixa
    (ou estorno) no estoque do produto vinculado. Permite saldo negativo, mas
    sinaliza falta de saldo para o frontend alertar."""
    from datetime import date
    conn = get_conn()
    cur = conn.cursor()
    item = cur.execute("SELECT * FROM pedidos_itens WHERE id=?", (id,)).fetchone()
    if not item:
        conn.close()
        raise HTTPException(404, "Item do pedido não encontrado")

    pid = item["pedido_id"]
    produto_id = item["produto_id"]
    qtd = item["quantidade"] or 0
    ped = cur.execute("SELECT numero_pedido FROM pedidos WHERE id=?", (pid,)).fetchone()
    numero = ped["numero_pedido"] if ped and ped["numero_pedido"] else pid

    def _mov(tipo, motivo):
        row = cur.execute("SELECT quantidade FROM estoque_saldo WHERE produto_id=?", (produto_id,)).fetchone()
        saldo = row["quantidade"] if row else 0
        novo = saldo + qtd if tipo == "entrada" else saldo - qtd
        cur.execute("""INSERT INTO estoque_movimentacoes
                       (produto_id, tipo, quantidade, saldo_anterior, saldo_posterior, motivo, data)
                       VALUES (?,?,?,?,?,?,?)""",
                    (produto_id, tipo, qtd, saldo, novo, motivo, str(date.today())))
        if row:
            cur.execute("UPDATE estoque_saldo SET quantidade=?, ultima_atualizacao=datetime('now') WHERE produto_id=?",
                        (novo, produto_id))
        else:
            cur.execute("INSERT INTO estoque_saldo (produto_id, quantidade) VALUES (?, ?)", (produto_id, novo))
        return saldo, novo

    marcar = body.marcar
    indo_entregue = marcar and item["status"] != "entregue"
    voltando = (not marcar) and item["status"] == "entregue"

    sem_vinculo = False
    saldo_atual = None

    if indo_entregue:
        if produto_id:
            # Bloqueia de verdade: não deixa separar mais do que existe em
            # estoque (antes disso era permitido e só avisava depois — o
            # aviso passava despercebido e o saldo ficava negativo sem
            # ninguém perceber o motivo).
            saldo_row = cur.execute("SELECT quantidade FROM estoque_saldo WHERE produto_id=?", (produto_id,)).fetchone()
            saldo_disponivel = saldo_row["quantidade"] if saldo_row else 0
            if qtd > saldo_disponivel:
                conn.close()
                raise HTTPException(400, f"Saldo insuficiente para separar este item. Precisa de {qtd:g}, mas só tem {saldo_disponivel:g} em estoque.")
            saldo, novo = _mov("saida", f"Separação pedido {numero}")
            saldo_atual = novo
        else:
            sem_vinculo = True
        cur.execute("UPDATE pedidos_itens SET status='entregue', qtd_produzida=? WHERE id=?", (qtd, id))
    elif voltando:
        if produto_id:
            saldo, novo = _mov("entrada", f"Estorno separação pedido {numero}")
            saldo_atual = novo
        cur.execute("UPDATE pedidos_itens SET status='aberto', qtd_produzida=0 WHERE id=?", (id,))
    else:
        # sem transição de estoque; apenas garante o status alvo
        if marcar:
            cur.execute("UPDATE pedidos_itens SET status='entregue', qtd_produzida=? WHERE id=?", (qtd, id))
        else:
            cur.execute("UPDATE pedidos_itens SET status='aberto', qtd_produzida=0 WHERE id=?", (id,))

    _recalc_status_pedido(cur, pid)
    conn.commit()
    conn.close()
    return {
        "mensagem": "Item separado/entregue" if marcar else "Marcação desfeita",
        "sem_vinculo": sem_vinculo,
        "saldo_atual": saldo_atual,
    }

@router.put("/itens/{id}/produto")
def vincular_produto_item(id: int, body: dict):
    conn = get_conn()
    produto_id = body.get('produto_id')
    conn.execute("UPDATE pedidos_itens SET produto_id = ? WHERE id = ?", (produto_id, id))
    conn.commit()
    conn.close()
    return {"mensagem": "Produto vinculado", "produto_id": produto_id}

@router.delete("/itens/{id}")
def deletar_item(id: int, current_user = Depends(get_current_user)):
    conn = get_conn()
    try:
        # 1. Verificar permissão para editar pedidos (excluir item é parte de editar)
        if not verificar_permissao("pedidos", "editar", current_user):
            raise HTTPException(403, "Você não tem permissão para editar pedidos.")

        cur = conn.cursor()

        # 2. Obter informações do item e do número do pedido
        item = cur.execute("""
            SELECT i.pedido_id, i.produto_id, i.quantidade, i.status, p.numero_pedido
            FROM pedidos_itens i
            JOIN pedidos p ON i.pedido_id = p.id
            WHERE i.id = ?
        """, (id,)).fetchone()
        
        if not item:
            raise HTTPException(404, "Item do pedido não encontrado")

        pedido_id = item["pedido_id"]
        produto_id = item["produto_id"]
        qtd = item["quantidade"] or 0.0
        status_item = item["status"]
        numero_pedido = item["numero_pedido"]

        # 3. Se o item estava separado ('entregue'), estornar o estoque
        if status_item == "entregue" and produto_id:
            from datetime import date
            row_saldo = cur.execute("SELECT quantidade FROM estoque_saldo WHERE produto_id=?", (produto_id,)).fetchone()
            saldo_anterior = row_saldo["quantidade"] if row_saldo else 0.0
            saldo_posterior = saldo_anterior + qtd
            
            motivo = f"Estorno exclusão item pedido {numero_pedido}"
            cur.execute("""
                INSERT INTO estoque_movimentacoes
                (produto_id, tipo, quantidade, saldo_anterior, saldo_posterior, motivo, data)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (produto_id, "saida" if qtd < 0 else "entrada", abs(qtd), saldo_anterior, saldo_posterior, motivo, str(date.today())))
            
            if row_saldo:
                cur.execute("""
                    UPDATE estoque_saldo 
                    SET quantidade=?, ultima_atualizacao=datetime('now') 
                    WHERE produto_id=?
                """, (saldo_posterior, produto_id))
            else:
                cur.execute("""
                    INSERT INTO estoque_saldo (produto_id, quantidade) 
                    VALUES (?, ?)
                """, (produto_id, saldo_posterior))

        # 4. Deletar programação de separação vinculada (se houver) e o item
        cur.execute("DELETE FROM producao_programada WHERE pedido_item_id=?", (id,))
        cur.execute("DELETE FROM pedidos_itens WHERE id=?", (id,))
        
        # 5. Recalcular o status do pedido
        _recalc_status_pedido(cur, pedido_id)
        
        conn.commit()
    finally:
        conn.close()
    return {"mensagem": "Item removido"}


# ─── ALERTAS ─────────────────────────────────────────────────────────────────