const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {chromium} = require('playwright');
const bridge = fs.readFileSync(path.resolve(__dirname, '../../hub_v2/apps/manual_control/map_touch.js'), 'utf8');

async function setup() {
  const browser = await chromium.launch({headless: true, ...(process.env.PLAYWRIGHT_CHANNEL ? {channel: process.env.PLAYWRIGHT_CHANNEL} : {})});
  const context = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
  const page = await context.newPage();
  await page.setContent(`<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">
    <style>body{margin:0}#worldmap{height:300px;background:#acf}#outside{height:1600px;background:#eee}</style>
    <div id="worldmap"><a id="island" href="#island-selected">Island</a><button id="control">Control</button></div>
    <div id="outside">Scrollable dialog</div>
    <script>
      window.result={moves:0,ups:0,taps:0,buttons:0,x:0,down:false};
      document.getElementById('worldmap').addEventListener('mousedown',e=>{result.down=true;result.start=e.clientX;result.origin=result.x;});
      document.addEventListener('mousemove',e=>{if(result.down){result.moves++;result.x=result.origin+e.clientX-result.start;}});
      document.addEventListener('mouseup',()=>{result.ups++;result.down=false;});
      document.getElementById('island').addEventListener('click',()=>result.taps++);
      document.getElementById('control').addEventListener('click',()=>result.buttons++);
    </script>`);
  await page.addScriptTag({content: bridge});
  const cdp = await context.newCDPSession(page);
  const touch = (type, points) => cdp.send('Input.dispatchTouchEvent', {type, touchPoints: points.map(([x,y,id=0])=>({x,y,id}))});
  const result = () => page.evaluate(() => window.result);
  return {browser,page,touch,result};
}

test('finger drag uses the mouse map handler, preserves taps and does not scroll the page', async () => {
  const {browser,page,touch,result} = await setup();
  try {
    await touch('touchStart', [[60,120]]);
    await touch('touchMove', [[64,120]]);
    assert.equal((await result()).down, false, 'small finger jitter must not start a drag');
    await touch('touchMove', [[100,120]]);
    await touch('touchMove', [[200,120]]);
    await touch('touchEnd', []);
    let state = await result();
    assert.equal(state.x, 140);
    assert.equal(state.ups, 1);
    assert.equal(state.down, false);
    assert.equal(await page.evaluate(()=>scrollY), 0);
    // A normal tap after the gesture must work immediately, even during ghost-click suppression.
    await page.locator('#island').tap();
    assert.equal((await result()).taps, 1);
    await page.locator('#control').tap();
    assert.equal((await result()).buttons, 1);
    const scroll = page.waitForFunction(()=>scrollY>0);
    await touch('touchStart', [[200,650]]);
    await touch('touchMove', [[200,520]]);
    await touch('touchMove', [[200,400]]);
    await touch('touchEnd', []);
    await scroll;
  } finally { await browser.close(); }
});

test('dragging an island does not activate it, and cancellation releases the mouse', async () => {
  const {browser,page,touch,result} = await setup();
  try {
    await touch('touchStart', [[15,10]]);
    await touch('touchMove', [[120,100]]);
    await touch('touchCancel', []);
    // The browser may answer before the page has handled the cancelled touch.
    await page.waitForFunction(()=>!window.result.down, null, {timeout: 2000}).catch(()=>{});
    assert.equal((await result()).down, false, 'the cancelled touch must release the mouse');
    assert.equal((await result()).ups, 1);
    // Some browsers emit a compatibility click after a canceled/finished gesture.
    await page.locator('#island').dispatchEvent('click');
    assert.equal((await result()).taps, 0);
    assert.equal(await page.evaluate(()=>location.hash), '');
    await page.locator('#island').tap();
    assert.equal((await result()).taps, 1);
  } finally { await browser.close(); }
});

test('second finger releases drag for native zoom; mouse input and repeated injection remain usable', async () => {
  const {browser,page,touch,result} = await setup();
  try {
    await page.addScriptTag({content: bridge});
    await touch('touchStart', [[80,120]]);
    await touch('touchMove', [[110,120]]);
    await touch('touchStart', [[110,120],[210,120,1]]);
    await page.waitForFunction(()=>!window.result.down, null, {timeout: 2000}).catch(()=>{});
    assert.equal((await result()).down, false);
    assert.equal((await result()).ups, 1);
    const previous = (await result()).x;
    await touch('touchMove', [[100,120],[220,120,1]]);
    assert.equal((await result()).x, previous);
    await touch('touchEnd', []);
    assert.equal(await page.locator('#worldmap').evaluate(el=>getComputedStyle(el).touchAction), 'pinch-zoom');
    await page.mouse.move(70,150);
    await page.mouse.down();
    await page.mouse.move(170,150,{steps:5});
    await page.mouse.up();
    assert.equal((await result()).x, previous+100);
    assert.equal((await result()).ups, 2);
  } finally { await browser.close(); }
});
