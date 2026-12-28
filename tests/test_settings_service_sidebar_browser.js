/* Browser smoke test against Settings HTML rendered by the Flask test client.
 * No live BookBridge service is contacted. Node 24 supplies WebSocket.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const [chrome, profile, base] = process.argv.slice(2);

const chromeArgs = ['--headless=new', '--disable-gpu', '--no-first-run',
    '--disable-background-networking', '--no-default-browser-check',
    '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'];
// The isolated CI browser serves only the local test fixture.
if (process.platform === 'linux' && process.env.CI) {
    chromeArgs.unshift('--no-sandbox', '--disable-dev-shm-usage');
}

const browser = spawn(chrome, chromeArgs, { stdio: ['ignore', 'ignore', 'inherit'] });
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function until(fn, seconds = 10) {
    for (let i = 0; i < seconds * 10; i++) {
        if (browser.exitCode !== null || browser.signalCode !== null) {
            throw new Error(`Chrome exited: code=${browser.exitCode}, signal=${browser.signalCode}`);
        }
        try { const value = await fn(); if (value) return value; } catch (error) { /* navigating */ }
        await sleep(100);
    }
    throw new Error('Browser condition timed out');
}

async function main() {
    const port = await until(() => {
        const file = path.join(profile, 'DevToolsActivePort');
        return fs.existsSync(file) && fs.readFileSync(file, 'utf8').split('\n')[0].trim();
    }, 30);  // Chrome starts slowly while the other test workers are busy
    const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
    const ws = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => {
        ws.addEventListener('open', resolve, { once: true });
        ws.addEventListener('error', reject, { once: true });
    });
    const pending = new Map();
    let id = 0;
    ws.addEventListener('message', event => {
        const msg = JSON.parse(event.data);
        if (!pending.has(msg.id)) return;
        const {resolve, reject} = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message)); else resolve(msg.result);
    });
    const call = (method, params = {}) => new Promise((resolve, reject) => {
        pending.set(++id, {resolve, reject});
        ws.send(JSON.stringify({id, method, params}));
    });
    const run = async expression => {
        const result = await call('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
        if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
        return result.result.value;
    };
    const ready = () => until(() => run("document.readyState === 'complete' && !!document.querySelector('.settings-gallery-entry') && !!document.querySelector('.next-connection-test')"));
    const visibleCount = () => run("Array.from(document.querySelectorAll('.settings-service-tab')).filter(e => e.getClientRects().length).length");
    const active = () => run("document.querySelector('.tab-panel.active')?.dataset.panel");
    await call('Emulation.setDeviceMetricsOverride', {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
    await call('Page.navigate', {url: base + '/settings'});
    await ready();
    assert.equal(await active(), 'add_service');
    assert.equal(await visibleCount(), 0);
    const initialForm = await run("JSON.stringify(Array.from(new FormData(document.querySelector('#settingsForm'))).filter(([key]) => key !== 'return_tab'))");
    const rowHidden = key => run(`document.querySelector('[name=${key}]').closest('[data-context-row]').hidden`);
    const fieldVisible = key => run(`document.querySelector('[name=${key}]').getClientRects().length > 0`);
    assert.equal(await run("document.querySelector('[data-tab=alignment]').hidden"), true, 'ebook-only Alignment tab');
    assert.equal(await rowHidden('CTC_ENABLED'), true);
    await run("document.querySelector('[data-tab=sync]').click()");
    assert.equal(await rowHidden('KINDLE_POLL_WAIT_FOR_SETTLE'), true);
    await run("document.querySelector('[data-tab=system]').click()");
    assert.equal(await rowHidden('JOB_MAX_RETRIES'), true);
    const advanced = "document.querySelector('[name=JOB_MAX_RETRIES]').closest('.settings-section').querySelector('.context-advanced-toggle')";
    await run(advanced + ".click()");
    assert.equal(await fieldVisible('JOB_MAX_RETRIES'), true);
    assert.equal(await run(advanced + ".getAttribute('aria-expanded')"), 'true');
    await run(advanced + ".click()");
    assert.equal(await rowHidden('JOB_MAX_RETRIES'), true);
    // Local search can reach a hidden field by its canonical setting key.
    await run("document.getElementById('settings_search').value='CTC_MODEL'; document.getElementById('settings_search').dispatchEvent(new Event('input',{bubbles:true}))");
    assert.equal(await fieldVisible('CTC_MODEL'), true);
    await run("document.querySelector('[name=SYNC_PERIOD_MINS]').value='17'; document.getElementById('settings_search').value=''; document.getElementById('settings_search').dispatchEvent(new Event('input',{bubbles:true}))");
    assert.equal(await rowHidden('CTC_MODEL'), true);
    assert.equal(await run("document.querySelector('[name=SYNC_PERIOD_MINS]').value"), '17');
    await run("document.querySelector('[name=SYNC_PERIOD_MINS]').value='5'; showSettingsTab('add_service')");
    assert.equal(await run("JSON.stringify(Array.from(new FormData(document.querySelector('#settingsForm'))).filter(([key]) => key !== 'return_tab'))"), initialForm);
    const tabs = await run("Array.from(document.querySelectorAll('[data-gallery-tab]'), e => e.dataset.galleryTab)");
    assert.equal(tabs.length, 14);
    for (const tab of tabs) {
        await run(`document.querySelector('[data-gallery-tab="${tab}"]').click()`);
        assert.equal(await active(), 'integrations', tab);
        assert.equal(await run("document.activeElement.closest('[data-service-page]')?.dataset.servicePage"), tab);
        assert.equal(await visibleCount(), 0, tab);
        assert.equal(await run(`document.querySelector('[data-service-page="${tab}"] .next-connection-test') !== null`), true);
        await run("document.getElementById('settings-gallery-back').click()");
        assert.equal(await active(), 'add_service');
    }
    await run("document.querySelector('[data-gallery-tab=bookorbit]').click(); document.querySelector('[name=BOOKORBIT_ENABLED]').click(); document.querySelector('[name=BOOKORBIT_SERVER]').value='http://unsaved.example'; document.getElementById('settings-gallery-back').click()");
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_ENABLED]').checked"), false);
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_SERVER]').value"), '');
    assert.equal(await run("JSON.stringify(Array.from(new FormData(document.querySelector('#settingsForm'))).filter(([key]) => key !== 'return_tab'))"), initialForm);
    await run("document.getElementById('settings-show-all').click()");
    assert.equal(await visibleCount(), 14);
    assert.equal(await run("document.querySelector('[data-tab=alignment]').hidden"), false);
    assert.equal(await rowHidden('CTC_ENABLED'), false);
    assert.equal(await rowHidden('JOB_MAX_RETRIES'), false);
    const origin = await run("performance.timeOrigin");
    await call('Page.reload');
    await until(() => run("document.readyState === 'complete' && performance.timeOrigin !== " + origin + " && !!document.querySelector('.next-connection-test')"));
    assert.equal(await visibleCount(), 0);
    assert.equal(await active(), 'add_service');
    assert.equal(await run("document.querySelector('[data-tab=alignment]').hidden"), true);
    // Exercise the global settings search, which indexes hidden form fields.
    await run("document.getElementById('bb-search-open').click(); document.getElementById('bb-search-input').value='KINDLE_POLL_SECONDS'; document.getElementById('bb-search-input').dispatchEvent(new Event('input', {bubbles:true}))");
    await until(() => run("Array.from(document.querySelectorAll('#bb-search-results button')).some(e => e.textContent.includes('KINDLE_POLL_SECONDS'))"));
    await run("Array.from(document.querySelectorAll('#bb-search-results button')).find(e => e.textContent.includes('KINDLE_POLL_SECONDS')).click()");
    await until(() => run("document.activeElement.name === 'KINDLE_POLL_SECONDS'"));
    assert.equal(await fieldVisible('KINDLE_POLL_SECONDS'), true);
    await run("location.hash='WHISPER_CPP_TIMEOUT'");
    await until(() => run("document.activeElement.name === 'WHISPER_CPP_TIMEOUT'"));
    assert.equal(await fieldVisible('WHISPER_CPP_TIMEOUT'), true);
    await run("showSettingsTab('sync')");
    assert.equal(await rowHidden('WHISPER_CPP_TIMEOUT'), true);
    assert.equal(await rowHidden('KINDLE_POLL_SECONDS'), true);
    await run("document.getElementById('bb-search-open').click(); const input = document.getElementById('bb-search-input'); input.value='BOOKORBIT_SERVER'; input.dispatchEvent(new Event('input', {bubbles:true}))");
    await until(() => run("Array.from(document.querySelectorAll('#bb-search-results button')).some(e => e.textContent.includes('BOOKORBIT_SERVER'))"));
    await run("Array.from(document.querySelectorAll('#bb-search-results button')).find(e => e.textContent.includes('BOOKORBIT_SERVER')).click()");
    await until(() => run("document.activeElement.name === 'BOOKORBIT_SERVER'"));
    assert.equal(await visibleCount(), 0);
    await run("location.hash = 'KAVITA_SERVER'");
    await until(() => run("document.activeElement.name === 'KAVITA_SERVER'"));
    assert.equal(await visibleCount(), 0);
    await call('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
    await until(() => run("document.getElementById('settings-navigation').parentElement.id === 'settings-mobile-slot'"));
    await run("document.getElementById('settings-section-toggle').click()");
    assert.equal(await run("document.querySelector('[data-tab=add_service]').getClientRects().length > 0"), true);
    await run("document.querySelector('[data-tab=add_service]').click()");
    assert.equal(await active(), 'add_service');
    assert.equal(await run("document.getElementById('settings-gallery-heading').getClientRects().length > 0"), true);
    await run("document.querySelector('[data-gallery-tab=fable]').click()");
    assert.equal(await run("document.activeElement.closest('[data-service-page]')?.dataset.servicePage"), 'fable');
    await call('Emulation.setDeviceMetricsOverride', {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
    await call('Page.navigate', {url: base + '/settings?audio=1'});
    await until(() => run("location.search === '?audio=1' && document.readyState === 'complete' && !!document.querySelector('.next-connection-test')"));
    assert.equal(await run("document.querySelector('[data-tab=alignment]').hidden"), false);
    await run("document.querySelector('[data-tab=alignment]').click()");
    assert.equal(await fieldVisible('CTC_ENABLED'), true);
    await call('Page.navigate', {url: base + '/settings?canonical=1'});
    await until(() => run("location.search === '?canonical=1' && document.readyState === 'complete' && !!document.querySelector('.next-connection-test')"));
    assert.equal(await visibleCount(), 0);
    assert.equal(await rowHidden('KINDLE_POLL_SECONDS'), false, 'saved nondefault tuning stays visible');
    assert.equal(await rowHidden('WHISPER_CPP_TIMEOUT'), false, 'saved nondefault contextual field stays visible');
    await run("document.querySelector('[data-tab=alignment]').click()");
    assert.equal(await fieldVisible('WHISPER_CPP_TIMEOUT'), true, 'saved provider tuning is actually visible');
    await run("document.getElementById('changed_only').click()");
    assert.equal(await fieldVisible('KINDLE_POLL_SECONDS'), true);
    await run("document.getElementById('changed_only').click()");
    await run("document.querySelector('[data-tab=system]').click(); document.querySelector('[name=JOB_MAX_RETRIES]').value='4'");
    // Return the actual successful browser controls to the Flask test client.
    console.log(await run("JSON.stringify(Array.from(new FormData(document.querySelector('#settingsForm'))))"));
    ws.close();
}
main().then(() => { browser.kill(); }, error => {
    console.error(error);
    browser.kill();
    process.exitCode = 1;
});
