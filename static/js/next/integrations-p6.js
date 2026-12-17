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

    function openSection(id, focus = true) {
        if (!targets.has(id)) return;
        const section = document.getElementById(id);
        if (!section || section.classList.contains('group--off')) return;
        panels.forEach(panel => { panel.hidden = panel !== section; });
        activate(id);
        if (focus) {
            const heading = section.querySelector('h2') || section;
            heading.tabIndex = -1;
            heading.focus({preventScroll: true});
        }
        section.scrollIntoView({block: 'start'});
    }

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
    if (location.hash) openSection(location.hash.slice(1));
    window.addEventListener('hashchange', () => openSection(location.hash.slice(1)));
}());
