"""Shared eligibility is independent of the wording or workflow stage."""
import json
from types import SimpleNamespace

import pytest

from auto_agents_2.authoring import AUTHOR_SCHEMAS
from auto_agents_2.provider_failure import ProviderFailureFacts
from auto_agents_2.provider_outage import NativeActivity, classify
from auto_agents_2.provider_permissions import READ_PURPOSES
from auto_agents_2.provider_recovery import retry_policy

SESSION = "1416ca83-bde4-46d1-886d-31895aaa9011"
ROLES = sorted(set(AUTHOR_SCHEMAS) | {(stage, role) for stage, roles in READ_PURPOSES.items() for role in roles})


def test_fixed_schedule_with_verified_server_floor():
    assert [retry_policy(n, 0) for n in range(5)] == [
        ("retry_wait", 15), ("retry_wait", 60), ("retry_wait", 180),
        ("waiting_user", 0), ("waiting_user", 0)]
    assert retry_policy(0, 120) == ("retry_wait", 120)
    assert retry_policy(2, 30) == ("retry_wait", 180)
    assert retry_policy(4, 60) == ("waiting_user", 60)


def observation(kind="codex", error=None, *, before=(), after=(), output="absent", body=None, status=1,
                stderr=b"", stage="review", operation="fixture"):
    facts = ProviderFailureFacts(kind)
    activity = NativeActivity(kind)
    error = error or {"code": "UNAVAILABLE"}
    if kind == "codex":
        start = [{"type": "thread.started", "thread_id": SESSION}, {"type": "turn.started"}]
        end = {"type": "turn.failed", "error": error}
    else:
        start = [{"event": "init", "conversation_id": SESSION}]
        end = {"event": "result", "result": {"status": "ERROR", "conversation_id": SESSION,
                                              "error": error, **(body or {})}}
    for event in [*start, *before, end, *after]:
        facts.event(event)
        activity.observe(event)
    if stderr:
        facts.stream("stderr", stderr)
    value = facts.record(run_id="fixture", attempt="a", stage=stage, operation=operation, provider=kind,
                         input_identity="input", process=SimpleNamespace(returncode=status),
                         decoder=SimpleNamespace(finished=False, error=True), phase="terminal_validation", error=None)
    value["activity"] = activity.record(value, output=output, messages=False)
    return value


@pytest.mark.parametrize("stage,purpose", ROLES)
@pytest.mark.parametrize("kind", ["codex", "antigravity"])
def test_same_observation_for_every_registered_role(stage, purpose, kind):
    facts = dict(stage=stage, operation=purpose)
    assert classify(observation(kind, **facts)).category == "unavailable"
    for code in ("POLICY_DENIED", "UNAUTHENTICATED", "RESOURCE_EXHAUSTED", "CONTEXT_WINDOW_EXCEEDED",
                 "MAX_OUTPUT_TOKENS", "MODEL_NOT_FOUND", "UNKNOWN"):
        assert classify(observation(kind, {"code": code}, **facts)) is None
    assert classify(observation(kind, status=None, **facts)) is None
    assert classify(observation(kind, output="conflict", **facts)) is None


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
def test_ignore_keywords_and_do_not_store_any_diagnostic_payload(kind):
    for error in ({"message": "EXAMPLE_PRIVATE_PAYLOAD timeout HTTP 503"},
                  {"code": "RATE_LIMITED", "message": "permission denied"},
                  {"status_code": 503, "code": "UNAUTHORIZED"}, {"http_status": 429, "retry_after_seconds": -1},
                  {"code": "UNAVAILABLE", "retry_after_seconds": 999999}, {"retry_after_seconds": 10}):
        fact = observation(kind, error)
        assert not classify(fact)
        assert "EXAMPLE_PRIVATE_PAYLOAD" not in json.dumps(fact)
    for status in (408, 429, 500, 502, 503, 504):
        assert classify(observation(kind, {"status_code": status, "Retry-After": "120"})).delay == 120
    for change in ({"projection_complete": False}, {"terminal_count": 2}, {"errors_truncated": True},
                   {"result_agreement": "matched"}, {"tool_error_count": 1}, {"unresolved_activity": True}):
        assert not classify({**observation(kind), **change})
    assert not classify(observation(kind, stderr=b"unrecognized message\n"))
    assert not classify(observation(kind, after=[{"type": "error", "message": "permission denied"}]))


def test_no_mixed_failure_or_activity_replay():
    for item in ("agent_message", "command_execution", "mcp_tool_call", "web_search", "unknown"):
        assert not classify(observation(before=[{"type": "item.completed", "item": {"type": item}}]))
    for body in ({"denied_actions": ["unknown"]}, {"structured_output": {}}, {"response": "partial"},
                 {"conversation_id": "different"}):
        assert not classify(observation("antigravity", body=body))
    for name in ("run_command", "command", "other", "read_file"):
        step = {"conversation_id": SESSION, "state": "DONE", "step_type": "tool", "tool_name": name,
                "tool_info": {"name": name, "error": None}}
        fact = observation("antigravity", before=[{"event": "step_update", "step_update": step}])
        assert bool(classify(fact)) == (name == "read_file")
        step["tool_info"]["error"] = {"code": "ACCESS_DENIED"}
        assert not classify(observation("antigravity", before=[{"event": "step_update", "step_update": step}]))
