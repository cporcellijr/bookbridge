"""Read-only service placement for Settings and My Integrations.

Connection fields, not badges or default switches, establish saved setup.
Server placement considers global setup and complete individual account bundles;
reader placement considers only that reader's saved fields and shared endpoints.
A built-in KoSync server needs only explicit server enablement, not a URL.
Reachability is optional, already-known evidence for the same saved configuration
and scope; this module never runs a probe or retains a connection result.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict

from src.api import kindle_client
from src.api.api_clients import is_abs_disabled_value
from src.db.database_service import DatabaseService
from src.utils.config_loader import DEFAULT_CONFIG, env_truthy
from src.utils.user_config import (
    CONNECT_MANAGED_KEYS,
    PER_USER_CREDENTIAL_KEYS,
    PER_USER_FIELD_GROUPS,
    global_service_disabled,
)


class ServiceVisibility(TypedDict):
    key: str
    name: str
    location: Literal["sidebar", "gallery"]
    status: Literal["connected", "unreachable", "unknown", "incomplete", "disabled", "not configured"]
    reachability: Literal["connected", "unreachable", "unknown"]


@dataclass(frozen=True)
class _Service:
    name: str
    gate: str
    # Alternative complete account bundles; never combine fields across accounts.
    account: tuple[tuple[str, ...], ...]
    endpoint: str = ""


# Use existing connection-test IDs and field group labels. The form registry
# supplies saved-field evidence; these rules specify required connection fields
# and alternatives that cannot be inferred from text/secret field types alone.
_SERVICES = {
    "abs": _Service("Audiobookshelf", "ABS_ENABLED", (("ABS_KEY",),), "ABS_SERVER"),
    "kosync": _Service("KOReader / KoSync", "KOSYNC_ENABLED", (("KOSYNC_USER", "KOSYNC_KEY"),)),
    "storyteller": _Service("Storyteller", "STORYTELLER_ENABLED", (("STORYTELLER_USER", "STORYTELLER_PASSWORD"),), "STORYTELLER_API_URL"),
    "booklore": _Service("Grimmory", "BOOKLORE_ENABLED", (("BOOKLORE_USER", "BOOKLORE_PASSWORD"),), "BOOKLORE_SERVER"),
    "bookfusion": _Service("BookFusion", "BOOKFUSION_ENABLED", (("BOOKFUSION_ACCESS_TOKEN",),), "BOOKFUSION_API_URL"),
    "kindle": _Service("Kindle", "KINDLE_ENABLED", (("KINDLE_ADP_TOKEN", "KINDLE_DEVICE_KEY", "KINDLE_DEVICE_SERIAL"),)),
    "bookorbit": _Service("BookOrbit", "BOOKORBIT_ENABLED", (("BOOKORBIT_API_KEY",), ("BOOKORBIT_USER", "BOOKORBIT_PASSWORD")), "BOOKORBIT_SERVER"),
    "kavita": _Service("Kavita", "KAVITA_ENABLED", (("KAVITA_API_KEY",),), "KAVITA_SERVER"),
    "readest": _Service("Readest", "READEST_ENABLED", (("READEST_EMAIL", "READEST_PASSWORD"), ("READEST_ACCESS_TOKEN",), ("READEST_REFRESH_TOKEN",)), "READEST_SUPABASE_URL"),
    "cwa": _Service("Calibre-Web Automated", "CWA_ENABLED", (("CWA_USERNAME", "CWA_PASSWORD"), ("CWA_SYNC_TOKEN",)), "CWA_SERVER"),
    "hardcover": _Service("Hardcover", "HARDCOVER_ENABLED", (("HARDCOVER_TOKEN",),)),
    "storygraph": _Service("StoryGraph", "STORYGRAPH_ENABLED", (("STORYGRAPH_SESSION_COOKIE", "STORYGRAPH_REMEMBER_USER_TOKEN"),)),
    "goodreads": _Service("Goodreads", "GOODREADS_ENABLED", (("GOODREADS_SESSION_COOKIE",), ("GOODREADS_COOKIE_REFRESH_URL",), ("GOODREADS_BROWSER_URL",))),
    "fable": _Service("Fable", "FABLE_ENABLED", (("FABLE_EMAIL", "FABLE_PASSWORD"),)),
    "shelfmark": _Service("Shelfmark", "SHELFMARK_ENABLED", (("SHELFMARK_USER", "SHELFMARK_PASSWORD"),), "SHELFMARK_URL"),
}

_FALSEY = frozenset({"false", "0", "no", "off"})


def _value(values: Mapping[str, str], key: str) -> str:
    return str(values.get(key) or "").strip()


def _saved(values: Mapping[str, str], key: str) -> bool:
    value = _value(values, key)
    return bool(value and value != DEFAULT_CONFIG.get(key, "").strip())


def _account_saved(service: _Service, values: Mapping[str, str]) -> bool:
    # Optional text/secret fields can be a partial save. Default shelf names,
    # auth methods, preferences and bulk-form checkboxes do not add services.
    fields = next(fields for name, fields in PER_USER_FIELD_GROUPS if name == service.name)
    keys = {key for key, _, kind in fields if kind in ("text", "secret")}
    keys.update(key for alternative in service.account for key in alternative)
    if service.gate == "KINDLE_ENABLED":
        keys.update(CONNECT_MANAGED_KEYS)
    return any(_saved(values, key) for key in keys)


def _account_complete(service: _Service, values: Mapping[str, str]) -> bool:
    if service.gate == "ABS_ENABLED" and is_abs_disabled_value(values.get("ABS_KEY")):
        return False
    return any(all(_value(values, key) for key in alternative) for alternative in service.account)


def _server_off(service: _Service) -> bool:
    # Shelfmark has no per-user gate, but its global switch is authoritative.
    return global_service_disabled(service.gate) or (
        service.gate == "SHELFMARK_ENABLED" and _value(os.environ, service.gate).lower() in _FALSEY
    ) or (
        service.gate == "ABS_ENABLED" and is_abs_disabled_value(os.environ.get("ABS_SERVER"))
    )


def _endpoint_ready(service: _Service) -> bool:
    if not service.endpoint:
        return True
    # Both cloud clients fall back to their built-in endpoint on an empty URL.
    return bool(_value(os.environ, service.endpoint) or DEFAULT_CONFIG.get(service.endpoint, ""))


def _result(
    key: str,
    service: _Service,
    saved: bool,
    complete: bool,
    disabled: bool,
    connection_results: Mapping[str, bool] | None,
) -> ServiceVisibility:
    reachability = "unknown"
    if complete and saved and not disabled and connection_results is not None:
        known = connection_results.get(key)
        if known is True:
            reachability = "connected"
        elif known is False:
            reachability = "unreachable"
    if disabled:
        location, status = "gallery", "disabled"
    elif not saved:
        location, status = "gallery", "not configured"
    elif not complete:
        location, status = "sidebar", "incomplete"
    else:
        location, status = "sidebar", reachability
    return {"key": key, "name": service.name, "location": location,
            "status": status, "reachability": reachability}


def server_service_visibility(
    database_service: DatabaseService,
    connection_results: Mapping[str, bool] | None = None,
) -> list[ServiceVisibility]:
    """Return the install-wide list; results, if supplied, must be server-scoped.

    A saved account on any active reader is evidence of server setup, but
    account completeness is evaluated per bundle, not across different readers.
    Explicitly enabling a normally-off service is itself a server setup step.
    """
    accounts = [database_service.get_user_credentials(user.id)
                for user in database_service.list_users() if user.active]
    # Legacy engine/global credentials are a separate bundle. Connect-managed
    # keys have never been global credentials.
    global_account = {key: os.environ.get(key, "") for key in
                      PER_USER_CREDENTIAL_KEYS - CONNECT_MANAGED_KEYS}
    accounts.append(global_account)
    rows = []
    for key, service in _SERVICES.items():
        endpoint_saved = bool(service.endpoint and _saved(os.environ, service.endpoint))
        if key == "kosync":
            endpoint_saved = _saved(os.environ, "KOSYNC_SERVER")
        enabled_step = env_truthy(service.gate) and DEFAULT_CONFIG.get(service.gate) != "true"
        saved = endpoint_saved or enabled_step or any(_account_saved(service, account) for account in accounts)
        complete = _endpoint_ready(service) and any(_account_complete(service, account) for account in accounts)
        if key == "kosync":
            # The server owns the built-in endpoint; readers own its logins.
            complete = enabled_step or endpoint_saved
        elif key == "shelfmark":
            # A server URL is sufficient to offer Shelfmark (which can be open).
            complete = _endpoint_ready(service)
        disabled = (_server_off(service) and (
            saved or DEFAULT_CONFIG.get(service.gate) == "true"
        )) or (key == "kindle" and not kindle_client.AMAZON_ACCESS_ENABLED)
        rows.append(_result(key, service, saved, complete, disabled, connection_results))
    return rows


def reader_service_visibility(
    database_service: DatabaseService,
    user_id: int,
    connection_results: Mapping[str, bool] | None = None,
    *,
    inherit_global: bool = False,
) -> list[ServiceVisibility]:
    """Return only permitted services, with setup evidence from this reader.

    Supplied connection results must belong to this reader and their saved
    configuration. Only callers that have verified primary-admin inheritance may
    opt into global fallback; connect-managed fields never inherit.
    Server-disabled services are omitted from both placements; callers must keep
    existing account recovery actions (e.g. Kindle disconnect) independent.
    """
    credentials = database_service.get_user_credentials(user_id)
    if inherit_global:
        credentials = dict(credentials)
        for field in PER_USER_CREDENTIAL_KEYS - CONNECT_MANAGED_KEYS:
            if credentials.get(field) in (None, ""):
                credentials[field] = os.environ.get(field, "")
    rows = []
    for key, service in _SERVICES.items():
        if _server_off(service) or (key == "kindle" and not kindle_client.AMAZON_ACCESS_ENABLED):
            continue
        saved = _account_saved(service, credentials)
        complete = _endpoint_ready(service) and _account_complete(service, credentials)
        disabled = saved and (
            _value(credentials, service.gate).lower() in _FALSEY
            or (key == "abs" and is_abs_disabled_value(credentials.get("ABS_KEY")))
        )
        rows.append(_result(key, service, saved, complete, disabled, connection_results))
    return rows


def all_services_visible() -> list[ServiceVisibility]:
    """Every service in the sidebar, status unknown: the fallback when detection fails."""
    return [{"key": key, "name": service.name, "location": "sidebar",
             "status": "unknown", "reachability": "unknown"} for key, service in _SERVICES.items()]
