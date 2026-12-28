"""Analytics event ingest and admin funnel handlers."""

from __future__ import annotations

import asyncio

from aiohttp import web


from web_app.core import get_core as _core


def _is_admin(request: web.Request) -> bool:
    from web_app.handlers.auth_admin import is_admin

    return bool(is_admin(request))


async def handle_analytics_event(request: web.Request) -> web.Response:
    """POST /web/analytics/event — lightweight unauthenticated client events."""
    core = _core()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    allowed, retry_after = core._analytics_ingest_allow(request, units=1)
    if not allowed:
        return web.json_response(
            {"error": "Rate limit exceeded", "retry_after": retry_after},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )
    payload, error = core._coerce_analytics_event_payload(body, request)
    if error:
        return web.json_response({"error": error}, status=400)
    core._track_event(
        request,
        payload["event"],
        event_id=payload["event_id"],
        session_id=payload["session_id"],
        page_view_id=payload["page_view_id"],
        route=payload["route"],
        route_intended=payload["route_intended"],
        route_effective=payload["route_effective"],
        gate_type=payload["gate_type"],
        cta_id=payload["cta_id"],
        error_code=payload["error_code"],
        source=payload["source"],
        latency_ms=payload["latency_ms"],
        meta=payload["meta"],
        status_code=204,
        dedupe_ttl_s=0 if payload["event"].startswith("discovery_") else 0.75,
    )
    return web.json_response({"ok": True})


async def handle_analytics_events(request: web.Request) -> web.Response:
    """POST /web/analytics/events — batched lightweight unauthenticated events."""
    core = _core()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    if isinstance(body, list):
        events = body
    elif isinstance(body, dict):
        events = body.get("events", [])
    else:
        events = []
    if not isinstance(events, list):
        return web.json_response({"error": "events must be an array"}, status=400)
    if len(events) > 100:
        return web.json_response({"error": "events length max is 100"}, status=400)
    allowed, retry_after = core._analytics_ingest_allow(request, units=max(1, len(events)))
    if not allowed:
        return web.json_response(
            {"error": "Rate limit exceeded", "retry_after": retry_after},
            status=429,
            headers={"Retry-After": str(retry_after)},
        )

    accepted = 0
    rejected = 0
    for raw in events:
        payload, error = core._coerce_analytics_event_payload(raw, request)
        if error:
            rejected += 1
            continue
        ok = core._track_event(
            request,
            payload["event"],
            event_id=payload["event_id"],
            session_id=payload["session_id"],
            page_view_id=payload["page_view_id"],
            route=payload["route"],
            route_intended=payload["route_intended"],
            route_effective=payload["route_effective"],
            gate_type=payload["gate_type"],
            cta_id=payload["cta_id"],
            error_code=payload["error_code"],
            source=payload["source"],
            latency_ms=payload["latency_ms"],
            meta=payload["meta"],
            status_code=204,
            dedupe_ttl_s=0 if payload["event"].startswith("discovery_") else 0.75,
        )
        if ok:
            accepted += 1
    return web.json_response({"ok": True, "received": len(events), "accepted": accepted, "rejected": rejected})


async def handle_admin_analytics_funnel(request: web.Request) -> web.Response:
    """GET /admin/analytics/funnel — analytics funnel metrics."""
    core = _core()
    if not _is_admin(request):
        return web.json_response({"error": "Admin access required"}, status=403)
    funnel = str(request.query.get("funnel", "auth_inline_gsi")).strip() or "auth_inline_gsi"
    default_days = "28" if funnel == "onboarding" else "7"
    raw_days = str(request.query.get("days", default_days)).strip() or default_days
    raw_exclude_registered = str(request.query.get("exclude_registered", "1")).strip().lower()
    try:
        days = max(1, min(90, int(raw_days)))
    except ValueError:
        return web.json_response({"error": "days must be an integer"}, status=400)
    exclude_registered = raw_exclude_registered not in {"0", "false", "no", "off"}
    try:
        if funnel == "onboarding":
            from web_app.onboarding_report import onboarding_report
            return web.json_response(await asyncio.to_thread(onboarding_report, core._analytics, days))
        if funnel == "discovery":
            from web_app.discovery_report import discovery_report
            # Registration is an outcome, not an exclusion for these cohorts.
            return web.json_response(await asyncio.to_thread(discovery_report, core._analytics, days))
        payload = core._analytics.funnel_report(
            funnel=funnel,
            days=days,
            exclude_current_registered_users=exclude_registered,
        )
    except Exception as e:
        core.log.warning("[analytics] funnel query failed: %s", e)
        return web.json_response({"error": "Failed to build funnel"}, status=500)
    return web.json_response(payload)
