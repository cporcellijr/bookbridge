/* Personal integration placement is saved by the server, never by navigation. */
(function () {
    'use strict';
    const menu = document.querySelector('#integrations-navigation .settings-menu');
    const form = document.getElementById('integrations-form');
    if (!menu || !form) return;

    const links = Array.from(menu.querySelectorAll('.settings-tab[href^="#"]'));
    const targets = new Map(links.map(link => [link.hash.slice(1), link]));
    const gallery = document.getElementById('add-integration');
    const panels = Array.from(form.querySelectorAll('[data-integration-panel="gallery"]'));
    const showAll = document.getElementById('integrations-show-all');
    const context = window.bbSettingContext(form, showAll, '.group');
    const search = document.getElementById('integrations-search');
    const saved = new Map();
    const isToggle = field => field.type === 'checkbox' || field.type === 'radio';
    const value = field => isToggle(field) ? field.checked : field.value;
    panels.forEach(panel => panel.querySelectorAll('[name]').forEach(field => saved.set(field, value(field))));
    form.addEventListener('integrations-saved', event => {
        if (saved.has(event.target)) saved.set(event.target, value(event.target));
    });

    function activate(id) {
        links.forEach(link => link.classList.toggle('active', link === targets.get(id) && !link.hidden));
    }

    function clearSearch() {
        if (search) search.value = '';
        form.querySelectorAll('.integration-search-hidden').forEach(section =>
            section.classList.remove('integration-search-hidden'));
        gallery.hidden = false;
    }

    function openSection(id, focus = true, field = '') {
        if (!targets.has(id)) return;
        const section = document.getElementById(id);
        if (!section || section.classList.contains('group--off')) return;
        clearSearch();
        panels.forEach(panel => { panel.hidden = panel !== section; });
        context.refresh({field});
        activate(id);
        if (focus) {
            const heading = section.querySelector('h2') || section;
            heading.tabIndex = -1;
            heading.focus({preventScroll: true});
        }
        section.scrollIntoView({block: 'start'});
    }

    function focusIntegration(fieldName) {
        const field = context.fields.find(node => node.name === fieldName && !node.disabled);
        if (!field) return false;
        const section = field.closest('.group');
        const id = section?.querySelector('#integrations-prefs') ? 'integrations-prefs' : section?.id;
        if (!id || !targets.has(id)) return false;
        openSection(id, false, fieldName);
        setMobileOpen(false);
        history.replaceState(null, '', '#' + encodeURIComponent(fieldName));
        field.scrollIntoView({block: 'center'});
        field.focus({preventScroll: true});
        return true;
    }
    window.bbFocusIntegration = focusIntegration;

    function fromHash(focus = true) {
        let fragment = '';
        try { fragment = decodeURIComponent(location.hash.slice(1)); }
        catch (error) { /* malformed fragment */ }
        if (!focusIntegration(fragment)) openSection(fragment || 'integrations-prefs', focus);
    }

    function applySearch() {
        const query = search.value.trim().toLocaleLowerCase();
        if (!query) {
            // Clearing a search restores normal visibility, not a temporary field reveal.
            const hash = location.hash.slice(1);
            openSection(targets.has(hash) ? hash : 'integrations-prefs', false);
            return;
        }
        context.refresh({query});
        form.querySelectorAll('.group[id^="integration-group-"]').forEach(section => {
            const hit = context.fields.some(field => section.contains(field) && context.matches(field, query));
            section.classList.toggle('integration-search-hidden', !hit);
            if (panels.includes(section)) section.hidden = !hit;
        });
        gallery.hidden = true;
    }

    search?.addEventListener('input', applySearch);
    search?.addEventListener('keydown', event => {
        if (event.key !== 'Enter') return;
        const query = search.value.trim().toLocaleLowerCase();
        const hits = context.fields.filter(field => !field.disabled && context.matches(field, query));
        const field = hits.find(field => field.name.toLocaleLowerCase() === query) || hits[0];
        if (field) {
            event.preventDefault();
            focusIntegration(field.name);
        }
    });

    function navigate(id) {
        history.replaceState(null, '', '#' + id);
        openSection(id);
    }

    links.forEach(link => link.addEventListener('click', event => {
        event.preventDefault();
        setMobileOpen(false);
        navigate(link.hash.slice(1));
    }));

    gallery.querySelectorAll('[data-gallery-integration]').forEach(entry => {
        entry.addEventListener('click', () => navigate('integration-group-' + entry.dataset.galleryIntegration));
    });
    form.querySelectorAll('[data-cancel-integration]').forEach(button => {
        button.addEventListener('click', () => {
            const panel = button.closest('[data-integration-panel]');
            panel.querySelectorAll('[name]').forEach(field => {
                if (!saved.has(field) || value(field) === saved.get(field)) return;
                if (isToggle(field)) field.checked = saved.get(field);
                else field.value = saved.get(field);
                field.dispatchEvent(new Event('input', {bubbles: true}));
                field.dispatchEvent(new Event('change', {bubbles: true}));
            });
            navigate('add-integration');
        });
    });

    showAll.addEventListener('click', () => {
        const reveal = showAll.getAttribute('aria-pressed') !== 'true';
        showAll.setAttribute('aria-pressed', String(reveal));
        links.filter(link => link.dataset.placement === 'gallery').forEach(link => {
            link.hidden = !reveal;
        });
        if (search?.value.trim()) applySearch();
        else context.refresh();
        activate(location.hash.slice(1) || 'integrations-prefs');
    });

    // Move the single navigation menu, rather than duplicating links on phones.
    const navigation = document.getElementById('integrations-navigation');
    const rail = document.getElementById('integrations-rail-slot');
    const mobile = document.getElementById('integrations-mobile-slot');
    const toggle = document.getElementById('integrations-section-toggle');
    const viewport = window.matchMedia('(max-width: 760px)');
    function setMobileOpen(open) {
        mobile.classList.toggle('open', open);
        toggle.setAttribute('aria-expanded', String(open));
    }
    function moveMenu() {
        const target = viewport.matches ? mobile : rail;
        if (navigation.parentElement !== target) target.appendChild(navigation);
    }
    moveMenu();
    if (viewport.addEventListener) viewport.addEventListener('change', moveMenu);
    else viewport.addListener(moveMenu);
    toggle.addEventListener('click', () => setMobileOpen(!mobile.classList.contains('open')));

    // Scroll tracking keeps the existing account-page navigation behavior.
    if ('IntersectionObserver' in window) {
        const visible = new Set();
        const observer = new IntersectionObserver(entries => {
            entries.forEach(entry => {
                if (entry.isIntersecting) visible.add(entry.target);
                else visible.delete(entry.target);
            });
            const current = Array.from(visible).filter(section => !section.hidden)
                .sort((a, b) => Math.abs(a.getBoundingClientRect().top - 90) -
                    Math.abs(b.getBoundingClientRect().top - 90))[0];
            if (current) activate(current.id);
        }, {rootMargin: '-80px 0px -45% 0px'});
        targets.forEach((link, id) => {
            const section = document.getElementById(id);
            if (section) observer.observe(section);
        });
    }
    context.refresh();
    if (location.hash) fromHash();
    document.documentElement.classList.remove('bb-setting-context-pending');
    window.addEventListener('hashchange', () => fromHash());
}());
