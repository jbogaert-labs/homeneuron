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
  p.on('console', (m) => m.type() === 'error' && errs.push(m.text()));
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
    const h = { 'X-LAI': '1', 'Content-Type': 'application/json' };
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
  // The Load list has names, "always" is a word, also when the model library is off.
  const enabled = (on) => p.evaluate((x) => fetch('/api/plugins/models/enabled', { method: 'POST', headers: { 'X-LAI': '1', 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: x }) }), on);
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
  await b.close();
  if (errs.length) { console.error('UI errors:', errs); process.exit(1); }
  console.log('UI smoke OK');
})();
