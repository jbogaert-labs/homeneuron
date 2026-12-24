// Browser smoke test: setup, MFA, every page, unload dialog. Fails on any JS error.
const { chromium } = require('playwright');
const { execFileSync } = require('child_process');
const BASE = process.env.LAI_URL || 'http://127.0.0.1:8095';
const PY = process.env.PYTHON || 'python3';
const SHOTS = process.env.SHOTS || '';
const totp = (s) => execFileSync(PY, ['-c', 'import sys;from lokaleai.security import totp_now;print(totp_now(sys.argv[1]))', s]).toString().trim();

(async () => {
  const b = await chromium.launch();
  const p = await b.newPage({ viewport: { width: 1360, height: 900 }, locale: process.env.UI_LANG || 'nl-BE' });
  const errs = [];
  p.on('pageerror', (e) => errs.push(e.message));
  let refusing = false; // the test itself answers 403 for a moment; 502: played below
  p.on('console', (m) => m.type() === 'error' && !(refusing ? /status of (502|403)/ : /status of 502/).test(m.text()) && errs.push(m.text()));
  await p.goto(BASE + '/');
  await p.fill('input[name=u]', 'admin');
  await p.fill('input[name=p]', 'een-lang-wachtwoord');
  await p.click('button.primary');
  // The installer's password must be replaced first, then two-factor authentication: one screen each.
  await p.waitForSelector('#pw');
  if (await p.$('#pw input[name=p]')) errs.push('asks for the password that was just typed');
  if (await p.$('#nav a')) errs.push('menu shown before the first steps are done');
  await p.fill('#pw input[name=n]', 'een-nieuw-wachtwoord');
  await p.fill('#pw input[name=n2]', 'een-nieuw-wachtwoord');
  await p.click('#pw button');
  await p.waitForSelector('.qr path');
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/first-mfa.png`, fullPage: true });
  const secret = (await p.textContent('code.secret')).trim();
  await p.fill('#step input[name=c]', totp(secret));
  await p.click('#step button.primary');
  await p.waitForSelector('#ov .card');
  await p.evaluate(async (ollama) => {
    const h = { 'X-LAI': '1', 'X-LAI-Page': localStorage.getItem('lai.page'), 'Content-Type': 'application/json' };
    const post = (u, b) => fetch(u, { method: 'POST', headers: h, body: JSON.stringify(b) });
    await post('/api/plugins/gpu/config', { slots: [{ name: 'Reports', start: 0, end: 15 }, { name: 'Upscaling', start: 20, end: 35 }, { name: 'Pentest', start: 45, end: 60 }] });
    await post('/api/plugins/services/config', { services: [{ name: 'Ollama', url: ollama + '/api/version' }, { name: 'Upscaler', url: 'http://127.0.0.1:9/' }] });
    await post('/api/p/ollama/load', { model: 'qwen3:8b' });
  }, process.env.OLLAMA || 'http://127.0.0.1:11999');
  const pages = [['overview', '#/'], ['ollama', '#/p/ollama'], ['models', '#/p/models'], ['gpu', '#/p/gpu'], ['usage', '#/p/usage'], ['services', '#/p/services'], ['catalog', '#/p/catalog'], ['admin', '#/admin'], ['look', '#/admin/look'], ['updates', '#/admin/updates'], ['crash', '#/admin/crash'], ['account', '#/account'], ['about', '#/about']];
  for (const [name, hash] of pages) {
    await p.goto(BASE + '/' + hash);
    await p.waitForTimeout(1000);
    const text = await p.textContent('#main');
    if (!text || text.trim().length < 10) errs.push(`empty page ${name}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
  }
  // The same pages on a phone: nothing wider than the screen, no small targets, and a menu that opens.
  await p.setViewportSize({ width: 390, height: 844 });
  for (const [name, hash] of pages) {
    await p.goto(BASE + '/' + hash);
    await p.waitForTimeout(700);
    const bad = await p.evaluate(() => {
      const out = [];
      if (document.documentElement.scrollWidth > innerWidth) out.push(`page is ${document.documentElement.scrollWidth} px wide`);
      const seen = (e) => e.offsetParent && e.getBoundingClientRect().width;
      document.querySelectorAll('input:not([type=checkbox]), select, textarea').forEach((e) => { if (seen(e) && parseFloat(getComputedStyle(e).fontSize) < 16) out.push(`small field ${e.name}`); });
      document.querySelectorAll('button').forEach((e) => { if (seen(e) && e.getBoundingClientRect().height < 40) out.push(`small button ${e.textContent}`); });
      document.querySelectorAll('input, select, textarea').forEach((e) => { if (seen(e) && !e.labels?.length && !e.ariaLabel) out.push(`no label ${e.name || e.outerHTML.slice(0, 60)}`); });
      document.querySelectorAll('.card').forEach((e) => { if (e.scrollWidth > e.clientWidth + 1) out.push(`card scrolls sideways: ${e.textContent.trim().slice(0, 30)}`); });
      return out;
    });
    bad.forEach((x) => errs.push(`phone, ${name}: ${x}`));
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/phone-${name}.png`, fullPage: true });
  }
  await p.click('#menu');
  if (!(await p.isVisible('#nav a'))) errs.push('menu does not open on a phone');
  await p.setViewportSize({ width: 1360, height: 900 });
  await p.goto(BASE + '/#/p/ollama');
  await p.waitForSelector('[data-unload]');
  const target = await p.getAttribute('[data-unload]', 'data-unload');
  await p.click('[data-unload]');
  await p.waitForSelector('dialog[open]');
  const btn = p.locator('dialog [data-x=yes]');
  if (!(await btn.isDisabled())) errs.push('confirm enabled before typing');
  await p.fill('dialog input', target);
  await btn.click();
  await p.waitForTimeout(800);
  const left = await p.$$eval('[data-unload]', (bs) => bs.map((b) => b.dataset.unload));
  if (left.includes(target)) errs.push('model still listed after unload');

  // Own look: a colour, a background and a logo, also in the dark; and back to the standard look.
  const css = (k) => p.evaluate((x) => getComputedStyle(document.documentElement).getPropertyValue(x).trim(), k);
  const picture = await p.screenshot({ type: 'png' });
  await p.goto(BASE + '/#/admin/look');
  await p.fill('[name=h]', '#ffd400');
  if ((await css('--on-accent')) !== '#111111') errs.push('white text on a light accent colour');
  await p.click('[data-save]');
  await p.waitForSelector('#toast:not([hidden])');
  for (const kind of ['background', 'logo']) {
    await p.setInputFiles(`#${kind} input[type=file]`, { name: 'x.png', mimeType: 'image/png', buffer: picture });
    await p.waitForSelector(`#${kind} .preview`);
  }
  await p.selectOption('#mode', 'dark');
  await p.reload();
  await p.waitForSelector('#background .preview');
  if ((await css('--accent')) !== '#ffd400' || (await css('--bg')) !== '#0f1216') errs.push('look not kept after a reload');
  if (!(await p.$('.brand .logo')) || !(await p.evaluate(() => document.documentElement.classList.contains('pictured')))) errs.push('no logo or background');
  if (SHOTS) {
    await p.screenshot({ path: `${SHOTS}/look-dark.png` });
    await p.selectOption('#mode', 'light');
    await p.goto(BASE + '/#/p/catalog'); await p.waitForTimeout(800);
    await p.screenshot({ path: `${SHOTS}/look-light.png` });
    await p.setViewportSize({ width: 390, height: 844 }); await p.goto(BASE + '/#/admin/look'); await p.waitForTimeout(500);
    await p.screenshot({ path: `${SHOTS}/look-phone.png` });
    await p.setViewportSize({ width: 1360, height: 900 });
  }
  await p.uncheck('[name=on]');
  await p.click('#background [data-save]');
  await p.waitForFunction(() => !document.documentElement.classList.contains('pictured'));
  await p.selectOption('#mode', 'auto');
  await p.click('#std'); await p.click('[data-save]');
  await p.click('[data-rm=logo]');
  await p.waitForFunction(() => !document.querySelector('.brand .logo') && !document.documentElement.style.getPropertyValue('--accent'));
  // Edit form of a service: Cancel closes it. The download button works again after a download was started.
  await p.goto(BASE + '/#/p/services');
  await p.click('button[data-e]');
  await p.click('form [data-x]');
  if (await p.$('#s form')) errs.push('cancel does not close the edit form');
  await p.goto(BASE + '/#/p/models');
  await p.fill('#pull input', 'smoke:1b');
  await p.click('#pull .primary');
  await p.waitForTimeout(1500);
  if (await p.isDisabled('#pull .primary')) errs.push('download button stays off');
  // The crash log is saved as a file.
  await p.goto(BASE + '/#/admin/crash');
  const [file] = await Promise.all([p.waitForEvent('download'), p.click('[data-dl=txt]')]);
  if (!file.suggestedFilename().endsWith('.txt')) errs.push('crash log not saved as a file');
  // The Load list has names, "always" is a word, also when the model library is off.
  const enabled = (on) => p.evaluate((x) => fetch('/api/plugins/models/enabled', { method: 'POST', headers: { 'X-LAI': '1', 'X-LAI-Page': localStorage.getItem('lai.page'), 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: x }) }), on);
  await enabled(false);
  await p.goto(BASE + '/#/p/ollama');
  await p.waitForSelector('#load select[name=m]');
  if (!(await p.$$('#load select[name=m] option')).length) errs.push('empty Load list');
  if ((await p.textContent('#load')).includes('-1')) errs.push('-1 shown as a choice');
  await enabled(true);
  // Address changed while the first answer is on its way: no script error.
  await p.route('**/api/auth/status', async (r) => { await new Promise((ok) => setTimeout(ok, 600)); await r.continue(); });
  await p.goto(BASE + '/?again');
  await p.evaluate(() => { location.hash = '#/about'; });
  await p.waitForSelector('#main .stats');
  await p.unroute('**/api/auth/status');
  // A slow answer does not land on the page that was opened after it, and the title follows the page.
  const later = (ms, answer) => async (r) => { await new Promise((ok) => setTimeout(ok, ms)); await (answer ? r.fulfill({ json: answer }) : r.continue()).catch(() => {}); };
  const go = (hash) => p.evaluate((h) => { location.hash = h; }, hash);
  await p.route('**/api/about', later(700));
  await go('#/account'); await p.waitForSelector('#pw');
  await go('#/about'); await p.waitForTimeout(100); await go('#/account'); await p.waitForTimeout(1100);
  if (!(await p.$('#pw')) || !(await p.title()).startsWith('Account')) errs.push('a slow page replaced the next one');
  await p.unroute('**/api/about');
  // The last chosen period wins, and a period that fails says so.
  await go('#/p/usage'); await p.waitForSelector('#tbl table');
  await p.route('**/summary?hours=720', later(600, { clients: [{ client: 'thirty-days', models: [], sources: [] }], proxy: {} }));
  await p.click('[data-h="720"]'); await p.click('[data-h="1"]'); await p.waitForTimeout(1200);
  if ((await p.textContent('#tbl')).includes('thirty-days')) errs.push('an earlier period is shown');
  await p.route('**/summary?hours=6', (r) => r.fulfill({ status: 502, body: '<h1>' }));
  await p.evaluate(() => { document.querySelector('#toast').hidden = true; });
  await p.click('[data-h="6"]');
  await p.waitForSelector('#toast:not([hidden])');
  await p.unroute('**/summary?hours=720'); await p.unroute('**/summary?hours=6');
  // A double click is one request.
  await go('#/admin'); await p.waitForSelector('#users form');
  let sent = 0;
  await p.route('**/api/users', async (r) => { if (r.request().method() === 'POST') sent++; await later(300)(r); });
  await p.fill('#users [name=u]', 'twice'); await p.fill('#users [name=p]', 'een-lang-wachtwoord');
  await p.dblclick('#users form button'); await p.waitForTimeout(900);
  if (sent !== 1) errs.push(`double click sent ${sent} requests`);
  await p.unroute('**/api/users');
  // Dialogs: named, closed by leaving the page, and Escape puts the keyboard back.
  await p.click('#users [data-pw]'); await p.keyboard.press('Escape'); await p.waitForTimeout(100);
  if (!(await p.evaluate(() => document.activeElement.matches('[data-pw]')))) errs.push('focus lost after Escape');
  await p.click('#users [data-del]');
  if (!(await p.getAttribute('dialog', 'aria-label')) || !(await p.getAttribute('dialog input', 'aria-label'))) errs.push('dialog without a name');
  await go('#/about'); await p.waitForTimeout(300);
  if (await p.$('dialog')) errs.push('dialog left behind on the next page');
  // Without a connection: still signed in and told so; a page that cannot start explains itself and recovers.
  await p.route('**/api/auth/logout', (r) => r.fulfill({ status: 502, body: '' }));
  await p.click('#logout'); await p.waitForTimeout(300);
  if (!(await p.isVisible('#logout'))) errs.push('looks signed out while the session still works');
  await p.unroute('**/api/auth/logout');
  await p.route('**/i18n/*', (r) => r.fulfill({ status: 502, body: '<h1>' }));
  await p.goto(BASE + '/?offline'); await p.waitForSelector('#main button');
  await p.unroute('**/i18n/*');
  await p.click('#main button'); await p.waitForSelector('#ov .card');
  // An administrator without two-factor authentication: no page that keeps loading, no wrong "no models".
  const locked = (r) => r.fulfill({ status: 403, json: { detail: 'mfa_setup_required' } });
  refusing = true;
  await p.route('**/api/crash', locked); await p.route('**/api/p/ollama/models', locked);
  await go('#/admin/crash'); await p.waitForSelector('#main .card'); await p.waitForTimeout(300);
  if (await p.$('#cr')) errs.push('crash log keeps loading without two-factor authentication');
  await go('#/p/ollama'); await p.waitForSelector('#load p.muted');
  const lang = await p.evaluate(() => document.documentElement.lang);
  const noModels = lang === 'nl' ? 'Nog geen modellen' : 'No models';
  if ((await p.textContent('#load')).includes(noModels)) errs.push('says that there are no models when it may not look');
  await p.unroute('**/api/crash'); await p.unroute('**/api/p/ollama/models');
  refusing = false;
  // Words in the address do not end up on the page.
  await go('#/account?error=call-this-number'); await p.waitForSelector('#main [role=alert]');
  if ((await p.textContent('#main')).includes('call-this-number')) errs.push('text from the address is shown');
  // Stuck at the code: another account can be used.
  await p.click('#logout');
  await p.waitForSelector('input[name=u]');
  await p.fill('input[name=u]', 'admin');
  await p.fill('input[name=p]', 'een-nieuw-wachtwoord');
  await p.click('button.primary');
  await p.waitForSelector('#other');
  if (SHOTS) await p.screenshot({ path: `${SHOTS}/mfa.png`, fullPage: true });
  await p.click('#other');
  await p.waitForSelector('input[name=u]');
  // A viewer who types the address of an admin page gets the overview.
  await p.fill('input[name=u]', 'twice');
  await p.fill('input[name=p]', 'een-lang-wachtwoord');
  await p.click('button.primary');
  await p.waitForSelector('#pw');
  await p.fill('#pw input[name=n]', 'een-nieuw-wachtwoord'); await p.fill('#pw input[name=n2]', 'een-nieuw-wachtwoord');
  await p.click('#pw button');
  await p.waitForSelector('#ov .card');
  await go('#/admin'); await p.waitForTimeout(500);
  if (!(await p.$('#ov .card')) || (await p.$('#main .err'))) errs.push('a viewer lands on a broken admin page');
  await b.close();
  if (errs.length) { console.error('UI errors:', errs); process.exit(1); }
  console.log('UI smoke OK');
})();
