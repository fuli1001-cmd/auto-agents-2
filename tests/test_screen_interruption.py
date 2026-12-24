"""Offline recovery at the visual study writer boundary, including pre-upgrade receipts."""
import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
import test_ordinary_dispatch as driver
from browser_fixtures import PNG
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from test_prototype_interruption import DIAGNOSTICS, observation

from auto_agents_2 import codex_review_failure, reference_previews
from auto_agents_2.display import agent_label
from auto_agents_2.errors import RecoveryStopped
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import (
    CODEX_ROUTING_FAILED,
    routing_terminal,
    verified_routing_timeout,
)
from auto_agents_2.recovery_notices import _native_outage
from auto_agents_2.transports import CodexTransport
from auto_agents_2.util import digest
from auto_agents_2.visual_study import SELECT, _author

FAILURE = [{"type": "error", "message": f"Reconnecting... {i}/5 ({CODEX_ROUTING_FAILED})"}
           for i in (2, 3, 4, 5, 1, 2, 3, 4, 5)]
FAILURE += [{"type": "error", "message": CODEX_ROUTING_FAILED},
            {"type": "turn.failed", "error": {"message": CODEX_ROUTING_FAILED}}]


def native(home, work, start, end, prompt, images, *, model="fixture", effort="max"):
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id,created_at_ms,updated_at_ms,model,reasoning_effort,tokens_used,"
                   "first_user_message,cwd,source)")
        db.execute("INSERT INTO threads VALUES ('thread',?,?,?,?,0,?,?,'exec')",
                   (int(start*1000), int(end*1000), model, effort, prompt, str(work)))
    with sqlite3.connect(home / "thread_history_1.sqlite") as db:
        db.execute("CREATE TABLE thread_turns (thread_id,turn_id,root_turn_id,status,error_json,started_at,"
                   "completed_at,first_user_item_id,final_agent_item_id,rollout_end_byte_offset)")
        db.execute("INSERT INTO thread_turns VALUES ('thread','turn','turn','failed',?,?,?,'user',NULL,100)",
                   (json.dumps({"message": CODEX_ROUTING_FAILED, "codexErrorInfo": "other",
                                "additionalDetails": None, "misalignment": None}), int(start), int(end)))
        db.execute("CREATE TABLE thread_history_projection_state (thread_id,next_rollout_byte_offset)")
        db.execute("INSERT INTO thread_history_projection_state VALUES ('thread',100)")
        db.execute("CREATE TABLE thread_items (thread_id,turn_id,item_id,item_type,item_json,created_at_ms)")
        content = [{"type": "localImage", "detail": None, "path": path} for path in images]
        content.append({"type": "text", "text": prompt, "text_elements": []})
        item = {"type": "userMessage", "id": "user", "content": content}
        db.execute("INSERT INTO thread_items VALUES ('thread','turn','user','userMessage',?,?)",
                   (json.dumps(item), int((start+end)*500)))


def test_failed_routing_needs_exact_independent_pre_input_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_review_failure, "_configured_codex_home", lambda _: tmp_path)
    start = int(datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc).timestamp())
    work = tmp_path / "candidate"
    native(tmp_path, work, start, start+60, "inspection", ["1.png", "2.png"])
    material = {"prompt_hash": digest("inspection"),
                "materials": [{"purpose": "image", "location": p} for p in ("1.png", "2.png")]}
    profile = {"model": "fixture", "display_effort": "max"}
    outputs = [(start+5.12, {"stream": "stderr", "detail": "provider 诊断输出"}),
               (start+15.50, {"stream": "stdout", "detail": "等待模型响应"}),
               (start+40, {"stream": "stdout", "detail": "provider 报错"})]
    first = DIAGNOSTICS.splitlines(keepends=True)[0]
    stderr = first + b"2026-01-02T03:04:16.410000Z  WARN startup diagnostic\n"
    fact = observation(stderr, FAILURE)

    def check(value=fact):
        return codex_review_failure.corroborate_screens(value, work, material, profile, start, start+65, outputs)

    assert routing_terminal(fact) == CODEX_ROUTING_FAILED
    assert not verified_routing_timeout(fact)
    assert check()["unclassified_startup"]
    assert not check(observation(b"", FAILURE))["unclassified_startup"]
    for change in ({"errors": fact["errors"][::-1]}, {"unresolved_activity": True},
                   {"errors_truncated": True}, {"routing_screen_activity": "conflict"},
                   {"terminal_count": 2}, {"tool_error_count": 1}, {"projection_complete": False}):
        with pytest.raises(RecoveryStopped):
            check({**fact, **change})
    for bad in (stderr.replace(b"startup", b"permission denied"), stderr.replace(b"16.410", b"17.410"),
                stderr + b"extra\n"):
        with pytest.raises(RecoveryStopped):
            check(observation(bad, FAILURE))
    material["materials"].reverse()
    with pytest.raises(RecoveryStopped):
        check()
    material["materials"].reverse()
    with sqlite3.connect(tmp_path / "thread_history_1.sqlite") as db:
        db.execute("UPDATE thread_items SET created_at_ms=?", ((start+16)*1000,))
    with pytest.raises(RecoveryStopped):
        check()
    with sqlite3.connect(tmp_path / "thread_history_1.sqlite") as db:
        db.execute("INSERT INTO thread_items VALUES ('thread','turn','call','commandExecution','{}',NULL)")
    with pytest.raises(RecoveryStopped):
        check(observation(b"", FAILURE))


@pytest.mark.parametrize("product", ["codex"], indirect=True)
@pytest.mark.parametrize("mode", ["resume", "pause", "edited", "claim", "profile", "effort", "answer", "denied",
                                  "cleanup", "assessment"])
async def test_screens_preserve_original_and_require_explicit_new_writer(product, monkeypatch, mode):
    engine, project, alias, kind, _ = product
    store, rid = engine.store, project.run
    op = "ui_design/study/" + digest("fixture") + ("/screens" if mode == "pause" else "/more/screens")
    ref = engine.artifacts.put(PNG, "design-reference-image")
    image = str(engine.artifacts.root / ref["hash"][:2] / ref["hash"])
    request = {"instruction": reference_previews.INSPECT, "design_constraints": {},
               "reference_views": {"v": {"source": "r1", "image": {"image_artifact": ref, "screenshot": image}}}}
    if mode == "assessment":
        request.update(screen_assessment=True, allow_replacements=False)
    store.checkpoint(rid, op, {"request": request, "binding": digest("fixture")})
    prompt_file = engine.project.parent / "fixture-prompt"
    events = [{"type": "thread.started", "thread_id": "fixture"}, {"type": "turn.started"}]
    if mode == "denied":
        events.append({"type": "error", "message": "PERMISSION_DENIED"})
    events.extend(FAILURE)
    failure = f"""
import pathlib, json, sys
target = pathlib.Path({str(prompt_file)!r})
if not target.exists():
    target.write_text(sys.stdin.read())
    for event in {events!r}:
        print(json.dumps(event))
    raise SystemExit(1)
"""
    monkeypatch.setattr(driver, "_INERT_PROCESS", failure + driver._INERT_PROCESS)
    monkeypatch.setattr(CodexTransport, "display_profile_settings", lambda *_: {"display_effort": "max"})
    response = {"screens": []} if mode == "assessment" else {"screens": [], "replacement_urls": []}
    driver.fixture_runtime(engine, alias, kind, monkeypatch, case="visual-study", response=json.dumps(response))
    prompts = []
    invocation = op + "/workspace/1"
    claim_key = f"infra/{invocation}/{alias}"
    archive = op + "/interrupted/1"

    async def prepare():
        with controller_lock(store.root):
            return await _author(engine, rid, project.base, op, SELECT,
                                 ["design/prototypes/aa2-study/screens.md"], request)

    async def answer(question):
        prompts.append(question)
        assert question["key"] == "provider/" + invocation and "路由发现失败" in question["prompt"]
        assert store.get(rid, claim_key)["pending"]
        if mode == "pause" and len(prompts) == 1:
            return "n"
        if mode == "edited":
            (work / "README.md").write_text("preserve manual edits")
        if mode == "claim":
            store.checkpoint(rid, claim_key, {**claim, "owner": digest("changed")})
        if mode == "cleanup":
            store.checkpoint(rid, "provider-cleanup/" + claim["attempt"], None)
        if mode == "effort":
            monkeypatch.setattr(CodexTransport, "display_profile_settings", lambda *_: {"display_effort": "medium"})
        return "y"

    monkeypatch.setattr(engine, "question_handler", answer)
    with pytest.raises(RecoveryStopped):  # No native evidence, never ask.
        await prepare()
    assert not prompts
    claim = store.get(rid, claim_key)
    writer = store.get(rid, "authoring/" + digest([op, 1]))
    work = Path(writer["candidate"]["source"])
    observed = {e["kind"]: e for e in store.events(rid) if e["data"].get("attempt") == claim["attempt"]}
    finished = observed["agent.finished"]["data"]
    assert finished["diagnostic"] == CODEX_ROUTING_FAILED
    assert "核对" in agent_label(observed["agent.started"]["data"])
    assert "路由发现失败" in _native_outage(engine.artifacts, rid, [finished["failure_observation"]])
    native(Path(os.environ["CODEX_HOME"]), work, observed["agent.spawned"]["time"],
           observed["agent.finished"]["time"], prompt_file.read_text(), [image], model="synthetic-selected-model")
    if mode == "pause":
        with pytest.raises(asyncio.CancelledError):
            await prepare()
        assert store.get(rid, claim_key) == claim and not store.get(rid, archive)
    if mode in {"denied", "claim", "edited", "cleanup", "effort"}:
        with pytest.raises(RecoveryStopped):
            await prepare()
        assert len(prompts) == int(mode != "denied")
        assert store.get(rid, claim_key)["pending"] and not store.get(rid, archive)
        assert not store.get(rid, "authoring/" + digest([op, 2]))
        return
    if mode in {"profile", "resume", "answer", "assessment"}:
        save = store.checkpoints

        def crash(*args, **kwargs):
            save(*args, **kwargs)
            if kwargs.get("event") and kwargs["event"][0] == "study.routing_archived":
                raise asyncio.CancelledError()

        with monkeypatch.context() as patch:
            patch.setattr(store, "checkpoints", crash)
            with pytest.raises(asyncio.CancelledError):
                await prepare()
        assert store.get(rid, archive)["claim"] == claim
        if mode in {"profile", "answer"}:
            if mode == "profile":
                engine.config.activate("antigravity")
            else:
                store.supersede_questions(rid, "provider/" + invocation, include_answered=True)
            with pytest.raises(RecoveryStopped):
                await prepare()
            assert not store.get(rid, "authoring/" + digest([op, 2]))
            return
    result = await prepare()
    assert result.metadata.screens == []
    assert result.candidate_ref.id != writer["candidate"]["id"]
    assert store.get(rid, claim_key)["status"] == "interrupted"
    assert not store.get(rid, "invocation/" + invocation)
    assert store.get(rid, "invocation/" + op + "/workspace/2")["result"]["screens"] == []
    assert store.get(rid, op + "/owner")["request"] == request
    assert store.get(rid, archive)["question"] == prompts[-1]["id"]
    assert len(prompts) == 1 + int(mode == "pause")
    assert not store.get(rid, "prototype_approval")
