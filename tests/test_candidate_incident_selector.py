"""A live legacy incident is not a protocol selector for unrelated task work."""
import pytest
from test_output_limit_recovery import OP, admit
from test_output_limit_runtime import native_fixture

from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.models import TaskSpec
from auto_agents_2.output_limit_recovery import KEY


@pytest.mark.parametrize("mismatch", [None, "task", "operation", "protocol", "contract", "workspace"])
async def test_task_selector_requires_exact_persisted_incident(tmp_path, monkeypatch, mismatch):
    f = native_fixture(tmp_path, materials=False, probes=False)
    admit(f)
    task = TaskSpec.model_validate(f.context["task"])
    plan = f.store.get(f.rid, "plan")  # This test stops at dispatch, before plan consumption.
    original = f.store.get(f.rid, OP)
    if mismatch == "task":
        task = task.model_copy(update={"id": "unrelated-new-task"})
        f.store.checkpoint(f.rid, "develop/task/" + task.id, {"output_protocol": "workspace-files-v1"})
    elif mismatch == "operation":
        record = f.store.get(f.rid, KEY)
        record["request"]["operation"] = "develop/task/another-operation"
        f.store.checkpoint(f.rid, KEY, record)
    elif mismatch == "protocol":
        f.store.checkpoint(f.rid, OP, {**original, "output_protocol": "workspace-files-v1"})
    elif mismatch == "contract":
        task = task.model_copy(update={"allowed_paths": ["different.py"]})
    elif mismatch == "workspace":
        f.store.checkpoint(f.rid, OP, {**original, "workspace": str(tmp_path / "another-workspace")})
    entered = []
    async def legacy(*args):
        entered.append("precisely persisted legacy task")
        return "fixture-boundary"
    async def new(*args):
        raise AssertionError("An active incident cannot authorize another new operation")
    monkeypatch.setattr(f.engine, "_legacy_task", legacy)
    monkeypatch.setattr(f.engine, "_candidate_task", new)
    if mismatch is None:
        assert await f.engine._task(f.rid, task, "unused", plan, {}) == "fixture-boundary"
        assert entered == ["precisely persisted legacy task"]
    else:
        with pytest.raises(RecoveryPathExhausted):
            await f.engine._task(f.rid, task, "unused", plan, {})
        assert not entered
        retained = f.store.get(f.rid, KEY)
        assert not retained["calls"]
        assert retained["state"] == "stopped"
