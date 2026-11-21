// Development-only browser check. No CLI, model, or backend is started.
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { createRequire } = require('node:module');
const packageRoot = process.env.CODEATLAS_DESIGN_NODE_MODULES || 'C:/Program Files/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1117-835-0_26.1117.835.0_x64__3k8sg7r9htsxt/dependencies/node/node_modules';
const load = createRequire(path.join(packageRoot, '_entry.js'));
const { chromium } = load('playwright');
(async () => {
  const browser = await chromium.launch({ headless: true, channel: 'msedge' });
  const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  await page.goto(pathToFileURL(path.join(__dirname, 'compass-preview.html')).href);
  await page.locator('#wide').click();
  await page.locator('#input').fill('检查动画期间输入焦点与中文文本');
  await page.locator('#input').focus();
  const before = await page.evaluate(() => ({ ...window.compassPreview.getState(), focused: document.activeElement.id }));
  await page.waitForFunction(previous => window.compassPreview.getState().frame !== previous, before.frame);
  const after = await page.evaluate(() => ({ ...window.compassPreview.getState(), focused: document.activeElement.id }));
  if (after.input !== before.input || after.focused !== 'input') throw Error('Input changed during animation');
  await page.screenshot({ path: path.join(__dirname, 'compass-browser-proof.jpg'), type: 'jpeg', quality: 94 });
  await page.locator('#narrow').click();
  if ((await page.locator('#input').inputValue()) !== before.input) throw Error('Width switch lost input');
  await page.locator('#motion').click();
  const paused = await page.evaluate(() => window.compassPreview.getState());
  if (paused.playing || paused.frame !== 0) throw Error('Paused compass did not point north');
  await page.locator('#input').focus();
  await page.keyboard.press('Enter');
  if (!(await page.locator('#input').isHidden())) throw Error('Submitted input was not hidden');
  await page.screenshot({ path: path.join(__dirname, 'first-message-browser-proof.jpg'), type: 'jpeg', quality: 94 });
  for (const name of ['running', 'approval', 'recovery']) {
    await page.locator(`[data-state="${name}"]`).click();
    if ((await page.evaluate(() => window.compassPreview.getState().view)) !== name) throw Error('State switch failed: ' + name);
  }
  await page.locator('#reset').click();
  await page.locator('#input').press('Enter');
  const empty = await page.evaluate(() => window.compassPreview.getState());
  if (empty.submitted || empty.input) throw Error('Empty submit changed welcome view');
  const bounds = await page.locator('#input').evaluate(input => {
    const a = input.getBoundingClientRect(), b = input.parentElement.getBoundingClientRect();
    return a.left >= b.left && a.right <= b.right && a.bottom <= b.bottom;
  });
  if (!bounds || errors.length) throw Error(JSON.stringify({ bounds, errors }));
  fs.writeFileSync(path.join(__dirname, 'preview-check.json'), JSON.stringify({ inputStableDuringMotion: true, widthSwitchPreservesInput: true, pausePointsNorth: true, firstSendHidesInput: true, emptySendKeepsWelcome: true, workflowViews: ['running', 'approval', 'recovery'], inputBounds: bounds, pageErrors: errors, ime: 'composition guards inspected; no physical IME test' }, null, 2));
  await browser.close();
  process.stdout.write('Browser preview checks passed\n');
})().catch(e => { console.error(e); process.exitCode = 1; });
