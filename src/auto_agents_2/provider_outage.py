"""Content-free observations for controller decisions on failed native turns."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from .provider_failure import (
    CODEX_ROUTING_FAILED,
    CODEX_ROUTING_TIMEOUT,
    LIMIT,
    MAX_RETRY_AFTER_SECONDS,
    RETRY_FIELDS,
    retry_after_marker,
    routing_failure_events,
    routing_terminal,
    verified_routing_diagnostics,
)
from .util import digest

LABELS = {
    "routing_failed": "Codex 工作区路由发现失败",
    "routing_timeout": "Codex 工作区路由发现超时",
    "connection": "模型服务连接中断",
    "unavailable": "模型服务暂时不可用",
    "rate_limited": "模型服务暂时限流",
}
BLOCKED = {
    "denied": "模型调用存在操作拒绝，已保留拒绝记录",
    "authentication": "模型服务未通过身份验证",
    "quota": "模型服务报告资源不足，尚未确认能否重试",
    "capacity": "模型请求超出输入或上下文限制",
    "model": "所选模型不可用",
    "output_limit": "模型回复达到输出上限",
    "conflict": "调用有未核实的活动或回复，无法确认可安全重试",
}


def blocking_reason(fact):
    """Limited presentation labels only. Never release a reservation."""
    terminal = fact.get("last_terminal") or {}
    if terminal.get("denied_actions_present") or "result.denied_actions" in fact.get("error_sources", []):
        return "denied"
    value = terminal.get("error", {}).get("code", {}).get("value")
    if value in {"UNAUTHORIZED", "UNAUTHENTICATED"}:
        return "authentication"
    if value in {"DENIED", "PERMISSION_DENIED", "ACCESS_DENIED", "POLICY_DENIED", "POLICY_VIOLATION",
                 "SAFETY", "SAFETY_POLICY", "SANDBOX_DENIED", "USER_DENIED", "NOT_AUTHORIZED"}:
        return "denied"
    if value in {"INPUT_TOO_LARGE", "CONTEXT_WINDOW_EXCEEDED"}:
        return "capacity"
    return {"MODEL_NOT_FOUND": "model", "MAX_OUTPUT_TOKENS": "output_limit",
            "RESOURCE_EXHAUSTED": "quota"}.get(value)
_CODES = {
    "UNAVAILABLE": "unavailable", "RATE_LIMITED": "rate_limited",
    "CONNECTION_RESET": "connection", "CONNECT_TIMEOUT": "connection",
}
_HTTP = {408: "connection", 429: "rate_limited", 500: "unavailable", 502: "unavailable",
         503: "unavailable", 504: "unavailable"}
# Unstructured messages (including nested HTTP/header markers) are never authority.
_MESSAGES = {
    "connection reset by peer": "connection",
    "stream disconnected before completion: websocket closed by server before response.completed": "connection",
    "service unavailable": "unavailable", "too many requests": "rate_limited",
}


def _service(error):
    if not isinstance(error, dict) or set(error) - {
            "code", "message", "status_code", "http_status", *RETRY_FIELDS}:
        return None
    categories = set()
    delay = None
    for k, v in error.items():
        if k in RETRY_FIELDS:
            marker = retry_after_marker(v, seconds_only=k in ("retry_after_seconds", "retryAfterSeconds"))
            if not marker or delay is not None:
                return None
            if marker["kind"] == "seconds":
                delay = marker["value"]
            else:
                deadline = datetime.fromisoformat(marker["value"]).timestamp()
                delay = max(0, math.ceil(deadline - time.time()))
            if delay > MAX_RETRY_AFTER_SECONDS:
                return None
        elif k in ("http_status", "status_code"):
            categories.add(_HTTP.get(v) if type(v) is int else None)
        elif k == "code":
            categories.add(_CODES.get(v) if isinstance(v, str) else None)
        elif isinstance(v, str) and v in _MESSAGES:
            categories.add(_MESSAGES[v])
        else:
            return None
    if len(categories) == 1 and None not in categories:
        return categories.pop(), delay or 0
    return None


class NativeActivity:
    """Only a complete session without an answer or unverified actions may qualify."""

    def __init__(self, kind):
        self.kind = kind
        self.frames = []
        self.conflict = False
        self.session = None
        self.reads = 0

    def observe(self, event):
        if len(self.frames) >= LIMIT + 5:
            self.conflict = True
            return
        # Only retain a bounded event shape in memory. No response bodies in the ledger.
        if self.kind == "codex":
            typ = event.get("type")
            if typ == "thread.started" and set(event) == {"type", "thread_id"}:
                self.session = event["thread_id"]
            elif typ == "turn.started" and set(event) == {"type"}:
                pass
            elif typ == "error" and set(event) == {"type", "message"} and isinstance(event["message"], str):
                self.frames.append(("error", digest(event["message"])))
                return
            elif typ == "turn.failed" and set(event) == {"type", "error"}:
                self.failure = event["error"]
            else:
                self.conflict = True
                return
        else:
            typ = event.get("event")
            if typ == "init" and set(event) == {"event", "conversation_id"}:
                self.session = event["conversation_id"]
            elif typ == "step_update" and set(event) == {"event", "step_update"}:
                step = event["step_update"]
                if not isinstance(step, dict):
                    self.conflict = True
                    return
                name = step.get("tool_name")
                info = step.get("tool_info")
                if (name not in ("read_file", "view_file", "list_dir") or not self.session
                        or step.get("conversation_id") != self.session or step.get("state") != "DONE"
                        or step.get("step_type") != "tool" or not isinstance(info, dict)
                        or info.get("name") != name or info.get("error") is not None
                        or set(info) - {"name", "error", "parameters", "output"}
                        or set(step) - {"tool_name", "tool_info", "step_type", "state", "conversation_id"}
                        or not self.frames or self.frames[-1][0] != "init"):
                    self.conflict = True
                self.reads += 1
                return
            elif typ == "result" and set(event) == {"event", "result"} and isinstance(event["result"], dict):
                result = event["result"]
                if (set(result) - {"conversation_id", "status", "error", "usage"}
                        or result.get("status") not in ("ERROR", "FAILED", "FAILURE")
                        or not isinstance(result.get("usage", {}), dict)
                        or self.session and self.session != result.get("conversation_id")):
                    self.conflict = True
                self.session = result.get("conversation_id")
                self.failure = result.get("error")
            else:
                self.conflict = True
                return
        self.frames.append((typ, ""))

    def record(self, fact, *, output, messages):
        if self.conflict or output == "conflict" or messages:
            return {"status": "activity_or_conflict"}
        frames = [kind for kind, _ in self.frames]
        if self.kind == "codex":
            try:
                canonical = isinstance(self.session, str) and str(UUID(self.session)) == self.session
            except ValueError:
                canonical = False
            if not canonical or frames[:2] != ["thread.started", "turn.started"]:
                return {"status": "incomplete"}
            if frames[2:] != ["error"] * fact["error_count"] + ["turn.failed"]:
                return {"status": "activity_or_conflict"}
        elif (frames not in (["init", "result"], ["result"]) or not isinstance(self.session, str)
              or not self.session.strip()):
            return {"status": "incomplete"}
        if not isinstance(self.failure, dict):
            return {"status": "unclassified"}
        terminal = routing_terminal(fact)
        delay = 0
        if terminal:
            category = "routing_timeout" if terminal == CODEX_ROUTING_TIMEOUT else "routing_failed"
        else:
            service = _service(self.failure)
            if (not service or fact["error_count"] and (fact["error_count"] != 1 or
                    self.frames[-2][1] != digest(self.failure.get("message")))):
                return {"status": "unclassified"}
            category, delay = service
        return {"status": "failed_without_writes", "session": digest(self.session), "output": output,
                "category": category, "retry_after": delay, "reads": self.reads}


@dataclass(frozen=True)
class Outage:
    category: str
    delay: int


def classify(fact, *, corroborated=False):
    """A transient result still needs independent ownership, cleanup and input checks."""
    row = fact.get("activity", {})
    if (row.get("status") != "failed_without_writes" or row.get("category") not in LABELS
            or row.get("output") not in ("absent", "empty_file") or not row.get("session")
            or type(row.get("retry_after")) is not int or not 0 <= row["retry_after"] <= MAX_RETRY_AFTER_SECONDS
            or fact.get("authority") != "provider_failure_observation" or fact.get("version") != 1
            or fact.get("kind") not in ("codex", "antigravity")
            or fact.get("category") != "terminal_failure" or fact.get("phase") != "terminal_validation"
            or fact.get("returncode") not in (0, 1) or fact.get("os_errno") is not None
            or fact.get("projection_complete") is not True or fact.get("result_seen") is not True
            or fact.get("decoder_finished") is not False or fact.get("decoder_error_present") is not True
            or fact.get("terminal_count") != 1 or fact.get("terminal_failure_count") != 1
            or fact.get("terminal_failures") != [fact.get("last_terminal")]
            or fact.get("terminal_failures_truncated") is not False or fact.get("tool_error_count") != 0
            or fact.get("tool_errors") != [] or fact.get("tool_errors_truncated") is not False
            or fact.get("errors_truncated") is not False or fact.get("stdout_counts")
            or fact.get("result_agreement") or "result.denied_actions" in fact.get("error_sources", [])):
        return None
    if row["category"].startswith("routing_"):
        terminal = routing_terminal(fact)
        if terminal not in (CODEX_ROUTING_FAILED, CODEX_ROUTING_TIMEOUT):
            return None
        if (not routing_failure_events(fact, review=True, screen=True)
                or not (verified_routing_diagnostics(fact) or corroborated)):
            return None
    elif fact.get("streams") or fact.get("unresolved_activity"):
        return None
    elif fact["kind"] == "codex":
        sources = ["controller.terminal_validation", "turn.failed"]
        if fact["error_count"]:
            sources.insert(1, "error")
        if (fact["last_terminal"].get("event") != "turn.failed"
                or len(fact["errors"]) != fact["error_count"] or fact["error_count"] > 1
                or fact["error_sources"] != sources):
            return None
    elif (fact["last_terminal"].get("event") != "result"
          or fact["last_terminal"].get("denied_actions_present") is not False
          or fact["error_count"] or fact["errors"]
          or fact["error_sources"] != ["controller.terminal_validation", "result.error", "result.status"]):
        return None
    if fact.get("unresolved_activity") and row["output"] != "empty_file":
        return None
    return Outage(row["category"], row["retry_after"])
