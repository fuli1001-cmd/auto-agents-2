"""Actual historical source capture; no new author or invented acceptance."""
from pathlib import Path

import pytest
from test_recovery_contracts import failure
from test_recovery_policy import ready

from auto_agents_2.errors import AA2Error
from auto_agents_2.legacy_source import capture_task
from auto_agents_2.models import Change, ImplementationResult
from auto_agents_2.recovery import RecoveryDecision
from auto_agents_2.state_codec import checkpoint_wire_bytes_db
from auto_agents_2.workspace import git, tree_hash


async def retained(tmp_path):
    engine, rid, integration, plan, _ = ready(tmp_path)
    task = plan.tasks[2]
    task.allowed_paths += ["retained.bin", "tool.sh", "note.txt"]
    engine.store.checkpoint(rid, "plan", plan.model_dump())
    (integration / ".gitignore").write_text("*.bin\n")
    base = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/legacy-base", "fixture accepted base")
    work = engine.workspaces.allocate(rid, "T3-p0", base)
    engine.resources.register(work, "worktree", rid)
    (work / "part3.py").write_text("retained = True\n")
    (work / "retained.bin").write_bytes(b"\x00\xfflegacy")
    (work / "tool.sh").write_text("#!/bin/sh\nexit 0\n")
    (work / "tool.sh").chmod(0o755)
    (work / "note.txt").write_text("Untracked unfinished work\n")
    proposal = ImplementationResult(summary="Historical applied proposal",
        changes=[Change(path="part3.py", content="retained = True\n")]).model_dump()
    key = "develop/task/" + task.id
    old = {"phase": "rejected", "workspace": str(work), "source_hash": tree_hash(work), "implementation": proposal}
    engine.store.checkpoints(rid, {key: old, "invocation/" + key: {"identity": "historical-operation", "result": proposal},
                                  "rounds/" + task.id: {"round": 7, "stalled": 2}})
    problem = failure(kind="proposal", evidence={"task": task.model_dump(),
        "candidate_error": "Historical controller rejection requires another scoped implementation attempt"})
    engine.recovery.submit(rid, problem)
    active = engine.store.get(rid, "recovery/active")
    selected = RecoveryDecision(failure_id=problem.id, action="repair", task_ids=[task.id], budget_owner=task.id,
        reason="Repair retained source", evidence_refs=problem.evidence_refs)
    _, permit = await engine.recovery_policy.authorize(rid, problem, active, work, plan, selected,
        operation="legacy-source-fixture", candidates={"repair": selected}, force_decision=True)
    active.update(permit=permit, decision=selected.model_dump())
    engine.store.checkpoints(rid, engine.recovery_policy.dispatch_updates(rid, active, [task.id]))
    old["recovery_permit"] = permit
    engine.store.checkpoint(rid, key, old)
    return engine, rid, task, plan, old


@pytest.mark.parametrize("damage", [None, "source", "permit", "process", "runtime", "symlink", "protocol", "mode", "record"])
async def test_legacy_capture_preserves_actual_files_wire_bytes_and_counters(tmp_path, damage):
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    if damage == "source":
        (work / "note.txt").write_text("Preserve concurrent edit\n")
    elif damage == "permit":
        grant = engine.store.get(rid, saved["recovery_permit"])
        grant["outcome"]["tasks"][task.id] = {"status": "completed"}
        engine.store.checkpoint(rid, saved["recovery_permit"], grant)
    elif damage == "process":
        (engine.store.root / "processes").mkdir(exist_ok=True)
        (engine.store.root / "processes/unknown.json").write_text('{"status":"starting"}')
    elif damage == "runtime":
        (work / "node_modules").mkdir()
    elif damage == "symlink":
        (work / "unknown-link").symlink_to("/EXAMPLE_UNREADABLE_SECRET")
        saved["source_hash"] = tree_hash(work)
        grant = engine.store.get(rid, saved["recovery_permit"])
        grant["source_hash"] = saved["source_hash"]
        engine.store.checkpoint(rid, saved["recovery_permit"], grant)
        engine.store.checkpoint(rid, "develop/task/" + task.id, saved)
    elif damage == "protocol":
        saved["output_protocol"] = "workspace-files-v1"
    elif damage == "mode":
        (work / "note.txt").chmod(0o640)
    elif damage == "record":
        saved["feedback"] = {"unpersisted": True}
    keys = ["develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id]
    with engine.store.connect() as db:
        wires = {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    index = Path(git(work, "rev-parse", "--absolute-git-dir")) / "index"
    before = index.read_bytes(), git(work, "rev-parse", "HEAD"), git(work, "show-ref")
    calls = list(engine.agent.calls)
    if damage:
        with pytest.raises(AA2Error):
            capture_task(engine, rid, task, plan, saved)
    else:
        ref = capture_task(engine, rid, task, plan, saved)
        receipt = engine.artifacts.json(ref)
        assert receipt["kind"] == "unaccepted_legacy_task_source"
        assert ".git" not in receipt["entries"]
        assert engine.artifacts.bytes(receipt["entries"]["retained.bin"]["object"]) == b"\x00\xfflegacy"
        assert receipt["entries"]["tool.sh"]["mode"] == 0o755
        assert receipt["entries"]["note.txt"]["kind"] == "file"
        assert capture_task(engine, rid, task, plan, saved) == ref
        for key, original in receipt["original_wires"].items():
            assert engine.artifacts.bytes(original) == wires[key]
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys} == wires
    assert before == (index.read_bytes(), git(work, "rev-parse", "HEAD"), git(work, "show-ref"))
    assert engine.agent.calls == calls
    assert not engine.store.get(rid, "develop/task/" + task.id).get("candidate")


async def test_capture_cannot_bind_a_head_changed_during_enumeration(tmp_path, monkeypatch):
    engine, rid, task, plan, saved = await retained(tmp_path)
    from auto_agents_2 import legacy_source
    original = legacy_source.collect
    def concurrent_commit(*args, **kwargs):
        entries = original(*args, **kwargs)
        git(Path(saved["workspace"]), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-qm", "Concurrent user commit")
        return entries
    monkeypatch.setattr(legacy_source, "collect", concurrent_commit)
    with pytest.raises(AA2Error, match="changed during"):
        capture_task(engine, rid, task, plan, saved)
    assert git(Path(saved["workspace"]), "log", "-1", "--format=%s") == "Concurrent user commit"
    assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
