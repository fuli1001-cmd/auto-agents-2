"""Technical stops are errors, never implicit approvals or open-ended retry prompts."""
import asyncio
import errno

import httpx
import pytest
from test_decisions import setup
from test_recovery_policy import ready
from typer.testing import CliRunner

from auto_agents_2 import cli
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import (
    DocumentAcquisitionTimeout,
    DocumentAcquisitionUnavailable,
    InvalidStructuredResponse,
    ProviderError,
    RecoveryPathExhausted,
    RecoveryStopped,
    ResearchResolverUnavailable,
    ToolchainUnavailable,
)
from auto_agents_2.faults import HumanIntervention, HumanRequirement, StateConflict, known_exception
from auto_agents_2.interaction import interactive_question
from auto_agents_2.models import DocumentResult
from auto_agents_2.provider_failure import native_error
from auto_agents_2.recovery_notices import external_retry, provider_interruption
from auto_agents_2.util import digest

URL = "https://example.invalid/source?token=REDACTED_FIXTURE"


def response_error(status):
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError("fixture", request=request, response=httpx.Response(status, request=request))


def outage(status):
    return DocumentAcquisitionUnavailable(URL, response_error(status))


@pytest.mark.parametrize("failure", [
    ProviderError("HTTP 503 retryable", retryable=True), InvalidStructuredResponse("bad reply"),
    ToolchainUnavailable("node", "missing", "Install the selected version"),
    StateConflict("unknown source"), outage(401), outage(403), outage(404),
    DocumentAcquisitionUnavailable(URL, httpx.ConnectError("unknown TLS cause")),
])
async def test_technical_failure_exits_without_question_or_grant(tmp_path, monkeypatch, failure):
    engine, rid = setup(tmp_path)

    async def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(engine, "_execute", fail)
    monkeypatch.setattr(engine, "_ask", lambda *a, **kw: pytest.fail("Unexpected retry"))
    result = await engine.start(run_id=rid)
    assert result["status"] == "PAUSED" and result["data"]["last_error"] == RecoveryStopped.code
    assert not engine.store.pending(rid)
    assert "REDACTED_FIXTURE" not in result["data"]["pause_reason"]
    assert engine.store.get(rid, "recovery/current-fault")["reason_code"] == getattr(failure, "reason_code", failure.code)
    assert not any(e["kind"] == "recovery.authorized" for e in engine.store.events(rid))


@pytest.mark.parametrize("command", ["run", "resume"])
@pytest.mark.parametrize("exhausted", [True, False])
def test_cli_stop_preserves_state_and_returns_nonzero(tmp_path, monkeypatch, command, exhausted):
    engine, rid = setup(tmp_path)

    async def fail(*args, **kwargs):
        if exhausted:
            raise RecoveryPathExhausted({}, "EXAMPLE_UNTRUSTED_DECISION")
        raise RecoveryStopped("修订原型缺少可核验的新依据。", reason_code="repair_method_unconfirmed")

    monkeypatch.setattr(engine, "_execute", fail)
    monkeypatch.setattr(cli, "WorkflowEngine", lambda *a, **kw: engine)
    result = CliRunner().invoke(cli.app, [command, "--project", str(tmp_path)])
    code = RecoveryPathExhausted.code if exhausted else RecoveryStopped.code
    assert result.exit_code == 2 and code in result.output and "EXAMPLE_UNTRUSTED_DECISION" not in result.output
    assert ("已用尽" if exhausted else "修订原型") in result.output
    assert "进度已保存" in result.output and "请选择" not in result.output
    assert engine.store.run(rid)["status"] == "PAUSED" and not engine.store.pending(rid)


@pytest.mark.parametrize("failure, cause", [
    (outage(503), "HTTP 503"), (outage(429), "HTTP 429"),
    (DocumentAcquisitionTimeout("Test", 15, source_url=URL), "15 秒"),
])
async def test_external_retry_explains_the_observation_and_scope(tmp_path, failure, cause):
    engine, rid = setup(tmp_path)
    boundary = known_exception(failure, "provider_research")
    calls = []

    async def reply(question):
        calls.append(question["id"])
        assert interactive_question(question)
        assert "临时" in question["prompt"] and cause in question["prompt"]
        assert "外部服务研究" in question["prompt"] and "同一份资料" in question["prompt"]
        assert "REDACTED_FIXTURE" not in question["prompt"]
        return "n" if len(calls) == 1 else "y"

    engine.question_handler = reply
    with pytest.raises(asyncio.CancelledError):
        await engine._wait_prerequisite(rid, boundary)
    await engine._wait_prerequisite(rid, boundary)
    assert len(set(calls)) == 2 and not engine.store.pending(rid)
    assert not engine.store.get(rid, "provider_research")


def test_denials_and_partial_connection_observations_are_not_outages():
    for changes in ({"ssl_verify_code": 1}, {"os_errno": errno.EPERM}, {"recording_failure": True},
                    {"connection_context_uncertain": True}, {"connection_failures_truncated": True},
                    {"connection_failures": [{"http_status": 403}]}):
        error = outage(503)
        error.evidence.update(changes)
        assert not external_retry(known_exception(error, "provider_research"))
    error = ProviderError("untrusted token=REDACTED_FIXTURE", retryable=True)
    assert not provider_interruption(error, "review", "codex")
    error.__cause__ = response_error(503)
    message = provider_interruption(error, "review", "codex")
    assert "codex" in message and "HTTP 503" in message and "独立审查" in message
    assert "REDACTED_FIXTURE" not in message
    error.native_denial_diagnostic = "denied"
    assert not provider_interruption(error, "review", "codex")
    assert not external_retry(known_exception(DocumentAcquisitionUnavailable(URL, httpx.PoolTimeout("local")), "review"))
    resolver = ResearchResolverUnavailable(category="http_status", error_type="HTTPStatusError",
        endpoint_origin="https://example.invalid/", endpoint_url_hash=digest(URL), status_code=502)
    prompt = external_retry(known_exception(resolver, "provider_research"))
    assert "域名解析服务" in prompt and "HTTP 502" in prompt and "重新解析" in prompt


async def test_direct_read_only_retry_is_bound_to_one_request(tmp_path, monkeypatch):
    engine, rid = setup(tmp_path)
    calls, questions = [], []

    async def invoke(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise ProviderError("opaque", retryable=True) from response_error(503)
        return DocumentResult(summary="document", document="document")

    async def answer(question):
        questions.append(question)
        assert "HTTP 503" in question["prompt"] and "临时" in question["prompt"]
        assert "REDACTED_FIXTURE" not in question["prompt"]
        return "y"

    monkeypatch.setattr(engine.agent, "invoke", invoke)
    engine.question_handler = answer
    args = ("readme", {}, DocumentResult, engine.project, rid, "readme")
    result = await engine._invoke_once(*args)
    assert result.document == "document" and len(calls) == 2 and calls[0] == calls[1]
    assert len(questions) == 1 and engine.store.question(questions[0]["id"])["superseded"]
    assert not engine.store.pending(rid)


async def test_native_outage_explains_why_a_reserved_invocation_stays_stopped(tmp_path):
    engine, rid = setup(tmp_path)
    last = {"event": "turn.failed", "error": native_error({"code": "UNAVAILABLE"})}
    fact = {"version": 1, "authority": "provider_failure_observation", "run_id": rid, "projection_complete": True,
            "terminal_count": 1, "terminal_failures": [last], "last_terminal": last, "tool_error_count": 0,
            "error_count": 0, "terminal_failures_truncated": False, "error_sources": ["turn.failed"]}
    ref = engine.artifacts.put(fact, "provider_failure_observation")
    failure = ProviderError("opaque", retryable=True, evidence={"provider_failures": [ref]})
    with pytest.raises(RecoveryStopped, match="临时中断.*UNAVAILABLE.*无法安全重放"):
        await engine._wait_prerequisite(rid, known_exception(failure, "review"))
    assert not engine.store.pending(rid)


@pytest.mark.parametrize("kind,detail", [("browser_capture", "EACCES"), ("browser_cleanup", "not complete")])
async def test_local_recheck_cannot_release_a_denial_or_failed_cleanup(tmp_path, kind, detail):
    engine, rid = setup(tmp_path)
    report = engine.artifacts.put({"failure_kind": kind, "error": detail}, "prototype-browser")
    engine.store.checkpoint(rid, "prototype_browser_report", report)
    boundary = HumanIntervention(HumanRequirement(kind="external_input", reason="浏览器检查中断。",
        action="检查故障记录", resume_condition="原检查可执行",
        evidence={"authority": "controller_browser_observation", "report": report}),
        reason_code="prototype_browser_observation_failed", phase="prototype")
    with pytest.raises(RecoveryStopped):
        await engine._wait_prerequisite(rid, boundary)
    waiting = engine.store.get(rid, "environment/prerequisite-wait")
    with pytest.raises(RecoveryStopped):
        await engine._resume_environment_waits(rid)
    assert waiting and engine.store.get(rid, "environment/prerequisite-wait") == waiting
    assert not engine.store.pending(rid)


async def test_no_decision_preserves_the_frozen_request_and_never_retries_on_restart(tmp_path, monkeypatch):
    engine, rid, _, _, failure = ready(tmp_path)
    store = engine.store
    key = "recovery/rules/" + digest(["T3", failure.step, sorted(failure.obligations), "diagnose"])
    store.checkpoint(rid, key, {"previous": True})
    calls = []

    async def defer(stage, *args, **kwargs):
        assert stage == "decision"
        calls.append(stage)
        return DecisionResult(action="ask_user", reason="No grounded action")

    monkeypatch.setattr(engine.agent, "invoke", defer)
    monkeypatch.setattr(engine, "_ask", lambda *a, **kw: pytest.fail("A technical stop cannot ask for y/n"))
    for _ in range(2):
        result = await engine.start(run_id=rid)
        assert result["status"] == "PAUSED" and result["data"]["last_error"] == RecoveryStopped.code
        assert not store.pending(rid) and not store.recovery_history(rid, "T3")["recent"]
        assert store.get(rid, "recovery/active")["failure"]["id"] == failure.id
        assert store.get(rid, "recovery/current-fault")["route"] == "stopped"
    assert calls == ["decision"]
