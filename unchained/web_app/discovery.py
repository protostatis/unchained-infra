"""Bounded signals for public discovery and authenticated workspace activation."""

import re
import secrets

ARMS = ("demo_first_v1", "workspace_first_v1")
_PAGE_ID = re.compile(r"dp-[a-f0-9]{24}")
_SESSION_ID = re.compile(r"s-[a-z0-9]{6,14}-[a-f0-9]{8}")
_SIGNALS = {
    "discovery_loaded",
    "discovery_automation",
    "discovery_visible",
    "discovery_interaction",
    "discovery_cta_seen",
    "discovery_primary_click",
}
_DEMO_SIGNALS = {"discovery_ready", "discovery_unavailable", "discovery_result_visible"}
CLIENT_SIGNALS = _SIGNALS | _DEMO_SIGNALS
RUN_ID = re.compile(r"[a-f0-9]{20}")


def new_page_id():
    return "dp-" + secrets.token_hex(12)


def tab_cookie(request, name):
    """An optional correlation hint only; never used for authentication."""
    value = request.cookies.get(name, "")
    return value if _SESSION_ID.fullmatch(value) else ""


def bind_page(html, page_id):
    return html.replace(
        "<script data-uc-analytics-client>", f'<script data-uc-analytics-client data-uc-view="{page_id}">', 1
    )


def client_signal(raw):
    """Never persist freeform client attribution, text, URLs or element labels."""
    event, route = str(raw.get("event")), str(raw.get("route"))
    page, session = str(raw.get("page_view_id")), str(raw.get("session_id"))
    if (
        route not in ("/", "/first-look")
        or not _PAGE_ID.fullmatch(page)
        or not _SESSION_ID.fullmatch(session)
        or not (event in _SIGNALS or (route == "/first-look" and event in _DEMO_SIGNALS))
    ):
        return None, "invalid discovery signal"
    meta = {}
    if event == "discovery_result_visible":
        run = raw.get("run_id")
        if not isinstance(run, str) or not RUN_ID.fullmatch(run):
            return None, "invalid run"
        meta["run_id"] = run
    return {
        "event": event,
        "event_id": f"{event}:{page}:{meta.get('run_id', '')}",
        "session_id": session,
        "page_view_id": page,
        "route": route,
        "route_intended": route,
        "route_effective": route,
        "source": "web",
        "gate_type": "",
        "cta_id": "",
        "error_code": "",
        "latency_ms": 0,
        "meta": meta,
    }, ""


def workspace_context(core, request, auth, bridge):
    """Only observe a resolved personal bridge in the signed-in browser UI."""
    if not auth.get("user_id") or auth.get("auth_method") != "session" or not bridge.get("bridge_agent_id"):
        return None
    if bridge["bridge_agent_id"] in (
        getattr(core, "HEADLESS_AGENT_ID", ""),
        getattr(core, "TRIAL_AGENT_ID", ""),
    ):
        return None
    if bridge.get("bridge_status_reason") not in ("online", "offline", "profile_offline"):
        return None
    # Switching from an unavailable profile to an already online one isn't
    # evidence of a newly connected personal browser.
    if not bridge.get("bridge_connected") and bridge.get("available_bridge_profiles"):
        return None
    headers = getattr(request, "headers", {})
    sid = headers.get("X-Unchained-Analytics-Session", "")
    route = headers.get("X-Unchained-Analytics-Route", "")
    if not _SESSION_ID.fullmatch(sid) or route not in (
        "/trial", "/workspace", "/local", "/install", "/setup", "/chat-claude", "/chat-gemini",
    ):
        return None
    page = headers.get("X-Unchained-Analytics-Page-View", "")
    if not re.fullmatch(r"pv-[a-z0-9]{6,14}-[a-f0-9]{8}", page):
        return None
    return {
        "session_id": sid,
        "route": route,
        "user_id": auth["user_id"],
        "source": "server",
        "page_view_id": page,
    }
