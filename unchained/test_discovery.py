"""Public, synthetic discovery → activation contract. No production data."""

import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import make_mocked_request

os.environ.setdefault("JWT_SECRET", "test-jwt-secret")
import web
from analytics import AnalyticsStore
from web_app import discovery
from web_app.discovery_report import discovery_report
from web_app.handlers import analytics, chat_stream, pages
from web_state import ChatTurnState

SESSION = "s-mq9nf310-ab123456"
RUN = "a" * 20


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.store = AnalyticsStore(td.name + "/analytics.db")
        self.enterContext(patch.object(web, "_analytics", self.store))
        self.enterContext(patch.object(web, "_authenticate", return_value={}))
        self.enterContext(
            patch.dict(os.environ, UNCHAINED_LANDING_EXPERIMENT="0", UNCHAINED_SEARCH_HANDOFF="0")
        )

    def signal(self, page, event, *, route="/first-look", session=SESSION, **extra):
        raw = dict(route=route, session_id=session, page_view_id=page, event=event, **extra)
        payload, error = web._coerce_analytics_event_payload(raw, None)
        self.assertFalse(error)
        return self.store.track(**payload)

    def test_upgrade_preserves_duplicate_legacy_ids_without_importing_old_journeys(self):
        path = self.store.db_path + ".legacy"
        page = discovery.new_page_id()
        load_id = f"discovery_loaded:{page}:"
        rows = [
            ("page_view", "page", "{}"),
            ("discovery_loaded", load_id, "{}"),
            ("discovery_loaded", load_id, "{}"),
            ("discovery_result_visible", "result", '{"run_id":["invalid"]}'),
            ("first_look_run_accepted", "old-run", json.dumps({"run_id": RUN})),
            ("cta_click", "reused", "{}"),
            ("cta_click", "reused", "{}"),
        ]
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("""CREATE TABLE analytics_events (
                id INTEGER PRIMARY KEY, ts REAL, event TEXT, event_id TEXT, session_id TEXT,
                page_view_id TEXT, visitor_id TEXT, user_id TEXT, user_type TEXT, route TEXT,
                referrer_path TEXT, source TEXT, status_code INTEGER, meta_json TEXT)""")
            conn.executemany(
                """INSERT INTO analytics_events
                   (ts, session_id, page_view_id, route, source, event, event_id, meta_json)
                   VALUES (?, ?, ?, '/first-look', 'server', ?, ?, ?)""",
                [(time.time() - 10, SESSION, page, *row) for row in rows],
            )

        self.store = AnalyticsStore(path)
        before = discovery_report(self.store, 1)
        self.assertFalse(before["cohorts"])
        self.assertEqual(before["coverage"]["server_starts"], 0)
        self.store.track("page_view", route="/first-look", page_view_id=page)
        self.assertTrue(self.signal(page, "discovery_loaded"))
        self.store = AnalyticsStore(path)
        self.assertFalse(self.signal(page, "discovery_loaded"))
        self.assertEqual(discovery_report(self.store, 1)["cohorts"]["demo_other"]["sessions"], 1)
        with self.store._conn_ctx() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT event, event_id, meta_json FROM analytics_events WHERE ingest_version IS NULL ORDER BY id"
                ).fetchall(),
                rows,
            )

    def test_report_skips_invalid_run_metadata_and_unknown_signal_names(self):
        page = discovery.new_page_id()
        self.store.track("page_view", route="/first-look", page_view_id=page)
        self.signal(page, "discovery_loaded")
        for event in (
            "first_look_run_accepted",
            "discovery_result_visible",
            "discovery_first_task_completed",
        ):
            self.store.track(
                event,
                route="/first-look",
                page_view_id=page,
                session_id=SESSION,
                source="server",
                meta={"run_id": ["invalid"]},
            )
        report = discovery_report(self.store, 1)
        self.assertEqual(report["coverage"]["server_starts"], 0)
        self.assertNotIn("first_task_completed", report["cohorts"]["demo_other"])

    async def test_real_navigation_ids_and_session_stable_opt_in(self):
        request = make_mocked_request("GET", "/?landing_variant=workspace_first_v1")
        response = await web.handle_index(request)
        self.assertNotIn("uc_entry_v1", response.cookies)
        self.assertIn('href="#start" class="cta-btn" data-analytics-cta="landing_setup_hero"', response.text)
        self.assertIn("landing_first_look_hero", response.text)
        self.assertIn("no-store", response.headers["Cache-Control"])
        os.environ["UNCHAINED_LANDING_EXPERIMENT"] = "1"
        with patch.object(web.secrets, "choice", return_value="demo_first_v1"):
            demo = await web.handle_index(request)
        self.assertIn('class="cta-btn" data-analytics-cta="landing_first_look_hero"', demo.text)
        self.assertNotIn("landing_setup_hero", demo.text)
        with patch.object(web.secrets, "choice", return_value="workspace_first_v1"):
            arm = await web.handle_index(request)
        self.assertIn("landing_workspace_hero", arm.text)
        self.assertNotIn("landing_first_look_hero", arm.text)
        self.assertTrue(arm.cookies["uc_entry_v1"]["httponly"])
        self.assertFalse(arm.cookies["uc_entry_v1"].get("max-age"))
        cookie = {"Cookie": "uc_entry_v1=workspace_first_v1"}
        with patch.object(web.secrets, "choice", side_effect=AssertionError):
            repeat = await web.handle_index(make_mocked_request("GET", "/", headers=cookie))
        self.assertIn("landing_workspace_hero", repeat.text)
        legacy = await web.handle_index(make_mocked_request("GET", "/?ui=v3", headers=cookie))
        self.assertNotIn("uc_entry_v1", legacy.cookies)
        cohorts = discovery_report(self.store, 1)["cohorts"]
        self.assertEqual(cohorts["workspace_first_v1"]["unmatched_requests"], 2)

    async def test_contextual_prefill_requires_exact_handoff_and_flag(self):
        path = "/first-look?task=search-result&ref=searchagentsky-result&from_result=ag0000000001"
        control = await pages.handle_first_look_page(make_mocked_request("GET", path))
        self.assertNotIn('id="verify-answer"', control.text)
        os.environ["UNCHAINED_SEARCH_HANDOFF"] = "1"
        page = await pages.handle_first_look_page(make_mocked_request("GET", path))
        self.assertIn('id="verify-answer"', page.text)
        self.assertIn("Prefilled, not run.", page.text)
        self.assertIn("https://searchagentsky.com/r/ag0000000001", page.text)
        invalid = await pages.handle_first_look_page(make_mocked_request("GET", path + "-bad"))
        self.assertNotIn('id="verify-answer"', invalid.text)
        pid = re.search('data-uc-view="([^"]+)"', page.text)[1]
        self.assertTrue(self.signal(pid, "discovery_loaded", meta={"prompt": "do not store"}))
        self.assertFalse(self.signal(pid, "discovery_loaded"))
        with self.store._conn_ctx() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT meta_json FROM analytics_events WHERE event='discovery_loaded'"
                ).fetchall(),
                [("{}",)],
            )
        report = discovery_report(self.store, 1)
        self.assertEqual(report["cohorts"]["sky_verify"]["sessions"], 1)
        self.assertEqual(report["cohorts"]["sky_tag_only"]["unmatched_requests"], 1)
        self.assertNotIn("ag0000000001", json.dumps(report))

    async def test_activation_and_demo_require_exact_links(self):
        home = discovery.new_page_id()
        demo = discovery.new_page_id()
        for route, pid in (("/", home), ("/first-look", demo)):
            self.store.track(
                "page_view",
                route=route,
                page_view_id=pid,
                meta={"landing_variant": "demo_first_v1", "ref": "unchained-hero-demo"},
            )
            self.signal(pid, "discovery_loaded", route=route)
            self.signal(pid, "discovery_visible", route=route)
        self.signal(demo, "discovery_primary_click")

        def server(event, page=demo, run=RUN, user="", sid=SESSION, **meta):
            self.store.track(
                event,
                source="server",
                page_view_id=page,
                user_id=user,
                session_id=sid,
                meta={"run_id": run, **meta},
            )

        server("first_look_run_accepted")
        server("first_look_run_terminal", outcome="completed")
        self.signal(demo, "discovery_result_visible", run_id="b" * 20)
        server("workspace_bridge_offline", page="trial", user="personal")
        server("workspace_bridge_online", page="trial", user="other")
        server("signup_created", page="trial", user="personal")
        server("workspace_task_accepted", page="trial", user="personal")
        server("workspace_task_terminal", page="trial", user="personal", outcome="error")
        counts = discovery_report(self.store, 1)["cohorts"]["demo_first_v1"]
        self.assertEqual(counts["visible_demo_completed"], 1)
        for key in ("result_visible", "connected_after_offline", "workspace_task_completed", "primary_click"):
            self.assertFalse(counts[key])
        self.signal(demo, "discovery_result_visible", run_id=RUN)
        server("workspace_bridge_online", page="trial", user="personal")
        server("workspace_task_accepted", page="trial", user="personal", run="c" * 20)
        server(
            "workspace_task_terminal",
            page="trial",
            user="personal",
            run="c" * 20,
            outcome="done",
            tool_result=True,
            has_output=True,
        )
        server("first_look_run_accepted", page="orphan", sid="other-tab", run="d" * 20)
        report = discovery_report(self.store, 1)
        self.assertEqual(report["coverage"]["unmatched_starts"], 1)
        self.assertEqual(report["coverage"]["server_starts"], 2)
        for group in ("demo_first_v1", "demo_home_link"):
            self.assertFalse(report["cohorts"][group]["first_task_completed"])
            for key in ("result_visible", "signup", "connected_after_offline", "workspace_task_completed"):
                self.assertEqual(report["cohorts"][group][key], 1)
        self.assertNotIn("personal", json.dumps(report))
        self.assertNotIn(SESSION, json.dumps(report))

    def test_fetch_headers_installed_before_chat_transport_is_captured(self):
        for workspace in (True, False):
            html = pages._render_hosted_chat_page(web, workspace=workspace)
            self.assertLess(
                html.index("window.fetch = function"), html.index('id="signed-chat-reconnect-runtime"')
            )

    async def test_failed_workspace_dispatch_does_not_create_a_task_terminal(self):
        turn = ChatTurnState(owner_user_id="personal", owner_key_hash="key", session_id="chat", req_id="req")
        activation = {
            "session_id": SESSION,
            "route": "/trial",
            "user_id": "personal",
            "source": "server",
            "page_view_id": "pv-mq9nf310-ab123456",
        }
        core = SimpleNamespace(_track_event=Mock())
        ws = SimpleNamespace(send_json=AsyncMock(side_effect=ConnectionError("agent unavailable")))
        with self.assertRaises(ConnectionError):
            await chat_stream._send_workspace_turn(core, None, turn, ws, {"type": "user_message"}, activation)
        self.assertIsNone(turn.activation_context)
        with patch.object(chat_stream, "_broadcast_overlay"), patch.object(chat_stream, "_finish_credit_run"):
            chat_stream._publish_turn_failure(core, turn, "Failed to reach chat agent")
        core._track_event.assert_not_called()

        ws = SimpleNamespace(send_json=AsyncMock())
        await chat_stream._send_workspace_turn(core, None, turn, ws, {"type": "user_message"}, activation)
        self.assertRegex(turn.activation_context["meta"]["run_id"], r"^[a-f0-9]{20}$")
        core._track_event.assert_called_once()
        accepted = core._track_event.call_args
        self.assertEqual(accepted.args[1], "workspace_task_accepted")
        self.assertEqual(accepted.kwargs["meta"]["run_id"], turn.activation_context["meta"]["run_id"])

    async def test_closed_cohort_bridge_transition_and_first_tool_task(self):
        now = time.time()
        home = discovery.new_page_id()
        self.store.track(
            "page_view", route="/", page_view_id=home, meta={"landing_variant": "workspace_first_v1"}
        )
        self.signal(home, "discovery_loaded", route="/")
        self.signal(home, "discovery_visible", route="/")
        request = make_mocked_request(
            "GET",
            "/web/chat/status",
            headers={
                "X-Unchained-Analytics-Session": SESSION,
                "X-Unchained-Analytics-Route": "/trial",
                "X-Unchained-Analytics-Page-View": "pv-mq9nf310-ab123456",
            },
        )
        auth = {"user_id": "personal", "auth_method": "session", "key_hash": "key", "agent_id": "local"}
        bridge = {
            "bridge_agent_id": "local",
            "bridge_status_reason": "profile_offline",
            "bridge_connected": False,
        }
        with (
            patch.object(web, "_authenticate", return_value=auth),
            patch.object(web, "_resolve_bridge_agent", AsyncMock(return_value=bridge)),
        ):
            await web.handle_chat_status(request)
            bridge.update(bridge_connected=True, bridge_status_reason="online")
            await web.handle_chat_status(request)
        context = discovery.workspace_context(web, request, auth, bridge)
        web._track_event(request, "workspace_task_accepted", **context, meta={"run_id": RUN})
        turn = ChatTurnState(owner_user_id="personal", owner_key_hash="key", session_id="chat", req_id="req")
        turn.activation_context = {**context, "meta": {"run_id": RUN}}
        with patch.object(chat_stream, "_broadcast_overlay"), patch.object(chat_stream, "_finish_credit_run"):
            for kind in ("tool_start", "tool_result", "text", "done"):
                chat_stream._publish_turn_event(web, turn, {"type": kind, "data": "private output"})
        report = discovery_report(self.store, 1, now=now + 3600)
        counts = report["cohorts"]["workspace_first_v1"]
        self.assertEqual(counts["closed_sessions"], 1)
        self.assertEqual(counts["closed_connected_then_first_task_completed"], 1)
        with self.store._conn_ctx() as conn:
            meta = conn.execute(
                "SELECT meta_json FROM analytics_events WHERE event='workspace_task_terminal'"
            ).fetchone()[0]
        self.assertNotIn("private output", meta)

    def test_unrelated_handoff_missing_terminal_and_late_activation(self):
        now = time.time()
        for route, meta in (("/", {}), ("/first-look", {"ref": "searchagentsky-result"})):
            page = discovery.new_page_id()
            self.store.track("page_view", route=route, page_view_id=page, meta=meta)
            self.signal(page, "discovery_loaded", route=route)
        self.store.track(
            "first_look_run_accepted",
            session_id=SESSION,
            page_view_id=page,
            source="server",
            meta={"run_id": RUN},
        )
        self.store.track(
            "workspace_bridge_online", source="server", user_id="personal", session_id=SESSION, now=now + 1900
        )
        report = discovery_report(self.store, 1, now=now + 3600)["cohorts"]
        self.assertFalse(report["homepage_default"]["demo_started"])
        self.assertTrue(report["sky_tag_only"]["demo_missing_terminal"])
        self.assertTrue(report["sky_tag_only"]["bridge_unknown"])

    async def test_redirect_signups_carry_only_a_bounded_tab_hint(self):
        from web_app.handlers import auth_admin

        config = {
            "GITHUB_CLIENT_ID": "id",
            "GITHUB_CLIENT_SECRET": "secret",
            "FACEBOOK_APP_ID": "id",
            "FACEBOOK_APP_SECRET": "secret",
        }
        for provider, name in (("facebook", "uc_fb_oauth_tab"), ("github", "uc_gh_oauth_tab")):
            start = getattr(auth_admin, f"handle_{provider}_start")
            callback = getattr(auth_admin, f"handle_{provider}_callback")
            with patch.dict(os.environ, config), self.subTest(provider=provider):
                request = make_mocked_request(
                    "GET",
                    f"/auth/{provider}/start?source=trial",
                    headers={"Cookie": "uc_start_tab=" + SESSION},
                )
                response = await start(request)
                self.assertNotIn(SESSION, response.headers["Location"])
                self.assertTrue(response.cookies[name]["httponly"])
                self.assertEqual(response.cookies[name].value, SESSION)
                self.assertEqual(int(response.cookies["uc_start_tab"]["max-age"]), 0)
                invalid = make_mocked_request(
                    "GET", f"/auth/{provider}/callback?state=invalid", headers={"Cookie": f"{name}={SESSION}"}
                )
                rejected = await callback(invalid)
                self.assertEqual(int(rejected.cookies[name]["max-age"]), 0)
                self.assertFalse(discovery.tab_cookie(SimpleNamespace(cookies={name: "raw-input"}), name))
        with self.store._conn_ctx() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM analytics_events WHERE event='signup_created'").fetchone()[
                    0
                ],
                0,
            )

    async def test_exclusions_and_admin_access(self):
        for traffic in ("internal", "synthetic"):
            await web.handle_index(make_mocked_request("GET", "/?uc_traffic=" + traffic))
        pid = discovery.new_page_id()
        self.store.track("page_view", route="/", page_view_id=pid)
        self.signal(pid, "discovery_automation", route="/")
        req = make_mocked_request("GET", "/admin/analytics/funnel?funnel=discovery&days=28")
        with patch.object(analytics, "_is_admin", return_value=False):
            self.assertEqual((await analytics.handle_admin_analytics_funnel(req)).status, 403)
        with patch.object(analytics, "_is_admin", return_value=True):
            report = json.loads((await analytics.handle_admin_analytics_funnel(req)).text)
        self.assertEqual(report["excluded_requests"], {"internal": 1, "synthetic": 1, "automation": 1})
        self.assertFalse(report["cohorts"])

    def test_reserved_and_malformed_signals(self):
        for name in (
            "workspace_bridge_online",
            "workspace_bridge_offline",
            "workspace_task_accepted",
            "workspace_task_terminal",
            "page_view",
            "signup_created",
            "discovery_untrusted",
            "discovery_result_visible",
            "discovery_ready",
        ):
            payload, err = web._coerce_analytics_event_payload(
                {
                    "event": name,
                    "route": "/",
                    "session_id": SESSION,
                    "page_view_id": discovery.new_page_id(),
                    "source": "server",
                },
                None,
            )
            self.assertIsNone(payload)
            self.assertTrue(err)

    def test_personal_bridge_only_and_compatibility_done_is_not_success(self):
        core = SimpleNamespace(HEADLESS_AGENT_ID="remote", TRIAL_AGENT_ID="model", _track_event=Mock())
        req = make_mocked_request(
            "GET",
            "/web/chat/status",
            headers={
                "X-Unchained-Analytics-Session": SESSION,
                "X-Unchained-Analytics-Route": "/workspace",
                "X-Unchained-Analytics-Page-View": "pv-mq9nf310-ab123456",
            },
        )
        auth = {"user_id": "personal", "auth_method": "session"}
        bridge = {"bridge_agent_id": "remote", "bridge_status_reason": "online"}
        self.assertIsNone(discovery.workspace_context(core, req, auth, bridge))
        bridge.update(bridge_agent_id="local", bridge_status_reason="resolution_error")
        self.assertIsNone(discovery.workspace_context(core, req, auth, bridge))
        bridge.update(bridge_status_reason="online")
        turn = ChatTurnState(owner_user_id="personal", owner_key_hash="key", session_id="chat", req_id="req")
        turn.activation_context = {
            **discovery.workspace_context(core, req, auth, bridge),
            "meta": {"run_id": RUN},
        }
        with patch.object(chat_stream, "_broadcast_overlay"), patch.object(chat_stream, "_finish_credit_run"):
            chat_stream._publish_turn_event(core, turn, {"type": "error"})
            chat_stream._publish_turn_event(core, turn, {"type": "done"})
        core._track_event.assert_called_once()
        self.assertEqual(core._track_event.call_args.kwargs["meta"]["outcome"], "error")
