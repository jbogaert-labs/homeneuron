// GPU: live numbers, processes, time-slot plan and history.
function slotsBar(c, slots, now) {
  if (!slots?.length) return '';
  const parts = []; let pos = 0;
  [...slots].sort((a, b) => a.start - b.start).forEach((s, i) => {
    if (s.start > pos) parts.push({ w: s.start - pos, free: true });
    parts.push({ w: s.end - s.start, name: s.name, i }); pos = s.end;
  });
  if (pos < 60) parts.push({ w: 60 - pos, free: true });
  return `<div class="slots">${parts.map((p) => `<div data-w="${p.w}" ${p.free ? 'class="free"' : `data-c="${p.i}"`}>${c.esc(p.free ? '' : p.name)}</div>`).join('')}<div class="now" data-now="${now}"></div></div>`;
}
function paint(el, c) {
  el.querySelectorAll('[data-w]').forEach((d) => (d.style.width = (d.dataset.w / 60) * 100 + '%'));
  el.querySelectorAll('[data-c]').forEach((d) => { if (d.classList.contains('legend')) return; d.style.background = c.color(+d.dataset.c); });
  el.querySelectorAll('[data-now]').forEach((d) => (d.style.left = (d.dataset.now / 60) * 100 + '%'));
  el.querySelectorAll('[data-pct]').forEach((b) => (b.style.width = b.dataset.pct + '%'));
}
async function draw(el, c, compact) {
  const s = await c.api('/status');
  if (!s.available) { el.innerHTML = `<p class="muted">${c.esc(c.t('no_gpu'))}</p>`; return; }
  let html = '';
  for (const g of s.gpus) {
    const pct = g.mem_total ? Math.round((g.mem_used / g.mem_total) * 100) : 0;
    html += `<div class="${compact ? '' : 'card'}"><strong>GPU ${g.index}: ${c.esc(g.name)}</strong><div class="stats"><div class="stat"><div class="v">${g.mem_used == null ? '–' : (g.mem_used / 1024).toFixed(1)} / ${g.mem_total == null ? '–' : (g.mem_total / 1024).toFixed(1)} GB</div><div class="l">${c.esc(c.t('mem'))}</div></div><div class="stat"><div class="v">${g.util ?? '–'}%</div><div class="l">${c.esc(c.t('util'))}</div></div><div class="stat"><div class="v">${g.temp ?? '–'}°C</div><div class="l">${c.esc(c.t('temp'))}</div></div><div class="stat"><div class="v">${g.power == null ? '–' : Math.round(g.power)} W</div><div class="l">${c.esc(c.t('power'))}</div></div></div><div class="bar"><div data-pct="${pct}"></div></div></div>`;
  }
  const minute = new Date().getMinutes();
  if (s.slots?.length) html += `<div class="${compact ? '' : 'card'}"><p>${c.esc(c.t('slot_now'))}: <strong>${c.esc(s.slot_now?.name || c.t('slot_free'))}</strong></p>${slotsBar(c, s.slots, minute)}</div>`;
  if (!compact) {
    html += `<div class="card"><h2>${c.esc(c.t('processes'))}</h2><table><tr><th>GPU</th><th>PID</th><th>${c.esc(c.t('owner'))}</th><th class="num">${c.esc(c.t('mem'))}</th></tr>${s.processes.map((p) => `<tr><td>${p.gpu ?? '–'}</td><td>${p.pid}</td><td>${c.esc(p.owner || p.name || '–')}<div class="muted">${c.esc(p.name || '')}</div></td><td class="num">${p.mem == null ? '–' : (p.mem / 1024).toFixed(2) + ' GB'}</td></tr>`).join('')}</table></div>`;
  }
  el.innerHTML = html; paint(el, c);
}
const unit = (u) => (v) => `${v.toLocaleString(undefined, { maximumFractionDigits: 1 })}${u}`;

export default {
  async overview(el, c) { await draw(el, c, true); c.every(15000, () => draw(el, c, true).catch(() => {})); },
  async render(root, c) {
    root.innerHTML = `<div id="now"></div><div class="card"><div class="row"><span class="spacer"></span><span id="rng"></span></div><h2>${c.esc(c.t('chart_mem'))}</h2><div id="mem"></div><h2>${c.esc(c.t('chart_util'))}</h2><div id="util"></div><h2>${c.esc(c.t('chart_temp'))}</h2><div id="temp"></div><h2>${c.esc(c.t('chart_power'))}</h2><div id="power"></div></div>`;
    const now = root.querySelector('#now');
    await draw(now, c, false); c.every(15000, () => draw(now, c, false).catch(() => {}));
    const drawHist = async (h) => {
      const d = await c.api(`/history?hours=${h}`);
      const pick = (k) => Object.fromEntries(Object.entries(d).filter(([n]) => n.endsWith('.' + k)).map(([n, v]) => ['GPU ' + n.split('.')[1], v]));
      const span = { since: Date.now() / 1000 - h * 3600, until: Date.now() / 1000 };
      c.chart(root.querySelector('#mem'), pick('mem'), { ...span, yfmt: unit(' GB') });
      c.chart(root.querySelector('#util'), pick('util'), { ...span, max: 100, yfmt: unit('%') });
      c.chart(root.querySelector('#temp'), pick('temp'), { ...span, yfmt: unit(' °C') });
      c.chart(root.querySelector('#power'), pick('power'), { ...span, yfmt: unit(' W') });
    };
    c.rangePicker(root.querySelector('#rng'), 24, drawHist); await drawHist(24);
  },
};
