/* Shared contextual visibility for the two New UI settings forms. */
window.bbSettingContext = function (form, showAll, sectionSelector) {
    const source = document.getElementById('bb-setting-context');
    const selector = '.poll-row, .checkbox-wrapper, .form-group, .toggle-switch-wrapper, .section-header, .form-row, .setting-row';
    const fields = Array.from(form.querySelectorAll('input[name], select[name], textarea[name]'))
        .filter(field => !['hidden', 'button', 'submit', 'reset'].includes(field.type) &&
            !field.closest('[data-context-unavailable]'));
    const rows = new Map();
    const groups = new Map();
    const expanded = new Set();
    const temporary = new Set();
    const openedDetails = new Set();
    let flags = {};
    let state = {};
    try {
        flags = JSON.parse(source?.textContent || '{}') || {};
    } catch (error) {
        console.warn('Could not read setting context', error);
    }

    // Never hide a container that also contains unregistered or separately
    // managed controls. Unmatched or ambiguous fields remain visible.
    fields.forEach(field => {
        if (!Object.hasOwn(flags, field.name)) return;
        const row = field.closest(selector);
        if (!row || !form.contains(row)) return;
        const controls = fields.filter(candidate => row.contains(candidate));
        if (!controls.every(candidate => Object.hasOwn(flags, candidate.name))) return;
        if (controls.some(candidate => candidate.closest(selector) !== row)) return;
        if (rows.has(row)) return;
        const section = row.closest(sectionSelector);
        if (!section) return;
        row.dataset.contextRow = '';
        rows.set(row, {controls, section, originalHidden: row.hidden});
        if (!groups.has(section)) groups.set(section, []);
        groups.get(section).push(row);
    });

    function matches(field, query) {
        if (!query) return false;
        const row = field.closest(selector);
        const heading = field.closest(sectionSelector)?.querySelector('h2, h3');
        return (field.name + ' ' + (row?.textContent || '') + ' ' +
            Array.from(field.labels || [], label => label.textContent).join(' ')).toLocaleLowerCase().includes(query) ||
            (heading?.textContent || '').toLocaleLowerCase().includes(query);
    }

    function clearTemporary() {
        temporary.forEach(node => node.classList.remove('bb-context-revealed'));
        temporary.clear();
        openedDetails.forEach(node => { node.open = false; });
        openedDetails.clear();
    }

    function revealAncestors(field, dependencies = false) {
        for (let node = field.parentElement; node && node !== form; node = node.parentElement) {
            if (node.tagName === 'DETAILS' && !node.open) {
                node.open = true;
                openedDetails.add(node);
            }
            if (dependencies && (node.classList.contains('collapsed') ||
                node.classList.contains('dynamic-group'))) {
                node.classList.add('bb-context-revealed');
                temporary.add(node);
            }
        }
    }

    function changed(field) {
        if (field.closest(selector)?.classList.contains('is-changed')) return true;
        // The shared changed marker deliberately omits passwords. Include a
        // changed secret in search without adding a plaintext/reset affordance.
        return field.type === 'password' && typeof SETTING_DEFAULTS !== 'undefined' &&
            Object.hasOwn(SETTING_DEFAULTS, field.name) && !!field.value &&
            field.value !== String(SETTING_DEFAULTS[field.name]);
    }

    function invalid(field) {
        return field.getAttribute('aria-invalid') === 'true' ||
            field.classList.contains('is-invalid') ||
            (field.willValidate && !field.validity.valid);
    }

    function storedNondefault(field) {
        // Only use rendered admin defaults here, never override the reader's
        // independent service enable/disable controls. A hidden provider's
        // saved tuning must still be reachable without changing provider.
        if (form.id !== 'settingsForm' || typeof SETTING_DEFAULTS === 'undefined' ||
            !Object.hasOwn(SETTING_DEFAULTS, field.name)) return false;
        const expected = String(SETTING_DEFAULTS[field.name]);
        return field.type === 'checkbox'
            ? field.checked !== ['true', '1', 'yes', 'on'].includes(expected.toLowerCase())
            : field.value !== expected;
    }

    function effective(field) {
        if (invalid(field)) return {hidden: false, advanced: false};
        return flags[field.name];
    }

    const buttons = new Map();
    groups.forEach((sectionRows, section) => {
        if (!sectionRows.some(row => rows.get(row).controls.every(field => flags[field.name].advanced))) return;
        const body = section.querySelector(':scope > .section-body, :scope > .group-body') || section;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-secondary context-advanced-toggle';
        button.setAttribute('aria-expanded', 'false');
        button.addEventListener('click', () => {
            if (expanded.has(section)) expanded.delete(section);
            else expanded.add(section);
            refresh(state);
        });
        body.prepend(button);
        buttons.set(section, button);
    });

    function refresh(next = {}) {
        state = next;
        clearTemporary();
        const all = showAll?.getAttribute('aria-pressed') === 'true';
        const query = next.query || '';
        const target = next.field || '';
        const contextHidden = field => !!effective(field)?.hidden;
        const revealed = field => field.name === target || matches(field, query) ||
            (next.revealPage && contextHidden(field) &&
                field.closest('.tab-panel')?.dataset.panel === next.page) ||
            (next.changedOnly && changed(field));
        rows.forEach(({controls, section, originalHidden}, row) => {
            const contextual = controls.every(contextHidden);
            const advanced = controls.every(field => effective(field)?.advanced);
            const normal = !contextual && (!advanced || expanded.has(section));
            const explicit = controls.some(revealed);
            row.hidden = originalHidden || !(all || normal || explicit);
            if (!row.hidden) controls.forEach(field => revealAncestors(field, explicit || all ||
                invalid(field) || (!effective(field)?.hidden && !effective(field)?.advanced && storedNondefault(field))));
        });
        fields.filter(field => all || revealed(field)).forEach(field => revealAncestors(field, revealed(field)));
        buttons.forEach((button, section) => {
            const open = all || expanded.has(section);
            button.hidden = !groups.get(section).some(row => rows.get(row).controls.every(field =>
                effective(field)?.advanced && (all || !contextHidden(field))));
            button.setAttribute('aria-expanded', String(open));
            button.textContent = open ? source.dataset.simpleLabel : source.dataset.advancedLabel;
            button.disabled = all;
        });
        // Suppress empty legacy advanced disclosures only when all their
        // controls are safely managed.
        form.querySelectorAll('details').forEach(details => {
            const contained = fields.filter(field => details.contains(field));
            if (!contained.length || !contained.every(field => rows.has(field.closest(selector)))) return;
            details.dataset.contextDetails = '';
            details.hidden = contained.every(field => field.closest(selector).hidden);
        });
        const entirelyContextual = contained => contained.length > 0 && contained.every(field =>
            rows.has(field.closest(selector)) && contextHidden(field));
        if (form.id === 'settingsForm') {
            form.querySelectorAll('.tab-panel:not([data-panel="integrations"])').forEach(panel => {
                const contained = fields.filter(field => panel.contains(field));
                const hidden = entirelyContextual(contained);
                const link = Array.from(document.querySelectorAll('.settings-tab[data-tab]'))
                    .find(node => node.dataset.tab === panel.dataset.panel);
                if (link) link.hidden = hidden && !all;
                panel.querySelectorAll('.settings-section').forEach(section => {
                    const own = contained.filter(field => section.contains(field));
                    const irrelevant = entirelyContextual(own) || (hidden && !own.length);
                    const explicit = own.some(revealed) || (next.page === panel.dataset.panel && next.revealPage);
                    section.dataset.contextSection = '';
                    section.hidden = irrelevant && !all && !explicit;
                });
            });
        } else {
            // Service links and their gallery panels belong to Phase 4. Only
            // hide wholly contextual preference groups, not service actions.
            document.querySelectorAll('#integrations-navigation .settings-tab:not([data-integration])').forEach(link => {
                const section = document.getElementById(link.hash.slice(1));
                if (!section?.classList.contains('group')) return;
                const contained = fields.filter(field => section.contains(field));
                const hidden = entirelyContextual(contained);
                link.hidden = hidden && !all;
                section.classList.toggle('integration-context-hidden', hidden && !all && !contained.some(revealed));
            });
        }
    }

    form.addEventListener('invalid', event => {
        refresh({...state, field: event.target.name});
        if (form.id === 'settingsForm' && window.bbFocusSetting) window.bbFocusSetting(event.target.name);
        if (form.id === 'integrations-form' && window.bbFocusIntegration) window.bbFocusIntegration(event.target.name);
    }, true);
    return {refresh, fields, matches, changed, revealAncestors};
};

/* New-only Settings navigation; Classic's copied Settings handlers remain unchanged. */
(function () {
    'use strict';

    const contextForm = document.getElementById('settingsForm');
    if (!contextForm) return;
    const context = window.bbSettingContext(contextForm, document.getElementById('settings-show-all'), '.settings-section');
    context.refresh();
    let requestedField = '';
    try { requestedField = decodeURIComponent(location.hash.slice(1)); }
    catch (error) { requestedField = ''; }

    // The server supplies the connection-test key and saved placement on each link.
    const serviceTests = Object.fromEntries(
        Array.from(document.querySelectorAll('.settings-service-tab[data-svc]'),
            link => [link.dataset.svc, link.dataset.connectionKey])
    );
    const aliases = {
        integrations: 'audiobookshelf',
        general: 'audiobookshelf',
        reading_apps: 'audiobookshelf',
        trackers: 'hardcover',
        features: 'library',
        tools: 'maintenance'
    };
    const serviceNames = Object.keys(serviceTests);
    const pageNames = ['sync', 'library', 'alignment', 'ai', 'system', 'maintenance', 'users', 'logs', 'add_service'];
    let alignHealthLoaded = false;

    function defaultPage() {
        const first = document.querySelector('.settings-service-tab[data-placement="sidebar"]:not([hidden])');
        return first ? first.dataset.tab : 'add_service';
    }

    function selectedPage(name) {
        if (/^[A-Z][A-Z0-9_]*$/.test(name)) {
            const field = Array.from(document.querySelectorAll('#settingsForm [name]'))
                .find(function (node) { return node.name === name && node.type !== 'hidden'; });
            if (field) {
                const region = field.closest('[data-service-page]');
                if (region) return region.dataset.servicePage;
                const panel = field.closest('.tab-panel');
                if (panel) return panel.dataset.panel;
            }
        }
        const canonical = aliases[name] || name;
        return serviceNames.includes(canonical) || pageNames.includes(canonical)
            ? canonical : defaultPage();
    }

    function mountSettingsNavigation() {
        const menu = document.getElementById('settings-navigation');
        const rail = document.getElementById('settings-rail-slot');
        const mobile = document.getElementById('settings-mobile-slot');
        if (!menu || !rail || !mobile) return;
        const viewport = window.matchMedia('(max-width: 760px)');
        const move = function () {
            const target = viewport.matches ? mobile : rail;
            if (menu.parentElement !== target) target.appendChild(menu);
            keepSelectedMenuLinkInView();
        };
        move();
        if (viewport.addEventListener) viewport.addEventListener('change', move);
        else viewport.addListener(move);
    }

    function mountSectionToggle() {
        const slot = document.getElementById('settings-mobile-slot');
        const toggle = document.getElementById('settings-section-toggle');
        const menu = document.getElementById('settings-navigation');
        if (!slot || !toggle || !menu) return;
        const setOpen = function (open) {
            slot.classList.toggle('open', open);
            toggle.setAttribute('aria-expanded', String(open));
        };
        toggle.addEventListener('click', function () { setOpen(!slot.classList.contains('open')); });
        // Close on a section pick only: clearing the search box also calls showSettingsTab.
        menu.addEventListener('click', function (event) {
            if (event.target.closest('.settings-tab')) setOpen(false);
        });
    }

    function disableServiceHeaderCollapse() {
        document.querySelectorAll('.settings-section[data-svc]').forEach(function (section) {
            const head = section.querySelector(':scope > .section-header');
            if (!head) return;
            section.addEventListener('click', function (event) {
                if (head.contains(event.target) && !event.target.closest('.header-tail')) {
                    // Capture before the Classic-copied header click handler runs.
                    event.stopPropagation();
                }
            }, true);
        });
    }

    function keepSelectedMenuLinkInView() {
        const menu = document.querySelector('.settings-menu');
        const active = menu && menu.querySelector('.settings-tab.active');
        if (!active || menu.scrollHeight <= menu.clientHeight) return;
        const menuBounds = menu.getBoundingClientRect();
        const linkBounds = active.getBoundingClientRect();
        if (linkBounds.top < menuBounds.top) {
            menu.scrollTop -= menuBounds.top - linkBounds.top + 8;
        } else if (linkBounds.bottom > menuBounds.bottom) {
            menu.scrollTop += linkBounds.bottom - menuBounds.bottom + 8;
        }
    }

    function showSettingsTab(name, preserveFieldHash) {
        const main = document.querySelector('.settings-main');
        if (main && main.classList.contains('filtering')) {
            main.classList.remove('filtering');
            const search = document.getElementById('settings_search');
            const changed = document.getElementById('changed_only');
            if (search) search.value = '';
            if (changed) changed.checked = false;
            // The filter hid sections on every page; drop those overrides before showing one page.
            document.querySelectorAll('.settings-main .settings-section').forEach(function (section) {
                section.style.display = '';
            });
        }
        const page = selectedPage(name);
        context.refresh({field: preserveFieldHash ? name : '', page,
            revealPage: name === page && !preserveFieldHash &&
                !!document.querySelector('.settings-tab[data-tab="' + page + '"]')?.hidden});
        const servicePage = serviceNames.includes(page);
        document.querySelectorAll('.settings-tab').forEach(function (link) {
            const active = link.dataset.tab === page;
            link.classList.toggle('active', active);
            if (active) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        });
        const back = document.getElementById('settings-gallery-back');
        const serviceLink = servicePage && document.querySelector('.settings-service-tab[data-tab="' + page + '"]');
        if (back) back.hidden = !serviceLink || serviceLink.dataset.placement !== 'gallery';
        const current = document.getElementById('settings-section-current');
        const activeLabel = document.querySelector('.settings-tab.active .settings-tab-label');
        if (current && activeLabel) current.textContent = activeLabel.textContent;
        keepSelectedMenuLinkInView();
        document.querySelectorAll('.tab-panel').forEach(function (panel) {
            const active = panel.dataset.panel === (servicePage ? 'integrations' : page);
            panel.classList.toggle('active', active);
            panel.style.display = '';
        });
        document.querySelectorAll('.settings-section[data-service-page]').forEach(function (section) {
            section.style.display = section.dataset.servicePage === page ? '' : 'none';
        });
        const form = document.getElementById('settingsForm');
        if (form) form.style.display = (page === 'users' || page === 'logs') ? 'none' : '';
        const bar = document.querySelector('.submit-bar');
        // Maintenance has nothing to save (Classic hides the bar there too).
        if (bar) bar.style.display = (page === 'maintenance' || page === 'add_service') ? 'none' : '';
        const returnTab = document.getElementById('return_tab');
        if (returnTab) returnTab.value = page;
        const fragment = preserveFieldHash ? name : page;
        if (history.replaceState) history.replaceState(null, '', '#' + encodeURIComponent(fragment));
        else location.hash = encodeURIComponent(fragment);

        if (page === 'alignment' && !alignHealthLoaded) {
            alignHealthLoaded = true;
            if (typeof window.loadAlignmentHealth === 'function') window.loadAlignmentHealth();
        }
    }
    window.showSettingsTab = showSettingsTab;

    function focusServicePanel(page) {
        const section = document.querySelector('.settings-section[data-service-page="' + page + '"]');
        const heading = section && section.querySelector('.section-header h3');
        if (heading) {
            heading.tabIndex = -1;
            heading.focus();
        }
    }

    function mountServiceGallery() {
        const heading = document.getElementById('settings-gallery-heading');
        document.querySelectorAll('[data-gallery-tab]').forEach(function (entry) {
            entry.addEventListener('click', function () {
                showSettingsTab(entry.dataset.galleryTab);
                focusServicePanel(entry.dataset.galleryTab);
            });
        });
        const back = document.getElementById('settings-gallery-back');
        if (back) back.addEventListener('click', function () {
            const active = document.querySelector('.settings-service-tab.active');
            const section = active && document.querySelector('.settings-section[data-service-page="' + active.dataset.tab + '"]');
            // Restore only this service's saved form values; the shared dirty tracker
            // and change handlers keep other unsaved edits and dependent controls intact.
            if (section) section.querySelectorAll('[name]').forEach(function (field) {
                if (!initialFieldValues.has(field)) return;
                const saved = initialFieldValues.get(field);
                if (settingFieldValue(field) === saved) return;
                if (field.type === 'checkbox' || field.type === 'radio') field.checked = saved;
                else field.value = saved;
                field.dispatchEvent(new Event('input', { bubbles: true }));
                field.dispatchEvent(new Event('change', { bubbles: true }));
            });
            showSettingsTab('add_service');
            heading?.focus();
        });
        const add = document.querySelector('.settings-tab[data-tab="add_service"]');
        if (add) add.addEventListener('click', function () { heading?.focus(); });
        const showAll = document.getElementById('settings-show-all');
        if (showAll) showAll.addEventListener('click', function () {
            const reveal = showAll.getAttribute('aria-pressed') !== 'true';
            showAll.setAttribute('aria-pressed', String(reveal));
            document.querySelectorAll('.settings-service-tab[data-placement="gallery"]').forEach(function (link) {
                link.hidden = !reveal;
            });
            applySettingsFilter();
        });
    }

    function connectionState(section) {
        const header = section.querySelector(':scope > .section-header');
        const pill = header && header.querySelector('.pill');
        const enabled = header && header.querySelector('input[type="checkbox"]');
        const menu = document.querySelector('.settings-menu');
        const disabled = enabled && !enabled.checked;
        return {
            label: pill ? pill.textContent.trim() :
                (disabled ? menu.dataset.disabledLabel : menu.dataset.enabledLabel),
            state: disabled || (pill && pill.classList.contains('off')) ? 'off' : 'ok'
        };
    }

    function buildServiceNavigation() {
        document.querySelectorAll('.settings-service-tab[data-svc]').forEach(function (link) {
            const key = link.dataset.svc;
            const section = document.querySelector('.settings-section[data-service-page="' + key + '"]');
            if (!section) return;
            const status = link.querySelector('.next-connection-status');
            const refresh = function () {
                const state = connectionState(section);
                status.textContent = state.label;
                status.dataset.state = state.state;
            };
            refresh();
            const switcher = section.querySelector(':scope > .section-header input[type="checkbox"]');
            if (switcher) switcher.addEventListener('change', refresh);
            // Test sits in the service's own header so each page names the service once.
            const tail = section.querySelector(':scope > .section-header .header-tail');
            if (tail) {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'next-connection-test';
                button.textContent = document.querySelector('.settings-menu').dataset.testLabel;
                button.addEventListener('click', function () {
                    if (typeof window.testConnection === 'function') {
                        window.testConnection(serviceTests[key], button);
                    }
                });
                tail.prepend(button);
            }
        });
    }

    // Safari must not depend on Classic's non-standard implicit Window.event.
    window.bbNextFindShelves = function (evt, kind) {
        const watch = kind === 'watch';
        const button = evt.currentTarget;
        populateLibraryPicker({
            endpoint: watch ? '/api/watch-shelves' : '/api/booklore/shelves',
            button: button,
            inputName: watch ? 'ALL_APPS_SHELF_WATCH_NAME' : 'DEVICE_SYNC_EXCLUDED_SHELVES',
            selectId: watch ? 'booklore_watch_shelf_picker' : 'booklore_shelf_picker',
            statusId: watch ? 'booklore_watch_shelf_picker_status' : 'booklore_shelf_picker_status',
            emptyMessage: button.dataset.emptyMessage,
            labelBuilder: watch
                ? (shelf) => shelf.name
                : (shelf) => bbPlural(SHELF_BOOK_COUNT, shelf.count, { name: shelf.name }),
        });
    };

    function focusRequestedField(fieldName) {
        if (!/^[A-Z][A-Z0-9_]*$/.test(fieldName)) return false;
        const field = Array.from(document.querySelectorAll('#settingsForm [name]'))
            .find(function (node) { return node.name === fieldName && node.type !== 'hidden'; });
        if (!field) return false;
        showSettingsTab(fieldName, true);
        context.revealAncestors(field, true);
        document.getElementById('settings-mobile-slot')?.classList.remove('open');
        document.getElementById('settings-section-toggle')?.setAttribute('aria-expanded', 'false');
        field.scrollIntoView({ block: 'center' });
        field.classList.add('bb-search-setting-target');
        field.focus({ preventScroll: true });
        return true;
    }

    window.bbFocusSetting = focusRequestedField;

    function applySettingsFilter() {
        const main = document.querySelector('.settings-main');
        const search = document.getElementById('settings_search');
        const q = (search ? search.value : '').trim().toLocaleLowerCase();
        const changedOnly = document.getElementById('changed_only').checked;
        const filtering = !!q || changedOnly;
        main.classList.toggle('filtering', filtering);
        if (!filtering) {
            document.querySelectorAll('.settings-main .settings-section').forEach(function (section) {
                section.style.display = '';
            });
            const page = selectedPage((location.hash || '').slice(1));
            showSettingsTab(page);
            context.refresh({page});
            if (document.querySelector('.settings-tab[data-tab="' + page + '"]')?.hidden &&
                !serviceNames.includes(page)) showSettingsTab(defaultPage());
            return;
        }
        context.refresh({query: q, changedOnly});
        // Search spans every connection and category, without detaching form fields.
        document.querySelectorAll('.tab-panel').forEach(function (panel) {
            let matches = 0;
            panel.querySelectorAll('.settings-section').forEach(function (section) {
                const text = ((section.dataset.svc || '') + ' ' + section.textContent).toLocaleLowerCase();
                const fields = context.fields.filter(field => section.contains(field));
                const hit = (!q || text.includes(q) || fields.some(field => context.matches(field, q)))
                    && (!changedOnly || section.classList.contains('has-changed') || fields.some(context.changed));
                section.style.display = hit ? '' : 'none';
                if (!hit) return;
                matches += 1;
            });
            panel.style.display = matches ? 'block' : 'none';
        });
        const back = document.getElementById('settings-gallery-back');
        if (back) back.hidden = true;
        const form = document.getElementById('settingsForm');
        if (form) form.style.display = '';
        const bar = document.querySelector('.submit-bar');
        if (bar) bar.style.display = '';
    }
    window.applySettingsFilter = applySettingsFilter;

    document.addEventListener('DOMContentLoaded', function () {
        mountSettingsNavigation();
        mountSectionToggle();
        const search = document.getElementById('settings_search');
        search?.addEventListener('keydown', event => {
            if (event.key !== 'Enter') return;
            const q = search.value.trim().toLocaleLowerCase();
            const matching = context.fields.filter(field => context.matches(field, q));
            const field = matching.find(field => field.name.toLocaleLowerCase() === q) || matching[0];
            if (field) {
                event.preventDefault();
                focusRequestedField(field.name);
            }
        });
        disableServiceHeaderCollapse();
        buildServiceNavigation();
        mountServiceGallery();
        showSettingsTab(requestedField || defaultPage(),
            /^[A-Z][A-Z0-9_]*$/.test(requestedField));
        if (!focusRequestedField(requestedField) && requestedField && serviceNames.includes(selectedPage(requestedField))) {
            focusServicePanel(selectedPage(requestedField));
        }
        document.documentElement.classList.remove('bb-setting-context-pending');
        window.addEventListener('hashchange', function () {
            let fragment = '';
            try { fragment = decodeURIComponent(location.hash.slice(1)); }
            catch (error) { fragment = ''; }
            if (!focusRequestedField(fragment)) {
                showSettingsTab(fragment || defaultPage());
                const page = selectedPage(fragment);
                if (serviceNames.includes(page)) focusServicePanel(page);
            }
        });
    });
}());
