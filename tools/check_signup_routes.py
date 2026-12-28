"""Offline browser smoke test for signup, approval and installer handoffs.

From unchained/ with Chrome installed:
    uv run --with playwright python ../tools/check_signup_routes.py

Uses the real page handlers. All browser traffic is intercepted; account
responses and bridge state are fixtures. No provider or installer is contacted.
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import web as aio
from aiohttp.test_utils import make_mocked_request
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unchained"))
os.environ["JWT_SECRET"] = "offline-browser-test"
os.environ["GITHUB_CLIENT_ID"] = os.environ["GITHUB_CLIENT_SECRET"] = "fixture"

import web
from web_app.handlers import auth_admin, pages


ORIGIN = "https://signup.test"
PAGES = {
    "/trial": pages.handle_trial_page,
    "/workspace": pages.handle_workspace_page,
    "/local": pages.handle_local_page,
    "/chat": pages.handle_chat_redirect,
    "/app": pages.handle_claude_page,
    "/setup": auth_admin.handle_setup_page,
    "/chat-gemini": pages.handle_chat_gemini_page,
    "/chat-claude": pages.handle_chat_claude_page,
    "/install": pages.handle_install_page,
}


async def check(browser, path):
    page = await browser.new_page(viewport={"width": 390, "height": 844} if path in ("/chat", "/trial") else None)
    page.set_default_timeout(5000)
    errors, commands = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    approved = pending = connected = False
    funded = path == "/workspace"
    destination = "/local" if path in ("/chat", "/app") else path

    async def respond(route):
        url = urlsplit(route.request.url)
        if url.netloc != "signup.test":
            await route.abort()
            return
        if url.path in PAGES and route.request.resource_type == "document":
            request = make_mocked_request("GET", url.path + ("?" + url.query if url.query else ""))
            try:
                response = await PAGES[url.path](request)
            except aio.HTTPFound as redirect:
                # Playwright only intercepts the first request of an HTTP redirect chain.
                assert redirect.location.startswith("/") and not redirect.location.startswith("//")
                await route.fulfill(content_type="text/html", body=(
                    f"<script>location.replace({json.dumps(redirect.location)})</script>"
                ))
                return
            await route.fulfill(content_type="text/html", body=response.text)
            return
        if url.path in ("/web/install-token", "/trial/token"):
            commands.append(url.path)
            await route.fulfill(json={"curl_command": "example", "powershell_command": "example"})
            return
        body = {
            "/auth/me": {"authenticated": approved, "pending": pending, "user_id": "fixture",
                         "agent_id": "fixture", "credit": {"available": True, "total_granted_micro_usd": int(funded)}},
            "/web/chat/status": {"connected": connected, "chat_connected": funded or connected,
                                 "bridge_connected": connected, "client_connected": connected},
            "/web/chat/history": {"messages": []},
            "/web/provision/profiles": {"profiles": []},
            "/web/provision/status": {"providers": []},
        }.get(url.path, {})
        await route.fulfill(json=body)

    await page.route("**/*", respond)
    with patch.object(web, "_authenticate", side_effect=lambda _: {"user_id": "fixture"} if approved else None), \
            patch.object(pages, "_has_received_hosted_credit", AsyncMock(return_value=funded)):
        await page.goto(ORIGIN + path)
        await page.locator("#gh-login-btn").wait_for()
        assert await page.locator("#login .login-card").is_visible(), path
        pending = True
        await page.reload()
        await page.locator("#pending").wait_for()
        pending, approved = False, True
        await page.goto(ORIGIN + path)
        await page.locator("#main").wait_for()
        setup = urlsplit(path).path == "/setup"
        if setup or path in ("/chat-gemini", "/chat-claude"):
            if setup:
                await page.evaluate("acceptConsent()")
                if path == "/setup":
                    await page.locator("#provider-select").select_option("codex-sdk")
                    destination = "/setup?provider=codex-sdk"
                assert await page.locator(".setup-install-primary").get_attribute("href") == await page.locator("#setup-banner-connect").get_attribute("href")
            link = page.locator("#setup-banner-connect" if setup else "#banner-connect")
            href = await link.get_attribute("href")
            assert "setup=agent" in href and not commands, path
            await link.click()
        else:
            await page.locator("#install-modal").wait_for()
            assert await page.locator("#command-panel").is_hidden() and not commands, path
            await page.locator("#command-toggle").click()
            await page.wait_for_function("document.querySelector('#install-cmd').textContent === 'example'")
            assert commands == ["/trial/token" if path in ("/workspace", "/trial") else "/web/install-token"], path
            await page.locator(".modal-installer").click()
        await page.locator("#ready-panel").wait_for()
        assert await page.locator("#desktop-card").is_hidden(), path
        install_url = page.url
        approved = False
        await page.reload()
        await page.locator("#auth-panel a").click()
        await page.locator("#gh-login-btn").wait_for()
        login = urlsplit(page.url)
        assert login.path == ("/trial" if path in ("/workspace", "/trial") else "/local"), path
        assert ORIGIN + parse_qs(login.query)["next"][0] == install_url, path
        # Simulate a provider redirect returning to the sign-in URL with a session.
        approved = True
        if path in ("/workspace", "/local"):
            callback = page.url
            await page.goto(callback + "&auth_error=github_denied")
            await page.locator("#loginerr").wait_for()
            assert "canceled" in await page.locator("#loginerr").inner_text()
            await page.goto(callback)
        else:
            await page.reload()
        await page.wait_for_url(install_url)
        await page.locator("#ready-panel").wait_for()
        connected = True
        await page.evaluate("checkInstallAgentStatus()")
        await page.locator("#trial-ready a").click()
        await page.wait_for_url(ORIGIN + destination)
        if setup:
            await page.locator("#main").wait_for()
            assert await page.locator("#provider-select").input_value() == destination.split("=")[1]
        if path == "/local":
            await page.goto(ORIGIN + "/install?setup=agent&return_to=mcp")
            await page.locator("#ready-panel").wait_for()
            await page.evaluate("updateInstallAgentStatusUI({bridge_connected:true,chat_connected:false})")
            assert await page.locator("#trial-ready a").is_visible()
            assert await page.locator("#trial-ready a").get_attribute("href") == ORIGIN + "/mcp"
        assert not errors, (path, errors)
    await page.close()
    print("PASS", path)


async def main():
    with patch.object(web, "_track_page_view"), patch.object(web, "_track_redirect"), \
            patch.object(web, "GOOGLE_CLIENT_ID", "fixture"):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome")
            for path in ("/workspace", "/trial", "/chat", "/app", "/local", "/local?provider=codex-cli",
                         "/local?provider=codex-sdk", "/local?provider=opencode-cli", "/setup",
                         "/setup?provider=claude-sdk", "/setup?provider=codex-sdk", "/chat-gemini", "/chat-claude"):
                await check(browser, path)
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
