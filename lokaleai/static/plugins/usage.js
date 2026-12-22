// Usage per client over a chosen period.
function table(c, d) {
  if (!d.clients.length) return `<p class="muted">${c.esc(c.t('no_data'))}</p>`;
  return `<table><tr><th>${c.esc(c.t('client'))}</th><th class="num">${c.esc(c.t('requests'))}</th><th class="num">${c.esc(c.t('tokens_in'))}</th><th class="num">${c.esc(c.t('tokens_out'))}</th><th class="num">${c.esc(c.t('avg_time'))}</th><th class="num">${c.esc(c.t('gpu_time'))}</th><th>${c.esc(c.t('models'))}</th><th>${c.esc(c.t('source'))}</th></tr>${d.clients.map((x) => `<tr><td>${c.esc(x.client)}</td><td class="num">${c.fmt.num(x.requests)}</td><td class="num">${c.fmt.num(x.tokens_in)}</td><td class="num">${c.fmt.num(x.tokens_out)}</td><td class="num">${c.fmt.ms(x.avg_ms)}</td><td class="num">${c.fmt.ms(x.total_ms)}</td><td>${x.models.map((m) => `<span class="chip">${c.esc(m)}</span>`).join('')}</td><td>${x.sources.map((s) => `<span class="chip">${c.esc(c.t('src_' + s))}</span>`).join('')}</td></tr>`).join('')}</table>`;
}
// Tokens are only known for what went through the metering proxy: null means "not measured", not zero.
const sumTokens = (rows) => rows.reduce((a, x) => (x.tokens_in == null && x.tokens_out == null ? a : (a ?? 0) + (x.tokens_in ?? 0) + (x.tokens_out ?? 0)), null);
const proxyState = (c, p) => (p.error ? c.t(p.error === 'port_in_use' ? 'proxy_error' : 'proxy_error_listen', { port: p.port }) : p.enabled ? `${c.t('proxy_on')} ${p.port}` : c.t('proxy_off'));

export default {
  async overview(el, c) {
    const d = await c.api('/summary?hours=24');
    const req = d.clients.reduce((a, x) => a + x.requests, 0);
    const tok = sumTokens(d.clients);
    el.innerHTML = `<div class="stats"><div class="stat"><div class="v">${c.fmt.num(req)}</div><div class="l">${c.esc(c.t('requests'))} (${c.esc(c.t('range_24h'))})</div></div><div class="stat"><div class="v">${d.proxy && d.proxy.enabled ? c.fmt.num(tok) : '–'}</div><div class="l">Tokens (${c.esc(c.t('range_24h'))})${d.proxy && d.proxy.enabled ? '' : ` · ${c.esc(c.t('proxy_off_short'))}`}</div></div><div class="stat"><div class="v">${d.clients.length}</div><div class="l">${c.esc(c.t('clients'))}</div></div></div>${d.clients.slice(0, 5).map((x) => `<div class="row"><span>${c.esc(x.client)}</span><span class="spacer"></span><span class="muted">${c.fmt.num(x.requests)}</span></div>`).join('')}`;
  },
  async render(root, c) {
    root.innerHTML = `<div class="card"><div class="row"><span id="px" class="muted"></span><span class="spacer"></span><span id="rng"></span></div></div><div class="card"><h2>${c.esc(c.t('per_client'))}</h2><div id="tbl"></div></div><div class="card"><h2>${c.esc(c.t('chart_req'))}</h2><div id="req"></div><h2>${c.esc(c.t('chart_tok'))}</h2><div id="tok"></div></div>`;
    const drawAll = async (h) => {
      const [d, tl] = await Promise.all([c.api(`/summary?hours=${h}`), c.api(`/timeline?hours=${h}&buckets=${h <= 24 ? 48 : 60}`)]);
      root.querySelector('#px').textContent = proxyState(c, d.proxy);
      root.querySelector('#tbl').innerHTML = table(c, d);
      const span = { since: Date.now() / 1000 - h * 3600, until: Date.now() / 1000 };
      c.chart(root.querySelector('#req'), tl.requests, span);
      c.chart(root.querySelector('#tok'), tl.tokens, span);
    };
    c.rangePicker(root.querySelector('#rng'), 24, drawAll); await drawAll(24);
  },
};
