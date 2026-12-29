(function () {
    'use strict';
    // About this book: render cached text, or fetch it after first paint; stay hidden without text.
    function initBookAbout(section) {
        const text = section.querySelector('[data-about-text]');
        const toggle = section.querySelector('[data-about-toggle]');
        function show() {
            section.hidden = false;
            text.classList.add('is-clamped');
            if (text.scrollHeight > text.clientHeight + 1) {
                toggle.hidden = false;
            } else {
                text.classList.remove('is-clamped');
            }
        }
        toggle.addEventListener('click', function () {
            const open = toggle.getAttribute('aria-expanded') !== 'true';
            toggle.setAttribute('aria-expanded', String(open));
            text.classList.toggle('is-clamped', !open);
            toggle.textContent = open ? toggle.dataset.less : toggle.dataset.more;
        });
        if (!section.dataset.synopsisUrl) {
            if (text.textContent.trim()) show();
            return;
        }
        fetch(section.dataset.synopsisUrl).then(function (response) {
            return response.ok ? response.json() : null;
        }).then(function (data) {
            if (!data || !data.text) return;
            text.textContent = data.text;
            show();
        }).catch(function () {});
    }
    const about = document.querySelector('[data-book-about]');
    if (about) initBookAbout(about);
    // Story so far: shown once anything is ready; polls while the server is still reading the book.
    // The switch turns it on or off for this book; off, nothing is fetched or built.
    function initBookRecap(section) {
        const body = section.querySelector('[data-recap-body]');
        const toggle = section.querySelector('[data-recap-switch]');
        const offNote = section.querySelector('[data-recap-off-note]');
        const emptyNote = section.querySelector('[data-recap-empty-note]');
        const meta = section.querySelector('[data-recap-meta]');
        const text = section.querySelector('[data-recap-text]');
        const characters = section.querySelector('[data-recap-characters]');
        const parts = section.querySelector('[data-recap-parts]');
        let polls = 0;
        function render(data) {
            const building = data.state === 'building';
            if (!data.recap && !(data.parts || []).length && !(building && data.building)) {
                body.hidden = true;
                emptyNote.hidden = !toggle.checked;
                return false;
            }
            emptyNote.hidden = true;
            body.hidden = false;
            const notes = [];
            if (data.done) notes.push(bbT('Up to {pct}% of the book', { pct: Math.floor((data.through || 0) * 100) }));
            if (building && data.building) notes.push(bbT('Reading the book for your recap: part {done} of {total}…', { done: data.done, total: data.total }));
            meta.textContent = notes.join(' · ');
            text.replaceChildren();
            const status = data.building ? bbT('Your recap is still being written.') : bbT('Your recap is temporarily unavailable.');
            String(data.recap || ((data.parts || []).length ? status : '')).split(/\n+/).forEach(function (para) {
                if (!para.trim()) return;
                const p = document.createElement('p');
                p.textContent = para.trim();
                text.appendChild(p);
            });
            characters.replaceChildren();
            (data.characters || []).forEach(function (person) {
                const li = document.createElement('li');
                const name = document.createElement('strong');
                name.textContent = person.name;
                li.appendChild(name);
                if (person.role) {
                    const role = document.createElement('span');
                    role.className = 'book-recap-role';
                    role.textContent = person.role;
                    li.appendChild(role);
                }
                if (person.description) li.appendChild(document.createTextNode(' — ' + person.description));
                if ((person.connections || []).length) {
                    const ties = document.createElement('span');
                    ties.className = 'book-recap-ties';
                    ties.textContent = person.connections.join(' · ');
                    li.appendChild(ties);
                }
                characters.appendChild(li);
            });
            characters.parentElement.hidden = !characters.children.length;
            parts.replaceChildren();
            (data.parts || []).forEach(function (part) {
                const li = document.createElement('li');
                li.textContent = part.summary;
                parts.appendChild(li);
            });
            parts.parentElement.hidden = !parts.children.length;
            return building && data.building;
        }
        let generation = 0;
        function load() {
            const mine = generation;
            fetch(section.dataset.recapUrl, { credentials: 'same-origin' }).then(function (response) {
                return response.ok ? response.json() : null;
            }).then(function (data) {
                if (mine !== generation || !toggle.checked) return;
                if (data && render(data) && polls++ < 120) setTimeout(function () { if (mine === generation) load(); }, 20000);
            }).catch(function () {});
        }
        function show(on) {
            generation++;
            toggle.checked = on;
            toggle.setAttribute('aria-checked', String(on));
            offNote.hidden = on;
            body.hidden = true;
            emptyNote.hidden = true;
            if (on) { polls = 0; load(); }
        }
        toggle.addEventListener('change', async function () {
            const on = toggle.checked;
            toggle.disabled = true;
            try {
                const response = await fetch(section.dataset.recapSwitchUrl, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled: on }),
                });
                if (!response.ok) throw new Error(String(response.status));
                const data = await response.json();
                show(Boolean(data.enabled));
            } catch (error) {
                toggle.checked = !on;
                alert(bbT('Could not save. Try again.'));
            } finally {
                toggle.disabled = false;
            }
        });
        if (toggle.checked) load();
    }
    const recap = document.querySelector('[data-book-recap]');
    if (recap) initBookRecap(recap);
    document.querySelectorAll('[data-bookfusion-unlink]').forEach(function (button) {
        button.addEventListener('click', async function () {
            if (!confirm(bbT('Unlink BookFusion?'))) return;
            button.disabled = true;
            try {
                const response = await fetch('/api/bookfusion/link/' + encodeURIComponent(button.closest('[data-abs-id]').dataset.absId), {method: 'DELETE'});
                const data = await response.json();
                if (!response.ok) throw new Error(data.error || bbT('Link failed'));
                location.reload();
            } catch (error) {
                alert(error.message);
                button.disabled = false;
            }
        });
    });
    // Pair or unpair one Kindle document with this book (the same calls as Account → My Integrations).
    document.querySelectorAll('[data-kindle-link]').forEach(function (button) {
        button.addEventListener('click', async function () {
            const action = button.dataset.kindleLink;
            if (action === 'dismiss' && !confirm(bbT('Stop treating this Kindle document as this book? It stops syncing with it.'))) return;
            button.disabled = true;
            try {
                const response = await fetch('/api/kindle/links/' + encodeURIComponent(button.dataset.docId) + '/' + action,
                    {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
                const data = await response.json().catch(() => ({}));
                if (!response.ok || !data.ok) throw new Error(data.message || bbT('Could not change that Kindle book.'));
                location.reload();
            } catch (error) {
                alert(error.message);
                button.disabled = false;
            }
        });
    });
    // History: local times, the older entries, and going back to one of them.
    function initHistory(section) {
        const text = section.dataset;
        const result = section.querySelector('[data-history-result]');
        const lang = document.documentElement.lang || undefined;
        const noteKey = 'bb-history-result:' + text.restoreUrl;
        const labels = JSON.parse(text.labels || '{}');
        const names = function (apps) {
            return apps.map(function (app) { return labels[app.toLowerCase()] || app; }).join(', ');
        };
        const show = function (message) {
            result.textContent = message;
            result.hidden = false;
        };
        const midnight = function (date) { return new Date(date.getFullYear(), date.getMonth(), date.getDate()); };
        section.querySelectorAll('[data-history-time]').forEach(function (node) {
            const date = new Date(Number(node.dataset.historyTime) * 1000);
            const days = Math.round((midnight(date) - midnight(new Date())) / 86400000);
            const time = date.toLocaleTimeString(lang, {hour: 'numeric', minute: '2-digit'});
            let day = date.toLocaleDateString(lang, {month: 'short', day: 'numeric',
                year: date.getFullYear() === new Date().getFullYear() ? undefined : 'numeric'});
            if (days === 0 || days === -1) {
                day = new Intl.RelativeTimeFormat(lang, {numeric: 'auto'}).format(days, 'day');
                day = day.charAt(0).toLocaleUpperCase(lang) + day.slice(1);
            }
            node.dateTime = date.toISOString();
            node.title = date.toLocaleString(lang);
            node.textContent = day + ' ' + time;
        });
        const more = section.querySelector('[data-history-more]');
        more?.addEventListener('click', function () {
            const older = section.querySelectorAll('[data-history-entry][hidden]');
            older.forEach(function (row) { row.hidden = false; });
            more.remove();
            older[0]?.querySelector('button')?.focus();
        });
        // The page reloads after a restore, so what happened is carried over to it.
        try {
            const note = sessionStorage.getItem(noteKey);
            sessionStorage.removeItem(noteKey);
            if (note) {
                show(note);
                section.scrollIntoView();
            }
        } catch (error) { /* storage unavailable: the new entry in the list still shows it */ }
        section.addEventListener('click', async function (event) {
            const button = event.target.closest('[data-history-restore]');
            if (!button) return;
            const row = button.closest('[data-history-entry]');
            const place = row.querySelector('[data-history-place]').textContent;
            const when = row.querySelector('[data-history-time]').textContent;
            if (!confirm(window.bbFormat(text.confirm, {place: place, when: when}) + '\n\n' + text.advice)) return;
            const buttons = section.querySelectorAll('[data-history-restore]');
            buttons.forEach(function (other) { other.disabled = true; });
            show(text.working);
            try {
                const response = await fetch(text.restoreUrl, {method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({entry: Number(row.dataset.historyEntry),
                        recorded_at: Number(row.querySelector('[data-history-time]').dataset.historyTime)})});
                const data = await response.json().catch(function () { return {}; });
                if (!response.ok || !data.success) throw new Error(data.error || text.error);
                let note = window.bbFormat(text.done, {place: place, apps: names(data.moved)});
                if (data.failed.length) note += ' ' + window.bbFormat(text.partial, {apps: names(data.failed)});
                try { sessionStorage.setItem(noteKey, note); } catch (error) { /* shown by the list instead */ }
                location.reload();
            } catch (error) {
                show(error.message || text.error);
                buttons.forEach(function (other) { other.disabled = false; });
            }
        });
    }
    document.querySelectorAll('[data-history]').forEach(initHistory);
    // P3 can use ordinary book links: failure keeps their full-page destination.
    // The frame loads the fragment by URL (not srcdoc) so the shared actions' location.reload() refetches fresh state.
    window.openBookDrawer = function (url, trigger) {
        const dialog = document.createElement('dialog');
        dialog.className = 'book-drawer-host';
        dialog.setAttribute('aria-label', trigger?.textContent?.trim() || document.title);
        const frame = document.createElement('iframe');
        frame.title = trigger?.textContent?.trim() || document.title;
        // Safari paints a loading frame white; keep it hidden until the book page has drawn.
        frame.style.visibility = 'hidden';
        dialog.append(frame);
        document.body.append(dialog);
        const restore = trigger && trigger.isConnected ? trigger : document.activeElement;
        const close = function () {
            dialog.close(); dialog.remove();
            if (restore && restore.isConnected) {
                restore.focus();
                // Native dialog focus restoration can run after close() in Chrome/Safari.
                requestAnimationFrame(function () {
                    if (restore.isConnected) restore.focus({preventScroll: true});
                });
            }
        };
        dialog.addEventListener('cancel', function (event) { event.preventDefault(); close(); });
        dialog.addEventListener('click', function (event) { if (event.target === dialog) close(); });
        frame.addEventListener('load', function () {
            const doc = frame.contentDocument;
            // A 403/404/error answer has no drawer markup: fall back to the full page.
            if (!doc || !doc.querySelector('[data-book-close]')) { close(); location.assign(url); return; }
            frame.style.visibility = '';
            frame.contentWindow.addEventListener('pagehide', function () { frame.style.visibility = 'hidden'; });
            doc.querySelector('[data-book-close]')?.addEventListener('click', function (event) {
                event.preventDefault(); close();
            });
            doc.addEventListener('keydown', function (event) {
                if (event.key === 'Escape') { event.preventDefault(); close(); }
                if (event.key !== 'Tab') return;
                const items = Array.from(doc.querySelectorAll('a[href],button:not(:disabled),input,summary,[tabindex="0"]')).filter(node => node.getClientRects().length > 0 && node.tabIndex >= 0 && getComputedStyle(node).visibility !== 'hidden');
                const first = items[0], last = items[items.length - 1];
                if (event.shiftKey && doc.activeElement === first) { event.preventDefault(); last?.focus(); }
                else if (!event.shiftKey && doc.activeElement === last) { event.preventDefault(); first?.focus(); }
            });
            doc.querySelector('[data-book-close]')?.focus();
        });
        frame.src = url + (url.includes('?') ? '&' : '?') + 'fragment=1';
        dialog.showModal();
        dialog.tabIndex = -1;
        dialog.focus();
    };
})();
