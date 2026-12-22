// Model library: list, download with size estimate, delete with typed confirmation.
async function list(el, c) {
  const d = await c.api('/list');
  if (!d.reachable) { el.innerHTML = `<p><span class="dot bad"></span>Ollama ✗</p>${c.noOllama()}`; return d; }
  let html = `<div class="stats"><div class="stat"><div class="v">${d.unique ?? d.models.length}</div><div class="l">${c.esc(c.t('library'))}</div></div><div class="stat"><div class="v">${c.fmt.bytes(d.total)}</div><div class="l">${c.esc(c.t('size'))}</div></div><div class="stat"><div class="v">${d.free == null ? c.esc(c.t('unknown')) : c.fmt.bytes(d.free)}</div><div class="l">${c.esc(c.t('free'))}</div></div></div>`;
  html += `<table><tr><th>${c.esc(c.t('model'))}</th><th>${c.esc(c.t('params'))}</th><th>${c.esc(c.t('quant'))}</th><th class="num">${c.esc(c.t('size'))}</th><th>${c.esc(c.t('last_used'))}</th><th></th></tr>`;
  for (const m of d.models) {
    html += `<tr><td>${c.esc(m.name)}<div class="muted">${c.esc(m.family || '')}${m.same_as ? ` · ${c.esc(c.t('same_as', { name: m.same_as }))}` : ''}</div></td><td>${c.esc(m.parameter_size || '–')}</td><td>${c.esc(m.quantization_level || '–')}</td><td class="num">${m.same_as ? `<span class="muted" title="${c.esc(c.t('same_as', { name: m.same_as }))}">(${c.fmt.bytes(m.size)})</span>` : c.fmt.bytes(m.size)}</td><td>${m.last_used ? `${c.esc(m.last_used.client)} <span class="muted">${c.esc(c.fmt.ago(m.last_used.ts))}</span>` : '–'}</td><td>${c.isAdmin ? `<button class="danger" data-del="${c.esc(m.name)}">${c.esc(c.t('delete'))}</button>` : ''}</td></tr>`;
  }
  html += '</table>';
  if (!d.models.some((m) => m.last_used)) html += `<p class="muted">${c.esc(c.t('last_used_hint'))}</p>`;
  el.innerHTML = html;
  el.querySelectorAll('[data-del]').forEach((b) => (b.onclick = async () => {
    const name = b.dataset.del;
    if (!(await c.confirmTyped(c.t('delete_confirm'), name))) return;
    try { await c.api('/delete', { body: { model: name, confirm: name } }); c.toast(`${name} ✓`); list(el, c); } catch (e) { c.toast(c.errText(e)); }
  }));
  return d;
}

// Ollama reports pull progress in English ("pulling manifest", "pulling 6a0746a1ec1a", ...): show it in the UI language.
function pullStatus(status, c) {
  const s = String(status || '');
  const known = [['starting', 'ps_starting'], ['success', 'ps_success'], ['error', 'ps_error'], ['cancelled', 'ps_cancelled'], ['pulling manifest', 'ps_manifest'],
    ['pulling ', 'ps_downloading'], ['downloading', 'ps_downloading'], ['verifying', 'ps_verifying'], ['writing', 'ps_writing'], ['removing', 'ps_cleanup']];
  const hit = known.find(([p]) => s === p || s.startsWith(p));
  return hit ? c.t(hit[1]) : s;
}

async function pulls(el, c) {
  const p = await c.api('/pulls');
  const items = Object.entries(p);
  if (!items.length) { el.innerHTML = ''; return false; }
  let busy = false;
  el.innerHTML = `<h2>${c.esc(c.t('progress'))}</h2>` + items.map(([m, s]) => {
    const pct = s.total ? Math.round((s.completed / s.total) * 100) : 0;
    const running = !['success', 'error', 'cancelled'].includes(s.status);
    if (running) busy = true;
    return `<div class="row"><strong>${c.esc(m)}</strong><span class="muted">${c.esc(pullStatus(s.status, c))}${s.error ? ': ' + c.esc(c.errText({ detail: s.error })) : ''}</span><span class="spacer"></span><span>${s.total ? `${c.fmt.bytes(s.completed)} / ${c.fmt.bytes(s.total)}` : ''}</span>${running && c.isAdmin ? `<button data-cancel="${c.esc(m)}">${c.esc(c.t('cancel'))}</button>` : ''}</div><div class="bar"><div data-pct="${pct}"></div></div>`;
  }).join('');
  el.querySelectorAll('[data-pct]').forEach((b) => (b.style.width = b.dataset.pct + '%'));
  el.querySelectorAll('[data-cancel]').forEach((b) => (b.onclick = async () => { try { await c.api('/pulls/cancel', { body: { model: b.dataset.cancel } }); } catch (e) { c.toast(c.errText(e)); } }));
  return busy;
}

export default {
  async overview(el, c) {
    const d = await c.api('/list');
    el.innerHTML = d.reachable ? `<div class="stats"><div class="stat"><div class="v">${d.unique ?? d.models.length}</div><div class="l">${c.esc(c.t('library'))}</div></div><div class="stat"><div class="v">${c.fmt.bytes(d.total)}</div><div class="l">${c.esc(c.t('size'))}</div></div><div class="stat"><div class="v">${d.free == null ? '–' : c.fmt.bytes(d.free)}</div><div class="l">${c.esc(c.t('free'))}</div></div></div>` : `<p><span class="dot bad"></span>Ollama ✗</p>${c.noOllama()}`;
  },
  async render(root, c) {
    root.innerHTML = `${c.isAdmin ? `<div class="card" id="pull"></div>` : ''}<div class="card" id="prog"></div><div class="card" id="lib"></div>`;
    const lib = root.querySelector('#lib');
    const prog = root.querySelector('#prog');
    await list(lib, c);
    const tick = async () => { const busy = await pulls(prog, c); prog.hidden = !prog.innerHTML; if (!busy && prog.dataset.busy === '1') list(lib, c); prog.dataset.busy = busy ? '1' : '0'; };
    await tick();
    // Ask for progress only while a download runs; a slow check catches one started in another tab.
    let n = 0;
    c.every(2000, () => { if (prog.dataset.busy === '1' || ++n % 15 === 0) tick().catch(() => {}); });
    if (!c.isAdmin) return;
    const box = root.querySelector('#pull');
    box.innerHTML = `<h2>${c.esc(c.t('pull'))}</h2><form class="row"><input name="m" aria-label="${c.esc(c.t('model'))}" placeholder="${c.esc(c.t('pull_hint'))}" required size="32"><button type="button" id="est">${c.esc(c.t('estimate'))}</button><button class="primary">${c.esc(c.t('pull_start'))}</button></form><p id="estout" class="muted"></p>`;
    const form = box.querySelector('form'); const go = form.querySelector('.primary'); const out = box.querySelector('#estout');
    form.m.oninput = () => { out.textContent = ''; };
    box.querySelector('#est').onclick = async () => {
      try {
        const e = await c.api('/estimate', { body: { model: form.m.value.trim() } });
        const text = `${c.t('est_size')}: ${e.size == null ? c.t('unknown') : c.fmt.bytes(e.size)} · ${c.t('free')}: ${e.free == null ? c.t('unknown') : c.fmt.bytes(e.free)}${e.fits === false ? ' · ⚠ ' + c.t('not_enough') : ''}`;
        if (e.fits === false) offerAnyway(text); else out.textContent = text;
      } catch (err) { out.textContent = c.errText(err); }
    };
    const offerAnyway = (text) => {
      out.innerHTML = `${c.esc(text)} <button type="button" id="force">${c.esc(c.t('download_anyway'))}</button>`;
      box.querySelector('#force').onclick = () => startPull(true);
    };
    const startPull = async (force) => {
      go.disabled = true;
      try { await c.api('/pull', { body: { model: form.m.value.trim(), force } }); out.textContent = ''; tick().catch(() => {}); }
      catch (err) { if (err.detail === 'not_enough_space' && !force) offerAnyway(c.errText(err)); else c.toast(c.errText(err)); }
      go.disabled = false;
    };
    form.onsubmit = (e) => { e.preventDefault(); startPull(false); };
  },
};
