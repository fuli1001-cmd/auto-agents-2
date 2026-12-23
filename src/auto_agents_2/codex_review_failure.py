"""Corroborate a failed Codex turn without resuming its CLI session."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone

from .errors import RecoveryStopped
from .ordinary_native_runtime import _configured_codex_home, _linux_login
from .provider_failure import (
    CODEX_MODEL_REFRESH_TIMEOUT,
    CODEX_ROUTING_TIMEOUT,
    native_signals,
    routing_failure_events,
    routing_terminal,
    stderr_classification,
    verified_routing_diagnostics,
    verified_routing_timeout,
)
from .util import digest


def _require(condition):
    if not condition:
        raise RecoveryStopped("原型审查的 Codex 失败终态、输入或活动记录无法完整核对，已保留原调用。",
                              reason_code="prototype_review_native_uncertain")


def _open(home, name):
    path = home / name
    info = path.lstat()
    _require(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
             and info.st_uid == os.getuid() and info.st_nlink == 1)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _native_failure(work, start, end, material, profile, *, message=CODEX_ROUTING_TIMEOUT, before_input=None,
                    session=None):
    """Match exactly one exec, one failed turn and just its input, never other conversations."""
    home = _configured_codex_home(_linux_login()[1])
    with closing(_open(home, "state_5.sqlite")) as state:
        matches = state.execute(
            "SELECT id,created_at_ms,updated_at_ms,model,reasoning_effort,tokens_used,first_user_message "
            "FROM threads WHERE cwd=? AND source='exec' AND created_at_ms BETWEEN ? AND ? LIMIT 2",
            (str(work), int(start * 1000), int(end * 1000))).fetchall()
        _require(len(matches) == 1)
        thread, created, updated, model, effort, tokens, prompt = matches[0]
        # Legacy observations need the zero-token corroboration. A new complete,
        # independently matched event stream already binds the exact failed session.
        if session is not None:
            _require(digest(thread) == session and (tokens is None or type(tokens) is int and tokens >= 0))
        else:
            _require(tokens == 0)
        _require(created <= updated <= int(end * 1000)
                 and (model, effort) == (profile.get("display_model"), profile.get("display_effort"))
                 and model and effort and digest(prompt) == material["prompt_hash"])
        with closing(_open(home, "thread_history_1.sqlite")) as history:
            turns = history.execute(
                "SELECT turn_id,root_turn_id,status,error_json,started_at,completed_at,first_user_item_id,"
                "final_agent_item_id,rollout_end_byte_offset FROM thread_turns WHERE thread_id=? LIMIT 2",
                (thread,)).fetchall()
            _require(len(turns) == 1)
            turn, root, status, error, started, finished, first, last, offset = turns[0]
            _require(turn == root and status == "failed" and last is None and first
                     and created // 1000 <= started <= finished <= updated // 1000
                     and json.loads(error) == {"message": message, "codexErrorInfo": "other",
                                               "additionalDetails": None, "misalignment": None})
            _require(offset and history.execute(
                "SELECT next_rollout_byte_offset FROM thread_history_projection_state WHERE thread_id=?",
                (thread,)).fetchall() == [(offset,)])
            items = history.execute(
                "SELECT turn_id,item_id,item_type,item_json FROM thread_items WHERE thread_id=? LIMIT 2",
                (thread,)).fetchall()
            _require(len(items) == 1 and items[0][:3] == (turn, first, "userMessage"))
            timing = []
            if before_input is not None:
                created_ms, = history.execute(
                    "SELECT created_at_ms FROM thread_items WHERE thread_id=?", (thread,)).fetchone()
                _require(before_input * 1000 < created_ms <= updated and started <= created_ms // 1000 <= finished)
                timing.append(created_ms)
            item = json.loads(items[0][3])
            expected = [{"type": "localImage", "detail": None, "path": m["location"]}
                        for m in material["materials"] if m["purpose"] == "image"]
            expected.append({"type": "text", "text": prompt, "text_elements": []})
            _require(item["type"] == "userMessage" and item["id"] == first and item["content"] == expected)
            return digest([thread, turn, created, updated, model, effort, error, started, finished, offset, item, *timing])


def _startup_diagnostics(fact, outputs, start, end, *, screen=False):
    """An unclassified startup line stays unknown. It cannot prove a failed turn."""
    lines = fact.get("stderr_lines", [])
    stream = fact.get("streams", {}).get("stderr", {})
    _require(len(lines) == 2 and lines[0].get("classification") == CODEX_MODEL_REFRESH_TIMEOUT
             and lines[1].get("classification") == "unclassified" and lines[1].get("signals") == native_signals("")
             and fact.get("stderr_signals") == lines[0]["signals"]
             and fact.get("stderr_lines_truncated") is False and fact.get("stderr_sample_truncated") is False
             and fact.get("stderr_classification") == "unclassified" and set(fact["streams"]) == {"stderr"}
             and fact.get("error_sources") == ["controller.terminal_validation", "error", "stderr", "turn.failed"]
             and stream.get("chunks") == 2 and stream.get("bytes") == sum(line["bytes"] for line in lines))
    _require(stderr_classification("codex", lines[0], timestamp=lines[0]["timestamp"]) == CODEX_MODEL_REFRESH_TIMEOUT)
    diagnostics = [when for when, row in outputs if row["stream"] == "stderr"]
    first_error = next((when for when, row in outputs if row["detail"] == "provider 报错"), None)
    stamps = [datetime.strptime(line["timestamp"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc).timestamp() for line in lines]
    _require(first_error and first_error < end)
    if screen:
        _require(start <= stamps[0] <= stamps[1] < first_error)
    if screen and len(diagnostics) == 1:
        # Progress coalesces stderr for one second after turn.started. The second
        # timestamp must also predate the sole input in the native history.
        waiting = [when for when, row in outputs if row["detail"] == "等待模型响应"]
        _require(len(waiting) == 1 and stamps[0] <= diagnostics[0] < waiting[0] <= stamps[1] < waiting[0] + 1)
    else:
        _require(len(diagnostics) == 2 and all(start <= stamp <= received < first_error
                                               for stamp, received in zip(stamps, diagnostics, strict=True)))
    return stamps[1]


def corroborate_screens(fact, work, material, profile, start, end, outputs):
    """A screen writer always needs independent evidence, even for a clean error stream."""
    terminal = routing_terminal(fact)
    activity = fact.get("routing_screen_activity", "clean")
    _require(fact["stage"] == "prototype" and activity in {"clean", "empty_file"}
             and (activity == "empty_file") == bool(fact.get("unresolved_activity"))
             and routing_failure_events(fact, screen=True))
    unknown = not verified_routing_diagnostics(fact)
    before_input = _startup_diagnostics(fact, outputs, start, end, screen=True) if unknown else None
    # Explicit launch arguments take precedence. Display fields cover native profile defaults.
    effective = {"display_" + key: profile.get(key) or profile.get("display_" + key)
                 for key in ("model", "effort")}
    activity_record = fact.get("activity", {})
    session = (activity_record["session"] if activity_record.get("status") == "failed_without_writes" else None)
    proof = _native_failure(work, start, end, material, effective, message=terminal, before_input=before_input,
                            session=session)
    return {"message": terminal, "native_proof": proof, "unclassified_startup": unknown}


def corroborate(fact, work, material, profile, start, end, outputs):
    """Only the controller can authorize a distinct review after this evidence check."""
    _require(routing_failure_events(fact, review=True) and fact["stage"] == "review")
    activity = fact.get("routing_review_activity")
    if activity is not None:
        _require(activity in {"clean", "empty_file"} and
                 (activity == "empty_file") == bool(fact.get("unresolved_activity")))
    if verified_routing_timeout(fact) and not any(row["detail"] == "执行事件已返回" for _, row in outputs):
        return {"verified_turn": True}
    # Mixed routing retry messages or ambiguous output require positive independent
    # evidence that Codex recorded no assistant response, tool request or refusal.
    unknown = not verified_routing_diagnostics(fact)
    try:
        if unknown:
            _require(activity in {"clean", "empty_file"} or fact.get("unresolved_activity") is True)
            _startup_diagnostics(fact, outputs, start, end)
        proof = _native_failure(work, start, end, material, profile)
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError, IndexError):
        raise RecoveryStopped("无法核对原型审查对应的 Codex 本机失败记录，已保留原调用。",
                              reason_code="prototype_review_native_missing") from None
    return {"verified_turn": True, "native_proof": proof, "unclassified_startup": unknown}
