/* Relatório "Produção por cliente" — quanto foi PRODUZIDO para um cliente num período,
   pela data do lançamento da produção. Usado no sistema (Relatórios e aba Clientes) e na
   ficha do cliente do Portal Comercial. Não depende do app.js: usa api() ou req(). */
(function () {
  const _get = p => (window.api || window.req)(p);
  const _esc = v => String(v ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const _num = v => Number(v || 0).toLocaleString('pt-BR', { maximumFractionDigits: 2 });
  const _data = s => { if (!s) return '—'; const [a, m, d] = String(s).slice(0, 10).split('-'); return d ? `${d}/${m}/${a}` : s; };
  const _iso = d => d.toISOString().slice(0, 10);
  const STATUS = { aberto: 'Aberto', em_producao: 'Em produção', produzido: 'Produzido', em_estoque: 'Em estoque do cliente',
    aguardando_nf: 'Aguardando NF', aguardando_retirada: 'Aguardando retirada', enviado: 'Enviado', retirado: 'Retirado', entregue: 'Entregue' };

  let _dados = null, _cid = null, _clientes = null;

  function _overlay() {
    let ov = document.getElementById('pcli-ov');
    if (ov) return ov;
    ov = document.createElement('div');
    ov.id = 'pcli-ov';
    ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9500;display:flex;align-items:flex-start;justify-content:center;padding:4vh 12px;overflow:auto';
    ov.innerHTML = `
      <div role="dialog" aria-label="Produção por cliente" style="background:var(--surface,#1b1e24);color:var(--text,#e9ebee);border:1px solid var(--border,#333);border-radius:14px;width:min(1050px,100%);padding:20px">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
          <h3 style="margin:0;font-size:20px;flex:1">🏭 Produção por cliente</h3>
          <button type="button" class="btn btn-secondary" onclick="fecharProducaoCliente()">Fechar</button>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:14px">
          <div style="flex:1;min-width:260px;position:relative">
            <label for="pcli-busca" style="font-size:12px;color:var(--muted,#999)">Cliente</label>
            <input id="pcli-busca" autocomplete="off" placeholder="Digite nome, fantasia ou CNPJ…" style="width:100%" oninput="_pcliBusca()">
            <div id="pcli-lista" style="display:none;position:absolute;left:0;right:0;top:100%;max-height:260px;overflow:auto;background:var(--surface2,#23272f);border:1px solid var(--border,#333);border-radius:8px;z-index:2"></div>
          </div>
          <div><label for="pcli-ini" style="font-size:12px;color:var(--muted,#999)">Produzido de</label><br><input type="date" id="pcli-ini"></div>
          <div><label for="pcli-fim" style="font-size:12px;color:var(--muted,#999)">até</label><br><input type="date" id="pcli-fim"></div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('mes')">Este mês</button>
            <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('ant')">Mês passado</button>
            <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('ano')">Este ano</button>
          </div>
          <div style="display:flex;gap:6px;margin-left:auto">
            <button type="button" class="btn btn-primary" onclick="_pcliGerar()">↻ Gerar</button>
            <button type="button" class="btn btn-secondary" onclick="_pcliImprimir()">🖨️ Imprimir / PDF</button>
            <button type="button" class="btn btn-secondary" onclick="_pcliExcel()">⬇ Excel</button>
          </div>
        </div>
        <div id="pcli-prev" style="background:#fff;color:#111;border-radius:10px;padding:18px;max-height:62vh;overflow:auto"></div>
      </div>`;
    ov.addEventListener('click', e => { if (e.target === ov) fecharProducaoCliente(); });
    document.body.appendChild(ov);
    return ov;
  }

  async function abrirProducaoCliente(cid, nome) {
    const ov = _overlay();
    ov.style.display = 'flex';
    _cid = cid || null;
    document.getElementById('pcli-busca').value = nome || '';
    if (!document.getElementById('pcli-ini').value) _pcliPeriodo('mes', true);
    const prev = document.getElementById('pcli-prev');
    if (_cid) _pcliGerar();
    else { prev.innerHTML = '<p style="color:#666">Escolha o cliente e o período.</p>'; document.getElementById('pcli-busca').focus(); }
  }
  function fecharProducaoCliente() { const ov = document.getElementById('pcli-ov'); if (ov) ov.style.display = 'none'; }

  function _pcliPeriodo(tipo, semGerar) {
    const h = new Date(); let a, b;
    if (tipo === 'ant') { a = new Date(h.getFullYear(), h.getMonth() - 1, 1); b = new Date(h.getFullYear(), h.getMonth(), 0); }
    else if (tipo === 'ano') { a = new Date(h.getFullYear(), 0, 1); b = h; }
    else { a = new Date(h.getFullYear(), h.getMonth(), 1); b = h; }
    const off = d => new Date(d.getTime() - d.getTimezoneOffset() * 60000);
    document.getElementById('pcli-ini').value = _iso(off(a));
    document.getElementById('pcli-fim').value = _iso(off(b));
    if (!semGerar && _cid) _pcliGerar();
  }

  async function _pcliBusca() {
    const q = (document.getElementById('pcli-busca').value || '').toLowerCase().trim();
    const box = document.getElementById('pcli-lista');
    _cid = null;
    if (q.length < 2) { box.style.display = 'none'; return; }
    if (!_clientes) { try { _clientes = await _get('/pedidos/clientes'); } catch (e) { _clientes = []; } }
    const so = s => String(s || '').toLowerCase();
    const dig = q.replace(/\D/g, '');
    const m = _clientes.filter(c => so(c.razao_social).includes(q) || so(c.nome_fantasia).includes(q)
      || (dig.length >= 3 && String(c.cnpj || '').replace(/\D/g, '').includes(dig))).slice(0, 30);
    box.innerHTML = m.length ? m.map(c => `<button type="button" onclick="_pcliEscolher(${c.id})" style="display:block;width:100%;text-align:left;padding:8px 12px;background:none;border:0;border-bottom:1px solid var(--border,#333);color:inherit;cursor:pointer">
        <b>${_esc(c.nome_fantasia || c.razao_social)}</b><br><span style="font-size:12px;color:var(--muted,#999)">${_esc(c.razao_social)}${c.cidade ? ' · ' + _esc(c.cidade) : ''}</span></button>`).join('')
      : '<div style="padding:10px 12px;color:var(--muted,#999)">Nenhum cliente encontrado.</div>';
    box.style.display = 'block';
  }
  function _pcliEscolher(id) {
    const c = (_clientes || []).find(x => x.id === id);
    _cid = id;
    document.getElementById('pcli-busca').value = c ? (c.nome_fantasia || c.razao_social) : '';
    document.getElementById('pcli-lista').style.display = 'none';
    _pcliGerar();
  }

  async function _pcliGerar() {
    const prev = document.getElementById('pcli-prev');
    if (!_cid) { prev.innerHTML = '<p style="color:#b45309">Escolha o cliente na lista.</p>'; return; }
    const ini = document.getElementById('pcli-ini').value, fim = document.getElementById('pcli-fim').value;
    prev.innerHTML = '<p style="color:#666">Gerando...</p>';
    try { _dados = await _get(`/pedidos/clientes/${_cid}/producao?ini=${ini}&fim=${fim}`); }
    catch (e) { prev.innerHTML = `<p style="color:#b91c1c">Não consegui gerar: ${_esc(e.message)}</p>`; return; }
    prev.innerHTML = _html(_dados);
  }

  function _html(d) {
    const c = d.cliente || {}, r = d.resumo || {};
    const th = 'style="background:#333;color:#fff;padding:6px;text-align:left;font-size:11px"';
    const thr = 'style="background:#333;color:#fff;padding:6px;text-align:right;font-size:11px"';
    const td = 'style="padding:5px 6px;border-bottom:1px solid #ddd;font-size:12px;vertical-align:top"';
    const tdr = 'style="padding:5px 6px;border-bottom:1px solid #ddd;font-size:12px;text-align:right;white-space:nowrap"';
    const card = (rot, val) => `<div style="flex:1;min-width:120px;border:1px solid #ddd;border-radius:8px;padding:8px 10px">
      <div style="font-size:10px;text-transform:uppercase;color:#666;letter-spacing:.4px">${rot}</div>
      <div style="font-size:20px;font-weight:700">${val}</div></div>`;
    let h = `<div style="font-size:15px;font-weight:700">${_esc(c.nome_fantasia || c.razao_social)}</div>
      <div style="font-size:11px;color:#555;margin-bottom:10px">${_esc(c.razao_social)}${c.cnpj ? ' · CNPJ ' + _esc(c.cnpj) : ''}${c.cidade ? ' · ' + _esc(c.cidade) + (c.uf ? '/' + _esc(c.uf) : '') : ''}
      · Produzido de <b>${_data(d.ini)}</b> a <b>${_data(d.fim)}</b> (data do lançamento da produção)</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px">
        ${card('Copos produzidos', _num(r.total))}${card('Pedidos atendidos', r.pedidos || 0)}${card('Dias com produção', r.dias || 0)}${card('Lançamentos', r.lancamentos || 0)}
      </div>`;
    if (!r.total) return h + '<p style="color:#555">Nenhuma produção lançada para este cliente no período.</p>';
    h += `<div style="font-weight:700;font-size:13px;margin:4px 0 6px">Por produto</div>
      <table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Produto</th><th ${thr}>Produzido</th><th ${thr}>Pedidos</th></tr></thead><tbody>
      ${d.por_produto.map(g => `<tr><td ${td}>${_esc(g.produto)}</td><td ${tdr}><b>${_num(g.quantidade)}</b></td><td ${tdr}>${g.pedidos}</td></tr>`).join('')}
      </tbody></table>
      <div style="font-weight:700;font-size:13px;margin:4px 0 6px">Por pedido</div>
      <table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Pedido</th><th ${th}>Data do pedido</th><th ${thr}>Pedido (copos)</th><th ${thr}>Produzido no período</th><th ${thr}>Produzido no total</th><th ${th}>Situação</th></tr></thead><tbody>
      ${d.pedidos.map(p => `<tr><td ${td}><b>${_esc(p.numero_pedido)}</b></td><td ${td}>${_data(p.data_pedido)}</td><td ${tdr}>${_num(p.qtd_pedida)}</td><td ${tdr}><b>${_num(p.produzido_periodo)}</b></td><td ${tdr}>${_num(p.qtd_produzida_total)}</td><td ${td}>${_esc(STATUS[p.status] || p.status)}</td></tr>`).join('')}
      </tbody></table>
      <div style="font-weight:700;font-size:13px;margin:4px 0 6px">Lançamentos da produção</div>
      <table style="width:100%;border-collapse:collapse"><thead><tr><th ${th}>Data</th><th ${th}>Pedido</th><th ${th}>Produto</th><th ${th}>Operador</th><th ${th}>Máquina</th><th ${thr}>Quantidade</th></tr></thead><tbody>
      ${d.lancamentos.map(l => `<tr><td ${td}>${_data(l.data)}</td><td ${td}>${_esc(l.numero_pedido)}</td><td ${td}>${_esc(l.produto)}</td><td ${td}>${_esc(l.operador || '—')}</td><td ${td}>${_esc(l.maquina || '—')}</td><td ${tdr}>${_num(l.quantidade)}</td></tr>`).join('')}
      </tbody></table>`;
    return h;
  }

  function _pcliImprimir() {
    if (!_dados) return;
    const w = window.open('', '_blank');
    if (!w) { alert('O navegador bloqueou a janela de impressão. Libere pop-ups para este site.'); return; }
    const c = _dados.cliente || {};
    w.document.write(`<html><head><title>Produção por cliente – ${_esc(c.nome_fantasia || c.razao_social)}</title>
      <style>@page{size:A4;margin:12mm}body{font-family:Arial,sans-serif;color:#111;margin:0;-webkit-print-color-adjust:exact;print-color-adjust:exact}tr{page-break-inside:avoid}thead{display:table-header-group}</style></head>
      <body><div style="display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid #111;padding-bottom:6px;margin-bottom:12px">
      <div style="font-weight:800;font-size:18px">PRATIC RIO PRETO</div><div style="font-size:14px;font-weight:700">Produção por cliente</div></div>
      ${_html(_dados)}<div style="margin-top:14px;font-size:10px;color:#777">Gerado em ${new Date().toLocaleString('pt-BR')}</div></body></html>`);
    w.document.close();
    setTimeout(() => w.print(), 400);
  }

  function _pcliExcel() {
    if (!_dados) return;
    const c = _dados.cliente || {};
    const q = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
    const n = v => String(Number(v || 0)).replace('.', ',');
    const linhas = [
      ['Produção por cliente'], ['Cliente', c.razao_social], ['Nome fantasia', c.nome_fantasia || ''],
      ['Período (data da produção)', _data(_dados.ini) + ' a ' + _data(_dados.fim)], ['Copos produzidos', n(_dados.resumo.total)], [],
      ['Data', 'Pedido', 'Produto', 'Operador', 'Máquina', 'Quantidade'],
      ..._dados.lancamentos.map(l => [_data(l.data), l.numero_pedido, l.produto, l.operador || '', l.maquina || '', n(l.quantidade)]),
    ];
    const csv = '﻿' + linhas.map(l => l.map((v, i) => (l.length === 6 && i === 5) || (l[0] === 'Copos produzidos' && i === 1) ? v : q(v)).join(';')).join('\r\n');
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    a.download = `producao_${(c.nome_fantasia || c.razao_social || 'cliente').replace(/[^\w]+/g, '_')}_${_dados.ini}_${_dados.fim}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  Object.assign(window, { abrirProducaoCliente, fecharProducaoCliente, _pcliPeriodo, _pcliBusca, _pcliEscolher, _pcliGerar, _pcliImprimir, _pcliExcel });
})();
