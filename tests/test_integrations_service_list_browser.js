/* Browser smoke test against personal integration HTML rendered by the Flask test client.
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

async function until(fn) {
    for (let i = 0; i < 100; i++) {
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

    const ready = () => until(() => run("document.readyState === 'complete' && !!document.querySelector('#integrations-form')"));
    const visibleCount = () => run("Array.from(document.querySelectorAll('.settings-service-tab')).filter(e => !e.hidden).length");
    const bookOrbit = "document.querySelector('[data-integration=\"BookOrbit\"]')";
    const hardcover = "document.querySelector('[data-integration=\"Hardcover\"]')";
    await call('Emulation.setDeviceMetricsOverride', {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
    await call('Page.navigate', {url: base + '/account/integrations'});
    await ready();
    assert.equal(await visibleCount(), 0);
    assert.equal(await run("document.querySelector('[data-integration=\"KOReader / KoSync\"]') === null"), true);
    const initial = await run("JSON.stringify(Array.from(new FormData(document.getElementById('integrations-form'))))");
    const rowHidden = key => run(`document.querySelector('[name=${key}]').closest('[data-context-row]').hidden`);
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), true);
    const bookmarkGroup = "document.querySelector('[name=EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK]').closest('.group')";
    const bookmarkLink = `Array.from(document.querySelectorAll('#integrations-navigation .settings-tab')).find(link => link.hash.slice(1) === ${bookmarkGroup}.id)`;
    assert.equal(await run(bookmarkLink + '.hidden'), true);
    assert.equal(await run(bookmarkGroup + '.getClientRects().length'), 0);
    await run("document.getElementById('integrations-search').value='EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'; document.getElementById('integrations-search').dispatchEvent(new Event('input',{bubbles:true}))");
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), false);
    assert.equal(await run(bookmarkGroup + '.getClientRects().length > 0'), true);
    await run("document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').click(); document.getElementById('integrations-search').value=''; document.getElementById('integrations-search').dispatchEvent(new Event('input',{bubbles:true}))");
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), true);
    assert.equal(await run("document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').checked"), true);
    await run("document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').click()");
    assert.equal(await run("window.BB_SEARCH_CATALOG.maySearchSettings"), false);
    await run("document.getElementById('bb-search-open').click(); document.getElementById('bb-search-input').value='EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'; document.getElementById('bb-search-input').dispatchEvent(new Event('input',{bubbles:true}))");
    await until(() => run("Array.from(document.querySelectorAll('#bb-search-results button')).some(e => e.textContent.includes('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'))"));
    await run("Array.from(document.querySelectorAll('#bb-search-results button')).find(e => e.textContent.includes('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK')).click()");
    await until(() => run("document.activeElement.name === 'EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'"));
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), false);
    await run("location.hash='integrations-prefs'");
    await until(() => rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'));
    const panel = await run(bookOrbit + ".hash.slice(1)");
    const open = "document.querySelector('[data-gallery-integration=\"" + panel.split('-').at(-1) + "\"]').click()";
    await run(open);
    assert.equal(await run("document.activeElement.closest('[data-integration-panel]').id"), panel);
    assert.equal(await visibleCount(), 0);
    await run("document.querySelector('[name=BOOKORBIT_ENABLED]').click(); document.querySelector('[name=BOOKORBIT_USER]').value='unsaved'; document.querySelector('[name=BOOKORBIT_RESET_MODE]').value='progress'; document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').click()");
    await run("document.querySelector('#" + panel + " [data-cancel-integration]').click()");
    assert.equal(await run("document.activeElement.closest('section').id"), 'add-integration');
    assert.equal(await run("document.getElementById('" + panel + "').hidden"), true);
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_ENABLED]').checked"), false);
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_USER]').value"), 'saved-login');
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_RESET_MODE]').value"), 'state');
    assert.equal(await run("document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').checked"), true);
    await run("document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').click()");
    assert.equal(await run("JSON.stringify(Array.from(new FormData(document.getElementById('integrations-form'))))"), initial);
    await run("document.getElementById('integrations-show-all').click()");
    assert.equal(await run(bookmarkLink + '.hidden'), false);
    assert.equal(await run(bookmarkGroup + '.getClientRects().length > 0'), true);
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), false);
    assert.equal(await run("document.querySelector('[name=BOOKORBIT_RESET_MODE]').closest('details').open"), true);
    assert.equal(await run(bookOrbit + ".hidden"), false);
    assert.equal(await run(hardcover + ".hidden"), false);
    assert.equal(await run("document.querySelector('[data-integration=\"KOReader / KoSync\"]') === null"), true);
    await run(bookOrbit + ".click()");
    assert.equal(await run("document.getElementById('" + panel + "').hidden"), false);
    const origin = await run("performance.timeOrigin");
    await call('Page.reload');
    await until(() => run("performance.timeOrigin !== " + origin + " && document.readyState === 'complete' && !!document.querySelector('#integrations-form')"));
    assert.equal(await visibleCount(), 0);
    assert.equal(await rowHidden('EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK'), true);
    assert.equal(await run("document.getElementById('" + panel + "').hidden"), false);
    assert.equal(await run("document.querySelector('[data-gallery-integration=\"" + panel.split('-').at(-1) + "\"]') !== null"), true);
    await call('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
    await until(() => run("document.getElementById('integrations-navigation').parentElement.id === 'integrations-mobile-slot'"));
    await run("document.getElementById('integrations-section-toggle').click()");
    assert.equal(await run("document.querySelector('a[href=\"#add-integration\"]').getClientRects().length > 0"), true);
    await run("document.querySelector('a[href=\"#add-integration\"]').click()");
    assert.equal(await run("document.activeElement.closest('section').id"), 'add-integration');
    await run(open);
    assert.equal(await run("document.activeElement.closest('[data-integration-panel]').id"), panel);
    await run("document.querySelector('#" + panel + " [data-cancel-integration]').click(); document.querySelector('[name=HIGHLIGHTS_EXPORT_ENABLED]').click()");
    console.log(await run("JSON.stringify(Array.from(new FormData(document.getElementById('integrations-form'))))"));
    ws.close();
}
main().then(() => { browser.kill(); }, error => {
    console.error(error);
    browser.kill();
    process.exitCode = 1;
});
