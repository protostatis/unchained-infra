"""Chat status/history/slot handlers extracted from web.py."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from urllib.parse import urlsplit

import httpx
from aiohttp import WSMsgType, web

from chat_event_transport import MAX_LOCAL_ARCHIVE_TRANSFER_BYTES
from challenge_detection import detect_challenge
from conversation_transcript import (
    SESSION_SCHEMA_VERSION,
    validate_visible_transcript,
    visible_transcript_from_payload,
)
from domain_policy import execution_policy_for_url
from rate_limit import SlidingWindowRateLimiter

from hosted_conversations import (
    ArchivePreservationError,
    ArchiveRestoreConflictError,
    HostedConversationRepo,
)
from web_app import discovery
from web_app.core import get_core as _core
from web_state import (
    begin_hosted_session_transition,
    clear_profile_tab_monitor_handoff,
    finish_hosted_session_transition,
    hosted_session_phase,
    profile_session_guard,
    profile_tab_handoff_blocks_observed_tab,
    profile_tab_monitor_observed_tabs,
    select_profile_slot_active_tab,
)

log = logging.getLogger(__name__)

_HOSTED_REPO: HostedConversationRepo | None = None
_HOSTED_REPO_DATA_DIR = os.environ.get(
    "UNCHAINED_HOSTED_DATA_DIR",
    os.path.join(
        os.environ.get("UNCHAINED_DATA_DIR", "/data"),
        "hosted-conversations",
    ),
)
_HOSTED_SESSIONS_DIR = os.environ.get(
    "UNCHAINED_SESSIONS_DIR",
    os.path.join(
        os.environ.get("UNCHAINED_DATA_DIR",
                       os.path.expanduser("~/.unchained")),
        "sessions",
    ) if os.environ.get("UNCHAINED_DATA_DIR") else "/data/sessions",
)


def _hosted_repo() -> HostedConversationRepo:
    global _HOSTED_REPO
    if _HOSTED_REPO is None:
        _HOSTED_REPO = HostedConversationRepo(
            data_dir=_HOSTED_REPO_DATA_DIR,
            sessions_dir=_HOSTED_SESSIONS_DIR,
        )
    return _HOSTED_REPO


_TRIAL_NEW_CHAT_REQUEST_RE = re.compile(r"^[A-Za-z0-9_-]{16,80}$")
_TRIAL_NEW_CHAT_TOKEN_RE = re.compile(
    r"^(?P<issued_at>[0-9]{1,12})\.(?P<expires_at>[0-9]{1,12})\.(?P<signature>[a-f0-9]{64})$"
)
_TRIAL_NEW_CHAT_COMMIT_TTL = 24 * 60 * 60
_TRIAL_NEW_CHAT_STATUS_TTL = _TRIAL_NEW_CHAT_COMMIT_TTL
_TRIAL_NEW_CHAT_STATUS_MAX_RECORDS = 4096
_TRIAL_NEW_CHAT_STATUS_CLEANUP_INTERVAL = 15 * 60
_TRIAL_NEW_CHAT_STATUS_DIR = os.environ.get(
    "UNCHAINED_NEW_CHAT_STATUS_DIR", "/data/sessions/new-chat-transitions"
)
_TRIAL_NEW_CHAT_STATUS_CLEANUP_TASK_KEY = web.AppKey(
    "trial_new_chat_status_cleanup_task", asyncio.Task
)
_TRIAL_NEW_CHAT_MAX_RECORDS = 2048
_TRIAL_NEW_CHAT_MAX_RECORDS_PER_AGENT = 64
_TRIAL_NEW_CHAT_MAX_PENDING_PER_AGENT = 4
_trial_new_chat_requests: dict[tuple[str, str], dict] = {}
_trial_new_chat_sources: dict[tuple[str, str], dict] = {}
_trial_new_chat_status_lock = threading.RLock()
_GUEST_NEW_CHAT_REPLAY_TTL = 15 * 60
_GUEST_NEW_CHAT_MAX_RECORDS = 1024
_GUEST_NEW_CHAT_MAX_RECORDS_PER_AGENT = 16
_guest_new_chat_requests: dict[tuple[str, str], dict] = {}
_guest_new_chat_sources: dict[tuple[str, str], dict] = {}
_guest_new_chat_lock = threading.RLock()


def _trial_new_chat_session_id(agent_id: str, request_id: str) -> str:
    """Derive the replay-stable ID; the signed commit binds it to source and lane."""
    digest = hashlib.sha256(f"{agent_id}\0{request_id}".encode()).hexdigest()[:24]
    return f"s-{agent_id}-{digest}"


def _guest_new_chat_session_id(
    agent_id: str, request_id: str, previous_session_id: str
) -> str:
    """Derive a replay-stable guest destination without cross-source collisions."""
    digest = hashlib.sha256(
        f"guest\0{agent_id}\0{request_id}\0{previous_session_id}".encode()
    ).hexdigest()[:24]
    return f"s-{agent_id}-{digest}"


def _is_trial_transition_session(agent_id: str, session_id: str) -> bool:
    prefix = f"s-{agent_id}-"
    return (
        bool(agent_id)
        and session_id.startswith(prefix)
        and len(session_id) > len(prefix)
        and re.fullmatch(r"[A-Za-z0-9._:-]{1,200}", session_id) is not None
    )


def _trial_new_chat_commit_token(core, record: dict) -> str:
    payload = "\0".join(
        (
            record["agent_id"],
            record["commit_request_id"],
            record["previous_session_id"],
            record["session_id"],
            str(record["slot"]),
            str(record["issued_at"]),
            str(record["expires_at"]),
        )
    )
    signature = hmac.new(
        str(core.JWT_SECRET).encode(), payload.encode(), hashlib.sha256
    ).hexdigest()
    return f'{record["issued_at"]}.{record["expires_at"]}.{signature}'


def _trial_new_chat_token_times(commit_token: str) -> tuple[int, int] | None:
    match = _TRIAL_NEW_CHAT_TOKEN_RE.fullmatch(commit_token)
    if not match:
        return None
    issued_at = int(match.group("issued_at"))
    expires_at = int(match.group("expires_at"))
    if expires_at != issued_at + _TRIAL_NEW_CHAT_COMMIT_TTL:
        return None
    return issued_at, expires_at


def _trial_new_chat_status_path(commit_token: str) -> str:
    digest = hashlib.sha256(commit_token.encode()).hexdigest()
    return os.path.join(_TRIAL_NEW_CHAT_STATUS_DIR, f"{digest}.json")


def _prune_trial_new_chat_statuses(now: float) -> tuple[int, dict[str, int]]:
    """Remove only statuses past recovery retention and report durable usage."""
    with _trial_new_chat_status_lock:
        try:
            entries = list(os.scandir(_TRIAL_NEW_CHAT_STATUS_DIR))
        except FileNotFoundError:
            return 0, {}
        retained_count = 0
        active_by_agent: dict[str, int] = {}
        for entry in entries:
            try:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                with open(entry.path) as f:
                    status = json.load(f)
                if not isinstance(status, dict):
                    raise ValueError("status is not an object")
                retain_until = float(status["retain_until"])
                if not math.isfinite(retain_until):
                    raise ValueError("invalid retain_until")
            except FileNotFoundError:
                continue
            except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
                # Unknown evidence is never safe to evict automatically. It also
                # consumes global capacity until an operator repairs/removes it.
                retained_count += 1
                continue
            if now > retain_until:
                try:
                    os.remove(entry.path)
                except FileNotFoundError:
                    pass
                continue
            retained_count += 1
            if status.get("status") not in {"pending", "committing"}:
                continue
            try:
                expires_at = float(status["expires_at"])
            except (KeyError, TypeError, ValueError):
                continue
            agent_id = status.get("agent_id")
            if isinstance(agent_id, str) and agent_id and now <= expires_at:
                active_by_agent[agent_id] = active_by_agent.get(agent_id, 0) + 1
        return retained_count, active_by_agent


def _write_trial_new_chat_status(record: dict, status: str, now: float) -> dict:
    with _trial_new_chat_status_lock:
        try:
            existing = _read_trial_new_chat_status(record)
        except (OSError, ValueError):
            existing = None
        if (
            existing is not None
            and existing.get("status") == "acknowledged"
            and status != "acknowledged"
        ):
            # A committed transition is final: the slot already points at the new
            # session and the old one is retired. A late duplicate ACK, or a
            # stale release racing it, must not rewrite that as rolled_back and
            # make the durable state contradict the committed chat.
            log.warning(
                "[chat] refusing to rewrite acknowledged new-chat transition %s as %s",
                existing.get("commit_request_id") or "?",
                status,
            )
            return existing
        os.makedirs(_TRIAL_NEW_CHAT_STATUS_DIR, exist_ok=True)

        payload = {
            "agent_id": record["agent_id"],
            "commit_request_id": record["commit_request_id"],
            "previous_session_id": record["previous_session_id"],
            "session_id": record["session_id"],
            "slot": record["slot"],
            "issued_at": record["issued_at"],
            "expires_at": record["expires_at"],
            "status": status,
            "updated_at": now,
            "retain_until": record["expires_at"] + _TRIAL_NEW_CHAT_STATUS_TTL,
        }
        path = _trial_new_chat_status_path(record["commit_token"])
        temp_path = f"{path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temp_path, "w") as f:
                json.dump(payload, f, separators=(",", ":"), sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, path)
        finally:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
        return payload


def _read_trial_new_chat_status(record: dict) -> dict | None:
    with _trial_new_chat_status_lock:
        try:
            with open(_trial_new_chat_status_path(record["commit_token"])) as f:
                status = json.load(f)
        except FileNotFoundError:
            return None
        except json.JSONDecodeError as exc:
            raise ValueError("invalid new-chat transition status") from exc
    if not isinstance(status, dict):
        raise ValueError("invalid new-chat transition status")
    for key in (
        "agent_id",
        "commit_request_id",
        "previous_session_id",
        "session_id",
        "slot",
        "issued_at",
        "expires_at",
    ):
        if status.get(key) != record[key]:
            raise ValueError("new-chat transition status does not match token")
    if status.get("status") not in {
        "pending",
        "committing",
        "acknowledged",
        "rolled_back",
    }:
        raise ValueError("invalid new-chat transition state")
    return status


async def trial_new_chat_status_cleanup_loop() -> None:
    while True:
        try:
            _prune_trial_new_chat_statuses(time.time())
        except Exception:
            log.exception("[chat] failed to prune new-chat transition statuses")
        await asyncio.sleep(_TRIAL_NEW_CHAT_STATUS_CLEANUP_INTERVAL)


async def trial_new_chat_status_cleanup_context(app: web.Application):
    task = asyncio.create_task(
        trial_new_chat_status_cleanup_loop(),
        name="trial-new-chat-status-cleanup",
    )
    app[_TRIAL_NEW_CHAT_STATUS_CLEANUP_TASK_KEY] = task
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def _slot_holds_session(user_id: str, slot: int, session_id: str) -> bool | None:
    """Return whether the slot is bound to ``session_id``, or None if unreadable."""
    try:
        state = _hosted_repo().get_slot_state(user_id)
    except Exception:
        log.exception("[chat] failed to read slot %s for user %s", slot, user_id)
        return None
    return str((state.get("slots") or {}).get(str(slot)) or "") == session_id


async def _commit_trial_new_chat_transition(
    core, record: dict, *, user_id: str = ""
) -> bool:
    previous_session_id = record["previous_session_id"]
    session_id = record["session_id"]
    lifecycle = await begin_hosted_session_transition(core, previous_session_id)
    if lifecycle is None:
        phase = hosted_session_phase(core, previous_session_id)
        if phase == "transitioning":
            # A duplicate ACK is not a preservation failure. Another attempt for
            # this transition owns the outcome, so leave both the reservation and
            # the durable `committing` status alone; releasing here marked a
            # retryable attempt rolled_back while it was still running.
            record["local_archive_failure"] = "transition_in_progress"
            log.warning(
                "[chat] new-chat transition for %s is already in flight",
                previous_session_id,
            )
            return False
        if phase == "retired":
            # The source was retired by a commit of *this* session only if that
            # commit is ours (a crash between retire and ack lost the durable
            # write) or if a competing transition from another window took the
            # slot. Confirm the destination before acknowledging.
            if user_id:
                holds = _slot_holds_session(user_id, record.get("slot", 1), session_id)
                if holds is None:
                    # Cannot prove which transition won; keep the reservation and
                    # let the client retry instead of acknowledging the wrong one.
                    record["local_archive_failure"] = "transition_in_progress"
                    return False
                if not holds:
                    # Another window's transition retired this source and claimed
                    # the slot. This token never committed, so it must not be acked
                    # as if it had.
                    record["local_archive_failure"] = "transition_superseded"
                    log.warning(
                        "[chat] new-chat transition for %s was superseded by another window",
                        previous_session_id,
                    )
                    return False
            record.pop("local_archive_failure", None)
            log.info(
                "[chat] new-chat transition for %s had already committed",
                previous_session_id,
            )
            return True
        log.warning(
            "[chat] new-chat transition refused for %s: lifecycle is %s, not open",
            previous_session_id,
            phase,
        )
        return False
    retired = False
    try:
        # Imported lazily because chat_stream imports this module's repository
        # helper. The worker ACK follows its cancellation-time final save.
        from web_app.handlers.chat_stream import (
            _HOSTED_SESSION_QUIESCE_TIMEOUT_S,
            quiesce_hosted_session,
            retire_hosted_session,
        )

        if not await quiesce_hosted_session(core, previous_session_id):
            # Its own reason, not a generic archive failure: nothing was saved or
            # moved yet. The reservation still goes back (a worker that never
            # answers is what turned refusals into twenty-hour lockouts), but the
            # client is told what actually happened.
            record["local_archive_failure"] = "worker_unresponsive"
            log.warning(
                "[chat] new-chat transition refused for %s: hosted worker did not "
                "acknowledge retire_session within %.0fs",
                previous_session_id,
                _HOSTED_SESSION_QUIESCE_TIMEOUT_S,
            )
            return False
        # Archive before moving any state. A malformed or unreadable source must
        # leave the live chat untouched so the client can retry safely.
        if user_id:
            repo = _hosted_repo()
            slot = record.get("slot", 1)
            try:
                archived, archive_error = await _archive_hosted_session_locally(
                    core,
                    user_id,
                    str(record.get("agent_id") or ""),
                    previous_session_id,
                    slot=slot,
                    model_id=str(record.get("model_id") or ""),
                )
            except ArchivePreservationError:
                record["local_archive_failure"] = "session_unreadable"
                log.warning(
                    "[chat] refusing to replace unpreserved session %s for user %s",
                    previous_session_id,
                    user_id,
                )
                return False
            except Exception:
                record["local_archive_failure"] = "local_archive_save_failed"
                log.exception(
                    "[chat] failed to archive session %s for user %s",
                    previous_session_id,
                    user_id,
                )
                return False
            if not archived:
                record["local_archive_failure"] = archive_error
                log.warning(
                    "[chat] refusing to replace hosted session %s before local archive ACK",
                    previous_session_id,
                )
                return False
            # Claim the authoritative slot before moving resources or deleting
            # the source. A competing transition leaves this record retryable.
            try:
                updated = repo.replace_slot_session(
                    user_id,
                    slot,
                    previous_session_id,
                    session_id,
                    preview="",
                    allow_empty=True,
                )
            except Exception:
                # The claim is a read-modify-write, so an exception can land after
                # the slot already moved. Ask the authoritative state before
                # calling the claim a failure; rolling back a chat whose slot
                # moved is the contradiction this transition exists to avoid.
                moved = _slot_holds_session(user_id, slot, session_id)
                if moved:
                    updated = True
                    log.warning(
                        "[chat] slot claim for user %s slot %s raised after moving "
                        "the slot; continuing with the commit",
                        user_id,
                        slot,
                    )
                elif moved is False:
                    record["local_archive_failure"] = "slot_claim_failed"
                    log.exception(
                        "[chat] failed to claim slot for new-chat commit for user %s slot %s",
                        user_id,
                        slot,
                    )
                    return False
                else:
                    # Neither outcome is proven; keep the reservation so a retry
                    # can settle it instead of giving away a committed chat.
                    record["local_archive_failure"] = "transition_in_progress"
                    log.exception(
                        "[chat] slot claim for user %s slot %s raised and the slot "
                        "state is unreadable",
                        user_id,
                        slot,
                    )
                    return False
            if not updated:
                # Specific, not generic: a slot conflict is *retryable* (the owner may
                # move on), and the client is told which one happened.
                record["local_archive_failure"] = "slot_conflict"
                log.warning(
                    "[chat] new-chat transition refused for %s: the slot moved to "
                    "another session before the commit",
                    previous_session_id,
                )
                return False
        session_tabs = getattr(core, "_session_tabs", {})
        # A late ACK must never replace resources already created for the new
        # session. Keep the old resource tracked for normal stale cleanup.
        destination_exists = isinstance(session_tabs, dict) and session_id in session_tabs
        if not destination_exists:
            for name in (
                "_session_tabs",
                "_session_agent_map",
                "_session_allowed_tabs",
                "_session_profile_paths",
                "_session_last_active",
                "_chat_preview_generations",
            ):
                mapping = getattr(core, name, None)
                if not isinstance(mapping, dict):
                    continue
                value = mapping.pop(previous_session_id, None)
                if value is not None:
                    mapping.setdefault(session_id, value)
        core._delete_trial_session(previous_session_id)
        await retire_hosted_session(core, previous_session_id)
        retired = True
        record["acknowledged"] = True
        return True
    finally:
        await finish_hosted_session_transition(lifecycle, retired=retired)


# Reasons a retry cannot change: the archive is already on the device in a shape this
# attempt cannot extend, the source cannot be read, or the transfer is too large. A
# reservation is for a transition *in flight*, so those give it back — measured, four
# such refusals used to lock the account out of new chats for about twenty hours,
# because the durable status stayed `committing` and only a commit or expiry dropped it.
# Reasons that are deliberately retryable, and the product says so:
#   `local_agent_offline`  ("reconnect the agent and retry")
#   `slot_conflict`        (the session holding the slot may move on, and a retry then
#                           commits — a test pins exactly that)
#   `transition_in_progress` (a duplicate ACK while another attempt is committing; the
#                           in-flight attempt owns the outcome, so this one must not
#                           give the reservation back)
# The quiesce timeout and the slot-claim failure deliberately stay out of this set: a
# worker that never answers would otherwise hold the reservation until the token
# expires. They report their own reason instead of `archive_save_failed`.
_TRIAL_NEW_CHAT_RETRYABLE_REASONS = frozenset(
    {"local_agent_offline", "slot_conflict", "transition_in_progress"}
)


def _release_trial_new_chat_commit(record: dict, code: str, now: float) -> None:
    """Give back the reservation of a transition a retry cannot rescue."""
    if code in _TRIAL_NEW_CHAT_RETRYABLE_REASONS:
        return
    log.info(
        "[chat] releasing the failed new-chat reservation for %s (%s)",
        record.get("commit_request_id") or "?",
        code or "unknown",
    )
    try:
        _write_trial_new_chat_status(record, "rolled_back", now)
    except OSError:
        log.exception("[chat] failed to record the rolled-back new-chat transition")
    _drop_trial_new_chat_commit(record)


def _new_chat_preservation_error(record: dict) -> tuple[str, str]:
    reason = str(record.get("local_archive_failure", "") or "")
    # A refusal the caller sees must be visible to whoever reads the log: the
    # reason is the difference between "retry" and "reconnect the agent", and it
    # was previously only inferable by correlating a 503 with the client's code.
    log.warning(
        "[chat] new-chat transition refused for %s -> %s: %s",
        record.get("previous_session_id") or "?",
        record.get("session_id") or "?",
        reason or "unrecorded",
    )
    if reason == "local_agent_offline":
        return (
            "Reconnect the local agent to archive this chat on this device. Your previous chat remains preserved, and the new chat is not finalized.",
            "local_agent_offline",
        )
    if reason == "archive_too_large":
        return (
            "This chat is too large to transfer to local archive storage. Your current chat was not replaced.",
            reason,
        )
    if reason == "slot_conflict":
        return (
            "Another window is using this conversation slot, so this chat was kept and the new one was not started.",
            "slot_conflict",
        )
    if reason == "transition_in_progress":
        return (
            "This chat is already being finalized. Nothing was lost; retry in a moment.",
            "transition_in_progress",
        )
    if reason == "transition_superseded":
        return (
            "This chat was finalized from another window, so this one was not started.",
            reason,
        )
    if reason == "worker_unresponsive":
        return (
            "The browser did not respond in time, so this chat was not replaced. Retry the new chat.",
            reason,
        )
    if reason == "slot_claim_failed":
        return (
            "This conversation slot could not be claimed, so the current chat was not replaced. Retry the new chat.",
            reason,
        )
    if reason:
        return (
            "The current chat could not be saved to this device, so it was not replaced.",
            reason,
        )
    return ("Could not safely preserve the current chat", "archive_save_failed")


def _first_user_message_preview(session_id: str) -> str:
    """Extract a short preview label from the first user message in a session."""
    try:
        repo = _hosted_repo()
        msgs, found = repo.read_session_transcript(session_id)
        if not found:
            return ""
        for m in msgs:
            if m.get("role") == "user":
                content = str(m.get("content", "")).strip()
                content = re.sub(r"\s+", " ", content)
                return content[:80]
        return ""
    except Exception:
        return ""


def _drop_trial_new_chat_commit(record: dict) -> None:
    for key, candidate in list(_trial_new_chat_sources.items()):
        if candidate is record:
            _trial_new_chat_sources.pop(key, None)
    for key, candidate in list(_trial_new_chat_requests.items()):
        if candidate is record:
            _trial_new_chat_requests.pop(key, None)


def _prune_trial_new_chat_commits(now: float) -> None:
    for record in list(_trial_new_chat_sources.values()):
        if now - float(record.get("created_at", 0)) > _TRIAL_NEW_CHAT_COMMIT_TTL:
            _drop_trial_new_chat_commit(record)


def _make_trial_new_chat_capacity(agent_id: str) -> bool:
    records = list(_trial_new_chat_sources.values())
    agent_records = [record for record in records if record["agent_id"] == agent_id]
    if sum(not record["acknowledged"] for record in agent_records) >= _TRIAL_NEW_CHAT_MAX_PENDING_PER_AGENT:
        return False
    return (
        len(records) < _TRIAL_NEW_CHAT_MAX_RECORDS
        and len(agent_records) < _TRIAL_NEW_CHAT_MAX_RECORDS_PER_AGENT
    )


def _reserve_trial_new_chat_status(record: dict, now: float) -> str:
    """Atomically check durable limits and persist a pending reservation.

    Returns "" once the reservation is durable, otherwise the limit that refused
    it, so a refusal can be reported instead of only inferred from the total.
    """
    with _trial_new_chat_status_lock:
        retained_count, active_by_agent = _prune_trial_new_chat_statuses(now)
        if retained_count >= _TRIAL_NEW_CHAT_STATUS_MAX_RECORDS:
            return "durable_records"
        if active_by_agent.get(record["agent_id"], 0) >= _TRIAL_NEW_CHAT_MAX_PENDING_PER_AGENT:
            return "durable_pending"
        if not _make_trial_new_chat_capacity(record["agent_id"]):
            return "pending_records"
        _write_trial_new_chat_status(record, "pending", now)
        return ""


def _drop_guest_new_chat_record(record: dict) -> None:
    for key, candidate in list(_guest_new_chat_requests.items()):
        if candidate is record:
            _guest_new_chat_requests.pop(key, None)
    for key, candidate in list(_guest_new_chat_sources.items()):
        if candidate is record:
            _guest_new_chat_sources.pop(key, None)


def _prune_guest_new_chat_records(now: float) -> None:
    for record in list(_guest_new_chat_requests.values()):
        if now - float(record.get("created_at", 0)) > _GUEST_NEW_CHAT_REPLAY_TTL:
            _drop_guest_new_chat_record(record)


def _make_guest_new_chat_capacity(agent_id: str) -> bool:
    records = list(_guest_new_chat_requests.values())
    return (
        len(records) < _GUEST_NEW_CHAT_MAX_RECORDS
        and sum(record["agent_id"] == agent_id for record in records)
        < _GUEST_NEW_CHAT_MAX_RECORDS_PER_AGENT
    )


def _guest_new_chat_response(record: dict, request_id: str, *, replayed: bool) -> dict:
    return {
        "ok": True,
        "active_slot": 1,
        "trial": True,
        "guest": True,
        "request_id": request_id,
        "previous_session_id": record["previous_session_id"],
        "session_id": record["session_id"],
        "replayed": replayed,
    }


async def _trial_new_chat_unavailable_response(
    core,
    record: dict,
    *,
    user_id: str,
    now: float,
    recovery_choice: str,
    known_state: str,
) -> web.Response:
    """Keep unknown recovery non-destructive, with an explicit post-expiry escape."""
    if now <= record["expires_at"]:
        return web.json_response(
            {
                "error": "New-chat transition status unavailable",
                "recovery_terminal": False,
                "recovery_decision": "unknown",
            },
            status=503,
            headers={"Retry-After": "5"},
        )
    if known_state == "acknowledged":
        try:
            _write_trial_new_chat_status(record, "acknowledged", now)
        except OSError:
            log.exception("[chat] failed to repair acknowledged new-chat status")
        return web.json_response(
            {
                "error": "New-chat recovery was resolved",
                "recovery_terminal": True,
                "recovery_decision": "destination",
                "recovery_session_id": record["session_id"],
            },
            status=409,
        )
    recovery_choices = (
        ["source", "destination"]
        if known_state == "pending"
        else ["destination"]
    )
    if recovery_choice not in recovery_choices:
        return web.json_response(
            {
                "error": "New-chat recovery needs your choice",
                "recovery_terminal": False,
                "recovery_manual": True,
                "recovery_choices": recovery_choices,
            },
            status=409,
        )
    try:
        if recovery_choice == "destination":
            if not await _commit_trial_new_chat_transition(core, record, user_id=user_id):
                error, code = _new_chat_preservation_error(record)
                _release_trial_new_chat_commit(record, code, now)
                return web.json_response(
                    {"error": error, "code": code},
                    status=503,
                    headers={"Retry-After": "5"},
                )
            _write_trial_new_chat_status(record, "acknowledged", now)
            recovery_session_id = record["session_id"]
        else:
            _write_trial_new_chat_status(record, "rolled_back", now)
            _drop_trial_new_chat_commit(record)
            recovery_session_id = record["previous_session_id"]
    except OSError:
        log.exception("[chat] failed to repair new-chat transition status")
        return web.json_response(
            {
                "error": "New-chat recovery unavailable",
                "recovery_terminal": False,
                "recovery_decision": "unknown",
            },
            status=503,
            headers={"Retry-After": "5"},
        )
    return web.json_response(
        {
            "error": "New-chat recovery was resolved",
            "recovery_terminal": True,
            "recovery_manual_resolved": True,
            "recovery_decision": recovery_choice,
            "recovery_session_id": recovery_session_id,
        },
        status=409,
    )


def _trial_new_chat_response(record: dict, request_id: str, *, replayed: bool) -> dict:
    return {
        "ok": True,
        "active_slot": record["slot"],
        "trial": True,
        "request_id": request_id,
        "commit_request_id": record["commit_request_id"],
        "commit_token": record["commit_token"],
        "commit_issued_at": record["issued_at"],
        "commit_expires_at": record["expires_at"],
        "previous_session_id": record["previous_session_id"],
        "session_id": record["session_id"],
        "replayed": replayed,
    }


# Chrome headless launch typically takes 2-5s; 10s gives comfortable margin.
_FIRST_LOOK_PREVIEW_RESOLVE_TIMEOUT = 10.0

def _parse_version_tuple(value: str) -> tuple[int, int, int]:
    """Parse a semver-like string into a comparable tuple."""
    try:
        parts = tuple(int(part) for part in str(value or "").strip().split("."))
    except (TypeError, ValueError):
        return (0, 0, 0)
    if len(parts) != 3:
        return (0, 0, 0)
    return parts


def _client_version_status(caps: dict | None) -> dict:
    """Summarize the connected local client package version from auth caps."""
    from agent_package import MIN_VERSION, VERSION

    caps = caps or {}
    local_version = str(caps.get("client_version", "") or "").strip()
    local_t = _parse_version_tuple(local_version) if local_version else (0, 0, 0)
    server_t = _parse_version_tuple(VERSION)
    min_t = _parse_version_tuple(MIN_VERSION)
    return {
        "client_version": local_version,
        "server_version": VERSION,
        "min_client_version": MIN_VERSION,
        "client_update_supported": bool(caps.get("remote_update")),
        "client_outdated": bool(local_version) and local_t < server_t,
        "client_update_required": bool(local_version) and local_t < min_t,
    }


def _normalize_chat_slot(value) -> int | None:
    """Return a valid chat slot number (1-3), or None if absent/invalid."""
    try:
        slot = int(value)
    except (TypeError, ValueError):
        return None
    return slot if slot in (1, 2, 3) else None


_RESEARCH_DESK_INSTALL_MIN_CLIENT_VERSION = "0.3.65"
_FIRST_LOOK_SIGNAL_URL_MAX = 500
_FIRST_LOOK_SIGNAL_TEXT_MAX = 6000
_FIRST_LOOK_PREVIEW_WIDTH_DEFAULT = 960
_FIRST_LOOK_PREVIEW_HEIGHT_DEFAULT = 640
_FIRST_LOOK_PUBLIC_RATE_WINDOW_S = 60.0
_FIRST_LOOK_PREFLIGHT_LIMIT = 30
_FIRST_LOOK_SIGNAL_LIMIT = 20
_FIRST_LOOK_NEW_CHAT_LIMIT = 8
_PUBLIC_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_FIRST_LOOK_PUBLIC_RATE_LIMITER = SlidingWindowRateLimiter()

# --- First-look preview FSM tunables ---
# Protocol version emitted in every event's `v` field.
_FIRST_LOOK_PREVIEW_PROTOCOL_VERSION = 1
# Idle deadline passed to private-core's stream_screencast. Private-core raises
# TimeoutError after this many seconds of no frames, which we catch and handle
# transparently by reconnecting the underlying stream.
_FIRST_LOOK_PREVIEW_STREAM_IDLE_TIMEOUT_S = 120.0
# How many transparent reconnects (on stream_timeout / max_frames / internal
# fault) we allow per client WS before giving up and emitting preview.ended.
# 5 * 120s = up to 10 minutes of logical stream per WS, which comfortably
# covers any guest run.
_FIRST_LOOK_PREVIEW_MAX_TRANSPARENT_RECONNECTS = 5
# Backoff between transparent reconnects. Keep small so the preview feels
# continuous; private-core's reattach is cheap.
_FIRST_LOOK_PREVIEW_RECONNECT_BACKOFF_S = 0.5

_CHAT_PREVIEW_ACTION_QUEUE_MAX = 24
_CHAT_PREVIEW_CONFIRM_TTL_S = 30.0
_CHAT_PREVIEW_VALUE_MAX = 16_384
_CHAT_PREVIEW_LABEL_MAX = 240
_CHAT_PREVIEW_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_CHAT_PREVIEW_MIRROR_ID_RE = re.compile(r"^[a-f0-9]{32}$")
_CHAT_PREVIEW_TARGET_ID_RE = re.compile(r"^ucm-[a-z0-9]{1,16}$")
_CHAT_PREVIEW_CAPTURE_EPOCH_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_CHAT_PREVIEW_CONFIRM_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")


def _same_origin_preview_request(request: web.Request) -> bool:
    """Reject browser WebSocket handshakes initiated by a foreign origin."""
    origin = str(request.headers.get("Origin", "") or "").strip()
    if not origin:
        # Non-browser test/diagnostic clients may omit Origin. Browsers include
        # it, which is the CSRF boundary this check is intended to enforce.
        return True
    parsed = urlsplit(origin)
    forwarded_scheme = str(request.headers.get("X-Forwarded-Proto", "") or "")
    expected_scheme = (forwarded_scheme.split(",")[0].strip() or request.scheme).lower()
    forwarded_host = str(request.headers.get("X-Forwarded-Host", "") or "")
    expected_host = (forwarded_host.split(",")[0].strip() or request.host).lower()
    return parsed.scheme.lower() == expected_scheme and parsed.netloc.lower() == expected_host


def _parse_chat_preview_action(payload: object) -> tuple[str, str, str, int, dict, str]:
    """Validate and bound one interactive semantic action message."""
    if not isinstance(payload, dict) or payload.get("type") != "preview.action":
        raise ValueError("unsupported action message")
    action_id = str(payload.get("action_id", "") or "")
    mirror_id = str(payload.get("mirror_id", "") or "")
    capture_epoch = str(payload.get("capture_epoch", "") or "")
    document_seq = payload.get("document_seq")
    raw_action = payload.get("action")
    if not _CHAT_PREVIEW_ACTION_ID_RE.fullmatch(action_id):
        raise ValueError("invalid action id")
    if not _CHAT_PREVIEW_MIRROR_ID_RE.fullmatch(mirror_id):
        raise ValueError("invalid mirror id")
    if not _CHAT_PREVIEW_CAPTURE_EPOCH_RE.fullmatch(capture_epoch):
        raise ValueError("invalid capture epoch")
    if (
        isinstance(document_seq, bool)
        or not isinstance(document_seq, int)
        or document_seq < 0
        or document_seq > 2_147_483_647
    ):
        raise ValueError("invalid document sequence")
    if not isinstance(raw_action, dict):
        raise ValueError("invalid semantic action")

    target_id = str(raw_action.get("targetId", "") or "")
    kind = str(raw_action.get("kind", "") or "")
    if target_id == "document" and kind != "scroll":
        raise ValueError("invalid semantic target")
    if target_id != "document" and not _CHAT_PREVIEW_TARGET_ID_RE.fullmatch(target_id):
        raise ValueError("invalid semantic target")
    if kind not in {"click", "input", "change", "key", "scroll"}:
        raise ValueError("unsupported semantic action")

    action: dict = {"targetId": target_id, "kind": kind}
    if "value" in raw_action:
        value = raw_action.get("value")
        if not isinstance(value, str) or len(value) > _CHAT_PREVIEW_VALUE_MAX:
            raise ValueError("invalid semantic action value")
        action["value"] = value
    if "checked" in raw_action:
        checked = raw_action.get("checked")
        if not isinstance(checked, bool):
            raise ValueError("invalid semantic action checked state")
        action["checked"] = checked
    if "key" in raw_action:
        if raw_action.get("key") != "Enter":
            raise ValueError("unsupported semantic action key")
        action["key"] = "Enter"
    for name in ("x", "y", "fx", "fy"):
        if name not in raw_action:
            continue
        coordinate = raw_action.get(name)
        if isinstance(coordinate, bool) or not isinstance(coordinate, (int, float)):
            raise ValueError("invalid semantic action coordinate")
        try:
            numeric_coordinate = float(coordinate)
        except (OverflowError, ValueError):
            raise ValueError("invalid semantic action coordinate") from None
        if not math.isfinite(numeric_coordinate):
            raise ValueError("invalid semantic action coordinate")
        if name in {"fx", "fy"}:
            action[name] = max(0.0, min(1.0, numeric_coordinate))
        else:
            action[name] = max(-10_000_000, min(10_000_000, numeric_coordinate))

    raw_label = raw_action.get("label", "")
    if raw_label is not None and not isinstance(raw_label, str):
        raise ValueError("invalid semantic action label")
    label = str(raw_label or "")[:_CHAT_PREVIEW_LABEL_MAX]
    return action_id, mirror_id, capture_epoch, document_seq, action, label


def _research_desk_install_requires_update(caps: dict | None) -> dict:
    """Return whether the connected client is new enough for bootstrap install."""
    caps = caps or {}
    local_version = str(caps.get("client_version", "") or "").strip()
    local_t = _parse_version_tuple(local_version) if local_version else (0, 0, 0)
    required_t = _parse_version_tuple(_RESEARCH_DESK_INSTALL_MIN_CLIENT_VERSION)
    return {
        "client_version": local_version,
        "required_client_version": _RESEARCH_DESK_INSTALL_MIN_CLIENT_VERSION,
        "update_supported": bool(caps.get("remote_update")),
        "update_required": (not local_version) or local_t < required_t,
    }


def _normalize_first_look_public_url(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > _FIRST_LOOK_SIGNAL_URL_MAX:
        raise ValueError("url too long")
    if "://" not in text and _PUBLIC_HOST_RE.match(text):
        text = "https://" + text
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"}:
        return ""
    if not parsed.hostname:
        return ""
    return parsed.geturl()


def _clip_signal_text(value: str, limit: int = _FIRST_LOOK_SIGNAL_TEXT_MAX) -> str:
    return str(value or "").strip()[:limit]


def _request_source_ip(request: web.Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        source = forwarded.split(",")[0].strip()
        if source:
            return source
    return (request.remote or "unknown").strip() or "unknown"


def _check_first_look_public_rate_limit(
    request: web.Request,
    *,
    bucket: str,
    limit: int,
) -> web.Response | None:
    allowed, retry_after = _FIRST_LOOK_PUBLIC_RATE_LIMITER.allow(
        f"{bucket}:{_request_source_ip(request)}",
        limit,
        _FIRST_LOOK_PUBLIC_RATE_WINDOW_S,
    )
    if allowed:
        return None
    return web.json_response(
        {"error": "Rate limit exceeded", "retry_after": retry_after},
        status=429,
        headers={"Retry-After": str(retry_after)},
    )


def _normalize_first_look_preview_dimension(
    params,
    name: str,
    default: int,
    *,
    min_value: int = 320,
    max_value: int = 1920,
) -> int:
    raw = str(params.get(name, default) or default).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < min_value:
        return min_value
    if value > max_value:
        return max_value
    return value


async def _resolve_first_look_preview_target(
    core,
    guest_auth: dict,
    session_id: str,
    *,
    timeout: float | None = None,
    # 300ms balances responsiveness with CPU overhead during polling.
    poll_interval: float = 0.3,
) -> tuple[str, str]:
    if timeout is None:
        timeout = _FIRST_LOOK_PREVIEW_RESOLVE_TIMEOUT
    sid = str(session_id or "").strip()
    if not sid:
        raise web.HTTPBadRequest(text="session_id required")

    # --- Ownership check ---
    # The session_id is formatted as "s-{agent_id}-{suffix}".  Accept the
    # request when EITHER the guest cookie identity owns the session OR the
    # session already exists in _session_tabs (meaning it was created through
    # an authenticated code path such as /web/chat).
    guest_agent = guest_auth.get("agent_id", "")
    prefix = f"s-{guest_agent}-"

    if not core.HEADLESS_AGENT_ID:
        raise web.HTTPServiceUnavailable(text="Shared browser is not configured")
    # The tab may not be provisioned yet (headless Chrome launch takes seconds).
    # Poll until the session appears in _session_tabs.  The ownership check
    # is deferred into the poll loop because the session entry is created
    # asynchronously — rejecting before it exists causes premature 403s that
    # force slow client-side retries.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        tab_id = str(core._session_tabs.get(sid, "") or "").strip()
        if tab_id:
            return core.HEADLESS_AGENT_ID, tab_id
        # If we recognise the session by prefix, keep waiting.
        # If it's an unknown prefix AND not yet in _session_tabs,
        # only reject once we've given it a chance to appear.
        if not sid.startswith(prefix) and loop.time() >= deadline:
            raise web.HTTPForbidden(text="session_id not owned by guest")
        if loop.time() >= deadline:
            raise web.HTTPNotFound(text="No live preview available for this session yet")
        await asyncio.sleep(poll_interval)


async def handle_first_look_preflight(request: web.Request) -> web.Response:
    """GET /web/first-look/preflight — classify a public target before a guest run."""
    limited = _check_first_look_public_rate_limit(
        request,
        bucket="first-look-preflight",
        limit=_FIRST_LOOK_PREFLIGHT_LIMIT,
    )
    if limited is not None:
        return limited
    try:
        url = _normalize_first_look_public_url(request.query.get("url", ""))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if not url:
        return web.json_response({"ok": True, "url": "", "policy": None})
    policy = execution_policy_for_url(url)
    return web.json_response({"ok": True, "url": url, "policy": policy.to_dict()})


async def handle_first_look_signal(request: web.Request) -> web.Response:
    """POST /web/first-look/signal — classify run text for challenge hints."""
    limited = _check_first_look_public_rate_limit(
        request,
        bucket="first-look-signal",
        limit=_FIRST_LOOK_SIGNAL_LIMIT,
    )
    if limited is not None:
        return limited
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400)
    try:
        url = _normalize_first_look_public_url(body.get("url", ""))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    text = _clip_signal_text(body.get("text", ""))
    title = _clip_signal_text(body.get("title", ""), limit=256)
    html = _clip_signal_text(body.get("html", ""), limit=6000)
    challenge = detect_challenge(page_text=text, title=title, url=url, html=html)
    payload = {"ok": True, "challenge": challenge.to_dict()}
    if url:
        payload["policy"] = execution_policy_for_url(url).to_dict()
    else:
        payload["policy"] = None
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# First-look preview state machine (server-owned)
# ---------------------------------------------------------------------------
#
# The guest's browser opens a single WebSocket to
# ``/web/first-look/preview/ws`` for the duration of one run. The server
# translates private-core's internal screencast events into a small, explicit
# protocol so the client can stay a dumb renderer.
#
# Event schema (all events carry ``v: 1``):
#
#   {v:1, type:"preview.attached", tab_id, width, height}
#     Sent once, immediately after the WS is accepted and the session tab
#     has been resolved. Tells the client "the server is about to start
#     streaming; clear any stale state and show the live frame area."
#
#   {v:1, type:"preview.frame", mime, data, seq}
#     A paintable frame. ``data`` is a base64-encoded image of the declared
#     mime type. ``seq`` is a monotonic counter scoped to this WS.
#
#   {v:1, type:"preview.reconnecting", attempt}
#     The underlying private-core screencast hit its idle deadline (normal on
#     static pages) or reached its per-connection frame cap. The server is
#     transparently rebuilding it. The client WS is still alive; the client
#     should keep the last-painted frame and optionally show a subtle
#     "reconnecting" indicator. No action required from the client.
#
#   {v:1, type:"preview.ended", reason, retriable, frame_count}
#     Transport-terminal. The WS will close immediately after this event is
#     emitted. ``reason`` is one of:
#         "slow_client"    — backpressure; the client couldn't keep up
#         "max_reconnects" — server gave up after N transparent reconnects
#         "fatal"          — unhandled exception in the underlying stream
#     ``retriable`` tells the client whether it's worth opening a fresh WS
#     if the run is still active. "max_reconnects" is not retriable;
#     "slow_client" and "fatal" are (one-shot retry from the UI).
#
# Design notes:
# - The preview WS owns transport state only. It MUST NOT infer run completion
#   from screencast EOF. Actual run completion comes from the chat SSE `done`
#   event, not this websocket.
# - There is no ``preview.idle`` application-level heartbeat. aiohttp's
#   WebSocketResponse(heartbeat=30) keeps the transport alive; the
#   transparent-reconnect loop below keeps the logical stream alive.
# - Unknown or future event fields are ignored silently by clients; the
#   ``v`` discriminator lets us add breaking changes in a future protocol
#   bump without tripping old clients.
# - This handler is the ONLY component that speaks the public protocol.
#   private-core still speaks its legacy ``frame``/``status`` shape and we
#   translate inside this function. Callers of ``cloud_tools.stream_screencast``
#   elsewhere are unaffected.


_PROFILE_ACTIVE_TAB_POLL_INTERVAL_S = 0.75
_PROFILE_ACTIVE_TAB_POLL_MAX_BACKOFF_S = 8.0


def _profile_tab_monitor_subscribers(core) -> dict[str, dict[str, set[str]]]:
    subscribers = getattr(core, "_profile_tab_monitor_subscribers", None)
    if not isinstance(subscribers, dict):
        subscribers = {}
        core._profile_tab_monitor_subscribers = subscribers
    return subscribers


def _profile_tab_monitor_tasks(core) -> dict[str, asyncio.Task]:
    tasks = getattr(core, "_profile_tab_monitor_tasks", None)
    if not isinstance(tasks, dict):
        tasks = {}
        core._profile_tab_monitor_tasks = tasks
    return tasks


def _profile_tab_monitor_has_subscribers(core, agent_id: str, session_id: str) -> bool:
    return bool(
        _profile_tab_monitor_subscribers(core)
        .get(agent_id, {})
        .get(session_id, set())
    )


async def _run_profile_tab_monitor(core, agent_id: str) -> None:
    """Share one active-workspace-tab poller across an agent's preview clients."""
    import cloud_tools

    relay_host, relay_port = core._parse_relay()
    backoff = _PROFILE_ACTIVE_TAB_POLL_INTERVAL_S
    current_task = asyncio.current_task()
    try:
        while True:
            agent_subscribers = _profile_tab_monitor_subscribers(core).get(agent_id, {})
            if not agent_subscribers:
                return

            snapshots: dict[str, tuple[str, str]] = {}
            for session_id in list(agent_subscribers):
                tab_id = str(core._session_tabs.get(session_id, "") or "")
                profile_path = str(core._session_profile_paths.get(session_id, "") or "")
                mapped_agent = str(core._session_agent_map.get(session_id, "") or "")
                if tab_id.startswith("prov-") and profile_path and mapped_agent == agent_id:
                    snapshots[session_id] = (tab_id, profile_path)

            if not snapshots:
                await asyncio.sleep(_PROFILE_ACTIVE_TAB_POLL_INTERVAL_S)
                continue

            try:
                status = await cloud_tools.provision_status(
                    agent_id,
                    relay_host,
                    relay_port,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("profile tab monitor status failed for %s: %r", agent_id, exc)
                await asyncio.sleep(backoff)
                backoff = min(_PROFILE_ACTIVE_TAB_POLL_MAX_BACKOFF_S, backoff * 2)
                continue

            backoff = _PROFILE_ACTIVE_TAB_POLL_INTERVAL_S
            for session_id, (expected_tab, expected_profile) in snapshots.items():
                if not _profile_tab_monitor_has_subscribers(core, agent_id, session_id):
                    continue
                try:
                    active_tab, _may_cleanup = select_profile_slot_active_tab(
                        status,
                        session_id=session_id,
                        profile_path=expected_profile,
                        current_tab=expected_tab,
                    )
                except RuntimeError as exc:
                    log.debug("profile tab monitor ignored invalid status for %s: %r", session_id, exc)
                    continue
                if not active_tab:
                    continue
                profile_tab_monitor_observed_tabs(core)[session_id] = active_tab
                if profile_tab_handoff_blocks_observed_tab(
                    core,
                    session_id,
                    expected_tab,
                    active_tab,
                ):
                    continue
                if active_tab == expected_tab:
                    continue

                async with profile_session_guard(core, session_id):
                    if not _profile_tab_monitor_has_subscribers(core, agent_id, session_id):
                        continue
                    if (
                        str(core._session_tabs.get(session_id, "") or "") != expected_tab
                        or str(core._session_profile_paths.get(session_id, "") or "")
                        != expected_profile
                        or str(core._session_agent_map.get(session_id, "") or "") != agent_id
                    ):
                        continue
                    if profile_tab_handoff_blocks_observed_tab(
                        core,
                        session_id,
                        expected_tab,
                        active_tab,
                    ):
                        continue
                    core._session_tabs[session_id] = active_tab
                    core._session_allowed_tabs[session_id] = {active_tab}
                    core._session_last_active[session_id] = time.time()
                    clear_profile_tab_monitor_handoff(core, session_id)
                    print(
                        f"[preview-fsm] sid={session_id} workspace active tab changed "
                        f"from={expected_tab[:18]} to={active_tab[:18]}",
                        flush=True,
                    )

            await asyncio.sleep(_PROFILE_ACTIVE_TAB_POLL_INTERVAL_S)
    finally:
        tasks = _profile_tab_monitor_tasks(core)
        if tasks.get(agent_id) is current_task:
            tasks.pop(agent_id, None)


def _register_profile_tab_monitor(core, agent_id: str, session_id: str) -> str:
    token = uuid.uuid4().hex
    subscribers = _profile_tab_monitor_subscribers(core)
    subscribers.setdefault(agent_id, {}).setdefault(session_id, set()).add(token)
    tasks = _profile_tab_monitor_tasks(core)
    task = tasks.get(agent_id)
    if task is None or task.done():
        tasks[agent_id] = asyncio.create_task(_run_profile_tab_monitor(core, agent_id))
    return token


def _unregister_profile_tab_monitor(
    core,
    agent_id: str,
    session_id: str,
    token: str,
) -> None:
    if not token:
        return
    subscribers = _profile_tab_monitor_subscribers(core)
    agent_subscribers = subscribers.get(agent_id)
    if not isinstance(agent_subscribers, dict):
        return
    tokens = agent_subscribers.get(session_id)
    if isinstance(tokens, set):
        tokens.discard(token)
        if not tokens:
            agent_subscribers.pop(session_id, None)
    if agent_subscribers:
        return
    subscribers.pop(agent_id, None)
    task = _profile_tab_monitor_tasks(core).pop(agent_id, None)
    if task is not None and not task.done():
        task.cancel()


async def _dispose_source_mirror(
    agent_id: str,
    tab_id: str,
    mirror_key: str,
    relay_host: str,
    relay_port: int,
    source_lock: asyncio.Lock,
) -> None:
    """Tear down the per-connection mirror state in the source Chrome tab.

    Each Agent View WS connection installs an isolated mirror under a unique
    Symbol.for key.  When the WS closes we dispose that mirror so the source
    tab doesn't accumulate stale MutationObservers from disconnected clients.
    """
    from web_app.semantic_mirror import build_dispose_mirror_expression

    try:
        expr = build_dispose_mirror_expression(mirror_key)
        async with source_lock:
            await cloud_tools.run_js(agent_id, tab_id, expr, relay_host, relay_port)
    except Exception as exc:
        log.debug("mirror dispose failed for %s: %r", mirror_key, exc)


async def _handle_preview_ws(
    request: web.Request,
    *,
    authenticated_chat: bool,
) -> web.StreamResponse:
    """Serve the shared screencast state machine for guest or authenticated chat.

    Forwards private-core screencast frames to the guest browser as explicit
    protocol events (see the comment block above). The server transparently
    reconnects the underlying screencast when its idle deadline fires, so a
    single client WS represents one *logical* stream for the lifetime of the
    user's run regardless of how many physical reconnects happen inside
    private-core.

    This replaces the previous pass-through handler that leaked private-core's
    ``frame``/``status`` events to the client and relied on the client to
    reconnect on idle-timeout — a gate that never fired once the first frame
    had been painted, causing the preview to freeze after the initial
    navigate on any static page.
    """
    core = _core()
    sid_param = request.query.get("session_id", "")
    log.debug("request received sid=%r tabs=%s", sid_param, dict(core._session_tabs))
    guest_id = ""
    if authenticated_chat:
        auth_info = core._authenticate(request)
        if auth_info is None:
            return web.Response(status=401, text="Not authenticated")
        if not _same_origin_preview_request(request):
            return web.Response(status=403, text="foreign websocket origin")
        key_hash = str(auth_info.get("key_hash", "") or "").strip()
        parts = sid_param.split("-")
        if not sid_param or len(parts) < 4 or parts[0] != "s" or parts[2] != key_hash:
            return web.Response(status=403, text="session_id not owned by authenticated user")
        agent_id = str(core._session_agent_map.get(sid_param, "") or "").strip()
        if not agent_id:
            try:
                bridge = await core._resolve_bridge_agent(auth_info, None)
            except Exception as exc:
                return web.Response(status=503, text=f"browser bridge unavailable: {exc}")
            agent_id = str(bridge.get("bridge_agent_id") or auth_info.get("agent_id") or "").strip()
        if not agent_id:
            return web.Response(status=503, text="browser bridge unavailable")
        tab_id = str(core._session_tabs.get(sid_param, "") or "auto").strip()
        import cloud_tools

        relay_host, relay_port = core._parse_relay()

        async def resolve_preview_tab(candidate: str) -> str:
            target_info = await cloud_tools.run_cdp_command(
                agent_id,
                candidate,
                "Target.getTargetInfo",
                {},
                relay_host,
                relay_port,
                bring_to_front=False,
            )
            target_id = str(
                ((target_info or {}).get("targetInfo") or {}).get("targetId") or ""
            ).strip()
            if not target_id:
                raise RuntimeError("Chrome did not return a target id")
            return candidate if candidate.startswith("prov-") else target_id

        # Capture the original tab_id before resolution so the success path
        # can compare-and-swap without racing a concurrent update.
        stale_tab_id = tab_id
        is_provisioned = tab_id.startswith("prov-")
        try:
            tab_id = await resolve_preview_tab(tab_id)
        except Exception as exc:
            # Default Chrome may outlive a locally closed tab or an agent
            # restart. Re-pin to the bridge-selected page rather than
            # reconnecting forever to a dead target. Provisioned targets must
            # not fall through to a different Chrome/profile.
            if tab_id != "auto" and not is_provisioned:
                try:
                    tab_id = await resolve_preview_tab("auto")
                except Exception as fallback_exc:
                    exc = fallback_exc
                else:
                    # Compare-and-swap: only update if another handler
                    # hasn't already installed a fresh binding.
                    if core._session_tabs.get(sid_param, "") == stale_tab_id:
                        core._session_tabs[sid_param] = tab_id
                        if hasattr(core, "_session_allowed_tabs"):
                            core._session_allowed_tabs[sid_param] = {tab_id}
                    exc = None
            if exc is not None:
                # Only clear on a definitive "target not found" condition.
                # Transient failures (timeouts, relay outages, private-core
                # unresponsiveness) must NOT clear the binding — the next
                # reconnect may find the same tab alive again.
                exc_str = str(exc).lower()
                is_target_not_found = (
                    "not found" in exc_str
                    or "did not return a target id" in exc_str
                    or "no targets" in exc_str
                    or "target does not exist" in exc_str
                )
                if is_target_not_found and not is_provisioned:
                    # Compare-and-swap: only clear if the stored value is
                    # still the stale tab we failed to resolve. Another
                    # handler may have installed a fresh binding during the
                    # async CDP calls above.
                    if core._session_tabs.get(sid_param, "") == stale_tab_id:
                        core._session_tabs.pop(sid_param, None)
                        if hasattr(core, "_session_allowed_tabs"):
                            core._session_allowed_tabs.pop(sid_param, None)
                if is_provisioned:
                    # Preserve provisioned bindings — falling through to
                    # "auto" could attach to the wrong Chrome profile.
                    print(
                        f"[preview-fsm] sid={sid_param} target pin failed"
                        f" (provisioned tab={stale_tab_id!r} preserved): {exc!r}",
                        flush=True,
                    )
                else:
                    print(
                        f"[preview-fsm] sid={sid_param} target pin failed"
                        f" (tab={stale_tab_id!r}"
                        f"{' cleared' if is_target_not_found else ' transient'}): {exc!r}",
                        flush=True,
                    )
                return web.Response(status=503, text="browser target unavailable")
        else:
            # Compare-and-swap on success too: don't overwrite a newer
            # binding installed by another handler during the await.
            if core._session_tabs.get(sid_param, "") == stale_tab_id or not core._session_tabs.get(sid_param):
                core._session_tabs[sid_param] = tab_id
                if hasattr(core, "_session_allowed_tabs"):
                    core._session_allowed_tabs.setdefault(sid_param, set()).add(tab_id)
    else:
        guest_auth, guest_id, _ = core._first_look_guest_auth(request)
        try:
            agent_id, tab_id = await _resolve_first_look_preview_target(
                core,
                guest_auth,
                sid_param,
            )
        except web.HTTPException as exc:
            log.warning("resolve failed: %s %s", exc.status, exc.text)
            denied = web.Response(status=exc.status, text=exc.text)
            core._attach_first_look_guest_cookies(denied, request, guest_id)
            return denied

    # Allow explicit tab_id override for multi-tab auto-follow (ddm --new).
    #
    # Format check: 32-64 char hex (Chrome targetIds are 32 uppercase hex
    # chars). Tightened from {8,64} so a guest can't brute-force 8-char
    # prefixes — at 32 chars the search space is 128 bits which is not
    # economically feasible to scan over WS handshakes.
    #
    # Ownership check: NONE for now. The agent's `ddm --new` flow opens a
    # fresh Chrome tab and emits its targetId in `tool_result.new_tab_id`,
    # but the server-side `core._session_tabs` map is never updated to
    # include that new tab — only the *initial* session tab from
    # `create_session_tab()` lives in `_session_tabs`. So an ownership
    # check that requires `raw_tab in _session_tabs.values()` would 403
    # every legitimate followTab() after a `ddm --new`, breaking
    # multi-tab guest runs entirely.
    #
    # The cross-guest-tab-watch concern (Guest B passes Guest A's known
    # targetId) is mitigated by the 32-char hex entropy: 128 bits is
    # impossible to guess, and the targetId only ever appears in private
    # logs and the guest's own session payloads. Closing this properly
    # requires a per-guest tab tracker (a future PR — see follow-up task
    # #N: "headless agent watchdog + per-guest tab tracking").
    #
    # TODO(unchained-infra#TBD): add per-guest tab tracking + apply a
    # strict ownership check here once the tracker exists.
    raw_tab = "" if authenticated_chat else request.query.get("tab_id", "")
    if raw_tab:
        if not re.fullmatch(r"[A-Fa-f0-9]{32,64}", raw_tab):
            return web.Response(status=400, text="invalid tab_id format")
        tab_id = raw_tab
    log.debug("resolved agent=%s tab=%s explicit=%s", agent_id, tab_id, bool(raw_tab))

    width = _normalize_first_look_preview_dimension(
        request.query,
        "width",
        _FIRST_LOOK_PREVIEW_WIDTH_DEFAULT,
    )
    height = _normalize_first_look_preview_dimension(
        request.query,
        "height",
        _FIRST_LOOK_PREVIEW_HEIGHT_DEFAULT,
        min_value=240,
    )
    preview_capabilities = {
        token
        for value in request.query.getall("capabilities", [])
        for token in value.split(",")
        if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", token)
    }
    salient_style_projection = (
        authenticated_chat and "salient-v1" in preview_capabilities
    )

    import cloud_tools

    relay_host, relay_port = core._parse_relay()
    source_locks = getattr(core, "_source_operation_locks", None)
    if source_locks is None:
        source_locks = {}
        setattr(core, "_source_operation_locks", source_locks)
    source_lock = source_locks.setdefault((agent_id, tab_id), asyncio.Lock())

    # Each authenticated Agent View connection gets its own isolated mirror
    # state in the source Chrome tab.  Without per-connection isolation, every
    # new WebSocket runs INSTALL_MIRROR_EXPRESSION which *disposes* the previous
    # mirror and installs a fresh one with a new captureEpoch.  When two clients
    # (phone + desktop) are open on the same chat session, each keeps disposing
    # the other's mirror; scroll actions fail with stale-document (epoch
    # mismatch), the source never scrolls, and the next snapshot shows
    # scrollY=0 — the "page resets to top after a second" bug.
    #
    # The per-connection key gives each stream its own Symbol.for(...) slot so
    # mirrors coexist without interference.  The previous _chat_preview_generations
    # mechanism (which killed the older connection when a new one arrived) is
    # no longer needed and has been removed: concurrent clients now coexist.
    mirror_key = (
        f"unchained.mirror.capture.v1.{uuid.uuid4().hex[:12]}"
        if authenticated_chat
        else "unchained.mirror.capture.v1"
    )

    ws = web.WebSocketResponse(heartbeat=30)
    if guest_id:
        core._attach_first_look_guest_cookies(ws, request, guest_id)
    try:
        await ws.prepare(request)
    except ConnectionResetError:
        log.debug(
            "client disconnected during WS handshake sid=%s",
            sid_param,
        )
        return ws
    profile_monitor_token = ""
    if (
        authenticated_chat
        and tab_id.startswith("prov-")
        and core._session_profile_paths.get(sid_param)
        and core._session_agent_map.get(sid_param) == agent_id
    ):
        profile_monitor_token = _register_profile_tab_monitor(
            core,
            agent_id,
            sid_param,
        )
        request_task = asyncio.current_task()
        if request_task is not None:
            request_task.add_done_callback(
                lambda _task, token=profile_monitor_token: _unregister_profile_tab_monitor(
                    core,
                    agent_id,
                    sid_param,
                    token,
                )
            )
    client_closed = asyncio.Event()
    send_lock = asyncio.Lock()
    action_queue: asyncio.Queue[dict] | None = (
        asyncio.Queue(maxsize=_CHAT_PREVIEW_ACTION_QUEUE_MAX)
        if authenticated_chat
        else None
    )
    client_watch_task: asyncio.Task | None = None

    async def stop_client_watch() -> None:
        if client_watch_task is None:
            return
        if not client_watch_task.done():
            client_watch_task.cancel()
        try:
            await client_watch_task
        except asyncio.CancelledError:
            pass
    # print() so the line is visible in docker compose logs regardless of
    # the root logger level — the web container runs without a logging
    # handler configured, so log.info goes nowhere.
    print(
        f"[preview-fsm] connected sid={sid_param} "
        f"agent={agent_id} tab={tab_id[:12]}",
        flush=True,
    )

    frame_seq = 0
    reconnect_attempt = 0

    async def emit(event: dict) -> bool:
        """Send one protocol event. Returns False if the WS is no longer writable.

        We swallow ALL connection-gone errors (ConnectionResetError,
        ConnectionAbortedError, BrokenPipeError) and return False so the
        FSM loop's `if not alive: break` path drives a clean teardown.
        Re-raising would propagate out through the handler's `finally`
        and produce a noisy aiohttp traceback in prod logs every time a
        client closes mid-frame, which is the common case.

        We DO re-raise asyncio.CancelledError because that's a cooperative
        cancellation signal from upstream (server shutdown, request
        cleanup) that has to propagate.

        Any other exception (TypeError on a bad payload, etc.) is logged
        once and treated as a closed-WS so the loop unwinds — these
        indicate a real bug that we want visible without crashing the
        request.
        """
        if ws.closed or client_closed.is_set():
            return False
        event.setdefault("v", _FIRST_LOOK_PREVIEW_PROTOCOL_VERSION)
        try:
            async with send_lock:
                await ws.send_json(event)
            return True
        except asyncio.CancelledError:
            raise
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            return False
        except Exception as exc:
            print(
                f"[preview-fsm] sid={sid_param} emit failed: {exc!r}",
                flush=True,
            )
            return False

    async def watch_client_close() -> None:
        try:
            async for message in ws:
                if (
                    action_queue is None
                    or message.type != WSMsgType.TEXT
                    or not message.data
                ):
                    continue
                try:
                    payload = json.loads(message.data)
                except (TypeError, json.JSONDecodeError):
                    await emit(
                        {
                            "type": "preview.action.result",
                            "action_id": "invalid",
                            "ok": False,
                            "reason": "invalid-message",
                        }
                    )
                    continue
                if not isinstance(payload, dict) or payload.get("type") not in {
                    "preview.action",
                    "preview.action.confirm",
                }:
                    continue
                try:
                    action_queue.put_nowait(payload)
                except asyncio.QueueFull:
                    await emit(
                        {
                            "type": "preview.action.result",
                            "action_id": str(payload.get("action_id", "invalid"))[:128],
                            "ok": False,
                            "reason": "action-queue-full",
                        }
                    )
        finally:
            client_closed.set()

    client_watch_task = asyncio.create_task(watch_client_close())

    semantic_requested = (
        authenticated_chat and request.query.get("transport", "semantic") != "frames"
    )
    alive = await emit(
        {
            "type": "preview.attached",
            "tab_id": tab_id,
            "width": width,
            "height": height,
            "mode": "semantic" if semantic_requested else "frames",
            "interaction": "interactive" if semantic_requested else "observer",
            "style_projection": (
                "salient-v1"
                if semantic_requested and salient_style_projection
                else ("legacy-inline" if semantic_requested else "none")
            ),
        }
    )

    mirror_state: dict[str, object] = {
        "ready": False,
        "mirror_id": "",
        "capture_epoch": "",
        "document_seq": 0,
    }
    pending_confirmations: dict[str, dict[str, object]] = {}
    seen_action_ids: dict[str, float] = {}
    action_worker_task: asyncio.Task | None = None

    def preview_is_current() -> bool:
        if not authenticated_chat:
            return False
        current_tab = str(core._session_tabs.get(sid_param, "") or "auto").strip()
        return (
            current_tab == tab_id
            and not client_closed.is_set()
            and not ws.closed
        )

    async def emit_action_result(action_id: str, result: dict) -> None:
        await emit(
            {
                "type": "preview.action.result",
                "action_id": action_id,
                "ok": bool(result.get("ok")),
                "reason": str(result.get("reason", "action-failed"))[:160],
                "navigated": bool(result.get("navigated")),
                "mirror_id": str(mirror_state.get("mirror_id", "")),
                "capture_epoch": str(
                    result.get("captureEpoch")
                    or mirror_state.get("capture_epoch", "")
                ),
                "document_seq": int(mirror_state.get("document_seq", 0)),
                "current_seq": int(
                    result.get("currentSeq", mirror_state.get("document_seq", 0))
                ),
                "action_kind": str(result.get("actionKind", ""))[:32],
                "target_id": str(result.get("targetId", ""))[:64],
                **(
                    {"x": result["x"]}
                    if isinstance(result.get("x"), (int, float))
                    and not isinstance(result.get("x"), bool)
                    else {}
                ),
                **(
                    {"y": result["y"]}
                    if isinstance(result.get("y"), (int, float))
                    and not isinstance(result.get("y"), bool)
                    else {}
                ),
            }
        )

    async def stop_action_worker() -> None:
        if action_worker_task is None:
            return
        if not action_worker_task.done():
            action_worker_task.cancel()
        try:
            await action_worker_task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(
                f"[preview-action] sid={sid_param} worker failed: {exc!r}",
                flush=True,
            )

    if semantic_requested and alive:
        # Prefer the semantic transport synchronized from mirror-demo PR #2.
        # Actions are validated here, bound to this exact authorized target,
        # and serialized with capture and /web/cmd CDP operations.
        from web_app.semantic_mirror import (
            execute_semantic_action,
            stream_semantic_mirror,
        )

        async def run_action_worker() -> None:
            assert action_queue is not None
            while True:
                payload = await action_queue.get()
                now = time.monotonic()
                for old_action_id, created_at in list(seen_action_ids.items()):
                    if now - created_at > 120:
                        seen_action_ids.pop(old_action_id, None)
                for old_action_id, pending in list(pending_confirmations.items()):
                    if now > float(pending.get("expires_at", 0)):
                        pending_confirmations.pop(old_action_id, None)

                if not preview_is_current():
                    await emit_action_result(
                        str(payload.get("action_id", "invalid"))[:128],
                        {"ok": False, "reason": "preview-superseded"},
                    )
                    continue

                if payload.get("type") == "preview.action.confirm":
                    action_id = str(payload.get("action_id", "") or "")
                    token = str(payload.get("confirmation_token", "") or "")
                    pending = pending_confirmations.get(action_id)
                    if (
                        not _CHAT_PREVIEW_ACTION_ID_RE.fullmatch(action_id)
                        or not _CHAT_PREVIEW_CONFIRM_TOKEN_RE.fullmatch(token)
                        or pending is None
                        or now > float(pending.get("expires_at", 0))
                        or not hmac.compare_digest(token, str(pending.get("token", "")))
                    ):
                        await emit_action_result(
                            action_id[:128] or "invalid",
                            {"ok": False, "reason": "invalid-confirmation"},
                        )
                        continue
                    pending_confirmations.pop(action_id, None)
                    if (
                        pending.get("mirror_id") != mirror_state.get("mirror_id")
                        or pending.get("capture_epoch")
                        != mirror_state.get("capture_epoch")
                        or int(pending.get("document_seq", 0))
                        > int(mirror_state.get("document_seq", 0))
                    ):
                        await emit_action_result(
                            action_id,
                            {
                                "ok": False,
                                "reason": "stale-document",
                                "actionKind": pending["action"].get("kind", ""),
                                "targetId": pending["action"].get("targetId", ""),
                            },
                        )
                        continue
                    try:
                        result = await execute_semantic_action(
                            agent_id,
                            tab_id,
                            pending["action"],
                            expected_seq=int(pending["document_seq"]),
                            expected_epoch=str(pending["capture_epoch"]),
                            confirmed=True,
                            relay_host=relay_host,
                            relay_port=relay_port,
                            operation_lock=source_lock,
                            mirror_key=mirror_key,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(
                            f"[preview-action] sid={sid_param} confirm failed: {exc!r}",
                            flush=True,
                        )
                        result = {"ok": False, "reason": "action-failed"}
                    result.setdefault("actionKind", pending["action"].get("kind", ""))
                    result.setdefault("targetId", pending["action"].get("targetId", ""))
                    await emit_action_result(action_id, result)
                    continue

                try:
                    action_id, mirror_id, capture_epoch, document_seq, action, label = (
                        _parse_chat_preview_action(payload)
                    )
                except ValueError as exc:
                    await emit_action_result(
                        str(payload.get("action_id", "invalid"))[:128],
                        {"ok": False, "reason": str(exc)},
                    )
                    continue
                if action_id in seen_action_ids:
                    await emit_action_result(
                        action_id,
                        {"ok": False, "reason": "duplicate-action"},
                    )
                    continue
                seen_action_ids[action_id] = now
                if (
                    not mirror_state.get("ready")
                    or mirror_id != mirror_state.get("mirror_id")
                    or capture_epoch != mirror_state.get("capture_epoch")
                    or document_seq > int(mirror_state.get("document_seq", 0))
                    or (
                        action.get("kind") != "scroll"
                        and document_seq != int(mirror_state.get("document_seq", 0))
                    )
                ):
                    await emit_action_result(
                        action_id,
                        {
                            "ok": False,
                            "reason": "stale-document",
                            "actionKind": action.get("kind", ""),
                            "targetId": action.get("targetId", ""),
                        },
                    )
                    continue
                try:
                    result = await execute_semantic_action(
                        agent_id,
                        tab_id,
                        action,
                        expected_seq=document_seq,
                        expected_epoch=capture_epoch,
                        relay_host=relay_host,
                        relay_port=relay_port,
                        operation_lock=source_lock,
                        mirror_key=mirror_key,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    print(
                        f"[preview-action] sid={sid_param} action failed: {exc!r}",
                        flush=True,
                    )
                    result = {"ok": False, "reason": "action-failed"}

                result.setdefault("actionKind", action.get("kind", ""))
                result.setdefault("targetId", action.get("targetId", ""))

                if result.get("reason") == "confirmation-required":
                    token = secrets.token_urlsafe(24)
                    pending_confirmations[action_id] = {
                        "token": token,
                        "action": action,
                        "mirror_id": mirror_id,
                        "capture_epoch": capture_epoch,
                        "document_seq": document_seq,
                        "expires_at": time.monotonic() + _CHAT_PREVIEW_CONFIRM_TTL_S,
                    }
                    await emit(
                        {
                            "type": "preview.action.confirmation_required",
                            "action_id": action_id,
                            "confirmation_token": token,
                            "label": label or "this control",
                            "kind": action.get("kind", "click"),
                            "expires_in": int(_CHAT_PREVIEW_CONFIRM_TTL_S),
                        }
                    )
                    continue
                await emit_action_result(action_id, result)

        action_worker_task = asyncio.create_task(run_action_worker())

        def semantic_target_changed() -> bool:
            current_tab = str(core._session_tabs.get(sid_param, "") or "auto").strip()
            return (
                client_closed.is_set()
                or ws.closed
                or current_tab != tab_id
                or not preview_is_current()
            )

        semantic_seq = 0
        try:
            async for mirror_event in stream_semantic_mirror(
                agent_id,
                tab_id,
                relay_host=relay_host,
                relay_port=relay_port,
                stop_requested=semantic_target_changed,
                operation_lock=source_lock,
                mirror_key=mirror_key,
                salient_style_projection=salient_style_projection,
            ):
                semantic_seq += 1
                if mirror_event["type"] == "snapshot":
                    mirror_state["ready"] = True
                    mirror_state["mirror_id"] = uuid.uuid4().hex
                    mirror_state["capture_epoch"] = str(
                        mirror_event["snapshot"].get("captureEpoch", "")
                    )
                    mirror_state["document_seq"] = 0
                    pending_confirmations.clear()
                    alive = await emit(
                        {
                            "type": "preview.semantic.snapshot",
                            "snapshot": mirror_event["snapshot"],
                            "resync": mirror_event["resync"],
                            "seq": semantic_seq,
                            "mirror_id": mirror_state["mirror_id"],
                            "capture_epoch": mirror_state["capture_epoch"],
                            "document_seq": 0,
                        }
                    )
                else:
                    next_document_seq = int(
                        mirror_event["patch"].get(
                            "seq", mirror_state.get("document_seq", 0)
                        )
                    )
                    patch_epoch = str(
                        mirror_event["patch"].get(
                            "captureEpoch", mirror_state.get("capture_epoch", "")
                        )
                    )
                    alive = await emit(
                        {
                            "type": "preview.semantic.patch",
                            "patch": mirror_event["patch"],
                            "seq": semantic_seq,
                            "mirror_id": mirror_state["mirror_id"],
                            "capture_epoch": patch_epoch,
                            "document_seq": next_document_seq,
                        }
                    )
                    if alive:
                        mirror_state["capture_epoch"] = patch_epoch
                        mirror_state["document_seq"] = next_document_seq
                if not alive:
                    break

            current_tab = str(core._session_tabs.get(sid_param, "") or "auto").strip()
            if alive and current_tab != tab_id:
                print(
                    f"[preview-fsm] sid={sid_param} semantic target changed "
                    f"from={tab_id[:12]} to={current_tab[:12]}",
                    flush=True,
                )
                await emit(
                    {
                        "type": "preview.ended",
                        "reason": "tab_changed",
                        "retriable": True,
                        "frame_count": semantic_seq,
                        "from_tab_id": tab_id,
                        "to_tab_id": current_tab,
                    }
                )
            if not ws.closed:
                await ws.close()
            await stop_action_worker()
            await stop_client_watch()
            await _dispose_source_mirror(
                agent_id, tab_id, mirror_key, relay_host, relay_port, source_lock
            )
            print(
                f"[preview-fsm] sid={sid_param} semantic disconnected events={semantic_seq}",
                flush=True,
            )
            _unregister_profile_tab_monitor(
                core,
                agent_id,
                sid_param,
                profile_monitor_token,
            )
            return ws
        except asyncio.CancelledError:
            await stop_action_worker()
            await stop_client_watch()
            await _dispose_source_mirror(
                agent_id, tab_id, mirror_key, relay_host, relay_port, source_lock
            )
            _unregister_profile_tab_monitor(
                core,
                agent_id,
                sid_param,
                profile_monitor_token,
            )
            raise
        except Exception as exc:
            mirror_state["ready"] = False
            pending_confirmations.clear()
            await _dispose_source_mirror(
                agent_id, tab_id, mirror_key, relay_host, relay_port, source_lock
            )
            print(
                f"[preview-fsm] sid={sid_param} semantic unavailable; "
                f"falling back to frames: {exc!r}",
                flush=True,
            )
            alive = await emit(
                {
                    "type": "preview.semantic_unavailable",
                    "reason": "capture_failed",
                }
            )

    try:
        while alive:
            if authenticated_chat:
                current_tab = str(core._session_tabs.get(sid_param, "") or "auto").strip()
                if current_tab != tab_id:
                    print(
                        f"[preview-fsm] sid={sid_param} frame target changed "
                        f"from={tab_id[:12]} to={current_tab[:12]}",
                        flush=True,
                    )
                    await emit(
                        {
                            "type": "preview.ended",
                            "reason": "tab_changed",
                            "retriable": True,
                            "frame_count": frame_seq,
                            "from_tab_id": tab_id,
                            "to_tab_id": current_tab,
                        }
                    )
                    break
            # > MAX (not >=). With MAX=N: we run 1 initial stream + N retry
            # streams = N+1 total stream sessions, and the client sees N
            # "preview.reconnecting" events. The (N+1)th stream session is
            # NOT wasted — it's the Nth retry actually being attempted; we
            # need to run it to know whether it succeeds. After it fails
            # the bottom check skips its emit, the loop returns to the top,
            # and the top guard fires `max_reconnects`. Wall-clock cost
            # at default `stream_timeout=120s` is ~(N+1)*120s, not N*120s.
            if reconnect_attempt > _FIRST_LOOK_PREVIEW_MAX_TRANSPARENT_RECONNECTS:
                print(
                    f"[preview-fsm] sid={sid_param} ended reason=max_reconnects "
                    f"attempts={reconnect_attempt} frames={frame_seq}",
                    flush=True,
                )
                await emit(
                    {
                        "type": "preview.ended",
                        "reason": "max_reconnects",
                        "retriable": False,
                        "frame_count": frame_seq,
                    }
                )
                break

            # One underlying private-core screencast session. Runs until it
            # emits a terminal status, raises, or the iterator finishes.
            terminal_reason: str | None = None
            retriable_terminal: bool = False
            reconnect_due: bool = False

            try:
                async for event in cloud_tools.stream_screencast(
                    agent_id,
                    tab_id,
                    relay_host=relay_host,
                    relay_port=relay_port,
                    width=width,
                    height=height,
                    # JPEG quality 70: visibly sharper than the previous 30
                    # on both the Chrome push path and the poll fallback.
                    # Bandwidth @1fps x 1440x1080 is ~15 KB/s per guest,
                    # negligible at current concurrency. Paired with the
                    # core-private fix that removed the hard `min(..., 20)`
                    # cap in _poll_screenshot (which was silently clamping
                    # the poll path's quality below what the caller asked
                    # for). Without that core fix this bump would only
                    # affect the Chrome push path.
                    quality=70,
                    image_format="jpeg",
                    every_nth_frame=1,
                    # Bumped 900 → 5000 so the transparent reconnect
                    # triggered by the engine's max_frames status fires
                    # much less often during long guest runs. With the
                    # 1-fps poll floor, 900 frames = 15 min per logical
                    # stream before a (brief) reattach; Chrome push
                    # frames during fast animation can push the count
                    # even higher, so the old 900 cap could fire
                    # mid-page on a single fast-loading e-commerce
                    # site. 5000 frames = ~83 minutes at 1 fps, well
                    # beyond any realistic guest run.
                    max_frames=5000,
                    stream_timeout=_FIRST_LOOK_PREVIEW_STREAM_IDLE_TIMEOUT_S,
                ):
                    if ws.closed:
                        alive = False
                        break
                    if authenticated_chat:
                        current_tab = str(core._session_tabs.get(sid_param, "") or "auto").strip()
                        if current_tab != tab_id:
                            print(
                                f"[preview-fsm] sid={sid_param} frame target changed "
                                f"from={tab_id[:12]} to={current_tab[:12]}",
                                flush=True,
                            )
                            terminal_reason = "tab_changed"
                            retriable_terminal = True
                            break

                    evt_type = event.get("type")
                    if evt_type == "frame":
                        frame_seq += 1
                        alive = await emit(
                            {
                                "type": "preview.frame",
                                "mime": event.get("mime", "image/jpeg"),
                                "data": event.get("data", ""),
                                "seq": frame_seq,
                            }
                        )
                        if not alive:
                            break
                        continue

                    if evt_type == "status":
                        # Translate private-core's legacy status reasons into
                        # either a transparent reconnect or a terminal end.
                        # Default to "fatal" (NOT "ended") so the literal
                        # value we emit is always one of the documented
                        # protocol reasons (slow_client|max_reconnects|fatal).
                        # The client switch has no case for "ended" and would
                        # silently swallow it.
                        raw_reason = str(event.get("reason") or "").strip()
                        if not raw_reason:
                            print(
                                f"[preview-fsm] sid={sid_param} status event "
                                f"missing reason; treating as fatal",
                                flush=True,
                            )
                        reason = raw_reason or "fatal"
                        if reason in ("stream_timeout", "max_frames"):
                            reconnect_due = True
                        else:
                            terminal_reason = reason
                            # slow_client is the only status-based reason a
                            # fresh WS might recover from (backpressure may
                            # have cleared by the time the client retries).
                            retriable_terminal = reason == "slow_client"
                        break

                    # Unknown event types from private-core are ignored.
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    f"[preview-fsm] sid={sid_param} underlying stream error: {exc!r}",
                    flush=True,
                )
                # Network / relay / private-core fault. Treat as terminal but
                # retriable so the UI can attempt a fresh WS if the run is
                # still active.
                terminal_reason = "fatal"
                retriable_terminal = True

            if not alive:
                print(
                    f"[preview-fsm] sid={sid_param} client WS closed mid-stream "
                    f"frames={frame_seq}",
                    flush=True,
                )
                break

            if reconnect_due:
                reconnect_attempt += 1
                # > MAX (matches the top-of-loop guard). The (N+1)th
                # reconnect_due fires after we've already run our Nth
                # retry stream session, so we suppress the (N+1)th
                # reconnecting event and let the next iteration's top
                # guard emit max_reconnects instead.
                if reconnect_attempt > _FIRST_LOOK_PREVIEW_MAX_TRANSPARENT_RECONNECTS:
                    # Will be caught at the top of the next loop iteration
                    # and turned into a preview.ended(max_reconnects).
                    continue
                print(
                    f"[preview-fsm] sid={sid_param} transparent reconnect "
                    f"attempt={reconnect_attempt} frames_so_far={frame_seq}",
                    flush=True,
                )
                alive = await emit(
                    {
                        "type": "preview.reconnecting",
                        "attempt": reconnect_attempt,
                    }
                )
                if not alive:
                    break
                await asyncio.sleep(_FIRST_LOOK_PREVIEW_RECONNECT_BACKOFF_S)
                continue

            if terminal_reason is not None:
                print(
                    f"[preview-fsm] sid={sid_param} ended reason={terminal_reason} "
                    f"retriable={retriable_terminal} frames={frame_seq}",
                    flush=True,
                )
                await emit(
                    {
                        "type": "preview.ended",
                        "reason": terminal_reason,
                        "retriable": retriable_terminal,
                        "frame_count": frame_seq,
                    }
                )
                break

            # Iterator exhausted with no status and no error. That only tells
            # us the screencast transport ended; it does NOT tell us the run
            # finished. Treat it as a reconnect-worthy transport loss.
            reconnect_attempt += 1
            if reconnect_attempt > _FIRST_LOOK_PREVIEW_MAX_TRANSPARENT_RECONNECTS:
                continue
            print(
                f"[preview-fsm] sid={sid_param} iterator exhausted; "
                f"reconnecting attempt={reconnect_attempt} frames_so_far={frame_seq}",
                flush=True,
            )
            alive = await emit(
                {
                    "type": "preview.reconnecting",
                    "attempt": reconnect_attempt,
                }
            )
            if not alive:
                break
            await asyncio.sleep(_FIRST_LOOK_PREVIEW_RECONNECT_BACKOFF_S)
    finally:
        if not ws.closed:
            await ws.close()
        await stop_action_worker()
        await stop_client_watch()
        _unregister_profile_tab_monitor(
            core,
            agent_id,
            sid_param,
            profile_monitor_token,
        )
        print(
            f"[preview-fsm] sid={sid_param} disconnected frames={frame_seq}",
            flush=True,
        )

    return ws


async def handle_first_look_preview_ws(request: web.Request) -> web.StreamResponse:
    """GET /web/first-look/preview/ws — guest preview state machine."""
    return await _handle_preview_ws(request, authenticated_chat=False)


async def handle_chat_preview_ws(request: web.Request) -> web.StreamResponse:
    """GET /web/chat/preview/ws — interactive semantic view of the chat browser."""
    return await _handle_preview_ws(request, authenticated_chat=True)


async def check_relay_agent(agent_id: str) -> bool:
    """Quick check if an agent is connected to the relay via HTTP API."""
    core = _core()
    relay_host, relay_port = core._parse_relay()
    scheme = "https" if relay_port == 443 else "http"
    if relay_port in (443, 80):
        url = f"{scheme}://{relay_host}/api/agents"
    else:
        url = f"{scheme}://{relay_host}:{relay_port}/api/agents"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, timeout=3, headers=core._relay_auth_headers())
            if resp.is_success:
                agents = resp.json()
                return any(a.get("agent_id") == agent_id for a in agents)
    except Exception:
        pass

    # Fallback: try WS connect
    import websockets

    try:
        async with websockets.connect(
            core._relay_cdp_url(agent_id, "auto"),
            open_timeout=3,
            additional_headers=core._relay_auth_headers() or None,
        ) as ws:
            try:
                # A connected agent leaves the CDP socket idle until the client sends.
                # Immediate close means the relay accepted the handshake but rejected
                # this agent/auth, so do not count the bridge as online.
                await asyncio.wait_for(ws.recv(), timeout=0.25)
            except asyncio.TimeoutError:
                await ws.close()
                return True
            except websockets.exceptions.ConnectionClosed:
                return False
            await ws.close()
            return True
    except Exception:
        return False


def normalize_bridge_profile(raw: object) -> str:
    """Normalize a relay bridge profile name the same way the local bridge does."""
    profile = str(raw or "").strip() or "default"
    profile = profile.replace(" ", "_").replace(".", "_")
    profile = re.sub(r"[^a-zA-Z0-9_-]", "", profile)[:32]
    return profile or "default"


def bridge_agent_id_for_profile(auth_info: dict, profile: object = "default") -> str:
    """Return the relay agent id for this user's browser bridge profile."""
    base = str(auth_info.get("agent_id", "") or "").strip()
    if not base:
        return ""
    normalized = normalize_bridge_profile(profile)
    return base if normalized == "default" else f"{base}-{normalized}"


def _profile_from_bridge_agent_id(auth_info: dict, agent_id: str) -> str:
    base = str(auth_info.get("agent_id", "") or "").strip()
    aid = str(agent_id or "").strip()
    if not base or aid == base:
        return "default"
    prefix = f"{base}-"
    if aid.startswith(prefix):
        return normalize_bridge_profile(aid[len(prefix):])
    return "default"


def _is_bridge_agent_for_auth(auth_info: dict, agent_id: str) -> bool:
    base = str(auth_info.get("agent_id", "") or "").strip()
    aid = str(agent_id or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", aid):
        return False
    return bool(base and (aid == base or aid.startswith(f"{base}-")))


async def list_relay_agents_for_auth(auth_info: dict) -> list[dict]:
    """Return relay-connected bridge agents owned by the authenticated user."""
    key = str(auth_info.get("key", "") or "").strip()
    if not key:
        return []
    core = _core()
    relay_host, relay_port = core._parse_relay()
    scheme = "https" if relay_port == 443 else "http"
    if relay_port in (443, 80):
        url = f"{scheme}://{relay_host}/api/agents"
    else:
        url = f"{scheme}://{relay_host}:{relay_port}/api/agents"
    agents = []
    timeout = httpx.Timeout(connect=2.0, read=3.0, write=3.0, pool=2.0)
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                )
            if not resp.is_success:
                return []
            agents = resp.json()
            break
        except Exception:
            if attempt == 1:
                return []
            await asyncio.sleep(0.1)
    if not isinstance(agents, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        aid = str(agent.get("agent_id", "") or "").strip()
        if not _is_bridge_agent_for_auth(auth_info, aid) or aid in seen:
            continue
        profile = normalize_bridge_profile(
            agent.get("profile") or _profile_from_bridge_agent_id(auth_info, aid)
        )
        seen.add(aid)
        out.append({"agent_id": aid, "profile": profile, "connected": True})
    out.sort(key=lambda a: (a.get("profile") != "default", a.get("profile", ""), a.get("agent_id", "")))
    return out


async def resolve_bridge_agent(
    auth_info: dict,
    preferred_profile: object | None = None,
    preferred_agent_id: str = "",
) -> dict:
    """Resolve the browser bridge independently from the account-scoped chat agent."""
    core = _core()
    base_agent_id = str(auth_info.get("agent_id", "") or "").strip()
    local_caps = core._chat_agent_caps.get(base_agent_id, {}) if base_agent_id else {}
    explicit_profile = preferred_profile is not None
    raw_profile = preferred_profile
    if raw_profile is None:
        raw_profile = local_caps.get("bridge_profile") or ""
        explicit_profile = bool(raw_profile)
    requested_agent = str(preferred_agent_id or "").strip()

    if requested_agent and _is_bridge_agent_for_auth(auth_info, requested_agent):
        profile = _profile_from_bridge_agent_id(auth_info, requested_agent)
        expected_agent_id = requested_agent
        explicit_profile = True
    else:
        profile = normalize_bridge_profile(raw_profile)
        expected_agent_id = bridge_agent_id_for_profile(auth_info, profile)

    resolution_error = False
    try:
        connected = await core._check_relay_agent(expected_agent_id) if expected_agent_id else False
    except Exception:
        connected = False
        resolution_error = True
    available: list[dict] = []
    if not connected:
        try:
            agents = await core._list_relay_agents_for_auth(auth_info)
        except Exception:
            agents = []
            resolution_error = True
        available = [a for a in agents if _is_bridge_agent_for_auth(auth_info, a.get("agent_id", ""))]
    by_id = {a["agent_id"]: a for a in available if a.get("agent_id")}

    if expected_agent_id in by_id:
        connected = True
        profile = normalize_bridge_profile(by_id[expected_agent_id].get("profile", profile))
    elif not explicit_profile and available:
        default_agent = base_agent_id
        selected = by_id.get(default_agent)
        if selected is None and len(available) == 1:
            selected = available[0]
        if selected is not None:
            expected_agent_id = selected["agent_id"]
            profile = normalize_bridge_profile(selected.get("profile", "default"))
            connected = True

    selection_required = (
        not explicit_profile
        and not connected
        and len(available) > 1
        and expected_agent_id not in by_id
    )
    status_reason = "online" if connected else ("resolution_error" if resolution_error else "offline")
    if selection_required:
        status_reason = "profile_required"
    elif explicit_profile and not connected and profile != "default" and not resolution_error:
        status_reason = "profile_offline"

    return {
        "bridge_agent_id": expected_agent_id,
        "active_bridge_agent_id": expected_agent_id,
        "bridge_profile": profile,
        "active_bridge_profile": profile,
        "bridge_connected": connected,
        "bridge_configured": bool(expected_agent_id),
        "available_bridge_profiles": available,
        "bridge_selection_required": selection_required,
        "bridge_status_reason": status_reason,
    }


def resolve_chat_agent_id(auth_info: dict, model: str) -> str:
    """Return the chat agent_id for the given model + authenticated user."""
    core = _core()
    h = auth_info["key_hash"]
    if model and model.startswith("gemini"):
        return f"gemini-{h}"
    if core._is_claude_sdk_model(model):
        return f"claudesdk-{h}"
    if core._is_codex_sdk_model(model):
        return f"codexsdk-{h}"
    if core._is_codex_cli_model(model):
        # Codex CLI runs on the user's local CLI agent, same lane as Claude CLI.
        return auth_info["agent_id"]
    if core._is_opencode_cli_model(model):
        # OpenCode CLI runs on the user's local CLI agent, same lane as Claude CLI.
        return auth_info["agent_id"]
    return auth_info["agent_id"]  # claude-{hash}


async def agent_request(agent_id: str, msg: dict, timeout: float = 10) -> dict | None:
    """Send a request to the agent WS and wait for a response."""
    core = _core()
    ws = core._chat_agents.get(agent_id)
    if ws is None or ws.closed:
        return None
    req_id = uuid.uuid4().hex[:8]
    msg["req_id"] = req_id
    q: asyncio.Queue = asyncio.Queue()
    core._agent_req_queues[req_id] = q
    try:
        await ws.send_json(msg)
        return await asyncio.wait_for(q.get(), timeout=timeout)
    except (asyncio.TimeoutError, Exception):
        return None
    finally:
        core._agent_req_queues.pop(req_id, None)


def _hosted_local_archive_id(user_id: str, source_id: str) -> str:
    """Derive a stable, opaque filename for a hosted archive on the device."""
    digest = hashlib.sha256(
        f"session\0{user_id}\0{source_id}".encode()
    ).hexdigest()[:32]
    return f"hosted-{digest}"


def _local_archive_owner_key(user_id: str) -> str:
    """Hash the authenticated account ID; never persist or send its raw token."""
    return hashlib.sha256(f"workspace-archive-owner\0{user_id}".encode()).hexdigest()


async def _store_archive_on_local_agent(
    agent_id: str,
    user_id: str,
    payload: dict,
    *,
    timeout: float = 30,
) -> dict:
    """Require the connected local agent to durably acknowledge an archive."""
    try:
        encoded = json.dumps(
            payload, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return {"ok": False, "error": "invalid_archive"}
    if len(encoded) > MAX_LOCAL_ARCHIVE_TRANSFER_BYTES:
        return {"ok": False, "error": "archive_too_large"}
    response = await agent_request(
        agent_id,
        {
            "type": "store_hosted_archive",
            "owner_key": _local_archive_owner_key(user_id),
            "payload": payload,
        },
        timeout=timeout,
    )
    if not isinstance(response, dict):
        return {"ok": False, "error": "local_agent_offline"}
    if (
        response.get("type") != "store_hosted_archive_ok"
        or response.get("ok") is not True
        or response.get("archive_id") != payload.get("archive_id")
    ):
        return {
            "ok": False,
            "error": str(response.get("error") or "local_archive_save_failed"),
        }
    return {"ok": True, "archive_id": response["archive_id"]}


async def _archive_hosted_session_locally(
    core,
    user_id: str,
    agent_id: str,
    session_id: str,
    *,
    slot: int,
    model_id: str = "",
) -> tuple[bool, str]:
    """Snapshot an active hosted session to the user's local archive store."""
    local_archive_id = _hosted_local_archive_id(user_id, session_id)
    payload = _hosted_repo().build_archive_payload(
        session_id,
        slot=slot,
        model_id=model_id,
        archive_id=local_archive_id,
    )
    if payload is None:
        return True, ""
    saved = await _store_archive_on_local_agent(agent_id, user_id, payload)
    if not saved.get("ok"):
        log.warning(
            "[chat] local archive save not acknowledged for session %s: %s",
            session_id,
            saved.get("error", "unknown"),
        )
        return False, str(saved.get("error") or "local_archive_save_failed")
    return True, ""


async def _migrate_legacy_hosted_archives(
    user_id: str,
    agent_id: str,
) -> tuple[bool, str]:
    """Move legacy hosted archive files to local storage after durable ACKs."""
    repo = _hosted_repo()
    for summary in repo.list_archives(user_id, limit=10_000):
        source_archive_id = str(summary.get("archive_id") or summary.get("id") or "")
        if not source_archive_id:
            continue
        payload = repo.read_archive_payload(user_id, source_archive_id)
        if payload is None:
            log.error(
                "[chat] refusing to remove unreadable legacy hosted archive %s",
                source_archive_id,
            )
            return False, "legacy_archive_invalid"
        if (
            payload.get("schema_version") != SESSION_SCHEMA_VERSION
            or validate_visible_transcript(payload.get("transcript")) is None
        ):
            transcript = visible_transcript_from_payload(payload)
            if not transcript:
                log.error(
                    "[chat] refusing to migrate legacy hosted archive without visible transcript"
                )
                return False, "legacy_archive_invalid"
            payload = dict(payload)
            payload["schema_version"] = SESSION_SCHEMA_VERSION
            payload["transcript"] = transcript
            payload["message_count"] = len(transcript)
        if not payload.get("preview"):
            for message in payload.get("transcript", []):
                if message.get("role") == "user":
                    payload["preview"] = re.sub(
                        r"\s+", " ", str(message.get("content", "")).strip()
                    )[:80]
                    break
        # Preserve the legacy ID so a page left open across the rollout can
        # still restore/delete the same item after migration.
        local_archive_id = source_archive_id
        payload = dict(payload)
        payload["archive_id"] = local_archive_id
        payload["source_archive_id"] = source_archive_id
        payload.setdefault("model_id", "")
        saved = await _store_archive_on_local_agent(agent_id, user_id, payload)
        if not saved.get("ok"):
            return False, str(saved.get("error") or "local_archive_save_failed")
        # Server copy is removed only after the local agent confirms its
        # atomic write. A retried migration uses the same stable local ID.
        if not repo.delete_archive(user_id, source_archive_id):
            log.warning(
                "[chat] local copy saved but legacy hosted archive cleanup is pending: %s",
                source_archive_id,
            )
    return True, ""


async def _agent_request_after_reconnect(
    agent_id: str, msg: dict, *, timeout: float = 10, retry_delay: float = 1.0
) -> dict | None:
    """Wait through an initial reconnect window without replaying ambiguous requests."""
    core = _core()
    ws = core._chat_agents.get(agent_id)
    if ws is None or ws.closed:
        await asyncio.sleep(retry_delay)
        ws = core._chat_agents.get(agent_id)
        if ws is None or ws.closed:
            return None
    return await agent_request(agent_id, dict(msg), timeout=timeout)


async def handle_chat_status(request: web.Request) -> web.Response:
    """GET /web/chat/status — check if user's agent is connected."""
    core = _core()
    if request.query.get("first_look_guest") == "1":
        guest_auth, guest_id, _ = core._first_look_guest_auth(request)
        gws = core._chat_agents.get(core.TRIAL_AGENT_ID)
        chat_connected = bool(core.TRIAL_AGENT_ID) and gws is not None and not gws.closed
        bridge_connected = False
        if core.HEADLESS_AGENT_ID:
            try:
                bridge_connected = await core._check_relay_agent(core.HEADLESS_AGENT_ID)
            except Exception as e:
                log.warning(
                    "[chat-status] first-look bridge probe failed (agent=%s): %s",
                    core.HEADLESS_AGENT_ID,
                    e,
                )
        connected = chat_connected and bridge_connected
        guest_resp = web.json_response(
            {
                "connected": connected,
                "agent_id": guest_auth.get("agent_id", ""),
                "chat_connected": chat_connected,
                "chat_agent_id": core.TRIAL_AGENT_ID or "",
                "bridge_connected": bridge_connected,
                "bridge_agent_id": core.HEADLESS_AGENT_ID or "",
                "bridge_configured": bool(core.HEADLESS_AGENT_ID),
                "guest": True,
            },
        )
        core._attach_first_look_guest_cookies(guest_resp, request, guest_id)
        return guest_resp
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    try:
        bridge_info = await core._resolve_bridge_agent(
            auth_info,
            request.query.get("bridge_profile") if "bridge_profile" in request.query else None,
        )
    except Exception as e:
        log.warning("[chat-status] bridge resolution failed: %s", e)
        fallback_agent = auth_info.get("agent_id", "")
        bridge_info = {
            "bridge_agent_id": fallback_agent,
            "active_bridge_agent_id": fallback_agent,
            "bridge_profile": "default",
            "active_bridge_profile": "default",
            "bridge_connected": False,
            "bridge_configured": bool(fallback_agent),
            "available_bridge_profiles": [],
            "bridge_selection_required": False,
            "bridge_status_reason": "resolution_error",
        }
    bridge_agent_id = bridge_info.get("bridge_agent_id", "")
    agent_id = auth_info.get("agent_id", "")
    ws = core._chat_agents.get(agent_id)
    chat_connected = ws is not None and not ws.closed
    connected = chat_connected
    chat_only = request.query.get("chat_only") == "1"
    bridge_connected = bool(bridge_info.get("bridge_connected"))
    context = discovery.workspace_context(core, request, auth_info, bridge_info)
    if context:
        event = "workspace_bridge_online" if bridge_connected else "workspace_bridge_offline"
        core._track_event(request, event, **context, dedupe_ttl_s=300)
    if not connected and agent_id and not chat_only:
        connected = bridge_connected

    model_hint = request.query.get("model", "")
    if core._is_pending_user(auth_info) and model_hint and not core._is_openrouter_model(model_hint):
        return core._pending_limited_response()

    # --- OpenRouter (hosted trial) status ---
    # When the model hint is an OpenRouter model, report the hosted trial
    # worker and bridge independently.  The local chat agent is irrelevant.
    if core._is_openrouter_model(model_hint):
        or_ws = core._chat_agents.get(core.TRIAL_AGENT_ID) if core.TRIAL_AGENT_ID else None
        or_chat_connected = or_ws is not None and not or_ws.closed
        local_client_agent_id = auth_info.get("agent_id", "")
        local_client_ws = (
            core._chat_agents.get(local_client_agent_id)
            if local_client_agent_id
            else None
        )
        local_client_connected = (
            local_client_ws is not None and not local_client_ws.closed
        )
        response = {
            "connected": or_chat_connected and bridge_connected,
            "agent_id": core.TRIAL_AGENT_ID or "",
            "chat_connected": or_chat_connected,
            "chat_agent_id": core.TRIAL_AGENT_ID or "",
            "bridge_connected": bridge_connected,
            "bridge_agent_id": bridge_agent_id,
            "active_bridge_agent_id": bridge_info.get("active_bridge_agent_id", bridge_agent_id),
            "bridge_profile": bridge_info.get("bridge_profile", "default"),
            "active_bridge_profile": bridge_info.get("active_bridge_profile", "default"),
            "available_bridge_profiles": bridge_info.get("available_bridge_profiles", []),
            "bridge_selection_required": bool(bridge_info.get("bridge_selection_required")),
            "bridge_status_reason": bridge_info.get("bridge_status_reason", "offline"),
            "bridge_configured": bool(bridge_info.get("bridge_configured")),
            "client_agent_id": local_client_agent_id,
            "client_connected": local_client_connected,
            "trial": True,
        }
        response.update(
            _client_version_status(
                core._chat_agent_caps.get(local_client_agent_id, {})
            )
        )
        return web.json_response(response)

    wants_gemini = request.query.get("gemini") == "1"
    wants_codex = (
        request.query.get("codex") == "1"
        or core._is_codex_cli_model(model_hint)
        or core._is_codex_sdk_model(model_hint)
    )
    wants_opencode = request.query.get("opencode") == "1" or core._is_opencode_cli_model(model_hint)
    wants_claude_sdk = core._is_claude_sdk_model(model_hint) or request.query.get("claude_sdk") == "1"

    gemini_connected = False
    if wants_gemini:
        gemini_id = f"gemini-{auth_info['key_hash']}"
        proc = core._gemini_procs.get(gemini_id)
        if not proc or proc.poll() is not None:
            import signup_agent

            user_id = auth_info.get("user_id", "")
            gemini_key = signup_agent.get_provider_key(user_id, "gemini") if user_id else None
            if gemini_key:
                core._spawn_gemini_agent(user_id, auth_info["key"], gemini_key)
        gws = core._chat_agents.get(gemini_id)
        gemini_connected = gws is not None and not gws.closed

    codex_connected = False
    codex_agent_id = ""
    codex_cli_supported = True
    if wants_codex:
        import signup_agent

        user_id = auth_info.get("user_id", "")
        key_hash = auth_info["key_hash"]

        sdk_key = signup_agent.get_provider_key(user_id, "codex-sdk") if user_id else None
        cli_key = signup_agent.get_provider_key(user_id, "codex-cli") if user_id else None
        prefer_cli = core._is_codex_cli_model(model_hint)

        if prefer_cli:
            codex_agent_id = auth_info.get("agent_id", "")
            cws = core._chat_agents.get(codex_agent_id)
            codex_chat_connected = cws is not None and not cws.closed
            codex_connected = codex_chat_connected
            if not codex_connected and codex_agent_id and not chat_only:
                codex_connected = await core._check_relay_agent(codex_agent_id)
            caps = core._chat_agent_caps.get(codex_agent_id, {})
            codex_cli_supported = bool(caps.get("codex_cli"))
            if codex_connected and not codex_cli_supported:
                codex_connected = False
        else:
            codex_key = sdk_key or cli_key
            if codex_key:
                codex_agent_id = f"codexsdk-{key_hash}"
                proc = core._codex_sdk_procs.get(codex_agent_id)
                if not proc or proc.poll() is not None:
                    core._spawn_codex_sdk_agent(user_id, auth_info["key"], codex_key)

        if codex_agent_id and not prefer_cli:
            cws = core._chat_agents.get(codex_agent_id)
            codex_connected = cws is not None and not cws.closed
        if prefer_cli:
            chat_connected = codex_chat_connected
            connected = codex_connected
            agent_id = codex_agent_id

    opencode_connected = False
    opencode_agent_id = ""
    opencode_cli_supported = True
    opencode_models: list[str] = []
    if wants_opencode:
        opencode_agent_id = auth_info.get("agent_id", "")
        ows = core._chat_agents.get(opencode_agent_id)
        opencode_chat_connected = ows is not None and not ows.closed
        opencode_connected = opencode_chat_connected
        if not opencode_connected and opencode_agent_id and not chat_only:
            opencode_connected = await core._check_relay_agent(opencode_agent_id)
        caps = core._chat_agent_caps.get(opencode_agent_id, {})
        opencode_cli_supported = bool(caps.get("opencode_cli")) if caps else True
        raw_models = caps.get("opencode_models") if isinstance(caps, dict) else []
        if isinstance(raw_models, list):
            seen_models = set()
            for raw_model in raw_models:
                model_id = str(raw_model or "").strip()
                if not model_id or model_id in seen_models:
                    continue
                if "/" not in model_id or any(ch.isspace() for ch in model_id):
                    continue
                seen_models.add(model_id)
                opencode_models.append(model_id)
                if len(opencode_models) >= 500:
                    break
        if opencode_connected and not opencode_cli_supported:
            opencode_connected = False
        chat_connected = opencode_chat_connected
        connected = opencode_connected
        agent_id = opencode_agent_id

    claude_sdk_connected = False
    claude_sdk_agent_id = ""
    if wants_claude_sdk:
        import signup_agent

        user_id = auth_info.get("user_id", "")
        key_hash = auth_info["key_hash"]
        claude_key = signup_agent.get_provider_key(user_id, "claude-sdk") if user_id else None
        if claude_key:
            claude_sdk_agent_id = f"claudesdk-{key_hash}"
            proc = core._claude_sdk_procs.get(claude_sdk_agent_id)
            if not proc or proc.poll() is not None:
                core._spawn_claude_sdk_agent(user_id, auth_info["key"], claude_key)
            cws = core._chat_agents.get(claude_sdk_agent_id)
            claude_sdk_connected = cws is not None and not cws.closed

            chat_connected = claude_sdk_connected
            connected = claude_sdk_connected
            agent_id = claude_sdk_agent_id

    mismatch_agent = ""
    if not chat_connected and agent_id:
        user_id = auth_info.get("user_id", "")
        if user_id:
            for other_id, other_uid in core._chat_agent_users.items():
                if other_uid == user_id and other_id != agent_id:
                    other_ws = core._chat_agents.get(other_id)
                    if other_ws and not other_ws.closed:
                        mismatch_agent = other_id
                        break

    local_client_agent_id = auth_info.get("agent_id", "")
    local_client_ws = core._chat_agents.get(local_client_agent_id) if local_client_agent_id else None
    local_client_connected = local_client_ws is not None and not local_client_ws.closed

    resp = {"connected": connected, "agent_id": agent_id}
    resp["chat_connected"] = chat_connected
    resp["chat_agent_id"] = agent_id
    resp["bridge_connected"] = bridge_connected
    resp["bridge_agent_id"] = bridge_agent_id
    resp["active_bridge_agent_id"] = bridge_info.get("active_bridge_agent_id", bridge_agent_id)
    resp["bridge_profile"] = bridge_info.get("bridge_profile", "default")
    resp["active_bridge_profile"] = bridge_info.get("active_bridge_profile", "default")
    resp["available_bridge_profiles"] = bridge_info.get("available_bridge_profiles", [])
    resp["bridge_selection_required"] = bool(bridge_info.get("bridge_selection_required"))
    resp["bridge_status_reason"] = bridge_info.get("bridge_status_reason", "offline")
    resp["bridge_configured"] = bool(bridge_info.get("bridge_configured"))
    resp["client_agent_id"] = local_client_agent_id
    resp["client_connected"] = local_client_connected
    resp.update(_client_version_status(core._chat_agent_caps.get(local_client_agent_id, {})))
    if mismatch_agent:
        resp["mismatch"] = True
        resp["mismatch_agent_id"] = mismatch_agent
    if wants_gemini:
        resp["gemini_agent_id"] = f"gemini-{auth_info['key_hash']}"
        resp["gemini_connected"] = gemini_connected
    if wants_codex:
        resp["codex_agent_id"] = codex_agent_id
        resp["codex_connected"] = codex_connected
        if core._is_codex_cli_model(model_hint):
            resp["codex_cli_supported"] = codex_cli_supported
    if wants_opencode:
        resp["opencode_agent_id"] = opencode_agent_id
        resp["opencode_connected"] = opencode_connected
        resp["opencode_cli_supported"] = opencode_cli_supported
        resp["opencode_models"] = opencode_models
    if wants_claude_sdk:
        resp["claude_sdk_agent_id"] = claude_sdk_agent_id
        resp["claude_sdk_connected"] = claude_sdk_connected
    return web.json_response(resp)


async def handle_chat_update_client(request: web.Request) -> web.Response:
    """POST /web/chat/update-client — ask the local client package to self-update."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)

    agent_id = str(auth_info.get("agent_id", "") or "").strip()
    if not agent_id:
        return web.json_response({"error": "agent_id required"}, status=400)
    ws = core._chat_agents.get(agent_id)
    if ws is None or ws.closed:
        return web.json_response({"error": "Your local client is offline."}, status=503)

    caps = core._chat_agent_caps.get(agent_id, {})
    if not bool(caps.get("remote_update")):
        return web.json_response(
            {
                "error": (
                    "This local client package does not support one-click updates yet. "
                    "Run the installer or update script once manually, then retry."
                )
            },
            status=409,
        )
    version_status = _client_version_status(caps)
    if not bool(version_status.get("client_outdated")):
        return web.json_response(
            {
                "error": "Your local client is already current.",
                "client_version": str(version_status.get("client_version") or "").strip(),
                "server_version": str(version_status.get("server_version") or "").strip(),
            },
            status=409,
        )

    resp = await agent_request(agent_id, {"type": "update_client"}, timeout=4)
    if not resp:
        return web.json_response(
            {"error": "Timed out waiting for the local client to start updating."},
            status=504,
        )
    if resp.get("type") == "update_client_ok":
        return web.json_response(
            {
                "ok": True,
                "status": str(resp.get("status") or "updating"),
                "client_version": str(caps.get("client_version") or "").strip(),
            }
        )
    return web.json_response(
        {"error": str(resp.get("error") or "Local client update failed to start.")},
        status=500,
    )


async def handle_chat_install_research_desk(request: web.Request) -> web.Response:
    """POST /web/chat/install-research-desk — ask the local client to install Research Desk."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)

    agent_id = str(auth_info.get("agent_id", "") or "").strip()
    if not agent_id:
        return web.json_response({"error": "agent_id required"}, status=400)
    ws = core._chat_agents.get(agent_id)
    if ws is None or ws.closed:
        return web.json_response({"error": "Your local client is offline."}, status=503)

    caps = core._chat_agent_caps.get(agent_id, {})
    if not bool(caps.get("remote_research_desk_install")):
        return web.json_response(
            {
                "error": (
                    "This local client package does not support one-click Research Desk install yet. "
                    "Run the Research Desk install steps manually, then retry."
                )
            },
            status=409,
        )
    install_version = _research_desk_install_requires_update(caps)
    if bool(install_version.get("update_required")):
        client_version = str(install_version.get("client_version") or "unknown").strip() or "unknown"
        required_version = str(install_version.get("required_client_version") or _RESEARCH_DESK_INSTALL_MIN_CLIENT_VERSION)
        if bool(install_version.get("update_supported")):
            error = (
                "Your local client is still on {client_version}. Update it to at least {required_version}, "
                "then retry Research Desk install."
            ).format(client_version=client_version, required_version=required_version)
        else:
            error = (
                "Your local client is still on {client_version} and cannot self-update here. "
                "Run the installer or update script until it reaches at least {required_version}, then retry."
            ).format(client_version=client_version, required_version=required_version)
        return web.json_response(
            {
                "error": error,
                "update_required": True,
                "update_supported": bool(install_version.get("update_supported")),
                "client_version": client_version,
                "required_client_version": required_version,
            },
            status=409,
        )

    resp = await agent_request(agent_id, {"type": "install_research_desk"}, timeout=4)
    if not resp:
        return web.json_response(
            {"error": "Timed out waiting for the local client to start the Research Desk install."},
            status=504,
        )
    if resp.get("type") == "install_research_desk_ok":
        return web.json_response(
            {
                "ok": True,
                "status": str(resp.get("status") or "installing"),
                "launcher_prefix": str(resp.get("launcher_prefix") or "python3 -m unchained_pyreplab"),
            }
        )
    return web.json_response(
        {"error": str(resp.get("error") or "Local Research Desk install failed to start.")},
        status=500,
    )


async def handle_chat_history(request: web.Request) -> web.Response:
    """GET /web/chat/history — proxy to agent for local chat history."""
    core = _core()
    guest_mode = False
    guest_id = ""
    if request.query.get("first_look_guest") == "1":
        auth_info, guest_id, _ = core._first_look_guest_auth(request)
        guest_mode = True
    else:
        auth_info = core._authenticate(request)
        if not auth_info:
            return web.json_response({"error": "Not authenticated"}, status=401)
    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")
    model = request.query.get("model", "")
    if not model:
        # Same rule as a turn: the deployment owns the model, so a client that
        # names none must not be routed to a different lane than its turns use.
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if (guest_mode or core._is_pending_user(auth_info))
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    if guest_mode and not core._is_openrouter_model(model):
        model = core._OPENROUTER_TRIAL_DEFAULT_MODEL
    requested_session_id = request.query.get("session_id", "")
    requested_slot = _normalize_chat_slot(request.query.get("slot"))
    chat_agent_id = core._resolve_chat_agent_id(auth_info, model)

    if core._is_openrouter_model(model):
        # Use slot state from hosted repo when available.
        if not guest_mode and user_id:
            state = _hosted_repo().get_slot_state(user_id)
            slot = requested_slot or state.get("active_slot", 1)
            sid_from_state = state["slots"].get(str(slot), "")
            if sid_from_state:
                session_id = sid_from_state
            else:
                session_id = core._resolve_trial_session_id(
                    agent_id, requested_session_id
                )
        else:
            session_id = core._resolve_trial_session_id(
                agent_id, requested_session_id
            )
        msgs, found = core._read_trial_history(session_id)
        payload = {"messages": msgs, "trial": True, "session_id": session_id}
        if not found:
            payload["offline"] = True
        if guest_mode:
            payload["guest"] = True
        history_resp = web.json_response(payload)
        if guest_mode:
            core._attach_first_look_guest_cookies(history_resp, request, guest_id)
        return history_resp

    history_msg = {"type": "get_history", "session_id": requested_session_id}
    if requested_slot is not None:
        history_msg["slot"] = requested_slot
    resp = await core._agent_request(chat_agent_id, history_msg)
    if resp is not None:
        payload = {"messages": resp.get("messages", [])}
        if resp.get("session_id"):
            payload["session_id"] = resp["session_id"]
        return web.json_response(payload)

    session_id = core._resolve_trial_session_id(agent_id, requested_session_id)
    msgs, found = core._read_trial_history(session_id)
    if found:
        return web.json_response({"messages": msgs, "trial": True, "session_id": session_id})
    return web.json_response({"messages": [], "offline": True})


async def handle_chat_new(request: web.Request) -> web.Response:
    """POST /web/chat/new — idempotently reserve a fresh active-lane session."""
    core = _core()
    try:
        body = await request.json()
    except Exception:
        body = {}
    guest_mode = bool(body.get("first_look_guest"))
    guest_id = ""
    guest_quota_count = 0
    if guest_mode:
        auth_info, guest_id, guest_quota_count = core._first_look_guest_auth(request)
    else:
        auth_info = core._authenticate(request)
        if not auth_info:
            return web.json_response({"error": "Not authenticated"}, status=401)
    agent_id = auth_info.get("agent_id", "")

    model = body.get("model", "")
    # A client that names no model is not asking for a different lane — it is
    # asking this server to choose, exactly as /web/chat does for a turn. Without
    # this, a new chat from a client that sends no model falls past the trial
    # transition and looks for a local agent that may not exist.
    if not model:
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if core._is_pending_user(auth_info)
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    if guest_mode and not core._is_openrouter_model(model):
        return web.json_response({"error": "Guest reset requires the shared demo model"}, status=400)
    requested_session_id = body.get("session_id", "")
    requested_slot = _normalize_chat_slot(body.get("slot"))
    chat_agent_id = core._resolve_chat_agent_id(auth_info, model)
    if core._is_openrouter_model(model):
        if guest_mode:
            request_id = str(body.get("request_id", "") or "").strip()
            if not _TRIAL_NEW_CHAT_REQUEST_RE.fullmatch(request_id):
                response = web.json_response(
                    {"error": "Invalid new-chat request ID"}, status=400
                )
                core._attach_first_look_guest_cookies(response, request, guest_id)
                return response
            old_session = str(requested_session_id or "").strip()
            if not _is_trial_transition_session(agent_id, old_session):
                response = web.json_response(
                    {"error": "Source session is not owned by this guest"}, status=403
                )
                core._attach_first_look_guest_cookies(response, request, guest_id)
                return response

            now = core.time.time()
            request_key = (agent_id, request_id)
            source_key = (agent_id, old_session)
            with _guest_new_chat_lock:
                _prune_guest_new_chat_records(now)
                record = _guest_new_chat_requests.get(request_key)
                if record is not None:
                    if record["previous_session_id"] != old_session:
                        response = web.json_response(
                            {"error": "New-chat request ID was already used for another session"},
                            status=409,
                        )
                    elif not record.get("acknowledged"):
                        response = web.json_response(
                            {"error": "Guest new-chat recovery is still pending"},
                            status=503,
                            headers={"Retry-After": "1"},
                        )
                    else:
                        response = web.json_response(
                            _guest_new_chat_response(record, request_id, replayed=True)
                        )
                    core._attach_first_look_guest_cookies(
                        response, request, guest_id, quota_count=guest_quota_count
                    )
                    return response

                record = _guest_new_chat_sources.get(source_key)
                if record is not None:
                    response = web.json_response(
                        {"error": "Source session already has a guest new-chat transition"},
                        status=409,
                    )
                    core._attach_first_look_guest_cookies(
                        response, request, guest_id, quota_count=guest_quota_count
                    )
                    return response

                limited = _check_first_look_public_rate_limit(
                    request,
                    bucket="new-chat",
                    limit=_FIRST_LOOK_NEW_CHAT_LIMIT,
                )
                if limited is not None:
                    core._attach_first_look_guest_cookies(
                        limited, request, guest_id, quota_count=guest_quota_count
                    )
                    return limited
                if not _make_guest_new_chat_capacity(agent_id):
                    response = web.json_response(
                        {"error": "Too many recent guest new-chat requests"},
                        status=429,
                        headers={"Retry-After": "60"},
                    )
                    core._attach_first_look_guest_cookies(
                        response, request, guest_id, quota_count=guest_quota_count
                    )
                    return response
                record = {
                    "agent_id": agent_id,
                    "previous_session_id": old_session,
                    "session_id": _guest_new_chat_session_id(
                        agent_id, request_id, old_session
                    ),
                    "created_at": now,
                    "acknowledged": False,
                }
                _guest_new_chat_requests[request_key] = record
                _guest_new_chat_sources[source_key] = record
                if not await _commit_trial_new_chat_transition(core, record):
                    _guest_new_chat_requests.pop(request_key, None)
                    _guest_new_chat_sources.pop(source_key, None)
                    response = web.json_response(
                        {"error": "Could not safely preserve the current chat"},
                        status=503,
                        headers={"Retry-After": "5"},
                    )
                else:
                    response = web.json_response(
                        _guest_new_chat_response(record, request_id, replayed=False)
                    )
            core._attach_first_look_guest_cookies(
                response, request, guest_id, quota_count=guest_quota_count
            )
            return response

        request_id = str(body.get("request_id", "") or "").strip()
        if not _TRIAL_NEW_CHAT_REQUEST_RE.fullmatch(request_id):
            return web.json_response({"error": "Invalid new-chat request ID"}, status=400)
        old_session = core._resolve_trial_session_id(agent_id, requested_session_id)
        if not _is_trial_transition_session(agent_id, old_session):
            return web.json_response({"error": "Invalid source session"}, status=400)
        slot = requested_slot or 1
        now = core.time.time()
        _prune_trial_new_chat_commits(now)
        request_key = (agent_id, request_id)
        source_key = (agent_id, old_session)
        record = _trial_new_chat_requests.get(request_key)
        if record is not None:
            if record["previous_session_id"] != old_session or record["slot"] != slot:
                return web.json_response(
                    {"error": "New-chat request ID was already used for another session"},
                    status=409,
                )
            return web.json_response(
                _trial_new_chat_response(record, request_id, replayed=True)
            )

        record = _trial_new_chat_sources.get(source_key)
        if record is not None:
            if record["slot"] != slot:
                return web.json_response(
                    {"error": "Source session already has a transition for another lane"},
                    status=409,
                )
            return web.json_response(
                _trial_new_chat_response(record, request_id, replayed=True)
            )

        record = {
            "agent_id": agent_id,
            "commit_request_id": request_id,
            "previous_session_id": old_session,
            "session_id": _trial_new_chat_session_id(agent_id, request_id),
            "slot": slot,
            "model_id": str(model or "")[:256],
            "created_at": now,
            "issued_at": int(now),
            "expires_at": int(now) + _TRIAL_NEW_CHAT_COMMIT_TTL,
            "acknowledged": False,
        }
        record["commit_token"] = _trial_new_chat_commit_token(core, record)
        try:
            refused = _reserve_trial_new_chat_status(record, now)
        except OSError:
            log.exception("[chat] failed to persist new-chat transition status")
            return web.json_response(
                {"error": "Failed to reserve new-chat transition"}, status=500
            )
        if refused:
            log.info(
                "[chat] new-chat transition refused for agent %s: %s at limit",
                agent_id,
                refused,
            )
            return web.json_response(
                {"error": "Too many pending new-chat transitions", "retry_after": 60},
                status=429,
                headers={"Retry-After": "60"},
            )
        _trial_new_chat_requests[request_key] = record
        _trial_new_chat_sources[source_key] = record
        # This phase is intentionally non-destructive. The client must receive
        # and acknowledge the committed session ID before old state is moved.
        return web.json_response(
            _trial_new_chat_response(record, request_id, replayed=False)
        )

    new_chat_msg = {"type": "new_chat"}
    if requested_session_id:
        new_chat_msg["session_id"] = requested_session_id
    if requested_slot is not None:
        new_chat_msg["slot"] = requested_slot
    resp = await core._agent_request(chat_agent_id, new_chat_msg)
    if resp is None:
        return web.json_response({"error": "Agent not connected"}, status=503)
    if resp.get("ok") is False or resp.get("error"):
        return web.json_response(
            {"error": resp.get("error") or "Could not safely start a new chat"},
            status=503,
        )
    result = {"ok": True, "active_slot": resp.get("active_slot", 1)}
    if resp.get("session_id"):
        result["session_id"] = resp["session_id"]
    return web.json_response(result)


async def handle_chat_new_ack(request: web.Request) -> web.Response:
    """POST /web/chat/new/ack — finalize an adopted trial session transition."""
    core = _core()
    try:
        body = await request.json()
    except Exception:
        body = {}
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)

    model = body.get("model", "")
    # Same rule as /web/chat/new: no model named means the server's default.
    if not model:
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if core._is_pending_user(auth_info)
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    if not core._is_openrouter_model(model):
        return web.json_response({"error": "Acknowledgment is only supported for trial chats"}, status=400)

    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")
    request_id = str(body.get("request_id", "") or "").strip()
    if not _TRIAL_NEW_CHAT_REQUEST_RE.fullmatch(request_id):
        return web.json_response({"error": "Invalid new-chat request ID"}, status=400)
    commit_token = str(body.get("commit_token", "") or "").strip()
    token_times = _trial_new_chat_token_times(commit_token)
    if token_times is None:
        return web.json_response({"error": "Invalid new-chat commit token"}, status=400)
    slot = _normalize_chat_slot(body.get("slot")) or 1
    previous_session_id = core._resolve_trial_session_id(
        agent_id, str(body.get("previous_session_id", "") or "")
    )
    session_id = core._resolve_trial_session_id(
        agent_id, str(body.get("session_id", "") or "")
    )
    if not _is_trial_transition_session(
        agent_id, previous_session_id
    ) or not _is_trial_transition_session(agent_id, session_id):
        return web.json_response({"error": "Invalid new-chat transition"}, status=400)
    request_key = (agent_id, request_id)
    source_key = (agent_id, previous_session_id)
    now = core.time.time()
    issued_at, expires_at = token_times
    expected_session_id = _trial_new_chat_session_id(agent_id, request_id)
    if session_id != expected_session_id:
        return web.json_response({"error": "Unknown new-chat transition"}, status=409)
    canonical_record = {
        "agent_id": agent_id,
        "commit_request_id": request_id,
        "previous_session_id": previous_session_id,
        "session_id": session_id,
        "slot": slot,
        "model_id": str(model or "")[:256],
        "created_at": issued_at,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "acknowledged": False,
    }
    expected_token = _trial_new_chat_commit_token(core, canonical_record)
    if not hmac.compare_digest(commit_token, expected_token):
        return web.json_response({"error": "Unknown new-chat transition"}, status=409)
    canonical_record["commit_token"] = expected_token
    recovery_choice = str(body.get("recovery_choice", "") or "").strip()
    recovery_record = _trial_new_chat_requests.get(request_key)
    if recovery_record is None:
        recovery_record = _trial_new_chat_sources.get(source_key)
    if recovery_record is None or not hmac.compare_digest(
        str(recovery_record.get("commit_token", "")), commit_token
    ):
        recovery_record = canonical_record
        recovery_known_state = "unknown"
    else:
        recovery_record.setdefault("model_id", str(model or "")[:256])
        recovery_known_state = (
            "acknowledged" if recovery_record.get("acknowledged") else "pending"
        )

    try:
        _prune_trial_new_chat_statuses(now)
        durable_status = _read_trial_new_chat_status(canonical_record)
    except (OSError, ValueError):
        log.exception("[chat] failed to read new-chat transition status")
        return await _trial_new_chat_unavailable_response(
            core,
            recovery_record,
            user_id=user_id,
            now=now,
            recovery_choice=recovery_choice,
            known_state=recovery_known_state,
        )
    if durable_status is None:
        return await _trial_new_chat_unavailable_response(
            core,
            recovery_record,
            user_id=user_id,
            now=now,
            recovery_choice=recovery_choice,
            known_state=recovery_known_state,
        )

    record = recovery_record
    if (
        record["commit_request_id"] != request_id
        or record["previous_session_id"] != previous_session_id
        or record["session_id"] != session_id
        or record["slot"] != slot
        or record["issued_at"] != issued_at
        or record["expires_at"] != expires_at
        or not hmac.compare_digest(record["commit_token"], commit_token)
    ):
        return web.json_response({"error": "New-chat transition does not match"}, status=409)

    status = durable_status["status"]
    if now > expires_at:
        if status == "pending":
            durable_status = _write_trial_new_chat_status(record, "rolled_back", now)
            status = durable_status["status"]
        elif status == "committing":
            if not await _commit_trial_new_chat_transition(core, record, user_id=user_id):
                error, code = _new_chat_preservation_error(record)
                _release_trial_new_chat_commit(record, code, now)
                return web.json_response(
                    {"error": error, "code": code},
                    status=503,
                    headers={"Retry-After": "5"},
                )
            durable_status = _write_trial_new_chat_status(record, "acknowledged", now)
            status = durable_status["status"]
        recovery_decision = (
            "destination" if status == "acknowledged" else "source"
        )
        recovery_session_id = (
            session_id if recovery_decision == "destination" else previous_session_id
        )
        return web.json_response(
            {
                "error": "New-chat commit token expired",
                "recovery_terminal": True,
                "recovery_decision": recovery_decision,
                "recovery_session_id": recovery_session_id,
            },
            status=409,
        )

    if record is canonical_record and _make_trial_new_chat_capacity(agent_id):
        _trial_new_chat_sources[source_key] = record
    if status == "rolled_back":
        return web.json_response({"error": "New-chat transition was rolled back"}, status=409)
    if status != "acknowledged":
        if status == "pending":
            _write_trial_new_chat_status(record, "committing", now)
        if not await _commit_trial_new_chat_transition(core, record, user_id=user_id):
            error, code = _new_chat_preservation_error(record)
            _release_trial_new_chat_commit(record, code, now)
            return web.json_response(
                {"error": error, "code": code},
                status=503,
                headers={"Retry-After": "5"},
            )
        _write_trial_new_chat_status(record, "acknowledged", now)
    else:
        record["acknowledged"] = True

    return web.json_response(
        {
            "ok": True,
            "acknowledged": True,
            "request_id": request_id,
            "previous_session_id": previous_session_id,
            "session_id": session_id,
        }
    )


async def handle_chat_slots(request: web.Request) -> web.Response:
    """GET /web/chat/slots — get authoritative slot state."""
    core = _core()
    guest_mode = False
    guest_id = ""
    if request.query.get("first_look_guest") == "1":
        auth_info, guest_id, _ = core._first_look_guest_auth(request)
        guest_mode = True
    else:
        auth_info = core._authenticate(request)
        if not auth_info:
            return web.json_response({"error": "Not authenticated"}, status=401)
    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")

    model = request.query.get("model", "")
    if not model:
        # Same rule as a turn: the deployment owns the model, so a client that
        # names none must not be routed to a different lane than its turns use.
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if (guest_mode or core._is_pending_user(auth_info))
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    if guest_mode and not core._is_openrouter_model(model):
        model = core._OPENROUTER_TRIAL_DEFAULT_MODEL
    requested_session_id = request.query.get("session_id", "")
    chat_agent_id = core._resolve_chat_agent_id(auth_info, model)
    if core._is_openrouter_model(model):
        # Server-authoritative slot state when user_id is available.
        if not guest_mode and user_id:
            state = _hosted_repo().get_slot_state(user_id)
            active_slot = state.get("active_slot", 1)
            active_sid = state["slots"].get(str(active_slot), "")
            slots = []
            for n in (1, 2, 3):
                sid = state["slots"].get(str(n), "")
                preview = state["previews"].get(str(n), "")
                empty = True
                if sid:
                    msgs, found = _hosted_repo().read_session_transcript(sid)
                    if found and msgs:
                        empty = False
                        if not preview:
                            for m in msgs:
                                if m.get("role") == "user":
                                    preview = str(m.get("content", "")).strip()[:40]
                                    preview = re.sub(r"\s+", " ", preview)
                                    break
                slots.append({
                    "slot": n, "session_id": sid, "empty": empty, "preview": preview,
                })
            return web.json_response(
                {
                    "active_slot": active_slot,
                    "session_id": active_sid,
                    "slots": slots,
                    "trial": True,
                }
            )
        # Guest / no-user_id fallback: maintain prior single-slot default.
        session_id = core._resolve_trial_session_id(agent_id, requested_session_id)
        msgs, _ = core._read_trial_history(session_id)
        preview = ""
        for m in msgs:
            if m.get("role") == "user":
                preview = m.get("content", "")[:40]
                break
        return web.json_response(
            {
                "active_slot": 1,
                "session_id": session_id,
                "slots": [
                    {"slot": 1, "session_id": session_id,
                     "empty": len(msgs) == 0, "preview": preview},
                    {"slot": 2, "session_id": "",
                     "empty": True, "preview": ""},
                    {"slot": 3, "session_id": "",
                     "empty": True, "preview": ""},
                ],
                "trial": True,
            }
        )

    resp = await core._agent_request(chat_agent_id, {"type": "get_slots"})
    if resp is None:
        return web.json_response(
            {
                "active_slot": 1,
                "slots": [
                    {"slot": 1, "empty": True, "preview": ""},
                    {"slot": 2, "empty": True, "preview": ""},
                    {"slot": 3, "empty": True, "preview": ""},
                ],
                "offline": True,
            }
        )
    return web.json_response(
        {
            "active_slot": resp.get("active_slot", 1),
            "slots": resp.get("slots", []),
        }
    )


async def handle_chat_slots_release(request: web.Request) -> web.Response:
    """POST /web/chat/slots/release — give back a conversation slot this client owns.

    Binding a session to a slot only ever fills an *empty* slot, and nothing else
    unbinds one, so a client that abandons a chat without a committed transition used
    to spend one of the account's three slots for good — three of those and it could
    not start an archivable chat at all. This is the missing release, and it is a
    compare-and-set on the session the caller names, for the same reason the transition
    is: a stale or racing client must only ever free the chat it is actually in.

    The call is deliberately not idempotent, and a client must not replay it: a retry
    after a timeout cannot be told apart from a stale client freeing a slot that a
    competing client has since taken, so the second call answers 409. A client that
    loses the response re-reads slot state instead of repeating the request.
    """
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    slot = _normalize_chat_slot(body.get("slot"))
    session_id = str(body.get("session_id", "") or "").strip()
    if slot is None:
        return web.json_response({"error": "slot must be an integer from 1 to 3"}, status=400)
    if not session_id:
        return web.json_response({"error": "session_id is required"}, status=400)
    model = str(body.get("model", "") or "")
    if not model:
        # Same rule as a turn: the deployment owns the model, so a client that names
        # none must not be answered from a different lane than its turns use.
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if core._is_pending_user(auth_info)
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    user_id = auth_info.get("user_id", "")
    agent_id = auth_info.get("agent_id", "")
    if not user_id or not _is_trial_transition_session(agent_id, session_id):
        return web.json_response({"error": "Invalid session for this account"}, status=400)
    if not core._is_openrouter_model(model):
        # A local agent keeps its own slot state, and this endpoint does not reach it.
        return web.json_response(
            {"error": "Slot release is not supported on this lane"}, status=501
        )
    try:
        released = _hosted_repo().release_slot_session(user_id, slot, session_id)
    except (OSError, ValueError):
        log.exception("[chat] failed to release slot %s for user %s", slot, user_id)
        return web.json_response(
            {"error": "Hosted conversation state is temporarily unavailable"}, status=503
        )
    if not released:
        return web.json_response(
            {"error": "That session does not hold this slot"}, status=409
        )
    log.info("[chat] released slot %s from %s", slot, session_id)
    return web.json_response(
        {"ok": True, "released": True, "slot": slot, "session_id": session_id}
    )


async def handle_chat_switch(request: web.Request) -> web.Response:
    """POST /web/chat/switch — switch active slot."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    slot = _normalize_chat_slot(body.get("slot")) or 1
    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")
    model = body.get("model", "")
    if not model:
        # Same rule as a turn: the deployment owns the model, so a client that
        # names none must not switch lanes. A hosted client's slot state lives
        # server-side; the local-agent lane would answer 503 on a machine with no
        # agent and would leave the hosted slot unpersisted.
        model = (
            core._OPENROUTER_TRIAL_DEFAULT_MODEL
            if core._is_pending_user(auth_info)
            else core._HOSTED_DEFAULT_MODEL
        )
    if core._is_pending_user(auth_info) and not core._is_openrouter_model(model):
        return core._pending_limited_response()
    chat_agent_id = core._resolve_chat_agent_id(auth_info, model)
    if core._is_openrouter_model(model):
        # Persist slot switch server-side.
        if user_id:
            _hosted_repo().set_active_slot(user_id, slot)
        return web.json_response({"ok": True, "active_slot": slot, "trial": True})
    resp = await core._agent_request(chat_agent_id, {"type": "switch_slot", "slot": slot})
    if resp is None:
        return web.json_response({"error": "Agent not connected"}, status=503)
    return web.json_response({"ok": True, "active_slot": resp.get("active_slot", slot)})


async def handle_chat_archives(request: web.Request) -> web.Response:
    """GET /web/chat/archives — list this machine's archives, independent of model."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")
    if not agent_id:
        return web.json_response(
            {"error": "Connect the local agent to view this machine's archives", "code": "local_agent_offline"},
            status=503,
        )

    migration_warning = ""
    if user_id:
        migrated, migration_warning = await _migrate_legacy_hosted_archives(
            user_id, agent_id
        )
        if not migrated and migration_warning == "local_agent_offline":
            return web.json_response(
                {"error": "Connect the local agent to view this machine's archives", "code": "local_agent_offline"},
                status=503,
            )

    try:
        limit = min(max(int(request.query.get("limit", "50")), 1), 100)
    except (TypeError, ValueError):
        limit = 50
    cursor = str(request.query.get("cursor", "") or "")[:160]
    resp = await agent_request(
        agent_id,
        {
            "type": "get_archives",
            "limit": limit,
            "cursor": cursor,
            "owner_key": _local_archive_owner_key(user_id) if user_id else "",
        },
        timeout=20,
    )
    if resp is None:
        return web.json_response(
            {"error": "Connect the local agent to view this machine's archives", "code": "local_agent_offline"},
            status=503,
        )
    if resp.get("type") != "archives_response" or not isinstance(
        resp.get("archives"), list
    ):
        return web.json_response(
            {"error": "The local agent returned an invalid archive list"},
            status=502,
        )
    result = {
        "archives": resp["archives"],
        "next_cursor": resp.get("next_cursor"),
        "source": "local",
    }
    if migration_warning:
        result["migration_warning"] = (
            "A previous hosted archive could not be moved to this device yet. "
            "It remains preserved on the server; reconnect the local agent and retry."
        )
    return web.json_response(result)


async def _restore_local_hosted_archive(
    core,
    auth_info: dict,
    archive_id: str,
    requested_slot: int | None,
    current_model: str,
) -> web.Response:
    """Restore a device-owned hosted transcript into an active hosted session."""
    agent_id = str(auth_info.get("agent_id", "") or "")
    user_id = str(auth_info.get("user_id", "") or "")
    if not agent_id or not user_id:
        return web.json_response({"error": "Local archive owner is unavailable"}, status=401)
    payload, archive_error = await _get_hosted_archive_from_local(
        user_id, agent_id, archive_id
    )
    if archive_error == "local_agent_offline":
        return web.json_response(
            {"error": "Connect the local agent to restore this archive", "code": "local_agent_offline"},
            status=503,
        )
    if archive_error == "archive_not_found":
        return web.json_response({"error": "Archive not found"}, status=404)
    if payload is None:
        return web.json_response(
            {"error": "Archive cannot be restored by this agent version"},
            status=409,
        )

    model_id = str(
        payload.get("model_id")
        or (current_model if core._is_openrouter_model(current_model) else "")
        or core._HOSTED_DEFAULT_MODEL
    ).strip()
    if not core._is_openrouter_model(model_id):
        return web.json_response(
            {"error": "The archived model is no longer supported by the hosted workspace"},
            status=409,
        )
    slot = requested_slot or payload.get("slot") or 1
    if slot not in (1, 2, 3):
        slot = 1

    repo = _hosted_repo()
    slot_state = repo.get_slot_state(user_id)
    current_sid = slot_state["slots"].get(str(slot), "")
    lifecycle = None
    retired = False
    if current_sid:
        lifecycle = await begin_hosted_session_transition(core, current_sid)
        if lifecycle is None:
            return web.json_response(
                {"error": "The current chat is changing. Reload and try again."},
                status=409,
            )
    try:
        if current_sid:
            from web_app.handlers.chat_stream import (
                quiesce_hosted_session,
                retire_hosted_session,
            )

            if not await quiesce_hosted_session(core, current_sid):
                return web.json_response(
                    {"error": "Could not safely preserve the current chat"},
                    status=503,
                    headers={"Retry-After": "5"},
                )
            saved_current, archive_error = await _archive_hosted_session_locally(
                core,
                user_id,
                agent_id,
                current_sid,
                slot=slot,
                model_id=current_model,
            )
            if not saved_current:
                error_text = (
                    "Connect the local agent to save the current chat before restoring"
                    if archive_error == "local_agent_offline"
                    else "The current chat could not be saved to this device; it was not replaced"
                )
                return web.json_response(
                    {
                        "error": error_text,
                        "code": archive_error or "local_archive_save_failed",
                    },
                    status=503,
                    headers={"Retry-After": "5"},
                )
        try:
            new_sid, slot, _messages = repo.restore_archive_payload(
                user_id,
                payload,
                target_slot=slot,
                expected_session_id=current_sid,
                agent_id=agent_id,
            )
        except ArchiveRestoreConflictError:
            return web.json_response(
                {"error": "The current chat changed. Reload and try again."},
                status=409,
            )
        if not new_sid:
            return web.json_response({"error": "Archive could not be restored"}, status=409)
        if current_sid:
            try:
                os.remove(repo.session_path(current_sid, sessions_dir=_HOSTED_SESSIONS_DIR))
            except FileNotFoundError:
                pass
            except OSError:
                log.exception("[chat] failed to remove replaced hosted session %s", current_sid)
            await retire_hosted_session(core, current_sid)
            retired = True
        return web.json_response({
            "ok": True,
            "active_slot": slot,
            "session_id": new_sid,
            "model_id": model_id,
            "source": "hosted",
        })
    finally:
        if lifecycle is not None:
            await finish_hosted_session_transition(lifecycle, retired=retired)


async def _get_hosted_archive_from_local(
    user_id: str, agent_id: str, archive_id: str
) -> tuple[dict | None, str]:
    """Read a hosted archive from the device, migrating one legacy server file if needed."""
    response = await agent_request(
        agent_id,
        {
            "type": "get_hosted_archive",
            "archive_id": archive_id,
            "owner_key": _local_archive_owner_key(user_id),
        },
        timeout=30,
    )
    if response is None:
        return None, "local_agent_offline"
    if response.get("type") == "hosted_archive_response":
        payload = response.get("payload")
        if (
            isinstance(payload, dict)
            and payload.get("archive_id") == archive_id
            and HostedConversationRepo.is_valid_archive_payload(payload)
        ):
            return payload, ""
        return None, "invalid_archive"

    repo = _hosted_repo()
    if not user_id or not repo.archive_owned_by(user_id, archive_id):
        return None, "archive_not_found"
    payload = repo.read_archive_payload(user_id, archive_id)
    if payload is None:
        return None, "invalid_archive"
    saved = await _store_archive_on_local_agent(agent_id, user_id, payload)
    if not saved.get("ok"):
        return None, str(saved.get("error") or "local_archive_save_failed")
    repo.delete_archive(user_id, archive_id)
    return payload, ""


async def handle_chat_restore_archive(request: web.Request) -> web.Response:
    """POST /web/chat/restore-archive — restore an archived conversation."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    archive_id = body.get("archive_id", "")
    requested_slot = _normalize_chat_slot(body.get("slot"))
    if not archive_id:
        return web.json_response({"error": "archive_id required"}, status=400)
    agent_id = auth_info.get("agent_id", "")
    model = body.get("model", "")
    user_id = auth_info.get("user_id", "")
    archive_source = str(body.get("source", "") or "").strip().lower()
    if archive_source not in {"", "local", "hosted"}:
        return web.json_response({"error": "Invalid archive source"}, status=400)
    if archive_source == "hosted":
        return await _restore_local_hosted_archive(
            core, auth_info, archive_id, requested_slot, str(model or "")
        )
    if not archive_source and user_id and core._is_openrouter_model(model):
        # Backward compatibility for an already-open tab running the previous
        # model-selected archive UI. If this ID is a device-local CLI archive,
        # fall through to the local restore operation instead.
        hosted_result = await _restore_local_hosted_archive(
            core, auth_info, archive_id, requested_slot, str(model or "")
        )
        if hosted_result.status != 404:
            return hosted_result

    # Local CLI archive files are owned by the account's connected machine
    # agent, independent of whichever model the page currently selects.
    chat_agent_id = str(agent_id or "")
    restore_msg = {"type": "restore_archive", "archive_id": archive_id}
    if requested_slot is not None:
        restore_msg["slot"] = requested_slot
    resp = await _agent_request_after_reconnect(chat_agent_id, restore_msg)
    if resp is None:
        return web.json_response(
            {"error": "Your local client is reconnecting. Wait a few seconds and retry."},
            status=503,
        )
    if resp.get("type") == "restore_archive_error":
        return web.json_response({"error": resp.get("error", "Restore failed")}, status=404)
    payload = {"ok": True, "active_slot": resp.get("active_slot", 1)}
    if resp.get("session_id"):
        payload["session_id"] = resp["session_id"]
    if resp.get("model_id"):
        payload["model_id"] = resp["model_id"]
    payload["source"] = "local"
    return web.json_response(payload)


async def handle_chat_delete_archive(request: web.Request) -> web.Response:
    """POST /web/chat/delete-archive — delete an archived conversation."""
    core = _core()
    auth_info = core._authenticate(request)
    if not auth_info:
        return web.json_response({"error": "Not authenticated"}, status=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    archive_id = body.get("archive_id", "")
    if not archive_id:
        return web.json_response({"error": "archive_id required"}, status=400)
    agent_id = auth_info.get("agent_id", "")
    user_id = auth_info.get("user_id", "")
    if user_id:
        migrated, migration_error = await _migrate_legacy_hosted_archives(
            user_id, str(agent_id or "")
        )
        if not migrated:
            return web.json_response(
                {
                    "error": "Connect the local agent to preserve existing archives before deleting",
                    "code": migration_error or "local_archive_save_failed",
                },
                status=503,
                headers={"Retry-After": "5"},
            )
    # Local and hosted archive records are both owned by the local archive
    # store. Never infer an archive's owner from the current model selection.
    chat_agent_id = str(agent_id or "")
    resp = await agent_request(
        chat_agent_id,
        {
            "type": "delete_archive",
            "archive_id": archive_id,
            "owner_key": _local_archive_owner_key(str(user_id or ""))
            if user_id else "",
        },
    )
    if resp is None:
        return web.json_response({"error": "Agent not connected"}, status=503)
    if resp.get("type") == "delete_archive_error":
        return web.json_response({"error": "Archive not found or could not be deleted"}, status=404)
    return web.json_response({"ok": True})
