"""P6 New settings and accounts: Classic routing, form parity, access, and script drift."""
import os
import re
import shutil
import tempfile
import unittest
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from flask.signals import template_rendered

ROOT = Path(__file__).resolve().parent.parent
PAGES = ("settings", "account", "account_integrations", "admin_users", "admin_user_integrations")


class Fields(HTMLParser):
    """Collect every submitted form name and its control type, including hidden fields,
    plus what a save would send: input values, checkbox/radio state and selected options."""

    def __init__(self):
        super().__init__()
        self.fields = Counter()
        self.values = Counter()
        self._select = None
        self._textarea = None
        self._text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("input", "select", "textarea") and attrs.get("name"):
            name, disabled = attrs["name"], "disabled" in attrs
            kind = (attrs.get("type") or ("text" if tag == "input" else tag)).lower()
            self.fields[(name, kind)] += 1
            if tag == "input":
                ticked = kind in ("checkbox", "radio")
                state = "checked" in attrs if ticked else attrs.get("value", "")
                self.values[(name, kind, attrs.get("value") if ticked else None, str(state), disabled)] += 1
            self._select = (name, disabled) if tag == "select" else None
            self._textarea = (name, disabled) if tag == "textarea" else None
            self._text = []
        elif tag == "option" and self._select and "selected" in attrs:
            self.values[(self._select[0], "select", None, attrs.get("value", ""), self._select[1])] += 1

    def handle_data(self, data):
        if self._textarea:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "select":
            self._select = None
        elif tag == "textarea" and self._textarea:
            name, disabled = self._textarea
            self.values[(name, "textarea", None, "".join(self._text), disabled)] += 1
            self._textarea = None


class TestP6Sources(unittest.TestCase):
    def test_all_classic_page_scripts_are_copied_verbatim(self):
        for page in PAGES:
            with self.subTest(page=page):
                original = (ROOT / "templates" / f"{page}.html").read_text(encoding="utf-8")
                partial = (ROOT / "templates" / "next" / f"_{page}_scripts.html").read_text(encoding="utf-8")
                if not partial.strip():
                    self.assertNotIn('<script', original)
                    continue
                include = '{% include "next/_' + page + '_scripts.html" %}'
                new = (ROOT / "templates" / "next" / f"{page}.html").read_text(encoding="utf-8")
                self.assertEqual(original.count(include), 1)
                self.assertEqual(new.count(include), 1)
                self.assertNotIn('<script', original)

    def test_new_templates_preserve_classic_targets_and_forms(self):
        import re
        for page in PAGES:
            with self.subTest(page=page):
                old = (ROOT / "templates" / f"{page}.html").read_text(encoding="utf-8")
                new = (ROOT / "templates" / "next" / f"{page}.html").read_text(encoding="utf-8")
                script = (ROOT / "templates" / "next" / f"_{page}_scripts.html").read_text(encoding="utf-8")
                old += '\n' + script
                self.assertIn('{% extends "next/base.html" %}', new)
                if page == "account":
                    # P15h intentionally moved New's Display forms to /account/display.
                    self.assertIn("account_display_page", new)
                    self.assertNotIn('id="account-display"', new)
                    continue
                for pattern in (r'fetch\s*\(', r'href="/[^"]*', r'action="/[^"]*', r'url_for\('):
                    old_tokens = Counter(re.findall(pattern, old))
                    new_tokens = Counter(re.findall(pattern, new + script))
                    self.assertEqual(old_tokens - new_tokens, Counter(), (page, pattern))

    def test_existing_features_and_safari_css_are_kept(self):
        page = "".join((ROOT / "templates" / n).read_text(encoding="utf-8") for n in ("next/settings.html", "next/_settings_styles.html", "next/_settings_form.html"))
        partial = (ROOT / "templates" / "next/_settings_scripts.html").read_text(encoding="utf-8")
        extras = (ROOT / "static/js/next/settings-p6.js").read_text(encoding="utf-8")
        css = (ROOT / "static/css/next-p6.css").read_text(encoding="utf-8")
        for marker in ("settings_search", "changed_only", "submit-bar", "restart-badge", "settingsForm",
                       "/api/booklore/shelves", "/api/watch-shelves", "repoint",
                       "data-panel=\"maintenance\"", "data-panel=\"users\""):
            self.assertIn(marker, page + partial)
        self.assertIn("data-panel=\"logs\"", page)
        self.assertIn("testConnection", extras)
        self.assertIn("showSettingsTab", partial)
        self.assertIn("backdrop-filter", css)
        self.assertNotIn("-webkit-line-clamp", css)


class TestP6RenderedRoutes(unittest.TestCase):
    def setUp(self):
        self._old_env = dict(os.environ)
        self.temp = tempfile.mkdtemp(prefix="bookbridge-p6-")
        os.environ.update({
            "DATA_DIR": self.temp,
            "BOOKS_DIR": self.temp,
            "TEMPLATE_DIR": str(ROOT / "templates"),
            "STATIC_DIR": str(ROOT / "static"),
        })
        from tests.test_webserver import MockContainer
        from src.db.database_service import DatabaseService
        import src.db.migration_utils
        from src.web_server import create_app
        import src.web_server as web_module
        # create_app rebinds web_server globals (database, dirs, synchronous tasks); restore them in tearDown.
        self._web_globals = dict(vars(web_module))

        self.db = DatabaseService(os.path.join(self.temp, "p6.db"))
        self.admin = self.db.create_user("p6-admin", "testpassword", role="admin")
        self.reader = self.db.create_user("p6-reader", "testpassword", role="user")
        self.mock = MockContainer()
        self.mock.mock_database_service = self.db
        for method, folder in (("data_dir", "data"), ("books_dir", "books"), ("epub_cache_dir", "epub-cache")):
            path = Path(self.temp) / folder
            path.mkdir()
            setattr(self.mock, method, lambda p=path: p)
        self.original_init = src.db.migration_utils.initialize_database
        src.db.migration_utils.initialize_database = lambda _data_dir: self.db
        self.app, _ = create_app(test_container=self.mock)
        self.app.config.update(TESTING=True, LOGIN_DISABLED=False)
        self.client = self.app.test_client()

    def tearDown(self):
        import src.db.migration_utils
        src.db.migration_utils.initialize_database = self.original_init
        self.db.db_manager.close()
        import src.web_server as web_module
        web_globals = vars(web_module)
        for key in set(web_globals) - set(self._web_globals):
            del web_globals[key]
        web_globals.update(self._web_globals)
        os.environ.clear()
        os.environ.update(self._old_env)
        shutil.rmtree(self.temp, ignore_errors=True)

    def login(self, username):
        resp = self.client.post("/login", data={"username": username, "password": "testpassword"})
        self.assertEqual(resp.status_code, 302)
        self.app.jinja_env.cache.clear()

    def get_pages(self, user, mode):
        self.client.get("/logout")
        self.db.set_user_credential(user.id, "UI_MODE", mode)
        self.login(user.username)
        paths = ["/account", "/account/integrations"]
        if user.role == "admin":
            paths += ["/settings", "/admin/users", f"/admin/users/{self.reader.id}/integrations"]
        results = {}
        for path in paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path + ": " + response.get_data(as_text=True)[:160])
            results[path] = response.get_data(as_text=True)
        return results

    def test_every_touched_route_uses_classic_by_default_and_new_by_choice(self):
        def inspect(user, mode):
            observed = []
            def capture(_sender, template, **_kwargs):
                observed.append(template.name)
            template_rendered.connect(capture, self.app)
            try:
                self.get_pages(user, mode)
                return observed
            finally:
                template_rendered.disconnect(capture, self.app)
        for user in (self.admin, self.reader):
            old = inspect(user, "classic")
            new = inspect(user, "new")
            expected = ["account.html", "account_integrations.html"]
            if user.role == "admin":
                expected += ["settings.html", "admin_users.html", "admin_user_integrations.html"]
            for page in expected:
                self.assertIn(page, old)
                self.assertNotIn("next/" + page, old)
                self.assertIn("next/" + page, new)

    def test_all_form_name_and_type_counts_match_rendered_classic_and_new(self):
        for user in (self.admin, self.reader):
            classic = self.get_pages(user, "classic")
            modern = self.get_pages(user, "new")
            for url in classic:
                with self.subTest(role=user.role, url=url):
                    old_fields, new_fields = Fields(), Fields()
                    old_fields.feed(classic[url])
                    new_fields.feed(modern[url])
                    if url == "/account":
                        # The Classic-only Display card no longer has a New Account counterpart.
                        excluded = {"SERIES_SHOW_CURRENT_BOOK_DETAIL", "csrf_token"}
                        classic_non_display = Counter({k: v for k, v in old_fields.fields.items() if k[0] not in excluded})
                        new_non_display = Counter({k: v for k, v in new_fields.fields.items() if k[0] not in excluded})
                        self.assertEqual(classic_non_display, new_non_display)
                    else:
                        self.assertEqual(old_fields.fields, new_fields.fields)

    def test_classic_and_new_forms_would_save_the_same_values(self):
        """A save from New must send exactly what Classic sends, so seed every setting with a
        distinctive value and compare the rendered values, ticks and selections."""
        from src.utils.config_loader import ALL_SETTINGS
        paths = {"DATA_DIR", "BOOKS_DIR", "AUDIOBOOKS_DIR", "STORYTELLER_LIBRARY_DIR", "STORYTELLER_ASSETS_DIR",
                 "EXTRA_EBOOK_DIRS", "CALIBRE_LIBRARY_PATH", "TZ", "LOG_LEVEL"}
        seeded = {key: ("true" if key.endswith(("_ENABLED", "_SYNC")) else "v-" + key.lower())
                  for key in ALL_SETTINGS if key not in paths}
        with patch.dict(os.environ, seeded):
            for user in (self.admin, self.reader):
                classic = self.get_pages(user, "classic")
                modern = self.get_pages(user, "new")
                for url in classic:
                    with self.subTest(role=user.role, url=url):
                        old_fields, new_fields = Fields(), Fields()
                        old_fields.feed(classic[url])
                        new_fields.feed(modern[url])
                        if url == "/account":
                            excluded = {"SERIES_SHOW_CURRENT_BOOK_DETAIL", "csrf_token"}
                            shared_values = Counter({k: n for k, n in new_fields.values.items() if k[0] not in excluded})
                            old_values = Counter({k: n for k, n in old_fields.values.items() if k[0] not in excluded})
                            self.assertEqual(old_values, shared_values)
                        else:
                            self.assertEqual(old_fields.values, new_fields.values)
                        if url == "/settings":
                            self.assertGreater(sum(n for k, n in old_fields.values.items() if k[3].startswith("v-")), 50)

    def test_value_parser_sees_checkbox_values_textarea_text_and_disabled_controls(self):
        """Each of these changes what a form submits, so the parity test must tell them apart."""
        def values(markup):
            fields = Fields()
            fields.feed(markup)
            return fields.values
        for a, b in (('<input type="checkbox" name="K" value="on" checked>', '<input type="checkbox" name="K" value="false" checked>'),
                     ('<textarea name="K">one</textarea>', '<textarea name="K">two</textarea>'),
                     ('<input name="K" value="x">', '<input name="K" value="x" disabled>'),
                     ('<select name="K"><option value="a" selected></select>', '<select name="K" disabled><option value="a" selected></select>')):
            with self.subTest(a=a):
                self.assertNotEqual(values(a), values(b))

    def test_no_admin_access_or_foreign_credentials_for_reader(self):
        self.db.set_user_credential(self.reader.id, "UI_MODE", "new")
        self.login(self.reader.username)
        for path in ("/settings", "/admin/users", f"/admin/users/{self.admin.id}/integrations"):
            with self.subTest(path=path):
                self.assertIn(self.client.get(path).status_code, (302, 403))
        personal = self.client.get("/account/integrations")
        self.assertEqual(personal.status_code, 200)
        self.assertNotIn('action="/admin/users/', personal.get_data(as_text=True))

    def test_login_and_setup_remain_classic(self):
        source = (ROOT / "src/web_server.py").read_text(encoding="utf-8")
        login_source = (ROOT / "src/web/routes/login.py").read_text(encoding="utf-8")
        self.assertIn("return web.render_template('setup.html', error=error)", login_source)
        for path in sorted((ROOT / "src/web/routes").glob("*.py")):
            self.assertNotIn("next/setup.html", path.read_text(encoding="utf-8"), path.name)
        self.assertNotIn("next/setup.html", source)
        self.assertFalse((ROOT / "templates/next/setup.html").exists())
        self.db.set_user_credential(self.reader.id, "UI_MODE", "new")
        self.login(self.reader.username)
        self.client.get("/logout")
        observed = []
        def capture(_sender, template, **_kwargs):
            observed.append(template.name)
        template_rendered.connect(capture, self.app)
        try:
            self.assertEqual(self.client.get("/login").status_code, 200)
            self.assertIn("login.html", observed)
            self.assertNotIn("next/login.html", observed)
        finally:
            template_rendered.disconnect(capture, self.app)


    # P13 rendered navigation and Classic isolation guards.
    def _new_html(self, path):
        self.db.set_user_credential(self.admin.id, "UI_MODE", "new")
        self.login(self.admin.username)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_settings_rail_replaces_main_navigation_and_other_pages_keep_it(self):
        settings = self._new_html('/settings')
        rail = settings.split('<aside class="rail rail-settings"', 1)[1].split('<div class="rail-foot">', 1)[0]
        self.assertIn('aria-label="Back to Library"', rail)
        self.assertIn('id="settings_search"', rail)
        self.assertIn('class="settings-menu"', rail)
        self.assertIn('id="settings-navigation"', rail)
        self.assertNotIn('class="rail-nav"', rail)
        for link in ('href="/stats"', 'href="/settings"'):
            self.assertNotIn(link, rail)
        # The only Logs link is the Settings menu entry that opens the Logs page.
        self.assertEqual(rail.count('href="/logs"'),
                         rail.count('href="/logs" class="settings-tab" data-tab="logs"'))
        library = self.client.get('/').get_data(as_text=True)
        self.assertIn('class="rail-nav"', library)
        self.assertIn('href="/stats"', library)
        self.assertNotIn('class="settings-menu"', library)

    def test_settings_single_menu_and_full_width_content_with_legends(self):
        markup = self._new_html('/settings')
        for identifier in ('settings_search', 'changed_only', 'settings-navigation', 'settings-mobile-slot'):
            self.assertEqual(len(re.findall(r'id="' + identifier + r'"', markup)), 1, identifier)
        self.assertEqual(markup.count('class="settings-menu"'), 1)
        self.assertNotIn('class="settings-sidebar"', markup)
        self.assertIn('class="settings-legends"', markup)
        self.assertLess(markup.index('class="settings-legends"'), markup.index('class="settings-layout"'))
        self.assertIn('Press Ctrl K to jump to any setting', markup)
        self.assertIn('class="rail-foot"', markup)
        self.assertNotIn('interface-switch-rail', markup)

    def test_new_service_headers_do_not_offer_manual_collapse(self):
        markup = self._new_html('/settings')
        self.assertNotIn('class="svc-chev"', markup)
        self.assertIn('id="toggle_abs"', markup)
        self.assertIn('id="abs_body"', markup)
        self.assertIn('class="header-tail"', markup)
        js = (ROOT / 'static/js/next/settings-p6.js').read_text(encoding='utf-8')
        self.assertIn('disableServiceHeaderCollapse()', js)
        self.assertIn("event.target.closest('.header-tail')", js)
        self.assertIn('event.stopPropagation()', js)
        self.assertIn('}, true);', js)

    def test_phone_menu_moves_same_node_and_handles_orientation(self):
        markup = self._new_html('/settings')
        js = (ROOT / 'static/js/next/settings-p6.js').read_text(encoding='utf-8')
        self.assertIn('id="settings-mobile-slot"', markup)
        self.assertIn('id="settings-rail-slot"', markup)
        self.assertIn("window.matchMedia('(max-width: 760px)')", js)
        self.assertIn('if (menu.parentElement !== target) target.appendChild(menu)', js)
        self.assertIn("viewport.addEventListener('change', move)", js)
        self.assertEqual(markup.count('class="settings-menu"'), 1)

    def test_classic_settings_keeps_original_sidebar_and_chevrons(self):
        classic = self.get_pages(self.admin, 'classic')['/settings']
        self.assertIn('class="settings-sidebar"', classic)
        self.assertIn('class="svc-chev"', classic)
        self.assertNotIn('settings-rail-slot', classic)
        modern = self.get_pages(self.admin, 'new')['/settings']
        self.assertIn('id="settings-rail-slot"', modern)
        self.assertNotIn('class="svc-chev"', modern)


class TestP11SettingsNavigation(unittest.TestCase):
    """P11 regression guards; all of these fail against the P10 Settings UI."""

    @classmethod
    def setUpClass(cls):
        cls.markup = "".join((ROOT / "templates" / n).read_text(encoding="utf-8") for n in ("next/settings.html", "next/_settings_styles.html", "next/_settings_form.html"))
        cls.menu = (ROOT / 'templates/next/settings.html').read_text(encoding='utf-8')
        cls.js = (ROOT / 'static/js/next/settings-p6.js').read_text(encoding='utf-8')
        cls.css = (ROOT / 'static/css/next-p6.css').read_text(encoding='utf-8')

    def test_each_service_has_its_own_connection_menu_entry_in_original_order(self):
        sections = re.findall(r'<div class="settings-section[^"\n]*" data-svc="([^"]+)" data-service-page="([a-z_]+)"', self.markup)
        links = re.findall(r'<a href="#([a-z_]+)" class="settings-tab settings-service-tab[^\n]*data-svc="([a-z_]+)"', self.markup)
        keys = [slug for _, slug in sections]
        self.assertEqual(keys, [key for key, _ in links])
        self.assertEqual(keys, [key for _, key in links])
        # Derived, not pinned: adding a service needs a section, a menu link and a Test mapping.
        self.assertTrue(keys)
        for key in keys:
            self.assertIn("service_attributes('" + key + "')", self.menu)
        self.assertIn("link.dataset.connectionKey", self.js)
        for aliases, slug in sections:
            self.assertEqual(aliases.split()[0], slug)

    def test_leaving_a_search_shows_the_chosen_page_again(self):
        # Executes settings-p6.js against a small fake DOM (tests/test_ui_new_settings_nav.js).
        import shutil
        import subprocess
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required to run the Settings navigation script')
        result = subprocess.run([node, str(ROOT / 'tests/test_ui_new_settings_nav.js')],
                                capture_output=True, text=True, timeout=15, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_tile_grid_and_configure_scroll_are_removed(self):
        self.assertNotIn('next-service-tiles', self.markup + self.js + self.css)
        self.assertNotIn('next-service-tile', self.markup + self.js + self.css)
        self.assertNotIn('configureLabel', self.js)
        # Each service page names the service once: Test lives in its own header.
        self.assertNotIn('next-connection-card', self.markup + self.js + self.css)
        self.assertIn("tail.prepend(button)", self.js)
        self.assertIn("window.testConnection(serviceTests[key], button)", self.js)

    def test_category_menu_reuses_the_translated_labels(self):
        for msgid in ('🔄 Reading &amp; Sync', '📚 Library &amp; Matching', '🎧 Alignment', '🤖 AI',
                      '🛠️ Server', '🧰 Maintenance', '👥 Users'):
            self.assertIn("_('" + msgid + "')", self.markup)

    def test_all_hashes_survive_python_settings_save_redirect(self):
        menu = re.findall(r'data-tab="([a-z_]+)"', self.menu)
        self.assertEqual(len(menu), len(set(menu)))
        services = re.findall(r'class="settings-tab settings-service-tab[^"]*" data-tab="([a-z_]+)"', self.menu)
        pages = {'sync', 'library', 'alignment', 'ai', 'system', 'maintenance', 'users', 'logs', 'add_service'}
        self.assertEqual(set(menu), set(services) | pages)
        self.assertTrue(all(name.isidentifier() for name in menu))
        for name in ('sync', 'library', 'alignment', 'ai', 'system', 'maintenance', 'users', 'logs'):
            self.assertIn(name, menu)
        self.assertIn("if (returnTab) returnTab.value = page", self.js)
        self.assertIn("history.replaceState(null, '', '#' + encodeURIComponent(fragment))", self.js)
        self.assertIn("integrations: 'audiobookshelf'", self.js)
        self.assertIn("features: 'library'", self.js)
        self.assertIn("tools: 'maintenance'", self.js)
        self.assertIn("showSettingsTab(fieldName, true)", self.js)
        self.assertIn("focusRequestedField(fragment)", self.js)
        self.assertIn("field.focus({ preventScroll: true })", self.js)

    def test_navigation_search_spans_pages_and_keeps_the_single_save_bar(self):
        self.assertEqual(self.markup.count('class="submit-bar"'), 1)
        self.assertEqual(self.markup.count('id="settingsForm"'), 1)
        for group in ('Connections', 'Sync & library', 'Server'):
            self.assertIn("_('" + group + "')", self.markup)
        self.assertIn('window.applySettingsFilter = applySettingsFilter', self.js)
        self.assertIn('panel.style.display = matches ?', self.js)
        self.assertIn("bar.style.display = (page === 'maintenance' || page === 'add_service') ? 'none' : ''", self.js)
        self.assertIn('keepSelectedMenuLinkInView()', self.js)
        self.assertNotIn('-webkit-line-clamp', self.css)


class TestSettingsLogsLink(unittest.TestCase):
    """New Settings links out to Logs instead of embedding a second page."""

    def test_logs_menu_entry_is_a_plain_link(self):
        source = "".join((ROOT / "templates" / n).read_text(encoding="utf-8") for n in ("next/settings.html", "next/_settings_styles.html", "next/_settings_form.html"))
        menu_line = next(line for line in source.splitlines() if 'data-tab="logs"' in line)
        self.assertIn('href="{{ url_for(\'logs_view\') }}"', menu_line)
        self.assertNotIn('onclick', menu_line)

    def test_settings_no_longer_embeds_the_logs_page(self):
        source = "".join((ROOT / "templates" / n).read_text(encoding="utf-8") for n in ("next/settings.html", "next/_settings_styles.html", "next/_settings_form.html"))
        self.assertNotIn('<iframe', source)
        self.assertIn("{{ _('Open Logs') }}", source)


class TestSettingsPhoneSectionBar(unittest.TestCase):
    """Settings uses a single expandable section bar on phones."""

    def test_phone_section_bar_exists_and_is_wired(self):
        template = "".join((ROOT / "templates" / n).read_text(encoding="utf-8") for n in ("next/settings.html", "next/_settings_styles.html", "next/_settings_form.html"))
        js = (ROOT / 'static/js/next/settings-p6.js').read_text(encoding='utf-8')
        mobile_slot = next(line for line in template.splitlines() if 'id="settings-mobile-slot"' in line)
        self.assertIn('id="settings-section-toggle"', mobile_slot)
        self.assertIn('function mountSectionToggle()', js)
        self.assertIn("getElementById('settings-section-current')", js)

    def test_phone_menu_has_no_inner_scroll(self):
        css = (ROOT / 'static/css/next-p6.css').read_text(encoding='utf-8')
        self.assertNotIn('max-height: 280px', css)


class TestIntegrationsSaveBar(unittest.TestCase):
    """Both integrations forms, Classic and New, keep one sticky Save action (#632)."""

    def test_both_integrations_forms_keep_one_save_button_and_dirty_note(self):
        for folder in ('templates', 'templates/next'):
            for page in ('account_integrations', 'admin_user_integrations'):
                with self.subTest(folder=folder, page=page):
                    template = (ROOT / folder / f'{page}.html').read_text(encoding='utf-8')
                    self.assertIn('class="integrations-save-bar"', template)
                    self.assertIn('id="integrationsDirty" hidden', template)
                    self.assertEqual(template.count('type="submit"'), 1)
                    # The old note-only tracker never cleared on revert; the shared script replaces it.
                    self.assertNotIn("note.hidden = false", template)

    def test_integrations_save_bar_is_sticky(self):
        css = (ROOT / 'static/css/next-p6.css').read_text(encoding='utf-8')
        self.assertIn('.integrations-wrap .integrations-save-bar { position: sticky;', css)
        self.assertIn('.integrations-save-bar .btn-primary:not(:disabled) { background: var(--info-bg);', css)
        self.assertIn('.integrations-save-bar .btn:disabled {', css)
        for page in ('account_integrations', 'admin_user_integrations'):
            with self.subTest(page=page):
                classic = (ROOT / 'templates' / f'{page}.html').read_text(encoding='utf-8')
                self.assertIn('.integrations-wrap .integrations-save-bar { position: sticky;', classic)

    def test_both_script_partials_load_the_shared_save_state(self):
        for page in ('account_integrations', 'admin_user_integrations'):
            with self.subTest(page=page):
                partial = (ROOT / 'templates/next' / f'_{page}_scripts.html').read_text(encoding='utf-8')
                self.assertEqual(partial.count('<script src="/static/js/integrations-save.js"></script>'), 1)

    def test_bookfusion_link_marks_its_switch_saved(self):
        partial = (ROOT / 'templates/next/_account_integrations_scripts.html').read_text(encoding='utf-8')
        linked = partial.split('if (result.ok && data.ok) {', 1)[1].split('return;', 1)[0]
        self.assertIn("enabled.dispatchEvent(new Event('integrations-saved', { bubbles: true }));", linked)

    def test_save_state_behaviour(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js required for the save bar behaviour check')
        import subprocess
        result = subprocess.run([node, str(ROOT / 'tests' / 'test_integrations_save_bar.js')],
                                capture_output=True, text=True, timeout=15, cwd=ROOT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TestIntegrationsLayout(TestP6RenderedRoutes):
    """Both New integrations pages use a gated Settings-style rail."""

    def test_integrations_rail_has_only_visible_groups_and_preferences(self):
        with patch.dict(os.environ, {"STORYTELLER_ENABLED": "false",
                                     "BOOKORBIT_ENABLED": "true"}):
            pages = self.get_pages(self.admin, "new")
        routes = (f"/admin/users/{self.reader.id}/integrations",)
        for route in routes:
            with self.subTest(route=route):
                markup = pages[route]
                self.assertIn('<aside class="rail rail-settings"', markup)
                rail = markup.split('<aside class="rail rail-settings"', 1)[1].split("</aside>", 1)[0]
                self.assertIn('class="settings-menu"', rail)
                self.assertNotIn('class="rail-nav"', rail)
                self.assertIn('href="#integrations-prefs"', rail)
                self.assertNotIn("Storyteller</span>", rail)
                self.assertIn("BookOrbit</span>", rail)
                anchors = re.findall(r'class="settings-tab(?: active)?" href="#([^"]+)"', rail)
                self.assertEqual(anchors.count("integrations-prefs"), 1)
                groups = re.findall(r'id="(integration-group-\d+)" class="group( group--off)?"', markup)
                enabled = {name for name, off in groups if not off}
                disabled = {name for name, off in groups if off}
                self.assertEqual(set(anchors), enabled - {
                    next(name for name, _ in groups
                         if 'id="' + name + '" class="group"' in markup
                         and 'id="integrations-prefs"' in markup.split('id="' + name + '"', 1)[1].split('</div>', 1)[0])
                } | {"integrations-prefs"})
                self.assertTrue(disabled)
                self.assertFalse(set(anchors) & disabled)
                self.assertEqual(len(anchors), len(enabled))
                self.assertEqual(markup.count('id="integrations-prefs"'), 1)
                self.assertIn('/static/css/next-integrations.css', markup)
                if route == "/account/integrations":
                    self.assertIn('class="settings-back" href="/account"', rail)
                else:
                    self.assertIn('class="settings-back" href="/admin/users"', rail)

    def test_rendered_save_bar_starts_enabled_for_no_script_and_loads_shared_state(self):
        routes = ("/account/integrations", f"/admin/users/{self.reader.id}/integrations")
        for mode in ("classic", "new"):
            pages = self.get_pages(self.admin, mode)
            for route in routes:
                with self.subTest(mode=mode, route=route):
                    markup = pages[route]
                    bar = markup.split('<div class="integrations-save-bar">', 1)[1].split("</div>", 1)[0]
                    self.assertIn('<span class="integrations-dirty" id="integrationsDirty" hidden>Unsaved changes</span>', bar)
                    self.assertIn('<button type="submit" class="btn btn-primary">Save integrations</button>', bar)
                    self.assertEqual(markup.count('src="/static/js/integrations-save.js'), 1)

    def test_successful_save_renders_the_saved_value_as_the_clean_baseline(self):
        self.get_pages(self.reader, "new")
        for mode in ("classic", "new"):
            with self.subTest(mode=mode):
                self.db.set_user_credential(self.reader.id, "UI_MODE", mode)
                self.app.jinja_env.cache.clear()
                response = self.client.post("/account/integrations", data={"BOOKLORE_USER": "reader-" + mode})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.db.get_user_credentials(self.reader.id).get("BOOKLORE_USER"), "reader-" + mode)
                self.assertRegex(response.get_data(as_text=True),
                                 r'name="BOOKLORE_USER" value="reader-' + mode + '"')

    def test_integrations_styles_and_observer_live_outside_pinned_scripts(self):
        for page in ("account_integrations", "admin_user_integrations"):
            with self.subTest(page=page):
                source = (ROOT / "templates/next" / (page + ".html")).read_text(encoding="utf-8")
                self.assertNotIn("<style>", source)
                self.assertIn('href="/static/css/next-integrations.css"', source)
                if page == "account_integrations":
                    self.assertIn('/static/js/next/integrations-p6.js', source)
                    self.assertLess(source.index('_integrations_scripts.html" %}'),
                                    source.index('/static/js/next/integrations-p6.js'))
                    self.assertIn("new IntersectionObserver(", (ROOT / "static/js/next/integrations-p6.js").read_text(encoding="utf-8"))
                else:
                    self.assertIn("new IntersectionObserver(", source)
                    self.assertLess(source.index('_integrations_scripts.html" %}'),
                                    source.index("new IntersectionObserver("))
        css = (ROOT / "static/css/next-integrations.css").read_text(encoding="utf-8")
        for selector in (".link-actions", ".status-pill.linked", ".status-pill.unlinked",
                         ".inline-status", "@media (min-width: 761px)"):
            self.assertIn(selector, css)
