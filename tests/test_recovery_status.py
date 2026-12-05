"""Audit events survive redaction and stay out of ordinary progress output."""
import asyncio
import json
import sqlite3
from io import StringIO
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_decisions import ApprovingAgent, configure
from test_recovery_policy import authorize, ready
from typer.testing import CliRunner

from auto_agents_2.cli import app
from auto_agents_2.config import ConfigStore
from auto_agents_2.decisions import DecisionRequest, DecisionResult, DecisionService
from auto_agents_2.display import ProgressDisplay
from auto_agents_2.interaction import choice_spec, question_for_display
from auto_agents_2.state_codec import CheckpointReader, put_wire_db
from auto_agents_2.store import Store
from auto_agents_2.util import digest


def test_status_only_reads_current_state_and_history_metadata(tmp_path, monkeypatch):
    store = Store(tmp_path)
    ConfigStore(tmp_path).initialize()
    rid = store.admit("fixture", {})["id"]
    store.update(rid, status="PAUSED", stage="recovery_diagnosis", delivery_phase="prepared")
    question = store.request(rid, "prototype-approval", "Review the prototype", "fixture-artifact")
    applied_key = "decisions/applied/fixture"
    applied = {"request": {"evidence": {"report": "fixture detail " * 10_000}}, "applied": True}
    details = {applied_key: applied, "issues": {"fixture": {"status": "open"}},
               "delivery/journal": {"completion_receipt": {"evidence": applied}}}
    store.checkpoints(rid, {**details, "rounds/T1": {"round": 9}, "plan": {"tasks": [{"id": "T1"}]},
                            "task_state/T1": {"status": "running"}, "recovery/active": {"attempt": 2}})
    with store.connect() as db:
        detail_slots = {row["slot_order"] for row in db.execute(
            "SELECT slot_order, key FROM checkpoint_records WHERE run_id=?", (rid,)) if row["key"] in details}

    original = CheckpointReader.iter_wire

    def forbid_details(self, slot):
        assert slot not in detail_slots, "Status opened a historical checkpoint body"
        return original(self, slot)

    runner = CliRunner()
    options = ["--project", str(tmp_path), "--run", rid]
    with monkeypatch.context() as patch:
        patch.setattr(CheckpointReader, "iter_wire", forbid_details)
        result = runner.invoke(app, ["status", *options])
        assert result.exit_code == 0, result.exception
        status = json.loads(result.stdout)
        assert status["run"]["status"] == "PAUSED"
        assert status["run"]["stage"] == "recovery_diagnosis"
        assert status["questions"][0]["id"] == question["id"]
        assert status["questions"][0]["artifact_hash"] == "fixture-artifact"
        assert status["action_budgets"] == {"rounds/T1": {"round": 9}}
        assert status["recovery_history_counts"] == {"applied_decisions": 1, "permits": 0, "cycles": 0}
        assert status["recovery"] == {"attempt": 2}
        assert status["tasks"] == {"T1": {"status": "running"}}
        assert status["delivery"] == {"delivery_phase": "prepared"}

        result = runner.invoke(app, ["status-history", *options, "--limit", "1"])
        assert result.exit_code == 0, result.exception
        page = json.loads(result.stdout)
        assert page["records"][0]["key"] == applied_key
        assert page["records"][0]["raw_bytes"] > 100_000
        assert page["next_after"] == applied_key
        result = runner.invoke(app, ["status-history", *options, "--after", page["next_after"]])
        assert result.exit_code == 0, result.exception
        assert [row["key"] for row in json.loads(result.stdout)["records"]] == [
            "delivery/journal", "issues", "rounds/T1"]

    result = runner.invoke(app, ["status-history", *options, "--key", applied_key])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == applied
    result = runner.invoke(app, ["status-history", *options, "--key", "plan"])
    assert result.exit_code == 2
    with store.connect() as db:
        put_wire_db(db, rid, "recovery/permits/opaque", 42)
    result = runner.invoke(app, ["status-history", *options, "--key", "recovery/permits/opaque"])
    assert result.exit_code == 2
    assert "无法作为 UTF-8 JSON 输出" in result.stdout
    assert store.run(rid)["status"] == "PAUSED"


def render(events):
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    for event in events:
        display.event(event)
    display.close()
    return output.getvalue()


@pytest.mark.parametrize("route,reason,flag", [
    ("decision", "recovery_assessment", False),
    ("rule", "established_recovery", False),
    ("human", "automation_disabled", False),
    ("human", "recorded_authorization", True),
    ("human", "recorded_answer", True),
    ("decision", "recovery_assessment", "<redacted>"),
    ("human", "automation_disabled", "false"),
])
def test_routing_is_retained_and_redacted_without_terminal_output(tmp_path, route, reason, flag):
    store = Store(tmp_path)
    store.event(None, "recovery.routing", {"phase": "task", "action": "diagnose", "route": route,
        "reason_code": reason, "recorded_authorization": flag,
        "authorization": "EXAMPLE_AUTHORIZATION_PLACEHOLDER"})
    events = store.events(None)
    assert events[0]["data"]["authorization"] == "<redacted>"
    assert events[0]["data"]["route"] == route
    assert render(events) == ""


@pytest.mark.parametrize("value", ["<redacted>", "false", "true", 1, None, False, True])
def test_classification_is_hidden_for_all_authorization_states(value):
    output = render([{"kind": "recovery.classified", "time": 1, "data": {
        "phase": "task", "reason_code": "review", "route": "human", "authorized": value}}])
    assert output == ""


async def test_pause_resume_reports_cached_decision_then_consumes_only_explicit_approval(tmp_path):
    class DeferringAgent(ApprovingAgent):
        async def invoke(self, stage, *args, **kwargs):
            if stage == "decision":
                self.calls.append((stage, True))
                return DecisionResult(action="ask_user", reason="EXAMPLE_CONTEXT_CAPACITY_FAILURE_PLACEHOLDER")
            return await super().invoke(stage, *args, **kwargs)

    workflow, rid, work, plan, failure = ready(tmp_path, DeferringAgent())
    counters = {"rounds/T3": {"round": 9}, "recovery/budgets/diagnosis/T3": {"round": 5}}
    workflow.store.checkpoints(rid, counters)

    async def pause(question):
        return "n"

    workflow.question_handler = pause
    with pytest.raises(asyncio.CancelledError):
        await authorize(workflow, rid, work, plan, failure, force_decision=True)
    key, saved = workflow.store.decision_requests(rid)[0]
    assert saved["result"]["action"] == "ask_user" and saved["attempts"] == 1
    assert not workflow.store.recovery_history(rid, "T3")["recent"]
    before = workflow.store.events(rid)[-1]["seq"]

    async def remain_pending(question):
        raise asyncio.CancelledError

    workflow.question_handler = remain_pending
    with pytest.raises(asyncio.CancelledError):
        await authorize(workflow, rid, work, plan, failure, force_decision=True)
    events = [row for row in workflow.store.events(rid) if row["seq"] > before]
    reused = [row for row in events if row["kind"] == "decision.reused"]
    assert len(reused) == 1 and reused[0]["data"]["action"] == "ask_user"
    assert reused[0]["data"]["request_key"] == key
    output = render(events)
    assert "复用已保存的决策" not in output and "等待用户输入" in output
    assert "复用人工授权" not in output
    assert workflow.store.get(rid, key) == saved
    assert workflow.agent.calls == [("decision", True)]
    assert len(workflow.store.pending(rid)) == 1
    assert not workflow.store.recovery_history(rid, "T3")["recent"]

    async def approve(question):
        return "y"

    workflow.question_handler = approve
    _, permit_key = await authorize(workflow, rid, work, plan, failure, force_decision=True)
    assert workflow.store.get(rid, permit_key)["actor"] == "human"
    assert not workflow.store.pending(rid)
    assert len(workflow.store.recovery_history(rid, "T3")["recent"]) == 1
    assert (await authorize(workflow, rid, work, plan, failure, force_decision=True))[1] == permit_key
    assert workflow.agent.calls == [("decision", True)]
    assert all(workflow.store.get(rid, key) == value for key, value in counters.items())


@pytest.mark.parametrize("answer", ["y", "n"])
async def test_recorded_answer_is_reconciled_before_claiming_a_grant(tmp_path, answer):
    workflow, rid, work, plan, failure = ready(tmp_path)
    configure(workflow, automation={"enabled": False})

    async def leave_pending(question):
        raise asyncio.CancelledError

    workflow.question_handler = leave_pending
    with pytest.raises(asyncio.CancelledError):
        await authorize(workflow, rid, work, plan, failure, force_decision=True)
    question = workflow.store.pending(rid)[0]
    workflow.store.answer(question["id"], answer)
    before = workflow.store.events(rid)[-1]["seq"]
    if answer == "n":
        with pytest.raises(asyncio.CancelledError):
            await authorize(workflow, rid, work, plan, failure, force_decision=True)
        assert not workflow.store.recovery_history(rid, "T3")["recent"]
    else:
        _, key = await authorize(workflow, rid, work, plan, failure, force_decision=True)
        assert workflow.store.get(rid, key)["actor"] == "human"
    events = [row for row in workflow.store.events(rid) if row["seq"] > before]
    output = render(events)
    assert "核对已保存的人工回答" not in output and "复用人工授权" not in output
    routing, = [row for row in events if row["kind"] == "recovery.routing"]
    assert routing["data"]["reason_code"] == "recorded_answer"
    assert not workflow.agent.calls


async def test_cached_decision_survives_progress_event_failure(tmp_path, monkeypatch):
    store = Store(tmp_path)
    rid = store.admit("fixture", {})["id"]
    request = DecisionRequest(kind="recovery_action", owner="T1", allowed_choices=["ask_user"],
        scope={}, evidence={}, state_identity="same")
    result = DecisionResult(action="ask_user", reason="Retained response")
    key = "decisions/requests/" + digest(request.model_dump())
    saved = {"request": request.model_dump(), "attempts": 1, "validation_version": 4, "result": result.model_dump()}
    store.checkpoint(rid, key, saved)

    async def unexpected(*args, **kwargs):
        pytest.fail("A display failure must not trigger a provider call")

    def fail_event(*args, **kwargs):
        raise sqlite3.OperationalError("EXAMPLE_EVENT_WRITE_FAILURE_PLACEHOLDER")

    monkeypatch.setattr(store, "event", fail_event)
    service = DecisionService(SimpleNamespace(store=store, _invoke=unexpected))
    assert await service.propose(rid, request, tmp_path) == (key, result)
    assert store.get(rid, key) == saved


def test_retained_research_prompt_explains_why_without_audit_description():
    correction = "Source-bound correction " + "1" * 64 + ": 暂不批准研究报告。S01 和 S22 仍需修改。"
    prompt = ("当前故障：\n当前没有已执行的检查记录。\n"
              "恢复需要人工决定：上一轮返回这个阶段后，同一个问题仍然存在。\n"
              f"原恢复请求：{correction}\n允许范围：控制器声明的当前操作\n先执行：provider_research")
    choices = choice_spec(["授权展示的一轮恢复", "暂停，稍后续跑"], ["continue", "pause"], yes_no=True)
    displayed, options = question_for_display(prompt, choices)
    output = render([{"kind": "question.waiting", "time": 1, "data": {
        "label": "等待用户输入", "prompt": prompt, "interaction": choices, "reply_hint": "aa2 respond",
    }}])
    for text in (displayed, output):
        assert "重新核对外部服务" in text and "上一轮审查还有资料没有核实" in text
        assert "Source-bound correction" not in text and "S01" not in text
    assert [(item["key"], item["value"]) for item in options["options"]] == [("y", "continue"), ("n", "pause")]
    assert correction in prompt and choices["options"][0]["label"] == "授权展示的一轮恢复"
