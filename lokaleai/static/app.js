// HomeNeuron shell: login, navigation, i18n, plugin loader and shared UI helpers.
import { MODES, applyLook, mode, setMode, shrink, store } from './look.js';

const $ = (s, r = document) => r.querySelector(s);
const main = $('#main');
const nav = $('#nav');
applyLook({}); // light or dark at once; the rest follows with the first answer of the server

// ---------------------------------------------------------------- i18n --
const LANGS = ['en', 'nl'];
let lang = LANGS.includes(store.get('lai.lang')) ? store.get('lai.lang') : (navigator.language || 'en').toLowerCase().startsWith('nl') ? 'nl' : 'en';
let dict = {};
async function loadLang() {
  dict = await (await fetch(`/i18n/${lang}.json`)).json();
  document.documentElement.lang = lang;
}
// Another language: only kept when its texts really arrived.
async function switchLang(next) {
  const old = lang; lang = next;
  try { await loadLang(); } catch { lang = old; toast(t('err.network')); return; }
  store.set('lai.lang', lang);
}
const t = (k, vars) => {
  let s = dict[k] ?? k;
  for (const [a, b] of Object.entries(vars || {})) s = s.replaceAll(`{${a}}`, b);
  return s;
};
const L = (obj) => (obj && (obj[lang] || obj.en)) || '';

// ------------------------------------------------------------- helpers --
export const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const locale = () => (lang === 'nl' ? 'nl-BE' : 'en-GB');
const fmt = {
  // A number with a fixed count of decimals, written as in the language of the interface (4,9 or 4.9).
  dec(n, digits = 1) { return Number(n).toLocaleString(locale(), { minimumFractionDigits: digits, maximumFractionDigits: digits }); },
  bytes(n) {
    if (n == null) return '–';
    const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; n = Number(n);
    while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
    return `${fmt.dec(n, n < 10 && i ? 1 : 0)} ${u[i]}`;
  },
  num(n) { return n == null ? '–' : Number(n).toLocaleString(locale()); },
  // Long durations as "2 d 5 h" / "5 h 52 min" (NL: "2 d 5 u" / "5 u 52 min").
  dur(sec) {
    if (sec == null) return '–';
    const h = lang === 'nl' ? 'u' : 'h'; sec = Math.max(0, Math.round(Number(sec)));
    const d = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    if (d) return `${d} d ${hh} ${h}`;
    if (hh) return `${hh} ${h} ${m} min`;
    return m ? `${m} min` : `${sec} s`;
  },
  ms(n) { if (n == null) return '–'; return n < 1000 ? `${Math.round(n)} ms` : n < 60000 ? `${fmt.dec(n / 1000)} s` : `${fmt.dec(n / 60000)} min`; },
  time(ts) { if (!ts) return '–'; const d = typeof ts === 'number' ? new Date(ts * 1000) : new Date(ts); return d.toLocaleString(locale(), { dateStyle: 'short', timeStyle: 'short' }); },
  ago(ts) { if (!ts) return '–'; const s = Math.max(0, Date.now() / 1000 - ts); return s < 90 ? t('just_now') : s < 5400 ? t('min_ago', { n: Math.round(s / 60) }) : s < 172800 ? t('h_ago', { n: Math.round(s / 3600) }) : t('d_ago', { n: Math.round(s / 86400) }); },
};

// A login is the cookie and this key, which the server gives together with it to a page that sends the header, also
// without a key yet. The browser sends the cookie to every app on the machine, but the key stays in the storage of this
// page. Read again each time: another tab may have a newer one.
const KEY = 'lai.page';
let lastKey = ''; // for a browser that blocks storage: until the page is loaded again
const pageKey = () => store.get(KEY) ?? lastKey;
const keepKey = (key) => { lastKey = key; store.set(KEY, key); };
// After SSO the key is in the address. One that opens nothing is not kept.
async function keyFromAddress() {
  const key = /[?&]page=([0-9a-f]{64})$/.exec(location.hash)?.[1];
  if (!key) return;
  history.replaceState(null, '', '#/');
  const old = pageKey(); keepKey(key);
  const s = await api('/api/auth/status', { quiet: true });
  if (!s.user && !s.mfa_pending) keepKey(old);
}
// Logged in on another tab: this one follows.
window.addEventListener('storage', (e) => { if (e.key === KEY && state.authStatus && !state.user) start().catch(() => {}); });

export class ApiError extends Error { constructor(status, detail) { super(detail); this.status = status; this.detail = detail; } }
// The same request twice at the same time (a double click, a slow server that is asked again) is sent once.
const busy = new Map();
const GET_TIMEOUT = 60000;
function api(path, opts = {}) {
  const read = opts.body === undefined && !opts.form && !opts.method;
  const key = `${opts.method || (read ? 'GET' : 'POST')} ${path} ${opts.form ? 'form' : JSON.stringify(opts.body)}`;
  if (busy.has(key)) return busy.get(key);
  // After a change, what was asked before it may be out of date: ask again rather than share that answer.
  const fresh = () => { if (!read) for (const k of busy.keys()) if (k.startsWith('GET ')) busy.delete(k); };
  fresh();
  const p = send(path, opts, read).finally(() => { if (busy.get(key) === p) busy.delete(key); fresh(); });
  busy.set(key, p);
  return p;
}
async function send(path, opts, read) {
  const init = { method: opts.method || (opts.body !== undefined || opts.form ? 'POST' : 'GET'), headers: { 'X-LAI': '1', 'X-LAI-Page': pageKey() || 'none' }, credentials: 'same-origin' };
  if (opts.form) init.body = opts.form;
  else if (opts.body !== undefined) { init.body = JSON.stringify(opts.body); init.headers['Content-Type'] = 'application/json'; }
  if (read) init.signal = AbortSignal.timeout?.(GET_TIMEOUT); // a change may take long (loading a model), an answer to read may not
  let res, data = null;
  try {
    res = await fetch(path, init);
    if (res.headers.has('X-LAI-Page')) keepKey(res.headers.get('X-LAI-Page'));
    data = await res.json().catch((e) => { if (e.name === 'TimeoutError') throw e; return null; }); // not JSON: null
  } catch (e) { throw new ApiError(0, e.name === 'TimeoutError' ? 'timeout' : 'network'); }
  if (!res.ok) {
    // Validation errors (422) come as a list: show them as one translated message.
    const detail = (data && (typeof data.detail === 'string' ? data.detail : res.status === 422 ? 'invalid_input' : data.detail && JSON.stringify(data.detail))) || (res.status === 404 ? 'not_found' : `http_error:${res.status}`);
    if (res.status === 401 && !opts.quiet && state.user) {
      // Session ended (expired, logged out elsewhere): forget the user and show the login page.
      state.user = null; clearTimers(); location.hash = '#/login'; start(false).catch(() => {});
    }
    throw new ApiError(res.status, detail);
  }
  return data;
}

// Save a file. Not with a plain link: that would go without the key.
async function download(path) {
  const res = await fetch(path, { headers: { 'X-LAI-Page': pageKey() } }).catch(() => { throw new ApiError(0, 'network'); });
  if (!res.ok) throw new ApiError(res.status, (await res.json().catch(() => null))?.detail || `http_error:${res.status}`);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(await res.blob());
  a.download = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') || '')?.[1] || '';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}

let toastTimer;
function toast(msg) {
  const el = $('#toast'); el.textContent = msg; el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (el.hidden = true), 4000);
}
// tr: the texts to look in; a plugin passes its own, which come before those of the app.
function errText(e, tr = t) {
  const d = String(e?.detail ?? '');
  const i = d.indexOf(':');
  const code = i < 0 ? d : d.slice(0, i);
  const arg = i < 0 ? '' : d.slice(i + 1).trim();
  if (/^[a-z_0-9]+$/.test(code) && tr('err.' + code) !== 'err.' + code) {
    const tpl = tr('err.' + code);
    // Codes with a free-form tail (installer output, an error from Ollama): translated text, then the tail.
    return tpl.includes('{key}') ? tr('err.' + code, { key: arg }) : arg ? `${tpl}: ${arg}` : tpl;
  }
  return d || String(e);
}

// One place for every dialog: Enter and the action button say yes; Cancel, Escape and leaving the page say no.
function modal(html, yes, read = () => true, no = false) {
  return new Promise((resolve) => {
    const d = document.createElement('dialog');
    d.innerHTML = `<form method="dialog">${html}<div class="row"><span class="spacer"></span><button type="button" data-x="no">${esc(t('cancel'))}</button>${yes}</div></form>`;
    document.body.append(d);
    d.setAttribute('aria-label', $('p, label span', d).textContent);
    let result = no;
    d.addEventListener('close', () => { d.remove(); resolve(result); });
    $('[data-x=no]', d).addEventListener('click', () => d.close());
    $('form', d).addEventListener('submit', (ev) => { ev.preventDefault(); if ($('[data-x=yes]', d).disabled) return; result = read(d); d.close(); });
    d.showModal(); $('input', d)?.focus();
  });
}
const closeDialogs = () => document.querySelectorAll('dialog[open]').forEach((d) => d.close());

// A new password in a dialog (a password field, never shown in clear like prompt() does).
const askPassword = (message) => modal(field(message, '<input type="password" name="p" minlength="10" maxlength="256" autocomplete="new-password" required>'),
  `<button class="primary" data-x="yes">${esc(t('save'))}</button>`, (d) => $('input', d).value, null);

// A plain question with Cancel and an action button.
const confirmBox = (message, yes) => modal(`<p>${esc(message)}</p>`, `<button class="primary" data-x="yes">${esc(yes || t('confirm'))}</button>`);

// A form field with its label tied to it (a tap on the label focuses the field, screen readers read it out).
const field = (label, control) => `<label class="f"><span>${esc(label)}</span>${control}</label>`;

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); } catch {
    // Plain http has no clipboard API: select and copy the old way.
    const x = document.createElement('textarea');
    x.value = text; x.className = 'offscreen'; document.body.append(x); x.select();
    const ok = document.execCommand('copy'); x.remove();
    if (!ok) { toast(t('copy_failed')); return; }
  }
  toast(t('copied'));
}

function confirmTyped(message, expected) {
  const answer = modal(`<p>${esc(message)}</p><p><code>${esc(expected)}</code></p><input class="mono" autocomplete="off" aria-label="${esc(t('type_here', { name: expected }))}">`,
    `<button class="danger" data-x="yes" disabled>${esc(t('confirm'))}</button>`);
  const d = document.body.lastElementChild; const inp = $('input', d);
  inp.addEventListener('input', () => ($('[data-x=yes]', d).disabled = inp.value.trim() !== expected));
  return answer;
}

// ---------------------------------------------------------------- chart --
// The order keeps neighbours apart for colour-blind eyes too; every colour stands out on the light and the dark panel.
const COLORS = ['#1f6feb', '#e36209', '#8250df', '#1a7f37', '#d63384', '#0598bc', '#cf222e', '#bf8700', '#57606a', '#2da44e'];
export function color(i) { return COLORS[i % COLORS.length]; }
// Round axis values: steps of 1, 2, 2.5 or 5 times a power of ten.
function niceStep(max, parts) {
  const raw = max / parts, p = 10 ** Math.floor(Math.log10(raw));
  return [1, 2, 2.5, 5, 10].find((m) => m * p >= raw * 0.999) * p;
}
const chartSize = new ResizeObserver((entries) => entries.forEach(({ target: el }) => {
  if (el.chartDraw && Math.abs(el.clientWidth - el.chartWidth) > 4) el.chartDraw();
}));

function chart(el, series, opts = {}) {
  // series: {name: [[ts, avg, max], ...]}. Drawn at the real width, so text keeps its shape on a phone.
  const names = Object.keys(series);
  if (!names.length || names.every((n) => !series[n].length)) { el.chartDraw = null; el.innerHTML = `<p class="muted">${esc(t('no_data'))}</p>`; return; }
  const name = (n) => (opts.label ? opts.label(n) : n);
  const yfmt = opts.yfmt || ((y) => Number(y).toLocaleString(locale(), { maximumFractionDigits: 2 }));
  let x0 = Infinity, x1 = -Infinity, y1 = opts.max ?? 0;
  for (const n of names) for (const [x, , m] of series[n]) { x0 = Math.min(x0, x); x1 = Math.max(x1, x); if (opts.max == null) y1 = Math.max(y1, m); }
  if (opts.since) x0 = opts.since; if (opts.until) x1 = opts.until;
  if (x1 <= x0) x1 = x0 + 1; if (y1 <= 0) y1 = 1;
  const step = niceStep(y1, 4); y1 = Math.ceil(y1 / step - 0.001) * step;
  const values = names.map((n) => new Map(series[n].map(([x, avg]) => [x, avg])));
  const times = [...new Set(values.flatMap((m) => [...m.keys()]))].filter((x) => x >= x0 - 1).sort((p, q) => p - q);
  const tick = (x) => new Date(x * 1000).toLocaleString(locale(), (x1 - x0) > 172800 ? { day: '2-digit', month: '2-digit' } : { hour: '2-digit', minute: '2-digit' });

  el.chartDraw = () => {
    const W = Math.max(el.clientWidth || 800, 240), H = 220;
    el.chartWidth = el.clientWidth;
    const labels = []; for (let y = 0; y <= y1 + step / 2; y += step) labels.push([y, yfmt(y)]);
    const P = { l: Math.max(...labels.map(([, l]) => l.length)) * 6.5 + 12, r: 10, t: 10, b: 24 };
    const X = (x) => P.l + ((x - x0) / (x1 - x0)) * (W - P.l - P.r);
    const Y = (y) => H - P.b - (y / y1) * (H - P.t - P.b);
    const cols = W < 520 ? 2 : 4;
    let svg = `<svg class="chart" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" tabindex="0" aria-label="${esc(names.map(name).join(', '))}"><g class="grid">`;
    for (const [y, l] of labels) svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${Y(y)}" y2="${Y(y)}"/><text x="${P.l - 6}" y="${Y(y) + 4}" text-anchor="end">${esc(l)}</text>`;
    for (let i = 0; i <= cols; i++) { const x = x0 + ((x1 - x0) * i) / cols; svg += `<text x="${X(x)}" y="${H - 6}" text-anchor="${i === 0 ? 'start' : i === cols ? 'end' : 'middle'}">${esc(tick(x))}</text>`; }
    svg += `</g><line class="cross" y1="${P.t}" y2="${H - P.b}" visibility="hidden"/>`;
    names.forEach((n, i) => {
      svg += `<polyline fill="none" stroke="${color(i)}" stroke-width="2" stroke-linejoin="round" points="${series[n].map(([x, avg]) => `${X(x).toFixed(1)},${Y(avg).toFixed(1)}`).join(' ')}"/>`;
      if (series[n].length <= 40) svg += series[n].map(([x, avg]) => `<circle cx="${X(x).toFixed(1)}" cy="${Y(avg).toFixed(1)}" r="3" fill="${color(i)}"/>`).join('');
    });
    svg += names.map((n, i) => `<circle class="mark" r="4.5" fill="${color(i)}" visibility="hidden"/>`).join('') + '</svg>';
    el.innerHTML = `<div class="plot">${svg}<div class="tip" hidden></div></div><div class="legend">${names.map((n, i) => `<span><i data-c="${i}"></i>${esc(name(n))}</span>`).join('')}</div>`;
    el.querySelectorAll('.legend i').forEach((i) => (i.style.background = color(+i.dataset.c)));

    // Hover, tap or arrow keys: a line at the nearest moment with the value of every series.
    const node = $('svg', el), tip = $('.tip', el), cross = $('.cross', el), marks = el.querySelectorAll('.mark');
    let at = -1;
    const show = (i) => {
      at = Math.min(Math.max(i, 0), times.length - 1);
      const x = times[at], px = X(x);
      cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
      tip.innerHTML = `<div class="muted">${esc(fmt.time(x))}</div>`;
      names.forEach((n, k) => {
        const v = values[k].get(x);
        marks[k].setAttribute('visibility', v == null ? 'hidden' : 'visible');
        if (v == null) return;
        marks[k].setAttribute('cx', px); marks[k].setAttribute('cy', Y(v));
        tip.insertAdjacentHTML('beforeend', `<div><i></i>${esc(name(n))}: <strong>${esc(yfmt(v))}</strong></div>`);
        tip.lastChild.firstChild.style.background = color(k);
      });
      tip.hidden = false;
      tip.style.left = `${Math.min(Math.max(px - tip.offsetWidth / 2, 0), W - tip.offsetWidth)}px`;
    };
    const hide = () => { at = -1; tip.hidden = true; [cross, ...marks].forEach((m) => m.setAttribute('visibility', 'hidden')); };
    const nearest = (e) => {
      const x = x0 + ((e.clientX - node.getBoundingClientRect().left - P.l) / (W - P.l - P.r)) * (x1 - x0);
      let best = 0; times.forEach((v, i) => { if (Math.abs(v - x) < Math.abs(times[best] - x)) best = i; });
      show(best);
    };
    node.addEventListener('pointermove', nearest);
    node.addEventListener('pointerdown', nearest);
    node.addEventListener('pointerleave', (e) => { if (e.pointerType === 'mouse') hide(); });
    node.addEventListener('blur', hide);
    node.addEventListener('keydown', (e) => {
      const move = { ArrowLeft: -1, ArrowRight: 1 }[e.key];
      if (move) { e.preventDefault(); show(at < 0 ? times.length - 1 : at + move); } else if (e.key === 'Escape') hide();
    });
  };
  el.chartDraw();
  chartSize.observe(el);
}

// Tables become one card per row on a phone (app.css): every cell gets the name of its column.
function labelTables() {
  // A dot that stands alone says something by its colour only: give it words too.
  main.querySelectorAll('td > .dot:only-child, .row > .dot:first-child').forEach((dot) => {
    const good = dot.classList.contains('ok');
    if (dot.ariaLabel || !(good || dot.classList.contains('bad'))) return;
    dot.setAttribute('role', 'img'); dot.setAttribute('aria-label', dot.title = t(good ? 'state_ok' : 'state_bad'));
  });
  main.querySelectorAll('table').forEach((tb) => {
    const head = tb.rows[0]; if (!head?.querySelector('th')) return;
    const names = [...head.cells].map((c) => c.textContent.trim());
    tb.classList.add('rows'); head.classList.add('head');
    [...head.cells].forEach((c, i) => { if (!names[i]) c.setAttribute('aria-label', t(i ? 'action' : 'state')); });
    [...tb.rows].slice(1).forEach((tr) => [...tr.cells].forEach((td, i) => {
      if (td.colSpan > 1) return;
      if (names[i]) td.dataset.l = names[i];
      const text = td.textContent.trim();
      td.classList.toggle('nil', (text === '–' || (!text && !td.children.length)));
    }));
  });
}
new MutationObserver(labelTables).observe(main, { childList: true, subtree: true });

// draw: also show the first choice now (the promise is for that).
function rangePicker(el, value, onChange, draw = false) {
  const opts = [[1, 'range_1h'], [6, 'range_6h'], [24, 'range_24h'], [168, 'range_7d'], [720, 'range_30d']];
  el.innerHTML = `<span class="seg" role="group">${opts.map(([h, l]) => `<button type="button" data-h="${h}" class="${h === value ? 'on' : ''}" aria-pressed="${h === value}">${esc(t(l))}</button>`).join('')}</span>`;
  // One at a time, and the last choice always wins: a slow answer for 30 days never lands on top of 1 hour.
  let next = null, running = false;
  const run = async (h) => {
    next = h;
    if (running) return;
    running = true;
    try { while (next) { const now = next; next = null; try { await onChange(now); } catch (x) { if (!next) throw x; } } } finally { running = false; }
  };
  el.addEventListener('click', (e) => {
    const h = +e.target.dataset.h; if (!h) return;
    el.querySelectorAll('button').forEach((b) => { const on = +b.dataset.h === h; b.classList.toggle('on', on); b.setAttribute('aria-pressed', on); });
    run(h).catch((x) => { if (el.isConnected) toast(errText(x)); });
  });
  return draw ? run(value) : undefined;
}

// -------------------------------------------------------------- state --
// secret: the password just typed, only while the first steps after a login still need it (never stored).
const state = { secret: '', container: false, user: null, plugins: [], modules: {}, timers: [], authStatus: null, route: 0, version: '' };
// Timers belong to the page that set them; a page left behind (route changed) cannot add new ones.
function every(ms, fn, route = state.route) {
  if (route !== state.route) return;
  state.timers.push({ id: setInterval(() => { if (!document.hidden) fn(); }, ms), fn });
}
function clearTimers() { state.timers.forEach((x) => clearInterval(x.id)); state.timers = []; }
// Back on this tab (or the phone unlocked): fresh numbers at once.
document.addEventListener('visibilitychange', () => { if (!document.hidden) state.timers.forEach((x) => x.fn()); });

function pluginCtx(p) {
  const pt = (k, vars) => { let s = (p.i18n?.[lang] || p.i18n?.en || {})[k] ?? t(k); for (const [a, b] of Object.entries(vars || {})) s = s.replaceAll(`{${a}}`, b); return s; };
  const route = state.route;
  return { api: (path, o) => api(`/api/p/${p.id}${path}`, o), rawApi: api, t: pt, lang, esc, fmt, chart, color, rangePicker, toast, every: (ms, fn) => every(ms, fn, route), confirmTyped, confirmBox, field,
    noOllama: () => `<p class="muted">${esc(t(state.container ? 'no_ollama_docker' : 'no_ollama'))}${state.container ? '' : ` <a href="#/p/catalog">${esc(t('plugins'))}</a>`}</p>`,
    container: state.container, errText: (e) => errText(e, pt), isAdmin: state.user?.role === 'admin', plugin: p };
}

async function loadModule(p) {
  // ?v= keeps a browser from mixing an old plugin module with a new server after an update.
  if (!state.modules[p.id]) {
    try { state.modules[p.id] = (await import(`${p.ui}?v=${encodeURIComponent(state.version)}`)).default; } catch (e) { throw e instanceof TypeError ? new ApiError(0, 'network') : e; }
  }
  return state.modules[p.id];
}

// ------------------------------------------------------- crash reports --
let crashSent = 0;
function reportClientError(message, detail) {
  if (!state.user || crashSent >= 10) return;
  crashSent++;
  api('/api/crash/client', { body: { message: String(message).slice(0, 500), detail: String(detail || '').slice(0, 8000), page: location.hash.split('?')[0].slice(0, 200) }, quiet: true }).catch(() => {});
}
window.addEventListener('error', (e) => reportClientError(e.message || 'error', e.error?.stack || `${e.filename}:${e.lineno}`));
window.addEventListener('unhandledrejection', (e) => {
  const r = e.reason;
  if (r instanceof ApiError) return; // API errors are shown to the user and logged by the server
  reportClientError(r?.message || String(r), r?.stack || '');
});

// ---------------------------------------------------------------- nav --
function renderNav(active) {
  if (!state.user) { nav.hidden = true; return; }
  nav.hidden = false;
  // During the first steps (own password, two-factor authentication) there is nowhere else to go yet.
  const items = setupStep() ? [] : [['#/', t('overview')], ...state.plugins.filter((p) => p.enabled).map((p) => [`#/p/${p.id}`, L(p.name)]), null,
    ...(state.user.role === 'admin' ? [['#/admin', t('admin')]] : []), ['#/account', t('account')], ['#/about', t('about')]];
  nav.classList.remove('open'); nav.setAttribute('aria-label', t('menu'));
  nav.innerHTML = `<div class="top"><div class="brand">${logo()}HomeNeuron<small>${esc(t('tagline'))}</small></div><button id="menu" aria-expanded="false" aria-controls="links">☰ ${esc(t('menu'))}</button></div><div class="links" id="links">${items.map((x) => (x ? `<a href="${x[0]}" ${active === x[0] ? 'class="active" aria-current="page"' : ''}>${esc(x[1])}</a>` : '<div class="sep"></div>')).join('')}<div class="foot"><span>${esc(state.user.username)}</span><span class="spacer"></span><select id="lang" aria-label="${esc(t('language'))}">${LANGS.map((l) => `<option ${l === lang ? 'selected' : ''}>${l}</option>`).join('')}</select><select id="mode" aria-label="${esc(t('mode'))}">${modeOptions()}</select><button id="logout">${esc(t('logout'))}</button></div></div>`;
  $('#menu', nav).onclick = (e) => e.currentTarget.setAttribute('aria-expanded', nav.classList.toggle('open'));
  $('#lang', nav).onchange = async (e) => { await switchLang(e.target.value); route(); };
  $('#mode', nav).onchange = (e) => setMode(e.target.value);
  $('#logout', nav).onclick = () => signOut('/api/auth/logout');
}

// Only signed out when the server says so: without an answer the session still works for whoever sits here next.
async function signOut(path) {
  try { await api(path, { body: {}, quiet: true }); } catch (e) { if (e.status !== 401) { toast(errText(e)); return; } }
  state.user = null; state.secret = ''; clearTimers(); location.hash = '#/login';
  await start(false).catch(() => {});
}

// -------------------------------------------------------------- pages --
// A code from the address (after SSO): only texts that exist, never the words themselves.
const errParam = () => { const k = new URLSearchParams(location.hash.split('?')[1] || '').get('error'); return !k ? '' : t('err.' + k) !== 'err.' + k ? t('err.' + k) : t('err.failed'); };
const logo = () => (state.authStatus?.appearance?.logo ? `<img class="logo" src="${esc(state.authStatus.appearance.logo)}" alt="">` : '');
const modeOptions = () => MODES.map((m) => `<option value="${m}" ${m === mode() ? 'selected' : ''}>${esc(t('mode_' + m))}</option>`).join('');

// Language choice before login (default follows the browser language).
function langSwitch() {
  const card = $('.card.login', main); if (!card) return;
  card.insertAdjacentHTML('beforeend', `<p class="muted lang-switch">${LANGS.map((l) => (l === lang ? `<strong>${l.toUpperCase()}</strong>` : `<a href="#" data-lang="${l}">${l.toUpperCase()}</a>`)).join(' · ')}</p>`);
  card.querySelectorAll('[data-lang]').forEach((a) => (a.onclick = async (e) => { e.preventDefault(); await switchLang(a.dataset.lang); loginPage(); }));
}

// Plain HTTP while the session cookie needs HTTPS: do not ask for a password here, show where to go instead.
function insecurePage(s) {
  const port = location.port || '80';
  const links = [];
  if (/^https:\/\//i.test(s.public_url)) links.push(`<li><a href="${esc(s.public_url)}">${esc(s.public_url)}</a></li>`);
  if (s.tls_port) { const u = `https://${location.hostname}:${s.tls_port}/`; links.push(`<li><a href="${esc(u)}">${esc(u)}</a><br><span class="muted small">${esc(t('insecure_direct'))}</span></li>`); }
  main.innerHTML = `<div class="card login"><h1>${logo()}HomeNeuron</h1><p class="muted tagline">${esc(t('tagline'))}</p><p>${esc(t('insecure_page'))}</p><ul>${links.join('')}</ul><p class="muted small">${esc(t('insecure_tunnel', { p: port }))}</p><pre class="log">ssh -L ${esc(port)}:127.0.0.1:${esc(port)} ${esc(location.hostname)}</pre></div>`;
  langSwitch();
}

const CODE_INPUT = '<input name="c" inputmode="numeric" autocomplete="one-time-code" placeholder="123456" required autofocus>';
const newPasswordFields = (n1, n2, label) => field(label, `<input name="${n1}" type="password" minlength="10" maxlength="256" required autocomplete="new-password">`) + field(t('password_repeat'), `<input name="${n2}" type="password" minlength="10" maxlength="256" required autocomplete="new-password">`);
const currentPassword = () => field(t('current_password'), '<input name="p" type="password" autocomplete="current-password" required>');

// ------------------------------------------- first steps after a login --
// One thing at a time: a password of your own, then two-factor authentication, then the Overview.
function setupStep() {
  const u = state.user;
  if (u?.must_change_pw) return 'password';
  if (u?.role === 'admin' && !u.totp_enabled && !sessionStorage.getItem('lai.mfaLater')) return 'mfa';
  return '';
}

async function setupPage(step) {
  const both = state.user.role === 'admin' && !state.user.totp_enabled;
  main.innerHTML = `<div class="card login">${both ? `<p class="muted small">${esc(t('step_of', { n: step === 'password' ? 1 : 2, m: 2 }))}</p>` : ''}<h1>${esc(t(step === 'password' ? 'step_password' : 'step_mfa'))}</h1><p class="muted">${esc(t(step === 'password' ? 'must_change_pw' : 'step_mfa_text'))}</p><div id="step"></div></div>`;
  const box = $('#step', main);
  if (step === 'mfa') {
    await mfaSetup(box, async () => { location.hash = '#/'; await start(); });
    box.insertAdjacentHTML('afterend', `<p class="muted small"><a href="#/" id="later">${esc(t('step_later'))}</a></p>`);
    $('#later', main).onclick = (e) => { e.preventDefault(); sessionStorage.setItem('lai.mfaLater', '1'); state.secret = ''; location.hash = '#/'; route(); };
    return;
  }
  box.innerHTML = `<form id="pw">${state.secret ? '' : currentPassword()}${newPasswordFields('n', 'n2', t('new_password'))}<p><button class="primary">${esc(t(both ? 'save_next' : 'save'))}</button></p><div class="err" role="alert"></div></form>`;
  $('form', box).onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target; const err = $('.err', box);
    if (f.n.value !== f.n2.value) { err.textContent = t('err.password_mismatch'); return; }
    try {
      await api('/api/auth/password', { body: { current: state.secret || f.p.value, new: f.n.value } });
      state.secret = f.n.value;
      await start();
    } catch (x) { err.textContent = errText(x); }
  };
}

// Set up (or replace) the authenticator: QR code, link and secret, then a code to confirm.
async function mfaSetup(box, done, button) {
  const ask = (message = '') => {
    box.innerHTML = `<form>${currentPassword()}<p><button class="primary">${esc(button || t('mfa_setup'))}</button></p><div class="err" role="alert">${esc(message)}</div></form>`;
    $('form', box).onsubmit = async (e) => { e.preventDefault(); try { await begin(e.target.p.value); } catch (x) { $('.err', box).textContent = errText(x); } };
  };
  const begin = async (password) => {
    const r = await api('/api/auth/totp/begin', { body: { password } });
    const qr = r.qr ? `<div class="qr"><svg viewBox="0 0 ${+r.qr.size} ${+r.qr.size}" shape-rendering="crispEdges" role="img" aria-label="${esc(t('mfa_qr'))}"><path d="${esc(r.qr.d)}"/></svg></div>` : '';
    box.innerHTML = `<p>${esc(t('mfa_scan'))}</p>${qr}<p><a class="btn" href="${esc(r.uri)}">${esc(t('mfa_open_app'))}</a></p><p class="muted small">${esc(t('mfa_by_hand'))}</p><p class="row"><code class="secret">${esc(r.secret)}</code><button type="button" id="cp">${esc(t('copy'))}</button></p><form>${field(t('mfa_code'), CODE_INPUT)}<p><button class="primary">${esc(t('verify'))}</button></p><div class="err" role="alert"></div></form>`;
    $('#cp', box).onclick = () => copyText(r.secret);
    $('form', box).onsubmit = async (e) => {
      e.preventDefault();
      try { await api('/api/auth/totp/confirm', { body: { code: e.target.c.value } }); state.secret = ''; toast(t('mfa_on')); await done(); } catch (x) {
        if (x.detail === 'totp_setup_expired') { ask(errText(x)); return; }
        $('.err', box).textContent = errText(x); e.target.c.select();
      }
    };
  };
  if (!state.secret) { ask(); return; }
  try { await begin(state.secret); } catch (x) { state.secret = ''; ask(errText(x)); }
}

function loginPage() {
  const s = state.authStatus;
  if (s.https_only && !window.isSecureContext) { insecurePage(s); return; }
  if (s.needs_setup) {
    const tok = s.setup_token ? `${field(t('setup_token'), '<input name="tk" required autocomplete="off" class="mono">')}<p class="muted small">${esc(t('setup_token_hint'))}</p>` : '';
    main.innerHTML = `<div class="card login"><h1>${esc(t('setup_title'))}</h1><p class="muted">${esc(t('setup_text'))}</p><form>${tok}${field(t('username'), '<input name="u" required autocomplete="username">')}${newPasswordFields('p', 'p2', t('password'))}<p><button class="primary">${esc(t('create_admin'))}</button></p><div class="err" role="alert"></div></form></div>`;
    langSwitch();
    $('form', main).onsubmit = async (e) => {
      e.preventDefault();
      const f = e.target;
      if (f.p.value !== f.p2.value) { $('.err', main).textContent = t('err.password_mismatch'); return; }
      try { await api('/api/auth/setup', { body: { username: f.u.value, password: f.p.value, token: f.tk ? f.tk.value : '' } }); state.secret = f.p.value; await start(); } catch (err) { $('.err', main).textContent = errText(err); }
    };
    return;
  }
  if (s.mfa_pending) {
    main.innerHTML = `<div class="card login"><h1>${esc(t('mfa_title'))}</h1><form>${field(t('mfa_code'), CODE_INPUT)}<p><button class="primary">${esc(t('verify'))}</button></p><div class="err" role="alert"></div></form><p><button id="other">${esc(t('other_account'))}</button></p></div>`;
    langSwitch();
    $('#other', main).onclick = async () => { try { await api('/api/auth/logout', { body: {}, quiet: true }); await start(); } catch (err) { $('.err', main).textContent = errText(err); } };
    $('form', main).onsubmit = async (e) => { e.preventDefault(); try { await api('/api/auth/mfa', { body: { code: e.target.c.value }, quiet: true }); await start(); } catch (err) { $('.err', main).textContent = errText(err); } };
    return;
  }
  const sso = s.oidc.enabled ? `<p><a class="btn" href="/api/auth/oidc/start">${esc(t('login_with', { name: s.oidc.label }))}</a></p>` : '';
  main.innerHTML = `<div class="card login"><h1>${logo()}HomeNeuron</h1><p class="muted tagline">${esc(t('tagline'))}</p><form>${field(t('username'), '<input name="u" required autocomplete="username" autofocus>')}${field(t('password'), '<input name="p" type="password" required autocomplete="current-password">')}<p><button class="primary">${esc(t('login'))}</button></p><div class="err" role="alert">${esc(errParam())}</div></form>${sso}</div>`;
  langSwitch();
  $('form', main).onsubmit = async (e) => {
    e.preventDefault();
    try { const r = await api('/api/auth/login', { body: { username: e.target.u.value, password: e.target.p.value }, quiet: true }); state.secret = r.mfa_required ? '' : e.target.p.value; await start(); } catch (err) { $('.err', main).textContent = errText(err); }
  };
}

async function overviewPage(route) {
  main.innerHTML = `<h1>${esc(t('overview'))}</h1><div class="grid" id="ov"></div>`;
  const grid = $('#ov', main);
  const shown = state.plugins.filter((x) => x.enabled);
  const mods = shown.map((p) => loadModule(p).catch(() => null)); // all at once, shown in their own order
  for (const [i, p] of shown.entries()) {
    const mod = await mods[i];
    if (route !== state.route) return;
    if (!mod?.overview) continue;
    const card = document.createElement('div');
    card.className = 'card';
    card.innerHTML = `<h2><a href="#/p/${esc(p.id)}">${esc(L(p.name))}</a></h2><div></div>`;
    grid.append(card);
    mod.overview(card.lastElementChild, pluginCtx(p)).catch((e) => (card.lastElementChild.textContent = errText(e)));
  }
  if (!grid.children.length) grid.innerHTML = `<div class="card"><p>${esc(t('overview_empty'))}</p>${state.user.role === 'admin' ? `<p><a href="#/p/catalog">${esc(t('plugins'))}</a></p>` : ''}</div>`;
}

async function pluginPage(id, route) {
  const p = state.plugins.find((x) => x.id === id && x.enabled);
  if (!p) { main.innerHTML = `<p>${esc(t('not_found'))}</p>`; return; }
  main.innerHTML = `<h1>${esc(L(p.name))}</h1><p class="muted">${esc(L(p.description))}</p><div id="pl"></div>`;
  const box = $('#pl', main);
  const mod = await loadModule(p);
  if (route !== state.route) return; // the user went to another page meanwhile
  await mod.render(box, pluginCtx(p));
}

async function accountPage() {
  const u = state.user; const s = state.authStatus;
  main.innerHTML = `<h1>${esc(t('account'))}</h1>
  ${errParam() ? `<p class="card warn" role="alert">${esc(errParam())}</p>` : ''}
  <div class="card"><h2>${esc(t('mfa_title'))}</h2><p>${u.totp_enabled ? `<span class="dot ok"></span>${esc(t('mfa_on'))}` : `<span class="dot warn"></span>${esc(t('mfa_off'))}`}</p><div id="totp"></div></div>
  <div class="card"><h2>${esc(t('password'))}</h2><form id="pw" class="narrow">${field(t('current_password'), '<input name="c" type="password" autocomplete="current-password" required>')}${newPasswordFields('n', 'n2', t('new_password'))}<p><button>${esc(t('save'))}</button></p></form><p><button id="all">${esc(t('logout_all'))}</button></p></div>
  ${s.oidc.enabled ? `<div class="card"><h2>${esc(s.oidc.label)}</h2><p class="muted">${esc(t('oidc_text'))}</p>${u.oidc_linked ? `<p><span class="dot ok"></span>${esc(t('oidc_linked'))} <button id="unlink">${esc(t('unlink'))}</button></p>` : `<details><summary>${esc(t('oidc_link'))}</summary><p class="muted">${esc(t('oidc_link_hint'))}</p><form id="lnk" class="narrow">${currentPassword()}${u.totp_enabled ? field(t('mfa_code'), CODE_INPUT.replace(' autofocus', '')) : ''}<p><button class="primary">${esc(t('oidc_link'))}</button></p></form><div class="err" role="alert"></div></details>`}</div>` : ''}`;
  const box = $('#totp', main);
  if (!u.totp_enabled) mfaSetup(box, () => start());
  else {
    box.innerHTML = `<details><summary>${esc(t('mfa_reset'))}</summary><p class="muted">${esc(t('mfa_reset_hint'))}</p><div></div></details>`;
    mfaSetup(box.querySelector('div'), () => start(), t('mfa_reset'));
  }
  $('#pw', main).onsubmit = async (e) => {
    e.preventDefault();
    const f = e.target;
    if (f.n.value !== f.n2.value) { toast(t('err.password_mismatch')); return; }
    try { const r = await api('/api/auth/password', { body: { current: f.c.value, new: f.n.value } }); toast(t(r.oidc_unlinked ? 'oidc_unlinked_pw' : 'saved')); f.reset(); if (r.oidc_unlinked) await start(); } catch (err) { toast(errText(err)); }
  };
  $('#all', main).onclick = () => signOut('/api/auth/logout-all');
  const lnk = $('#lnk', main);
  if (lnk) lnk.onsubmit = async (e) => { e.preventDefault(); try { const r = await api('/api/auth/oidc/link', { body: { password: e.target.p.value, code: e.target.c ? e.target.c.value : '' } }); location.href = r.url; } catch (err) { $('.err', lnk.parentElement).textContent = errText(err); } };
  const un = $('#unlink', main); if (un) un.onclick = async () => { try { await api('/api/auth/oidc/unlink', { body: {} }); await start(); } catch (err) { toast(errText(err)); } };
}

// ---------------------------------------------------------------- admin --
function adminTabs(active) {
  const tabs = [['#/admin', 'tab_general'], ['#/admin/look', 'tab_look'], ['#/admin/updates', 'tab_updates'], ['#/admin/crash', 'tab_crash']];
  return `<h1>${esc(t('admin'))}</h1><nav class="tabs">${tabs.map(([h, k]) => `<a href="${h}" class="${h === active ? 'on' : ''}">${esc(t(k))}</a>`).join('')}</nav>`
    + (state.user?.totp_enabled ? '' : `<p class="card warn">${esc(t('err.mfa_setup_required'))} <a href="#/account">${esc(t('account'))}</a></p>`);
}

// After a restart: load the page again as soon as the app answers.
function backAgain() {
  const ask = async () => { if ((await fetch('/healthz', { cache: 'no-store' }).catch(() => null))?.ok) location.reload(); else setTimeout(ask, 1000); };
  setTimeout(ask, 2000);
}

async function adminPage(route) {
  main.innerHTML = adminTabs('#/admin') + `<div class="card"><h2>${esc(t('plugins'))}</h2><div id="pls"></div><div id="inst"></div></div><div class="card"><h2>${esc(t('users'))}</h2><div id="users"></div></div><div class="card"><h2>${esc(t('audit'))}</h2><div id="audit"></div></div>`;
  let data;
  try { data = await api('/api/plugins'); } catch (e) { main.insertAdjacentHTML('beforeend', `<p class="err" role="alert">${esc(errText(e))}</p>`); return; }
  if (route !== state.route) return;
  const pls = $('#pls', main);
  for (const p of data.plugins) {
    const div = document.createElement('div');
    div.className = 'card';
    div.innerHTML = `<div class="row"><strong>${esc(L(p.name))}</strong><span class="chip">${esc(p.version)}</span>${p.builtin ? '' : `<span class="chip">${esc(t('external'))}</span>`}<span class="spacer"></span><label class="row"><input type="checkbox" ${p.enabled ? 'checked' : ''}> ${esc(t('enabled'))}</label></div><p class="muted">${esc(L(p.description))}</p><form></form>`;
    $('input[type=checkbox]', div).onchange = async (e) => { try { await api(`/api/plugins/${p.id}/enabled`, { body: { enabled: e.target.checked } }); state.plugins = (await api('/api/plugins')).plugins; renderNav('#/admin'); toast(t('saved')); } catch (err) { toast(errText(err)); e.target.checked = !e.target.checked; } };
    const form = $('form', div);
    if (p.settings_schema.length) {
      form.innerHTML = p.settings_schema.map((f) => {
        const v = p.config[f.key];
        if (f.type === 'bool') return `<label class="row"><input type="checkbox" name="${esc(f.key)}" ${v ? 'checked' : ''}> ${esc(L(f.label))}</label>`;
        if (f.type === 'json' || f.type === 'textarea') return field(L(f.label), `<textarea name="${esc(f.key)}">${esc(f.type === 'json' ? JSON.stringify(v, null, 2) : v)}</textarea>`);
        return field(L(f.label), `<input name="${esc(f.key)}" type="${f.type === 'number' ? 'number' : 'text'}" value="${esc(v)}">`);
      }).join('') + `<p><button>${esc(t('save'))}</button></p>`;
      const read = (f) => { const el = form.elements[f.key]; return f.type === 'bool' ? el.checked : f.type === 'json' ? JSON.parse(el.value || 'null') : f.type === 'number' ? Number(el.value) : el.value; };
      const initial = {};
      for (const f of p.settings_schema) { try { initial[f.key] = JSON.stringify(read(f)); } catch { initial[f.key] = null; } }
      form.onsubmit = async (e) => {
        e.preventDefault();
        // Only the fields that changed: a list kept up to date elsewhere (e.g. services) is not overwritten.
        const body = {};
        try {
          for (const f of p.settings_schema) { const v = read(f); if (JSON.stringify(v) !== initial[f.key]) body[f.key] = v; }
          if (!Object.keys(body).length) { toast(t('saved')); return; }
          await api(`/api/plugins/${p.id}/config`, { body });
          for (const k of Object.keys(body)) initial[k] = JSON.stringify(body[k]);
          toast(t('saved'));
        } catch (err) { toast(err instanceof SyntaxError ? t('err.bad_json') : errText(err)); }
      };
    }
    pls.append(div);
  }
  const inst = $('#inst', main);
  if (data.external_allowed) {
    inst.innerHTML = `<h2>${esc(t('install_plugin'))}</h2><form class="row"><input type="file" name="f" accept=".zip" required><button>${esc(t('install'))}</button></form><p class="muted">${esc(t('install_hint'))}</p><button id="restart">${esc(t('restart'))}</button>`;
    $('form', inst).onsubmit = async (e) => { e.preventDefault(); const zip = e.target.f.files[0]; if (zip.size > 25 * 1024 * 1024) { toast(t('err.zip_too_large')); return; } const fd = new FormData(); fd.append('file', zip); try { const r = await api('/api/plugins/install', { form: fd }); toast(t('installed', { id: r.id })); } catch (err) { toast(errText(err)); } };
    $('#restart', inst).onclick = async () => { try { await api('/api/restart', { body: {} }); toast(t('restarting')); backAgain(); } catch (err) { toast(errText(err)); } };
  } else inst.innerHTML = `<p class="muted">${esc(t('external_off'))}</p>`;

  const ub = $('#users', main);
  const drawUsers = async () => {
    const users = await api('/api/users');
    ub.innerHTML = `<table><tr><th>${esc(t('username'))}</th><th>${esc(t('role'))}</th><th>MFA</th><th>SSO</th><th></th></tr>${users.map((u, i) => `<tr><td>${esc(u.username)}${u.self ? ` <span class="chip">${esc(t('you'))}</span>` : ''}</td><td>${u.self ? esc(t('role_' + u.role)) : `<select data-role="${i}" aria-label="${esc(t('role'))}"><option value="viewer" ${u.role === 'viewer' ? 'selected' : ''}>${esc(t('role_viewer'))}</option><option value="admin" ${u.role === 'admin' ? 'selected' : ''}>${esc(t('role_admin'))}</option></select>`}</td><td>${u.totp_enabled ? '✓' : '–'}</td><td>${u.linked ? '✓' : '–'}</td><td>${u.self ? '' : `<button data-mfa="${i}" ${u.totp_enabled ? '' : 'disabled'}>${esc(t('reset_mfa'))}</button> <button data-pw="${i}">${esc(t('reset_password'))}</button> <button class="danger" data-del="${i}">${esc(t('delete'))}</button>`}</td></tr>`).join('')}</table>
    <form class="row end">${field(t('username'), '<input name="u" required autocomplete="off">')}${field(t('password'), '<input name="p" type="password" minlength="10" required autocomplete="new-password">')}${field(t('role'), `<select name="r"><option value="viewer">${esc(t('role_viewer'))}</option><option value="admin">${esc(t('role_admin'))}</option></select>`)}<button>${esc(t('add'))}</button></form>`;
    const act = async (fn) => { try { if ((await fn()) !== false) drawUsers(); } catch (err) { toast(errText(err)); drawUsers(); } };
    ub.querySelectorAll('[data-del]').forEach((b) => (b.onclick = () => act(async () => { const u = users[+b.dataset.del]; if (!(await confirmTyped(t('delete_user_confirm'), u.username))) return false; await api(`/api/users/${u.id}`, { method: 'DELETE' }); })));
    ub.querySelectorAll('[data-mfa]').forEach((b) => (b.onclick = () => act(async () => { const u = users[+b.dataset.mfa]; if (!(await confirmTyped(t('reset_mfa_confirm'), u.username))) return false; await api(`/api/users/${u.id}/reset-mfa`, { body: {} }); toast(t('saved')); })));
    ub.querySelectorAll('[data-pw]').forEach((b) => (b.onclick = () => act(async () => { const u = users[+b.dataset.pw]; const pw = await askPassword(t('reset_password_prompt', { name: u.username })); if (!pw) return false; await api(`/api/users/${u.id}/password`, { body: { password: pw } }); toast(t('saved')); })));
    ub.querySelectorAll('[data-role]').forEach((sel) => (sel.onchange = () => act(async () => { const u = users[+sel.dataset.role]; await api(`/api/users/${u.id}/role`, { body: { role: sel.value } }); toast(t('saved')); })));
    $('form', ub).onsubmit = async (e) => { e.preventDefault(); try { await api('/api/users', { body: { username: e.target.u.value, password: e.target.p.value, role: e.target.r.value } }); drawUsers(); } catch (err) { toast(errText(err)); } };
  };
  drawUsers().catch((e) => (ub.textContent = errText(e)));
  const rows = await api('/api/audit?limit=100').catch(() => []);
  if (route !== state.route) return;
  $('#audit', main).innerHTML = `<table><tr><th>${esc(t('when'))}</th><th>${esc(t('who'))}</th><th>${esc(t('action'))}</th><th></th></tr>${rows.map((r) => `<tr><td>${esc(fmt.time(r.ts))}</td><td>${esc(r.username || '')}</td><td title="${esc(r.action)}">${esc(auditText(r.action))}</td><td class="mono">${auditDetail(r)}</td></tr>`).join('')}</table>`;
}

function auditText(action) {
  const k = 'audit.' + action;
  return t(k) !== k ? t(k) : action;
}

function auditDetail(r) {
  let d = null;
  try { d = r.detail ? JSON.parse(r.detail) : null; } catch { return esc(r.detail || ''); }
  if (r.action === 'services_tidy' && Array.isArray(d?.changes)) {
    // Newer versions store codes (translated here); older entries are plain English sentences.
    return d.changes.map((c) => esc(typeof c === 'string' ? c : t('tidy.' + c.c, { name: c.n ?? '', x: c.x ?? '' }))).join('<br>');
  }
  return esc(r.detail || '');
}

// Release notes as written in CHANGELOG.md: headings, bullets, `code` and **bold**; everything escaped first.
function renderNotes(md) {
  const inline = (x) => esc(x).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  let html = ''; let list = false;
  for (const raw of String(md || '').split('\n')) {
    const line = raw.trimEnd();
    const li = line.match(/^\s*[-*] (.*)$/);
    if (li) { if (!list) { html += '<ul>'; list = true; } html += `<li>${inline(li[1])}</li>`; continue; }
    if (list) { html += '</ul>'; list = false; }
    const h = line.match(/^(#{1,4}) (.*)$/);
    if (h) html += `<h4>${inline(h[2])}</h4>`;
    else if (line.trim()) html += `<p>${inline(line)}</p>`;
  }
  return html + (list ? '</ul>' : '');
}

function sponsorCard(u) {
  if (!u.sponsor_url && !u.bmc_url) return '';
  return `<div class="card"><h2>${esc(t('sponsor_title'))}</h2><p class="muted">${esc(t('sponsor_text'))}</p><p class="row">${u.sponsor_url ? `<a class="btn" href="${esc(u.sponsor_url)}" target="_blank" rel="noopener">💖 ${esc(t('sponsor_github'))}</a>` : ''}${u.bmc_url ? `<a class="btn" href="${esc(u.bmc_url)}" target="_blank" rel="noopener">☕ ${esc(t('bmc'))}</a>` : ''}</p></div>`;
}

const DOCKER_UPDATE = () => `<pre class="log">docker compose pull &amp;&amp; docker compose up -d</pre><p class="muted small">${esc(t('docker_run_hint'))}</p>`;

// Only "up to date" when the newest version is known; a check that failed says so.
function versionState(u) {
  const failed = u.check_failed ? `<p><span class="dot warn"></span>${esc(t('check_failed'))}</p>` : '';
  if (!u.latest) return failed || `<p class="muted">${esc(t('no_release_info'))}</p>`;
  return `<p><span class="dot ok"></span>${esc(t('up_to_date'))}</p>${failed}`;
}

function clusterforgeCard(u) {
  if (u.managed_by !== 'clusterforge') return '';
  const v = u.latest || 'v1.2.3';
  return `<div class="card warn"><h2>${esc(t('cf_title'))}</h2><p>${esc(t('cf_warning'))}</p><ol>${['cf_step1', 'cf_step2', 'cf_step3', 'cf_step4'].map((k) => `<li>${esc(t(k, { v }))}</li>`).join('')}</ol><p class="muted">${esc(t('cf_lock'))}</p></div>`;
}

// Accent colour, background and logo. Every change shows at once; the colour and the switches are kept with Save.
const SWATCHES = ['#1f6feb', '#0598bc', '#1a7f37', '#bf8700', '#e36209', '#cf222e', '#d63384', '#8250df'];
function lookPage() {
  const saved = state.authStatus.appearance;
  const picture = (kind) => `<div class="card" id="${kind}"><h2>${esc(t('look_' + kind))}</h2><p class="muted">${esc(t(`look_${kind}_text`))}</p>${saved[kind] ? `<img class="preview" src="${esc(saved[kind])}" alt="${esc(t('look_' + kind))}">` : ''}
    ${field(t('look_choose'), '<input type="file" accept="image/png,image/jpeg,image/webp">')}
    ${saved[kind] ? `<p><button type="button" class="danger" data-rm="${kind}">${esc(t('look_remove'))}</button></p>` : ''}
    ${kind === 'background' && saved.background ? `<label class="row"><input type="checkbox" name="on" ${saved.background_on ? 'checked' : ''}> ${esc(t('look_background_on'))}</label>${field(t('look_strength'), `<input type="range" name="s" min="10" max="100" step="5" value="${+saved.background_strength}">`)}<p><button type="button" class="primary" data-save>${esc(t('save'))}</button></p>` : ''}</div>`;
  main.innerHTML = adminTabs('#/admin/look') + `<div class="card"><h2>${esc(t('look_accent'))}</h2><p class="muted">${esc(t('look_text'))}</p>
    <div class="row" id="sw">${SWATCHES.map((s) => `<button type="button" class="swatch" data-c="${s}" aria-label="${s}"></button>`).join('')}</div>
    <div class="row end">${field(t('look_own'), '<input type="color" name="c">')}${field(t('look_code'), '<input name="h" class="mono" size="9" maxlength="7" placeholder="#1f6feb" autocomplete="off">')}</div>
    <p class="row"><button type="button" class="primary" data-save>${esc(t('save'))}</button><button type="button" id="std">${esc(t('look_standard'))}</button></p></div>${picture('background')}${picture('logo')}`;
  const pick = $('[name=c]', main), code = $('[name=h]', main), on = $('[name=on]', main), strength = $('[name=s]', main);
  const draft = { ...saved };
  const show = () => {
    pick.value = draft.accent || SWATCHES[0]; if (document.activeElement !== code) code.value = draft.accent;
    main.querySelectorAll('.swatch').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.c === draft.accent)));
    applyLook(draft);
  };
  const done = (look, text = t('saved')) => { state.authStatus.appearance = look; if (location.hash === '#/admin/look') route(); applyLook(look); toast(text); };
  main.querySelectorAll('.swatch').forEach((b) => { b.style.background = b.dataset.c; b.onclick = () => { draft.accent = b.dataset.c; code.value = draft.accent; show(); }; });
  pick.oninput = () => { draft.accent = pick.value; show(); };
  code.oninput = () => { const v = code.value.trim().toLowerCase(); if (/^#?[0-9a-f]{6}$/.test(v) || !v) { draft.accent = v && `#${v.replace('#', '')}`; show(); } };
  $('#std', main).onclick = () => { draft.accent = ''; code.value = ''; show(); };
  if (on) on.onchange = () => { draft.background_on = on.checked; show(); };
  if (strength) strength.oninput = () => { draft.background_strength = +strength.value; show(); };
  main.querySelectorAll('[data-save]').forEach((b) => (b.onclick = async () => {
    try { done(await api('/api/appearance', { method: 'PUT', body: { accent: draft.accent, background_on: draft.background_on, background_strength: draft.background_strength } })); } catch (e) { toast(errText(e)); }
  }));
  for (const kind of ['background', 'logo']) {
    $(`#${kind} input[type=file]`, main).onchange = async (e) => {
      const file = e.target.files[0]; if (!file) return;
      try {
        const small = await shrink(file, kind === 'logo' ? 256 : 2560, kind === 'logo' ? 'image/png' : 'image/jpeg').catch(() => { throw new ApiError(400, 'bad_image'); });
        const form = new FormData(); form.append('file', small, kind);
        done(await api(`/api/appearance/${kind}`, { form }));
      } catch (x) { toast(errText(x)); e.target.value = ''; }
    };
  }
  main.querySelectorAll('[data-rm]').forEach((b) => (b.onclick = async () => { try { done(await api(`/api/appearance/${b.dataset.rm}`, { method: 'DELETE' })); } catch (e) { toast(errText(e)); } }));
  show();
}

async function updatesPage(route) {
  main.innerHTML = adminTabs('#/admin/updates') + '<div id="upd"><p class="muted">…</p></div>';
  const box = $('#upd', main);
  const draw = async (refresh) => {
    const u = await api(`/api/updates${refresh ? '?refresh=1' : ''}`);
    if (route !== state.route) return u;
    const st = u.status || {};
    const running = u.pending || st.state === 'running';
    let action = '';
    if (u.blocked === 'managed_by_clusterforge') action = `<p><span class="dot warn"></span>${esc(t('cf_managed'))}</p>`;
    else if (u.blocked === 'managed_by_docker') action = `<p><span class="dot warn"></span>${esc(t('docker_managed'))}</p>${DOCKER_UPDATE()}`;
    else if (u.blocked === 'no_update_repo') action = `<p class="muted">${esc(t('no_update_repo'))}</p>`;
    else if (running) action = `<p><span class="dot warn"></span>${esc(t('update_running'))}</p>`;
    else if (u.update_available) action = `<p><span class="dot warn"></span>${esc(t('update_available', { v: u.latest }))}</p><p><button class="primary" id="go">${esc(t('update_start', { v: u.latest }))}</button></p>`;
    else action = versionState(u);
    const notes = u.newer.length
      ? `<h2>${esc(t('changelog'))}</h2>${u.newer.map((r) => `<details ${r === u.newer[0] ? 'open' : ''}><summary><strong>${esc(r.name)}</strong> <span class="muted">${esc(fmt.time(r.published_at))}</span></summary><div class="notes">${renderNotes(r.notes)}</div>${r.url ? `<p><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(t('release_link'))}</a></p>` : ''}</details>`).join('')}`
      : u.current_release ? `<details><summary>${esc(t('changelog_current'))}</summary><div class="notes">${renderNotes(u.current_release.notes)}</div></details>` : '';
    box.innerHTML = `<div class="card"><h2>${esc(t('updates_title'))}</h2><div class="stats"><div class="stat"><div class="v">${esc(u.version)}</div><div class="l">${esc(t('current_version'))}</div></div><div class="stat"><div class="v">${esc(u.latest || '–')}</div><div class="l">${esc(t('new_version'))}</div></div><div class="stat"><div class="v small">${esc(u.checked_at ? fmt.time(u.checked_at) : '–')}</div><div class="l">${esc(t('checked_at'))}</div></div></div>${action}<p><button id="chk">${esc(t('check_now'))}</button></p>${notes}</div>
      <div class="card"><div class="row"><h2>${esc(t('update_log'))}</h2><span class="spacer"></span><span id="lst" class="muted"></span></div><pre class="log" id="log"></pre></div>
      ${clusterforgeCard(u)}${sponsorCard(u)}`;
    $('#chk', box).onclick = () => draw(true).catch((e) => toast(errText(e)));
    const go = $('#go', box);
    if (go) go.onclick = async () => {
      if (!(await confirmBox(t('update_confirm', { v: u.latest }), t('update_start', { v: u.latest })))) return;
      try { await api('/api/updates/start', { body: { confirm: true } }); toast(t('update_running')); await draw(false); } catch (e) { toast(errText(e)); }
    };
    return u;
  };
  await draw(false);
  // Live log: poll new bytes; during the restart the server is briefly gone, polling simply continues.
  let offset = 0; let lastState = ''; let asking = false;
  const tail = async () => {
    if (asking) return; // a slow answer: asking again would show the same lines twice
    asking = true;
    try { await readLog(); } finally { asking = false; }
  };
  const readLog = async () => {
    const logEl = $('#log', box); if (!logEl) return;
    let r;
    try { r = await api(`/api/updates/log?offset=${offset}`, { quiet: true }); } catch (e) {
      // Only no answer at all (or a proxy that finds nobody home) means that the app restarts.
      $('#lst', box).textContent = isAway(e) ? t('restarting') : errText(e);
      return;
    }
    if (r.offset < offset || logEl.dataset.note) { logEl.textContent = ''; delete logEl.dataset.note; }
    if (r.text) { logEl.textContent += r.text; logEl.scrollTop = logEl.scrollHeight; }
    offset = r.offset;
    const stt = r.status?.state || (r.pending ? 'pending' : '');
    $('#lst', box).textContent = stt === 'running' || stt === 'pending' ? t('update_running') : stt === 'done' ? t('update_done') : stt === 'failed' ? t(r.status.message === 'interrupted' ? 'update_interrupted' : 'update_failed') : '';
    if (!logEl.textContent) { logEl.textContent = r.pending ? t('log_waiting') : t('log_empty'); logEl.dataset.note = '1'; }
    if (lastState && lastState !== stt && (stt === 'done' || stt === 'failed')) {
      await draw(false).catch(() => {});
      offset = 0;
      if (stt === 'done') {
        box.insertAdjacentHTML('afterbegin', `<p class="card ok">${esc(t('update_done'))} <button id="rl">${esc(t('reload'))}</button></p>`);
        $('#rl', box).onclick = () => location.reload();
      }
    }
    lastState = stt;
  };
  if (state.user?.role === 'admin') { await tail(); every(2000, tail, route); }
}

async function crashPage(route) {
  main.innerHTML = adminTabs('#/admin/crash') + '<div id="cr"><p class="muted">…</p></div>';
  const box = $('#cr', main);
  const draw = async () => {
    const d = await api('/api/crash');
    if (route !== state.route) return;
    const env = d.environment;
    const newIssue = d.issue_repo ? `https://github.com/${d.issue_repo}/issues/new?labels=bug&body=${encodeURIComponent(`**What happened**\n\n\n**Environment**\n\nHomeNeuron ${env.version} · Python ${env.python} · ${env.platform} (${env.machine})`)}` : '';
    box.innerHTML = `<div class="card"><h2>${esc(t('crash_title'))}</h2><p class="muted">${esc(t('crash_text'))}</p>
      <form class="row" id="cs"><label class="row"><input type="checkbox" name="e" ${d.settings.enabled ? 'checked' : ''}> ${esc(t('crash_enable'))}</label><label class="row"><input type="checkbox" name="c" ${d.settings.client_errors ? 'checked' : ''}> ${esc(t('crash_client'))}</label><button>${esc(t('save'))}</button></form>
      <p class="row"><button data-dl="json">${esc(t('crash_export_json'))}</button><button data-dl="txt">${esc(t('crash_export_txt'))}</button><button class="danger" id="clr" ${d.crashes.length ? '' : 'disabled'}>${esc(t('crash_clear'))}</button><span class="spacer"></span>${newIssue ? `<a class="btn" href="${esc(newIssue)}" target="_blank" rel="noopener">🐞 ${esc(t('crash_report_new'))}</a>` : ''}</p>
      <p class="muted small">${esc(t('environment'))}: HomeNeuron ${esc(env.version)} · Python ${esc(env.python)} · ${esc(env.platform)} (${esc(env.machine)})</p></div>
      <div class="card">${d.crashes.length ? `<p class="muted small">${esc(t('crash_report_hint'))}</p><table><tr><th>${esc(t('crash_last'))}</th><th>${esc(t('crash_source'))}</th><th>${esc(t('crash_details'))}</th><th class="num">${esc(t('crash_count'))}</th><th></th></tr>${d.crashes.map((c) => `<tr><td>${esc(fmt.time(c.last_ts))}<div class="muted small">v${esc(c.version)}</div></td><td class="mono">${esc(c.source)}</td><td><details><summary>${esc(c.message)}</summary><pre class="log">${esc(c.detail || '')}</pre></details></td><td class="num">${c.count}</td><td>${c.issue_url ? `<a class="btn" href="${esc(c.issue_url)}" target="_blank" rel="noopener">${esc(t('crash_report'))}</a>` : ''}</td></tr>`).join('')}</table>` : `<p class="muted">${esc(t('crash_none'))}</p>`}</div>`;
    box.querySelectorAll('[data-dl]').forEach((b) => (b.onclick = () => download(`/api/crash/export?fmt=${b.dataset.dl}`).catch((err) => toast(errText(err)))));
    $('#cs', box).onsubmit = async (e) => { e.preventDefault(); try { await api('/api/crash/settings', { body: { enabled: e.target.e.checked, client_errors: e.target.c.checked } }); toast(t('saved')); } catch (err) { toast(errText(err)); } };
    $('#clr', box).onclick = async () => { const word = t('crash_clear').split(' ').pop().toLowerCase(); if (!(await confirmTyped(t('crash_clear_confirm'), word))) return; try { await api('/api/crash', { method: 'DELETE' }); draw(); } catch (err) { toast(errText(err)); } };
  };
  await draw();
}

async function aboutPage(route) {
  const a = await api('/api/about');
  if (route !== state.route) return;
  const admin = state.user.role === 'admin';
  let upd;
  if (a.managed_by === 'clusterforge') upd = `<p><span class="dot warn"></span>${esc(t('cf_managed'))}</p>`;
  else if (a.managed_by === 'docker') upd = `<p><span class="dot warn"></span>${esc(t('docker_managed'))}</p>${DOCKER_UPDATE()}`;
  else if (!a.update_repo) upd = `<p class="muted">${esc(t('no_update_repo'))}</p>`;
  else if (a.update_pending) upd = `<p>${esc(t('update_pending'))}</p>`;
  else if (a.update_available) upd = `<p><span class="dot warn"></span>${esc(t('update_available', { v: a.latest }))}</p>`;
  else upd = versionState(a);
  if (a.sandbox_relaxed) upd += `<p><span class="dot warn"></span>${esc(t('sandbox_relaxed'))}</p>`;
  if (admin) upd += `<p><a class="btn" href="#/admin/updates">${esc(t('tab_updates'))} →</a></p>`;
  main.innerHTML = `<h1>${esc(t('about'))}</h1><div class="card"><div class="stats"><div class="stat"><div class="v">${esc(a.version)}</div><div class="l">${esc(t('version'))}</div></div><div class="stat"><div class="v">${esc(a.latest || '–')}</div><div class="l">${esc(t('latest'))}</div></div><div class="stat"><div class="v">${esc(fmt.dur(a.uptime_s))}</div><div class="l">${esc(t('uptime'))}</div></div></div>${upd}</div>
  <div class="card"><p>${esc(t('about_text'))}</p><p class="muted">${esc(t('license'))}</p></div>${sponsorCard(a)}`;
}

// -------------------------------------------------------------- router --
async function route() {
  clearTimers(); closeDialogs();
  if (state.authStatus) applyLook(state.authStatus.appearance); // also drops a look that was tried but not saved
  const r = ++state.route;
  const h = location.hash.split('?')[0] || '#/';
  if (!state.authStatus) return; // still loading: start() draws the page
  if (!state.user) { document.title = 'HomeNeuron'; renderNav(); loginPage(); return; }
  const pages = ['#/admin', '#/admin/look', '#/admin/updates', '#/admin/crash', '#/account', '#/about'];
  const active = h.startsWith('#/p/') || pages.includes(h) ? (h.startsWith('#/admin') ? '#/admin' : h) : '#/';
  renderNav(active);
  try {
    if (setupStep()) { await setupPage(setupStep()); return; }
    if (h.startsWith('#/admin') && state.user.role !== 'admin') { location.replace('#/'); return; } // no link to it, but the address can be typed
    if (h.startsWith('#/p/')) await pluginPage(h.slice(4), r);
    else if (h === '#/admin') await adminPage(r);
    else if (h === '#/admin/look') lookPage();
    else if (h === '#/admin/updates') await updatesPage(r);
    else if (h === '#/admin/crash') await crashPage(r);
    else if (h === '#/account') await accountPage(r);
    else if (h === '#/about') await aboutPage(r);
    else await overviewPage(r);
  } catch (e) {
    if (r !== state.route) return;
    if (e instanceof ApiError && e.detail === 'mfa_setup_required') { $('#cr', main)?.remove(); if (!$('.card.warn', main)) main.insertAdjacentHTML('afterbegin', `<p class="card">${esc(t('err.mfa_setup_required'))} <a href="#/account">${esc(t('account'))}</a></p>`); return; }
    main.insertAdjacentHTML('beforeend', `<p class="err" role="alert">${esc(errText(e))}</p>${e instanceof ApiError && isAway(e) ? `<p><button id="again">${esc(t('try_again'))}</button></p>` : ''}`);
    if ($('#again', main)) $('#again', main).onclick = () => route();
  } finally {
    if (r === state.route) { const h1 = $('h1', main)?.textContent.trim(); document.title = h1 && h1 !== 'HomeNeuron' ? `${h1} · HomeNeuron` : 'HomeNeuron'; }
  }
}
// No answer, or a proxy that finds nobody home: worth trying again.
const isAway = (e) => [0, 502, 503, 504].includes(e.status);

async function start(navigate = true) {
  // After a login the page is a fresh start: the first step or the Overview.
  state.authStatus = await api('/api/auth/status', { quiet: true });
  state.user = state.authStatus.user;
  state.version = state.authStatus.version || '';
  applyLook(state.authStatus.appearance);
  if (!setupStep()) state.secret = '';
  if (state.user?.must_change_pw) {
    state.plugins = [];
  } else if (state.user) {
    const p = await api('/api/plugins');
    state.plugins = p.plugins; state.container = !!p.container;
    if (navigate && location.hash.startsWith('#/login')) location.hash = '#/';
  }
  await route();
}

window.addEventListener('hashchange', () => {
  if (!state.authStatus) return;
  route();
  // A new page starts at its top, for the eyes and for the keyboard (the menu itself was drawn again).
  if (state.user && !main.contains(document.activeElement)) { scrollTo(0, 0); main.focus({ preventScroll: true }); }
});

// Nothing to show without the first answers. Say so, and try again by itself: often the app only restarts.
const BOOT = { en: ['No connection to the server. Trying again…', 'Try again'], nl: ['Geen verbinding met de server. Nieuwe poging…', 'Opnieuw proberen'] };
async function boot() {
  try {
    await loadLang();
    await keyFromAddress();
    await start();
  } catch (e) {
    const away = !(e instanceof ApiError) || isAway(e);
    const [text, again] = BOOT[lang];
    main.innerHTML = `<div class="card login"><h1>HomeNeuron</h1><p role="alert">${esc(away ? text : errText(e))}</p><p><button class="primary">${esc(again)}</button></p></div>`;
    const timer = away ? setTimeout(boot, 5000) : 0;
    $('button', main).onclick = () => { clearTimeout(timer); boot(); };
  }
}
boot();
