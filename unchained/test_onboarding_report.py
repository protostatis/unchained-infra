import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("JWT_SECRET", "test-jwt-secret")
import web
from analytics import AnalyticsStore
from web_app import discovery
from web_app.handlers import analytics
from web_app.onboarding_report import CHANGE, DAY, onboarding_report


class OnboardingReportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = AnalyticsStore(db_path=str(Path(tmp.name) / "events.db"))

    def record(self, event, user="first-user", offset=0, **kwargs):
        self.store.track(event, user_id=user, now=CHANGE + offset, **kwargs)

    def test_cutoff_deduplication_and_installer_user_agents(self):
        curl = SimpleNamespace(headers={"User-Agent": "curl/8.0"}, remote="127.0.0.1", path="/")
        self.record("signup_created", offset=-7 * DAY)
        self.record("signup_created", user="bot", request=curl)
        self.record("signup_created", user="second-user")
        self.record("page_view", route="/setup", offset=-60)
        self.record("page_view", route="/install", offset=-50)
        self.record("install_bootstrap_success", request=curl, offset=-10)
        self.record("install_bootstrap_success", request=curl, offset=-5)
        self.record("installer_download_start")  # exactly at end of window
        self.record("install_claim_approve", user="returning")
        self.record("install_token_issued", user="second-user", offset=-5)
        report = onboarding_report(self.store, 28, now=CHANGE + DAY)
        old = report["cohorts"]["before_dec_27"]["closed"]
        new = report["cohorts"]["from_dec_27"]["open"]
        self.assertEqual(old["signups"], 1)
        self.assertEqual(old["bootstrap_succeeded"], 1)
        self.assertEqual(old["installer_page"], 1)
        self.assertEqual(old["installer_requested"], 0)
        self.assertEqual(new["signups"], 1)
        self.assertEqual(sum(new.values()), 1)
        self.assertNotIn("first-user", json.dumps(report))

    def test_matching_successful_task_and_account(self):
        meta = dict(run_id="r1", outcome="done", tool_result=True, has_output=True)
        for user in ("a", "b"):
            self.record("signup_created", user)
            self.record("workspace_bridge_online", user, source="server")
        self.record("workspace_task_accepted", "a", source="server", meta=meta)
        self.record("workspace_task_terminal", "b", source="server", meta=meta)
        self.record("workspace_task_terminal", "a", source="server", meta={**meta, "has_output": False})
        self.record("workspace_task_terminal", "a", source="web", meta=meta)

        def outcomes():
            return onboarding_report(self.store, 28, now=CHANGE + DAY)["cohorts"]["from_dec_27"]["open"]

        self.assertEqual(outcomes()["task_completed"], 0)
        self.record("workspace_task_terminal", "a", source="server", meta=meta)
        self.assertEqual(outcomes()["task_completed"], 1)
        self.assertEqual(outcomes()["browser_seen_online"], 2)

    def test_client_cannot_submit_install_milestones(self):
        for event in ("install_claim_approve", "install_bootstrap_success", "install_token_issued",
                      "installer_download_start", "agent_zip_download_start", "desktop_download_start"):
            payload, error = web._coerce_analytics_event_payload({"event": event}, None)
            self.assertIsNone(payload)
            self.assertIn("reserved", error)

    def test_historical_inferred_click_is_not_a_click(self):
        self.record("google_signin_click", route="/trial", meta={"inferred": True})
        row, = self.store._load_window_rows(CHANGE)
        self.assertEqual(row["meta"], {"inferred": True})
        self.assertEqual(self.store._step_for_event("auth_inline_gsi", row), "")

    def test_legacy_metadata_is_normalized_before_funnel_classification(self):
        self.record("auth_google_attempt", route="/trial")
        for raw in ("null", "[]", '"text"', "{invalid"):
            with self.subTest(raw=raw):
                with self.store._conn_ctx() as conn:
                    conn.execute("UPDATE analytics_events SET meta_json = ?", (raw,))
                row, = self.store._load_window_rows(CHANGE)
                self.assertEqual(row["meta"], {})
                self.assertEqual(self.store._step_for_event("auth_inline_gsi", row), "auth_google_attempt")

    async def test_admin_only_and_default_window(self):
        req = SimpleNamespace(query={"funnel": "onboarding"})
        with patch.object(analytics, "_is_admin", return_value=False):
            self.assertEqual((await analytics.handle_admin_analytics_funnel(req)).status, 403)
        with patch.object(analytics, "_is_admin", return_value=True), patch.object(web, "_analytics", self.store):
            response = await analytics.handle_admin_analytics_funnel(req)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text)["days"], 28)

    def test_install_status_requires_personal_session(self):
        req = SimpleNamespace(headers={
            "X-Unchained-Analytics-Session": "s-mq9nf310-ab123456",
            "X-Unchained-Analytics-Route": "/install",
            "X-Unchained-Analytics-Page-View": "pv-mq9nf310-ab123456",
        })
        auth = {"user_id": "personal", "auth_method": "session"}
        bridge = {"bridge_agent_id": "personal-test", "bridge_status_reason": "online",
                  "bridge_connected": True}
        self.assertEqual(discovery.workspace_context(web, req, auth, bridge)["route"], "/install")
        auth["auth_method"] = "api_key"
        self.assertIsNone(discovery.workspace_context(web, req, auth, bridge))


if __name__ == "__main__":
    unittest.main()
