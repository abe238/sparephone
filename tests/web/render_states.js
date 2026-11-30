// Renders the status page for one state in light and dark, desktop and phone width.
// Usage: node render_states.js URL STATE OUTDIR EXPECTED_JSON
// Needs Playwright (NODE_PATH or a local install) and a Chromium it can launch
// (PLAYWRIGHT_CHROMIUM may point at the executable).
const { chromium } = require('playwright');
(async () => {
  const [url, state, outdir, expectedJson] = process.argv.slice(2);
  const expected = JSON.parse(expectedJson);
  const opts = process.env.PLAYWRIGHT_CHROMIUM ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM } : {};
  const b = await chromium.launch(opts);
  let bad = 0;
  for (const scheme of ['light', 'dark']) for (const [name, w] of [['desktop', 1280], ['phone', 390]]) {
    const p = await b.newPage({ viewport: { width: w, height: 900 }, colorScheme: scheme });
    const errors = [];
    p.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
    p.on('pageerror', e => errors.push(String(e)));
    await p.goto(url);
    await p.waitForFunction(() => document.getElementById('conn-text').textContent !== 'Checking', null, { timeout: 8000 });
    if (state === 'stale') {              // the page loses its server: after 10 s it must say so
      await p.route('**/api/status', r => r.abort());
      await p.waitForFunction(() => document.getElementById('banner').className === 'show', null, { timeout: 20000 });
    }
    const text = await p.evaluate(() => document.body.innerText);
    const sw = await p.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
    for (const want of expected) if (!text.includes(want)) { console.log(`FAIL ${state} ${scheme} ${name}: missing "${want}"`); bad++; }
    if (sw[0] > sw[1]) { console.log(`FAIL ${state} ${scheme} ${name}: horizontal scroll ${sw}`); bad++; }
    if (errors.length && state !== 'stale') { console.log(`FAIL ${state} ${scheme} ${name}: console errors ${errors}`); bad++; }
    await p.screenshot({ path: `${outdir}/${state}-${scheme}-${name}.png`, fullPage: true });
    await p.close();
  }
  await b.close();
  process.exit(bad ? 1 : 0);
})();
