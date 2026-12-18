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
  const chrome = spawn('google-chrome', ['--headless=new', '--no-sandbox', '--disable-gpu', '--disable-background-networking', `--remote-debugging-port=${debugPort}`, `--user-data-dir=${path.join(fixture, 'chrome')}`, 'about:blank'], { stdio: 'ignore' });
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
    const preview = async () => { await clickText('Preview'); await wait(`document.body.innerText.includes('Approval hash:') && !Array.from(document.querySelectorAll('button')).find(e => e.textContent.trim() === 'Preview')?.disabled`, 'preview missing'); };
    const approve = async () => { await click('section input[type=checkbox]'); };
    const apply = async () => { await clickText('Apply approved plan'); await wait(`document.body.innerText.includes('Execution results')`, 'results missing'); };

    await call('Page.navigate', { url: ui }, sessionId);
    await wait(`!!document.querySelector('button.btn-secondary:not(:disabled)')`, 'landing not ready');
    await click('button.btn-secondary'); await clickText('Operaciones');
    await fill('textarea', fixture); await fillLabel('Export preset path', path.join(fixture, 'preset.json'));
    await preview();
    assert(!fs.existsSync(path.join(fixture, 'export')), 'preview mutated destination');
    const incorrect = await evaluate(`(async()=>{const r=await fetch(${js(api + '/execution/apply')},{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({roots:[${js(fixture)}],export_preset:${js(path.join(fixture, 'preset.json'))},approval_hash:'incorrect'})});return {status:r.status,body:await r.json()}})()`);
    assert(incorrect.status >= 400 && incorrect.body.detail.includes('APPROVAL_HASH_MISMATCH'), 'incorrect hash accepted');
    assert(!fs.existsSync(path.join(fixture, 'export')), 'incorrect hash mutated destination');
    const original = fs.readFileSync(path.join(fixture, 'music', '1.wav'));
    fs.writeFileSync(path.join(fixture, 'music', '1.wav'), 'changed');
    await approve(); await clickText('Apply approved plan');
    await wait(`!!document.querySelector('[role=alert]')`, 'stale plan not rejected');
    assert(!fs.existsSync(path.join(fixture, 'export')), 'stale plan mutated destination');
    fs.writeFileSync(path.join(fixture, 'music', '1.wav'), original);
    await preview(); await approve(); await apply();
    for (let i = 1; i <= 3; i++) {
      const source = path.join(fixture, 'music', `${i}.wav`);
      const target = path.join(fixture, 'export', 'Artist A', 'Album', `0${i} - Song ${i}.wav`);
      assert(fs.readFileSync(source).equals(fs.readFileSync(target)), 'copy mismatch');
    }
    const records = await evaluate(`(async()=>await (await fetch(${js(api + '/files/search?field=artist&q=Artist')})).json())()`);
    assert(records.length === 3 && records.every(row => row.original_path === path.join(fixture, 'music', row.id + '.wav')), 'canonical paths changed');
    assert(await evaluate(`document.body.innerText.includes('"successful": 3')`), 'wrong export counts');
    await clickText('Back');
    await click('button.alpha-btn'); await wait(`document.querySelectorAll('tbody tr').length>=3`, 'tracks missing');
    const selectTrack = async id => { await evaluate(`Array.from(document.querySelectorAll('tbody tr')).find(r=>r.querySelector('.col-id')?.textContent.trim()===${js(String(id))}).querySelector('input[type=checkbox]').click()`); await wait(`!!document.querySelector('tr.expanded')`, 'expanded row missing'); };
    const saveMark = async permanent => {
      await click('tr.expanded label input[type=checkbox]');
      if (permanent) {
        await wait(`!!document.querySelector('tr.expanded select')`, 'delete selector missing');
        await evaluate(`(()=>{const e=document.querySelector('tr.expanded select'); e.value='permanent'; e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
      }
      await click('tr.expanded-actions button, tr.expanded .expanded-actions button');
      await wait(`!document.querySelector('tr.expanded .expanded-actions button')`, 'mark not saved');
    };
    await selectTrack(1); await saveMark(false);
    assert(fs.existsSync(path.join(fixture, 'music', '1.wav')), 'mark deleted source');
    const marked = await evaluate(`(async()=>await (await fetch(${js(api + '/files/search?field=artist&q=Artist')})).json())()`);
    assert(marked.find(row=>row.id===1)?.mark_delete===1, 'mark did not persist');
    await saveMark(false);
    const unmarked = await evaluate(`(async()=>await (await fetch(${js(api + '/files/search?field=artist&q=Artist')})).json())()`);
    assert(unmarked.find(row=>row.id===1)?.mark_delete===0, 'unmark did not persist');
    assert(fs.existsSync(path.join(fixture, 'music', '1.wav')), 'unmark changed source');
    await saveMark(false);
    await clickText('Operaciones');
    await fill('textarea', `${fixture}\n${path.join(fixture, 'quarantine')}`);
    await fillLabel('Quarantine root', path.join(fixture, 'quarantine'));
    await preview(); await approve(); await apply();
    assert(fs.readFileSync(path.join(fixture, 'quarantine', '1-1.wav')).equals(original), 'quarantine failed');
    await clickText('Back'); await wait(`document.querySelectorAll('tbody tr').length>=2`, 'tracks missing after quarantine');
    await selectTrack(2); await saveMark(true);
    await clickText('Operaciones'); await fill('textarea', fixture); await preview(); await approve();
    assert(await evaluate(`document.querySelector('button[disabled]')?.textContent.includes('Apply approved plan')`), 'delete was not gated');
    await fillLabel('Permanent deletion is irreversible', 'DELETE'); await apply();
    assert(!fs.existsSync(path.join(fixture, 'music', '2.wav')), 'authorized deletion did not occur');
    assert(requests.length > 0 && requests.every(url => url.startsWith(api + '/')), `unexpected frontend request: ${requests.filter(url => !url.startsWith(api + '/'))}`);
    console.log('PASS: preview, stale approval, export, mark, quarantine and typed permanent deletion');
  } finally {
    if (ws) ws.close();
    chrome.kill('SIGTERM');
  }
}
main().catch(error => { console.error(error.stack); process.exitCode = 1; });
