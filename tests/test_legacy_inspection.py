import pytest
from test_task_baselines import setup_candidate
from test_workflow import CodingAgent

from auto_agents_2.errors import AA2Error
from auto_agents_2.legacy_inspection import admit
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.workspace import git


@pytest.mark.parametrize("damage", ["source", "plan", "task", "process", "candidate", "receipt", "root"])
async def test_historical_inspection_refusal_never_authors_or_spends_round(tmp_path, damage):
    actor = CodingAgent()
    workflow, rid, task, plan, work, base = setup_candidate(tmp_path, actor)
    key = "develop/task/" + task.id
    if damage in {"receipt", "root"}:
        assert admit(workflow, rid, task, plan, workflow.store.get(rid, key), base)
    if damage == "source":
        (work / "notes.txt").write_text("preserve the concurrent user change\n")
    elif damage == "plan":
        changed = plan.model_copy(update={"summary": "changed plan"})
        workflow.store.checkpoint(rid, "plan", changed.model_dump())
    elif damage == "task":
        task = task.model_copy(update={"allowed_paths": ["elsewhere.py"]})
    elif damage == "process":
        directory = workflow.store.root / "processes"
        directory.mkdir()
        unknown = directory / "unknown.json"
        unknown.write_bytes(b'{"status":"starting","pid":2147483647}\n')
    elif damage == "candidate":
        workflow.store.checkpoint(rid, "workspace-candidate/retained", {"spec": {"task": task.id}})
    elif damage == "receipt":
        marker = workflow.store.get(rid, key)["legacy_inspection"]
        receipt = workflow.store.get(rid, marker)
        workflow.store.checkpoint(rid, marker, {**receipt, "source_hash": "forged"})
    elif damage == "root":
        old = work.with_name("retained-user-source")
        work.rename(old)
        import shutil
        shutil.copytree(old, work)
    saved = workflow.store.get(rid, key)
    counters = workflow.store.get(rid, "rounds/CHILD")
    head, refs = git(work, "rev-parse", "HEAD"), git(work, "show-ref")
    with pytest.raises(AA2Error):
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert not actor.calls
    assert workflow.store.get(rid, key) == saved
    assert workflow.store.get(rid, "rounds/CHILD") == counters
    assert git(work, "rev-parse", "HEAD") == head and git(work, "show-ref") == refs
    if damage == "source":
        assert (work / "notes.txt").read_text() == "preserve the concurrent user change\n"
    if damage == "process":
        assert unknown.read_bytes() == b'{"status":"starting","pid":2147483647}\n'
    if damage == "root":
        assert (old / "notes.txt").read_text() == (work / "notes.txt").read_text()


async def test_historical_inspection_conflict_requires_recovery_without_new_author(tmp_path):
    actor = CodingAgent()
    workflow, rid, task, plan, work, base = setup_candidate(tmp_path, actor, conflict=True)
    counters = workflow.store.get(rid, "rounds/CHILD")
    with pytest.raises(RecoveryNeeded) as observed:
        await workflow._task(rid, task, base, plan, {"specification": {}})
    assert observed.value.failure.kind == "integration"
    assert not actor.calls and workflow.store.get(rid, "rounds/CHILD") == counters
    assert (work / "value.py").read_text() == "value = 10\n"
    assert workflow.store.get(rid, "develop/task/CHILD")["phase"] == "rejected"
