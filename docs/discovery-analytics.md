# Discovery and first-task measurement

## Signup and installation

Admins can request `GET /admin/analytics/funnel?funnel=onboarding&days=28`
(1–90 days). The report splits first observed registrations in range at
2026-12-27 00:00 UTC, a calendar boundary for the setup changes. It does
not identify the exact build that a visitor saw. Compare `closed` accounts
with seven full days of follow-up. `open` accounts still have time to
activate. An empty group provides no evidence of a change in conversion.

Each outcome counts an account once in the seven days starting at signup.
Outcomes overlap and can occur in different orders. `installer_page` is a
signed-in `/install` view. A token can be issued without running a command,
and a download request does not prove the file opened. Claim approval and
bootstrap are separate server events. `browser_seen_online` means an
authenticated status check saw a personal browser on the account, possibly
on another computer. `task_completed` requires a matching accepted run,
tool result and output for the same account. Bridge and task telemetry began
in December; absent historical signals are inconclusive. Anonymous desktop
downloads cannot be linked to a later account. Bot filtering applies at
signup only, because a legitimate installer may use a command-line client.
Automated requests on signed-in accounts can still raise page and download
counts. Check those against bootstrap and browser connection counts before
interpreting an increase as adoption. Use signups as the denominator.

Google button clicks are observed client events only. Cross-origin sign-in
UI can prevent observation. Use `auth_google_attempt` for credential submissions.

## Discovery

`GET /admin/analytics/funnel?funnel=discovery&days=28` returns aggregate counts
to authenticated admins. The range is 1–90 days. Start with both flags off;
the measurements are independent of the experiments. There is no backfill of
browser engagement from historic requests. The report and its retry index use
only records marked by the new writer; historical IDs are neither trusted nor
required to be unique.

## What to compare

- `UNCHAINED_SEARCH_HANDOFF=1` changes only a validated `searchagentsky-result`
  handoff with `task=search-result` and a valid `from_result`. It links back to
  the answer and offers an editable check. Opening the page never submits it.
  Compare `sky_verify` with the earlier `sky_prefill` baseline. This is **not**
  randomized. `sky_tag_only` lacks valid context; a tag is not proof of origin.
- `UNCHAINED_LANDING_EXPERIMENT=1` gives the default homepage a 50/50 choice of
  `demo_first_v1` or `workspace_first_v1`. Only the primary hero action changes.
  A session cookie stores the arm, not an identifier. UI previews do not enroll.
  A new browser session may be assigned again. Setting either flag to `0`
  restores the original experience.

Check `requests`, `unmatched_requests`, `client_loads`, `mixed_arm_sessions`,
and `window_still_open` before interpreting outcomes. Compare
`closed_first_task_completed / closed_sessions` and
`closed_connected_after_offline / closed_sessions` across arms. Also inspect
`closed_visible_first_task_completed / closed_visible` and the share initially
offline that connected. A quick successful click may precede the visibility
threshold; do not select a winner using clicks or only exposed sessions.
Small samples or uneven telemetry coverage are inconclusive.

The homepage comparison includes signed-in traffic (`signed_in_at_entry`).
It measures first observed tasks after entry, not first-ever use by new users.
The browser session cookie assigns the arm; tabs from one browser are not
independent experimental units. Signup and task counters are tab-level signals:
someone switching accounts can contribute both without converting one account.
Completion CTA clicks are linked to the page, not to a specific viewed run.

## Counting rules

- The server issues one opaque ID per homepage or First Look response. A
  matching browser load attaches the existing tab session. Missing telemetry
  stays unmatched; no IP, fingerprint, or nearest-time joins. `coverage`
  counts distinct server demo starts and those without a matching load.
- For GitHub and Facebook signups, the existing tab ID travels through a
  30-second start-path cookie, then a short-lived HttpOnly OAuth cookie
  cleared on callback. It is not part of the provider URL or an auth decision.
- Count a tab once per cohort, using the 30 minutes after its first matched
  request in range. Cohorts overlap; do not sum them. `closed_` excludes
  unfinished windows. `revisited_in_tab` means another matched request at
  least 30 minutes later, **not** a returning person. Registration is an
  outcome and never retroactively removes a tab. Absent counters are zero.
  `visible_*`, `closed_*`, and `closed_visible_*` are prefixed subset views
  of the unprefixed steps, not additional funnel steps.
- `visible` requires three continuous foreground seconds. `cta_seen` requires
  at least half a primary control in the viewport for one foreground second.
  `interaction` requires a trusted pointer, keyboard or click event. These
  are signals, not proof of human attention. `ready` and `unavailable` can
  both occur during recovery. `result_visible` requires a second of on-screen
  nonempty output and a matching server-accepted, completed run on that page.
- `online_at_first_check` is not a new connection. `connected_after_offline`
  requires a verified personal bridge observed offline then online for the
  same authenticated account. A missing status is `bridge_unknown`.
  `first_task_completed` requires the **first observed** eligible dispatched
  turn to finish with a tool result and nonempty output. A later success
  counts in `workspace_task_completed`, not as a successful first attempt.
  Neither status proves the answer was correct. Guest, headless and scheduler
  turns do not count as personal workspace tasks.
- Use `?uc_traffic=synthetic` or `?uc_traffic=internal` for testing. The
  report separates marked requests, recognized admin visits, declared bots
  and WebDriver. Undeclared automation, blocked scripts, lost telemetry,
  new tabs and cross-device journeys limit coverage. The report does not
  return IDs, prompts, answer text or URLs.
