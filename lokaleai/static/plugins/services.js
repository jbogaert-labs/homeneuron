// A client that is only an IP address gets a hint (and for admins a link) to name it in the Usage settings.
const IP = /^(\d{1,3}\.){3}\d{1,3}$|^[0-9a-f:]+:[0-9a-f:]*$/i;
function usedBy(u, c, admin) {
  const v = u === '@local' ? c.t('local') : u.trim();
  if (!IP.test(v)) return `<span class="chip">${c.esc(v)}</span>`;
  const tip = c.esc(c.t('name_client_hint'));
  return admin ? `<a class="chip" href="#/admin" title="${tip}">${c.esc(v)} ✎</a>` : `<span class="chip" title="${tip}">${c.esc(v)}</span>`;
}

const lang = () => document.documentElement.lang || 'en';
const tr = (v) => (v && typeof v === 'object' ? v[lang()] || v.en || '' : v || '');
// Display name in the UI language (catalog services); s.name stays the key for API calls and typed confirmations.
const label = (s) => (s.label ? tr(s.label) : s.name);
// Services on this box (read-only status) + discovery for admins.
async function draw(el, c, compact, opened = false) {
  const d = await c.api(`/status${opened ? '?opened=true' : ''}`);
  if (!d.services.length) { el.innerHTML = `<p class="muted">${c.esc(c.t('none'))}</p>`; return d; }
  if (compact) { el.innerHTML = d.services.map((s) => `<div class="row"><span class="dot ${s.up ? 'ok' : 'bad'}"></span>${c.esc(label(s))}<span class="spacer"></span><span class="muted">${s.uptime == null ? '' : s.uptime + '%'}</span></div>`).join(''); return d; }
  const admin = c.isAdmin;
  const blocked = admin ? d.services.map((s) => s.not_allowed).filter(Boolean) : [];
  const acts = (s, i) => {
    if (!admin) return '';
    const edit = `<button data-e="${i}">${c.esc(c.t('edit'))}</button>`;
    if (s.protected) return `<span class="chip">${c.esc(c.t('protected'))}</span> ${edit}`;
    if (!s.manageable) return edit;
    return ['start', 'restart', 'stop'].map((a) => `<button data-a="${a}" data-i="${i}">${c.esc(c.t(a))}</button>`).join(' ') + ' ' + edit;
  };
  el.innerHTML = `<table><tr><th></th><th>${c.esc(c.t('name'))}</th><th>${c.esc(c.t('purpose'))}</th><th>${c.esc(c.t('used_by'))}</th><th>${c.esc(c.t('http'))}</th><th>${c.esc(c.t('unit'))}</th><th class="num">${c.esc(c.t('latency'))}</th><th class="num">${c.esc(c.t('uptime'))}</th><th class="num">${c.esc(c.t('requests_24h'))}</th><th>${c.esc(c.t('models'))}</th>${admin ? '<th></th>' : ''}</tr>${d.services.map((s, i) => `<tr><td><span class="dot ${s.up ? 'ok' : 'bad'}"></span></td><td>${c.esc(label(s))}${s.catalog ? ` <span class="chip">${c.esc(c.t('managed_by_lai'))}</span>` : ''}${s.plugin ? ` <a class="chip" href="#/p/catalog">${c.esc(c.t('plugin'))}</a>` : ''}</td><td class="muted">${c.esc(tr(s.purpose) || '–')}</td><td>${(s.used_by || []).length ? s.used_by.map((u) => usedBy(u, c, admin)).join(', ') : '<span class="muted">–</span>'}</td><td>${s.http ?? '–'}</td><td>${c.esc(s.unit ?? '–')}</td><td class="num">${c.fmt.ms(s.latency_ms)}</td><td class="num">${s.uptime == null ? '–' : s.uptime + '%'}</td><td class="num">${c.fmt.num(s.requests_24h)}</td><td>${s.models.map((m) => `<span class="chip">${c.esc(m)}</span>`).join('')}</td>${admin ? `<td>${acts(s, i)}</td>` : ''}</tr>`).join('')}</table>${blocked.length ? `<p class="muted small">${c.esc(c.t('not_allowed', { units: blocked.join(', ') }))}</p>` : ''}${admin && !d.helper && !c.container ? `<p class="muted small"><span class="dot warn"></span>${c.esc(c.t('helper_off'))}</p>` : ''}`;
  const again = () => draw(el, c, false).catch((e) => c.toast(c.errText(e)));
  el.querySelectorAll('button[data-a]').forEach((b) => (b.onclick = async () => {
    const s = d.services[+b.dataset.i];
    const action = b.dataset.a;
    if (!(await c.confirmTyped(c.t('action_confirm').replace('{action}', c.t(action).toLowerCase()), s.name))) return;
    b.disabled = true;
    try { await c.api('/action', { body: { name: s.name, action, confirm: s.name } }); c.toast(`${label(s)}: ${c.t(action)} ✓`); } catch (e) { c.toast(c.errText(e)); }
    draw(el, c, false).catch(() => {});
  }));
  el.querySelectorAll('button[data-e]').forEach((b) => (b.onclick = () => {
    const s = d.services[+b.dataset.e];
    const tr = b.closest('tr');
    const form = document.createElement('tr');
    form.innerHTML = `<td></td><td colspan="11"><form class="row"><label>${c.esc(c.t('name'))} <input name="n" maxlength="80"></label><label>${c.esc(c.t('purpose'))} <input name="p" maxlength="200" size="34"></label><label>${c.esc(c.t('used_by'))} <input name="u" maxlength="200" size="24"></label><label>${c.esc(c.t('client_label'))} <input name="c" maxlength="80"></label><button class="primary">${c.esc(c.t('save'))}</button><button type="button" data-x>${c.esc(c.t('cancel'))}</button>${s.catalog ? '' : `<button type="button" class="danger" data-f title="${c.esc(c.t('forget_hint'))}">${c.esc(c.t('forget'))}</button>`}</form></td>`;
    const f = form.querySelector('form');
    f.n.value = s.name; f.p.value = typeof s.purpose === 'string' ? s.purpose : ''; f.u.value = s.used_by_manual || ''; f.c.value = s.client || '';
    tr.after(form);
    b.disabled = true;
    form.querySelector('[data-x]').onclick = () => { form.remove(); b.disabled = false; b.focus(); };
    f.onsubmit = async (e) => {
      e.preventDefault();
      try { await c.api('/edit', { body: { name: s.name, new_name: f.n.value.trim(), purpose: f.p.value.trim(), used_by: f.u.value.trim(), client: f.c.value.trim() } }); again(); } catch (err) { c.toast(c.errText(err)); }
    };
    const fb = form.querySelector('[data-f]');
    if (fb) fb.onclick = async () => { try { await c.api('/forget', { body: { name: s.name } }); again(); el.dispatchEvent(new Event('forgotten')); } catch (err) { c.toast(c.errText(err)); } };
  }));
  return d;
}

async function detect(box, c, onAdded) {
  box.innerHTML = `<p class="muted">…</p>`;
  const d = await c.api('/detect');
  if (!d.found.length) { box.innerHTML = `<p class="muted">${c.esc(c.t('nothing_found'))}</p>`; return; }
  box.innerHTML = `<h2>${c.esc(c.t('found'))}</h2><table><tr><th></th><th>${c.esc(c.t('name'))}</th><th>${c.esc(c.t('source'))}</th><th>URL</th><th>${c.esc(c.t('unit'))}</th></tr>${d.found.map((f, i) => `<tr><td><input type="checkbox" aria-label="${c.esc(f.name)}" data-i="${i}" ${f.unknown ? '' : 'checked'}></td><td><input aria-label="${c.esc(c.t('name'))}" data-n="${i}" value="${c.esc(f.name)}"><div class="muted">${c.esc(tr(f.purpose))}</div></td><td>${f.source.map((s) => `<span class="chip">${c.esc(s)}</span>`).join('')}${f.remote ? ` <span class="chip">${c.esc(c.t('remote'))}</span>` : ''}</td><td class="mono">${c.esc(f.url || '–')}</td><td class="mono">${c.esc(f.unit || '–')}</td></tr>`).join('')}</table><p><button class="primary">${c.esc(c.t('add_selected'))}</button></p>`;
  box.querySelector('button.primary').onclick = async () => {
    const services = [];
    box.querySelectorAll('[data-i]').forEach((cb) => {
      if (!cb.checked) return;
      const f = d.found[+cb.dataset.i];
      const name = box.querySelector(`[data-n="${cb.dataset.i}"]`).value.trim() || f.name;
      services.push({ name, url: f.url || '', unit: f.unit || '', client: f.client || '', purpose: f.purpose || '' });
    });
    if (!services.length) return;
    try { await c.api('/add', { body: { services } }); box.innerHTML = ''; onAdded(); } catch (e) { c.toast(c.errText(e)); }
  };
}

export default {
  async overview(el, c) { await draw(el, c, true); },
  async render(root, c) {
    root.innerHTML = `<div class="card" id="s"></div>${c.isAdmin ? `<div class="card"><div class="row"><button id="det">${c.esc(c.t('detect'))}</button><span class="muted">${c.esc(c.t('detect_hint'))}</span></div><div id="found"></div></div>` : ''}`;
    const el = root.querySelector('#s');
    const d = await draw(el, c, false, c.isAdmin);
    c.every(30000, () => { if (!el.querySelector('form')) draw(el, c, false).catch(() => {}); });
    if (!c.isAdmin) return;
    const box = root.querySelector('#found');
    const run = () => detect(box, c, () => draw(el, c, false)).catch((e) => (box.textContent = c.errText(e)));
    root.querySelector('#det').onclick = run;
    if (!d.services.length) run();
    // Services removed from the list earlier: discovery skips them until allowed again.
    root.insertAdjacentHTML('beforeend', '<div class="card" id="dis" hidden></div>');
    const dis = root.querySelector('#dis');
    const drawDismissed = async () => {
      const r = await c.api('/dismissed');
      dis.hidden = !r.dismissed.length;
      dis.innerHTML = `<details><summary>${c.esc(c.t('dismissed'))} (${r.dismissed.length})</summary>${r.dismissed.map((n, i) => `<div class="row"><span class="mono">${c.esc(n)}</span><span class="spacer"></span><button data-r="${i}">${c.esc(c.t('restore'))}</button></div>`).join('')}</details>`;
      dis.querySelectorAll('[data-r]').forEach((b) => (b.onclick = async () => { try { await c.api('/restore', { body: { name: r.dismissed[+b.dataset.r] } }); drawDismissed(); } catch (e) { c.toast(c.errText(e)); } }));
    };
    drawDismissed().catch(() => {});
    el.addEventListener('forgotten', () => drawDismissed().catch(() => {}));
  },
};
