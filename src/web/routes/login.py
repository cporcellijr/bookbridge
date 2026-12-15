"""Login, first-run setup, and logout HTTP routes without endpoint renaming."""

from typing import Any

from flask_babel import gettext as _


_WEB_MODULE = None


def _web_server():
    """Return the registering web module (``__main__`` in production)."""
    if _WEB_MODULE is not None:
        return _WEB_MODULE
    from importlib import import_module

    return import_module("src.web_server")


def register(app: Any, web_module: Any) -> None:
    """Register authentication endpoints with their original names and methods."""
    global _WEB_MODULE
    _WEB_MODULE = web_module
    rules = (
        ('/setup', 'setup', setup, ['GET', 'POST']),
        ('/login', 'login', login, ['GET', 'POST']),
        ('/logout', 'logout', logout, ['GET', 'POST']),
    )
    for rule, endpoint, view, methods in rules:
        if methods is None:
            app.add_url_rule(rule, endpoint, view)
        else:
            app.add_url_rule(rule, endpoint, view, methods=methods)


def login():
    """Render/handle the login form."""
    web = _web_server()
    if web.database_service is not None:
        try:
            if web.database_service.count_users() == 0:
                return web.redirect(web.url_for('setup', next=web.request.args.get('next') or web.url_for('index')))
        except Exception:
            pass
    if web.current_user() is not None:
        return web.redirect(web.url_for('index'))

    remote_user = web._remote_auth_user()
    if remote_user is not None:
        return web._establish_session_and_redirect(remote_user)

    error = None
    if web.request.method == 'POST':
        username = (web.request.form.get('username') or '').strip()
        password = web.request.form.get('password') or ''
        reservation = web._LOGIN_LIMITER.reserve(username, web._client_address())
        if reservation is None:
            return web.render_template('login.html', error="Too many login attempts. Try again shortly."), 429
        user = None
        if web.database_service is not None:
            user = web.database_service.verify_user_credentials(username, password)
        if user:
            web._LOGIN_LIMITER.succeeded(reservation)
            return web._establish_session_and_redirect(user)
        error = "Invalid username or password"
        web.logger.warning("Failed login attempt for username '%s' from %s", username, web.request.remote_addr)

    return web.render_template('login.html', error=error), (401 if error else 200)


def setup():
    """First-run admin setup. Only available while no users exist."""
    web = _web_server()
    if web.database_service is None:
        return ("Database not initialized", 500)
    try:
        if web.database_service.count_users() != 0:
            return web.redirect(web.url_for('login'))
    except Exception as e:
        web.logger.error("Could not inspect users for setup: %s", e, exc_info=True)
        return ("Database unavailable", 500)

    error = None
    if web.request.method == 'POST':
        username = (web.request.form.get('username') or '').strip()
        password = web.request.form.get('password') or ''
        confirm_password = web.request.form.get('confirm_password') or ''

        if not username:
            error = "Username is required"
        elif not password:
            error = "Password is required"
        elif password != confirm_password:
            error = "Passwords do not match"
        else:
            try:
                from src.db.user_bootstrap import create_initial_admin_user
                user, _counts = create_initial_admin_user(web.database_service, username, password)
                web.session.clear()
                return web._establish_session_and_redirect(user)
            except ValueError:
                return web.redirect(web.url_for('login'))
            except Exception as e:
                web.logger.error("Initial admin setup failed: %s", e, exc_info=True)
                error = "Could not create admin account"

    return web.render_template('setup.html', error=error), (400 if error else 200)


def logout():
    """Revoke this device's dashboard session server-side, then drop the cookie."""
    web = _web_server()
    sid = web.session.get('sid')
    if sid and web.database_service is not None:
        for _attempt in range(2):
            try:
                web.database_service.delete_dashboard_session(sid)
                break
            except Exception as e:
                web.logger.warning("Could not revoke dashboard session at logout: %s", e, exc_info=True)
        else:
            # Keep the cookie: clearing it would hide that a copied cookie still works.
            return _("Could not sign out. Try again."), 503
    web.session.clear()
    return web.redirect(web.url_for('login'))
