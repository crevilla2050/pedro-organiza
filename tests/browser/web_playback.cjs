// Small Chrome DevTools Protocol harness; no frontend test framework required.
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const WebSocket = require('/usr/share/nodejs/ws');

const [fixture, apiPort, uiPort, debugPort] = process.argv.slice(2);
const api = `http://127.0.0.1:${apiPort}`;
const ui = `http://127.0.0.1:${uiPort}`;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const assert = (condition, message) => { if (!condition) throw Error(message); };

async function main() {
  const chrome = spawn('google-chrome', ['--headless=new', '--autoplay-policy=no-user-gesture-required', '--no-sandbox', '--disable-gpu', '--disable-background-networking', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${path.join(fixture, 'chrome')}`, 'about:blank'], { stdio: 'ignore' });
  let ws;
  try {
    let version;
    for (let i = 0; i < 100; i++) {
      try { version = await (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).json(); break; }
      catch { await sleep(100); }
    }
    assert(version, 'Chrome did not start');
    ws = new WebSocket(version.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
    let seq = 0;
    const pending = new Map();
    const requests = [];
    ws.on('message', raw => {
      const data = JSON.parse(raw);
      if (data.id && pending.has(data.id)) {
        const promise = pending.get(data.id); pending.delete(data.id);
        data.error ? promise.reject(Error(data.error.message)) : promise.resolve(data.result);
      }
      if (data.method === 'Network.requestWillBeSent' && ['XHR', 'Fetch'].includes(data.params.type)) requests.push(data.params.request.url);
    });
    const call = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
      const id = ++seq; pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }));
    });
    const { targetId } = await call('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await call('Target.attachToTarget', { targetId, flatten: true });
    await call('Runtime.enable', {}, sessionId); await call('Network.enable', {}, sessionId); await call('Page.enable', {}, sessionId);
    const evaluate = async expression => {
      const result = await call('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true }, sessionId);
      if (result.exceptionDetails) throw Error(result.exceptionDetails.text + ': ' + (result.exceptionDetails.exception?.description || ''));
      return result.result.value;
    };
    const wait = async (expression, message) => {
      for (let i = 0; i < 150; i++) { if (await evaluate(expression)) return; await sleep(100); }
      throw Error(message);
    };
    const js = value => JSON.stringify(value);
    const click = async selector => { await wait(`!!document.querySelector(${js(selector)})`, `missing ${selector}`); await evaluate(`document.querySelector(${js(selector)}).click()`); };
    const clickText = async text => { const expr = `Array.from(document.querySelectorAll('button')).find(e=>e.textContent.trim()===${js(text)})`; await wait(`!!(${expr})`, `missing button ${text}`); await evaluate(`(${expr}).click()`); };
    const fill = async (selector, value) => { await evaluate(`(()=>{const e=document.querySelector(${js(selector)}); if(!e) throw Error('missing '+${js(selector)}); Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value').set.call(e,${js(value)}); e.dispatchEvent(new Event('input',{bubbles:true})); e.dispatchEvent(new Event('change',{bubbles:true}));})()`); };
    const fillLabel = async (label, value) => { await evaluate(`(()=>{const l=Array.from(document.querySelectorAll('label')).find(e=>e.textContent.includes(${js(label)})); const e=l?.querySelector('input,textarea'); if(!e) throw Error('missing label'); Object.getOwnPropertyDescriptor(Object.getPrototypeOf(e),'value').set.call(e,${js(value)}); e.dispatchEvent(new Event('input',{bubbles:true}));})()`); };
    const preview = async () => { await clickText('Preview'); await wait(`document.body.innerText.includes('Approval hash:')`, 'preview missing'); };
    const approve = async () => { await click('section input[type=checkbox]'); };
    const apply = async () => { await clickText('Apply approved plan'); await wait(`document.body.innerText.includes('Execution results')`, 'results missing'); };


    const catalogs = JSON.parse(
      fs.readFileSync(path.join(fixture, 'catalogs.json'), 'utf8')
    );

    const activate = catalog => {
      fs.writeFileSync(
        path.join(fixture, 'config', 'pedro', 'active_db.json'),
        JSON.stringify({db_path: catalog.path})
      );
    };

    const audio = `Array.from(document.querySelectorAll('audio'))
      .find(a => a.getAttribute('src'))`;

    const row = id => `Array.from(document.querySelectorAll('tbody tr'))
      .find(r => r.querySelector('.col-id')?.textContent.trim()
        === ${js(String(id))})`;

    const button = id => `(${row(id)})?.querySelector('button.preview')`;

    const clickTrack = async id => {
      await wait(`!!(${button(id)})`, 'Missing preview button');
      await evaluate(`(${button(id)}).click()`);
    };

    const playing = id =>
      `!!(${button(id)})?.classList.contains('playing')`;

    const qualified = (catalog, id) =>
      `(${audio})?.src === ${js(
        api + '/audio/' + id + '?database_id=' + catalog.database_id
      )}`;

    const assertPlaying = async (catalog, id) => {
      await wait(
        `(${qualified(catalog, id)}) &&
         !(${audio}).paused &&
         (${audio}).readyState >= 2 &&
         (${audio}).currentTime > 0.1 &&
         (${playing(id)})`,
        'Expected decoded audio and matching playing indicator'
      );
    };

    const alertText = `
      document.querySelector('.table-error[role=alert]')
        ?.textContent || ''
    `;

    const mediaRequests = [];

    ws.on('message', raw => {
      const data = JSON.parse(raw);

      if (data.method === 'Network.requestWillBeSent') {
        const url = data.params.request.url;

        if (url.startsWith(api + '/audio/')) {
          mediaRequests.push(url);
        }
      }
    });

    await call('Page.navigate', {url: ui}, sessionId);

    await wait(
      `!!document.querySelector('button.btn-secondary:not(:disabled)')`,
      'Landing not ready'
    );

    await click('button.btn-secondary');

    await click('button.alpha-btn');

    await wait(
      `document.body.innerText.includes('First Track 1') &&
       document.body.innerText.includes('First Track 2')`,
      'First catalog tracks missing'
    );

    // 1. Real audio playback from the first catalog.

    await clickTrack(1);
    await assertPlaying(catalogs.first, 1);

    assert(
      await evaluate(`Math.abs((${audio}).duration - 30) < 0.1`),
      'Unexpected audio duration'
    );

    console.log('PASS: actual decoded catalog-bound playback');

    // 2. Pause without resetting the source or position.

    await clickTrack(1);

    await wait(
      `(${audio}).paused && !(${playing(1)})`,
      'Pause failed'
    );

    const pausedAt = await evaluate(`(${audio}).currentTime`);

    await sleep(400);

    assert(
      Math.abs(
        await evaluate(`(${audio}).currentTime`) - pausedAt
      ) < 0.1,
      'Audio advanced while paused'
    );

    await clickTrack(1);

    await assertPlaying(catalogs.first, 1);

    await wait(
      `(${audio}).currentTime > ${pausedAt + 0.15}`,
      'Playback did not resume from paused position'
    );

    console.log('PASS: pause and resume');

    // 3. Seek using the actual FileTable controls.

    await clickTrack(1);

    await wait(`(${audio}).paused`, 'Pause before seeking failed');

    const beforeSeek = await evaluate(`(${audio}).currentTime`);

    const seek = async label => {
      await evaluate(`
        Array.from((${row(1)}).querySelectorAll('button'))
          .find(b => b.textContent.trim() === ${js(label)})
          .click()
      `);
    };

    await seek('+10');

    await wait(
      `Math.abs((${audio}).currentTime - ${beforeSeek + 10}) < 0.5`,
      'Forward seek failed'
    );

    await seek('−10');

    await wait(
      `Math.abs((${audio}).currentTime - ${beforeSeek}) < 0.5`,
      'Backward seek failed'
    );

    console.log('PASS: forward and backward seeking');

    // 4. Switch the backend catalog while old rows remain visible.

    activate(catalogs.second);

    // Select a different stale row to force a fresh media request.
    await clickTrack(2);

    await wait(
      `(${alertText}).includes('Exception 909: OUT OF SCOPE')`,
      'Catalog mismatch did not produce Exception 909'
    );

    assert(
      await evaluate(`!(${playing(2)})`),
      'Rejected track still shows playing'
    );

    assert(
      await evaluate(`(${audio}).paused`),
      'Rejected audio is not paused'
    );

    assert(
      await evaluate(qualified(catalogs.first, 2)),
      'Stale track identity was silently replaced'
    );

    console.log('PASS: stale catalog row rejected with Exception 909');

    // 5. Refresh the actual search results from the second catalog.

    await click('button.alpha-btn');

    await wait(
      `document.body.innerText.includes('Second Track 1') &&
       document.body.innerText.includes('Second Track 2')`,
      'Second catalog tracks missing'
    );

    assert(
      await evaluate(`!(${playing(1)}) && !(${playing(2)})`),
      'Numeric ID collision produced a playing indicator'
    );

    await clickTrack(2);
    await assertPlaying(catalogs.second, 2);

    assert(
      await evaluate(`!(${alertText})`),
      'Old playback error survived successful selection'
    );

    console.log('PASS: matching track ID in new catalog plays correctly');

    // 6. Refresh to the first catalog while second-catalog audio plays.

    activate(catalogs.first);

    await click('button.alpha-btn');

    await wait(
      `document.body.innerText.includes('First Track 1') &&
       document.body.innerText.includes('First Track 2')`,
      'First catalog refresh failed'
    );

    assert(
      await evaluate(`!(${playing(2)})`),
      'Foreign catalog row inherited the playing indicator'
    );

    assert(
      await evaluate(qualified(catalogs.second, 2)),
      'Refreshing rows reassigned the existing audio identity'
    );

    console.log('PASS: playing indicator compares both identity fields');

    // 7. Verify every observed media request was catalog-qualified.

    assert(mediaRequests.length > 0, 'No media requests observed');

    for (const url of mediaRequests) {
      const parsed = new URL(url);
      const identity = parsed.searchParams.get('database_id');

      assert(
        identity === catalogs.first.database_id ||
        identity === catalogs.second.database_id,
        'Unqualified or unexpected media request: ' + url
      );
    }

    console.log('PASS: all media requests preserve catalog identity');
  } finally {
    if (ws) ws.close();
    chrome.kill('SIGTERM');
  }
}
main().catch(error => { console.error(error.stack); process.exitCode = 1; });
