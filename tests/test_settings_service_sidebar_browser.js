/* Browser smoke test against Settings HTML rendered by the Flask test client.
 * No live BookBridge service is contacted. Node 24 supplies WebSocket.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const [chrome, profile, base] = process.argv.slice(2);
const browser = spawn(chrome, ['--headless=new', '--disable-gpu', '--no-first-run',
    '--disable-background-networking', '--no-default-browser-check',
    '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'],
    { stdio: 'ignore' });
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

async function until(fn) {
    for (let i = 0; i < 100; i++) {
        try { const value = await fn(); if (value) return value; } catch (error) { /* navigating */ }
        await sleep(100);
    }
    throw new Error('Browser condition timed out');
}

async function main() {
    const port = await until(() => {
        const file = path.join(profile, 'DevToolsActivePort');
        return fs.existsSync(file) && fs.readFileSync(file, 'utf8').split('\n')[0].trim();
    });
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
    const origin = await run("performance.timeOrigin");
    await call('Page.reload');
    await until(() => run("document.readyState === 'complete' && performance.timeOrigin !== " + origin + " && !!document.querySelector('.next-connection-test')"));
    assert.equal(await visibleCount(), 0);
    assert.equal(await active(), 'add_service');
    // Exercise the global settings search, which indexes hidden form fields.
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
    await call('Page.navigate', {url: base + '/settings?canonical=1'});
    await until(() => run("location.search === '?canonical=1' && document.readyState === 'complete' && !!document.querySelector('.next-connection-test')"));
    assert.equal(await visibleCount(), 0);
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
