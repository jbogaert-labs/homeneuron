// Catalog: install / remove extra AI services.
const progress = (p, c) => `<p>${c.esc(c.t('busy'))}${p?.pct == null ? '' : ` ${p.pct}%`}</p><div class="bar ${p?.pct == null ? 'wait' : ''}"><div data-pct="${p?.pct ?? 100}"></div></div><p class="muted small mono">${c.esc(p?.line || c.t('starting'))}</p>`;
const paint = (el) => el.querySelectorAll('[data-pct]').forEach((b) => (b.style.width = `${b.dataset.pct}%`));

// What the admin typed or opened survives a redraw (a job that ends redraws the page).
function remember(root) {
  const forms = {};
  root.querySelectorAll('form[data-key]').forEach((f) => {
    const values = {};
    f.querySelectorAll('input[name]').forEach((i) => { if (i.value !== i.defaultValue) values[i.name] = i.value; });
    forms[f.dataset.key] = { values, open: f.closest('details')?.open };
  });
  const purge = [...root.querySelectorAll('[data-purge]')].filter((x) => x.checked).map((x) => x.dataset.key);
  return () => {
    root.querySelectorAll('form[data-key]').forEach((f) => {
      const old = forms[f.dataset.key]; if (!old) return;
      for (const [k, v] of Object.entries(old.values)) if (f.elements[k]) f.elements[k].value = v;
      if (old.open && f.closest('details')) f.closest('details').open = true;
    });
    root.querySelectorAll('[data-purge]').forEach((x) => (x.checked = purge.includes(x.dataset.key)));
  };
}

async function draw(root, c) {
  const d = await c.api('/list');
  const L = (o) => (o && (o[c.lang] || o.en)) || '';
  // Secrets are never sent back by the server: show whether one is set, and leave the field empty to keep it.
  const field = (v, val, installed) => v.secret
    ? c.field(L(v.label), `<input type="password" autocomplete="new-password" name="${c.esc(v.key)}" placeholder="${c.esc(installed && val ? c.t('secret_set') : c.t('secret_empty'))}">`)
    : c.field(L(v.label), `<input name="${c.esc(v.key)}" value="${c.esc(val ?? '')}" ${v.default === '' ? `placeholder="${c.esc(c.t('keep_current'))}"` : ''}>`);
  // Some defaults follow the language of the interface (a Dutch voice for Dutch).
  const dflt = (v) => v[`default_${c.lang}`] ?? v.default;
  const why = d.helper ? '' : ` <span class="muted small">${c.esc(c.t('cannot_here'))}</span>`;
  const updateForm = (m, i) => m.kind === 'native'
    ? `<details><summary>${c.esc(c.t('update'))}</summary><form data-up="${i}" data-key="up-${c.esc(m.id)}">${(m.env || []).map((v) => field(v, dflt(v), false)).join('')}<p><button class="primary" ${d.helper ? '' : 'disabled'}>${c.esc(c.t('update'))}</button>${why}</p></form></details>`
    : `<form data-up="${i}" data-key="up-${c.esc(m.id)}"><p><button ${d.helper ? '' : 'disabled'} title="${c.esc(c.t('update_compose'))}">${c.esc(c.t('update'))}</button> <span class="muted">${c.esc(c.t('update_compose'))}</span>${why}</p></form>`;
  const pl = (await c.rawApi('/api/plugins')).plugins;
  let html = `<h2>${c.esc(c.t('builtin'))}</h2><div class="grid">${pl.map((p) => `<div class="card"><div class="row"><strong>${c.esc(L(p.name))}</strong> <span class="chip">${c.esc(p.version)}</span><span class="spacer"></span>${c.isAdmin && p.id !== 'catalog' ? `<label class="row"><input type="checkbox" data-pl="${c.esc(p.id)}" ${p.enabled ? 'checked' : ''}> ${c.esc(c.t('on'))}</label>` : ''}</div><p class="muted">${c.esc(L(p.description))}</p></div>`).join('')}</div>`;
  if (c.isAdmin) html += `<p class="muted"><a href="#/admin">${c.esc(c.t('settings_in_admin'))}</a></p>`;
  html += d.helper ? '' : `<div class="card"><span class="dot warn"></span>${c.esc(c.t(c.container ? 'helper_docker' : 'helper_missing'))}</div>`;
  const onMachine = (m) => m.installed || (m.present && m.present.running);
  const card = (m, i) => {
    const job = m.job;
    const busy = job && job.status === 'running';
    const chips = [m.gpu ? c.t('gpu') : c.t('cpu'), c.t('kind_' + m.kind)];
    if (m.size_gb) chips.push(`${c.t('size')} ~${c.fmt.num(m.size_gb)} GB`);
    let h = `<div class="card"><h2>${c.esc(L(m.name))}</h2><p class="muted">${c.esc(L(m.description))}</p>
      <p>${chips.map((x) => `<span class="chip">${c.esc(x)}</span>`).join(' ')} <span class="chip mono">${c.esc(m.image)}</span></p>`;
    if (busy) return h + `<div data-job="${c.esc(m.id)}">${progress(job.progress, c)}</div></div>`;
    if (job && job.status === 'error') h += `<p class="err">${c.esc(c.errText({ detail: job.error || 'failed' }))}</p>`;
    if (m.kind === 'adopt' || (m.kind !== 'adopt' && !m.installed && m.present && m.present.running)) {
      if (m.present && m.present.running) {
        h += `<p><span class="dot ok"></span>${c.esc(c.t('present'))}${m.present.ports.length ? ` · ${c.esc(c.t('port'))} ${m.present.ports.join(', ')}` : ''}</p>`;
        h += m.protected ? `<p class="muted">${c.esc(c.t('protected_note'))}</p>` : `<p><a href="#/p/services">${c.esc(c.t('managed_in_services'))}</a></p>`;
        if (m.kind === 'native' && c.isAdmin) h += updateForm(m, i);
        return h + '</div>';
      }
      if (m.kind === 'adopt') return h + `<p class="muted"><span class="dot bad"></span>${c.esc(c.t('absent'))} · ${c.esc(c.t('not_installable_yet'))}</p></div>`;
    }
    if (m.installed) {
      h += `<p><span class="dot ok"></span>${c.esc(c.t('installed'))} ${c.esc(c.fmt.time(m.installed.at))}${m.installed.env?.[m.port_var] ? ` · ${c.esc(c.t('port'))} ${c.esc(m.installed.env[m.port_var])}` : ''}${m.installed.recovered ? ` <span class="chip">${c.esc(c.t('recovered'))}</span>` : ''}</p>`;
      if (c.isAdmin) {
        const cur = m.installed.env || {};
        h += updateForm(m, i);
        if (m.kind === 'compose') h += `<details><summary>${c.esc(c.t('settings'))}</summary><form data-cfg="${i}" data-key="cfg-${c.esc(m.id)}">${(m.env || []).map((v) => field(v, cur[v.key] ?? v.unset, true)).join('')}<p><button class="primary">${c.esc(c.t('save_restart'))}</button></p></form></details>`;
        if (m.kind === 'compose') h += `<label class="row"><input type="checkbox" data-purge="${i}" data-key="${c.esc(m.id)}"> ${c.esc(c.t('purge'))}</label>`;
        h += `<button class="danger" data-rm="${i}">${c.esc(c.t('remove'))}</button>`;
      }
      return h + '</div>';
    }
    if (c.isAdmin) h += `<form data-f="${i}" data-key="f-${c.esc(m.id)}">${(m.env || []).map((v) => field(v, dflt(v), false)).join('')}<p><button class="primary" ${d.helper ? '' : 'disabled'}>${c.esc(c.t('install'))}</button>${why}</p></form>`;
    return h + '</div>';
  };
  const here = d.items.map((m, i) => [m, i]).filter(([m]) => onMachine(m));
  const rest = d.items.map((m, i) => [m, i]).filter(([m]) => !onMachine(m));
  if (here.length) html += `<h2>${c.esc(c.t('on_machine'))}</h2><div class="grid">${here.map(([m, i]) => card(m, i)).join('')}</div>`;
  html += `<h2>${c.esc(c.t('available'))}</h2><div class="grid">${rest.map(([m, i]) => card(m, i)).join('')}</div>`;
  const restore = remember(root);
  root.innerHTML = html;
  restore();
  paint(root);
  const again = () => draw(root, c).catch((err) => c.toast(c.errText(err)));
  root.querySelectorAll('[data-pl]').forEach((cb) => (cb.onchange = async () => {
    try { await c.rawApi(`/api/plugins/${cb.dataset.pl}/enabled`, { body: { enabled: cb.checked } }); location.reload(); } catch (err) { c.toast(c.errText(err)); }
  }));
  root.querySelectorAll('form[data-f]').forEach((f) => (f.onsubmit = async (e) => {
    e.preventDefault();
    const m = d.items[+f.dataset.f];
    const env = {}; (m.env || []).forEach((v) => (env[v.key] = f.elements[v.key].value.trim()));
    const size = m.size_gb ? c.t('install_size', { n: c.fmt.num(m.size_gb) }) : '';
    if (!(await c.confirmBox(c.t('install_confirm', { name: L(m.name), size }), c.t('install')))) return;
    const btn = f.querySelector('button'); btn.disabled = true;
    try { await c.api('/install', { body: { id: m.id, env } }); } catch (err) { btn.disabled = false; c.toast(c.errText(err)); return; }
    again();
  }));
  root.querySelectorAll('form[data-cfg]').forEach((f) => (f.onsubmit = async (e) => {
    e.preventDefault();
    const m = d.items[+f.dataset.cfg];
    const env = {};
    (m.env || []).forEach((v) => { const val = f.elements[v.key].value.trim(); if (!(v.secret && !val)) env[v.key] = val; });
    const btn = f.querySelector('button'); btn.disabled = true; btn.textContent = c.t('busy');
    try { await c.api('/configure', { body: { id: m.id, env } }); c.toast(`${L(m.name)} ✓`); delete f.dataset.key; } catch (err) { btn.disabled = false; btn.textContent = c.t('save_restart'); c.toast(c.errText(err)); return; }
    again();
  }));
  root.querySelectorAll('form[data-up]').forEach((f) => (f.onsubmit = async (e) => {
    e.preventDefault();
    const m = d.items[+f.dataset.up];
    const env = {}; if (m.kind === 'native') (m.env || []).forEach((v) => (env[v.key] = f.elements[v.key].value.trim()));
    if (!(await c.confirmTyped(c.t('update_confirm', { name: L(m.name) }), m.id))) return;
    try { await c.api('/update', { body: { id: m.id, env } }); again(); } catch (err) { c.toast(c.errText(err)); }
  }));
  root.querySelectorAll('[data-rm]').forEach((b) => (b.onclick = async () => {
    const m = d.items[+b.dataset.rm];
    if (!(await c.confirmTyped(c.t(m.kind === 'native' ? 'remove_confirm_native' : 'remove_confirm'), m.id))) return;
    const purge = root.querySelector(`[data-purge="${b.dataset.rm}"]`)?.checked || false;
    try { await c.api('/remove', { body: { id: m.id, confirm: m.id, purge } }); again(); } catch (err) { c.toast(c.errText(err)); }
  }));
  return d.items.some((m) => m.job && m.job.status === 'running');
}

export default {
  async render(root, c) {
    let busy = await draw(root, c);
    // Only poll while a job runs, and never redraw over a form the admin is filling in.
    c.every(3000, async () => {
      if (!busy) return;
      const jobs = await c.api('/progress').catch(() => null);
      if (!jobs) return;
      root.querySelectorAll('[data-job]').forEach((el) => { const j = jobs[el.dataset.job]; if (j?.status === 'running') { el.innerHTML = progress(j.progress, c); paint(el); } });
      const drawn = [...root.querySelectorAll('[data-job]')].map((el) => el.dataset.job);
      const running = Object.keys(jobs).filter((id) => jobs[id].status === 'running');
      if (drawn.length === running.length && running.every((id) => drawn.includes(id))) return;
      const active = document.activeElement;
      if (active && root.contains(active) && ['INPUT', 'SELECT', 'TEXTAREA'].includes(active.tagName)) return;
      busy = await draw(root, c);
    });
    root.addEventListener('submit', () => { busy = true; }, true);
  },
};
