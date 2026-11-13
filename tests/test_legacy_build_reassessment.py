import asyncio

import pytest
from test_build_contracts import blocked_workflow

from auto_agents_2.errors import AA2Error
from auto_agents_2.workspace import tree_hash


@pytest.mark.parametrize("damage", ["source", "plan", "scope", "receipt", "wire", "authority", "empty", "mode", "runtime"])
async def test_completed_build_refresh_cannot_author_after_binding_drift(tmp_path, damage):
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_build_checks(rid)
    task = plan.tasks[0]
    if damage == "source":
        (work / "user.txt").write_text("preserve user correction\n")
    elif damage == "plan":
        changed = plan.model_copy(update={"summary": "concurrent plan"})
        workflow.store.checkpoint(rid, "plan", changed.model_dump())
    elif damage == "scope":
        task = task.model_copy(update={"allowed_paths": ["frontend"]})
    elif damage == "empty":
        (work / "user/nested/empty").mkdir(parents=True)
    elif damage == "mode":
        (work / "frontend/source.txt").chmod(0o640)
    elif damage == "runtime":
        (work / "frontend/dist/index.html").write_text("changed owned output")
    elif damage in {"receipt", "wire"}:
        key = "candidate/build-recovery/T004/p0"
        record = workflow.store.get(rid, key)
        if damage == "receipt":
            record["recovered"] = False
        else:
            record["original_wires"]["task"] = workflow.artifacts.put(b"{}", "legacy_operation_wire")
        workflow.store.checkpoint(rid, key, record)
    else:
        workflow.store.checkpoint(rid, "clarify", {"summary": "concurrent specification"})
    saved = workflow.store.get(rid, "develop/task/T004")
    rounds = workflow.store.get(rid, "rounds/T004")
    before = tree_hash(work)
    with pytest.raises(AA2Error):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert not workflow.agent.calls
    assert workflow.store.get(rid, "develop/task/T004") == saved
    assert workflow.store.get(rid, "rounds/T004") == rounds
    assert tree_hash(work) == before


@pytest.mark.parametrize("changed", [False, True])
async def test_build_refresh_prepared_restart_keeps_reserved_round_and_checks_receipt(tmp_path, monkeypatch, changed):
    workflow, rid, plan, base, _, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_build_checks(rid)
    rounds = workflow.store.get(rid, "rounds/T004")
    begin = workflow.authoring.candidates.begin_write
    def interrupt(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(workflow.authoring.candidates, "begin_write", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, plan.tasks[0], base, plan, {"specification": {}})
    assert not workflow.agent.calls
    assert workflow.store.get(rid, "rounds/T004") == rounds
    monkeypatch.setattr(workflow.authoring.candidates, "begin_write", begin)
    if changed:
        key = "candidate/build-recovery/T004/p0"
        record = workflow.store.get(rid, key)
        workflow.store.checkpoint(rid, key, {**record, "source_hash": "changed receipt"})
        with pytest.raises(AA2Error):
            await workflow._task(rid, plan.tasks[0], base, plan, {"specification": {}})
        assert not workflow.agent.calls
    else:
        await workflow._task(rid, plan.tasks[0], base, plan, {"specification": {}})
        assert workflow.agent.calls == [("implement", True), ("review", True)]
    assert workflow.store.get(rid, "rounds/T004") == rounds
