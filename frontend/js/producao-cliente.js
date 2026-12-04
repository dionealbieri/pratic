/* Relatório "Produção por cliente" — quanto foi PRODUZIDO para um cliente (ou para todas as
   unidades da REDE dele, ex.: Calebito) num período, pela data do lançamento da produção.
   Usado no sistema (Relatórios e aba Clientes) e na ficha do cliente do Portal Comercial.
   Também tem o cadastro rápido das unidades de cada rede. Não depende do app.js: usa api() ou req(). */
(function () {
  const _call = (p, m, b) => (window.api || window.req)(p, m, b);
  const _get = p => _call(p);
  const _esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const _num = v => Number(v || 0).toLocaleString('pt-BR', { maximumFractionDigits: 2 });
  const _data = s => { if (!s) return '—'; const [a, m, d] = String(s).slice(0, 10).split('-'); return d ? `${d}/${m}/${a}` : s; };
  const _iso = d => new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  const _nome = c => (c && (String(c.nome_fantasia || '').trim() || c.razao_social)) || '';
  const STATUS = { aberto: 'Aberto', em_producao: 'Em produção', produzido: 'Produzido', em_estoque: 'Em estoque do cliente',
    aguardando_nf: 'Aguardando NF', aguardando_retirada: 'Aguardando retirada', enviado: 'Enviado', retirado: 'Retirado', entregue: 'Entregue' };
  const podeEditar = () => (typeof window.temPermissao === 'function' ? window.temPermissao('pedidos', 'editar') : true);

  // seleção atual: { cid, rede } — cid = cliente escolhido; rede = rede escolhida direto na busca
  let _dados = null, _sel = {}, _clientes = null, _redes = null;

  async function _carregarListas(forcar) {
    if (forcar || !_clientes) { try { _clientes = await _get('/pedidos/clientes'); } catch (e) { _clientes = []; } }
    if (forcar || !_redes) { try { _redes = await _get('/pedidos/redes'); } catch (e) { _redes = []; } }
  }

  function _overlay() {
    let ov = document.getElementById('pcli-ov');
    if (ov) return ov;
    ov = document.createElement('div');
    ov.id = 'pcli-ov';
    ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9500;display:flex;align-items:flex-start;justify-content:center;padding:4vh 12px;overflow:auto';
    const lbl = 'font-size:12px;color:var(--muted,#999)';
    ov.innerHTML = `
      <div role="dialog" aria-label="Produção por cliente" style="background:var(--surface,#1b1e24);color:var(--text,#e9ebee);border:1px solid var(--border,#333);border-radius:14px;width:min(1080px,100%);padding:20px">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:14px">
          <h3 style="margin:0;font-size:20px;flex:1">🏭 Produção por cliente</h3>
          <button type="button" class="btn btn-secondary" id="pcli-btn-redes" onclick="_pcliRedes()" title="Marcar quais clientes são unidades de uma rede (ex.: Calebito)">🔗 Redes de clientes</button>
          <button type="button" class="btn btn-secondary" onclick="fecharProducaoCliente()">Fechar</button>
        </div>
        <div id="pcli-relatorio">
          <div style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:10px">
            <div style="flex:1;min-width:260px;position:relative">
              <label for="pcli-busca" style="${lbl}">Cliente ou rede</label>
              <input id="pcli-busca" autocomplete="off" placeholder="Digite nome, fantasia, CNPJ ou a rede…" style="width:100%" oninput="_pcliBusca()">
              <div id="pcli-lista" style="display:none;position:absolute;left:0;right:0;top:100%;max-height:300px;overflow:auto;background:var(--surface2,#23272f);border:1px solid var(--border,#333);border-radius:8px;z-index:2"></div>
            </div>
            <div><label for="pcli-ini" style="${lbl}">Produzido de</label><br><input type="date" id="pcli-ini"></div>
            <div><label for="pcli-fim" style="${lbl}">até</label><br><input type="date" id="pcli-fim"></div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('mes')">Este mês</button>
              <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('ant')">Mês passado</button>
              <button type="button" class="btn btn-secondary" onclick="_pcliPeriodo('ano')">Este ano</button>
            </div>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:14px">
            <label id="pcli-rede-wrap" style="display:none;align-items:center;gap:8px;cursor:pointer;font-size:14px">
              <input type="checkbox" id="pcli-rede" checked onchange="_pcliGerar()" style="width:18px;height:18px">
              <span>Incluir todas as unidades da rede <b id="pcli-rede-nome"></b></span>
            </label>
            <div style="display:flex;gap:6px;margin-left:auto">
              <button type="button" class="btn btn-primary" onclick="_pcliGerar()">↻ Gerar</button>
              <button type="button" class="btn btn-secondary" onclick="_pcliImprimir()">🖨️ Imprimir / PDF</button>
              <button type="button" class="btn btn-secondary" onclick="_pcliExcel()">⬇ Excel</button>
            </div>
          </div>
          <div id="pcli-prev" style="background:#fff;color:#111;border-radius:10px;padding:18px;max-height:62vh;overflow:auto"></div>
        </div>
        <div id="pcli-redes" style="display:none"></div>
      </div>`;
    ov.addEventListener('click', e => { if (e.target === ov) fecharProducaoCliente(); });
    document.body.appendChild(ov);
    return ov;
  }

  async function abrirProducaoCliente(cid, nome) {
    const ov = _overlay();
    ov.style.display = 'flex';
    document.getElementById('pcli-btn-redes').style.display = podeEditar() ? '' : 'none';
    _pcliMostrar('relatorio');
    _sel = cid ? { cid } : {};
    document.getElementById('pcli-busca').value = nome || '';
    document.getElementById('pcli-rede').checked = true;
    if (!document.getElementById('pcli-ini').value) _pcliPeriodo('mes', true);
    _atualizarRedeUI();
    const prev = document.getElementById('pcli-prev');
    if (_sel.cid) _pcliGerar();
    else { prev.innerHTML = '<p style="color:#666">Escolha o cliente (ou a rede) e o período.</p>'; document.getElementById('pcli-busca').focus(); }
  }
  function fecharProducaoCliente() { const ov = document.getElementById('pcli-ov'); if (ov) ov.style.display = 'none'; }
  function _pcliMostrar(qual) {
    document.getElementById('pcli-relatorio').style.display = qual === 'relatorio' ? '' : 'none';
    document.getElementById('pcli-redes').style.display = qual === 'redes' ? '' : 'none';
  }

  function _pcliPeriodo(tipo, semGerar) {
    const h = new Date(); let a, b;
    if (tipo === 'ant') { a = new Date(h.getFullYear(), h.getMonth() - 1, 1); b = new Date(h.getFullYear(), h.getMonth(), 0); }
    else if (tipo === 'ano') { a = new Date(h.getFullYear(), 0, 1); b = h; }
    else { a = new Date(h.getFullYear(), h.getMonth(), 1); b = h; }
    document.getElementById('pcli-ini').value = _iso(a);
    document.getElementById('pcli-fim').value = _iso(b);
    if (!semGerar && (_sel.cid || _sel.rede)) _pcliGerar();
  }

  // Mostra "incluir todas as unidades" quando o cliente escolhido é de uma rede
  function _atualizarRedeUI(redeDoCliente) {
    const wrap = document.getElementById('pcli-rede-wrap');
    const rede = _sel.cid ? (redeDoCliente !== undefined ? redeDoCliente : ((_clientes || []).find(c => c.id === _sel.cid) || {}).rede) : null;
    wrap.style.display = rede ? 'flex' : 'none';
    document.getElementById('pcli-rede-nome').textContent = rede || '';
  }

  async function _pcliBusca() {
    const q = (document.getElementById('pcli-busca').value || '').toLowerCase().trim();
    const box = document.getElementById('pcli-lista');
    _sel = {};
    _atualizarRedeUI();
    if (q.length < 2) { box.style.display = 'none'; return; }
    await _carregarListas();
    const so = s => String(s || '').toLowerCase();
    const dig = q.replace(/\D/g, '');
    const redes = (_redes || []).filter(r => so(r.rede).includes(q));
    const m = _clientes.filter(c => so(c.razao_social).includes(q) || so(c.nome_fantasia).includes(q) || so(c.rede).includes(q)
      || (dig.length >= 3 && String(c.cnpj || '').replace(/\D/g, '').includes(dig))).slice(0, 40);
    const item = 'display:block;width:100%;text-align:left;padding:8px 12px;background:none;border:0;border-bottom:1px solid var(--border,#333);color:inherit;cursor:pointer';
    const tag = r => r ? ` <span style="font-size:11px;padding:1px 6px;border-radius:6px;background:rgba(59,130,246,.2);color:var(--accent2,#60a5fa)">🔗 ${_esc(r)}</span>` : '';
    box.innerHTML = (redes.map(r => `<button type="button" onclick="_pcliEscolherRede(${_esc(JSON.stringify(r.rede))})" style="${item}">
        <b>🔗 Rede ${_esc(r.rede)}</b><br><span style="font-size:12px;color:var(--muted,#999)">Todas as ${r.unidades} unidades juntas</span></button>`).join('')
      + m.map(c => `<button type="button" onclick="_pcliEscolher(${c.id})" style="${item}">
        <b>${_esc(_nome(c))}</b>${tag(c.rede)}<br><span style="font-size:12px;color:var(--muted,#999)">${_esc(c.razao_social)}${c.cidade ? ' · ' + _esc(c.cidade) : ''}</span></button>`).join(''))
      || '<div style="padding:10px 12px;color:var(--muted,#999)">Nenhum cliente encontrado.</div>';
    box.style.display = 'block';
  }
  function _pcliEscolher(id) {
    const c = (_clientes || []).find(x => x.id === id);
    _sel = { cid: id };
    document.getElementById('pcli-busca').value = _nome(c);
    document.getElementById('pcli-lista').style.display = 'none';
    document.getElementById('pcli-rede').checked = true;
    _atualizarRedeUI();
    _pcliGerar();
  }
  function _pcliEscolherRede(rede) {
    _sel = { rede };
    document.getElementById('pcli-busca').value = 'Rede ' + rede;
    document.getElementById('pcli-lista').style.display = 'none';
    _atualizarRedeUI();
    _pcliGerar();
  }

  async function _pcliGerar() {
    const prev = document.getElementById('pcli-prev');
    if (!_sel.cid && !_sel.rede) { prev.innerHTML = '<p style="color:#b45309">Escolha o cliente ou a rede na lista.</p>'; return; }
    const ini = document.getElementById('pcli-ini').value, fim = document.getElementById('pcli-fim').value;
    const p = new URLSearchParams({ ini, fim });
    if (_sel.cid) { p.set('cid', _sel.cid); p.set('incluir_rede', document.getElementById('pcli-rede').checked ? 'true' : 'false'); }
    else p.set('rede', _sel.rede);
    prev.innerHTML = '<p style="color:#666">Gerando...</p>';
    try { _dados = await _get('/pedidos/producao-clientes?' + p.toString()); }
    catch (e) { prev.innerHTML = `<p style="color:#b91c1c">Não consegui gerar: ${_esc(e.message)}</p>`; return; }
    if (_sel.cid) _atualizarRedeUI((_dados.cliente || {}).rede || null);
    prev.innerHTML = _html(_dados);
  }

  function _html(d) {
    const c = d.cliente || {}, r = d.resumo || {}, rede = !!d.rede;
    const th = 'style="background:#333;color:#fff;padding:6px;text-align:left;font-size:11px"';
    const thr = 'style="background:#333;color:#fff;padding:6px;text-align:right;font-size:11px"';
    const td = 'style="padding:5px 6px;border-bottom:1px solid #ddd;font-size:12px;vertical-align:top"';
    const tdr = 'style="padding:5px 6px;border-bottom:1px solid #ddd;font-size:12px;text-align:right;white-space:nowrap"';
    const tit = t => `<div style="font-weight:700;font-size:13px;margin:4px 0 6px">${t}</div>`;
    const card = (rot, val) => `<div style="flex:1;min-width:120px;border:1px solid #ddd;border-radius:8px;padding:8px 10px">
      <div style="font-size:10px;text-transform:uppercase;color:#666;letter-spacing:.4px">${rot}</div>
      <div style="font-size:20px;font-weight:700">${val}</div></div>`;
    const periodo = `Produzido de <b>${_data(d.ini)}</b> a <b>${_data(d.fim)}</b> (data do lançamento da produção)`;
    let h = rede
      ? `<div style="font-size:15px;font-weight:700">🔗 Rede ${_esc(d.rede)}</div>
         <div style="font-size:11px;color:#555;margin-bottom:10px">${r.unidades} unidade(s) cadastrada(s) na rede · ${periodo}</div>`
      : `<div style="font-size:15px;font-weight:700">${_esc(_nome(c))}</div>
         <div style="font-size:11px;color:#555;margin-bottom:10px">${_esc(c.razao_social)}${c.cnpj ? ' · CNPJ ' + _esc(c.cnpj) : ''}${c.cidade ? ' · ' + _esc(c.cidade) + (c.uf ? '/' + _esc(c.uf) : '') : ''} · ${periodo}</div>`;
    h += `<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px">
        ${card('Copos produzidos', _num(r.total))}${card('Pedidos atendidos', r.pedidos || 0)}
        ${rede ? card('Unidades com produção', `${r.unidades_com_producao || 0} de ${r.unidades}`) : ''}
        ${card('Dias com produção', r.dias || 0)}${card('Lançamentos', r.lancamentos || 0)}
      </div>`;
    if (r.total) {
      if (rede) {
        h += tit('Por unidade') + `<table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Unidade</th><th ${th}>Razão social / cidade</th><th ${thr}>Produzido</th><th ${thr}>Pedidos</th></tr></thead><tbody>
          ${d.unidades.filter(u => u.quantidade > 0).map(u => `<tr><td ${td}><b>${_esc(_nome(u))}</b></td><td ${td}>${_esc(u.razao_social)}${u.cidade ? ' · ' + _esc(u.cidade) : ''}</td><td ${tdr}><b>${_num(u.quantidade)}</b></td><td ${tdr}>${u.pedidos}</td></tr>`).join('')}
          </tbody></table>`;
      }
      h += tit('Por produto') + `<table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Produto</th><th ${thr}>Produzido</th><th ${thr}>Pedidos</th></tr></thead><tbody>
        ${d.por_produto.map(g => `<tr><td ${td}>${_esc(g.produto)}</td><td ${tdr}><b>${_num(g.quantidade)}</b></td><td ${tdr}>${g.pedidos}</td></tr>`).join('')}
        </tbody></table>`
      + tit('Por pedido') + `<table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Pedido</th>${rede ? `<th ${th}>Unidade</th>` : ''}<th ${th}>Data do pedido</th><th ${thr}>Pedido (copos)</th><th ${thr}>Produzido no período</th><th ${thr}>Produzido no total</th><th ${th}>Situação</th></tr></thead><tbody>
        ${d.pedidos.map(p => `<tr><td ${td}><b>${_esc(p.numero_pedido)}</b></td>${rede ? `<td ${td}>${_esc(p.unidade)}</td>` : ''}<td ${td}>${_data(p.data_pedido)}</td><td ${tdr}>${_num(p.qtd_pedida)}</td><td ${tdr}><b>${_num(p.produzido_periodo)}</b></td><td ${tdr}>${_num(p.qtd_produzida_total)}</td><td ${td}>${_esc(STATUS[p.status] || p.status)}</td></tr>`).join('')}
        </tbody></table>`
      + tit('Lançamentos da produção') + `<table style="width:100%;border-collapse:collapse;margin-bottom:16px"><thead><tr><th ${th}>Data</th><th ${th}>Pedido</th>${rede ? `<th ${th}>Unidade</th>` : ''}<th ${th}>Produto</th><th ${th}>Operador</th><th ${th}>Máquina</th><th ${thr}>Quantidade</th></tr></thead><tbody>
        ${d.lancamentos.map(l => `<tr><td ${td}>${_data(l.data)}</td><td ${td}>${_esc(l.numero_pedido)}</td>${rede ? `<td ${td}>${_esc(l.unidade)}</td>` : ''}<td ${td}>${_esc(l.produto)}</td><td ${td}>${_esc(l.operador || '—')}</td><td ${td}>${_esc(l.maquina || '—')}</td><td ${tdr}>${_num(l.quantidade)}</td></tr>`).join('')}
        </tbody></table>`;
    } else {
      h += `<p style="color:#555">Nenhuma produção lançada para ${rede ? 'as unidades desta rede' : 'este cliente'} no período.</p>`;
    }
    const sem = d.sem_lancamento || [];
    if (sem.length) {
      h += `<div style="border:1px solid #f59e0b;background:#fffbeb;border-radius:8px;padding:10px 12px;margin-top:6px">
        ${tit(`⚠️ Pedidos lançados no período sem nenhuma produção lançada (${sem.length})`)}
        <div style="font-size:11px;color:#555;margin-bottom:6px">Não entram no total acima. Se já foram produzidos, a produção foi lançada sem o número do pedido ou com outro número.</div>
        <table style="width:100%;border-collapse:collapse"><thead><tr><th ${th}>Pedido</th>${rede ? `<th ${th}>Unidade</th>` : ''}<th ${th}>Data do pedido</th><th ${thr}>Pedido (copos)</th><th ${th}>Situação</th></tr></thead><tbody>
        ${sem.map(p => `<tr><td ${td}><b>${_esc(p.numero_pedido)}</b></td>${rede ? `<td ${td}>${_esc(p.unidade)}</td>` : ''}<td ${td}>${_data(p.data_pedido)}</td><td ${tdr}>${_num(p.qtd_pedida)}</td><td ${td}>${_esc(STATUS[p.status] || p.status)}${p.status === 'aberto' ? ' <span style="color:#777">(aguardando produção)</span>' : ''}</td></tr>`).join('')}
        </tbody></table></div>`;
    }
    return h;
  }

  function _pcliImprimir() {
    if (!_dados) return;
    const w = window.open('', '_blank');
    if (!w) { alert('O navegador bloqueou a janela de impressão. Libere pop-ups para este site.'); return; }
    const titulo = _dados.rede ? 'Rede ' + _dados.rede : _nome(_dados.cliente);
    w.document.write(`<html><head><title>Produção por cliente – ${_esc(titulo)}</title>
      <style>@page{size:A4;margin:12mm}body{font-family:Arial,sans-serif;color:#111;margin:0;-webkit-print-color-adjust:exact;print-color-adjust:exact}tr{page-break-inside:avoid}thead{display:table-header-group}</style></head>
      <body><div style="display:flex;justify-content:space-between;align-items:flex-end;border-bottom:2px solid #111;padding-bottom:6px;margin-bottom:12px">
      <div style="font-weight:800;font-size:18px">PRATIC RIO PRETO</div><div style="font-size:14px;font-weight:700">Produção por cliente</div></div>
      ${_html(_dados)}<div style="margin-top:14px;font-size:10px;color:#777">Gerado em ${new Date().toLocaleString('pt-BR')}</div></body></html>`);
    w.document.close();
    setTimeout(() => w.print(), 400);
  }

  function _pcliExcel() {
    if (!_dados) return;
    const d = _dados, c = d.cliente || {};
    const q = v => '"' + String(v ?? '').replace(/"/g, '""') + '"';
    const n = v => String(Number(v || 0)).replace('.', ',');
    const titulo = d.rede ? 'Rede ' + d.rede : (c.razao_social || '');
    const L = [[q('Produção por cliente')], [q('Cliente / rede'), q(titulo)],
      [q('Período (data da produção)'), q(_data(d.ini) + ' a ' + _data(d.fim))], [q('Copos produzidos'), n(d.resumo.total)], []];
    if (d.rede) {
      L.push([q('Unidade'), q('Razão social'), q('Cidade'), q('Produzido'), q('Pedidos')]);
      d.unidades.forEach(u => L.push([q(_nome(u)), q(u.razao_social), q(u.cidade || ''), n(u.quantidade), u.pedidos]));
      L.push([]);
    }
    L.push([q('Data'), q('Pedido'), q('Unidade'), q('Produto'), q('Operador'), q('Máquina'), q('Quantidade')]);
    d.lancamentos.forEach(l => L.push([q(_data(l.data)), q(l.numero_pedido), q(l.unidade), q(l.produto), q(l.operador || ''), q(l.maquina || ''), n(l.quantidade)]));
    if ((d.sem_lancamento || []).length) {
      L.push([], [q('Pedidos do período sem produção lançada')], [q('Pedido'), q('Unidade'), q('Data do pedido'), q('Pedido (copos)'), q('Situação')]);
      d.sem_lancamento.forEach(p => L.push([q(p.numero_pedido), q(p.unidade), q(_data(p.data_pedido)), n(p.qtd_pedida), q(STATUS[p.status] || p.status)]));
    }
    const csv = '﻿' + L.map(l => l.join(';')).join('\r\n');
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    a.download = `producao_${titulo.replace(/[^\w]+/g, '_')}_${d.ini}_${d.fim}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  // ─── Cadastro das redes: quais clientes são unidades de cada rede ────────────
  let _sug = null;
  async function _pcliRedes(nome) {
    _pcliMostrar('redes');
    await _carregarListas(true);
    const box = document.getElementById('pcli-redes');
    const lbl = 'font-size:12px;color:var(--muted,#999)';
    box.innerHTML = `
      <div style="font-size:13px;color:var(--muted,#999);margin-bottom:12px">Uma <b>rede</b> junta as unidades que têm CNPJ e razão social próprios, mas que a produção trata como um cliente só (ex.: <b>Calebito</b>). Digite o nome da rede, clique em <b>Buscar unidades</b>, confira a lista e salve.</div>
      <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end;margin-bottom:12px">
        <div style="flex:1;min-width:220px"><label for="pcli-rede-in" style="${lbl}">Nome da rede</label>
          <input id="pcli-rede-in" list="pcli-redes-dl" placeholder="Ex.: Calebito" style="width:100%" value="${_esc(nome || '')}" onkeydown="if(event.key==='Enter')_pcliRedeBuscar()">
          <datalist id="pcli-redes-dl">${(_redes || []).map(r => `<option value="${_esc(r.rede)}">`).join('')}</datalist></div>
        <button type="button" class="btn btn-primary" onclick="_pcliRedeBuscar()">🔎 Buscar unidades</button>
        <button type="button" class="btn btn-secondary" onclick="_pcliMostrar('relatorio')">← Voltar ao relatório</button>
      </div>
      ${(_redes || []).length ? `<div style="font-size:12px;margin-bottom:12px">Redes cadastradas: ${_redes.map(r => `<button type="button" class="btn btn-sm btn-secondary" style="margin:2px" onclick="_pcliRedes(${_esc(JSON.stringify(r.rede))})">🔗 ${_esc(r.rede)} (${r.unidades})</button>`).join('')}</div>` : ''}
      <details style="margin-bottom:12px"><summary style="cursor:pointer;font-size:13px">📋 Ou cole a lista de CNPJs/CPFs das unidades</summary>
        <textarea id="pcli-rede-docs" rows="5" style="width:100%;margin-top:8px" placeholder="Um por linha, com ou sem pontuação. Ex.: 61.117.570/0001-50"></textarea>
        <button type="button" class="btn btn-primary" style="margin-top:6px" onclick="_pcliRedeCnpjs()">🔎 Buscar pelos CNPJs</button>
      </details>
      <div id="pcli-rede-res"></div>`;
    if (nome) _pcliRedeBuscar();
  }
  async function _pcliRedeBuscar() {
    const nome = (document.getElementById('pcli-rede-in').value || '').trim();
    const res = document.getElementById('pcli-rede-res');
    if (nome.length < 3) { res.innerHTML = '<p style="color:var(--warn,#f59e0b)">Digite pelo menos 3 letras.</p>'; return; }
    res.innerHTML = '<p style="color:var(--muted,#999)">Buscando...</p>';
    try { _sug = await _get('/pedidos/redes/sugestao?termo=' + encodeURIComponent(nome)); }
    catch (e) { res.innerHTML = `<p style="color:var(--danger,#ef4444)">${_esc(e.message)}</p>`; return; }
    _pcliRedeLista(nome, _sug.clientes || [], '');
  }
  async function _pcliRedeCnpjs() {
    const nome = (document.getElementById('pcli-rede-in').value || '').trim();
    const res = document.getElementById('pcli-rede-res');
    if (nome.length < 3) { res.innerHTML = '<p style="color:var(--warn,#f59e0b)">Digite primeiro o nome da rede (ex.: Calebito).</p>'; return; }
    res.innerHTML = '<p style="color:var(--muted,#999)">Buscando...</p>';
    let r;
    try { r = await _call('/pedidos/redes/por-cnpj', 'POST', { texto: document.getElementById('pcli-rede-docs').value }); }
    catch (e) { res.innerHTML = `<p style="color:var(--danger,#ef4444)">${_esc(e.message)}</p>`; return; }
    const falta = r.nao_encontrados || [];
    const aviso = `<div style="font-size:13px;margin-bottom:8px"><b>${r.clientes.length}</b> cliente(s) encontrados de <b>${r.total_lista}</b> documentos da lista.`
      + (falta.length ? ` <span style="color:var(--warn,#f59e0b)">${falta.length} sem cadastro no sistema</span> (ainda não fizeram pedido pelo SAC): ${falta.map(_esc).join(' · ')}` : '') + '</div>';
    _pcliRedeLista(nome, r.clientes, aviso);
  }
  function _pcliRedeLista(nome, lista, topo) {
    const res = document.getElementById('pcli-rede-res');
    if (!lista.length) { res.innerHTML = '<p style="color:var(--muted,#999)">Nenhum cliente encontrado com esse nome. Você também pode colocar a rede direto no cadastro do cliente (campo “Rede / Grupo”).</p>'; return; }
    const MOT = { 'nome': 'nome', 'e-mail': 'e-mail', 'observação do pedido': 'obs. do pedido', 'nome no SAC': 'nome no SAC', 'já está na rede': 'já está na rede' };
    const td = 'style="padding:6px 8px;border-bottom:1px solid var(--border,#333);font-size:13px;vertical-align:top"';
    res.innerHTML = (topo || '') + `
      <div style="font-size:12px;color:var(--muted,#999);margin-bottom:6px">Já vêm marcados os que têm o nome da rede no cadastro, no e-mail ou no nome do pedido no SAC. Os que só aparecem na observação do pedido vêm desmarcados: confira antes (pode ser outro cliente citado no pedido).</div>
      <div style="overflow:auto;max-height:52vh;border:1px solid var(--border,#333);border-radius:8px"><table style="width:100%;border-collapse:collapse">
        <thead><tr style="background:var(--surface2,#23272f)"><th ${td}><input type="checkbox" onchange="document.querySelectorAll('.pcli-rck').forEach(c=>c.checked=this.checked)"></th><th ${td}>Cliente</th><th ${td}>Cidade</th><th ${td}>E-mail</th><th ${td}>Pedidos</th><th ${td}>Encontrado por</th></tr></thead>
        <tbody>${lista.map(c => {
          const marcado = c.forte || (c.rede && c.rede.toLowerCase() === nome.toLowerCase());
          const outra = c.rede && c.rede.toLowerCase() !== nome.toLowerCase() ? `<div style="font-size:11px;color:var(--warn,#f59e0b)">hoje na rede ${_esc(c.rede)}</div>` : '';
          return `<tr><td ${td}><input type="checkbox" class="pcli-rck" value="${c.id}" data-na-rede="${c.rede && c.rede.toLowerCase() === nome.toLowerCase() ? 1 : 0}" ${marcado ? 'checked' : ''} style="width:18px;height:18px"></td>
            <td ${td}><b>${_esc(_nome(c))}</b><div style="font-size:11px;color:var(--muted,#999)">${_esc(c.razao_social)}</div>${outra}</td>
            <td ${td}>${_esc(c.cidade || '—')}</td><td ${td}>${_esc(c.email || '—')}</td>
            <td ${td}>${c.pedidos}${c.ultimo_pedido ? `<div style="font-size:11px;color:var(--muted,#999)">últ. ${_esc(c.ultimo_pedido)}</div>` : ''}</td>
            <td ${td}>${c.motivos.map(m => MOT[m] || m).join(', ')}</td></tr>`;
        }).join('')}</tbody></table></div>
      <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:12px">
        <button type="button" class="btn btn-primary" onclick="_pcliRedeSalvar()">💾 Salvar rede ${_esc(nome)}</button>
      </div>`;
  }
  async function _pcliRedeSalvar() {
    const nome = (document.getElementById('pcli-rede-in').value || '').trim();
    const cks = [...document.querySelectorAll('.pcli-rck')];
    const cliente_ids = cks.filter(c => c.checked).map(c => +c.value);
    const remover_ids = cks.filter(c => !c.checked && c.dataset.naRede === '1').map(c => +c.value);
    try {
      const r = await _call('/pedidos/redes/definir', 'POST', { rede: nome, cliente_ids, remover_ids });
      await _carregarListas(true);
      if (typeof window.showAlert === 'function') window.showAlert(r.mensagem); else alert(r.mensagem);
      if (typeof window.loadClientes === 'function') { try { window.loadClientes(); } catch (e) { } }
      _pcliMostrar('relatorio');
      _pcliEscolherRede(r.rede);
    } catch (e) {
      if (typeof window.showAlert === 'function') window.showAlert(e.message, 'danger'); else alert(e.message);
    }
  }

  Object.assign(window, { abrirProducaoCliente, fecharProducaoCliente, _pcliPeriodo, _pcliBusca, _pcliEscolher, _pcliEscolherRede,
    _pcliGerar, _pcliImprimir, _pcliExcel, _pcliRedes, _pcliRedeBuscar, _pcliRedeCnpjs, _pcliRedeSalvar, _pcliMostrar });
})();
