"""A routing failure can lead to a distinct, explicitly authorized prototype review."""
import asyncio
import json
import sqlite3
from datetime import datetime, timezone

import pytest
import test_ordinary_dispatch as driver
from browser_fixtures import prototype_rows
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from test_prototype_interruption import DIAGNOSTICS, END, ERRORS, observation

from auto_agents_2 import codex_review_failure, prototype_rereview
from auto_agents_2.errors import ProviderError, RecoveryStopped
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeResult
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import CODEX_ROUTING_TIMEOUT, verified_routing_timeout
from auto_agents_2.util import digest


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("mode", ["yes", "pause", "crash", "owner", "report", "answer", "profile", "unknown", "denial"])
async def test_confirm_reuses_candidate_and_observations(product, monkeypatch, mode):
    engine, initial, alias, kind, _ = product
    store, run = engine.store, initial.run
    work = engine.workspaces.allocate(run, "integration", initial.base)
    spec = IntakeResult(summary="UI", document="Show the fixture.", frontend=True)
    store.checkpoints(run, {"baseline": initial.base, "clarify": spec.model_dump()})
    flag = engine.project.parent / "failed-prototype-review"
    events = ERRORS + END
    if mode == "denial":
        events = [{"type": "error", "message": "PERMISSION_DENIED"}] + events
    diagnostics = DIAGNOSTICS + (b"unknown\n" if mode == "unknown" else b"")
    failure = f"""
    if not pathlib.Path({str(flag)!r}).exists():
        pathlib.Path({str(flag)!r}).touch()
        sys.stderr.buffer.write({diagnostics!r})
        for item in {events!r}:
            print(json.dumps(item))
        raise SystemExit(1)
"""
    marker = '    assert context["review_kind"] == "prototype"'
    monkeypatch.setattr(driver, "_PROTOTYPE_RESPONSE",
                        driver._PROTOTYPE_RESPONSE.replace(marker, failure + marker))
    driver.fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype")
    prompts, browser, calls = [], [], []
    invoke = engine.agent.invoke
    claim_key = "infra/prototype-review/" + alias
    archive = prototype_rereview._slot("prototype-review")

    async def record(stage, context, schema, workspace, rid, key, fresh, *, access):
        calls.append((key, digest(context), access.candidate.id))
        return await invoke(stage, context, schema, workspace, rid, key, fresh, access=access)

    async def capture(directory, output, actions):
        browser.append(directory)
        return prototype_rows(directory, actions, engine.artifacts)

    async def ensure(*args):
        pass

    async def answer(question):
        prompts.append(question)
        if question["key"] == "prototype-approval":
            assert store.get(run, "prototype/pending")["review"]["approved"]
            assert not store.get(run, "prototype_approval")
            return "1"
        assert question["key"] == "provider/prototype-review" and "只读审查" in question["prompt"]
        assert len(calls) == 2 and store.get(run, claim_key)["pending"]
        if mode == "pause" and len(prompts) == 1:
            return "n"
        if mode == "owner":
            store.checkpoint(run, claim_key, {**store.get(run, claim_key), "owner": digest("changed")})
        if mode == "report":
            store.checkpoint(run, "prototype_browser_report", None)
        return "y"

    async def prepare():
        with controller_lock(store.root):
            return await engine._prepare_prototype(run, work, spec, spec.model_dump(), {}, spec.document,
                                                    frozen_design_candidates=[])

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", capture)
    monkeypatch.setattr(engine, "question_handler", answer)
    monkeypatch.setattr(engine.agent, "invoke", record)
    with pytest.raises(ProviderError):
        await prepare()
    assert not prompts and len(calls) == 2
    original = store.get(run, claim_key)
    assert original["pending"] and store.get(run, "provider-cleanup/" + original["attempt"])["status"] == "cleaned"
    if mode in {"unknown", "denial", "owner", "report"}:
        from auto_agents_2.errors import PolicyViolation
        with pytest.raises((RecoveryStopped, StateConflict, PolicyViolation)):
            await prepare()
        assert len(prompts) == int(mode in {"owner", "report"})
        assert len(calls) == 2 and not store.get(run, archive)
        return
    if mode == "pause":
        with pytest.raises(asyncio.CancelledError):
            await prepare()
        assert store.get(run, claim_key) == original and not store.get(run, archive)
    if mode in {"crash", "answer", "profile"}:
        save = store.checkpoints
        def interrupted(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("event") and kwargs["event"][0] == "prototype.rereview_authorized":
                raise asyncio.CancelledError
        with monkeypatch.context() as patch:
            patch.setattr(store, "checkpoints", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await prepare()
        assert len(calls) == 2 and store.get(run, archive)
        if mode in {"answer", "profile"}:
            if mode == "profile":
                engine.config.activate("antigravity")
            else:
                store.supersede_questions(run, prompts[-1]["key"], include_answered=True)
            with pytest.raises(RecoveryStopped):
                await prepare()
            assert len(calls) == 2
            return
    await prepare()
    assert [p["key"] for p in prompts] == ["provider/prototype-review"] * (2 if mode == "pause" else 1) + [
        "prototype-approval"]
    assert len(browser) == 1 and len(calls) == 3
    assert calls[1][1:] == calls[2][1:] and calls[2][0].startswith("prototype-review/reassess/")
    assert not store.get(run, "invocation/prototype-review") and not store.get(run, "provider-result/prototype-review")
    assert store.get(run, archive)["proof"]["claim"] == original
    assert store.get(run, claim_key)["status"] == "interrupted"
    assert store.get(run, "invocation/" + calls[-1][0])["result"]["approved"]
    assert store.get(run, "prototype_approval")["human"]["question_id"] == prompts[-1]["id"]


def test_legacy_mixed_routing_requires_single_failed_native_turn(tmp_path, monkeypatch):
    events = [dict(item) for item in ERRORS + END]
    events[3]["message"] = "Reconnecting... 5/5 (workspace routing discovery failed)"
    events[6]["message"] = "Reconnecting... 3/5 (workspace routing discovery failed)"
    diagnostics = DIAGNOSTICS.splitlines(keepends=True)[0] + b"2026-01-02T03:04:30.333333Z  WARN startup diagnostic\n"
    fact = {**observation(diagnostics, events), "stage": "review", "unresolved_activity": True}
    assert not verified_routing_timeout(fact)
    work = tmp_path / "candidate"
    material = {"prompt_hash": digest("review"), "materials": [{"purpose": "image", "location": "image.png"}]}
    profile = {"display_model": "model", "display_effort": "medium"}
    start = int(datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc).timestamp())
    outputs = [(start + 5.12, {"stream": "stderr", "detail": "provider 诊断输出"}),
               (start + 30.34, {"stream": "stderr", "detail": "provider 诊断输出"}),
               (start + 50, {"stream": "stdout", "detail": "provider 报错"})]
    monkeypatch.setattr(codex_review_failure, "_configured_codex_home", lambda _: tmp_path)
    with sqlite3.connect(tmp_path / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id,created_at_ms,updated_at_ms,model,reasoning_effort,tokens_used,"
                   "first_user_message,cwd,source)")
        db.execute("INSERT INTO threads VALUES ('thread',?,?,'model','medium',0,'review',?,'exec')",
                   (start*1000, (start+61)*1000, str(work)))
    dbpath = tmp_path / "thread_history_1.sqlite"
    with sqlite3.connect(dbpath) as db:
        db.execute("CREATE TABLE thread_turns (thread_id,turn_id,root_turn_id,status,error_json,started_at,"
                   "completed_at,first_user_item_id,final_agent_item_id,rollout_end_byte_offset)")
        db.execute("INSERT INTO thread_turns VALUES ('thread','turn','turn','failed',?,?,?,'user',NULL,100)",
                   (json.dumps({"message": CODEX_ROUTING_TIMEOUT, "codexErrorInfo": "other",
                                "additionalDetails": None, "misalignment": None}), start+1, start+60))
        db.execute("CREATE TABLE thread_history_projection_state (thread_id,next_rollout_byte_offset)")
        db.execute("INSERT INTO thread_history_projection_state VALUES ('thread',100)")
        db.execute("CREATE TABLE thread_items (thread_id,turn_id,item_id,item_type,item_json)")
        item = {"type": "userMessage", "id": "user", "content": [
            {"type": "localImage", "detail": None, "path": "image.png"},
            {"type": "text", "text": "review", "text_elements": []}]}
        db.execute("INSERT INTO thread_items VALUES ('thread','turn','user','userMessage',?)", (json.dumps(item),))

    def check(value):
        return codex_review_failure.corroborate(value, work, material, profile, start, start+65, outputs)
    assert check(fact)["native_proof"]
    assert check({**fact, "routing_review_activity": "empty_file"})["unclassified_startup"]
    late = outputs[1]
    outputs[1] = (start+52, late[1])
    with pytest.raises(RecoveryStopped):
        check(fact)
    outputs[1] = late
    for change in ({"errors": fact["errors"][::-1]}, {"errors_truncated": True}, {"routing_review_activity": "conflict"},
                   {"tool_error_count": 1}, {"stderr_lines_truncated": True}, {"projection_complete": False}):
        with pytest.raises(RecoveryStopped):
            check({**fact, **change})
    material["materials"][0]["location"] = "another.png"
    with pytest.raises(RecoveryStopped):
        check(fact)
    material["materials"][0]["location"] = "image.png"
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE thread_turns SET final_agent_item_id='answer'")
    with pytest.raises(RecoveryStopped):
        check(fact)
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE thread_turns SET final_agent_item_id=NULL")
        db.execute("INSERT INTO thread_items VALUES ('thread','turn','other','commandExecution','{}')")
    with pytest.raises(RecoveryStopped):
        check(fact)
