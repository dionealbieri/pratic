"""Corte de ano ("📅 Pedidos para o próximo ano").

Pedido com DATA DO SAC (lançamento da venda; sem venda SAC, a data em que entrou no PRATIC)
depois da DATA DE CORTE fica para o próximo ano: ganha a etiqueta, vai para o fim da fila
de produção e sai de "Atrasados / Críticos" até a DATA DE INÍCIO. O prazo de entrega não muda.

Exceções por pedido (coluna pedidos.corte_excecao):
  'agora'   → pedido depois do corte que precisa sair agora
  'proximo' → pedido antes do corte que pode ficar para o próximo ano
Tudo configurável pelo gestor (tabela configuracoes); na data de início a etiqueta some sozinha.
"""
import datetime
import re

CHAVES = {
    "corte_ano_ativo": "0",
    "corte_ano_data": "",
    "corte_ano_inicio": "",
    "corte_ano_rotulo": "",
}
_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MESES = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto",
          "Setembro", "Outubro", "Novembro", "Dezembro"]


def _data_ok(v) -> str:
    v = str(v or "").strip()[:10]
    if not _DATA.match(v):
        return ""
    try:
        datetime.date.fromisoformat(v)
    except ValueError:
        return ""
    return v


def rotulo_padrao(corte: str, inicio: str) -> str:
    base = inicio or corte
    if not base:
        return "Próximo ano"
    d = datetime.date.fromisoformat(base)
    if not inicio:   # sem início definido: janeiro do ano seguinte ao corte
        return f"Janeiro/{d.year + 1}"
    return f"{_MESES[d.month - 1]}/{d.year}"


def config(conn) -> dict:
    vals = dict(CHAVES)
    try:
        for r in conn.execute("SELECT chave, valor FROM configuracoes WHERE chave LIKE 'corte_ano_%'"):
            vals[r["chave"]] = r["valor"] or ""
    except Exception:
        pass
    ativo = str(vals["corte_ano_ativo"]).strip() in ("1", "true", "True")
    corte = _data_ok(vals["corte_ano_data"])
    inicio = _data_ok(vals["corte_ano_inicio"])
    hoje = datetime.date.today().isoformat()
    vigente = bool(ativo and corte and (not inicio or hoje < inicio))
    return {
        "ativo": ativo, "corte": corte, "inicio": inicio,
        "rotulo": (vals["corte_ano_rotulo"] or "").strip() or rotulo_padrao(corte, inicio),
        "rotulo_salvo": (vals["corte_ano_rotulo"] or "").strip(),
        "vigente": vigente,
        "encerrado": bool(ativo and corte and inicio and hoje >= inicio),
    }


def _tem_sac(conn) -> bool:
    try:
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sac_vendas'").fetchone())
    except Exception:
        return False


def sql_data_pedido(conn, alias: str = "p") -> str:
    """Data do pedido para o corte: a do lançamento no SAC; sem venda SAC, a de entrada no PRATIC."""
    if _tem_sac(conn):
        return (f"COALESCE((SELECT MIN(substr(s.lancamento,1,10)) FROM sac_vendas s "
                f"WHERE s.pedido_id = {alias}.id AND COALESCE(s.lancamento,'') <> ''), "
                f"substr({alias}.created_at,1,10))")
    return f"substr({alias}.created_at,1,10)"


def sql_flag(conn, alias: str = "p", cfg: dict = None) -> str:
    """Expressão SQL 1/0: o pedido está no grupo do próximo ano agora? ('0' com o corte desligado)."""
    cfg = cfg or config(conn)
    if not cfg["vigente"]:
        return "0"
    corte = cfg["corte"]   # já validado (AAAA-MM-DD): seguro no SQL
    return (f"(CASE WHEN COALESCE({alias}.corte_excecao,'') = 'proximo' THEN 1 "
            f"WHEN COALESCE({alias}.corte_excecao,'') = 'agora' THEN 0 "
            f"WHEN {sql_data_pedido(conn, alias)} > '{corte}' THEN 1 ELSE 0 END)")


def sql_fora_atraso(conn, alias: str = "p", cfg: dict = None) -> str:
    """Trecho para somar no WHERE de Atrasados/Críticos: tira os pedidos do próximo ano."""
    f = sql_flag(conn, alias, cfg)
    return "" if f == "0" else f" AND {f} = 0 "
