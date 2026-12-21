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
  // The installer's password must be replaced first: the app opens the account page by itself.
  await p.waitForSelector('#pw');
  await p.fill('#pw input[name=c]', 'een-lang-wachtwoord');
  await p.fill('#pw input[name=n]', 'een-nieuw-wachtwoord');
  await p.fill('#pw input[name=n2]', 'een-nieuw-wachtwoord');
  await p.click('#pw button');
  await p.waitForTimeout(800);
  await p.goto(BASE + '/#/account');
  await p.waitForSelector('#totp input[name=p]');
  await p.fill('#totp input[name=p]', 'een-nieuw-wachtwoord');
  await p.click('#totp button');
  await p.waitForSelector('#totp code');
  const secret = (await p.textContent('#totp code')).trim();
  await p.fill('#totp input[name=c]', totp(secret));
  await p.click('#totp button.primary');
  await p.waitForTimeout(800);
  await p.evaluate(async (ollama) => {
    const h = { 'X-LAI': '1', 'Content-Type': 'application/json' };
    const post = (u, b) => fetch(u, { method: 'POST', headers: h, body: JSON.stringify(b) });
    await post('/api/plugins/gpu/config', { slots: [{ name: 'Reports', start: 0, end: 15 }, { name: 'Upscaling', start: 20, end: 35 }, { name: 'Pentest', start: 45, end: 60 }] });
    await post('/api/plugins/services/config', { services: [{ name: 'Ollama', url: ollama + '/api/version' }, { name: 'Upscaler', url: 'http://127.0.0.1:9/' }] });
    await post('/api/p/ollama/load', { model: 'qwen3:8b' });
  }, process.env.OLLAMA || 'http://127.0.0.1:11999');
  const pages = [['overview', '#/'], ['ollama', '#/p/ollama'], ['models', '#/p/models'], ['gpu', '#/p/gpu'], ['usage', '#/p/usage'], ['services', '#/p/services'], ['catalog', '#/p/catalog'], ['admin', '#/admin'], ['updates', '#/admin/updates'], ['crash', '#/admin/crash'], ['account', '#/account'], ['about', '#/about']];
  for (const [name, hash] of pages) {
    await p.goto(BASE + '/' + hash);
    await p.waitForTimeout(1000);
    const text = await p.textContent('#main');
    if (!text || text.trim().length < 10) errs.push(`empty page ${name}`);
    if (SHOTS) await p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
  }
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
  await b.close();
  if (errs.length) { console.error('UI errors:', errs); process.exit(1); }
  console.log('UI smoke OK');
})();
