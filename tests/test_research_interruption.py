"""Inert managed Codex writer, interrupted after a single completed patch."""
import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
import test_ordinary_dispatch as fixture
from test_research_large_pages import offline_research

from auto_agents_2 import research_interruption as recovery
from auto_agents_2.faults import StateConflict
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.provider_failure import ProviderFailureFacts
from auto_agents_2.util import digest, write_json

REPORT = ("# Draft\nPreserve the README. [Spec](https://docs.example.test/spec) "
          "[Other](https://docs.example.test/cached)\n")
INDEX = '''
elif draft := context.get("workspace_metadata_correction"):
    assert draft["draft"] == (workspace / draft["report_path"]).read_text()
    assert context["controller_research_output"]["mode"] == "read_only_metadata"
    assert "workspace_authoring" not in context
    assert list(draft["links"]) == ["1", "2"]
    assert 'web_search="disabled"' in provider
    assert str(workspace) in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--ro-bind"]
    assert str(workspace) not in [argv[i + 2] for i, arg in enumerate(argv[:-2]) if arg == "--bind"]
    result = dict(summary="Proposed index", questions=[],
                  sources=[dict(link=i, claim="The README is preserved", version="fixture-v1", validation="")
                           for i in (1, 2)])
'''


def native_history(home, writer, prompt, events):
    thread, turn = "synthetic-thread", "synthetic-turn"
    started = next(e["data"] for e in events if e["kind"] == "agent.started")
    created = int(next(e["time"] for e in events if e["kind"] == "agent.spawned") * 1000) + 1
    with sqlite3.connect(home / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id, cwd, source, created_at_ms, updated_at_ms, model, "
                   "reasoning_effort, first_user_message)")
        db.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)",
                   (thread, str(writer), "exec", created, created + 3, started["model"], started["effort"], prompt))
    filename = home / "thread_history_1.sqlite"
    with sqlite3.connect(filename) as db:
        db.execute("CREATE TABLE thread_turns (thread_id,turn_id,root_turn_id,status,error_json,started_at,"
                   "completed_at,first_user_item_id,final_agent_item_id,rollout_end_byte_offset)")
        db.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (thread, turn, turn, "inProgress", None, created // 1000, None, "input", None, None))
        db.execute("CREATE TABLE thread_items(thread_id,turn_id,item_id,item_type,item_json,created_at_ms)")
        items = [
            {"type": "userMessage", "id": "input", "content": [{"type": "text", "text": prompt, "text_elements": []}]},
            {"type": "webSearch", "id": "search", "query": "example", "action": {"type": "search"},
             "results": [{"type": "text_result", "url": link} for link in recovery._links(REPORT)]},
            {"type": "fileChange", "id": "draft", "status": "completed", "changes": [
                {"path": str(writer / recovery.REPORT), "kind": {"type": "add"}, "diff": REPORT}]},
            {"type": "agentMessage", "id": "update", "phase": "commentary", "text": "Indexing."},
        ]
        for n, item in enumerate(items):
            db.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?)",
                       (thread, turn, item["id"], item["type"], json.dumps(item), created + n))
    return filename


async def paused(tmp_path, monkeypatch, *, scoped=False, legacy=False):
    marker = tmp_path / "synthetic-prompt"
    point = 'elif correction_fields := context.get("workspace_metadata_correction"):'
    script = fixture._WORKFLOW_RESPONSE.replace(point, INDEX + point).replace(
        "    doc.write_text(revised_method if correction else bad_method)", f"""
    import time
    doc.write_text({REPORT!r})
    print(json.dumps(dict(type="thread.started", thread_id="synthetic-thread")))
    print(json.dumps(dict(type="turn.started")))
    for action in ("web_search", "file_change", "agent_message"):
        print(json.dumps(dict(type="item.completed", item=dict(type=action, text="Indexing."))))
    print(json.dumps(dict(type="error", message="Reconnecting... 1/5 (stream disconnected before completion: websocket closed by server before response.completed)")), flush=True)
    pathlib.Path({str(marker)!r}).write_text(prompt)
    time.sleep(120)
""")
    if scoped:
        script = script.replace('sys.argv[2] = json.dumps(result)', '''
if context.get("workspace_authoring", {}).get("stage") == "clarify":
    result["acceptance_schedule"].append({**result["acceptance_schedule"][0],
        "key": "protocol", "owner": "provider_research", "due": "provider_research", "evidence": "external"})
if context.get("workspace_metadata_correction"):
    scope = context["research_operation_scope"]
    assert list(scope) == ["c1"]
    detail = dict(status="documented", detail="Fixture rule", citations=[dict(source=1, section="Fixture")])
    result["research_operations"] = dict(non_operation_clauses=[], operations=[
        dict(id="read", name="Read protocol", clause_ids=list(scope), input=detail,
             limits=detail, rejections=detail, results=detail)])
sys.argv[2] = json.dumps(result)''')
    monkeypatch.setattr(fixture, "_WORKFLOW_RESPONSE", script)
    engine, fetched, forbidden = offline_research(tmp_path, monkeypatch, fail_capture=False)
    cfg = engine.config.load().model_dump(mode="json")
    cfg["providers"]["codex"]["profile_map"]["deep"] = {"effort": "high"}
    write_json(engine.config.path, cfg)
    store = engine.store
    if legacy:
        # Pre-upgrade writers recorded sampled diagnostics, no session binding.
        event, checkpoint = store.event, store.checkpoint

        def old_event(rid, kind, data):
            if kind == "agent.started" and data["operation"] == recovery.WRITER:
                data.pop("draft_evidence")
                event(rid, kind, data)
                return event(rid, "agent.output", {"attempt": data["attempt"], "stream": "stderr",
                                                   "detail": "provider 认证或权限异常"})
            return event(rid, kind, data)

        def old_checkpoint(rid, key, data):
            if key.startswith("candidate-cleanup/") and data.get("outcome") == "interrupted":
                data.pop("draft_session")
            return checkpoint(rid, key, data)

        monkeypatch.setattr(store, "event", old_event)
        monkeypatch.setattr(store, "checkpoint", old_checkpoint)
    task = asyncio.create_task(engine.start(requirements_text="Preserve the committed README.",
                                            stop_after=recovery.STAGE))
    try:
        async with asyncio.timeout(45):
            while not marker.exists() or not any(
                    e["data"].get("detail") == "provider 报错" for e in store.events(store.current()["id"])):
                if task.done():
                    pytest.fail(f"Writer did not pause: {(await task)['status']}")
                await asyncio.sleep(0.05)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    run = store.current()
    rid = run["id"]
    assert run["status"] == "PAUSED" and run["stage"] == recovery.STAGE
    writer = Path(store.get(rid, recovery.AUTHOR)["candidate"]["source"])
    claim = store.get(rid, f"infra/{recovery.WRITER}/codex")
    events = [e for e in store.events(rid) if e["data"].get("attempt") == claim["attempt"]]
    assert events[-1]["data"]["outcome"] == "interrupted"
    db = native_history(tmp_path / "synthetic-linux-home/.codex", writer, marker.read_text(), events)
    return engine, rid, writer, db, fetched


@pytest.mark.parametrize("scoped", [True, False])
async def test_interrupted_research_only_indexes_sealed_draft_then_requires_collection_and_review(tmp_path, monkeypatch, scoped):
    engine, rid, writer, history, fetched = await paused(tmp_path, monkeypatch, scoped=scoped, legacy=scoped)
    store = engine.store
    original = store.get(rid, "clarify")
    claim = store.get(rid, f"infra/{recovery.WRITER}/codex")
    save = store.checkpoints

    def interrupted(run, values, **kwargs):
        save(run, values, **kwargs)
        if "provider-result/" + recovery.CHILD in values:
            raise asyncio.CancelledError("index durable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "checkpoints", interrupted)
        with pytest.raises(asyncio.CancelledError, match="index durable"):
            await engine.start(run_id=rid, stop_after=recovery.STAGE)
    assert not fetched and not store.get(rid, recovery.STAGE)
    assert store.get(rid, recovery.KEY)["proof"]["diagnostics"]["errors"] == 1
    assert store.get(rid, recovery.KEY)["proof"]["diagnostics"]["auth_hint"] == scoped
    assert (writer / recovery.REPORT).read_text() == REPORT
    assert store.get(rid, "invocation/" + recovery.WRITER) is None
    assert store.get(rid, "provider-result/" + recovery.WRITER) is None
    before = store.get(rid, recovery.KEY)
    store.checkpoint(rid, recovery.KEY, {**before, "proof": {**before["proof"], "guards": {}}})
    held = await engine.start(run_id=rid, stop_after=recovery.STAGE)
    assert held["status"] == "PAUSED" and held["data"]["last_error"] == "RECOVERY_STOPPED"
    assert not fetched and store.get(rid, recovery.STAGE) is None
    store.checkpoint(rid, recovery.KEY, before)
    result = await engine.start(run_id=rid, stop_after=recovery.STAGE)
    assert result["status"] == "PAUSED" and result["data"]["pause_reason"] == "requested_stage_boundary"
    assert store.get(rid, f"infra/{recovery.WRITER}/codex") == claim
    assert store.get(rid, recovery.SEQUENCE) == 1 and store.get(rid, "clarify") == original
    assert sorted(fetched) == ["https://docs.example.test/cached", "https://docs.example.test/spec"]
    calls = [e["data"]["operation"] for e in store.events(rid) if e["kind"] == "agent.started"]
    assert calls.count(recovery.WRITER) == calls.count(recovery.CHILD) == calls.count("research-review") == 1
    accepted = store.get(rid, recovery.STAGE)
    assert engine.authority.accepted(rid, recovery.STAGE, accepted)
    if scoped:
        assert accepted["research_operations"]["operations"][0]["clause_ids"] == [
            "clause:" + digest(["R1", "protocol"])]
    assert engine.authority.document_text(accepted["document_refs"][0]).startswith(REPORT)
    assert store.get(rid, recovery.KEY)["result"]


async def test_uncertain_or_changed_draft_never_frees_writer_or_dispatches(tmp_path, monkeypatch):
    engine, rid, writer, history, fetched = await paused(tmp_path, monkeypatch)
    store = engine.store
    pending = store.get(rid, recovery.PENDING)
    integration = Path(pending["integration"])
    author = store.get(rid, recovery.AUTHOR)
    baseline = store.get(rid, "workspace-candidate/" + author["candidate"]["id"])
    cleanup_key = "candidate-cleanup/" + author["attempt"]
    cleanup = store.get(rid, cleanup_key)
    calls = [e for e in store.events(rid) if e["kind"] == "agent.started"]
    with controller_lock(store.root):
        store.update(rid, status="RUNNING")

        async def refused():
            with pytest.raises(StateConflict):
                await recovery.resume(engine, rid, integration, pending)
            assert store.get(rid, recovery.KEY) is None and store.get(rid, recovery.PENDING) == pending
            assert store.get(rid, "workspace-candidate/" + author["candidate"]["id"]) == baseline

        for change in (dict(lease="wrong"), dict(status="unknown"), dict(draft_session=None),
                       dict(draft_session=digest("other"))):
            store.checkpoint(rid, cleanup_key, {**cleanup, **change})
            await refused()
        store.checkpoint(rid, cleanup_key, cleanup)
        path = writer / recovery.REPORT
        path.write_text(REPORT + "edited")
        await refused()
        path.write_text(REPORT)
        with sqlite3.connect(history) as db:
            search = db.execute("SELECT item_json FROM thread_items WHERE item_id='search'").fetchone()[0]
            for results in ([], [{"type": "text_result", "status": "denied"}]):
                db.execute("UPDATE thread_items SET item_json=? WHERE item_id='search'",
                           (json.dumps({**json.loads(search), "results": results}),))
                db.commit()
                await refused()
            db.execute("UPDATE thread_items SET item_json=? WHERE item_id='search'", (search,))
            db.commit()
            for mutation in ("status='failed'", "error_json='{}'", "final_agent_item_id='final'"):
                db.execute("UPDATE thread_turns SET " + mutation)
                db.commit()
                await refused()
                db.execute("UPDATE thread_turns SET status='inProgress',error_json=NULL,final_agent_item_id=NULL")
                db.commit()
            for kind in ("commandExecution", "fileChange"):
                db.execute("INSERT INTO thread_items SELECT thread_id,turn_id,'extra',?,"
                           "json_object('type',?,'id','extra','status','denied'),created_at_ms "
                           "FROM thread_items WHERE item_id='draft'", (kind, kind))
                db.commit()
                await refused()
                db.execute("DELETE FROM thread_items WHERE item_id='extra'")
                db.commit()
        with store.connect() as db:
            assert recovery.inspect(engine, db, rid, integration, pending)["report"] == digest(REPORT)
        seal = engine.authoring.candidates.interrupted_document_seal

        def drift(*args):
            result = seal(*args)
            path.write_text(REPORT + "changed before commit")
            return result

        monkeypatch.setattr(engine.authoring.candidates, "interrupted_document_seal", drift)
        await refused()
    assert [e for e in store.events(rid) if e["kind"] == "agent.started"] == calls and not fetched


@pytest.mark.parametrize("event", [
    {"type": "error", "message": "unclassified"},
    {"type": "error", "error": {"code": "PERMISSION_DENIED"}},
    {"type": "item.completed", "item": {"type": "file_change", "status": "denied"}},
    {"type": "thread.started", "thread_id": "another"},
    {"type": "turn.failed", "error": {}},
    {"type": "turn.completed"},
])
def test_interrupted_draft_cannot_ignore_a_refusal_or_terminal(event):
    facts = ProviderFailureFacts("codex")
    facts.event({"type": "thread.started", "thread_id": "synthetic"})
    assert facts.interrupted_draft_session() == digest("synthetic")
    facts.event(event)
    assert facts.interrupted_draft_session() is None


def test_draft_index_cannot_invent_a_link_or_drop_an_unresolved_concern():
    pending = {"spec": {"contracts": {}}, "request": {}}
    source = dict(link=1, claim="A fact", version="", validation="To be confirmed.")
    for changes in ({"questions": ["Unresolved"]}, {"sources": []}, {"sources": [{**source, "link": 3}]}):
        index = recovery.Index(**{**dict(summary="Index", questions=[], sources=[source]), **changes})
        with pytest.raises(StateConflict, match="仍有疑问"):
            recovery._document(pending, index, REPORT, {})


def test_scoped_index_requires_every_obligation_and_maps_only_offered_clauses():
    scope = {"clause:original": "A requirement"}
    pending = {"spec": {"contracts": {"research_operation_scope": digest(scope)}},
               "request": {"research_operation_scope": scope}}
    original = dict(summary="Unverified", questions=[],
                    sources=[dict(link=2, claim="A fact", version="", validation="")])

    def proposal(clause):
        rows = [dict(clause_id=clause, reason="Local setup only")] if clause else []
        return recovery.ScopedIndex(**original, research_operations=dict(operations=[], non_operation_clauses=rows))

    for wrong in ("", "c2", "clause:original"):
        with pytest.raises(StateConflict):
            recovery._document(pending, proposal(wrong), REPORT, {})
    result = recovery._document(pending, proposal("c1"), REPORT, {})
    assert result["research_operations"]["non_operation_clauses"][0]["clause_id"] == "clause:original"
    assert result["sources"][0]["url"] == "https://docs.example.test/cached"
