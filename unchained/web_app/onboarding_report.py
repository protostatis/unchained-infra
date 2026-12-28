"""Seven-day, account-level onboarding outcomes for the admin funnel."""

import json
import time
from datetime import datetime, timezone


DAY = 86400
CHANGE = datetime(2026, 12, 27, tzinfo=timezone.utc).timestamp()
MILESTONES = {
    "page_view": "installer_page",
    "install_token_issued": "token_issued",
    "installer_download_start": "installer_requested",
    "agent_zip_download_start": "zip_requested",
    "desktop_download_start": "desktop_requested",
    "install_claim_approve": "connection_approved",
    "install_bootstrap_success": "bootstrap_succeeded",
    "workspace_bridge_online": "browser_seen_online",
    "workspace_task_accepted": "task_started",
}


def onboarding_report(store, days, *, now=None):
    end = time.time() if now is None else now
    groups = {}
    for name in ("before_dec_27", "from_dec_27"):
        groups[name] = {
            age: dict.fromkeys(("signups", *MILESTONES.values(), "task_completed"), 0)
            for age in ("open", "closed")
        }
    accounts = {}
    with store._conn_ctx() as conn:
        rows = conn.execute("""
            SELECT user_id, ts, event, source, meta_json FROM analytics_events
            WHERE ts >= ? AND ts < ? AND user_id <> ''
              -- Only filter signup traffic. Installers can legitimately use curl.
              AND (event <> 'signup_created' OR COALESCE(is_bot, 0) = 0)
              AND ((event = 'page_view' AND route = '/install') OR
                   event IN ('signup_created', 'install_token_issued', 'installer_download_start',
                            'agent_zip_download_start', 'desktop_download_start', 'install_claim_approve',
                            'install_bootstrap_success', 'workspace_bridge_online',
                            'workspace_task_accepted', 'workspace_task_terminal'))
            ORDER BY ts, id
        """, (end - days * DAY, end))
        for user, ts, event, source, raw in rows:
            if event == "signup_created" and user not in accounts:
                cohort = "from_dec_27" if ts >= CHANGE else "before_dec_27"
                deadline = ts + 7 * DAY
                counts = groups[cohort]["closed" if deadline <= end else "open"]
                accounts[user] = (deadline, counts, set(), set())
                counts["signups"] += 1
            if user not in accounts:
                continue
            deadline, counts, seen, runs = accounts[user]
            if ts >= deadline:
                continue
            step = MILESTONES.get(event)
            if event.startswith("workspace_"):
                if source != "server":
                    continue
                if event.startswith("workspace_task_"):
                    try:
                        meta = json.loads(raw or "{}")
                    except (ValueError, RecursionError):
                        continue
                    run = meta.get("run_id") if isinstance(meta, dict) else None
                    if not isinstance(run, str) or not run:
                        continue
                    if event == "workspace_task_accepted":
                        runs.add(run)
                    elif (run in runs and meta.get("outcome") == "done"
                          and meta.get("tool_result") and meta.get("has_output")):
                        step = "task_completed"
            if step and step not in seen:
                counts[step] += 1
                seen.add(step)
    return {"funnel": "onboarding", "days": days, "window_days": 7,
            "split_utc": "2026-12-27", "cohorts": groups}
