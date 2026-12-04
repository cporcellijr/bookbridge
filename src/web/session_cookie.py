"""The dashboard's sign-in cookie name, and reading sign-ins kept under the old name.

Browsers keep cookies per host name, not per port, so every Flask app on one
host that leaves Flask's default name shares a single ``session`` cookie.
Calibre-Web and Calibre-Web Automated, often run beside BookBridge, are Flask
apps: signing in to one replaced the other's cookie, and BookBridge's sign-in
was lost. BookBridge's cookie therefore has its own name.
"""

from __future__ import annotations

from flask.sessions import SecureCookieSessionInterface

SESSION_COOKIE_NAME = "bookbridge_session"
LEGACY_SESSION_COOKIE_NAME = "session"


class BookBridgeSessionInterface(SecureCookieSessionInterface):
    """Flask's signed-cookie sessions, still reading a sign-in kept under ``session``.

    Installs from before the rename keep their sign-in in a cookie named
    ``session``. When the request carries no cookie under the current name, a
    ``session`` cookie is read once more: it is used only if it verifies with this
    install's key, so another app's ``session`` cookie is ignored and left alone.
    The next response writes the sign-in under the current name and deletes the
    old cookie, which verified as BookBridge's own; left in place, it would sign
    the user back in after they sign out.
    """

    def open_session(self, app, request):
        session = super().open_session(app, request)
        if session is None:
            return session
        if app.config["SESSION_COOKIE_NAME"] in request.cookies:
            return session
        legacy = request.cookies.get(LEGACY_SESSION_COOKIE_NAME)
        if not legacy:
            return session
        serializer = self.get_signing_serializer(app)
        if serializer is None:
            return session
        try:
            data = serializer.loads(
                legacy, max_age=int(app.permanent_session_lifetime.total_seconds())
            )
        except Exception:
            return session
        if not isinstance(data, dict) or not data.get("user_id"):
            return session
        adopted = self.session_class(data)
        # Write the sign-in under the current name on this response.
        adopted.modified = True
        adopted.legacy_adopted = True
        return adopted

    def save_session(self, app, session, response):
        super().save_session(app, session, response)
        if getattr(session, "legacy_adopted", False):
            response.delete_cookie(
                LEGACY_SESSION_COOKIE_NAME,
                domain=self.get_cookie_domain(app),
                path=self.get_cookie_path(app),
                secure=self.get_cookie_secure(app),
                samesite=self.get_cookie_samesite(app),
                httponly=self.get_cookie_httponly(app),
            )
