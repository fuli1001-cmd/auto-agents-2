"""A failed transport stays occupied even when a corroborated proposal can be read."""
import asyncio
import json
import sqlite3

import pytest
from test_completion_reconnect import COMPLETE, MESSAGE, observation
from test_ordinary_dispatch import _FIXTURE_SESSION
from test_research_interruption import paused

from auto_agents_2 import codex_completed_turn, completion_dispatch, research_gaps
from auto_agents_2 import research_index_recovery as recovery
from auto_agents_2 import research_interruption as draft
from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.faults import StateConflict
from auto_agents_2.provider_failure import completed_reconnect_candidate, verified_websocket_reconnect
from auto_agents_2.review_completion import ReviewCompletionStopped
from auto_agents_2.util import digest

TIMEOUT = {"type": "error", "message": "Reconnecting... 2/5 (request timed out)"}
CONNECTION = {"type": "error", "message": "Reconnecting... 3/5 (connection interrupted)"}
QUESTIONS = ["Undocumented limit", "Runtime test missing"]


def test_only_exact_recovered_timeouts_are_directly_accepted():
    assert verified_websocket_reconnect(observation(TIMEOUT, MESSAGE, COMPLETE))
    uncertain = observation(TIMEOUT, CONNECTION, MESSAGE, COMPLETE)
    assert not verified_websocket_reconnect(uncertain)
    assert completed_reconnect_candidate(uncertain)
    for extra in ("permission denied", "HTTP 403", "UNAUTHORIZED", "quota exceeded"):
        event = {"type": "error", "message": extra}
        assert not completed_reconnect_candidate(observation(TIMEOUT, event, MESSAGE, COMPLETE))
    for extra in (b"authentication", b"HTTP 401", b"PERMISSION_DENIED", b"x" * 4097):
        assert not completed_reconnect_candidate(observation(TIMEOUT, MESSAGE, COMPLETE, stderr=extra))
    for extra in ({"type": "item.completed", "item": {"status": "denied"}}, {**TIMEOUT, "extra": 1}):
        assert not completed_reconnect_candidate(observation(TIMEOUT, extra, MESSAGE, COMPLETE))
    assert not completed_reconnect_candidate(observation(MESSAGE, TIMEOUT, COMPLETE))
    for mismatch in ({"error_count": 1}, {"errors_truncated": True}, {"result_seen": False},
                     {"returncode": 1}, {"terminal_count": 2}, {"projection_complete": False},
                     {"result_agreement": "unverified"}, {"tool_error_count": 1}):
        assert not completed_reconnect_candidate({**uncertain, **mismatch})


def history(home, work, started, stamp, prompt, reply):
    """Build the two independent structured representations in the synthetic home."""
    thread, turn = _FIXTURE_SESSION, "fixture-turn"
    path = home / "sessions/test.jsonl"
    path.parent.mkdir()
    model, effort = started["model"], started["effort"]
    base = dict(input_tokens=1, output_tokens=1, total_tokens=2, cached_input_tokens=0,
                reasoning_output_tokens=0, cache_write_input_tokens=0)
    interval = dict(turn_id=turn, root_turn_id=turn, started_at=stamp // 1000)
    user = [{"type": "text", "text": prompt, "text_elements": []}]
    answer = [{"type": "Text", "text": reply}]
    items = [dict(type="UserMessage", id="input", content=user),
             dict(type="AgentMessage", id="answer", phase="final_answer", content=answer)]
    rows = [
        ("session_meta", dict(id=thread, cwd=str(work), source="exec")),
        ("event_msg", dict(type="task_started", **interval)),
        ("turn_context", dict(turn_id=turn, cwd=str(work), model=model, effort=effort)),
        ("event_msg", dict(type="thread_settings_applied", thread_id=thread)),
        ("response_item", dict(type="message", role="user", content=[dict(type="input_text", text=prompt)])),
        *(("event_msg", dict(type="item_completed", thread_id=thread, turn_id=turn, item=item)) for item in items),
        ("response_item", dict(type="message", role="assistant", phase="final_answer", status="completed",
                              id="answer", content=[dict(type="output_text", text=reply)])),
        ("token_usage_record", dict(thread_id=thread, turn_id=turn, thread_token_usage=base)),
        ("event_msg", dict(type="token_count", info={"total_token_usage": base})),
        ("event_msg", dict(type="task_complete", **interval, completed_at=stamp // 1000, last_agent_message=reply)),
    ]
    path.write_text("".join(json.dumps(dict(type=k, payload=v)) + "\n" for k, v in rows))
    size = path.stat().st_size
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("ALTER TABLE threads ADD COLUMN tokens_used")
        db.execute("ALTER TABLE threads ADD COLUMN rollout_path")
        db.execute("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (thread, str(work), "exec", stamp, stamp + 1, model, effort, prompt, 2, str(path)))
    with sqlite3.connect(home / "thread_history_1.sqlite") as db:
        db.execute("CREATE TABLE thread_history_projection_state(thread_id,next_rollout_byte_offset)")
        db.execute("INSERT INTO thread_history_projection_state VALUES(?,?)", (thread, size))
        db.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (thread, turn, turn, "completed", None, stamp // 1000, stamp // 1000, "input", "answer", size))
        for i, item in enumerate((dict(type="userMessage", id="input", content=user),
                                  dict(type="agentMessage", id="answer", text=reply, phase="final_answer"))):
            db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?)",
                       (thread, turn, item["id"], item["type"], json.dumps(item), stamp + i))
    return path


def supplement(launcher, marker, blocked):
    driver = launcher.read_text()
    start = 'elif draft := context.get("workspace_metadata_correction"):'
    driver = driver.replace(start, '''
elif context.get("workspace_metadata_correction", {}).get("research_gaps"):
    correction = context["workspace_metadata_correction"]
    assert 'web_search="disabled"' in provider
    assert context["controller_research_output"]["mode"] == "read_only_classification"
    assert context["controller_answer_positions"]["research_gaps"] == {"m1":"g1", "m2":"g2"}
    assert list(correction["research_gaps"].values()) == QUESTIONS
    result = {"decisions": {"m1": dict(disposition=MODE, schedule_rows=["s2"], reason="Reported unknown"),
                             "m2": dict(disposition="later_verification", schedule_rows=["s1"], reason="Test later")}}
'''.replace("QUESTIONS", repr(QUESTIONS)).replace("MODE", repr("required_now" if blocked else "documented_unknown")) + start)
    driver = driver.replace('summary="Proposed index", questions=[]', f'summary="Proposed index", questions={QUESTIONS!r}')
    driver = driver.replace('if context.get("workspace_metadata_correction"):\n    scope =',
                            'if context.get("workspace_metadata_correction", {}).get("links"):\n    scope =')
    driver = driver.replace('        print(json.dumps(frame))', f'''
        if frame["type"] == "item.completed" and context.get("workspace_metadata_correction", {{}}).get("links"):
            pathlib.Path({str(marker)!r}).write_text(json.dumps([prompt,response]))
            print(json.dumps({TIMEOUT!r}))
            print(json.dumps({CONNECTION!r}))
        print(json.dumps(frame))''')
    launcher.write_text(driver)


@pytest.mark.parametrize("legacy", [True, False])
async def test_tool_free_local_index_keeps_original_rejection_and_classifies_every_question(tmp_path, monkeypatch, legacy):
    engine, run, work, history_db, fetched = await paused(tmp_path, monkeypatch, scoped=True)
    store = engine.store
    marker = tmp_path / "synthetic-io"
    supplement(tmp_path / "inert-bwrap", marker, blocked=not legacy)
    with monkeypatch.context() as old:
        if legacy:
            emit, put = store.event, ArtifactStore.put

            def started(rid, kind, data):
                if kind == "agent.started":
                    data.pop("completion_evidence", None)
                emit(rid, kind, data)

            def original(self, value, kind="document"):
                if kind == "provider_failure":
                    value.pop("completion_binding", None)
                return put(self, value, kind)

            old.setattr(store, "event", started)
            old.setattr(ArtifactStore, "put", original)
        old.setattr(recovery, "run_round", completion_dispatch.run_round)
        with pytest.raises(ReviewCompletionStopped):
            await engine.start(run_id=run, stop_after=draft.STAGE)
    assert marker.exists() and not fetched
    prompt, reply = json.loads(marker.read_text())
    slot = "infra/" + draft.CHILD + "/codex"
    claim = store.get(run, slot)
    aid = claim["attempt"]
    before = store.usage_summary(run)
    receipts = {k: store.get(run, k) for k in (slot, "provider-cleanup/" + aid, "provider-failure/" + aid)}
    failure = engine.artifacts.json(receipts["provider-failure/" + aid])
    assert completed_reconnect_candidate(failure)
    assert ("completion_binding" not in failure if legacy else failure["completion_binding"]["reply"] == digest(reply))
    events = [e for e in store.events(run) if e["data"].get("attempt") == aid]
    started = next(e["data"] for e in events if e["kind"] == "agent.started")
    stamp = int(next(e["time"] for e in events if e["kind"] == "agent.spawned") * 1000) + 1
    path = history(history_db.parent, work, started, stamp, prompt, reply)
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b"final_answer", b"wrong_answer"))
    with pytest.raises(ReviewCompletionStopped):
        await engine.start(run_id=run, stop_after=draft.STAGE)
    path.write_bytes(raw)
    assert not fetched and not store.get(run, draft.CHILD + "/local-proposal")
    cleanup_key = "provider-cleanup/" + aid
    store.checkpoint(run, cleanup_key, {**receipts[cleanup_key], "input_identity": "changed"})
    with pytest.raises(ReviewCompletionStopped):
        await engine.start(run_id=run, stop_after=draft.STAGE)
    store.checkpoint(run, cleanup_key, receipts[cleanup_key])
    if not legacy:
        # A new transport must bind the actual output file as well as the session.
        for replacement in (None, {**failure["completion_binding"], "session": digest("other")}):
            with monkeypatch.context() as fault:
                read = engine.artifacts.json
                fault.setattr(engine.artifacts, "json", lambda ref: {**failure, "completion_binding": replacement}
                              if ref == receipts["provider-failure/" + aid] else read(ref))
                with pytest.raises(ReviewCompletionStopped):
                    await engine.start(run_id=run, stop_after=draft.STAGE)
        assert not store.get(run, draft.CHILD + "/local-proposal")
    save = store.checkpoints

    def pause_after_recovery(rid, values, **kwargs):
        save(rid, values, **kwargs)
        if draft.CHILD + "/local-proposal" in values:
            raise asyncio.CancelledError("proposal saved")

    with monkeypatch.context() as cut:
        cut.setattr(store, "checkpoints", pause_after_recovery)
        with pytest.raises(asyncio.CancelledError, match="proposal saved"):
            await engine.start(run_id=run, stop_after=draft.STAGE)
    assert store.usage_summary(run) == before and not fetched
    assert all(store.get(run, key) == value for key, value in receipts.items())
    assert store.get(run, "invocation/" + draft.CHILD) is None
    assert store.get(run, "provider-result/" + draft.CHILD) is None
    monkeypatch.setattr(codex_completed_turn, "read", lambda *a: pytest.fail("Do not re-read an archived proposal"))
    proposal_key = draft.CHILD + "/local-proposal"
    archived = store.get(run, proposal_key)
    store.checkpoint(run, proposal_key, {**archived, "observations": {}})
    with pytest.raises(ReviewCompletionStopped):
        await engine.start(run_id=run, stop_after=draft.STAGE)
    store.checkpoint(run, proposal_key, archived)
    assert not fetched and store.get(run, draft.GAPS) is None
    result = await engine.start(run_id=run, stop_after=draft.STAGE)
    saved = store.get(run, draft.GAPS)
    assert saved and set(saved["items"]) == {"g1", "g2"}
    if legacy:
        assert result["data"]["pause_reason"] == "requested_stage_boundary" and len(fetched) == 2
        accepted = store.get(run, draft.STAGE)
        assert engine.authority.accepted(run, draft.STAGE, accepted)
        assert [r["information"] for r in accepted["research_followup"]] == QUESTIONS
        assert [r["disposition"] for r in accepted["research_followup"]] == ["documented_unknown", "later_verification"]
        assert not accepted["questions"]
        review = store.get(run, draft.PENDING)["review"]
        basis = engine.authority.receipt(run, review)["basis"]
        assert [r["statement"] for r in basis["criteria"] if r["id"].startswith("stage:research-gap:")] == QUESTIONS
    else:
        assert result["data"]["last_error"] == "RECOVERY_STOPPED" and saved["blocked"] and not fetched
        assert store.get(run, draft.STAGE) is None
        await engine.start(run_id=run, stop_after=draft.STAGE)
        assert store.get(run, draft.GAPS) == saved and not fetched
    calls = [e["data"]["operation"] for e in store.events(run) if e["kind"] == "agent.started"]
    assert calls.count(draft.WRITER) == calls.count(draft.CHILD) == calls.count(draft.GAPS + "/round/1") == 1
    assert all(store.get(run, key) == value for key, value in receipts.items())


def test_index_gaps_keep_unknown_and_incomplete_outcomes():
    original = dict(summary="Unverified", questions=QUESTIONS)
    schedule = {"s1": dict(key="observation", requirement_id="R1", acceptance_index=0, behavior="Read",
                           source_ref="input", quote="Read", owner="verify", due="verify", evidence="document")}
    later = dict(slot="g1", disposition="later_verification", schedule_rows=["s1"], reason="Test later")
    for choices in ({"g1": later}, {"g1": later, "g2": {**later, "slot": "g2", "disposition": "required_now"}},
                    {"g1": later, "g2": {**later, "slot": "g2", "disposition": "documented_unknown"}}):
        with pytest.raises(StateConflict):
            research_gaps.indexed_document(original, choices, schedule)
    assert original["questions"] == QUESTIONS
