"""Contract tests for web surface area.

These tests protect public routes and exported template contracts while
`web.py` is gradually split into modules.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch
import os

from aiohttp import web as aiohttp_web

os.environ.setdefault("JWT_SECRET", "test-jwt-secret")

import web
from web_app.templates import CHROME_TAX_HTML


class TestWebRouteContracts(unittest.TestCase):
    """Ensure runtime app wiring continues to expose expected public routes."""

    def _runtime_routes(self) -> set[tuple[str, str]]:
        captured: dict[str, object] = {}

        def _fake_run_app(app, *args, **kwargs):
            del args, kwargs
            captured["app"] = app

        with patch.object(
            web.argparse.ArgumentParser,
            "parse_args",
            return_value=SimpleNamespace(host="127.0.0.1", port=8080),
        ):
            with patch.object(web.web, "run_app", side_effect=_fake_run_app):
                with patch("builtins.print"):
                    web.main()

        app = captured.get("app")
        self.assertIsNotNone(app, "main() should pass an app to web.run_app")
        return {
            (route.method, route.resource.canonical)
            for route in app.router.routes()
            if route.method in {"GET", "POST"}
        }

    def test_main_registers_public_routes(self):
        actual = self._runtime_routes()
        expected = {
            ("GET", "/favicon.svg"),
            ("GET", "/web/static/signed-chat-reconnect.js"),
            ("GET", "/web/static/workbench.css"),
            ("GET", "/internal/health"),
            ("GET", "/"),
            ("GET", "/unbrowser"),
            ("GET", "/go/unbrowser-connect"),
            ("GET", "/go/unbrowser-github"),
            ("GET", "/go/unbrowser-smithery"),
            ("GET", "/web/unbrowser/sources"),
            ("GET", "/web/unbrowser/runtime"),
            ("GET", "/web/unbrowser/stream"),
            ("GET", "/tab"),
            ("GET", "/mcp-guide"),
            ("GET", "/mcp/setup"),
            ("GET", "/test"),
            ("GET", "/privacy"),
            ("GET", "/privacy-policy"),
            ("GET", "/data-deletion"),
            ("POST", "/auth/google"),
            ("GET", "/auth/facebook/start"),
            ("GET", "/auth/facebook/callback"),
            ("GET", "/auth/github/start"),
            ("GET", "/auth/github/callback"),
            ("POST", "/auth/logout"),
            ("GET", "/auth/me"),
            ("POST", "/web/analytics/event"),
            ("POST", "/web/analytics/events"),
            ("POST", "/web/cmd"),
            ("GET", "/setup"),
            ("GET", "/admin"),
            ("GET", "/admin/users"),
            ("GET", "/admin/analytics/funnel"),
            ("GET", "/admin/pending"),
            ("POST", "/admin/approve"),
            ("POST", "/admin/reject"),
            ("GET", "/admin/settings/hosted-models"),
            ("POST", "/admin/settings/hosted-models"),
            ("GET", "/chat"),
            ("GET", "/trial"),
            ("GET", "/workspace"),
            ("GET", "/workspace/"),
            ("GET", "/chat-gemini"),
            ("GET", "/first-look"),
            ("GET", "/first-look-preview"),
            ("GET", "/demo"),
            ("GET", "/labs/research-desk"),
            ("GET", "/labs/you-navigate"),
            ("GET", "/labs/x-manager"),
            ("GET", "/app"),
            ("GET", "/chat/ws"),
            ("POST", "/web/chat"),
            ("POST", "/web/chat/cancel"),
            ("GET", "/web/chat/active"),
            ("GET", "/web/chat/events"),
            ("POST", "/web/labs/you-navigate/run"),
            ("POST", "/web/labs/x-manager/run"),
            ("GET", "/web/chat/status"),
            ("GET", "/web/first-look/preflight"),
            ("GET", "/web/first-look/preview/ws"),
            ("POST", "/web/chat/update-client"),
            ("POST", "/web/first-look/signal"),
            ("POST", "/web/chat/install-research-desk"),
            ("GET", "/web/chat/history"),
            ("POST", "/web/chat/new"),
            ("POST", "/web/chat/new/ack"),
            ("GET", "/web/chat/slots"),
            ("POST", "/web/chat/switch"),
            ("GET", "/web/download-agent"),
            ("GET", "/install.sh"),
            ("POST", "/web/install-token"),
            ("POST", "/web/install/bootstrap"),
            ("GET", "/install/{token}"),
            ("GET", "/trial/connector"),
            ("POST", "/trial/token"),
            ("GET", "/trial/windows/script"),
            ("GET", "/trial/{token}"),
            ("GET", "/web/agent/version"),
            ("GET", "/web/agent/files"),
            ("GET", "/web/research-desk/files"),
            ("GET", "/web/provision/profiles"),
            ("POST", "/web/provision/start"),
            ("GET", "/web/provision/status"),
            ("POST", "/web/provision/confirm"),
            ("POST", "/web/provision/save-manual"),
            ("POST", "/web/provision/revoke"),
            ("GET", "/scheduler"),
            ("GET", "/web/scheduler/jobs"),
            ("POST", "/web/scheduler/jobs"),
            ("POST", "/web/scheduler/preview"),
            ("GET", "/web/scheduler/history"),
            ("POST", "/web/scheduler/agent/list"),
            ("POST", "/web/scheduler/agent/preview"),
            ("POST", "/web/scheduler/agent/upsert"),
            ("POST", "/web/scheduler/agent/delete"),
        }
        if not web.GOOGLE_CLIENT_ID:
            expected.add(("POST", "/auth/dev"))

        for route in expected:
            self.assertIn(route, actual, f"missing runtime route: {route}")

    def test_internal_health_handler_is_unauthenticated_and_minimal(self):
        response = asyncio.run(web.handle_internal_health(None))
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.text), {"status": "ok"})

    def test_workbench_asset_is_served_as_css_and_404s_when_absent(self):
        response = asyncio.run(web.handle_workbench_asset(None))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "text/css")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        # The served body is the shipped asset, not an inline copy.
        served = response.text
        self.assertIn("body.agent-shell-workbench", served)
        self.assertEqual(
            served,
            (
                Path(web.__file__).with_name("web_app")
                / "static"
                / "workbench.css"
            ).read_text(encoding="utf-8"),
        )

        with patch.object(web, "_WORKBENCH_ASSET", Path("/nonexistent/workbench.css")):
            missing = asyncio.run(web.handle_workbench_asset(None))
        self.assertEqual(missing.status, 404)


class TestHostedWorkspaceRouting(unittest.IsolatedAsyncioTestCase):
    def _core(self, auth_info):
        return SimpleNamespace(
            _track_page_view=Mock(),
            _track_redirect=Mock(),
            _authenticate=Mock(return_value=auth_info),
            _is_pending_user=lambda info: bool(info and info.get("pending")),
            TRIAL_CHAT_HTML=(
                "<!DOCTYPE html><title>__HOSTED_PAGE_TITLE__</title>"
                "<script>const hostedWorkspaceMode = __HOSTED_WORKSPACE_MODE__;</script>"
            ),
            GOOGLE_CLIENT_ID="client-id",
            inject_google_client_id=lambda html, _client_id: html,
        )

    async def test_trial_callback_resumes_only_the_guided_installer(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "funded"})
        with patch.object(pages, "_core", return_value=core), \
                patch.object(pages, "_has_received_hosted_credit", new=AsyncMock(return_value=True)):
            for target, expected in (
                ("/install?ref=signup&setup=trial&private=drop", "/install?ref=signup&setup=trial"),
                ("/install?setup=agent", "/workspace"),
                ("/install?setup=trial&setup=agent", "/workspace"),
                ("//other.example/install?setup=trial", "/workspace"),
                ("/workspace", "/workspace"),
            ):
                with self.subTest(target=target), self.assertRaises(aiohttp_web.HTTPFound) as raised:
                    await pages.handle_trial_page(SimpleNamespace(query={"next": target}))
                self.assertEqual(raised.exception.headers["Location"], expected)

    async def test_trial_installer_callback_with_pending_session(self):
        from web_app.handlers import pages

        request = SimpleNamespace(query={"next": "/install?setup=trial", "auth_pending": "1"})
        # Pending accounts without a key need the review screen. A trial user
        # with an active key already has authenticated trial access via /auth/me.
        with patch.object(pages, "_core", return_value=self._core(None)):
            self.assertEqual((await pages.handle_trial_page(request)).status, 200)
        core = self._core({"user_id": "trial", "pending": True, "user_type": "trial"})
        with patch.object(pages, "_core", return_value=core), self.assertRaises(aiohttp_web.HTTPFound) as raised:
            await pages.handle_trial_page(request)
        self.assertEqual(raised.exception.headers["Location"], "/install?setup=trial")

    async def test_funded_trial_request_redirects_to_workspace(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-funded", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=True),
            ),
        ):
            with self.assertRaises(aiohttp_web.HTTPFound) as raised:
                await pages.handle_trial_page(SimpleNamespace())
        self.assertEqual(raised.exception.headers["Location"], "/workspace")
        core._track_redirect.assert_called_once()

    async def test_unfunded_trial_renders_trial_mode(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-trial", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=False),
            ),
        ):
            response = await pages.handle_trial_page(SimpleNamespace())
        body = response.text
        self.assertIn("<title>Unchained Trial</title>", body)
        self.assertIn("const hostedWorkspaceMode = false;", body)
        self.assertNotIn("__HOSTED_", body)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_trial_returns_503_when_credit_lookup_fails(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-funded", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=None),
            ),
        ):
            with self.assertRaises(aiohttp_web.HTTPServiceUnavailable) as raised:
                await pages.handle_trial_page(SimpleNamespace())
        self.assertEqual(
            raised.exception.text,
            "Hosted access is temporarily unavailable. Please retry shortly.",
        )

    async def test_workspace_requires_authentication(self):
        from web_app.handlers import pages

        core = self._core(None)
        with patch.object(pages, "_core", return_value=core):
            with self.assertRaises(aiohttp_web.HTTPFound) as raised:
                await pages.handle_workspace_page(SimpleNamespace())
        self.assertEqual(
            raised.exception.headers["Location"], "/trial?next=/workspace"
        )

    async def test_workspace_rejects_pending_account(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-pending", "pending": True})
        with patch.object(pages, "_core", return_value=core):
            with self.assertRaises(aiohttp_web.HTTPFound) as raised:
                await pages.handle_workspace_page(SimpleNamespace())
        self.assertEqual(raised.exception.headers["Location"], "/trial")

    async def test_funded_workspace_renders_workspace_mode(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-funded", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=True),
            ),
        ):
            response = await pages.handle_workspace_page(SimpleNamespace())
        body = response.text
        self.assertIn("<title>Unchained Workspace</title>", body)
        self.assertIn("const hostedWorkspaceMode = true;", body)
        self.assertNotIn("__HOSTED_", body)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_unfunded_workspace_returns_to_trial(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-trial", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=False),
            ),
        ):
            with self.assertRaises(aiohttp_web.HTTPFound) as raised:
                await pages.handle_workspace_page(SimpleNamespace())
        self.assertEqual(raised.exception.headers["Location"], "/trial")

    async def test_workspace_returns_503_when_credit_lookup_fails(self):
        from web_app.handlers import pages

        core = self._core({"user_id": "u-funded", "pending": False})
        with (
            patch.object(pages, "_core", return_value=core),
            patch.object(
                pages,
                "_has_received_hosted_credit",
                new=AsyncMock(return_value=None),
            ),
        ):
            with self.assertRaises(aiohttp_web.HTTPServiceUnavailable) as raised:
                await pages.handle_workspace_page(SimpleNamespace())
        self.assertEqual(
            raised.exception.text,
            "Hosted workspace is temporarily unavailable. Please retry shortly.",
        )

    async def test_workspace_eligibility_uses_total_granted_credit(self):
        from web_app.handlers import pages

        ledger = SimpleNamespace(
            get_account=Mock(
                side_effect=[
                    {"total_granted_micro_usd": 1, "remaining_micro_usd": 0},
                    {"total_granted_micro_usd": 0, "remaining_micro_usd": 999},
                ]
            )
        )
        core = SimpleNamespace(_auth=SimpleNamespace(db_path="/tmp/auth.db"))
        with patch("credit.CreditLedger", return_value=ledger):
            self.assertTrue(
                await pages._has_received_hosted_credit(
                    core, {"user_id": "u-funded"}
                )
            )
            self.assertFalse(
                await pages._has_received_hosted_credit(
                    core, {"user_id": "u-unfunded"}
                )
            )
        self.assertEqual(
            ledger.get_account.call_args_list,
            [call("u-funded"), call("u-unfunded")],
        )


class TestWebTemplateContracts(unittest.TestCase):
    """Ensure web templates keep stable exported symbols."""

    def test_chat_pages_exported(self):
        templates = [
            "LANDING_HTML",
            "UNBROWSER_PAGE_HTML",
            "BRANDED_TAB_HTML",
            "HTML",
            "TRIAL_CHAT_HTML",
            "CHAT_GEMINI_HTML",
            "HEADLESS_DEMO_HTML",
            "FIRST_LOOK_PREVIEW_HTML",
            "CLAUDE_CHAT_HTML",
            "SCHEDULER_HTML",
            "SETUP_HTML",
            "ADMIN_HTML",
        ]
        for name in templates:
            value = getattr(web, name, "")
            self.assertIsInstance(value, str, f"{name} should be a string")
            self.assertIn("<!DOCTYPE html>", value, f"{name} should be full HTML")

    def test_template_js_contract_markers(self):
        self.assertIn("showInstallCmd", web.CLAUDE_CHAT_HTML)
        self.assertIn("/labs/research-desk", web.HEADLESS_DEMO_HTML)
        self.assertIn("copyInstallCmd", web.CLAUDE_CHAT_HTML)
        self.assertIn("closeInstallModal", web.CLAUDE_CHAT_HTML)
        self.assertIn("/web/chat/update-client", web.CLAUDE_CHAT_HTML)
        self.assertIn("/web/chat/update-client", web.SETUP_HTML)
        self.assertIn("/web/chat/update-client", web.INSTALL_ONBOARD_HTML)
        self.assertIn('id="modelsel"', web.CLAUDE_CHAT_HTML)
        self.assertIn("model: currentModel()", web.CLAUDE_CHAT_HTML)
        self.assertIn('id="f-model"', web.SCHEDULER_HTML)
        self.assertIn("getSchedulerModelValue()", web.SCHEDULER_HTML)
        self.assertIn("loadSchedulerOpenCodeModels()", web.SCHEDULER_HTML)
        self.assertIn("data.opencode_models", web.SCHEDULER_HTML)
        self.assertIn("opencode-cli:", web.SCHEDULER_HTML)
        self.assertIn("codex-sdk:codex-mini-latest", web.SCHEDULER_HTML)
        self.assertIn("codex-sdk:gpt-5.6-sol", web.SCHEDULER_HTML)
        self.assertIn("codex-sdk:gpt-5.6-luna", web.SCHEDULER_HTML)
        self.assertIn("codex-sdk:gpt-5.5", web.SCHEDULER_HTML)
        self.assertIn("codex-cli:gpt-5.6-sol", web.SCHEDULER_HTML)
        self.assertIn("codex-cli:gpt-5.6-terra", web.SCHEDULER_HTML)
        self.assertIn("codex-cli:gpt-5.6-luna", web.SCHEDULER_HTML)
        scheduler_model_options = web.SCHEDULER_HTML.split(
            '<select id="f-model"', 1
        )[1].split("</select>", 1)[0]
        self.assertNotIn("codex-cli:gpt-5.3-codex-spark", scheduler_model_options)
        self.assertNotIn("codex-cli:gpt-5.5", scheduler_model_options)
        self.assertNotIn("codex-cli:gpt-5.4-mini", web.SCHEDULER_HTML)
        self.assertIn(
            "'codex-cli:gpt-5.3-codex-spark':'Codex CLI: GPT-5.3 Codex Spark (legacy)'",
            web.SCHEDULER_HTML,
        )
        self.assertIn(
            "'codex-cli:gpt-5.5':'Codex CLI: GPT-5.5 (legacy)'",
            web.SCHEDULER_HTML,
        )
        self.assertIn("'claude-sonnet-4-6':'Claude CLI: Sonnet 4.6 (legacy)'", web.SCHEDULER_HTML)
        self.assertIn("'claude-opus-4-7':'Claude CLI: Opus 4.7 (legacy)'", web.SCHEDULER_HTML)
        self.assertIn(
            "'claude-haiku-4-5-20251001':'Claude CLI: Haiku 4.5 (legacy)'",
            web.SCHEDULER_HTML,
        )
        self.assertIn("AbortController", web.SCHEDULER_HTML)
        self.assertIn("console.warn('OpenCode scheduler model load failed", web.SCHEDULER_HTML)
        self.assertIn("schedulerOpenCodeModelsLoaded", web.SCHEDULER_HTML)
        self.assertIn("SCHEDULER_OPENCODE_MODEL_CAP = 500", web.SCHEDULER_HTML)
        self.assertIn("credentials:'same-origin'", web.SCHEDULER_HTML)
        self.assertIn("missing opencode_models", web.SCHEDULER_HTML)
        self.assertIn("non-array opencode_models", web.SCHEDULER_HTML)
        self.assertIn("models loaded; use Custom for more", web.SCHEDULER_HTML)
        self.assertIn("exhausted retries", web.SCHEDULER_HTML)
        self.assertIn("openHistoryModal", web.SCHEDULER_HTML)

    def test_new_chat_recovery_and_guest_reset_contracts(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn("localStorage.getItem(_newChatStateKey())", trial)
        self.assertIn("localStorage.setItem(_newChatStateKey()", trial)
        self.assertIn("Another tab is finishing New Chat", trial)
        self.assertIn("localStorage.setItem(_sessionStoreKey(), sid)", trial)
        self.assertIn("feedback._dismissTimer = setTimeout", trial)
        self.assertIn("feedback.className === 'success'", trial)
        self.assertIn("}, 10000);", trial)

        guest = web.FIRST_LOOK_PREVIEW_HTML
        self.assertIn('id="new-chat-feedback" role="status" aria-live="polite"', guest)
        self.assertIn("let guestNewChatPending = false;", guest)
        self.assertIn("request_id: pending.request_id", guest)
        self.assertIn("clearGuestNewChatRequest(pending);", guest)
        self.assertIn("Could not start a fresh guest chat.", guest)

        chat_stream_source = (
            Path(__file__).with_name("web_app") / "handlers" / "chat_stream.py"
        ).read_text()
        self.assertIn('"new_chat_error",', chat_stream_source)

    def test_hosted_access_notice_distinguishes_trial_and_workspace(self):
        self.assertIn("const hostedWorkspaceMode = __HOSTED_WORKSPACE_MODE__;", web.TRIAL_CHAT_HTML)
        self.assertIn("function _hasReceivedHostedCredit()", web.TRIAL_CHAT_HTML)
        self.assertIn("window.location.replace('/workspace')", web.TRIAL_CHAT_HTML)
        self.assertIn("Hosted models draw from your account credit", web.TRIAL_CHAT_HTML)
        self.assertIn("No provider API key required", web.TRIAL_CHAT_HTML)
        self.assertNotIn("Configure provider / API key", web.TRIAL_CHAT_HTML)
        self.assertNotIn("10x better results", web.TRIAL_CHAT_HTML)
        self.assertNotIn("stronger model reasoning", web.TRIAL_CHAT_HTML)

    def test_workbench_presentation_is_opt_in_and_workspace_only(self):
        import types

        from template_utils import inject_google_client_id
        from web_app import templates
        from web_app.handlers import pages as pages_module

        self.assertIn(
            "const workbenchShellEnabled = __WORKBENCH_SHELL_ENABLED__;",
            web.TRIAL_CHAT_HTML,
        )

        def render(workspace, flag):
            core = types.SimpleNamespace(
                TRIAL_CHAT_HTML=web.TRIAL_CHAT_HTML,
                WORKBENCH_SHELL_ENABLED=flag,
                GOOGLE_CLIENT_ID="",
                inject_google_client_id=inject_google_client_id,
            )
            return pages_module._render_hosted_chat_page(core, workspace=workspace)

        self.assertIn("const workbenchShellEnabled = true;", render(True, True))
        self.assertIn("const workbenchShellEnabled = false;", render(True, False))
        # /workspace is the only surface that can switch the presentation on.
        self.assertIn("const workbenchShellEnabled = false;", render(False, True))

        for workspace in (False, True):
            for flag in (False, True):
                self.assertNotIn("__WORKBENCH_SHELL_ENABLED__", render(workspace, flag))

        # Flipping the flag must change nothing but that one boolean and the
        # stylesheet reference (the workbench layer ships as a static asset).
        enabled = render(True, True).replace("const workbenchShellEnabled = true;", "BOOL")
        disabled = render(True, False).replace("const workbenchShellEnabled = false;", "BOOL")
        ref = '<link rel="stylesheet" href="/web/static/workbench.css">'
        self.assertIn(ref, enabled)
        self.assertNotIn(ref, disabled)
        self.assertEqual(enabled.replace(ref + "\n", "", 1), disabled)

        # Fail closed when the server does not export the flag at all.
        bare = types.SimpleNamespace(
            TRIAL_CHAT_HTML=web.TRIAL_CHAT_HTML,
            GOOGLE_CLIENT_ID="",
            inject_google_client_id=inject_google_client_id,
        )
        self.assertIn(
            "const workbenchShellEnabled = false;",
            pages_module._render_hosted_chat_page(bare, workspace=True),
        )

        # The workbench layer ships as a static asset, never as an inline block in
        # the shared Agent View stylesheet: every rule must be scoped to the body
        # class so a stray request cannot restyle a shell that is not wearing it.
        # Checked per selector, not by substring.
        raw_style = templates._AGENT_VIEW_STYLE
        self.assertNotIn(
            "body.agent-shell-workbench",
            raw_style,
            "the workbench layer is back inside the shared stylesheet",
        )
        region = re.sub(
            r"/\*.*?\*/", "", templates._WORKBENCH_ASSET_REFS, flags=re.DOTALL
        )
        self.assertNotIn("{", region, "the asset reference must be markup, not CSS")
        workbench_css = (
            Path(templates.__file__).with_name("static") / "workbench.css"
        ).read_text(encoding="utf-8")
        region = re.sub(r"/\*.*?\*/", "", workbench_css, flags=re.DOTALL)
        region_selectors, region_rules = [], 0
        for block in region.split("}"):
            selector, sep, _ = block.partition("{")
            if not sep:
                continue
            region_rules += 1
            region_selectors.extend(
                part.strip() for part in selector.split(",") if part.strip()
            )
        self.assertGreater(region_rules, 0, "workbench styles are missing")
        for selector in region_selectors:
            self.assertTrue(
                selector.startswith("body.agent-shell-workbench"),
                f"unscoped workbench selector: {selector}",
            )

    def test_hosted_credit_explainer_auto_dismisses_after_thirty_seconds(self):
        trial = web.TRIAL_CHAT_HTML

        self.assertIn("#hosted-access-copy[hidden]{display:none}", trial)
        self.assertIn("function _setHostedAccessCopy(copy, message, autoDismiss)", trial)
        self.assertIn("autoDismissCopy = available > 0;", trial)
        self.assertIn("if (copy.hidden || copy._dismissTimer) return;", trial)
        self.assertIn("_setHostedAccessCopy(copy, copyText, autoDismissCopy);", trial)
        self.assertRegex(
            trial,
            re.compile(
                r"copy\._dismissTimer = setTimeout\(function\(\) \{.*?"
                r"copy\.hidden = true;.*?\}, 30000\);",
                re.DOTALL,
            ),
        )

    def test_hosted_model_policy_is_dynamic_and_enforced_at_both_boundaries(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn("function _applyHostedModelPolicy(policy)", trial)
        self.assertIn("data.hosted_model_policy", trial)
        self.assertIn("Custom OpenRouter (Admin)", trial)
        self.assertIn('id="hosted-admin-link"', trial)
        self.assertIn("if (!_isAdmin && !_hasReceivedHostedCredit()", trial)

        admin = web.ADMIN_HTML
        self.assertIn('id="hosted-model-list"', admin)
        self.assertIn("saveHostedModelPolicy()", admin)
        self.assertIn("/admin/settings/hosted-models", admin)
        self.assertIn("one ID per line", admin)

        handlers = Path(__file__).with_name("web_app") / "handlers"
        chat_stream_source = handlers.joinpath("chat_stream.py").read_text()
        credit_internal_source = handlers.joinpath("credit_internal.py").read_text()
        self.assertIn("is_hosted_model_allowed_for_identity(", chat_stream_source)
        self.assertIn("hosted_model_reservation_policy(", chat_stream_source)
        self.assertIn("hosted_model_credit_allows(", chat_stream_source)
        self.assertIn('reservation_policy["admin_custom"]', chat_stream_source)
        self.assertIn("is_hosted_model_allowed_for_identity(", credit_internal_source)
        self.assertIn("hosted_model_reservation_policy(", credit_internal_source)
        self.assertIn("cap_reservation_to_available=", credit_internal_source)
        self.assertIn("ledger.get_run, run_id", credit_internal_source)

        self.assertIn("nvidia/nemotron-3-super-120b-a12b:free", trial)
        self.assertIn("nvidia/nemotron-3-nano-30b-a3b:free", trial)
        self.assertIn("poolside/laguna-xs-2.1:free", trial)
        self.assertNotIn("arcee-ai/trinity-large-preview:free", trial)

    def test_scheduler_cards_only_render_privacy_safe_previews(self):
        html = web.SCHEDULER_HTML
        self.assertIn("truncateSchedulerPreview(j.prompt||'',80)", html)
        self.assertIn("p.last_output_preview||''", html)
        self.assertNotIn("esc(p.last_output)", html)
        self.assertIn("View run history", html)
        self.assertIn("aria-label=\"'+esc(viewHistoryLabel)+'\"", html)
        self.assertNotIn("View full run", html)
        self.assertNotIn("p.email", html)
        self.assertNotIn("Unavailable profile ('+path+')", html)
        self.assertIn("return 'Profile: Selected browser'", html)
        self.assertIn("const detailHtml=detail ? esc(detail)", html)

    def test_scheduler_jobs_response_uses_one_line_output_preview(self):
        full_output = "Private first paragraph.\n\n" + ("full detail " * 30)
        with patch("scheduled_tasks.load_state", return_value={}):
            with patch("scheduled_tasks.preview_jobs", return_value=[{"id": "daily"}]):
                with patch("scheduled_tasks.latest_success_output", return_value=full_output):
                    rows = web._scheduler_preview_rows("u-1", [])

        preview = rows[0]["last_output_preview"]
        self.assertNotIn("\n", preview)
        self.assertLessEqual(len(preview), 120)
        self.assertNotEqual(preview, full_output)
        self.assertNotIn("last_output", rows[0])

    def test_landing_auth_cta_points_to_auth_entry(self):
        self.assertIn(
            'href="/trial" class="signin" id="landing-auth-link" '
            'data-analytics-cta="landing_connect_chrome_nav">Open workspace</a>',
            web.LANDING_HTML,
        )
        self.assertIn("normalizeLandingRoute", web.LANDING_HTML)
        self.assertIn("if(path==='/demo')return fallback", web.LANDING_HTML)
        self.assertIn("return 'Open workspace'", web.LANDING_HTML)
        self.assertNotIn("Open my browser workspace", web.LANDING_HTML)
        self.assertNotIn('href="/setup" class="signin">Sign in</a>', web.LANDING_HTML)

    def test_landing_mobile_navigation_has_accessible_disclosure(self):
        self.assertIn('<nav class="topnav" aria-label="Primary">', web.LANDING_HTML)
        self.assertIn('id="landing-menu-toggle" aria-expanded="false"', web.LANDING_HTML)
        self.assertIn('aria-controls="landing-nav-links"', web.LANDING_HTML)
        self.assertIn('id="landing-nav-links"', web.LANDING_HTML)
        for href in ("#fit", "#calculator", "#start"):
            self.assertIn(f'href="{href}"', web.LANDING_HTML)
        self.assertIn("https://searchagentsky.com/?ref=unchained-nav", web.LANDING_HTML)
        self.assertIn("https://searchagentsky.com/?ref=unchained-footer", web.LANDING_HTML)
        self.assertIn('data-analytics-cta="landing_public_search_nav"', web.LANDING_HTML)
        self.assertIn('data-analytics-cta="landing_public_search_footer"', web.LANDING_HTML)
        self.assertIn("utm_campaign=landing_value_prop_v1", web.LANDING_HTML)
        self.assertIn('data-analytics-cta="landing_connect_chrome_start"', web.LANDING_HTML)
        self.assertIn("cta.dataset.analyticsCta='landing_preview_'+s.id", web.LANDING_HTML)
        self.assertNotIn("landing_job_", web.LANDING_HTML)

    def test_trial_initial_offline_and_reconnection(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js required for setup state transitions")
        html = web.TRIAL_CHAT_HTML
        start = html.index("function maybeAutoOpenInstallModal(")
        end = html.index("async function syncTrialSlotStateFromServer", start)
        installer = web.INSTALL_ONBOARD_HTML
        runtime = html[start:end] + installer[
            installer.index("function toggleTrialInstaller("):installer.index("function updateInstallAgentStatusUI(")
        ] + """
const assert = require('node:assert/strict');
const nodes = {};
function element(id) {
  return nodes[id] ||= {style:{}, dataset:{}, contains:()=>false,focus(){},
    getAttribute(k){return this[k]},setAttribute(k,v){this[k]=v}};
}
const document = {getElementById:element, querySelector:element};
let lastLocalSetupReady=false, bridgeFailures=0, installModalDismissed=false,
    installModalAutoShown=false, opens=0;
function openInstallModal(){ opens++; element('install-modal').style.display='flex'; }
function hideInstallModal(){ element('install-modal').style.display='none'; }
function updateSendAvailability(){}
function updateStatusPill(){}
function trialInstallCommandLabel(){return 'Get terminal command';}
function check(online, ready, count) {
  updateAgentStatusUI({bridge_connected:online,chat_connected:false});
  assert.equal(lastLocalSetupReady,ready);
  assert.equal(opens,count);
}
updateAgentStatusUI({bridge_connected:false,chat_connected:true});
assert.equal(nodes['download-banner'].style.display,'flex');
assert.equal(lastLocalSetupReady,false);
assert.equal(opens,1);
installModalAutoShown=false;
opens=0;
bridgeFailures=0;
check(false,false,1);
check(false,false,1);
check(true,true,1);
check(false,true,1);
check(false,false,2);
for (const connected of [false,true,false]) {
  renderInstallConnection(connected,true);
  assert.equal(nodes['install-controls'].hidden,connected);
  assert.equal(nodes['trial-ready'].hidden,!connected);
}
// A browser connected elsewhere must not prevent installing here.
renderInstallConnection(true,true);
toggleTrialInstaller();
renderInstallConnection(true,true);
assert.equal(nodes['install-controls'].hidden,false);
assert.equal(nodes['trial-install-here']['aria-expanded'],'true');
toggleTrialInstaller();
assert.equal(nodes['install-controls'].hidden,true);
"""
        result = subprocess.run([node, "-e", runtime], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_landing_reaches_the_desktop_app(self):
        # The landing page used to offer no way to install anything: every CTA pointed at
        # /trial, /first-look or /mcp. Download now opens the app's own page.
        self.assertIn(
            'href="/desktop?ref=unchained-nav-download&amp;utm_source=unchainedsky',
            web.LANDING_HTML,
        )
        self.assertIn('data-analytics-cta="landing_desktop_nav">Download</a>', web.LANDING_HTML)
        self.assertIn(
            'data-analytics-cta="landing_desktop_footer">Download</a>', web.LANDING_HTML
        )
        self.assertIn(
            'data-analytics-cta="landing_desktop_bottom">Download the app</a>',
            web.LANDING_HTML,
        )

    def test_landing_explains_when_the_connector_is_worth_installing(self):
        self.assertIn("Unchained drives. You navigate.", web.LANDING_HTML)
        self.assertIn(
            "You command. <em>Your AI runs the browser.</em>",
            web.LANDING_HTML,
        )
        self.assertIn("you review the result and keep the final send, buy, or submit", web.LANDING_HTML)
        self.assertIn("You call the shots. <em>Unchained runs the steps.</em>", web.LANDING_HTML)
        self.assertIn("UNCHAINED DRIVES. YOU NAVIGATE.", web.LANDING_HTML)
        self.assertIn("One system, two jobs", web.LANDING_HTML)
        self.assertIn("When do I need <em>a download?</em>", web.LANDING_HTML)
        self.assertIn("Search public sources online.", web.LANDING_HTML)
        self.assertIn("when the task needs <em>a signed-in browser and actions.</em>", web.LANDING_HTML)
        self.assertIn("No Claude, Codex, or OpenCode CLI required for the guided trial", web.LANDING_HTML)
        self.assertIn("it does not attach to the Chrome profile you are currently browsing in", web.LANDING_HTML)
        self.assertIn("dedicated Unchained Chrome workspace whose files stay on your computer", web.LANDING_HTML)
        self.assertIn("may be sent to Unchained and the selected AI provider", web.LANDING_HTML)
        self.assertIn("Quit the local agent to stop browser automation", web.LANDING_HTML)
        self.assertIn("Start read-only", web.LANDING_HTML)
        self.assertNotIn("Chrome profile you already use", web.LANDING_HTML)
        self.assertNotIn("saved tabs", web.LANDING_HTML)
        self.assertNotIn("$200/mo above ask", web.LANDING_HTML)

    def test_landing_developer_navigation_exposes_lightweight_routes(self):
        self.assertIn(
            'id="landing-developer-toggle" aria-expanded="false" '
            'aria-controls="landing-developer-links">For developers</button>',
            web.LANDING_HTML,
        )
        self.assertIn(
            'id="landing-developer-links" role="group" aria-label="Developer resources"',
            web.LANDING_HTML,
        )
        self.assertIn('<a href="/unbrowser">unbrowser</a>', web.LANDING_HTML)
        self.assertIn('<a href="/chrome-tax">Why lighter?</a>', web.LANDING_HTML)

    def test_mcp_setup_verifies_with_two_tool_calls(self):
        self.assertIn('cdp_navigate(url="https://example.com/")\nddm(flags="--text")', web.MCP_PAGE_HTML)
        self.assertNotIn("ddm url=", web.MCP_PAGE_HTML)

    def test_mcp_guide_has_search_and_social_metadata(self):
        html = web._build_mcp_guide_html()
        self.assertIn(
            '<link rel="canonical" href="https://unchainedsky.com/mcp-guide">',
            html,
        )
        self.assertIn('<meta name="description"', html)
        self.assertIn('<meta property="og:title"', html)

    def test_high_intent_entry_pages_have_exact_static_metadata(self):
        expected = (
            (
                web.FIRST_LOOK_PREVIEW_HTML,
                "https://unchainedsky.com/first-look",
                "Try a shared browser demo on selected public sites. Give Unchained a task and watch a live browser run before connecting your own profile.",
            ),
            (
                web.MCP_PAGE_HTML,
                "https://unchainedsky.com/mcp",
                "Connect Unchained to your existing Chrome from an MCP client. Use your local browser through an authenticated tunnel, without Playwright or headless mode.",
            ),
            (
                web.CASE_STUDY_ZILLOW_HTML,
                "https://unchainedsky.com/case-study/zillow-rental",
                "See a rental relisting workflow: Unchained researches Zillow comps, reviews lease details, schedules tours, and verifies a published listing.",
            ),
        )

        for html, url, description in expected:
            with self.subTest(url=url):
                canonical = f'<link rel="canonical" href="{url}">'
                metadata = f'<meta name="description" content="{description}">'
                self.assertEqual(html.count(canonical), 1)
                self.assertEqual(html.count(metadata), 1)

    def test_chrome_tax_is_answer_first_playwright_mcp_alternative(self):
        html = CHROME_TAX_HTML
        canonical = re.search(r'<link rel="canonical" href="([^"]+)">', html)

        self.assertIsNotNone(canonical)
        self.assertEqual(canonical.group(1), "https://unchainedsky.com/chrome-tax")
        self.assertEqual(html.count("<h1>"), 1)
        self.assertIn(
            "<title>Playwright MCP Alternative: Unbrowser vs Unchained MCP | "
            "Unchained</title>",
            html,
        )
        self.assertIn(
            "<h1>A Playwright MCP alternative when your agent does not need "
            "<em>pixels</em>.</h1>",
            html,
        )
        self.assertIn(
            "Unbrowser, Playwright MCP, and Unchained MCP expose",
            html,
        )
        self.assertIn("When not to use Unbrowser", html)
        self.assertIn("Unbrowser is not a drop-in replacement", html)

        campaign = (
            "ref=playwright_mcp_alternative&amp;utm_source=unchainedsky&amp;"
            "utm_medium=seo_content&amp;utm_campaign=playwright_mcp_alternative_v1"
        )
        self.assertGreaterEqual(html.count(f'href="/unbrowser?{campaign}"'), 2)
        self.assertGreaterEqual(html.count(f'href="/mcp?{campaign}"'), 2)
        self.assertIn("Try Unbrowser on public sites — no signup", html)
        self.assertIn("Want DDM + a local bridge? Set up Unchained MCP", html)

        self.assertIn('id="assumptions"', html)
        self.assertIn("This is a transparent planning model, not a benchmark result", html)
        self.assertIn("not universal benchmarks, provider quotes, or guaranteed savings", html)
        self.assertIn("https://github.com/microsoft/playwright-mcp", html)
        self.assertIn("https://github.com/protostatis/unbrowser", html)
        self.assertIn("https://searchagentsky.com/guides/browser-agents-mcp", html)
        self.assertNotIn("RAM wasted", html)
        self.assertNotIn("Numbers from real measurements", html)
        self.assertNotIn("Every metric, side by side", html)
        self.assertNotIn(
            'href="https://unchainedsky.com/unbrowser" class="cta-btn"',
            html,
        )

    def test_chrome_tax_claims_match_runtime_boundaries(self):
        html = CHROME_TAX_HTML

        self.assertIn("Persistent or isolated browser profiles", html)
        self.assertIn(
            "The official Playwright MCP extension can connect to existing Chrome "
            "tabs and logged-in browser state",
            html,
        )
        self.assertIn(
            "Browser profile and login state are not exclusive to Unchained",
            html,
        )
        self.assertIn("It is not the only path to logged-in browser state", html)
        self.assertNotIn("Need pixels or your login?", html)

        self.assertIn(
            "Direct MCP tool calls invoke browser actions directly; automatic "
            "confirmation is not implied",
            html,
        )
        self.assertIn(
            "Hosted Agent View has a separate confirmation and review flow",
            html,
        )
        self.assertNotIn("Human review for sensitive browser actions", html)

        self.assertIn("Default navigation skips scripts", html)
        self.assertIn("optional bounded QuickJS", html)
        self.assertIn("heavy hydration may remain partial", html)
        self.assertIn("JavaScript execution (bounded/full)", html)
        self.assertRegex(
            html,
            re.compile(
                r"unbrowser: \{[^}]+js:'partial'[^}]+"
                r"heavy hydration may be partial",
                re.DOTALL,
            ),
        )
        self.assertIn("Playwright MCP or Unchained MCP", html)

        self.assertIn('<meta name="twitter:card" content="summary">', html)
        self.assertNotIn('<meta property="og:image"', html)
        self.assertNotIn('<meta name="twitter:image"', html)
        self.assertNotIn("summary_large_image", html)

    def test_chrome_tax_controls_and_responsive_contract(self):
        html = CHROME_TAX_HTML

        for control_id in (
            "sessions",
            "pages",
            "tasks",
            "deployment",
            "current-tool",
            "llm-cost",
            "scale-slider",
        ):
            self.assertRegex(html, rf'<label[^>]+for="{re.escape(control_id)}"')

        self.assertIn("input:focus-visible", html)
        self.assertIn("select:focus-visible", html)
        self.assertNotIn("setupCapabilityClicks", html)
        self.assertNotIn("th.addEventListener('click'", html)
        capability_header_css = re.search(
            r"\.capability-table th \{([^}]*)\}",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(capability_header_css)
        self.assertNotIn("cursor:pointer", capability_header_css.group(1))

        self.assertIn("@media (max-height:800px), (max-width:640px)", html)
        self.assertIn(
            "position:static; inset:auto; transform:none; animation:none;",
            html,
        )
        self.assertIn(
            "grid-template-columns:minmax(0,86px) minmax(0,1fr) "
            "minmax(0,64px);",
            html,
        )
        self.assertIn("@media (max-width:480px)", html)

    def test_landing_developer_navigation_keyboard_contract(self):
        self.assertIn("function setLandingDeveloperMenuOpen(open,focusFirst)", web.LANDING_HTML)
        self.assertIn("event.key==='ArrowDown'", web.LANDING_HTML)
        self.assertIn("developerMenu.querySelector('a').focus()", web.LANDING_HTML)
        self.assertIn("developerMenuButton.focus()", web.LANDING_HTML)
        self.assertIn("!developerMenu.contains(event.target)", web.LANDING_HTML)

    def test_landing_mobile_navigation_interaction_contract(self):
        self.assertIn("function setLandingMenuOpen(open,focusFirst)", web.LANDING_HTML)
        self.assertIn("landingMenu.querySelector('a').focus()", web.LANDING_HTML)
        self.assertIn("event.key==='Escape'", web.LANDING_HTML)
        self.assertIn("landingMenuButton.focus()", web.LANDING_HTML)
        self.assertIn("!landingMenu.contains(event.target)", web.LANDING_HTML)
        self.assertIn("landingMenu.querySelectorAll('a')", web.LANDING_HTML)

    def test_landing_route_tracks_resolved_variant_and_manages_preview_cookie(self):
        async def _render(
            query: dict[str, str],
            cookies: dict[str, str],
            expected_template: str,
            expected_marker: str,
        ):
            request = SimpleNamespace(
                query=query, cookies=cookies, path="/", method="GET"
            )
            with patch.object(web, "_track_page_view") as track_page_view, \
                    patch.object(web, "_DESKTOP_BETA_ENABLED", False):
                response = await web.handle_index(request)
            page_id = track_page_view.call_args.kwargs['page_view_id']
            self.assertRegex(page_id, r'^dp-[0-9a-f]{24}$')
            track_page_view.assert_called_once_with(
                request, landing_variant=expected_marker, page_view_id=page_id
            )
            expected_html = web.inject_google_client_id(
                expected_template.replace("__CONTACT_EMAIL__", web.CONTACT_EMAIL)
                .replace("__LANDING_DESKTOP_AVAILABLE__", "no"),
                web.GOOGLE_CLIENT_ID,
            )
            self.assertIn(f'data-uc-view="{page_id}"', response.text)
            self.assertEqual(response.text.replace(f' data-uc-view="{page_id}"', ''), expected_html)
            return response

        response = asyncio.run(
            _render(
                {"ui": "v4"},
                {"ui": "v3"},
                web.LANDING_V4_HTML,
                "landing_value_prop_v1",
            )
        )
        self.assertIn(
            "You command. <em>Your AI runs the browser.</em>",
            response.text,
        )
        self.assertIn("ui", response.cookies)
        self.assertEqual(response.cookies["ui"]["max-age"], "0")

        default_response = asyncio.run(
            _render(
                {"ui": "default"},
                {"ui": "v2"},
                web.LANDING_V4_HTML,
                "landing_value_prop_v1",
            )
        )
        self.assertIn(
            "You command. <em>Your AI runs the browser.</em>",
            default_response.text,
        )
        self.assertIn("ui", default_response.cookies)
        self.assertEqual(default_response.cookies["ui"]["max-age"], "0")

        stale_cookie_response = asyncio.run(
            _render(
                {},
                {"ui": "v3"},
                web.LANDING_HTML,
                "landing_value_prop_v1",
            )
        )
        self.assertIn(
            "You command. <em>Your AI runs the browser.</em>",
            stale_cookie_response.text,
        )
        self.assertIn("ui", stale_cookie_response.cookies)
        self.assertEqual(stale_cookie_response.cookies["ui"]["max-age"], "0")

        unknown_query_response = asyncio.run(
            _render(
                {"ui": "unknown"},
                {"ui": "v3"},
                web.LANDING_HTML,
                "landing_value_prop_v1",
            )
        )
        self.assertIn(
            "You command. <em>Your AI runs the browser.</em>",
            unknown_query_response.text,
        )
        self.assertNotIn("ui", unknown_query_response.cookies)

        v3_response = asyncio.run(
            _render(
                {"ui": "v3"},
                {},
                web.LANDING_V3_HTML,
                "landing_legacy_v3",
            )
        )
        self.assertIn("AI Browser Agent for Everyday Web Tasks", v3_response.text)
        self.assertEqual(v3_response.cookies["ui"].value, "v3")

        v2_response = asyncio.run(
            _render(
                {"ui": "v2"},
                {},
                web.LANDING_V2_HTML,
                "landing_legacy_v2",
            )
        )
        self.assertIn('<div class="poem" id="poem">', v2_response.text)
        self.assertEqual(v2_response.cookies["ui"].value, "v2")

    def test_chat_markdown_rendering_sanitizes_assistant_output(self):
        chat_templates = {
            "TRIAL_CHAT_HTML": web.TRIAL_CHAT_HTML,
            "CHAT_GEMINI_HTML": web.CHAT_GEMINI_HTML,
            "CHAT_CLAUDE_SDK_HTML": web.CHAT_CLAUDE_SDK_HTML,
            "CHAT_CODEX_HTML": web.CHAT_CODEX_HTML,
            "CLAUDE_CHAT_HTML": web.CLAUDE_CHAT_HTML,
            "HEADLESS_DEMO_HTML": web.HEADLESS_DEMO_HTML,
        }
        for name, html in chat_templates.items():
            with self.subTest(template=name):
                self.assertNotIn("__SAFE_MARKDOWN_RENDERER_JS__", html)
                self.assertNotIn("span.innerHTML = marked.parse(bubble._rawText);", html)
                self.assertIn("span.innerHTML = renderSafeMarkdown(bubble._rawText);", html)
                self.assertIn("marked.parse(escapeMarkdownHtml(raw))", html)
                self.assertIn("function escapeMarkdownHtml(value)", html)
                self.assertIn("name.indexOf('on') === 0", html)
                self.assertIn("\\u2000-\\u200D", html)
                self.assertIn("svg,math,picture,source,video,audio", html)
                self.assertIn("name === 'formaction'", html)
                self.assertIn("Raw assistant HTML is intentionally displayed as text", html)
                self.assertIn("javascript:|vbscript:|data:", html)

        self.assertNotIn("sanitizeHtml(marked.parse(raw))", web.FIRST_LOOK_PREVIEW_HTML)
        self.assertNotIn("__SAFE_MARKDOWN_RENDERER_JS__", web.FIRST_LOOK_PREVIEW_HTML)
        self.assertIn(
            "sanitizeHtml(marked.parse(escapeMarkdownHtml(raw)))",
            web.FIRST_LOOK_PREVIEW_HTML,
        )

    def test_unbrowser_page_links_public_directories(self):
        self.assertIn(
            '<meta property="og:url" content="https://unbrowser.unchainedsky.com/">',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<link rel="canonical" href="https://unbrowser.unchainedsky.com/">',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<link rel="me" href="https://smithery.ai/servers/protostatis-dev/unbrowser">',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn("https://glama.ai/mcp/servers/protostatis/unbrowser", web.UNBROWSER_PAGE_HTML)
        self.assertIn("https://github.com/protostatis/unbrowser", web.UNBROWSER_PAGE_HTML)
        self.assertIn("https://unchainedsky.com/unbrowser-mcp", web.UNBROWSER_PAGE_HTML)

    def test_unbrowser_hero_ctas_are_demo_first_with_measured_install(self):
        self.assertIn(
            '<a class="signin" href="/trial" data-analytics-cta="unbrowser_nav_trial">Open workspace</a>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<a class="btn" href="#live-demo">Try the live scan</a>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<section class="demo" id="live-demo"',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<a class="btn secondary" href="/go/unbrowser-github" data-acquisition-link>Install locally</a>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<a class="chip" href="/go/unbrowser-smithery" data-acquisition-link>Smithery listing</a>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            "new EventSource(withAcquisition('/web/unbrowser/stream?scenario='",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn("['utm_campaign',96]", web.UNBROWSER_PAGE_HTML)
        self.assertNotIn("utm_term", web.UNBROWSER_PAGE_HTML)

    def test_unbrowser_page_live_demo_contract(self):
        self.assertIn("/web/unbrowser/sources", web.UNBROWSER_PAGE_HTML)
        self.assertIn("/web/unbrowser/runtime", web.UNBROWSER_PAGE_HTML)
        self.assertIn("/web/unbrowser/stream", web.UNBROWSER_PAGE_HTML)
        self.assertIn("No arbitrary URLs", web.UNBROWSER_PAGE_HTML)
        self.assertIn("Try: ", web.UNBROWSER_PAGE_HTML)

    def test_unbrowser_source_cards_are_keyboard_accessible(self):
        self.assertIn(".demo-source:focus-visible", web.UNBROWSER_PAGE_HTML)
        self.assertIn("scroll-margin-top:5rem", web.UNBROWSER_PAGE_HTML)
        self.assertIn(
            ".demo-status.blocked,.demo-status.fallback,.demo-status.error{color:var(--danger)}",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            "@media(max-width:700px){.demo-prompts{grid-template-columns:1fr}}",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn("card=document.createElement('button')", web.UNBROWSER_PAGE_HTML)
        self.assertIn("card.type='button'", web.UNBROWSER_PAGE_HTML)
        self.assertIn("card.setAttribute('aria-pressed','false')", web.UNBROWSER_PAGE_HTML)
        self.assertNotIn("card.setAttribute('role','button')", web.UNBROWSER_PAGE_HTML)
        self.assertIn(
            "card.setAttribute('aria-pressed',String(k===id))",
            web.UNBROWSER_PAGE_HTML,
        )

    def test_unbrowser_completed_demo_reveals_measured_activation_handoff(self):
        self.assertIn(
            '<div id="ub-complete" class="demo-complete" hidden>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            '<a class="btn" href="/go/unbrowser-connect" data-acquisition-link>Connect this computer</a>',
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            "document.querySelectorAll('[data-acquisition-link]')",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn("els.complete.hidden=true", web.UNBROWSER_PAGE_HTML)
        self.assertIn(
            "setLaunchBusy(false);els.complete.hidden=false",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            "setLaunchBusy(false);els.complete.hidden=true;renderInspector",
            web.UNBROWSER_PAGE_HTML,
        )
        self.assertIn(
            'href="/go/unbrowser-connect" data-acquisition-link',
            web.UNBROWSER_PAGE_HTML,
        )

    def test_web_image_installs_unbrowser_binary_package(self):
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
        self.assertIn("pyunbrowser==0.0.22", dockerfile.read_text(encoding="utf-8"))

    def test_hosted_runtime_modules_are_packaged_for_deploy(self):
        repo_root = Path(__file__).resolve().parents[1]
        dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        headless_dockerfile = (repo_root / "Dockerfile.headless").read_text(
            encoding="utf-8"
        )
        headless_deploy = (repo_root / "deploy_headless.sh").read_text(
            encoding="utf-8"
        )
        runtime_context = (
            repo_root / "deploy" / "runtime_context_files.sh"
        ).read_text(encoding="utf-8")
        for module in (
            "credit.py",
            "hosted_conversations.py",
            "conversation_transcript.py",
        ):
            self.assertIn(f"COPY unchained/{module} .", dockerfile)
            self.assertIn(f'"{module}"', runtime_context)
        self.assertIn(
            "COPY unchained/conversation_transcript.py .",
            headless_dockerfile,
        )
        self.assertIn("unchained/conversation_transcript.py", headless_deploy)
        pyproject = (repo_root / "unchained" / "pyproject.toml").read_text(
            encoding="utf-8"
        )
        self.assertIn('"conversation_transcript"', pyproject)

    def test_unbrowser_live_demo_presets_have_dense_source_grids(self):
        from web_app.handlers.unbrowser_demo import SCENARIOS

        self.assertIn("crypto-prices", SCENARIOS)
        for scenario in SCENARIOS.values():
            self.assertGreaterEqual(len(scenario.sources), 16, scenario.id)

    def test_research_desk_page_renders_phase3_connect_markers(self):
        from web_app.handlers.pages import _build_research_desk_html

        html = _build_research_desk_html(authenticated=True)
        self.assertIn("data.provider?.browser_client", html)
        self.assertIn("data.trial?.status", html)
        self.assertIn("data.local_urls?.home", html)
        self.assertIn("data.launch_ready", html)
        self.assertIn("data.missing.join(', ')", html)
        self.assertIn('id="install-local-research-desk"', html)
        self.assertIn("Install / Update Research Desk", html)
        self.assertIn('href="/install">Install Local Agent</a>', html)
        self.assertIn("If the Unchained local client is not installed yet", html)
        self.assertIn("python3 -m unchained_pyreplab bridge-start", html)
        self.assertIn("python3 -m unchained_pyreplab serve --open --reload", html)
        self.assertIn("install the package and ask the local client to run setup, start the bridge, and start the local desk automatically", html)
        self.assertIn("After install starts, the local client tries to run setup, start the browser bridge, and start the local desk for you.", html)
        self.assertIn("safeLocalUrl", html)
        self.assertIn("'launch_ready' in (data||{})", html)
        self.assertIn("Boolean(data.launch_ready)", html)
        self.assertIn("FALLBACK_LOCAL_URL", html)
        self.assertIn("LOCAL_PROBE_TIMEOUT_MS = 5000", html)
        self.assertIn('id="retry-local-desk"', html)
        self.assertIn("POLL_INTERVAL_MS = 3000", html)
        self.assertIn("scheduleDeskProbe()", html)
        self.assertIn("renderMissingDeskState()", html)
        self.assertIn("chip('agent install: /install')", html)
        self.assertIn("let deskLoadInFlight = false", html)
        self.assertIn("let latestDeskRequestId = 0", html)
        self.assertIn("let deskWasDetected = false", html)
        self.assertIn("document.hidden", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("requestId!==latestDeskRequestId", html)
        self.assertIn("opts.silent&&deskWasDetected", html)
        self.assertIn("Install or start the local desk, then click Check Again.", html)
        self.assertIn("RESEARCH_DESK_LAUNCHER_FALLBACK = 'python3 -m unchained_pyreplab'", html)
        self.assertIn("async function fetchLocalJson(url)", html)
        self.assertIn("signal:AbortSignal.timeout(LOCAL_PROBE_TIMEOUT_MS)", html)
        self.assertIn("const statusData=await fetchLocalJson(STATUS_URL)", html)
        self.assertIn("const capsulesData=await fetchLocalJson(CAPSULES_URL)", html)
        self.assertIn("resetCapsulesWaiting('Local Research Desk is running, but recent mission summaries are still loading.')", html)
        self.assertIn('id="connect-local-desk"', html)
        self.assertIn('id="create-local-mission"', html)
        self.assertIn("latestDeskStatus?.handshake?.start_url", html)
        self.assertIn("latestDeskStatus?.handshake?.actions?.mission_create_url", html)
        self.assertIn("scheduleHandshakePoll(", html)
        self.assertIn("Approve the request in the local desk tab", html)
        self.assertIn("safeOptionalLocalUrl", html)
        self.assertIn("sanitizeBearerToken", html)
        self.assertIn("MAX_HANDSHAKE_POLL_ATTEMPTS = 40", html)
        self.assertIn("MISSION_WATCH_POLL_INTERVAL_MS = 2500", html)
        self.assertIn("MAX_MISSION_WATCH_ATTEMPTS = 20", html)
        self.assertIn("MAX_IDENTICAL_MISSION_STATES = 6", html)
        self.assertIn("FIRST_LOOK_PROMPT_KEY", html)
        self.assertIn("MAX_HANDOFF_PROMPT_CHARS = 4000", html)
        self.assertIn("MAX_URL_PROMPT_CHARS = 500", html)
        self.assertIn("SESSION_ID_RE = /^[A-Za-z0-9._:-]{1,120}$/", html)
        self.assertIn("normalizeHandoffPrompt", html)
        self.assertIn("normalizeSourceSessionId", html)
        self.assertIn("window.history.replaceState", html)
        self.assertIn("new URL(statusUrl)", html)
        self.assertIn("searchParams.set('request_id', requestId)", html)
        self.assertIn("new URL(String(data.mission_url), FALLBACK_LOCAL_URL).toString()", html)
        self.assertIn("'Authorization':'Bearer '+safeToken", html)
        self.assertIn("let handshakeInFlight = false", html)
        self.assertIn("AbortSignal.timeout(5000)", html)
        self.assertIn("if(handshakeInFlight) return;", html)
        self.assertIn("Approval tab could not be opened.", html)
        self.assertIn("window.addEventListener('beforeunload'", html)
        self.assertIn("credentials:'omit'", html)
        self.assertIn("cache:'no-store'", html)
        self.assertIn("referrerPolicy:'no-referrer'", html)
        self.assertIn("about '+remainingSeconds+'s left", html)
        self.assertIn("replace(/[^\\x21-\\x7E]/g,'')", html)
        self.assertIn("if(handshakeReady){handshakeNotReadyCount=0;}else{handshakeNotReadyCount+=1;", html)
        self.assertIn("Local desk did not return a request ID.", html)
        self.assertIn("const approvalWindow=window.open(", html)
        self.assertIn('id="mission-watch"', html)
        self.assertIn('id="mission-watch-preferred-link"', html)
        self.assertIn('id="mission-watch-mission-link"', html)
        self.assertIn('id="mission-watch-lab-link"', html)
        self.assertIn('id="mission-watch-stage-rail"', html)
        self.assertIn('id="mission-watch-stats"', html)
        self.assertIn('id="run-local-next-step"', html)
        self.assertIn("const WATCH_STAGE_ORDER = [['planning','Mission'],['scouting','Scout'],['capturing','Gather'],['shaping','Shape'],['analysis','Lab Notes']]", html)
        self.assertIn("function watchStageIndex(data)", html)
        self.assertIn("function statCard(label, value, hint)", html)
        self.assertIn("function finiteNumber(value, fallback)", html)
        self.assertIn("setMissionWatchLink(", html)
        self.assertIn("stage.className='stage-step '+(idx<activeStageIndex?'done':(idx===activeStageIndex?'active':'pending'))", html)
        self.assertIn("const qaLabel=acceptedLikeFraction >= 0 ? (Math.round(acceptedLikeFraction*100)+'%') : 'pending'", html)
        self.assertIn("const statusHint=String(data.blocked_reason||'').trim() || 'Hosted watch is live'", html)
        self.assertIn("stats.appendChild(statCard('Object', String(data.primary_object_name||'pending')", html)
        self.assertIn("stats.appendChild(statCard('Next', String(data.autopilot_next_label||'Open local desk')", html)
        self.assertIn("const qaCounts=Object.entries(data.qa_status_counts||{})", html)
        self.assertIn("scheduleMissionWatch(statusUrl)", html)
        self.assertIn("source_route:'/first-look'", html)
        self.assertIn("const RESEARCH_DESK_INSTALL_AUTHENTICATED = true;", html)
        self.assertIn("window.location.href=RESEARCH_DESK_SIGN_IN_URL", html)
        self.assertIn("const INSTALL_UPDATE_RETRY_INTERVAL_MS = 5000;", html)
        self.assertIn("const MAX_INSTALL_UPDATE_RETRIES = 12;", html)
        self.assertIn("async function requestResearchDeskInstall()", html)
        self.assertIn("async function requestLocalClientUpdate()", html)
        self.assertIn("/web/chat/update-client", html)
        self.assertIn("if(resp.status===409&&Boolean(data.update_required))", html)
        self.assertIn("Updating it to at least", html)
        self.assertIn("if(updateResult.kind==='already_current')", html)
        self.assertIn("The local client is already current. Retrying Research Desk install now...", html)
        self.assertIn("Waiting for the local client to finish updating and reconnect before retrying Research Desk install...", html)
        self.assertIn("The local client update started, but Research Desk install could not be retried automatically yet.", html)
        self.assertIn("Preparing Research Desk...", html)

    def test_research_desk_page_renders_guest_install_state(self):
        from web_app.handlers.pages import _build_research_desk_html

        html = _build_research_desk_html(authenticated=False)
        self.assertIn("const RESEARCH_DESK_INSTALL_AUTHENTICATED = false;", html)
        self.assertIn("Sign In to Install Research Desk", html)
        self.assertIn("Sign in to unchainedsky.com first, then install Research Desk through your local client.", html)
        self.assertIn("Sign in first, then use <strong>Sign In to Install Research Desk</strong> above", html)
        self.assertIn("RESEARCH_DESK_INSTALL_AUTHENTICATED?'Install / Update Research Desk':'Sign In to Install Research Desk'", html)
        self.assertIn("window.location.href=RESEARCH_DESK_SIGN_IN_URL", html)
        self.assertIn('const RESEARCH_DESK_SIGN_IN_URL = "/trial";', html)

    def test_research_desk_page_normalizes_sign_in_url(self):
        from web_app.handlers.pages import _build_research_desk_html

        html = _build_research_desk_html(authenticated=False, sign_in_url="https://evil.example.com")
        self.assertIn('const RESEARCH_DESK_SIGN_IN_URL = "/trial";', html)
        self.assertIn("const missionUrl=safeOptionalLocalUrl(data.mission_url_abs||data.mission_url||'')", html)
        self.assertIn("const labUrl=safeOptionalLocalUrl(data.lab_url_abs||data.capsule_url_abs||data.capsule_url||'')", html)
        self.assertIn("const preferredUrl=safeOptionalLocalUrl(data.preferred_open_url_abs||(Boolean(data.lab_ready)?labUrl:'')||missionUrl||'')", html)
        self.assertIn("const preferredLabel=String(data.preferred_open_label||(Boolean(data.lab_ready)&&Boolean(labUrl)?'Open Lab Notes':'Open Mission'))", html)
        self.assertIn("/* Keep polling after Lab Notes becomes ready so the links and next-step state stay fresh while the local desk settles. */", html)
        self.assertIn("String(data.primary_object_name||'object pending')", html)
        self.assertIn("String(data.advance_busy ? 'running' : 'idle')", html)
        self.assertIn("String(reviewedPageCount > 0 ? ('pages '+reviewedPageCount) : 'pages pending')", html)
        self.assertIn("latestDeskStatus?.handshake?.actions?.mission_advance_url", html)
        self.assertIn("setMissionAdvanceReady", html)
        self.assertIn("fetch('/web/chat/install-research-desk',{method:'POST',credentials:'include',cache:'no-store'})", html)
        self.assertIn("Research Desk install started. The local client is running `'+launcherPrefix+' setup`, starting the browser bridge, starting the local desk automatically, and opening it locally when ready.", html)
        self.assertIn("requested_scope:'mission:create mission:advance'", html)
        self.assertIn("document.getElementById('run-local-next-step')?.addEventListener('click'", html)
        self.assertIn("This mission is ready for Lab Notes. Continue there or keep the local desk open for deeper analysis.", html)
        self.assertIn("if(data.advance_busy){setConnectNote('The local desk is still running the current step.", html)
        self.assertIn("if(resp.status===429&&data.error==='advance_busy')", html)
        self.assertIn("Mission watch timed out.", html)
        self.assertIn("Mission watch paused because the local state stopped changing.", html)
        self.assertIn("const HANDSHAKE_TOKEN_KEY = 'research-desk-handshake-token'", html)
        self.assertIn("const PENDING_HANDSHAKE_KEY = 'research-desk-pending-handshake'", html)
        self.assertIn("const MISSION_WATCH_STATE_KEY = 'research-desk-mission-watch-state'", html)
        self.assertIn("const MAX_TRANSIENT_HANDSHAKE_NOT_READY = 5;", html)
        self.assertIn("let pendingHandshakeState = null;", html)
        self.assertIn("let missionWatchSnapshot = null;", html)
        self.assertIn("function restoreStoredDeskSession()", html)
        self.assertIn("const startAttempt=Math.min(Math.floor(elapsedSeconds/(HANDSHAKE_POLL_INTERVAL_MS/1000)), MAX_HANDSHAKE_POLL_ATTEMPTS)", html)
        self.assertIn("pendingHandshakeState={statusUrl:safeStatusUrl,requestId:safeRequestId,startAttempt:0};", html)
        self.assertIn("persistPendingHandshake(statusUrl,String(data.request_id))", html)
        self.assertIn("persistApprovedHandshake(data.session_token, data.token_expires_at_epoch)", html)
        self.assertIn("persistMissionWatchState(statusUrl, null)", html)
        self.assertIn("missionWatchSnapshot=data;", html)
        self.assertIn("if(!data.ok){clearMissionWatchState(false);return;}", html)
        self.assertIn("/* Preserve the existing snapshot while the watch URL stays the same; URL changes intentionally drop the old snapshot. */", html)
        self.assertIn("const hasRecoveryState=Boolean(approvedHandshakeToken||handshakeInFlight||missionWatchUrl||missionWatchSnapshot);", html)
        self.assertIn("if(handshakeReady){handshakeNotReadyCount=0;}else{handshakeNotReadyCount+=1;", html)
        self.assertIn("if(handshakeNotReadyCount>=MAX_TRANSIENT_HANDSHAKE_NOT_READY){clearApprovedHandshake();clearPendingHandshake();}", html)
        self.assertIn("if(handshakeReady&&handshakeInFlight&&!handshakePollTimer&&pendingHandshakeState){scheduleHandshakePoll(pendingHandshakeState.statusUrl, pendingHandshakeState.requestId, pendingHandshakeState.startAttempt||0);}", html)
        self.assertIn("Local desk looks offline right now. The last mission snapshot is still shown below while this page keeps retrying.", html)
        self.assertIn("missionWatchVisible=false;missionCanAdvance=false;", html)
        self.assertIn("missionWatchUrl='';", html)
        self.assertIn("This accepts same-origin script access in exchange for tab-scoped recovery.", html)
        self.assertIn("Resuming the pending local approval check from your last hosted session...", html)
        self.assertIn("if(existingPrompt&&!sessionRestored&&RESEARCH_DESK_INSTALL_AUTHENTICATED){setConnectNote('Ready to hand off the current first-look prompt into your local desk once the connection is approved.');}", html)
        self.assertIn("restoreStoredDeskSession();", html)

    def test_first_look_template_renders_research_desk_handoff_markers(self):
        self.assertIn("continueInResearchDesk()", web.HEADLESS_DEMO_HTML)
        self.assertIn("FIRST_LOOK_PROMPT_KEY", web.HEADLESS_DEMO_HTML)
        self.assertIn("rememberFirstLookPrompt(msg)", web.HEADLESS_DEMO_HTML)
        self.assertIn("typeof sessionId !== 'undefined'", web.HEADLESS_DEMO_HTML)
        self.assertIn("Intentionally same-origin readable", web.HEADLESS_DEMO_HTML)
        self.assertIn("prompt.slice(0, 500)", web.HEADLESS_DEMO_HTML)
        self.assertIn("window.location.href = '/labs/research-desk' + suffix", web.HEADLESS_DEMO_HTML)
        self.assertIn("Shared demo first. Your Claude next.", web.HEADLESS_DEMO_HTML)
        self.assertIn("2 shared demo runs &middot; selected public sites", web.HEADLESS_DEMO_HTML)
        self.assertIn("Connect Claude Free", web.HEADLESS_DEMO_HTML)
        self.assertIn("updateFirstLookChromeUI()", web.HEADLESS_DEMO_HTML)
        self.assertIn("hint-panel accent", web.HEADLESS_DEMO_HTML)
        self.assertNotIn("maybeAutoPrompt();", web.HEADLESS_DEMO_HTML)
        self.assertIn("showClaudeUpgradeCard()", web.HEADLESS_DEMO_HTML)
        self.assertIn("removeClaudeUpgradeCard()", web.HEADLESS_DEMO_HTML)
        self.assertIn("Want to run this with your Claude?", web.HEADLESS_DEMO_HTML)
        self.assertIn("currentFirstLookPrompt()", web.HEADLESS_DEMO_HTML)
        self.assertIn(".replace(/\"/g,'&quot;')", web.HEADLESS_DEMO_HTML)
        self.assertIn(".replace(/'/g,'&#39;')", web.HEADLESS_DEMO_HTML)
        self.assertIn("Compare three computing pioneers on Wikipedia", web.HEADLESS_DEMO_HTML)
        self.assertIn("Pick the better outdoor coffee day in NYC", web.HEADLESS_DEMO_HTML)
        self.assertIn("Group the top Hacker News stories into themes", web.HEADLESS_DEMO_HTML)
        self.assertIn(
            "On Wikipedia, compare Ada Lovelace, Grace Hopper, and Katherine Johnson.",
            web.HEADLESS_DEMO_HTML,
        )
        self.assertNotIn("set up an API key", web.HEADLESS_DEMO_HTML)

    def test_first_look_preview_template_uses_honest_guest_copy(self):
        from web_app.handlers.pages import _build_first_look_preview_html

        html = _build_first_look_preview_html(prompt_limit=5, remaining=3)
        # Structural assertions — API endpoints and JS constants that must be
        # present for the page to function correctly.
        self.assertIn("const FIRST_LOOK_GUEST_LIMIT = 5;", html)
        self.assertIn("let remainingGuestRuns = 3;", html)
        self.assertIn("/web/first-look/preflight", html)
        self.assertIn("/web/first-look/preview/ws", html)
        self.assertIn("/web/first-look/signal", html)
        self.assertIn("new WebSocket(url)", html)
        self.assertIn("first_look_guest: true", html)
        self.assertIn("headless: true", html)

    def test_first_look_rendered_preview_keeps_static_metadata(self):
        from web_app.handlers.pages import _build_first_look_preview_html

        html = web.inject_google_client_id(
            _build_first_look_preview_html(prompt_limit=5, remaining=3),
            web.GOOGLE_CLIENT_ID,
        )
        canonical = '<link rel="canonical" href="https://unchainedsky.com/first-look">'
        description = (
            '<meta name="description" content="Try a shared browser demo on selected public sites. '
            'Give Unchained a task and watch a live browser run before connecting your own profile.">'
        )
        self.assertEqual(html.count(canonical), 1)
        self.assertEqual(html.count(description), 1)

    def test_first_look_examples_are_explicit_one_click_runs(self):
        from web_app.handlers.pages import _build_first_look_preview_html

        html = _build_first_look_preview_html(prompt_limit=5, remaining=3)
        self.assertIn(
            "One click attempts a guest run when the shared browser is ready",
            html,
        )
        self.assertIn(
            "An accepted run uses one of your remaining guest runs.",
            html,
        )
        self.assertEqual(html.count('aria-label="Run live:'), 6)
        self.assertEqual(html.count('aria-describedby="guest-run-disclosure"'), 6)
        for cta_id in (
            "first_look_example_wikipedia_run",
            "first_look_example_hacker_news_run",
            "first_look_example_weather_run",
        ):
            self.assertEqual(html.count(f'data-analytics-cta="{cta_id}"'), 2)
        self.assertIn("function runExample(prompt, url)", html)
        self.assertIn("fillExample(prompt, url);\n  return doSend();", html)
        self.assertEqual(
            html.count(
                "runExample(item.dataset.prompt || '', item.dataset.url || '');"
            ),
            2,
        )
        self.assertNotIn(
            "fillExample(item.dataset.prompt || '', item.dataset.url || '');",
            html,
        )

    def test_use_case_templates_link_to_allowlisted_first_look_tasks(self):
        self.assertIn('href="/first-look?task=apartment"', web.USE_CASE_APARTMENT_HTML)
        self.assertIn("Try a Live Apartment Task", web.USE_CASE_APARTMENT_HTML)
        self.assertIn("examples, not live listings", web.USE_CASE_APARTMENT_HTML)
        self.assertIn('href="/first-look?task=flight"', web.USE_CASE_FLIGHTS_HTML)
        self.assertIn("Try a Live Flight Task", web.USE_CASE_FLIGHTS_HTML)
        self.assertIn("examples, not live fares", web.USE_CASE_FLIGHTS_HTML)

    def test_first_look_task_template_prefills_allowlisted_tasks_and_ignores_unknown_values(self):
        from web_app.handlers.pages import _build_first_look_preview_html

        apartment_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="apartment",
        )
        self.assertIn('data-task="apartment"', apartment_html)
        self.assertIn("Apartment search task", apartment_html)
        self.assertIn("current 2-bedroom apartment listings", apartment_html)
        self.assertIn("Prefilled, not run.", apartment_html)

        flight_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="flight",
        )
        self.assertIn('data-task="flight"', flight_html)
        self.assertIn("Flight comparison task", flight_html)
        self.assertIn("current round-trip flight options", flight_html)
        self.assertIn("Prefilled, not run.", flight_html)

        research_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="research",
            ref="searchagentsky-result",
        )
        self.assertIn('data-task="research"', research_html)
        self.assertIn("Research comparison task", research_html)
        self.assertIn("public documentation", research_html)
        self.assertIn("Prefilled, not run.", research_html)
        self.assertIn('const FIRST_LOOK_REF = "searchagentsky-result";', research_html)
        self.assertIn('const FIRST_LOOK_TASK = "research";', research_html)
        self.assertIn("first_look_complete_trial", research_html)
        self.assertIn("first_look_complete_install", research_html)
        self.assertNotIn("trackFirstLookEvent", research_html)
        self.assertNotIn("first_look_run_complete", research_html)
        self.assertIn("firstLookAttributionSuffix", research_html)
        self.assertIn("applyFirstLookAttribution", research_html)
        self.assertIn("first_look_trial", research_html)
        self.assertIn("sessionStorage.removeItem('uc_completion_nudge_v2_shown')", research_html)
        self.assertNotIn("install now — 30 seconds", research_html)
        self.assertNotIn("No run limit", research_html)
        self.assertNotIn("30\\u201360 seconds", research_html)
        self.assertNotIn(">Any site<", research_html)
        self.assertNotIn("browse any site", research_html.lower())

        search_result_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="search-result",
            ref="searchagentsky-result",
            from_result="ag0000000001",
        )
        self.assertIn('data-task="search-result"', search_result_html)
        self.assertIn("Continue this SearchAgentSky answer", search_result_html)
        self.assertIn(
            "https://searchagentsky.com/r/ag0000000001",
            search_result_html,
        )
        self.assertIn("verify the three most time-sensitive claims", search_result_html)
        self.assertIn('const FIRST_LOOK_TASK = "search-result";', search_result_html)
        self.assertIn(
            'const FIRST_LOOK_FROM_RESULT = "ag0000000001";',
            search_result_html,
        )
        self.assertIn("params.set('from_result', FIRST_LOOK_FROM_RESULT)", search_result_html)
        self.assertIn("ref: FIRST_LOOK_REF", search_result_html)
        self.assertIn("task: FIRST_LOOK_TASK", search_result_html)
        self.assertIn("from_result: FIRST_LOOK_FROM_RESULT", search_result_html)

        invalid_result_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="search-result",
            ref="searchagentsky-result",
            from_result='bad"><script>alert(1)</script>',
        )
        self.assertNotIn('id="task-handoff"', invalid_result_html)
        self.assertNotIn("searchagentsky.com/r/bad", invalid_result_html)
        self.assertIn('const FIRST_LOOK_TASK = "";', invalid_result_html)
        self.assertIn('const FIRST_LOOK_FROM_RESULT = "";', invalid_result_html)

        mismatched_ref_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="search-result",
            ref="other-campaign",
            from_result="ag0000000001",
        )
        self.assertNotIn('id="task-handoff"', mismatched_ref_html)
        self.assertNotIn("searchagentsky.com/r/ag0000000001", mismatched_ref_html)
        self.assertIn('const FIRST_LOOK_TASK = "";', mismatched_ref_html)
        self.assertIn('const FIRST_LOOK_FROM_RESULT = "";', mismatched_ref_html)

        unrelated_task_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task="research",
            ref="searchagentsky-result",
            from_result="ag0000000001",
        )
        self.assertIn('const FIRST_LOOK_TASK = "research";', unrelated_task_html)
        self.assertIn('const FIRST_LOOK_FROM_RESULT = "";', unrelated_task_html)

        untrusted_task = 'apartment"><script>alert(1)</script>'
        fallback_html = _build_first_look_preview_html(
            prompt_limit=5,
            remaining=3,
            task=untrusted_task,
        )
        self.assertNotIn('id="task-handoff"', fallback_html)
        self.assertNotIn(untrusted_task, fallback_html)
        self.assertIn("Compare computing pioneers on Wikipedia", fallback_html)
        self.assertIn(
            'placeholder="Ask the browser to do something..."></textarea>',
            fallback_html,
        )

    def test_client_update_buttons_disable_when_current_and_clear_after_fast_reconnect(self):
        self.assertIn(
            "CLIENT_UPDATE_TIMEOUT_MS = 90000",
            web.CHAT_GEMINI_HTML,
        )
        self.assertIn(
            "btn.disabled = !clientConnected || !updateSupported || !outdated;",
            web.CHAT_GEMINI_HTML,
        )
        self.assertIn(
            "else if (clientUpdateSawDisconnect || !data.client_outdated) {",
            web.CHAT_GEMINI_HTML,
        )
        self.assertIn(
            "Update timed out. Check the local client logs and retry.",
            web.CHAT_GEMINI_HTML,
        )
        self.assertIn(
            "if (!clientUpdateInFlight && !data.client_outdated) clientUpdateError = '';",
            web.CHAT_GEMINI_HTML,
        )
        self.assertIn(
            "CLIENT_UPDATE_TIMEOUT_MS = 90000",
            web.CLAUDE_CHAT_HTML,
        )
        self.assertIn(
            "btn.disabled = !clientConnected || !updateSupported || !outdated;",
            web.CLAUDE_CHAT_HTML,
        )
        self.assertIn(
            "else if (clientUpdateSawDisconnect || !data.client_outdated) {",
            web.CLAUDE_CHAT_HTML,
        )
        self.assertIn(
            "Update timed out. Check the local client logs and retry.",
            web.CLAUDE_CHAT_HTML,
        )
        self.assertIn(
            "if (!clientUpdateInFlight && !data.client_outdated) clientUpdateError = '';",
            web.CLAUDE_CHAT_HTML,
        )
        self.assertIn(
            "CLIENT_UPDATE_TIMEOUT_MS = 90000",
            web.CHAT_CODEX_HTML,
        )
        self.assertIn(
            "btn.disabled = !clientConnected || !updateSupported || !outdated;",
            web.CHAT_CODEX_HTML,
        )
        self.assertIn(
            "else if (clientUpdateSawDisconnect || !data.client_outdated) {",
            web.CHAT_CODEX_HTML,
        )
        self.assertIn(
            "Update timed out. Check the local client logs and retry.",
            web.CHAT_CODEX_HTML,
        )
        self.assertIn(
            "if (!clientUpdateInFlight && !data.client_outdated) clientUpdateError = '';",
            web.CHAT_CODEX_HTML,
        )
        self.assertIn(
            "SETUP_CLIENT_UPDATE_TIMEOUT_MS = 90000",
            web.SETUP_HTML,
        )
        self.assertIn(
            "btn.disabled = !clientConnected || !updateSupported || !outdated;",
            web.SETUP_HTML,
        )
        self.assertIn(
            "else if (setupClientUpdateSawDisconnect || !data.client_outdated) {",
            web.SETUP_HTML,
        )
        self.assertIn(
            "Update timed out. Check the local client logs and retry.",
            web.SETUP_HTML,
        )
        self.assertIn(
            "if (!setupClientUpdateInFlight && !data.client_outdated) setupClientUpdateError = '';",
            web.SETUP_HTML,
        )
        self.assertIn(
            "INSTALL_CLIENT_UPDATE_TIMEOUT_MS = 90000",
            web.INSTALL_ONBOARD_HTML,
        )
        self.assertIn(
            "btn.disabled = !clientConnected || !updateSupported || !outdated;",
            web.INSTALL_ONBOARD_HTML,
        )
        self.assertIn(
            "else if (installClientUpdateSawDisconnect || !data.client_outdated) {",
            web.INSTALL_ONBOARD_HTML,
        )
        self.assertIn(
            "Update timed out. Check the local client logs and retry.",
            web.INSTALL_ONBOARD_HTML,
        )
        self.assertIn(
            "if (!installClientUpdateInFlight && !data.client_outdated) installClientUpdateError = '';",
            web.INSTALL_ONBOARD_HTML,
        )

    def test_trial_auth_session_handshake_contract(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn(
            "fetch('/auth/google', {\n      method: 'POST',\n      credentials: 'include',",
            trial,
        )
        self.assertIn(
            "const meResp = await fetch('/auth/me', {\n          credentials: 'include',\n          cache: 'no-store',",
            trial,
        )
        self.assertIn(
            "const r = await fetch('/auth/me', {\n      credentials: 'include',\n      cache: 'no-store',",
            trial,
        )
        self.assertIn("if (data.pending || data.status === 'pending')", trial)
        self.assertIn("Sign-in succeeded, but session was not established.", trial)
        self.assertEqual(
            trial.count("let activeSlot = 1;"),
            1,
            "TRIAL_CHAT_HTML should not duplicate slot runtime declarations",
        )

    def test_trial_full_width_and_agent_view_layout_contract(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn('#app-shell #main{height:auto;flex:1;min-height:0;min-width:0}', trial)
        self.assertIn('#app-shell #main{width:100%;max-width:none;margin:0}', trial)
        self.assertIn('<a href="#" class="topbar-new" onclick="doNewChat();return false">+ New</a>', trial)
        self.assertIn('id="agent-view"', trial)
        self.assertIn(
            "body.agent-view-open #app-shell #main{position:fixed!important;z-index:1250;right:22px;top:104px;",
            trial,
        )
        self.assertIn(
            "body.agent-view-open #app-shell #main{left:10px;right:10px;top:auto;",
            trial,
        )
        self.assertNotIn('<aside id="sidebar">', trial)
        self.assertNotIn('id="sidebar-toggle"', trial)

    def test_trial_credit_indicator_contract(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn(
            '<span class="credit-pill loading" id="creditpill">',
            trial,
        )
        self.assertIn('.credit-pill{', trial)
        self.assertIn('.credit-pill.low{', trial)
        self.assertIn('.credit-pill.exhausted{', trial)
        self.assertIn('.credit-pill.error{', trial)
        self.assertIn('.credit-pill.unavailable{', trial)
        self.assertIn("_creditState = null;", trial)
        self.assertIn("_creditState = (data.credit && typeof data.credit === 'object') ? data.credit : null;", trial)
        self.assertIn("_renderCreditPill();", trial)
        self.assertIn("function _renderCreditPill()", trial)
        self.assertIn("function refreshCreditState()", trial)
        self.assertIn("fetch('/auth/me'", trial)
        self.assertIn("Credit status unavailable. Retrying automatically.", trial)
        self.assertIn("prefers-reduced-motion:reduce", trial)
        # Refresh called after completed/failed turns
        self.assertIn("refreshCreditState();", trial)

    def test_hosted_workspace_profile_selector_contract(self):
        trial = web.TRIAL_CHAT_HTML
        self.assertIn('id="profilesel" class="workspace-only" hidden', trial)
        self.assertIn("function loadHostedProfiles()", trial)
        self.assertIn("fetch('/web/provision/profiles'", trial)
        self.assertIn("A sandboxed copy of this Chrome profile will be used", trial)
        self.assertIn(
            "if (hostedWorkspaceMode) payload.profile_path = profileSelectionReady ? profilePath : '';",
            trial,
        )
        self.assertIn("loadHostedProfiles();", trial)

    def test_rendered_hosted_chat_scripts_parse(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for hosted chat syntax tests")
        for workspace in (False, True):
            html = web.TRIAL_CHAT_HTML.replace(
                "__HOSTED_PAGE_TITLE__",
                "Unchained Workspace" if workspace else "Unchained Trial",
            ).replace("__HOSTED_WORKSPACE_MODE__", str(workspace).lower()).replace(
                "__WORKBENCH_SHELL_ENABLED__", str(workspace).lower()
            )
            scripts = [
                body
                for attrs, body in re.findall(
                    r"<script([^>]*)>(.*?)</script>", html, flags=re.IGNORECASE | re.DOTALL
                )
                if "src=" not in attrs.lower()
                and "application/ld+json" not in attrs.lower()
            ]
            self.assertTrue(scripts, "rendered hosted chat has no inline scripts")
            for index, script in enumerate(scripts):
                result = subprocess.run(
                    [node, "--check"],
                    input=script,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    result.returncode,
                    0,
                    f"hosted chat script {index} failed to parse "
                    f"(workspace={workspace}):\n{result.stderr}",
                )

    def test_admin_credit_column_and_grant_dialog_contract(self):
        admin = web.ADMIN_HTML
        self.assertIn("<th>Credit</th>", admin)
        self.assertIn("Grant Credit", admin)
        self.assertIn('class="btn btn-grant js-grant-credit"', admin)
        self.assertIn("function escAttr", admin)
        self.assertIn('data-user-id="', admin)
        self.assertIn("openGrantDialog", admin)
        self.assertIn('id="grant-dialog"', admin)
        self.assertIn('class="table-scroll"', admin)
        self.assertIn('#users-table{min-width:', admin)
        self.assertIn('id="grant-amount"', admin)
        self.assertIn('id="grant-reason"', admin)
        self.assertIn('id="grant-err"', admin)
        self.assertIn('id="grant-submit-btn"', admin)
        self.assertIn('id="grant-cancel-btn"', admin)
        self.assertIn('/admin/credit/grant', admin)
        self.assertIn("_generateOperationId", admin)
        self.assertIn("_grantOperationId", admin)
        self.assertIn("user_id: _grantUserId", admin)
        self.assertIn("amount_usd: raw", admin)
        self.assertIn("reason: reason", admin)
        self.assertIn("operation_id: _grantOperationId", admin)
        self.assertIn("globalThis.crypto.randomUUID", admin)
        # Escape/Cancel keyboard handling
        self.assertIn("e.key === 'Escape'", admin)
        self.assertIn("closeGrantDialog()", admin)
        # Focus restoration
        self.assertIn("_grantReturnFocus", admin)
        # Validation
        self.assertIn("Number.isFinite(amount)", admin)
        self.assertIn("up to 6 decimal places", admin)
        self.assertIn("e.key === 'Tab'", admin)
        self.assertIn("if (_grantBusy) return;", admin)
        self.assertIn("cancelBtn.disabled = true", admin)
        self.assertIn("submitBtn.dataset.complete === '1'", admin)
        # Replay/retry — operation_id retained on error but cleared on 409
        self.assertIn("r.status === 409", admin)
        # Success reloads table
        self.assertIn("loadUsers()", admin)

    def test_admin_inline_scripts_parse(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for admin syntax tests")
        scripts = [
            body
            for attrs, body in re.findall(
                r"<script([^>]*)>(.*?)</script>",
                web.ADMIN_HTML,
                flags=re.IGNORECASE | re.DOTALL,
            )
            if "src=" not in attrs.lower()
        ]
        self.assertTrue(scripts, "admin page has no inline scripts")
        for index, script in enumerate(scripts):
            result = subprocess.run(
                [node, "--check"],
                input=script,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                result.returncode,
                0,
                f"admin script {index} failed to parse:\n{result.stderr}",
            )


class TestTrialModelStorageIsolation(unittest.TestCase):
    def _run_storage_runtime(self, assertions: str) -> None:
        trial_html = web.TRIAL_CHAT_HTML.replace("__HOSTED_WORKSPACE_MODE__", "false").replace(
            "__WORKBENCH_SHELL_ENABLED__", "false"
        )
        match = re.search(
            r"const _TRIAL_MODEL_STORAGE_PREFIX = .*?(?=\nfunction _nextAfterLogin\()",
            trial_html,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "trial model storage runtime missing")
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for trial storage runtime tests")
        runtime = r"""
class MemoryStorage {
  constructor() { this.values = new Map(); }
  getItem(key) { return this.values.has(key) ? this.values.get(key) : null; }
  setItem(key, value) { this.values.set(String(key), String(value)); }
  removeItem(key) { this.values.delete(String(key)); }
}
const localStorage = new MemoryStorage();
const elements = {
  modelsel: {value: 'google/gemini-3.1-flash-lite'},
  'model-custom-input': {value: ''},
  'control-link': {style: {display: 'none'}},
  'hosted-admin-link': {style: {display: 'none'}},
};
const document = {getElementById: id => elements[id] || null};
let _userId = '';
let _isAdmin = false;
function _defaultTrialModel() { return 'google/gemini-3.1-flash-lite'; }
function _syncCustomModelUi() {}
""" + match.group(0) + assertions
        result = subprocess.run(
            [node, "-e", runtime],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_two_accounts_do_not_share_or_retain_model_state(self):
        self._run_storage_runtime(r"""
localStorage.setItem('unrelated', 'keep-me');
_setTrialIdentity('opaque-user-a');
_persistTrialModel('vendor/private-admin-model');
if (_readTrialModelPreference() !== 'vendor/private-admin-model') throw new Error('account A did not restore its model');
_setTrialIdentity('opaque-user-b');
if (_readTrialModelPreference() !== '') throw new Error('account B inherited account A model');
if (localStorage.getItem(_trialModelKey('opaque-user-a')) !== null) throw new Error('account A state survived identity change');
_persistTrialModel('google/gemini-3.1-flash-lite');
if (_readTrialModelPreference() !== 'google/gemini-3.1-flash-lite') throw new Error('account B preference was not scoped');
if (localStorage.getItem('unrelated') !== 'keep-me') throw new Error('unrelated storage was cleared');
""")

    def test_unowned_legacy_model_does_not_cross_accounts_or_logout(self):
        self._run_storage_runtime(r"""
localStorage.setItem('unrelated', 'keep-me');
localStorage.setItem(_TRIAL_ACTIVE_IDENTITY_KEY, 'opaque-user-a');
localStorage.setItem(_LEGACY_MODEL_KEY, 'vendor/account-a-model');
localStorage.setItem(_LEGACY_MODEL_OWNER_KEY, 'opaque-user-a');
_setTrialIdentity('opaque-user-b');
if (_readTrialModelPreference() !== '') throw new Error('account B migrated account A legacy model');
if (localStorage.getItem(_LEGACY_MODEL_KEY) !== null) throw new Error('legacy model was not discarded');
localStorage.setItem(_LEGACY_MODEL_KEY, 'vendor/account-b-model');
localStorage.setItem(_LEGACY_MODEL_OWNER_KEY, 'opaque-user-b');
if (_readTrialModelPreference() !== 'vendor/account-b-model') throw new Error('owned legacy model was not migrated');
_setTrialIdentity('');
if (localStorage.getItem(_trialModelKey('opaque-user-b')) !== null) throw new Error('logout retained account B model');
if (localStorage.getItem(_TRIAL_ACTIVE_IDENTITY_KEY) !== null) throw new Error('logout retained active identity');
if (localStorage.getItem('unrelated') !== 'keep-me') throw new Error('logout cleared unrelated storage');
""")

    def test_admin_control_is_hidden_for_second_non_admin_account(self):
        self._run_storage_runtime(r"""
_applyTrialIdentity({user_id: 'opaque-admin-a', is_admin: true});
if (elements['control-link'].style.display !== '') throw new Error('admin account did not see control link');
if (elements['hosted-admin-link'].style.display !== '') throw new Error('admin account did not see admin link');
_setTrialIdentity('');
if (elements['control-link'].style.display !== 'none') throw new Error('logout retained admin control link');
if (elements['hosted-admin-link'].style.display !== 'none') throw new Error('logout retained admin link');
_applyTrialIdentity({user_id: 'opaque-user-b', is_admin: false});
if (elements['control-link'].style.display !== 'none') throw new Error('non-admin account inherited admin control link');
if (elements['hosted-admin-link'].style.display !== 'none') throw new Error('non-admin account inherited admin link');
_syncTrialAdminUi();
if (elements['control-link'].style.display !== 'none') throw new Error('non-admin render revealed admin control link');
if (elements['hosted-admin-link'].style.display !== 'none') throw new Error('non-admin render revealed admin link');
""")

    def test_trial_template_has_no_unscoped_model_writes(self):
        self.assertNotIn("localStorage.setItem('unchained_model'", web.TRIAL_CHAT_HTML)
        self.assertIn("_persistTrialModel(evt.model)", web.TRIAL_CHAT_HTML)
        self.assertIn("controlLink.style.display = _isAdmin ? '' : 'none'", web.TRIAL_CHAT_HTML)
        self.assertIn("function showMain()", web.TRIAL_CHAT_HTML)
        self.assertIn("  _syncTrialAdminUi();", web.TRIAL_CHAT_HTML)
        storage_runtime = web.TRIAL_CHAT_HTML[
            web.TRIAL_CHAT_HTML.index("const _TRIAL_MODEL_STORAGE_PREFIX"):
            web.TRIAL_CHAT_HTML.index("function _nextAfterLogin")
        ]
        self.assertNotIn("email", storage_runtime.lower())


class TestHostedProfileSelectionRestore(unittest.TestCase):
    """A transient profile-list outage must not switch a saved profile to default."""

    _REMEMBERED_PROFILE = "/chrome/Profile 5"

    def _run_profile_load(
        self,
        fetch_stub: str,
        *,
        timer_stub: str = "globalThis.setTimeout",
    ) -> None:
        html = web.TRIAL_CHAT_HTML.replace("__HOSTED_WORKSPACE_MODE__", "true")
        loader_start = html.index("async function loadHostedProfiles()")
        loader_end = html.index("\nfunction _hostedModelLabel", loader_start)
        loader = html[loader_start:loader_end]
        send_start = html.index("async function doSend()")
        send_end = html.index("\nlet _upgradeDismissed", send_start)
        sender = html[send_start:send_end]
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for hosted profile runtime tests")

        scenario = r"""
const remembered = __REMEMBERED__;
const profileFetch = __FETCH_STUB__;
const values = new Map([['hosted-profile-key', remembered]]);
const removed = [];
const select = {innerHTML: '', disabled: false, value: '', appendChild() {}};
const note = {textContent: ''};
const posts = [];
const classList = {add() {}, remove() {}};
const elements = {
  profilesel: select,
  'profile-note': note,
  msginput: {value: 'test request', style: {}},
  sendbtn: {style: {}, disabled: false, setAttribute() {}},
  cancelbtn: {style: {}},
  slotbar: {classList},
  'agent-bar': {classList},
};
const localStorage = {
  getItem(key) { return values.has(key) ? values.get(key) : null; },
  setItem(key, value) { values.set(key, String(value)); },
  removeItem(key) { removed.push(key); values.delete(key); },
};
const document = {
  getElementById: id => elements[id] || null,
  createElement: () => ({value: '', textContent: ''}),
};
const setTimeout = __TIMER_STUB__;
const clearTimeout = () => {};
const fetch = async (url, options) => {
  if (url === '/web/provision/profiles') return profileFetch(options);
  throw new Error('unexpected fetch ' + url);
};
async function chatReconnectFetch(url, options) {
  if (url !== '/web/chat') throw new Error('unexpected chat URL ' + url);
  posts.push(JSON.parse(options.body));
  return {ok: false, status: 500, json: async () => ({error: 'stop after payload'})};
}
const hostedWorkspaceMode = true;
let profileSelectionReady = false;
let selectedProfilePath = '';
let sending = false;
let newChatPending = false;
let lastLocalSetupReady = true;
let agentId = 'test-agent';
let sessionId = 'test-session';
let activeSlot = 1;
let _isAdmin = false;
let _cancelCtrl = null;
let _turnCount = 0;
let _navTrail = [];
const AbortController = globalThis.AbortController;
function _hostedProfileStoreKey() { return 'hosted-profile-key'; }
function currentProfilePath() { return selectedProfilePath; }
async function syncTrialSessionFromStorage() { return true; }
function updateSendAvailability(ready) {
  elements.sendbtn.disabled = !ready || !profileSelectionReady;
}
function _newChatRecoveryBlocked() { return false; }
function currentModel() { return 'test-model'; }
function _incTrialMsgCount() {}
function addUserBubble() {}
function addAsstBubble() { return {querySelector: () => null}; }
function appendText() {}
function _finalizeGroup() {}
function renderNavTrail() {}
function maybeShowUpgrade() {}
function refreshCreditState() {}
function beginAgentViewResponseTurn() {}
function completeAgentShellTurn() {}
__LOADER__
__SENDER__
(async () => {
  await loadHostedProfiles();
  if (elements.sendbtn.disabled) throw new Error('send button stayed disabled after profile loading finished');
  await doSend();
  if (selectedProfilePath !== remembered) {
    throw new Error('profile discovery silently cleared the selected Chrome profile');
  }
  if (values.get('hosted-profile-key') !== remembered || removed.includes('hosted-profile-key')) {
    throw new Error('profile discovery deleted the remembered Chrome profile');
  }
  if (posts.length !== 1 || posts[0].profile_path !== remembered) {
    throw new Error('chat request silently opted into the default/guest workspace');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        scenario = (
            scenario.replace("__REMEMBERED__", json.dumps(self._REMEMBERED_PROFILE))
            .replace("__FETCH_STUB__", fetch_stub)
            .replace("__TIMER_STUB__", timer_stub)
            .replace("__LOADER__", loader)
            .replace("__SENDER__", sender)
        )
        runtime = r"""
const vm = require('vm');
const context = {
  AbortController: globalThis.AbortController,
  setTimeout: globalThis.setTimeout,
  process,
  console,
};
vm.createContext(context);
vm.runInContext(__SCENARIO__, context);
""".replace("__SCENARIO__", json.dumps(scenario))
        result = subprocess.run(
            [node, "-e", runtime],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_transport_error_preserves_the_remembered_profile_intent(self):
        self._run_profile_load("async () => { throw new Error('bridge unavailable'); }")

    def test_hung_profile_load_times_out_and_unblocks_send(self):
        self._run_profile_load(
            "async options => {"
            "if (!elements.sendbtn.disabled) throw new Error('send remained enabled during profile loading');"
            "if (!note.textContent.includes('Loading Chrome profile selection')) "
            "throw new Error('profile loading state was not surfaced');"
            "return new Promise((resolve, reject) => {"
            "if (options.signal.aborted) reject(new Error('aborted'));"
            "else options.signal.addEventListener('abort', () => reject(new Error('aborted')));"
            "});"
            "}",
            timer_stub="callback => { callback(); return 1; }",
        )

    def test_empty_inventory_does_not_erase_a_profile_during_a_bridge_outage(self):
        # The relay profile helper raises on transport errors; the UI must not
        # interpret an unavailable inventory as user intent to use the
        # dedicated/guest workspace.
        self._run_profile_load(
            "async () => ({ok: true, json: async () => ({profiles: []})})"
        )

    def test_available_remembered_profile_is_restored(self):
        self._run_profile_load(
            "async () => ({ok: true, json: async () => ({profiles: ["
            "{path: '/chrome/Profile 5', name: 'Profile 5'}]})})"
        )

    def test_hosted_chat_waits_for_profile_selection_before_sending(self):
        trial = web.TRIAL_CHAT_HTML
        start = trial.index("async function doSend()")
        end = trial.index("\nlet _upgradeDismissed", start)
        sender = trial[start:end]
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required for hosted profile runtime tests")
        scenario = r"""
const note = {textContent: ''};
const hostedWorkspaceMode = true;
let profileSelectionReady = false;
let sending = false;
let newChatPending = false;
let syncCalled = false;
const document = {getElementById: id => id === 'profile-note' ? note : null};
async function syncTrialSessionFromStorage() { syncCalled = true; return true; }
function _newChatRecoveryBlocked() { return false; }
__SENDER__
(async () => {
  await doSend();
  if (syncCalled) throw new Error('send continued while profile selection was unresolved');
  if (!note.textContent.includes('profile selection is still loading')) {
    throw new Error('profile-loading state was not surfaced');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        scenario = scenario.replace("__SENDER__", sender)
        runtime = r"""
const vm = require('vm');
const context = {process, console};
vm.createContext(context);
vm.runInContext(__SCENARIO__, context);
""".replace("__SCENARIO__", json.dumps(scenario))
        result = subprocess.run([node, "-e", runtime], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class TestAuthenticatedIdentityContracts(unittest.IsolatedAsyncioTestCase):
    async def test_auth_me_returns_stable_opaque_user_id(self):
        from web_app.handlers import auth_admin

        user = {
            "user_id": "opaque-user-a",
            "status": "approved",
            "user_type": "claude",
            "name": "User A",
            "picture": "",
        }
        auth_store = SimpleNamespace(
            find_user_by_email=lambda _email: user,
            get_demo_count=lambda _email: 0,
        )
        core = SimpleNamespace(
            _authenticate=lambda _request: {
                "user_id": user["user_id"],
                "email": "user-a@example.test",
                "agent_id": "claude-test",
            },
            _auth=auth_store,
            _is_demo_unlimited=lambda _user: False,
            ADMIN_EMAILS=set(),
        )
        with patch.object(auth_admin, "_core", return_value=core):
            response = await auth_admin.handle_auth_me(SimpleNamespace())

        payload = json.loads(response.body.decode())
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["user_id"], "opaque-user-a")
        self.assertIn("hosted_model_policy", payload)
        self.assertIn(
            "nvidia/nemotron-3-super-120b-a12b:free",
            payload["hosted_model_policy"]["models"],
        )
        self.assertNotIn("updated_by", payload["hosted_model_policy"])


class TestWebCoreResolverContracts(unittest.TestCase):
    """Ensure extracted modules bind to the active web runtime module."""

    def test_get_core_prefers_web_py_main_module(self):
        from web_app.core import get_core

        fake_main = ModuleType("__main__")
        fake_main.__file__ = "/tmp/web.py"
        fake_main._auth = object()
        fake_main.create_session_token = lambda *_args, **_kwargs: ""

        with patch.dict(sys.modules, {"__main__": fake_main}, clear=False):
            self.assertIs(get_core(), fake_main)

    def test_get_core_falls_back_to_loaded_web_module(self):
        from web_app.core import get_core

        fake_main = ModuleType("__main__")
        fake_main.__file__ = "/tmp/not_web.py"
        fake_web = ModuleType("web")

        with patch.dict(
            sys.modules,
            {"__main__": fake_main, "web": fake_web},
            clear=False,
        ):
            self.assertIs(get_core(), fake_web)


class TestWebAnalyticsIsolationContracts(unittest.TestCase):
    def test_analytics_db_isolated_from_auth_db_by_default(self):
        configured = os.environ.get("UNCHAINED_ANALYTICS_DB_PATH", "").strip()
        if configured:
            self.skipTest("explicit analytics DB path configured via env")
        auth_db = os.path.abspath(web._auth.db_path)
        analytics_db = os.path.abspath(web._analytics.db_path)
        self.assertNotEqual(
            auth_db,
            analytics_db,
            "analytics writes should not use the auth/session SQLite file",
        )


class TestStealthEvasions(unittest.TestCase):
    """Tests for the modular stealth evasion system in chrome_bridge.py."""

    def test_resolve_all_by_default(self):
        from chrome_bridge import _resolve_stealth_evasions, ALL_STEALTH_EVASION_NAMES
        result = _resolve_stealth_evasions("", "")
        self.assertEqual(result, set(ALL_STEALTH_EVASION_NAMES))

    def test_resolve_explicit_all(self):
        from chrome_bridge import _resolve_stealth_evasions, ALL_STEALTH_EVASION_NAMES
        result = _resolve_stealth_evasions("all", "")
        self.assertEqual(result, set(ALL_STEALTH_EVASION_NAMES))

    def test_resolve_specific_evasions(self):
        from chrome_bridge import _resolve_stealth_evasions
        result = _resolve_stealth_evasions("webdriver,screen", "")
        self.assertEqual(result, {"webdriver", "screen"})

    def test_resolve_disable_subtracts(self):
        from chrome_bridge import _resolve_stealth_evasions, ALL_STEALTH_EVASION_NAMES
        result = _resolve_stealth_evasions("", "webgl,plugins")
        self.assertEqual(result, set(ALL_STEALTH_EVASION_NAMES) - {"webgl", "plugins"})

    def test_resolve_unknown_names_ignored(self):
        from chrome_bridge import _resolve_stealth_evasions
        result = _resolve_stealth_evasions("webdriver,bogus_name", "")
        self.assertEqual(result, {"webdriver"})

    def test_build_stealth_js_empty_set(self):
        from chrome_bridge import _build_stealth_js
        self.assertEqual(_build_stealth_js(set()), "")

    def test_build_stealth_js_subset(self):
        from chrome_bridge import _build_stealth_js
        js = _build_stealth_js({"webdriver"})
        self.assertIn("webdriver", js)
        self.assertNotIn("screen", js)
        self.assertNotIn("plugins", js)

    def test_build_stealth_js_all_evasions(self):
        from chrome_bridge import _build_stealth_js, ALL_STEALTH_EVASION_NAMES
        js = _build_stealth_js(set(ALL_STEALTH_EVASION_NAMES))
        self.assertGreater(len(js), 3000)
        self.assertIn("webdriver", js)
        self.assertIn("screenX", js)  # mouse_coords

    def test_base_and_headless_cover_all(self):
        from chrome_bridge import STEALTH_BASE_EVASIONS, STEALTH_HEADLESS_EVASIONS, ALL_STEALTH_EVASION_NAMES
        self.assertEqual(STEALTH_BASE_EVASIONS | STEALTH_HEADLESS_EVASIONS,
                         ALL_STEALTH_EVASION_NAMES)

    def test_base_and_headless_no_overlap(self):
        from chrome_bridge import STEALTH_BASE_EVASIONS, STEALTH_HEADLESS_EVASIONS
        self.assertFalse(STEALTH_BASE_EVASIONS & STEALTH_HEADLESS_EVASIONS)

    def test_each_js_evasion_returns_nonempty_string(self):
        from chrome_bridge import STEALTH_JS_EVASIONS
        for name, _desc, builder in STEALTH_JS_EVASIONS:
            js = builder()
            self.assertIsInstance(js, str, f"{name} should return str")
            self.assertGreater(len(js), 10, f"{name} should return non-trivial JS")

    def test_webgl_gpu_consistent_per_session(self):
        from chrome_bridge import _ev_webgl
        js1 = _ev_webgl()
        js2 = _ev_webgl()
        self.assertEqual(js1, js2, "WebGL GPU should be consistent per session")


class AgentIdClaimTests(unittest.TestCase):
    """The agent socket is addressed by agent id, so a claim must be the caller's own.

    Archives are delivered to the agent id on a session record. Accepting a claim for
    another account's base id would hand that account's transcripts to whoever made it.
    """

    def test_one_lane_has_one_client(self):
        from web_app.handlers.chat_stream import _client_conflict, _client_kind

        # An unnamed client is "unknown", so it neither displaces nor is displaced by
        # a named one — but two unnamed clients are the same kind and may reconnect.
        self.assertEqual(_client_kind({}), "unknown")
        self.assertEqual(_client_kind({"client": "desktop"}), "desktop")
        self.assertEqual(_client_kind({"client": "../weird"}), "unknown")
        self.assertFalse(_client_conflict({}, {"client": ""}))
        # A reconnect from the same kind is not a conflict; a different kind is.
        self.assertFalse(_client_conflict({}, {"client": "cli"}))
        self.assertFalse(_client_conflict({"client": "desktop"}, {"client": "desktop"}))
        # A desktop never displaces the CLI agent...
        self.assertTrue(_client_conflict({}, {"client": "desktop"}))
        self.assertTrue(_client_conflict({"client": "cli"}, {"client": "desktop"}))
        # ...and the CLI agent takes the lane back without being refused: a refused CLI
        # exits (it expects auth_ok), while the desktop just retries.
        self.assertFalse(_client_conflict({"client": "desktop"}, {}))
        self.assertFalse(_client_conflict({"client": "desktop"}, {"client": "cli"}))

    def test_a_client_may_name_its_own_lane_only(self):
        from web_app.handlers.chat_stream import _agent_id_claim_is_ours

        self.assertTrue(_agent_id_claim_is_ours("abc12345", "claude-abc12345"))
        self.assertTrue(_agent_id_claim_is_ours("abc12345", "claude-abc12345-desktop"))
        self.assertFalse(_agent_id_claim_is_ours("abc12345", "claude-ffffffff-desktop"))
        self.assertFalse(_agent_id_claim_is_ours("abc12345", "claude-abc12345x"))
        self.assertFalse(_agent_id_claim_is_ours("abc12345", "../claude-abc12345"))
        self.assertFalse(_agent_id_claim_is_ours("abc12345", ""))


if __name__ == "__main__":
    unittest.main()
