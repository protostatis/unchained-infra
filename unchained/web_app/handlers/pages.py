"""Page handlers extracted from web.py."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from html import escape
from urllib.parse import parse_qs, quote, urlencode

from aiohttp import web


from web_app import discovery
from web_app.core import get_core as _core
from web_app.research_desk_page import build_research_desk_html as _build_research_desk_html
from web_app.templates import (
    BROWSERBASE_ALTERNATIVE_HTML,
    BROWSER_MCP_ALTERNATIVE_HTML,
    CHROME_TAX_HTML,
    FIRST_LOOK_PREVIEW_HTML,
    UNBROWSER_PAGE_HTML,
    _WORKBENCH_ASSET_REFS,
    _WORKBENCH_ASSET_SLOT,
)


log = logging.getLogger(__name__)


_FIRST_LOOK_TASK_HANDOFFS = {
    "apartment": {
        "label": "Apartment search task",
        "prompt": (
            "Find up to five current 2-bedroom apartment listings in Chicago under "
            "$2,000 per month. Compare rent, neighborhood, laundry, pet policy, and "
            "source link. Do not contact anyone."
        ),
    },
    "flight": {
        "label": "Flight comparison task",
        "prompt": (
            "Compare current round-trip flight options from Chicago to Tokyo for a "
            "one-week trip next month. Show price, total duration, stops, dates, and "
            "source link. Do not book anything."
        ),
    },
    "research": {
        "label": "Research comparison task",
        "prompt": (
            "Compare three current browser automation or agent-tool products using "
            "their public documentation. Build a sourced table of capabilities, setup, "
            "pricing claims, and tradeoffs. Do not sign in, purchase, or submit forms."
        ),
    },
    "search-result": {
        "label": "Continue this SearchAgentSky answer",
        "prompt": "",
    },
}

_UNBROWSER_OUTBOUND_DESTINATIONS = {
    "/go/unbrowser-connect": (
        "/install?ref=unbrowser_demo_complete_v1&utm_source=unchainedsky"
        "&utm_medium=product&utm_campaign=unbrowser_demo_complete_v1",
        "unbrowser_connect_computer",
        "unchained_install",
    ),
    "/go/unbrowser-github": (
        "https://github.com/protostatis/unbrowser",
        "unbrowser_install_github",
        "github_repository",
    ),
    "/go/unbrowser-smithery": (
        "https://smithery.ai/servers/protostatis-dev/unbrowser",
        "unbrowser_open_smithery",
        "smithery_listing",
    ),
}


def _sanitize_first_look_ref(value: str) -> str:
    """Keep acquisition attribution bounded and safe for analytics and URLs."""
    return "".join(
        ch for ch in str(value or "")
        if ch.isascii() and (ch.isalnum() or ch in "._:-")
    )[:64]


def _sanitize_first_look_result_id(value: str) -> str:
    """Accept only the opaque public-result identifier used by SearchAgentSky."""
    text = str(value or "").strip().lower()
    return text if re.fullmatch(r"[a-z0-9]{12}", text) else ""


_LEGAL_LAST_UPDATED = "July 12, 2026"


def _build_legal_page(
    *,
    title: str,
    description: str,
    canonical_path: str,
    current_path: str,
    content: str,
    contact_email: str,
) -> str:
    """Wrap legal copy in the shared, dependency-free public site shell."""
    safe_contact = escape(contact_email, quote=True)
    nav_links = []
    for href, label in (
        ("/", "Home"),
        ("/demo", "Demo"),
        ("/privacy", "Privacy"),
        ("/data-deletion", "Data deletion"),
    ):
        current = ' aria-current="page"' if href == current_path else ""
        nav_links.append(f'<li><a href="{href}"{current}>{label}</a></li>')
    nav = "".join(nav_links)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="{escape(description, quote=True)}">
  <meta name="theme-color" content="#0b0a10">
  <link rel="canonical" href="https://unchainedsky.com{canonical_path}">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <title>{escape(title)} | Unchained</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #0b0a10;
      --surface: #15121d;
      --line: #2c2738;
      --text: #f1ede2;
      --muted: #aaa397;
      --accent: #ff6a3d;
      --signal: #b6f25c;
    }}
    * {{ box-sizing: border-box; }}
    html {{ scroll-behavior: smooth; }}
    body {{
      margin: 0;
      min-width: 320px;
      background:
        radial-gradient(circle at 12% 0%, rgba(182, 242, 92, .07), transparent 30rem),
        radial-gradient(circle at 88% 12%, rgba(255, 106, 61, .07), transparent 28rem),
        var(--bg);
      color: var(--text);
      font-family: "Avenir Next", "Helvetica Neue", sans-serif;
      line-height: 1.7;
    }}
    body::before {{
      position: fixed;
      inset: 0;
      z-index: -1;
      background-image:
        linear-gradient(rgba(255, 255, 255, .025) 1px, transparent 1px),
        linear-gradient(90deg, rgba(255, 255, 255, .025) 1px, transparent 1px);
      background-size: 48px 48px;
      content: "";
      mask-image: linear-gradient(to bottom, black, transparent 72%);
    }}
    a {{ color: var(--signal); text-underline-offset: .2em; }}
    a:hover {{ color: #d5ff97; }}
    a:focus-visible {{ outline: 3px solid var(--accent); outline-offset: 4px; border-radius: 2px; }}
    .skip-link {{
      position: fixed;
      top: .75rem;
      left: .75rem;
      z-index: 10;
      padding: .65rem .9rem;
      background: var(--text);
      color: var(--bg);
      font-weight: 700;
      transform: translateY(-150%);
    }}
    .skip-link:focus {{ transform: none; }}
    .site-header {{ border-bottom: 1px solid rgba(255, 255, 255, .08); }}
    .header-inner, .footer-inner {{
      width: min(70rem, calc(100% - 2.5rem));
      margin: 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 2rem;
    }}
    .header-inner {{ min-height: 4.5rem; }}
    .brand {{
      display: inline-flex;
      align-items: center;
      gap: .65rem;
      color: var(--text);
      font-size: .82rem;
      font-weight: 800;
      letter-spacing: .18em;
      text-decoration: none;
      text-transform: uppercase;
      white-space: nowrap;
    }}
    .brand img {{ width: 1.7rem; height: 1.7rem; }}
    .brand span {{ color: var(--accent); }}
    nav ul {{ display: flex; align-items: center; gap: 1.25rem; margin: 0; padding: 0; list-style: none; }}
    nav a {{ color: var(--muted); font-size: .87rem; font-weight: 600; text-decoration: none; }}
    nav a:hover, nav a[aria-current="page"] {{ color: var(--text); }}
    nav a[aria-current="page"] {{ text-decoration: underline; text-decoration-color: var(--accent); text-decoration-thickness: 2px; }}
    .legal-main {{ width: min(70rem, calc(100% - 2.5rem)); margin: 0 auto; padding: clamp(3.5rem, 8vw, 7rem) 0; }}
    .legal-document {{ max-width: 46rem; }}
    .eyebrow {{
      margin: 0 0 1rem;
      color: var(--accent);
      font-family: "SFMono-Regular", Consolas, monospace;
      font-size: .72rem;
      font-weight: 700;
      letter-spacing: .18em;
      text-transform: uppercase;
    }}
    h1, h2 {{ font-family: Georgia, "Times New Roman", serif; font-weight: 400; }}
    h1 {{ margin: 0; font-size: clamp(2.8rem, 8vw, 5.4rem); letter-spacing: -.045em; line-height: .98; }}
    .updated {{ margin: 1.25rem 0 3.25rem; color: var(--muted); font-size: .9rem; }}
    .legal-copy {{ padding-top: 2rem; border-top: 1px solid var(--line); font-size: clamp(1rem, 2vw, 1.08rem); }}
    .legal-copy h2 {{ margin: 2.5rem 0 .65rem; font-size: clamp(1.45rem, 4vw, 1.85rem); line-height: 1.25; }}
    .legal-copy p {{ margin: 0 0 1rem; }}
    .legal-copy ul {{ margin: .5rem 0 1.2rem; padding-left: 1.35rem; }}
    .legal-copy li {{ margin: .4rem 0; padding-left: .25rem; }}
    code {{ padding: .15rem .35rem; border: 1px solid var(--line); border-radius: 4px; background: var(--surface); color: var(--text); }}
    .contact-card {{ margin-top: 1rem; padding: 1.1rem 1.25rem; border: 1px solid var(--line); border-left: 3px solid var(--signal); background: var(--surface); }}
    .site-footer {{ padding: 2rem 0 2.5rem; border-top: 1px solid rgba(255, 255, 255, .08); color: var(--muted); }}
    .footer-inner {{ align-items: flex-start; }}
    .footer-note {{ margin: 0; font-size: .78rem; letter-spacing: .08em; text-transform: uppercase; }}
    .footer-contact {{ font-size: .85rem; }}
    @media (max-width: 680px) {{
      .header-inner {{ align-items: flex-start; flex-direction: column; gap: .65rem; padding: 1rem 0; }}
      nav {{ width: 100%; overflow-x: auto; padding-bottom: .2rem; }}
      nav ul {{ width: max-content; gap: 1.1rem; }}
      nav a {{ display: inline-block; min-height: 2.25rem; padding: .35rem 0; }}
      .legal-main {{ padding: 3.5rem 0 4.5rem; }}
      .updated {{ margin-bottom: 2.5rem; }}
      .footer-inner {{ flex-direction: column; gap: .75rem; }}
    }}
    @media (prefers-reduced-motion: reduce) {{ html {{ scroll-behavior: auto; }} }}
  </style>
</head>
<body>
  <a class="skip-link" href="#main-content">Skip to content</a>
  <header class="site-header">
    <div class="header-inner">
      <a class="brand" href="/" aria-label="Unchained home"><img src="/favicon.svg" alt="" width="27" height="27">UN<span>CHAIN</span>ED</a>
      <nav aria-label="Primary navigation"><ul>{nav}</ul></nav>
    </div>
  </header>
  <main class="legal-main" id="main-content">
    <article class="legal-document" aria-labelledby="page-title">
      <p class="eyebrow">Policy &amp; trust</p>
      <h1 id="page-title">{escape(title)}</h1>
      <p class="updated">Last updated: <time datetime="2026-07-12">{_LEGAL_LAST_UPDATED}</time></p>
      <div class="legal-copy">{content}</div>
    </article>
  </main>
  <footer class="site-footer">
    <div class="footer-inner">
      <p class="footer-note">Unchained &mdash; browser work from a profile you control</p>
      <a class="footer-contact" href="mailto:{safe_contact}">Contact {safe_contact}</a>
    </div>
  </footer>
</body>
</html>"""


def _js_string_literal(value: str) -> str:
    """Quote a value as a single-quoted JS string literal, including the quotes."""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
        .replace("<", "\\x3c")
    )
    return f"'{escaped}'"


async def handle_install_page(request: web.Request) -> web.Response:
    """Serve the one-click installer onboarding page."""
    core = _core()
    core._track_page_view(request)
    return_params = dict(core._analytics_acquisition_meta(request))
    # Preserve the selected client through sign-in independently of tracking tags.
    return_params.pop("setup", None)
    setup = request.query.get("setup")
    guided_setup = setup in ("trial", "agent")
    if guided_setup:
        return_params["setup"] = setup
    if setup == "agent" and request.query.get("return_to") in (
        "codex-cli", "codex-sdk", "opencode-cli", "setup", "chat-gemini", "chat-claude", "mcp",
    ):
        return_params["return_to"] = request.query["return_to"]
        if return_params["return_to"] == "setup" and request.query.get("provider") in (
            "gemini", "claude-sdk", "codex-sdk", "codex-cli",
        ):
            return_params["provider"] = request.query["provider"]
    install_return_path = "/install"
    if return_params:
        install_return_path = f"/install?{urlencode(return_params)}"
    html = core.INSTALL_ONBOARD_HTML
    if setup == "trial":
        # The same path is used for initial sign-in and an expired download session.
        html = html.replace("/local?next=", "/trial?next=")
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    # Sign-in must come back to /install with the acquisition params intact; the placeholders
    # have to be substituted before the response is built (they used to sit after it).
    # Acquisition values are allowlisted to [A-Za-z0-9._:-] upstream, but the JS one is
    # escaped anyway so a future caller cannot break out of the string literal.
    html = html.replace(
        "__INSTALL_RETURN_PATH_ENCODED__",
        quote(install_return_path, safe=""),
    ).replace(
        "'__INSTALL_RETURN_PATH__'",
        _js_string_literal(install_return_path),
    )
    # The card is offered only when this deployment can actually serve the download: the
    # flag alone would publish a card that 503s on a host whose installers/ has no dmg yet
    # (a fresh CI deploy, for instance). The client still refuses to show it off macOS.
    desktop_beta = bool(
        not guided_setup
        and getattr(core, "_DESKTOP_BETA_ENABLED", False)
        and core._desktop_installer_path() is not None
    )
    html = html.replace("__DESKTOP_BETA__", "true" if desktop_beta else "false")
    # The page differs by deployment flag, so it must not be cached by anything.
    return web.Response(
        text=html, content_type="text/html", headers={"Cache-Control": "no-store"}
    )


async def handle_desktop_page(request: web.Request) -> web.Response:
    """GET /desktop — the public page for the macOS app.

    Public on purpose: the download is the top of the funnel, and the account gate
    belongs in the app's Connect step, not in front of a 135MB file. The page is a 404
    when this deployment does not ship the build, so it never advertises a dead link.
    """
    core = _core()
    if not getattr(core, "_DESKTOP_BETA_ENABLED", False):
        return web.Response(status=404, text="Not found", content_type="text/plain")
    path = core._desktop_installer_path()
    if path is None:
        return web.Response(status=404, text="Not found", content_type="text/plain")
    # Only a served page is a page view; a 404 is not traffic worth counting.
    core._track_page_view(request)
    try:
        size_mb = max(1, round(path.stat().st_size / (1024 * 1024)))
    except OSError:
        size_mb = 0
    version = str(getattr(core, "_DESKTOP_VERSION", "") or "").strip()
    version_line = f" &middot; v{escape(version)}" if version else ""
    html = (
        core.DESKTOP_PAGE_HTML
        .replace("__DESKTOP_SIZE_MB__", str(size_mb) if size_mb else "~135")
        .replace("__DESKTOP_VERSION_LINE__", version_line)
    )
    # The build and the flag can change between deploys; never serve a stale page.
    return web.Response(
        text=html,
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def handle_cli_page(request: web.Request) -> web.Response:
    """Serve the CLI install guide page."""
    core = _core()
    core._track_page_view(request)
    from web_app.templates import CLI_INSTALL_HTML
    return web.Response(
        text=CLI_INSTALL_HTML,
        content_type="text/html",
        charset="utf-8",
        headers={
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "strict-origin-when-cross-origin",
        },
    )


async def handle_mcp_page(request: web.Request) -> web.Response:
    """Serve the MCP install/setup page."""
    core = _core()
    core._track_page_view(request)
    html = core.inject_google_client_id(core.MCP_PAGE_HTML, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_unbrowser_page(request: web.Request) -> web.Response:
    """Serve the public unbrowser landing page."""
    core = _core()
    core._track_page_view(request)
    html = core.inject_google_client_id(UNBROWSER_PAGE_HTML, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_unbrowser_outbound(request: web.Request) -> web.Response:
    """Record fixed unbrowser CTA outcomes before leaving the site."""
    destination, cta_id, destination_id = _UNBROWSER_OUTBOUND_DESTINATIONS[request.path]
    if str(getattr(request, "method", "GET") or "GET").upper() == "GET":
        core = _core()
        meta = core._analytics_acquisition_meta(request)
        meta["destination"] = destination_id
        core._track_event(
            request,
            "unbrowser_outbound_click",
            route=request.path,
            route_intended=request.path,
            route_effective=destination,
            cta_id=cta_id,
            source="server",
            status_code=302,
            meta=meta,
        )
    raise web.HTTPFound(destination)


async def handle_chrome_tax_page(request: web.Request) -> web.Response:
    """Serve the Chrome Tax Calculator — value-first artifact for the breadcrumb trail."""
    core = _core()
    core._track_page_view(request)
    html = core.inject_google_client_id(CHROME_TAX_HTML, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_browser_mcp_alternative_page(request: web.Request) -> web.Response:
    """Serve the source-linked BrowserMCP.io comparison page."""
    core = _core()
    core._track_page_view(request)
    html = core.inject_google_client_id(
        BROWSER_MCP_ALTERNATIVE_HTML,
        core.GOOGLE_CLIENT_ID,
    )
    return web.Response(text=html, content_type="text/html")


async def handle_browserbase_alternative_page(request: web.Request) -> web.Response:
    """Serve the source-linked Browserbase comparison page."""
    core = _core()
    core._track_page_view(request)
    html = core.inject_google_client_id(
        BROWSERBASE_ALTERNATIVE_HTML,
        core.GOOGLE_CLIENT_ID,
    )
    return web.Response(text=html, content_type="text/html")


async def handle_mcp_guide_page(request: web.Request) -> web.Response:
    """Serve markdown-rendered MCP setup + route-plan docs."""
    core = _core()
    core._track_page_view(request)
    return web.Response(text=core._build_mcp_guide_html(), content_type="text/html")


def _build_first_look_preview_html(
    *,
    prompt_limit: int,
    remaining: int,
    task: str = "",
    ref: str = "",
    from_result: str = "",
    contextual: bool = False,
) -> str:
    safe_result_id = _sanitize_first_look_result_id(from_result)
    task_key = task if task in _FIRST_LOOK_TASK_HANDOFFS else ""
    safe_ref = _sanitize_first_look_ref(ref)
    if task_key == "search-result":
        if not safe_result_id or safe_ref != "searchagentsky-result":
            task_key = ""
            safe_result_id = ""
    else:
        safe_result_id = ""
    handoff = _FIRST_LOOK_TASK_HANDOFFS.get(task_key)
    prompt = handoff["prompt"] if handoff else ""
    if handoff and task_key == "search-result":
        prompt = (
            "Open the public SearchAgentSky answer at "
            f"https://searchagentsky.com/r/{safe_result_id}. Review its cited sources, "
            "then verify the three most time-sensitive claims with current public sources. "
            "Return what still holds, what changed, and source links. Do not sign in, "
            "purchase, or submit forms."
        )
    handoff_html = ""
    if handoff:
        handoff_html = (
            f'<div id="task-handoff" class="task-handoff" data-task="{escape(task_key)}" role="note">'
            f'<span class="task-handoff-label">{escape(handoff["label"])}</span>'
            '<span><strong>Prefilled, not run.</strong> Review or edit the example below, '
            'then press Run to start a live shared-browser run.</span></div>'
        )

    check_html = ""
    if contextual and task_key == "search-result":
        handoff_html = ""
        check_html = (
            '<section id="answer-check" aria-labelledby="check-title">'
            '<h2 id="check-title">What changed since this answer?</h2>'
            '<p>Check three claims from '
            f'<a href="https://searchagentsky.com/r/{safe_result_id}" target="_blank" '
            'rel="noopener noreferrer">your SearchAgentSky answer</a> against current sources.</p>'
            '<p id="check-cost"><strong>Prefilled, not run.</strong> Edit below. '
            'One guest run if accepted.</p>'
            '<button type="button" id="verify-answer" data-analytics-cta="first_look_verify_answer" '
            'aria-describedby="check-cost shared-browser-status" disabled>Run this check</button></section>'
        )
    html = FIRST_LOOK_PREVIEW_HTML.replace("__FIRST_LOOK_ANSWER_CHECK_HTML__", check_html)
    html = html.replace("__FIRST_LOOK_GUEST_LIMIT__", str(max(1, int(prompt_limit))))
    html = html.replace("__FIRST_LOOK_GUEST_REMAINING__", str(max(0, int(remaining))))
    html = html.replace("__FIRST_LOOK_TASK_HANDOFF_HTML__", handoff_html)
    html = html.replace("__FIRST_LOOK_TASK_PROMPT_HTML__", escape(prompt))
    html = html.replace(
        "__FIRST_LOOK_REF_JSON__",
        json.dumps(safe_ref).replace("<", r"\u003c"),
    )
    html = html.replace(
        "__FIRST_LOOK_TASK_JSON__",
        json.dumps(task_key).replace("<", r"\u003c"),
    )
    html = html.replace(
        "__FIRST_LOOK_TASK_PROMPT_JSON__",
        json.dumps(prompt).replace("<", r"\u003c"),
    )
    html = html.replace(
        "__FIRST_LOOK_FROM_RESULT_JSON__",
        json.dumps(safe_result_id).replace("<", r"\u003c"),
    )
    return html


async def handle_research_desk_page(request: web.Request) -> web.Response:
    """Serve the hosted launch page for the local Research Desk app."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    return web.Response(
        text=_build_research_desk_html(authenticated=bool(auth_info)),
        content_type="text/html",
    )


async def handle_tab_page(request: web.Request) -> web.Response:
    """Serve the lightweight branded default tab page."""
    del request
    core = _core()
    return web.Response(
        text=core.BRANDED_TAB_HTML,
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def _has_received_hosted_credit(core, auth_info: dict | None) -> bool | None:
    """Return whether this account has ever received hosted inference credit.

    ``None`` means the credit ledger could not be read. Hosted routes fail
    closed in that case instead of presenting a funded account as trial.
    """
    user_id = str((auth_info or {}).get("user_id", "") or "").strip()
    if not user_id:
        return False
    try:
        from credit import CreditLedger

        ledger = await asyncio.to_thread(CreditLedger, db_path=core._auth.db_path)
        account = await asyncio.to_thread(ledger.get_account, user_id)
    except Exception:
        log.exception("[workspace] failed to read hosted credit for user %s", user_id)
        return None
    return bool(account and int(account.get("total_granted_micro_usd", 0) or 0) > 0)


def _render_hosted_chat_page(core, *, workspace: bool) -> str:
    title = "Unchained Workspace" if workspace else "Unchained Trial"
    html = core.TRIAL_CHAT_HTML.replace("__HOSTED_PAGE_TITLE__", title)
    html = html.replace("__HOSTED_WORKSPACE_MODE__", "true" if workspace else "false")
    # The workbench presentation is gated server-side and only ever enabled for
    # the funded workspace page; /trial always renders the shipped task shell.
    workbench_enabled = bool(
        workspace and getattr(core, "WORKBENCH_SHELL_ENABLED", False)
    )
    html = html.replace(
        "__WORKBENCH_SHELL_ENABLED__", "true" if workbench_enabled else "false"
    )
    # The workbench stylesheet is requested only when the presentation is on, so
    # the shipped shells carry neither the asset reference nor the rules.
    html = html.replace(
        _WORKBENCH_ASSET_SLOT,
        _WORKBENCH_ASSET_REFS if workbench_enabled else "",
    )
    return core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)


async def handle_trial_page(request: web.Request) -> web.Response:
    """Serve acquisition/trial chat, redirecting funded users to workspace."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    # A provider callback reloads this page with a cookie. Resume the exact
    # installer before the funded-account redirect. Never redirect to raw next.
    query = getattr(request, "query", {})
    if auth_info and not query.get("auth_error"):
        target = query.get("next", "")
        if target.startswith("/install?"):
            params = parse_qs(target.partition("?")[2])
            if params.get("setup") == ["trial"]:
                campaign = {k: params[k][0] for k in ("ref", "utm_source", "utm_medium", "utm_campaign", "task")
                            if k in params and re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", params[k][0])}
                raise web.HTTPFound("/install?" + urlencode({**campaign, "setup": "trial"}))
    if auth_info and not query.get("auth_error") and not core._is_pending_user(auth_info):
        funded = await _has_received_hosted_credit(core, auth_info)
        if funded is None:
            raise web.HTTPServiceUnavailable(
                text="Hosted access is temporarily unavailable. Please retry shortly."
            )
        if funded:
            core._track_redirect(
                request,
                "/workspace",
                reason="hosted_credit_received",
                auth_info=auth_info,
            )
            raise web.HTTPFound("/workspace")
    return web.Response(
        text=_render_hosted_chat_page(core, workspace=False),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def handle_workspace_page(request: web.Request) -> web.Response:
    """Serve the funded hosted browser workspace outside the trial route."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    if not auth_info:
        core._track_redirect(request, "/trial", reason="workspace_requires_auth")
        raise web.HTTPFound("/trial?next=%2Fworkspace")
    if core._is_pending_user(auth_info):
        core._track_redirect(
            request,
            "/trial",
            reason="pending_user_gate",
            auth_info=auth_info,
        )
        raise web.HTTPFound("/trial")
    funded = await _has_received_hosted_credit(core, auth_info)
    if funded is None:
        raise web.HTTPServiceUnavailable(
            text="Hosted workspace is temporarily unavailable. Please retry shortly."
        )
    if not funded:
        core._track_redirect(
            request,
            "/trial",
            reason="hosted_credit_required",
            auth_info=auth_info,
        )
        raise web.HTTPFound("/trial")
    return web.Response(
        text=_render_hosted_chat_page(core, workspace=True),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def handle_chat_gemini_page(request: web.Request) -> web.Response:
    """Serve the Gemini SDK chat HTML page (per-user provisioned key)."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    if core._is_pending_user(auth_info):
        core._track_redirect(request, "/trial", reason="pending_user_gate", auth_info=auth_info)
        raise web.HTTPFound("/trial")
    html = core.inject_google_client_id(core.CHAT_GEMINI_HTML, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_chat_codex_page(request: web.Request) -> web.Response:
    """Redirect legacy Codex CLI chat route to the shared local page."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    if core._is_pending_user(auth_info):
        core._track_redirect(request, "/trial", reason="pending_user_gate", auth_info=auth_info)
        raise web.HTTPFound("/trial")
    model = request.query.get("model", "").strip().lower()
    target = "/local?provider=codex-cli" if model.startswith("codex-cli:") else "/local?provider=codex-sdk"
    core._track_redirect(request, target, reason="legacy_route_alias")
    raise web.HTTPFound(target)


async def handle_chat_claude_page(request: web.Request) -> web.Response:
    """Serve the Claude SDK chat HTML page (per-user provisioned key)."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    if core._is_pending_user(auth_info):
        core._track_redirect(request, "/trial", reason="pending_user_gate", auth_info=auth_info)
        raise web.HTTPFound("/trial")
    html = core.inject_google_client_id(core.CHAT_CLAUDE_SDK_HTML, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_case_study_zillow(request: web.Request) -> web.Response:
    """Serve the Zillow rental relisting case study page (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.CASE_STUDY_ZILLOW_HTML.replace("__CONTACT_EMAIL__", core.CONTACT_EMAIL)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_use_case_apartment(request: web.Request) -> web.Response:
    """Serve apartment hunting use-case page (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.USE_CASE_APARTMENT_HTML.replace("__CONTACT_EMAIL__", core.CONTACT_EMAIL)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_use_case_flights(request: web.Request) -> web.Response:
    """Serve flight comparison use-case page (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.USE_CASE_FLIGHTS_HTML.replace("__CONTACT_EMAIL__", core.CONTACT_EMAIL)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_use_case_competitor(request: web.Request) -> web.Response:
    """Serve competitor monitoring use-case page (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.USE_CASE_COMPETITOR_HTML.replace("__CONTACT_EMAIL__", core.CONTACT_EMAIL)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_use_case_price_tracking(request: web.Request) -> web.Response:
    """Serve price tracking use-case page (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.USE_CASE_PRICE_TRACKING_HTML.replace("__CONTACT_EMAIL__", core.CONTACT_EMAIL)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_guide_scheduled_browser_tasks(request: web.Request) -> web.Response:
    """Serve the scheduled-browser-task guide (public, no auth)."""
    core = _core()
    core._track_page_view(request)
    html = core.GUIDE_SCHEDULED_BROWSER_TASKS_HTML.replace(
        "__CONTACT_EMAIL__", core.CONTACT_EMAIL
    )
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_published_result(request: web.Request) -> web.Response:
    """Serve a published result page (public, no auth)."""
    import re as _re
    import time as _time
    from html import escape
    from published_results import get_result, _passes_index_gate
    core = _core()
    slug = request.match_info.get("slug", "")
    # Validate slug format
    if not slug or not _re.fullmatch(r"[a-z0-9-]{1,120}", slug):
        raise web.HTTPNotFound()
    result = get_result(slug)
    if not result:
        raise web.HTTPNotFound()
    core._track_page_view(request)
    query = result["query"]
    result_text = result["result_text"]
    # Pages that clear the indexability gate are advertised to crawlers and
    # listed in the sitemap; the rest stay reachable but are excluded so they
    # cannot dilute the pages that can rank.
    robots_directive = (
        "index,follow"
        if _passes_index_gate(query, result_text)
        else "noindex,follow"
    )
    # Escape for HTML meta attributes
    title_text = escape(query[:80])
    desc_html = escape(result_text[:200]).replace("\n", " ")
    # Escape for JSON-LD (must be valid JSON string content + escape </ for script safety)
    title_json = json.dumps(query[:80])[1:-1].replace("</", r"<\/")
    desc_json = json.dumps(result_text[:200].replace("\n", " "))[1:-1].replace("</", r"<\/")
    created = _time.strftime("%Y-%m-%d", _time.gmtime(result["created_at"]))
    # Single-pass substitution to prevent double-replacement if result_html
    # contains placeholder strings like __RESULT_TITLE__
    import re as _re
    _subs = {
        "__RESULT_TITLE__": title_text,
        "__RESULT_TITLE_JSON__": title_json,
        "__RESULT_DESC__": desc_html,
        "__RESULT_DESC_JSON__": desc_json,
        "__RESULT_SLUG__": slug,
        "__RESULT_HTML__": result["result_html"],
        "__RESULT_DATE__": created,
        "__RESULT_VIEWS__": str(result["view_count"]),
        "__RESULT_ROBOTS__": robots_directive,
        "__CONTACT_EMAIL__": core.CONTACT_EMAIL,
    }
    _pattern = _re.compile("|".join(_re.escape(k) for k in _subs))
    html = _pattern.sub(lambda m: _subs[m.group(0)], core.PUBLISHED_RESULT_HTML)
    html = core.inject_google_client_id(html, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_publish_result(request: web.Request) -> web.Response:
    """POST /web/publish-result — publish a session as a shareable page."""
    import re as _re
    from published_results import publish_result
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Authentication required"}, status=401)
    body = await request.json()
    session_id = body.get("session_id", "")
    if not session_id:
        return web.json_response({"error": "session_id required"}, status=400)
    # Validate session_id format to prevent path traversal
    if not _re.fullmatch(r"[a-zA-Z0-9_.-]{8,80}", session_id):
        return web.json_response({"error": "Invalid session_id"}, status=400)
    agent_id = str(auth_info.get("agent_id", "") or "")
    scoped_session_id = core._resolve_trial_session_id(agent_id, session_id)
    if not agent_id or scoped_session_id != session_id:
        return web.json_response({"error": "Session not found"}, status=404)
    # Load session data
    session_path = core._trial_session_path(scoped_session_id)
    try:
        with open(session_path) as f:
            session_data = json.load(f)
    except FileNotFoundError:
        return web.json_response({"error": "Session not found"}, status=404)
    user_id = auth_info.get("email", auth_info.get("key_hash", ""))
    # Offload to thread — publish_result does sync SQLite + sync HTTP (PII guard)
    import asyncio
    slug = await asyncio.to_thread(
        publish_result, session_data, user_id=user_id, session_id=session_id
    )
    if not slug:
        return web.json_response(
            {"error": "No publishable content in session"}, status=400
        )
    return web.json_response({
        "slug": slug,
        "url": f"https://unchainedsky.com/r/{slug}",
        "status": "pending",
    })


async def handle_pending_results(request: web.Request) -> web.Response:
    """GET /web/publish/pending — list results awaiting approval."""
    from published_results import list_pending
    from web_app.handlers.auth_admin import is_admin
    if not is_admin(request):
        return web.json_response({"error": "Admin access required"}, status=403)
    results = list_pending(limit=100)
    return web.json_response({"pending": results})


async def handle_approve_result(request: web.Request) -> web.Response:
    """POST /web/publish/approve — approve one or more pending results."""
    import asyncio

    from published_results import approve_result, bulk_approve
    from web_app.handlers.auth_admin import is_admin
    if not is_admin(request):
        return web.json_response({"error": "Admin access required"}, status=403)
    body = await request.json()
    slugs = body.get("slugs", [])
    slug = body.get("slug", "")
    if slug:
        ok = approve_result(slug)
        # Approval is the moment a /r/ page becomes publicly reachable, so it
        # is the right point to push the URL at Bing rather than waiting for
        # a crawl.
        if ok:
            _schedule_indexnow_push([slug])
        return web.json_response({"approved": ok, "slug": slug})
    if slugs:
        count = bulk_approve(slugs)
        if count:
            _schedule_indexnow_push(list(slugs))
        return web.json_response({"approved_count": count, "slugs": slugs})
    return web.json_response({"error": "slug or slugs required"}, status=400)


# In-flight IndexNow pushes. Held so the event loop does not garbage-collect
# the task before it runs; discarded as each one completes. Capped because a
# long approval burst should not grow this without bound.
_indexnow_tasks: set[asyncio.Task] = set()
_MAX_INFLIGHT_INDEXNOW_TASKS = 64


def _schedule_indexnow_push(slugs: list[str]) -> None:
    """Queue an IndexNow push without delaying the approval response.

    Approval is a database write the operator is waiting on; a slow search
    endpoint must never show up as a slow approval. The push is best-effort,
    so a dropped one costs a crawl cycle, not correctness.
    """
    if len(_indexnow_tasks) >= _MAX_INFLIGHT_INDEXNOW_TASKS:
        log.warning(
            "IndexNow: %d pushes already in flight; skipping %d slug(s)",
            len(_indexnow_tasks),
            len(slugs),
        )
        return
    task = asyncio.create_task(asyncio.to_thread(_submit_approved_slugs, slugs))
    _indexnow_tasks.add(task)
    task.add_done_callback(_discard_indexnow_task)


def _discard_indexnow_task(task: asyncio.Task) -> None:
    """Drop a finished push task and surface a failure instead of leaking it."""
    _indexnow_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        log.warning("IndexNow push task failed: %s", error)


def _submit_approved_slugs(slugs: list[str]) -> None:
    """Best-effort IndexNow push for newly approved, indexable results.

    Only pages that clear the indexability gate are announced: submitting a
    URL we simultaneously mark ``noindex`` would spend crawl budget asking
    Bing to fetch a page we do not want indexed.
    """
    try:
        import indexnow
        from published_results import _passes_index_gate, get_index_metadata

        urls = []
        for slug in slugs:
            result = get_index_metadata(slug) or {}
            if not _passes_index_gate(
                str(result.get("query", "")), str(result.get("result_text", ""))
            ):
                continue
            urls.append(indexnow.text_resource_path_to_url(f"r/{slug}"))
        if urls:
            indexnow.submit_urls(urls)
    except Exception:
        log.exception("IndexNow push failed for %d slug(s)", len(slugs))


async def handle_reject_result(request: web.Request) -> web.Response:
    """POST /web/publish/reject — reject one or more pending results."""
    from published_results import reject_result, bulk_reject
    from web_app.handlers.auth_admin import is_admin
    if not is_admin(request):
        return web.json_response({"error": "Admin access required"}, status=403)
    body = await request.json()
    reason = body.get("reason", "")
    slugs = body.get("slugs", [])
    slug = body.get("slug", "")
    if slug:
        ok = reject_result(slug, reason)
        return web.json_response({"rejected": ok, "slug": slug})
    if slugs:
        count = bulk_reject(slugs, reason)
        return web.json_response({"rejected_count": count, "slugs": slugs})
    return web.json_response({"error": "slug or slugs required"}, status=400)


async def handle_privacy_page(request: web.Request) -> web.Response:
    """Serve public privacy policy page (required for OAuth provider submissions)."""
    core = _core()
    core._track_page_view(request)
    safe_contact = escape(core.CONTACT_EMAIL, quote=True)
    content = f"""
    <p>Unchained provides browser automation, chat, provider-key provisioning, and scheduled-task tooling. This policy describes the information the service processes and stores when you use those features.</p>
    <h2>Information We Collect and Store</h2>
    <ul>
      <li><strong>Account and sign-in data.</strong> When you authorize Google, Facebook, or GitHub sign-in, we receive information such as your email address, name, and profile image. GitHub sign-in requests <code>read:user</code> and <code>user:email</code>. The GitHub access token is used during the sign-in callback to retrieve that profile and email information; it is not written to the Unchained account database.</li>
      <li><strong>Authentication and usage records.</strong> We store Unchained account and API-key records, sign-in times, account status, rate-limit counters, and trial model usage, token, and spend counters.</li>
      <li><strong>Provider API credentials.</strong> If you provision or save a credential for a supported AI provider, we store the credential so the selected provider-backed agent can run. The credential value is encrypted before it is written to the database using a deployment secret and a random per-record salt.</li>
      <li><strong>Conversations and browser-task context.</strong> Prompts, assistant responses, tool calls and results, and model/session metadata may be written to session files for history and continuity. Active hosted workspace sessions are stored on the service's persistent data volume while they are active. When a hosted workspace chat is archived, its archive is transferred to the user's connected local agent and saved on that machine; starting a new hosted chat waits for the local save acknowledgement. Local CLI chat slots and archives are also stored on the machine running your local agent. Other provider-agent histories may be container-local unless a feature explicitly stores them on a persistent volume.</li>
      <li><strong>Scheduled tasks.</strong> We store scheduler job prompts, timing, selected model/session and profile settings, run state, errors, and run outputs. Scheduler definitions and history are stored on the service's persistent data volume.</li>
      <li><strong>Optional public results.</strong> If you submit a conversation through the public-result feature, we create a separate persisted record containing the first prompt, rendered visible conversation/result, final result text, message count, creation time, account identifier, source session ID, slug and query hash, approval status, and view count.</li>
      <li><strong>Operational and analytics data.</strong> We record service events, routes, pseudonymous request fingerprints, user/account identifiers where available, errors, and logs used for reliability, abuse prevention, support, and product improvement.</li>
    </ul>
    <h2>How We Use Information</h2>
    <ul>
      <li>Authenticate users, issue Unchained credentials, and secure accounts.</li>
      <li>Run requested browser and chat tasks, restore conversation history, and execute scheduled prompts.</li>
      <li>Use a saved provider credential only to operate the provider-backed features you select.</li>
      <li>Apply quotas, account limits, and trial budgets; diagnose errors; prevent abuse; and improve service reliability.</li>
    </ul>
    <h2>Data Sharing</h2>
    <p>We do not sell personal data. To perform a requested task, Unchained may send the relevant prompt, conversation context, browser-derived page context, and tool results to the AI model provider used for that task. Sign-in information is exchanged with the OAuth provider you choose. Hosting, email-delivery, and other infrastructure providers process data needed to operate those services. Those third parties handle data under their own terms and privacy policies.</p>
    <p>Before a public-result submission is stored, Unchained sends its first prompt and combined assistant output (limited to 8,000 characters of assistant output) to a configured model through OpenRouter for PII classification. A classification error or missing OpenRouter configuration blocks publication, but automated classification does not guarantee that approved content contains no personal or sensitive information.</p>
    <h2>Public Results</h2>
    <p>Public-result publication is optional. A submission that passes quality, blacklist, and PII checks is stored with <code>pending</code> status and is not served on the public result route until approved. Once approved, it is available without authentication at <code>/r/&lt;slug&gt;</code>, includes search and social metadata, and is added to the public sitemap. Search engines, AI systems or training datasets, social-preview networks, and other third parties may index, cache, copy, or redistribute it. Publish only content you intend to make public.</p>
    <h2>Storage and Security</h2>
    <p>Saved provider credential values are encrypted at rest in the application database. That statement applies specifically to provider credentials; conversation and scheduler records are stored as service data files. No storage or transmission method can be guaranteed completely secure.</p>
    <h2>Data Retention</h2>
    <ul>
      <li>Account, authentication, provider-credential, scheduler, and pending or approved public-result records do not currently have a general time-based expiration. They remain until removed through a feature-specific action or a verified deletion request, except where retention is required for security or legal reasons.</li>
      <li>Revoking a saved provider credential marks it inactive but does not erase its encrypted database record.</li>
      <li>Active hosted workspace sessions are stored on the persistent data volume; archiving transfers the conversation to the user's local agent before the active server session is retired. Local archive retention is controlled by the user on that machine. Other hosted provider-agent histories may be size-bounded but container-local, have no guaranteed retention period, and may disappear on container recreation unless separately persisted.</li>
      <li>Scheduler run history is capped at the 50 most recent records per job. Deleting a scheduler job removes its job definition but does not by itself delete existing state or run-history files.</li>
      <li>Rejecting a pending public result deletes its database row. Approved public results persist separately from their source account and conversation; deleting the source account or session does not automatically remove a pending or approved result.</li>
      <li>Analytics events and analytics sessions are subject to a 90-day cleanup window. Operational logs are size-rotated separately.</li>
    </ul>
    <h2>Deletion and Your Choices</h2>
    <p>There is no one-click full-account deletion endpoint. You can submit a verified deletion request via <a href="/data-deletion">/data-deletion</a>. The request can cover your hosted account and authentication records, encrypted provider-credential records (including inactive records), hosted conversation files that still exist, scheduler definitions/state/run history, account-linked analytics records, and pending or approved public-result records. Include each public-result slug when available.</p>
    <p>A server-side deletion request cannot remove local CLI chats or hosted workspace archives stored on your machine, browser history or downloads in your Chrome profile, or copies already processed, indexed, cached, or redistributed by an OAuth, model, search, AI, social-preview, or other third-party provider. You must remove local data locally and contact third parties about data they control.</p>
    <h2>Contact</h2>
    <p class="contact-card">Questions about this policy: <a href="mailto:{safe_contact}">{safe_contact}</a></p>"""
    html = _build_legal_page(
        title="Privacy Policy",
        description="How Unchained collects, uses, and protects information.",
        canonical_path="/privacy",
        current_path="/privacy",
        content=content,
        contact_email=core.CONTACT_EMAIL,
    )
    return web.Response(text=html, content_type="text/html")


async def handle_data_deletion_page(request: web.Request) -> web.Response:
    """Serve public user-data deletion instructions page for OAuth compliance."""
    core = _core()
    core._track_page_view(request)
    safe_contact = escape(core.CONTACT_EMAIL, quote=True)
    content = f"""
    <p>Unchained does not currently provide a one-click full-account deletion endpoint. To request deletion of hosted account data, send a request from your account email to:</p>
    <p class="contact-card"><a href="mailto:{safe_contact}">{safe_contact}</a></p>
    <h2>What to Include</h2>
    <ul>
      <li>Your account email address.</li>
      <li>Subject line: <code>Data Deletion Request</code>.</li>
      <li>Whether the request covers the full hosted account or only specific records.</li>
      <li>For a full hosted-account request, specify account/authentication records, encrypted provider-credential records (including inactive records), active hosted conversation files that still exist, scheduler definitions/state/run history, account-linked analytics records, and pending or approved public-result records.</li>
      <li>List each public-result slug if available. Public-result rows are stored separately, so deleting an account or source conversation does not automatically delete them.</li>
    </ul>
    <h2>Deletion Coverage</h2>
    <ul>
      <li>Requests are handled manually. We verify account ownership and confirm the records covered by the request before removing eligible account-linked data from active service storage.</li>
      <li>Revoking a provider credential only marks it inactive; include provider-credential records in the request if you want the encrypted database record removed.</li>
      <li>Deleting a scheduler job does not remove its prior state or run history; include scheduler state and run history in the request if you want those files removed.</li>
      <li>Archiving a hosted workspace conversation transfers its archive to the user's local agent; server-side deletion does not remove that device-local archive.</li>
      <li>Rejecting a pending public result deletes its stored row. Approved public results have no self-service deletion control and must be named in a manual deletion request.</li>
      <li>Records that must be retained for security or legal reasons are outside the scope of removal from active service storage.</li>
    </ul>
    <h2>What a Server-Side Request Does Not Delete</h2>
    <p>A server-side request cannot delete local CLI chat slots or hosted workspace archives stored on your machine, browser history or downloads in your Chrome profile, or public-result copies already indexed, cached, copied, or redistributed by search engines, AI systems or training datasets, social-preview networks, Google, Facebook, GitHub, an AI model provider, or another third party. Remove local data on the relevant device and contact third parties about data they control.</p>
    <p>For policy details, see <a href="/privacy">/privacy</a>.</p>"""
    html = _build_legal_page(
        title="User Data Deletion",
        description="How to request deletion of your Unchained account and related personal data.",
        canonical_path="/data-deletion",
        current_path="/data-deletion",
        content=content,
        contact_email=core.CONTACT_EMAIL,
    )
    return web.Response(text=html, content_type="text/html")


async def handle_first_look_page(request: web.Request) -> web.Response:
    """Serve the first-look page (now uses the preview template)."""
    core = _core()
    ref = _sanitize_first_look_ref(request.query.get("ref", ""))
    from_result = _sanitize_first_look_result_id(request.query.get("from_result", ""))
    requested_task = request.query.get("task", "")
    task = requested_task if requested_task in _FIRST_LOOK_TASK_HANDOFFS else ""
    if task == "search-result":
        if not from_result or ref != "searchagentsky-result":
            task = ""
            from_result = ""
    else:
        from_result = ""
    meta = {}
    if ref:
        meta["ref"] = ref
    if task:
        meta["task"] = task
    if from_result:
        meta["from_result"] = from_result
    contextual = task == 'search-result' and os.environ.get('UNCHAINED_SEARCH_HANDOFF') == '1'
    if contextual:
        meta['handoff'] = 'verify_v1'
    page_id = discovery.new_page_id()
    core._track_page_view(request, meta=meta or None, page_view_id=page_id)
    _, guest_id, quota_count = core._first_look_guest_auth(request)
    html = core.inject_google_client_id(
        _build_first_look_preview_html(
            prompt_limit=core._FIRST_LOOK_GUEST_PROMPT_LIMIT,
            remaining=max(0, core._FIRST_LOOK_GUEST_PROMPT_LIMIT - quota_count),
            task=task,
            ref=ref,
            from_result=from_result,
            contextual=contextual,
        ),
        core.GOOGLE_CLIENT_ID,
    )
    resp = web.Response(text=discovery.bind_page(html, page_id), content_type="text/html",
                        headers={"Cache-Control": "private, no-store"})
    core._attach_first_look_guest_cookies(resp, request, guest_id, quota_count=quota_count)
    return resp


async def handle_first_look_preview_page(request: web.Request) -> web.Response:
    """Serve the guest-safe preview route for first-look review."""
    core = _core()
    ref = _sanitize_first_look_ref(request.query.get("ref", ""))
    from_result = _sanitize_first_look_result_id(request.query.get("from_result", ""))
    requested_task = request.query.get("task", "")
    task = requested_task if requested_task in _FIRST_LOOK_TASK_HANDOFFS else ""
    if task == "search-result":
        if not from_result or ref != "searchagentsky-result":
            task = ""
            from_result = ""
    else:
        from_result = ""
    meta = {"route": "first-look-preview"}
    if ref:
        meta["ref"] = ref
    if task:
        meta["task"] = task
    if from_result:
        meta["from_result"] = from_result
    core._track_page_view(request, meta=meta)
    _, guest_id, quota_count = core._first_look_guest_auth(request)
    html = core.inject_google_client_id(
        _build_first_look_preview_html(
            prompt_limit=core._FIRST_LOOK_GUEST_PROMPT_LIMIT,
            remaining=max(0, core._FIRST_LOOK_GUEST_PROMPT_LIMIT - quota_count),
            task=task,
            ref=ref,
            from_result=from_result,
        ),
        core.GOOGLE_CLIENT_ID,
    )
    resp = web.Response(text=html, content_type="text/html")
    core._attach_first_look_guest_cookies(resp, request, guest_id, quota_count=quota_count)
    return resp


async def handle_demo_page(request: web.Request) -> web.Response:
    """Redirect /demo to /first-look for backward compatibility."""
    core = _core()
    ref = _sanitize_first_look_ref(request.query.get("ref", ""))
    from_result = _sanitize_first_look_result_id(request.query.get("from_result", ""))
    requested_task = request.query.get("task", "")
    task = requested_task if requested_task in _FIRST_LOOK_TASK_HANDOFFS else ""
    if task == "search-result":
        if not from_result or ref != "searchagentsky-result":
            task = ""
            from_result = ""
    else:
        from_result = ""
    params = {}
    if ref:
        params["ref"] = ref
    if task:
        params["task"] = task
    if from_result:
        params["from_result"] = from_result
    location = "/first-look"
    if params:
        location += "?" + urlencode(params)
    core._track_redirect(request, location, reason="legacy_route_alias")
    raise web.HTTPFound(location)


async def handle_local_page(request: web.Request) -> web.Response:
    """Serve the local agent chat HTML page (Claude, Codex, and OpenCode CLI)."""
    core = _core()
    core._track_page_view(request)
    auth_info = core._authenticate(request)
    if core._is_pending_user(auth_info):
        core._track_redirect(request, "/trial", reason="pending_user_gate", auth_info=auth_info)
        raise web.HTTPFound("/trial")
    provider = request.query.get("provider", "").strip().lower()
    html_source = core.CHAT_CODEX_HTML if provider in {"codex-cli", "codex-sdk"} else core.CLAUDE_CHAT_HTML
    html = core.inject_google_client_id(html_source, core.GOOGLE_CLIENT_ID)
    return web.Response(text=html, content_type="text/html")


async def handle_claude_page(request: web.Request) -> web.Response:
    """Redirect /app to /local for backward compatibility."""
    core = _core()
    core._track_page_view(request)
    core._track_redirect(request, "/local", reason="legacy_route_alias")
    raise web.HTTPFound("/local")


async def handle_chat_redirect(request: web.Request) -> web.Response:
    """Redirect /chat to /local for backward compatibility."""
    core = _core()
    core._track_redirect(request, "/local", reason="legacy_route_alias")
    raise web.HTTPFound("/local")
