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
      fs.readFileSync(
        path.join(fixture, 'catalogs.json'), 'utf8'
      )
    );

    const activate = catalog => {
      fs.writeFileSync(
        path.join(fixture, 'config', 'pedro', 'active_db.json'),
        JSON.stringify({db_path: catalog.path})
      );
    };

    const first = {
      database_id: catalogs.first.database_id,
      id: 1
    };

    const second = {
      database_id: catalogs.first.database_id,
      id: 2
    };

    const foreign = {
      database_id: catalogs.second.database_id,
      id: 1
    };

    const invalid = {id: 1};

    const p = 'window.pedroPlayback';
    const a = 'document.querySelector("audio")';

    const command = async (name, ...args) => {
      await evaluate(
        `${p}[${js(name)}](...${js(args)})`
      );
    };

    const state = () => evaluate(`({
      queue: ${p}.queue,
      currentIndex: ${p}.currentIndex,
      currentTrack: ${p}.currentTrack,
      playing: ${p}.playing,
      playbackError: ${p}.playbackError,
      isPreviewing: ${p}.isPreviewing
    })`);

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

    const fresh = async () => {
      activate(catalogs.first);

      await call(
        'Page.navigate', {url: ui}, sessionId
      );

      await wait(
        `document.readyState === "complete" &&
         !!${p} &&
         ${p}.queue.length === 0 &&
         ${p}.currentTrack === null`,
        'Fresh provider not ready'
      );
    };

    const trackUrl = track =>
      api + '/audio/' + track.id +
      '?database_id=' + track.database_id;

    const decoded = async track => {
      await wait(
        `${a}.src === ${js(trackUrl(track))} &&
         ${p}.playing &&
         !${a}.paused &&
         ${a}.readyState >= 2 &&
         ${a}.currentTime > 0.1`,
        'Expected decoded playback: ' + JSON.stringify(track)
      );
    };

    const previewTrack = async track => {
      await command('playTrack', track, {preview: true});
    };

    const errorContains = async message => {
      await wait(
        `(${p}.playbackError || "").includes(${js(message)})`,
        'Expected playback error: ' + message
      );
    };

    // Hold diagnostic responses independently of media loading.
    // Deliberately ignore abort so the provider must reject
    // obsolete results even if a response arrives late.

    const holdDiagnostic = async () => {
      await evaluate(`(() => {
        const originalFetch = window.fetch.bind(window);

        window.heldDiagnostics = [];
        window.completedDiagnostics = 0;

        window.fetch = (url, options) => {
          if (
            String(url).startsWith(${js(api + '/audio/')}) &&
            options?.headers?.Range === "bytes=0-0"
          ) {
            return new Promise(resolve => {
              window.heldDiagnostics.push(() => {
                resolve({
                  ok: false,
                  status: 409,
                  json: async () => {
                    window.completedDiagnostics++;
                    return {
                      detail: {
                        code: 909,
                        error: "OUT_OF_SCOPE",
                        message: "Delayed test diagnostic"
                      }
                    };
                  }
                });
              });
            });
          }

          return originalFetch(url, options);
        };
      })()`);
    };

    const beginHeldFailure = async () => {
      await holdDiagnostic();

      await previewTrack(foreign);

      await wait(
        'window.heldDiagnostics.length === 1',
        'Diagnostic was not intercepted'
      );

      await errorContains('Audio playback failed');
    };

    const releaseDiagnostic = async () => {
      await evaluate('window.heldDiagnostics.shift()()');

      await wait(
        'window.completedDiagnostics === 1',
        'Delayed diagnostic was not consumed'
      );

      // Allow the asynchronous continuation and React commit.
      await evaluate(`new Promise(resolve => {
        requestAnimationFrame(() => {
          requestAnimationFrame(resolve);
        });
      })`);
    };

    const failures = [];

    const run = async (name, test) => {
      try {
        await fresh();
        await test();
        console.log('PASS: ' + name);
      } catch (error) {
        failures.push(name + ': ' + error.message);
        console.log('FAIL: ' + name);
        console.log('      ' + error.message);
      }
    };

    // 1. Invalid references never produce media requests.

    await run('invalid track references', async () => {
      const before = mediaRequests.length;

      const references = [
        null,
        invalid,
        {database_id: first.database_id, id: 0},
        {database_id: first.database_id, id: -1},
        {database_id: first.database_id, id: 1.5},
        {database_id: first.database_id, id: '1'},
        {database_id: 'not-a-uuid', id: 1},
        {
          database_id: first.database_id.toUpperCase(),
          id: 1
        },
        {
          database_id: first.database_id,
          id: Number.MAX_SAFE_INTEGER + 1
        }
      ];

      for (const reference of references) {
        await previewTrack(reference);
        await errorContains('INVALID_TRACK_REFERENCE');

        const current = await state();

        assert(!current.playing, 'Invalid reference playing');
        assert(
          current.currentTrack === null,
          'Invalid reference selected'
        );
      }

      assert(
        mediaRequests.length === before,
        'Invalid reference generated media request'
      );
    });

    // 2. Invalid queues cannot partially replace valid queues.

    await run('atomic queue rejection', async () => {
      await command('setPlaybackQueue', [first, second]);

      await wait(
        `${p}.queue.length === 2`,
        'Initial queue missing'
      );

      const original = await state();
      const before = mediaRequests.length;

      await command(
        'setPlaybackQueue', [second, invalid], second
      );

      await errorContains('INVALID_QUEUE_REFERENCE');

      let current = await state();

      assert(
        js(current.queue) === js(original.queue),
        'Invalid queue replaced original queue'
      );

      assert(
        current.currentIndex === original.currentIndex,
        'Invalid queue changed index'
      );

      await command('setPlaybackQueue', [first], second);

      await errorContains('QUEUE_TRACK_NOT_FOUND');

      current = await state();

      assert(
        js(current.queue) === js(original.queue),
        'Missing start track replaced queue'
      );

      assert(!current.playing, 'Rejected queue is playing');

      assert(
        mediaRequests.length === before,
        'Rejected queue generated media request'
      );
    });

    // 3. A delayed diagnostic cannot corrupt a newer track.

    await run('obsolete diagnostic after track change', async () => {
      await beginHeldFailure();

      await previewTrack(first);
      await decoded(first);

      await releaseDiagnostic();

      const current = await state();

      assert(
        current.playbackError === null,
        'Obsolete diagnostic overwrote newer playback'
      );

      assert(current.playing, 'New playback was stopped');
    });

    // 4. Invalid selections must invalidate older diagnostics.

    await run('obsolete diagnostic after invalid selection', async () => {
      await beginHeldFailure();

      await previewTrack(invalid);
      await errorContains('INVALID_TRACK_REFERENCE');

      await releaseDiagnostic();

      const current = await state();

      assert(
        current.playbackError ===
          'Playback error: INVALID_TRACK_REFERENCE',
        'Obsolete diagnostic overwrote invalid-reference error'
      );

      assert(!current.playing, 'Invalid selection is playing');
    });

    // 5. Same URL, previously rejected, now available.

    await run('same-track retry', async () => {
      await previewTrack(foreign);
      await errorContains('Exception 909');

      activate(catalogs.second);

      await previewTrack(foreign);
      await decoded(foreign);

      assert(
        (await state()).playbackError === null,
        'Successful retry retained an error'
      );
    });

    // 6. Repeated entries must restart the audio resource.

    await run('consecutive identical queue entries', async () => {
      await command(
        'setPlaybackQueue', [first, first, second], first
      );

      await wait(
        `${p}.currentIndex === 0`,
        'Queue start index incorrect'
      );

      await command('play');
      await decoded(first);

      await command('seekBy', 20);

      await wait(
        `${a}.currentTime > 19`,
        'Initial seek failed'
      );

      await command('next');

      await wait(
        `${p}.currentIndex === 1`,
        'Repeated entry was skipped'
      );

      await wait(
        `${a}.currentTime < 3 &&
         !${a}.paused &&
         ${p}.playing`,
        'Repeated entry did not restart playback'
      );

      await decoded(first);
    });

    // 7. Preserve ordering, repetitions and composite identity.

    await run('queue order and catalog identity', async () => {
      const expected = [second, first, second, foreign];

      await command(
        'setPlaybackQueue', expected, second
      );

      await wait(
        `${p}.currentIndex === 0`,
        'First occurrence not selected'
      );

      assert(
        js((await state()).queue) === js(expected),
        'Queue order or identity changed'
      );

      await command('play');
      await decoded(second);

      await command('next');
      await decoded(first);

      await command('next');
      await decoded(second);

      activate(catalogs.second);

      await command('next');
      await decoded(foreign);

      const current = await state();

      assert(
        current.currentIndex === 3,
        'Unexpected final queue index'
      );

      assert(
        js(current.queue) === js(expected),
        'Queue changed during navigation'
      );
    });


    // 8. Real media completion must advance repeated entries.

    await run('natural completion of repeated entries', async () => {
      const expected = [first, first, second];

      await command('setPlaybackQueue', expected, first);

      await wait(
        `${p}.currentIndex === 0`,
        'Initial queue index incorrect'
      );

      await command('play');
      await decoded(first);

      await evaluate(`
        window.observedEnds = 0;
        ${a}.addEventListener("ended", () => {
          window.observedEnds++;
        });
        ${a}.currentTime = ${a}.duration - 0.5;
      `);

      await wait(
        `window.observedEnds === 1 &&
         ${p}.currentIndex === 1 &&
         ${a}.src === ${js(trackUrl(first))} &&
         ${a}.currentTime > 0.1 &&
         ${a}.currentTime < 3 &&
         !${a}.paused &&
         ${p}.playing`,
        'Natural completion did not restart repeated entry'
      );

      await evaluate(`
        ${a}.currentTime = ${a}.duration - 0.5;
      `);

      await wait(
        `window.observedEnds === 2 &&
         ${p}.currentIndex === 2`,
        'Second natural completion did not advance queue'
      );

      await decoded(second);

      assert(
        js((await state()).queue) === js(expected),
        'Natural completion modified queue'
      );
    });

    // 9. Queue rejection invalidates pending diagnostics.

    await run('obsolete diagnostic after invalid queue', async () => {
      await command('setPlaybackQueue', [first, second]);

      await wait(
        `${p}.queue.length === 2`,
        'Initial queue missing'
      );

      await beginHeldFailure();

      const original = await state();

      await command(
        'setPlaybackQueue', [first, invalid], first
      );

      await errorContains('INVALID_QUEUE_REFERENCE');

      await releaseDiagnostic();

      const current = await state();

      assert(
        current.playbackError ===
          'Playback error: INVALID_QUEUE_REFERENCE',
        'Obsolete diagnostic overwrote invalid-queue error'
      );

      assert(
        js(current.queue) === js(original.queue),
        'Rejected queue changed existing queue'
      );

      assert(
        current.currentIndex === original.currentIndex,
        'Rejected queue changed index'
      );

      assert(!current.playing, 'Rejected queue is playing');
    });

    // 10. Missing start track also invalidates diagnostics.

    await run('obsolete diagnostic after missing start track', async () => {
      await command('setPlaybackQueue', [first, second]);

      await wait(
        `${p}.queue.length === 2`,
        'Initial queue missing'
      );

      await beginHeldFailure();

      const original = await state();

      await command('setPlaybackQueue', [first], second);

      await errorContains('QUEUE_TRACK_NOT_FOUND');

      await releaseDiagnostic();

      const current = await state();

      assert(
        current.playbackError ===
          'Playback error: QUEUE_TRACK_NOT_FOUND',
        'Obsolete diagnostic overwrote missing-start error'
      );

      assert(
        js(current.queue) === js(original.queue),
        'Rejected queue changed existing queue'
      );

      assert(
        current.currentIndex === original.currentIndex,
        'Rejected queue changed index'
      );

      assert(!current.playing, 'Rejected queue is playing');
    });

    // 11. Navigation commands must compose within one render.

    await run('rapid successive navigation', async () => {
      const expected = [first, first, second];

      await command('setPlaybackQueue', expected, first);

      await wait(
        `${p}.currentIndex === 0`,
        'Initial queue index incorrect'
      );

      await command('play');
      await decoded(first);

      // Both commands execute synchronously against
      // the same published provider value.

      await evaluate(`(() => {
        const playback = ${p};
        playback.next();
        playback.next();
      })()`);

      await wait(
        `${p}.currentIndex === 2`,
        'Two synchronous next commands did not advance twice'
      );

      await decoded(second);

      await evaluate(`(() => {
        const playback = ${p};
        playback.prev();
        playback.prev();
      })()`);

      await wait(
        `${p}.currentIndex === 0`,
        'Two synchronous prev commands did not retreat twice'
      );

      await decoded(first);

      assert(
        js((await state()).queue) === js(expected),
        'Rapid navigation modified queue'
      );
    });


    // 12. Navigation at queue boundaries must not reload audio.

    await run('queue boundary navigation', async () => {
      const expected = [first, second];

      await command('setPlaybackQueue', expected, first);

      await wait(
        `${p}.currentIndex === 0`,
        'Initial queue index incorrect'
      );

      await command('play');
      await decoded(first);

      const verifyBoundary = async (name, index, track) => {
        await command('seekBy', 10);

        await wait(
          `${a}.currentTime > 9`,
          'Boundary test seek failed'
        );

        const before = await evaluate(`${a}.currentTime`);

        await evaluate(`(() => {
          const playback = ${p};
          playback[${js(name)}]();
          playback[${js(name)}]();
        })()`);

        await sleep(400);

        const current = await state();
        const position = await evaluate(`${a}.currentTime`);

        assert(
          current.currentIndex === index,
          'Boundary navigation changed index'
        );

        assert(
          position > before,
          'Boundary navigation restarted or stopped audio'
        );

        assert(
          current.playbackError === null,
          'Boundary navigation generated an error'
        );

        await decoded(track);
      };

      await verifyBoundary('prev', 0, first);

      await command('next');
      await decoded(second);

      await verifyBoundary('next', 1, second);

      assert(
        js((await state()).queue) === js(expected),
        'Boundary navigation modified queue'
      );
    });

    // Global invariant: no unqualified audio request.

    assert(mediaRequests.length > 0, 'No media requests observed');

    for (const url of mediaRequests) {
      const parsed = new URL(url);

      const identity =
        parsed.searchParams.get('database_id');

      assert(
        identity === catalogs.first.database_id ||
        identity === catalogs.second.database_id,
        'Unexpected media identity: ' + url
      );
    }

    console.log(
      'Provider scenarios: ' +
      (12 - failures.length) + '/12 passed'
    );

    if (failures.length) {
      throw Error(
        'Provider acceptance failed:\n' +
        failures.join('\n')
      );
    }

  } finally {
    if (ws) ws.close();
    chrome.kill('SIGTERM');
  }
}
main().catch(error => { console.error(error.stack); process.exitCode = 1; });
