// James, 28 Oct 2026: a floating panel that carries text is never see-through (money#53).
// Nothing behind a Finances sheet, dialog or the sheet's sticky close button may show through it, in any
// skin, hosted in Wizard (transparent canvas) or opened on its own.
// Proof: open every <dialog class="wz-sheet"> from web/index.html with the real CSS, paint it once over loud
// text and once over nothing, and require identical pixels. The close button is checked the same way, with
// loud text scrolled under it inside the sheet.
// "hosted" is what Wizard's app client really hands the app (wizard-ux web/core/app-client.js applyTheme):
// only its TOKENS list set inline on <html>, plus data-wz-hosted. --wz-panel never arrives.
// Modelled on humanitylabs-org/wizard-messenger tests/opaque_overlays_browser.cjs.
// Env: PLAYWRIGHT_MODULE (path to playwright or playwright-core), CHROME (optional browser executable).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const web = path.join(__dirname, '..', 'web');
const read = f => fs.readFileSync(path.join(web, f), 'utf8');
const css = ['wizard-ui.css', 'wizard-layout.css', 'styles.css'].map(read).join('\n');
const themeClient = read('theme-client.js');
const sheetJs = read('wizard-sheet.js');
// The app's real markup, without its scripts and stylesheet links.
const body = read('index.html').split(/<body[^>]*>/)[1].split('</body>')[0].replace(/<script[\s\S]*?<\/script>/g, '');
const dialogs = [...body.matchAll(/<dialog class="wz-sheet[^"]*" id="([^"]+)"/g)].map(m => m[1]);

// Hosted token sets: Nebula as wizard-ux kit/wizard-tokens.css defines it, and a light skin, both with the
// hosted transparent canvas and near-transparent surfaces.
const TOKENS = {
  nebula: {canvas: 'transparent', base: '#05030c', chrome: 'rgba(12,8,26,.82)', overlay: 'rgba(28,19,58,.72)', surface: 'color-mix(in srgb, #f3efff 6%, transparent)',
    'surface-raised': 'color-mix(in srgb, #f3efff 10%, transparent)', text: '#f3efff', 'text-secondary': '#b9b0d8', 'text-muted': '#7d74a3', border: 'rgba(205,190,255,.24)',
    accent: '#b99bff', 'accent-soft': 'color-mix(in srgb, #b99bff 16%, transparent)', 'on-accent': '#05030c', 'reader-surface': 'transparent'},
  light: {canvas: 'transparent', base: '#f6f4fb', chrome: 'rgba(246,244,251,.84)', overlay: 'rgba(255,255,255,.72)', surface: 'color-mix(in srgb, #1b1530 6%, transparent)',
    'surface-raised': 'color-mix(in srgb, #1b1530 10%, transparent)', text: '#1b1530', 'text-secondary': '#4a4166', 'text-muted': '#6f6790', border: 'rgba(40,30,80,.2)',
    accent: '#6a3fe0', 'accent-soft': 'color-mix(in srgb, #6a3fe0 16%, transparent)', 'on-accent': '#ffffff', 'reader-surface': 'transparent'},
};
const loud = Array.from({length: 40}, (_, i) => `<p style="margin:0;font:700 28px sans-serif;color:${i % 2 ? '#fff' : '#ff0'};background:${i % 3 ? '#f0f' : '#0a0'}">BEHIND TEXT ${i} WWWWWWWWWWWWWW</p>`).join('');
const inline = t => Object.entries(t).map(([k, v]) => `--wz-${k}:${v}`).join(';');
const html = (mode, skin) => {
  const root = mode === 'hosted' ? `data-skin="${skin}" data-color-scheme="${skin === 'light' ? 'light' : 'dark'}" data-wz-hosted="" style="${inline(TOKENS[skin])}"` : '';
  return `<!doctype html><html lang="en" data-app="finances" ${root}><head>
<style>${css}\n*,*::before,*::after,*::backdrop{animation:none!important;transition:none!important;caret-color:transparent!important}
/* only the fills are compared: the × glyph's anti-aliasing may shift with what is composited under it */
.wz-sheet-x{color:transparent!important}</style>
${mode === 'standalone' ? `<script>${themeClient}</script>` : ''}<script>${sheetJs}</script></head>
<body><div id="behind" style="position:fixed;inset:0;z-index:0;overflow:hidden">${loud}</div>${body}</body></html>`;
};

// The × is a gradient, and where it crosses a 256px raster tile Chrome may dither it one shade of 255
// differently between two shots. Anything seen through it is far more than that.
const sameToOneShade = (page, a, b) => page.evaluate(async pngs => {
  const [p, q] = await Promise.all(pngs.map(async png => {
    const img = await createImageBitmap(await (await fetch('data:image/png;base64,' + png)).blob());
    const c = new OffscreenCanvas(img.width, img.height).getContext('2d');
    c.drawImage(img, 0, 0);
    return c.getImageData(0, 0, img.width, img.height).data;
  }));
  return p.length === q.length && p.every((v, i) => Math.abs(v - q[i]) <= 1);
}, [a.toString('base64'), b.toString('base64')]);

(async () => {
  assert(dialogs.length >= 5, `found the app's sheets: ${dialogs}`);
  const launch = {headless: true, args: ['--no-sandbox']};
  if (process.env.CHROME) launch.executablePath = process.env.CHROME;
  const browser = await chromium.launch(launch);
  const results = [];
  // Phone (bottom sheet) and wide (centred card).
  for (const viewport of [{width: 412, height: 860}, {width: 900, height: 860}]) {
    const page = await browser.newPage({viewport, deviceScaleFactor: 1});
    for (const [mode, skin] of [['hosted', 'nebula'], ['hosted', 'light'], ['standalone', 'standalone']]) {
      await page.setContent(html(mode, skin));
      for (const id of dialogs) {
        await page.evaluate(id => {
          document.querySelectorAll('dialog[open]').forEach(d => d.close());
          const d = document.getElementById(id);
          // Enough text that every sheet has a body to look through, plus loud text that sits under the × as
          // it does when the sheet scrolls.
          if (!d.querySelector('.qa-fill')) d.insertAdjacentHTML('beforeend', '<p class="qa-fill" style="margin:0;min-height:160px">Sheet text</p><div class="qa-under" style="position:absolute;top:0;right:0;width:90px;height:60px;background:#f0f;color:#0f0;font:700 30px sans-serif;z-index:0">WWW</div>');
          window.WzSheet.open(d);
          d.scrollTop = 0;
          document.activeElement?.blur?.();
        }, id);
        const d = page.locator('#' + id);
        const b = await d.boundingBox(); assert(b && b.width > 100 && b.height > 100, `${id} opened`);
        const shot = async (clip, sel, show) => { await page.evaluate(([sel, show]) => { document.querySelector(sel).style.visibility = show ? 'visible' : 'hidden'; }, [sel, show]); return page.screenshot({clip}); };
        // The sheet: clip inside its rounded corners, with the × area's loud text hidden.
        await page.evaluate(id => { document.querySelector('#' + id + ' .qa-under').style.visibility = 'hidden'; }, id);
        const clip = {x: b.x + 24, y: b.y + 26, width: b.width - 48, height: Math.min(b.height, viewport.height - b.y) - 34};
        const sheetOpaque = (await shot(clip, '#behind', true)).equals(await shot(clip, '#behind', false));
        // The close button: loud text inside the sheet under it, the page behind hidden.
        const x = await page.locator(`#${id} > .wz-sheet-x`).boundingBox(); assert(x && x.width >= 30, `${id} close button`);
        const xclip = {x: x.x + x.width / 2 - 11, y: x.y + x.height / 2 - 11, width: 22, height: 22};
        await page.evaluate(() => { document.getElementById('behind').style.visibility = 'hidden'; });
        const xOpaque = await sameToOneShade(page, await shot(xclip, `#${id} .qa-under`, true), await shot(xclip, `#${id} .qa-under`, false));
        await page.evaluate(() => { document.getElementById('behind').style.visibility = 'visible'; });
        const bg = await d.evaluate(e => getComputedStyle(e).backgroundColor);
        results.push({view: viewport.width, mode, skin, id, sheetOpaque, xOpaque, bg});
      }
    }
    await page.close();
  }
  await browser.close();
  const bad = results.filter(r => !r.sheetOpaque || !r.xOpaque);
  console.log(JSON.stringify({checked: results.length, sheets: dialogs, see_through: bad}, null, 1));
  assert.equal(bad.length, 0, 'Finances sheets and their close button must be fully opaque');
  console.log('PASS opaque sheets');
})().catch(e => { console.error(e); process.exit(1); });
