"""Aggregate exact navigation, tab and run joins. Never guess from IP/UA."""

import json
import sqlite3
import time
from collections import Counter, defaultdict

from web_app.discovery import ARMS, CLIENT_SIGNALS, RUN_ID

WINDOW = 30 * 60


def _cohort(page):
    meta = page["meta"]
    if page["route"] == "/":
        arm = meta.get("landing_variant")
        return arm if arm in ARMS else "homepage_default"
    if meta.get("ref") == "searchagentsky-result":
        if meta.get("task") != "search-result" or not meta.get("from_result"):
            return "sky_tag_only"
        return "sky_verify" if meta.get("handoff") == "verify_v1" else "sky_prefill"
    if meta.get("ref") in ("unchained-hero-demo", "unchained-start-demo"):
        return "demo_home_link"
    return "demo_other"


def _outcomes(rows):
    """Count at most once per tab cohort. A viewed result must match a real run."""
    steps, accepted, viewed = set(), set(), set()
    terminals, tasks, finished = {}, {}, set()
    bridge = {}
    connected = set()
    for row in rows:
        event, meta = row["event"], row["meta"]
        run = meta.get("run_id")
        key = (row["page_view_id"], run)
        if event == "discovery_result_visible":
            if run:
                viewed.add(key)
        elif event.startswith("discovery_"):
            steps.add(event.removeprefix("discovery_"))
        if event == "cta_click":
            steps.add(row["cta_id"])
        if event == "signup_created":
            steps.add("signup")
        if row["source"] != "server":
            continue
        if event == "first_look_run_accepted" and run:
            accepted.add(key)
        if event == "first_look_run_rejected":
            steps.add("demo_rejected")
        if event == "first_look_run_terminal" and run:
            terminals.setdefault(key, meta.get("outcome"))
        user = row["user_id"]
        if not user:
            continue
        if event in ("workspace_bridge_offline", "workspace_bridge_online"):
            initial = bridge.setdefault(user, event)
            steps.add(
                "initially_offline" if initial == "workspace_bridge_offline" else "online_at_first_check"
            )
            if event == "workspace_bridge_online" and initial == "workspace_bridge_offline":
                steps.add("connected_after_offline")
                connected.add(user)
        if event == "workspace_task_accepted" and run:
            tasks.setdefault((user, run), user in connected)
        if (
            event == "workspace_task_terminal"
            and run
            and meta.get("outcome") == "done"
            and meta.get("tool_result")
            and meta.get("has_output")
        ):
            finished.add((user, run))
    if accepted:
        steps.add("demo_started")
    completed = {key for key in accepted if terminals.get(key) == "completed"}
    if accepted - terminals.keys():
        steps.add("demo_missing_terminal")
    if (accepted & terminals.keys()) - completed:
        steps.add("demo_incomplete")
    if completed:
        steps.add("demo_completed")
    if completed & viewed:
        steps.add("result_visible")
    if tasks:
        steps.add("workspace_task_started")
        first = next(iter(tasks))
        if first in finished:
            steps.add("first_task_completed")
            if tasks[first]:
                steps.add("connected_then_first_task_completed")
    if tasks.keys() & finished:
        steps.add("workspace_task_completed")
    if not bridge:
        steps.add("bridge_unknown")
    return steps


def discovery_report(store, days, *, now=None):
    end = time.time() if now is None else now
    pages, tabs, loads = {}, defaultdict(list), {}
    automation, excluded = set(), Counter()
    with store._conn_ctx() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT ts, event, route, source, page_view_id, session_id, user_id, is_bot, meta_json, cta_id
            FROM analytics_events WHERE ingest_version = 1 AND ts >= ? AND ts < ? AND (
              (event='page_view' AND route IN ('/', '/first-look') AND page_view_id GLOB 'dp-*')
              OR event GLOB 'discovery_*'
              OR event IN ('first_look_run_accepted','first_look_run_rejected','first_look_run_terminal',
                           'workspace_bridge_online','workspace_bridge_offline',
                           'workspace_task_accepted','workspace_task_terminal')
              OR (event='cta_click' AND cta_id IN ('first_look_complete_trial','first_look_complete_install'))
              OR event='signup_created') ORDER BY ts, id
        """,
            (end - days * 86400, end),
        )
        for raw in rows:
            row = dict(raw)
            pid, sid, event = row["page_view_id"], row["session_id"], row["event"]
            if event.startswith("discovery_") and event not in CLIENT_SIGNALS:
                continue
            try:
                meta = json.loads(row.pop("meta_json") or "{}")
            except (ValueError, TypeError, RecursionError):
                continue
            if not isinstance(meta, dict):
                continue
            if event.startswith(("first_look_run_", "workspace_task_")) or event == "discovery_result_visible":
                run = meta.get("run_id")
                if not isinstance(run, str) or not RUN_ID.fullmatch(run):
                    continue
            row["meta"] = meta
            if event == "page_view":
                pages[pid] = row
            elif event == "discovery_automation":
                automation.add(pid)
            elif not row["is_bot"]:
                if event.startswith("discovery_"):
                    if pid not in pages or pages[pid]["route"] != row["route"]:
                        continue
                    if event == "discovery_loaded":
                        loads.setdefault(pid, sid)
                tabs[sid].append(row)

    totals, cohorts = Counter(), defaultdict(Counter)
    entries = defaultdict(list)
    # Explicit QA or admin traffic must not re-enter via the next same-tab
    # navigation, which typically drops the query parameter.
    blocked = {}
    blocked_tabs = {}
    for pid, page in pages.items():
        reason = page["meta"].get("traffic")
        if page["is_bot"] or pid in automation:
            reason = "automation"
        if reason in ("internal", "synthetic", "automation"):
            blocked[pid] = reason
            if pid in loads:
                blocked_tabs[loads[pid]] = reason

    for pid, page in pages.items():
        sid = loads.get(pid)
        reason = blocked.get(pid) or blocked_tabs.get(sid)
        if reason:
            excluded[reason] += 1
            blocked[pid] = reason
            continue
        group = _cohort(page)
        counts = cohorts[group]
        counts["requests"] += 1
        if not sid:
            counts["unmatched_requests"] += 1
            continue
        counts["client_loads"] += 1
        entries[group, sid].append(page)

    for (group, sid), visits in entries.items():
        counts = cohorts[group]
        if group in ARMS and all((arm, sid) in entries for arm in ARMS):
            counts["mixed_arm_sessions"] += 1
            continue
        counts["sessions"] += 1
        if visits[0]["user_id"]:
            counts["signed_in_at_entry"] += 1
        first = visits[0]["ts"]
        if visits[-1]["ts"] >= first + WINDOW:
            counts["revisited_in_tab"] += 1
        page_ids = {p["page_view_id"] for p in visits}
        linked_demos = {
            p["page_view_id"] for p in entries.get(("demo_home_link", sid), ())
            if visits[0]["route"] == "/" and p["ts"] >= first
        }
        journey = []
        for row in tabs[sid]:
            if not first <= row["ts"] < first + WINDOW:
                continue
            pid, event = row["page_view_id"], row["event"]
            if pid in blocked:
                continue
            # A homepage journey may include a demo. Its visibility and
            # primary clicks must still belong to the homepage itself.
            demo_event = event.startswith("first_look_run_") or event in ("discovery_result_visible", "cta_click")
            if demo_event and pid not in linked_demos and pid not in page_ids:
                continue
            if not demo_event and event.startswith("discovery_") and pid not in page_ids:
                continue
            journey.append(row)
        steps = _outcomes(journey)
        counts.update(steps)
        if "visible" in steps:
            counts.update("visible_" + s for s in steps if s != "visible")
        if first + WINDOW > end:
            counts["window_still_open"] += 1
        else:
            counts["closed_sessions"] += 1
            counts.update("closed_" + s for s in steps)
            if "visible" in steps:
                counts.update("closed_visible_" + s for s in steps if s != "visible")

    starts, matched = set(), set()
    for sid, rows in tabs.items():
        if sid in blocked_tabs:
            continue
        for row in rows:
            if row["event"] != "first_look_run_accepted" or row["source"] != "server":
                continue
            pid, run = row["page_view_id"], row["meta"].get("run_id")
            if run and pid not in blocked:
                starts.add(run)
                if loads.get(pid) == sid and pages[pid]["route"] == "/first-look":
                    matched.add(run)
    totals.update(server_starts=len(starts), unmatched_starts=len(starts - matched))
    return {
        "funnel": "discovery",
        "days": days,
        "window_seconds": WINDOW,
        "excluded_requests": dict(excluded),
        "coverage": dict(totals),
        "cohorts": dict(cohorts),
    }
