// Running models: what is in memory, who used it, load/unload on demand.
async function draw(el, c, compact) {
  const s = await c.api('/status');
  if (!s.reachable) { el.innerHTML = `<p><span class="dot bad"></span>${c.esc(c.t('unreachable'))}</p>${c.noOllama()}`; return; }
  const vram = s.models.reduce((a, m) => a + (m.size_vram || 0), 0);
  let html = `<div class="stats"><div class="stat"><div class="v">${s.models.length}</div><div class="l">${c.esc(c.t('loaded'))}</div></div><div class="stat"><div class="v">${c.fmt.bytes(vram)}</div><div class="l">${c.esc(c.t('vram'))}</div></div><div class="stat"><div class="v">${c.esc(s.version || '–')}</div><div class="l">${c.esc(c.t('version'))}</div></div></div>`;
  if (!s.models.length) html += `<p class="muted">${c.esc(c.t('none_loaded'))}</p>`;
  else {
    html += `<table><tr><th>${c.esc(c.t('model'))}</th><th class="num">${c.esc(c.t('vram'))}</th>${compact ? '' : `<th>${c.esc(c.t('until'))}</th><th>${c.esc(c.t('used_by'))}</th><th></th>`}</tr>`;
    for (const m of s.models) {
      html += `<tr><td>${c.esc(m.name)}<div class="muted">${c.esc([m.details?.parameter_size, m.details?.quantization_level].filter(Boolean).join(' · '))}</div></td><td class="num">${c.fmt.bytes(m.size_vram)}${m.size > m.size_vram ? `<div class="muted">CPU ${c.fmt.bytes(m.size - m.size_vram)}</div>` : ''}</td>`;
      const forever = m.expires_at && new Date(m.expires_at).getFullYear() > new Date().getFullYear() + 50;
      if (!compact) html += `<td>${c.esc(forever ? c.t('forever') : c.fmt.time(m.expires_at))}</td><td>${m.used_by.map((u) => `<span class="chip">${c.esc(u)}</span>`).join('') || '–'}</td><td>${c.isAdmin ? `<button class="danger" data-unload="${c.esc(m.name)}">${c.esc(c.t('unload'))}</button>` : ''}</td>`;
      html += '</tr>';
    }
    html += '</table>';
  }
  const at = el.contains(document.activeElement) ? document.activeElement.dataset.unload : null; // a refresh keeps the keyboard where it was
  el.innerHTML = html;
  if (at) [...el.querySelectorAll('[data-unload]')].find((b) => b.dataset.unload === at)?.focus();
  el.querySelectorAll('[data-unload]').forEach((b) => (b.onclick = async () => {
    const name = b.dataset.unload;
    if (!(await c.confirmTyped(c.t('unload_confirm'), name))) return;
    try { await c.api('/unload', { body: { model: name, confirm: name } }); c.toast(`${name}: ${c.t('unload')} ✓`); draw(el, c, compact); } catch (e) { c.toast(c.errText(e)); }
  }));
}

const gb = (c) => (v) => `${c.fmt.num(Math.round(v * 10) / 10)} GB`;

export default {
  async overview(el, c) { await draw(el, c, true); c.every(15000, () => draw(el, c, true).catch(() => {})); },
  async render(root, c) {
    root.innerHTML = `<div class="card" id="now"></div><div class="card" id="load"></div><div class="card"><div class="row"><h2>${c.esc(c.t('history'))}</h2><span class="spacer"></span><span id="rng"></span></div><div id="hist"></div></div>`;
    const now = root.querySelector('#now');
    await draw(now, c, false);
    c.every(15000, () => draw(now, c, false).catch(() => {}));
    if (c.isAdmin) {
      const box = root.querySelector('#load');
      const lib = await c.api('/models').catch((e) => ({ models: [], error: c.errText(e) }));
      box.innerHTML = `<h2>${c.esc(c.t('load'))}</h2>${lib.models.length ? '' : `<p class="muted">${c.esc(lib.error || c.t('no_models'))}</p>`}<form class="row" ${lib.models.length ? '' : 'hidden'}><select name="m" aria-label="${c.esc(c.t('model'))}">${lib.models.map((m) => `<option>${c.esc(m)}</option>`).join('')}</select><label class="row">${c.esc(c.t('keep_alive'))} <select name="k"><option>5m</option><option selected>30m</option><option>2h</option><option value="-1">${c.esc(c.t('forever'))}</option></select></label><button class="primary">${c.esc(c.t('load'))}</button></form>`;
      box.querySelector('form').onsubmit = async (e) => {
        e.preventDefault(); const btn = e.target.querySelector('button'); btn.disabled = true;
        try { await c.api('/load', { body: { model: e.target.m.value, keep_alive: e.target.k.value } }); await draw(now, c, false); } catch (err) { c.toast(c.errText(err)); }
        btn.disabled = false;
      };
    } else root.querySelector('#load').remove();
    const hist = root.querySelector('#hist');
    const drawHist = async (h) => { const d = await c.api(`/history?hours=${h}`); const s = {}; for (const [k, v] of Object.entries(d)) s[k.replace('ollama.vram.', '')] = v; c.chart(hist, s, { since: Date.now() / 1000 - h * 3600, until: Date.now() / 1000, yfmt: gb(c) }); };
    await c.rangePicker(root.querySelector('#rng'), 24, drawHist, true);
  },
};
