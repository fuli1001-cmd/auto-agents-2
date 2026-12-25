"""Content-free native provider observations, never recovery or retry authority."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime

from .errors import ProviderError
from .util import digest

# Exact identifiers only. Unknown strings may contain prompts, arguments or secrets.
TOOLS = frozenset({
    "read_file", "view_file", "list_dir", "grep_search", "find_by_name", "code_search",
    "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content",
    "run_command", "send_command_input", "command_status", "read_url_content",
    "search_web", "browser_subagent",
})
# Headless permissions use action categories, not canonical tool names.
# Preserve tool-shaped entries emitted by older integrations as well.
# https://antigravity.google/docs/permissions?tab=cli#supported-cli-actions-and-matching-rules
HEADLESS_ACTIONS = TOOLS | frozenset({
    "read_file", "write_file", "read_url", "execute_url", "command", "unsandboxed", "mcp",
})
CODES = frozenset({
    "SUCCESS", "ERROR", "FAILED", "FAILURE", "CANCELLED", "INTERRUPTED", "TIMEOUT",
    "DENIED", "PERMISSION_DENIED", "ACCESS_DENIED", "UNAUTHORIZED", "UNAUTHENTICATED",
    "POLICY_DENIED", "POLICY_VIOLATION", "SAFETY", "SAFETY_POLICY", "SANDBOX_DENIED",
    "USER_DENIED", "NOT_AUTHORIZED", "RESOURCE_EXHAUSTED", "RATE_LIMITED",
    "INTERNAL", "UNAVAILABLE", "INVALID_ARGUMENT", "NOT_FOUND", "INPUT_TOO_LARGE",
    "CONTEXT_WINDOW_EXCEEDED", "MODEL_NOT_FOUND", "MAX_OUTPUT_TOKENS",
})
TARGET_FIELDS = (
    "TargetFile", "AbsolutePath", "DirectoryPath", "SearchDirectory", "Cwd", "Url",
    "path", "file_path", "directory", "cwd", "url",
)
LIMIT = 16
COMMAND_DENIAL_DIAGNOSTIC = "保留的原生证据包含命令操作拒绝，具体规则未明"
TOOL_DENIAL_DIAGNOSTIC = "保留的原生证据包含工具操作拒绝，具体规则未明"
DENIAL_DIAGNOSTICS = frozenset({COMMAND_DENIAL_DIAGNOSTIC, TOOL_DENIAL_DIAGNOSTIC})
MAX_RETRY_AFTER_SECONDS = 86400
# Only these shallow native error fields are examined; no payload/header traversal.
HTTP_FIELDS = ("http_status", "http_status_code", "httpStatus", "status_code", "statusCode")
RETRY_FIELDS = ("Retry-After", "retry_after", "retryAfter", "retry_after_seconds", "retryAfterSeconds")
PUBLIC_CODE = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(sorted(CODES - {"SUCCESS"})) + r")(?![A-Za-z0-9_])")
HTTP_MARKER = re.compile(
    r"(?<![\w./\\-])(?:HTTP(?:/[0-9](?:\.[0-9])?)?(?:[ \t]+status(?:[ \t]+code)?)?"
    r"(?:[ \t]*[:=][ \t]*|[ \t]+)|(?:\"(?:" + "|".join(HTTP_FIELDS) + r")\"|(?:"
    + "|".join(HTTP_FIELDS) + r"))[ \t]*[:=][ \t]*)(?:\"(?P<quoted>[1-5][0-9]{2})\"|"
    r"(?P<bare>[1-5][0-9]{2}))(?![\w./\\-])", re.I)
KEYWORD_SIGNALS = {
    "rate_limit": r"\b(?:rate[ _-]limit(?:ed|ing)?|too many requests)\b",
    "capacity": r"\bcapacity\b", "quota": r"\bquota\b",
    "authentication": r"\b(?:authentication|unauthenticated|unauthorized)\b",
    "permission": r"\b(?:permission|access denied)\b",
    "timeout": r"\b(?:timeout|timed out)\b", "connection": r"\bconnection\b",
}
RFC3339 = (r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
           r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
HTTP_DATE = (r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} "
             r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT")
RETRY_VALUE = "(?:" + HTTP_DATE + "|" + RFC3339 + r"|[0-9]{1,6})"
RETRY_MARKER = re.compile(
    r"(?<![\w./\\-])(?:\"(?P<quoted_key>" + "|".join(RETRY_FIELDS) + r")\"|(?P<key>"
    + "|".join(RETRY_FIELDS) + r"))[ \t]*[:=][ \t]*(?:\"(?P<quoted>" + RETRY_VALUE
    + r")\"|(?P<bare>" + RETRY_VALUE + r"))(?!\s*,\s*\d)(?=[ \t]*(?:$|[\r\n,;}\])]))", re.I)


# Only complete, byte-identical native status messages qualify. Combined or unrecognised
# output stays unresolved, including a warning followed by an error in a later chunk.
_CODEX_STDIN_NOTICES = {
    (len(line), hashlib.sha256(line).hexdigest())
    for message in (b"Reading prompt from stdin...", b"Reading additional input from stdin...")
    for line in (message + b"\n", message + b"\r\n")
}
CODEX_MODEL_REFRESH_TIMEOUT = "codex_model_refresh_timeout"
CODEX_ROUTING_TIMEOUT = "workspace routing discovery timed out"
CODEX_ROUTING_FAILED = "workspace routing discovery failed"
_REFRESH_SUFFIX = b" ERROR codex_models_manager::manager: failed to refresh available models: request timed out\n"
_TIMEOUT_LINES = (
    _REFRESH_SUFFIX,
    b" ERROR codex_models_manager::manager: failed to initialize model catalog: request timed out\n",
    b'  WARN codex_mcp_startup: MCP server unavailable server_name="codex_apps" reason="startup timed out"\n',
)
_STAMP_LENGTH = len("2000-01-01T00:00:00.000000Z")
_REFRESH_LENGTH = _STAMP_LENGTH + len(_REFRESH_SUFFIX)
_MAX_RECEIVE_TIME = datetime.max.replace(tzinfo=timezone.utc).timestamp()


def stderr_classification(kind, stream, *, timestamp=None):
    if (kind != "codex" or not isinstance(stream, dict) or type(stream.get("bytes")) is not int
            or not isinstance(stream.get("sha256"), str)):
        return "unclassified"
    if (stream["bytes"], stream["sha256"]) in _CODEX_STDIN_NOTICES:
        return "codex_stdin_notice"
    if stream["bytes"] == _REFRESH_LENGTH and isinstance(timestamp, str) and len(timestamp) == _STAMP_LENGTH:
        try:
            stamp = datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            return "unclassified"
        if (stamp.isoformat(timespec="microseconds") + "Z" == timestamp
                and digest(timestamp.encode("ascii") + _REFRESH_SUFFIX) == stream["sha256"]):
            return CODEX_MODEL_REFRESH_TIMEOUT
    return "unclassified"


def verified_refresh_timeout(fact, *, received=None):
    """Verify one exact diagnostic, including receipts predating timestamp capture."""
    stream = fact.get("streams", {}).get("stderr")
    if (fact.get("kind") != "codex" or not isinstance(stream, dict)
            or type(stream.get("bytes")) is not int or stream["bytes"] != _REFRESH_LENGTH
            or type(stream.get("chunks")) is not int or stream["chunks"] < 1
            or not isinstance(stream.get("sha256"), str) or len(stream["sha256"]) != 64
            or fact.get("stderr_sample_truncated") is not False
            or fact.get("stderr_signals") != native_signals(_REFRESH_SUFFIX.decode("ascii"))):
        return False
    if "stderr_timestamp" in fact:
        label = stderr_classification("codex", stream, timestamp=fact["stderr_timestamp"])
        return fact.get("stderr_classification") == label == CODEX_MODEL_REFRESH_TIMEOUT
    if (fact.get("stderr_classification") != "unclassified" or stream["chunks"] != 1
            or type(received) not in (float, int) or not 0 < received < _MAX_RECEIVE_TIME):
        return False
    # Older records have no timestamp. Bound candidate instants to the 100 ms before
    # the single read. Only an exact match of the complete stream can qualify.
    end = round(received * 1_000_000)
    last_second = None
    for moment in range(end, end - 100_000, -1):
        seconds, micros = divmod(moment, 1_000_000)
        if seconds != last_second:
            prefix = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.")
            last_second = seconds
        message = f"{prefix}{micros:06d}Z".encode("ascii") + _REFRESH_SUFFIX
        if digest(message) == stream["sha256"]:
            return True
    return False


def opaque(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return {"type": type(value).__name__, "bytes": len(encoded), "sha256": digest(encoded)}


def code(value, allowed=CODES):
    return {"value": value if type(value) is str and value in allowed else "unknown",
            **opaque(value)}


def denied_action(value):
    # Headless JSONDeniedAction uses action/display_name; internal protobuf uses tool_name/args/reason.
    # Legacy string entries and unknown extensions remain explicitly opaque.
    result = {"fingerprint": opaque(value), "tool": code(None, TOOLS), "reason": code(None)}
    if type(value) is str:
        result["tool"] = code(value, TOOLS)
    elif type(value) is dict:
        result["fields_present"] = {field: field in value for field in
            ("action", "display_name", "tool_name", "toolName", "args", "reason_code", "reason")}
        if "action" in value or "display_name" in value:
            result["wire_shape"] = "headless_action_display"
            result["headless_action"] = code(value.get("action"), HEADLESS_ACTIONS)
            result["display_name"] = opaque(value.get("display_name"))
        result["tool"] = code(value.get("tool_name", value.get("toolName")), TOOLS)
        reason = value.get("reason_code", value.get("reason"))
        result["reason"] = code(reason)
        if "reason_code" in value or "reason" in value:
            result["reason_signals"] = native_signals(reason)
        args = value.get("args")
        result["arguments"] = opaque(args)
        targets = []
        if type(args) is dict:
            for field in TARGET_FIELDS:
                target = args.get(field)
                if type(target) is not str:
                    continue
                # No hostname, URL userinfo/query, basename or path segment is emitted.
                kind = ("https_url" if target.startswith("https://") else
                        "http_url" if target.startswith("http://") else
                        "file_url" if target.startswith("file://") else
                        "absolute_path" if target.startswith("/") else
                        "windows_path" if re.match(r"^[A-Za-z]:[\\/]", target) else "opaque")
                targets.append({"field": field, "kind": kind, **opaque(target)})
        result["targets"] = targets
    return result


def retry_after_marker(value, *, seconds_only=False):
    """Normalize only bounded whole seconds or a strict timezone-bearing date."""
    if type(value) is int or (type(value) is str and re.fullmatch(r"[0-9]{1,6}", value)):
        seconds = int(value)
        return {"kind": "seconds", "value": seconds} if 0 <= seconds <= MAX_RETRY_AFTER_SECONDS else None
    if type(value) is not str or seconds_only:
        return None
    try:
        if re.fullmatch(HTTP_DATE, value):
            parsed = parsedate_to_datetime(value)
            if format_datetime(parsed, usegmt=True) != value:
                return None  # Includes a mismatched weekday.
        elif re.fullmatch(RFC3339, value) and not value.endswith("-00:00"):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            return None
        return {"kind": "utc_datetime", "value": parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    except (ValueError, OverflowError):
        return None


def native_signals(value):
    """Text/field markers only, never an HTTP receipt, root cause or retry grant."""
    texts = [value] if type(value) is str else []
    statuses, public_codes, keywords, retries = set(), set(), set(), []

    def observe_retry(key, raw):
        marker = retry_after_marker(raw, seconds_only=key.lower() in {"retry_after_seconds", "retryafterseconds"})
        if marker is not None and marker not in retries and len(retries) <= LIMIT:
            retries.append(marker)

    if type(value) is dict:
        texts = [value[key] for key in ("code", "type", "message") if type(value.get(key)) is str]
        for key in HTTP_FIELDS:
            status = value.get(key)
            if type(status) is int and 100 <= status <= 599:
                statuses.add(status)
            elif type(status) is str and re.fullmatch(r"[1-5][0-9]{2}", status):
                statuses.add(int(status))
        for key in RETRY_FIELDS:
            observe_retry(key, value.get(key))
    for text in texts:
        public_codes.update(PUBLIC_CODE.findall(text))
        statuses.update(int(match["quoted"] or match["bare"]) for match in HTTP_MARKER.finditer(text))
        keywords.update(name for name, pattern in KEYWORD_SIGNALS.items() if re.search(pattern, text, re.I))
        for match in RETRY_MARKER.finditer(text):
            observe_retry(match["quoted_key"] or match["key"], match["quoted"] or match["bare"])
    return {"authority": "native_text_or_field_markers_only",
            "public_codes": sorted(public_codes)[:LIMIT], "http_status_markers": sorted(statuses)[:LIMIT],
            "keyword_signals": sorted(keywords), "retry_after_markers": retries[:LIMIT],
            "truncated": any(len(rows) > LIMIT for rows in (public_codes, statuses, retries))}


def native_error(value):
    result = {"fingerprint": opaque(value), "code": code(None), "observed_signals": native_signals(value)}
    if type(value) is dict:
        result["code"] = code(value.get("code", value.get("type")))
    elif type(value) is str:
        result["code"] = code(value)
    return result


_ROUTING = {
    index: native_error(f"Reconnecting... {index}/5 ({CODEX_ROUTING_FAILED})")
    for index in range(1, 6)
}
_WEBSOCKET_RECONNECTS = tuple(
    {"source": "error", **native_error(
        f"Reconnecting... {index}/5 (stream disconnected before completion: "
        "websocket closed by server before response.completed)")}
    for index in range(1, 6)
)
_STREAM_RECONNECTS = _WEBSOCKET_RECONNECTS + tuple(
    {"source": "error", **native_error(f"Reconnecting... {index}/5 (request timed out)")}
    for index in range(1, 6)
)


def routing_retry(row):
    """Recognize both historical fingerprints and newly labelled observations."""
    for index, expected in _ROUTING.items():
        original = {"source": "error", **expected}
        if row == original or row == {**original, "workspace_routing_retry": index}:
            return index
    return None


def verified_routing_errors(fact):
    errors = fact.get("errors")
    return (fact.get("kind") == "codex" and fact.get("last_terminal") == {"event": "turn.completed"}
            and type(fact.get("error_count")) is int and isinstance(errors, list)
            and 0 < len(errors) == fact["error_count"] <= LIMIT and fact.get("errors_truncated") is False
            and all(routing_retry(row) for row in errors))


def _diagnostic_lines(kind, prefix, truncated):
    """Frame complete lines independently of pipe reads. Never hash a partial line as complete."""
    lines = prefix.split(b"\n")
    tail = lines.pop()
    framed = [line + b"\n" for line in lines[:LIMIT]]
    if tail and not truncated and len(framed) < LIMIT:
        framed.append(tail)
    records = []
    for line in framed:
        stream = {"bytes": len(line), "sha256": digest(line)}
        stamp = line[:_STAMP_LENGTH].decode("ascii", errors="replace")
        label = stderr_classification(kind, stream, timestamp=stamp)
        entry = {**stream, "classification": label, "signals": native_signals(line.decode(errors="replace"))}
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", stamp):
            entry["timestamp"] = stamp
        records.append(entry)
    return {"stderr_lines": records, "stderr_lines_truncated": truncated or sum(map(len, framed)) != len(prefix)}


def verified_refresh_lines(fact):
    """Rebuild the entire stream. Individual labels cannot excuse another byte."""
    lines = fact.get("stderr_lines")
    if (fact.get("kind") != "codex" or not isinstance(lines, list) or not 2 <= len(lines) <= LIMIT
            or fact.get("stderr_lines_truncated") is not False or fact.get("stderr_sample_truncated") is not False
            or fact.get("stderr_classification") != "unclassified"):
        return False
    payload = bytearray()
    for row in lines:
        stamp = row.get("timestamp") if isinstance(row, dict) else None
        if (not isinstance(stamp, str) or not stamp.isascii()
                or stderr_classification("codex", row, timestamp=stamp) != CODEX_MODEL_REFRESH_TIMEOUT):
            return False
        payload.extend(stamp.encode("ascii") + _REFRESH_SUFFIX)
    stream = fact["streams"]["stderr"]
    return (len(payload) == stream.get("bytes") and digest(bytes(payload)) == stream.get("sha256")
            and _diagnostic_lines("codex", bytes(payload), False)["stderr_lines"] == lines
            and native_signals(payload.decode("ascii")) == fact.get("stderr_signals"))


def _completed_stream(fact):
    """Require a complete reply after the last error and a single successful terminal."""
    errors = fact.get("errors")
    if (fact.get("version") != 1 or fact.get("authority") != "provider_failure_observation"
            or fact.get("kind") != "codex" or fact.get("category") != "controller_rejected"
            or fact.get("phase") not in ("terminal_validation", "structured_response", "response_schema_validation")
            or fact.get("returncode") != 0 or fact.get("os_errno") is not None
            or fact.get("projection_complete") is not True or fact.get("result_seen") is not True
            or fact.get("decoder_finished") is not True or fact.get("decoder_error_present") is not False
            or fact.get("terminal_count") != 1 or fact.get("last_terminal") != {"event": "turn.completed"}
            or fact.get("terminal_failure_count") != 0 or fact.get("terminal_failures") != []
            or fact.get("terminal_failures_truncated") is not False or fact.get("unresolved_activity")
            or fact.get("tool_error_count") != 0 or fact.get("tool_errors") != []
            or fact.get("tool_errors_truncated") is not False or fact.get("result_agreement")
            or fact.get("unverified_lines") or fact.get("stdout_lines_truncated")
            or type(fact.get("error_count")) is not int or not isinstance(errors, list)
            or not 0 < len(errors) == fact["error_count"] <= LIMIT or fact.get("errors_truncated") is not False):
        return False
    sources = ["controller." + fact["phase"], "error"]
    streams = fact.get("streams")
    if streams == {}:
        return fact.get("error_sources") == sources and not any(k.startswith("stderr_") for k in fact)
    if (not isinstance(streams, dict) or set(streams) != {"stderr"} or not isinstance(streams["stderr"], dict)
            or fact.get("error_sources") != [*sources, "stderr"] or fact.get("stderr_sample_truncated") is not False
            or fact.get("stderr_lines_truncated") is not False):
        return False
    stream = streams["stderr"]
    if (type(stream.get("chunks")) is not int or type(stream.get("bytes")) is not int
            or not 0 < stream["chunks"] <= stream["bytes"]):
        return False
    return True


def verified_websocket_reconnect(fact):
    """Recognize only recovered Codex disconnects, never a verdict or a retry grant."""
    if not _completed_stream(fact) or any(row not in _STREAM_RECONNECTS for row in fact["errors"]):
        return False
    if not fact["streams"]:
        return True
    stream = fact["streams"]["stderr"]
    if verified_refresh_lines(fact):
        return True
    if verified_refresh_timeout(fact):
        payload = fact["stderr_timestamp"].encode("ascii") + _REFRESH_SUFFIX
        return fact.get("stderr_lines") == _diagnostic_lines("codex", payload, False)["stderr_lines"]
    return stderr_classification("codex", stream) == fact.get("stderr_classification") == "codex_stdin_notice"


def completed_reconnect_candidate(fact):
    """Only a reason to inspect an independent transcript. Never authorize a retry or a result."""
    errors = fact.get("errors")
    if (not _completed_stream(fact) or fact["phase"] != "terminal_validation"
            or not any(row in _STREAM_RECONNECTS for row in errors)):
        return False

    def neutral(signals, codes=()):
        return (signals.get("authority") == "native_text_or_field_markers_only"
                and signals.get("truncated") is False and signals.get("http_status_markers") == []
                and signals.get("retry_after_markers") == [] and set(signals["public_codes"]) <= set(codes)
                and set(signals["keyword_signals"]) <= {"connection", "timeout"})

    for row in errors:
        if (row.get("source") != "error" or row.get("code") != {"value": "unknown", **row["fingerprint"]}
                or row["fingerprint"]["type"] != "str" or not neutral(row["observed_signals"])):
            return False
    if not fact["streams"]:
        return True
    lines = fact.get("stderr_lines") or []
    return (0 < len(lines) <= LIMIT
        and sum(row["bytes"] for row in lines) == fact["streams"]["stderr"]["bytes"]
        and all(neutral(row["signals"], {"ERROR"}) for row in lines)
        and neutral(fact["stderr_signals"], {"ERROR"}))


def routing_terminal(fact):
    """An exact failed Codex turn explains the outage, independently of retry eligibility."""
    if not (fact.get("authority") == "provider_failure_observation" and fact.get("version") == 1
            and fact.get("kind") == "codex" and fact.get("phase") == "terminal_validation"
            and fact.get("category") == "terminal_failure" and fact.get("projection_complete") is True
            and fact.get("terminal_count") == fact.get("terminal_failure_count") == 1
            and fact.get("terminal_failures_truncated") is False
            and fact.get("terminal_failures") == [fact.get("last_terminal")]):
        return None
    for message in (CODEX_ROUTING_TIMEOUT, CODEX_ROUTING_FAILED):
        if fact.get("last_terminal") == {"event": "turn.failed", "error": native_error({"message": message})}:
            return message
    return None


def routing_timeout(fact):
    return routing_terminal(fact) == CODEX_ROUTING_TIMEOUT


def routing_failure_events(fact, *, review=False, screen=False):
    """Validate the complete failed turn and reconnect order, independently of stderr."""
    terminal = routing_terminal(fact)
    if (not terminal or not screen and terminal != CODEX_ROUTING_TIMEOUT
            or fact.get("returncode") != 1 or fact.get("os_errno") is not None
            or fact.get("result_seen") is not True or fact.get("decoder_finished") is not False
            or fact.get("decoder_error_present") is not True or fact.get("tool_errors") != []
            or fact.get("tool_error_count") != 0 or fact.get("tool_errors_truncated") is not False
            or fact.get("errors_truncated") is not False or fact.get("stdout_counts")
            or fact.get("result_agreement") or (not review and fact.get("unresolved_activity")
                and not (screen and fact.get("routing_screen_activity") == "empty_file"))):
        return False
    errors = fact.get("errors")
    if not isinstance(errors, list) or not 1 <= len(errors) == fact.get("error_count") <= LIMIT:
        return False
    last = {"source": "error", **native_error(terminal)}
    retries = [{"source": "error", **native_error(f"Reconnecting... {n}/5 ({terminal})")}
               for n in range(1, 6)]
    # Codex may omit the first notice, or restart the counter after reconnecting.
    sequence = retries * (LIMIT // len(retries) + 1)
    if errors[-1] != last:
        return False
    for i, row in enumerate(errors[:-1], 1 - len(errors)):
        if row != sequence[i] and not ((review or terminal == CODEX_ROUTING_FAILED)
                                       and routing_retry(row) == i % 5 + 1):
            return False
    return True


def verified_routing_timeout(fact):
    """Reject mixed failures. Reconstruct all stderr bytes including line endings."""
    return routing_failure_events(fact) and verified_routing_diagnostics(fact)


def verified_routing_diagnostics(fact):
    sources = ["controller.terminal_validation", "error", "turn.failed"]
    streams = fact.get("streams")
    if not streams:
        return streams == {} and fact.get("error_sources") == sources and not any(k.startswith("stderr_") for k in fact)
    if (not isinstance(streams, dict) or set(streams) != {"stderr"}
            or fact.get("error_sources") != sorted([*sources, "stderr"])
            or fact.get("stderr_lines_truncated") is not False or fact.get("stderr_sample_truncated") is not False):
        return False
    lines = fact.get("stderr_lines")
    if not isinstance(lines, list) or not 1 <= len(lines) <= LIMIT:
        return False
    content = b""
    for row in lines:
        stamp = row.get("timestamp") if isinstance(row, dict) else None
        if not isinstance(stamp, str) or not stamp.isascii() or len(stamp) != _STAMP_LENGTH:
            return False
        try:
            datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            return False
        for suffix in _TIMEOUT_LINES:
            line = stamp.encode("ascii") + suffix
            if digest(line) == row.get("sha256"):
                content += line
                break
        else:
            return False
    stream = streams["stderr"]
    return (isinstance(stream, dict) and type(stream.get("chunks")) is int and 0 < stream["chunks"] <= len(content)
            and stream.get("bytes") == len(content)
            and stderr_classification("codex", stream, timestamp=lines[0]["timestamp"]) == fact.get("stderr_classification")
            and stream.get("sha256") == digest(content) and native_signals(content.decode()) == fact.get("stderr_signals")
            and _diagnostic_lines("codex", content, False)["stderr_lines"] == lines)


class NativeProtocolIncompatible(ProviderError):
    """An observed capability refusal, never transport retry or failover authority."""

    user_reason = "模型调用的完成记录或结果一致性未通过核对。"


class NativeStdoutRejected(NativeProtocolIncompatible):
    code = "PROVIDER_STDOUT_UNVERIFIED"
    user_reason = "模型调用已结束，标准输出中有未核实的事件，结果未被采纳。"


def _codex_event(line):
    """Decode Codex stdout independently of the model's structured answer schema."""
    search = None

    def object_from_pairs(pairs):
        nonlocal search
        obj = dict(pairs)
        if len(obj) == len(pairs):
            return obj
        # Codex exec flattens the web search's execution ID into the progress
        # item, which already has an ID. Keep both and verify the enclosing
        # event below so the exception cannot apply to arbitrary nested data.
        keys = [key for key, _ in pairs]
        expected = ["id", "type", "id", "query", "action"]
        if (search is not None or keys not in (expected, expected + ["results"])
                or obj["type"] != "web_search" or not re.fullmatch(r"item_[0-9]+", pairs[0][1])
                or not re.fullmatch(r"exec-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", obj["id"])
                or not isinstance(obj["query"], str) or not isinstance(obj["action"], dict)
                or obj["action"].get("type") not in ("other", "search", "open_page", "find_in_page")
                or not isinstance(obj.get("results", []), list)):
            raise ValueError("Duplicate key in Codex event")
        obj["search_id"], obj["id"] = obj["id"], pairs[0][1]
        search = obj
        return obj

    event = json.loads(line, object_pairs_hook=object_from_pairs)
    if search is not None and (
            not isinstance(event, dict) or set(event) != {"type", "item"} or event["item"] is not search
            or event["type"] not in ("item.started", "item.completed")
            or event["type"] == "item.started" and (
                search["query"] or search["action"] != {"type": "other"} or "results" in search)):
        raise ValueError("Unexpected Codex search event")
    return event


class ProviderFailureFacts:
    """Observe protocol facts independently of the decoder's acceptance decisions."""

    def __init__(self, kind):
        self.kind = kind
        self.result_seen = False
        self.projection_complete = True
        self.terminal_count = 0
        self.last_terminal = None
        self._protocol_session = None
        self._protocol_session_drift = False
        self._protocol_activity_after_terminal = False
        self._interrupted_tool_failure = False
        self._unclassified_error = False
        self._awaiting_reconnect_reply = False
        self.failures = []
        self.failure_count = 0
        self.errors = []
        self.error_count = 0
        self.tool_errors = []
        self.tool_error_count = 0
        self.sources = set()
        self.streams = {}
        self._stderr_prefix = bytearray()
        self._line = 0
        self._events = 0
        self._stdout_counts = {}
        self._stdout_lines = []
        self.result_agreement = None

    def parse_event(self, line, load_json):
        """Parse one stdout frame. Only exact, content-free framing exceptions are benign."""
        self._line += 1
        offset = None
        harmless = False
        if self.kind == "codex" and not line.strip(b" \t\r"):
            category, harmless = "blank", True
        elif (self.kind == "codex" and not self._events and not self._stdout_counts.get("stdin_notice")
              and (len(line) + 1, hashlib.sha256(line + b"\n").hexdigest()) in _CODEX_STDIN_NOTICES):
            category, harmless = "stdin_notice", True
        else:
            try:
                event = _codex_event(line) if self.kind == "codex" else load_json(line)
            except UnicodeDecodeError as error:
                category, offset = "invalid_encoding", error.start
            except json.JSONDecodeError as error:
                category, offset = "invalid_json", error.pos
            except (TypeError, ValueError, RecursionError):
                # Includes duplicate fields rejected by the strict loader.
                category = "strict_json_rejected"
            else:
                if isinstance(event, dict):
                    self._events += 1
                    return event
                category = "non_object"
        self._stdout_counts[category] = self._stdout_counts.get(category, 0) + 1
        if harmless:
            return None
        self.stream("stdout_non_json", line)
        if len(self._stdout_lines) < 64:
            self._stdout_lines.append({
                "line": self._line, "classification": category, "bytes": len(line),
                "sha256": hashlib.sha256(line).hexdigest(), "offset": offset,
                "phase": "after_terminal" if self.result_seen else "events" if self._events else "prefix",
                "signals": native_signals(line[:4096].decode(errors="replace")),
                "sample_truncated": len(line) > 4096,
            })
        return None

    def stdout_summary(self):
        if not self._stdout_counts:
            return {}
        return {"stdout_counts": dict(self._stdout_counts),
                "unverified_lines": self.streams.get("stdout_non_json", {}).get("chunks", 0)}

    def stream(self, source, chunk):
        state = self.streams.setdefault(source, {"bytes": 0, "chunks": 0, "digest": hashlib.sha256()})
        if source == "stderr" and len(self._stderr_prefix) < 4096:
            self._stderr_prefix.extend(chunk[:4096 - len(self._stderr_prefix)])
        state["bytes"] += len(chunk)
        state["chunks"] += 1
        state["digest"].update(chunk)
        self.sources.add(source)

    def _error(self, source, value, *, exact_envelope=True):
        if not exact_envelope:
            self._unclassified_error = True
        self.sources.add(source)
        self.error_count += 1
        if len(self.errors) < LIMIT:
            row = {"source": source, **native_error(value)}
            if self.kind == "codex" and (index := routing_retry(row)):
                if exact_envelope:
                    row["workspace_routing_retry"] = index
                else:
                    # A familiar message does not classify other fields on the event.
                    row["unclassified_envelope"] = True
            self.errors.append(row)

    def event(self, event):
        if self.kind == "codex" and event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                self._awaiting_reconnect_reply = False
            if isinstance(item, dict) and (item.get("error") or item.get("status") in {"failed", "denied"}
                                          or item.get("exit_code") not in (None, 0)):
                self._interrupted_tool_failure = True
        session = (event.get("thread_id") if self.kind == "codex" and event.get("type") == "thread.started"
                   else event.get("conversation_id") if self.kind == "antigravity" else None)
        if session:
            self._observe_protocol_session(session)
        if self.kind == "antigravity" and event.get("event") in ("init", "step_update") and self.result_seen:
            self._protocol_activity_after_terminal = True
        if self.kind == "antigravity" and event.get("event") == "step_update":
            step = event.get("step_update")
            if type(step) is dict and "conversation_id" in step:
                self._observe_protocol_session(step["conversation_id"])
            if type(step) is not dict or step.get("step_type") != "tool":
                return
            info = step.get("tool_info")
            if type(info) is not dict or info.get("error") is None:
                return
            # Error-bearing events, not a count of distinct failed/denied actions.
            # Do not infer a link to terminal denials or promote these to terminal failure.
            self.sources.add("step_update.tool_info.error")
            self.tool_error_count += 1
            if len(self.tool_errors) < LIMIT:
                self.tool_errors.append({"tool": code(step.get("tool_name"), TOOLS),
                    "tool_info_name": code(info.get("name"), TOOLS), "error": native_error(info["error"])})
        elif self.kind == "antigravity" and event.get("event") == "result":
            self.result_seen = True
            result = event.get("result", event)
            if type(result) is not dict:
                self._error("result.structure", result)
                return
            if result.get("conversation_id"):
                self._observe_protocol_session(result["conversation_id"])
            denied = result.get("denied_actions")
            terminal = {"event": "result", "status": code(result.get("status")),
                        "denied_actions_present": bool(denied)}
            if result.get("error"):
                terminal["error"] = native_error(result["error"])
                self.sources.add("result.error")
            if denied:
                self.sources.add("result.denied_actions")
                rows = denied if type(denied) is list else [denied]
                terminal.update(denied_action_count=len(rows),
                                denied_actions=[denied_action(row) for row in rows[:LIMIT]],
                                denied_actions_truncated=len(rows) > LIMIT)
            failed = result.get("status") != "SUCCESS" or bool(denied)
            if result.get("status") != "SUCCESS":
                self.sources.add("result.status")
            self._terminal(terminal, failed)
        elif self.kind == "codex":
            typ = event.get("type")
            if type(typ) is not str:
                return
            if typ in {"turn.completed", "turn.failed"}:
                self.result_seen = True
                terminal = {"event": typ}
                if typ == "turn.failed":
                    if set(event) != {"type", "error"}:
                        self._unclassified_error = True
                    self.sources.add("turn.failed")
                    terminal["error"] = native_error(event.get("error"))
                self._terminal(terminal, typ == "turn.failed")
            elif typ == "error":
                self._awaiting_reconnect_reply = True
                self._error("error", event.get("error", event.get("message")),
                            exact_envelope=set(event) == {"type", "message"})

    def clean_interruption(self):
        """Only an unfinished turn with no refusal or unresolved diagnostics may be retired."""
        stderr = self.streams.get("stderr")
        return (self.projection_complete and not self.result_seen and not self.terminal_count
                and not self.error_count and not self.tool_error_count and not self._protocol_session_drift
                and not self._interrupted_tool_failure
                and not (self.sources - {"stderr"})
                and (not stderr or stderr_classification(self.kind, {
                    "bytes": stderr["bytes"], "sha256": stderr["digest"].hexdigest()}) == "codex_stdin_notice"))

    def interrupted_draft_session(self):
        """Bind an unfinished turn for a local draft comparison. Never authorize a retry."""
        if (self.kind != "codex" or not self._protocol_session or self._protocol_session_drift
                or not self.projection_complete or self.result_seen or self.terminal_count
                or self._interrupted_tool_failure or self.tool_error_count or self._unclassified_error
                or self.sources - {"stderr", "error"} or self.error_count != len(self.errors)
                or any(row not in _WEBSOCKET_RECONNECTS for row in self.errors)):
            return None
        signals = native_signals(self._stderr_prefix.decode(errors="replace"))
        if ({"permission", "authentication"} & set(signals["keyword_signals"])
                or {401, 403} & set(signals["http_status_markers"])):
            return None
        return digest(self._protocol_session)

    def _observe_protocol_session(self, session):
        if type(session) is not str:
            self._protocol_session_drift = True
        elif self._protocol_session is None:
            self._protocol_session = session
        elif session != self._protocol_session:
            self._protocol_session_drift = True

    def _terminal(self, terminal, failed):
        self.terminal_count += 1
        self.last_terminal = terminal
        if failed:
            self.failure_count += 1
            if len(self.failures) < LIMIT:
                self.failures.append(terminal)



    def require_compatible_protocol(self, decoder, *, returncode, expected_session=None):
        """Evaluate current native events, not a version label or capability claim.

        This is only a parser/terminal check. It does not prove a native tool
        permission, isolation, cleanup, or any previous session's capability.
        """
        terminal = self.last_terminal or {}
        success = (terminal == {"event": "turn.completed"} if self.kind == "codex" else
                   terminal == {"event": "result", "status": code("SUCCESS"), "denied_actions_present": False}
                   if self.kind == "antigravity" else False)
        if (decoder.kind != self.kind or returncode != 0 or not self.result_seen
                or not self.projection_complete or self.terminal_count != 1 or self.failure_count
                or self._protocol_activity_after_terminal or not success or not decoder.finished or decoder.error):
            raise NativeProtocolIncompatible("Selected provider operation did not demonstrate a complete structured protocol")
        if "stdout_non_json" in self.sources:
            raise NativeStdoutRejected("Selected provider operation did not demonstrate a complete structured protocol"
                                       " (unverified stdout events)")
        if expected_session is not None and (not expected_session or self._protocol_session_drift
                or self._protocol_session != expected_session or decoder.session != expected_session):
            raise NativeProtocolIncompatible("Selected provider did not demonstrate continuation of the required native session")

    def record(self, *, run_id, attempt, stage, operation, provider, input_identity,
               process, decoder, phase, error):
        # These categories describe observed boundaries, not inferred root causes.
        category = ("start_failed" if process is None else
                    "terminal_failure" if self.failure_count else
                    "nonzero_exit" if process.returncode not in {None, 0} else
                    "incomplete_result" if not decoder.finished else "controller_rejected")
        streams = {source: {"bytes": state["bytes"], "chunks": state["chunks"], "sha256": state["digest"].hexdigest()}
                   for source, state in self.streams.items()}
        diagnostic = {}
        reconnect = any(row in _STREAM_RECONNECTS for row in self.errors)
        if self.kind == "codex" and (self.failure_count or reconnect) and (
                self._interrupted_tool_failure or self._protocol_session_drift or self._unclassified_error
                or reconnect and self._awaiting_reconnect_reply):
            diagnostic["unresolved_activity"] = True
        if self._stdout_counts:
            diagnostic.update(self.stdout_summary(), stdout_lines=self._stdout_lines)
            diagnostic["stdout_lines_truncated"] = diagnostic["unverified_lines"] > len(self._stdout_lines)
            if self.kind == "codex":
                diagnostic["stdout_protocol"] = "codex-search-ids-v1"
        if self.result_agreement:
            diagnostic["result_agreement"] = self.result_agreement
        if "stderr" in streams:
            sample = self._stderr_prefix.decode(errors="replace")
            stamp = sample[:_STAMP_LENGTH]
            classification = stderr_classification(self.kind, streams["stderr"], timestamp=stamp)
            diagnostic["stderr_classification"] = classification
            if classification == CODEX_MODEL_REFRESH_TIMEOUT:
                diagnostic["stderr_timestamp"] = stamp
            diagnostic["stderr_signals"] = native_signals(sample)
            diagnostic["stderr_sample_truncated"] = streams["stderr"]["bytes"] > len(self._stderr_prefix)
            if self.kind == "codex":
                diagnostic.update(_diagnostic_lines(self.kind, bytes(self._stderr_prefix),
                                                    diagnostic["stderr_sample_truncated"]))
        return {
            **diagnostic,
            "version": 1, "authority": "provider_failure_observation",
            "run_id": run_id, "attempt": attempt, "stage": stage, "operation": operation,
            "provider": provider, "kind": self.kind, "input_identity": input_identity,
            "phase": phase, "category": category,
            "returncode": process.returncode if process is not None else None,
            "result_seen": self.result_seen, "projection_complete": self.projection_complete,
            "decoder_finished": decoder.finished,
            "decoder_error_present": bool(decoder.error),
            "terminal_count": self.terminal_count, "last_terminal": self.last_terminal,
            "terminal_failure_count": self.failure_count, "terminal_failures": self.failures,
            "terminal_failures_truncated": self.failure_count > len(self.failures),
            "error_count": self.error_count, "errors": self.errors,
            "errors_truncated": self.error_count > len(self.errors),
            "tool_error_count": self.tool_error_count, "tool_errors": self.tool_errors,
            "tool_errors_truncated": self.tool_error_count > len(self.tool_errors),
            "error_sources": sorted(self.sources | {"controller." + phase}),
            "streams": streams,
            "os_errno": error.errno if isinstance(error, OSError) else None,
        }


def denial_diagnostic(record):
    """Presentation only, from retained safe observations, never a retry decision."""
    if (not isinstance(record, dict) or record.get("version") != 1
            or record.get("authority") != "provider_failure_observation"
            or record.get("kind") != "antigravity"
            or "result.denied_actions" not in record.get("error_sources", [])):
        return ""
    terminals = [*record.get("terminal_failures", []), record.get("last_terminal")]
    for terminal in terminals:
        if not isinstance(terminal, dict):
            continue
        for action in terminal.get("denied_actions", []):
            if not isinstance(action, dict):
                continue
            headless = action.get("headless_action", {}).get("value")
            tool = action.get("tool", {}).get("value")
            if headless in {"command", "run_command"} or tool == "run_command":
                return COMMAND_DENIAL_DIAGNOSTIC
    return TOOL_DENIAL_DIAGNOSTIC


def failure_evidence(refs):
    unique = {ref["hash"]: ref for ref in refs}
    return {"provider_failures": list(unique.values())} if unique else {}
