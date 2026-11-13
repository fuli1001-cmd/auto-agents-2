"""Unknown process state is never promoted into a cleanup receipt."""
import json
from types import SimpleNamespace

import pytest
from test_runtime import configured

from auto_agents_2.faults import StateConflict
from auto_agents_2.provider_cleanup import retain


@pytest.mark.parametrize("process", [None, SimpleNamespace(cleanup_confirmed=False)])
def test_no_process_or_unknown_cleanup_never_creates_a_receipt(tmp_path, process):
    _, store = configured(tmp_path)
    run = store.admit("controlled cleanup fixture", {})["id"]
    assert retain(store, run, "fixture", operation="review", stage="review", provider="codex",
        config_hash="fixture", input_identity="fixture", process=process, outcome="unknown") is None
    assert store.get(run, "provider-cleanup/fixture") is None


def test_unowned_process_cannot_claim_cleanup(tmp_path):
    _, store = configured(tmp_path)
    run = store.admit("controlled cleanup fixture", {})["id"]
    process = SimpleNamespace(cleanup_confirmed=True, record=tmp_path / "unowned.json", command_pid=1)
    with pytest.raises(StateConflict, match="owned managed launch"):
        retain(store, run, "fixture", operation="review", stage="review", provider="codex",
               config_hash="fixture", input_identity="fixture", process=process, outcome="success")
    assert store.get(run, "provider-cleanup/fixture") is None


@pytest.mark.parametrize("damage", ["missing", "run", "operation", "stage", "provider", "config_hash",
                                   "attempt", "input_identity", "supervisor", "command_pid", "status", "process"])
def test_launch_observation_requires_exact_cleanup_and_retains_unknown_records(tmp_path, damage):
    from auto_agents_2.skill_origin import managed_observation
    _, store = configured(tmp_path)
    run = store.admit("controlled cleanup ownership fixture", {})["id"]
    started = {"attempt": "fixture", "operation": "review", "stage": "review", "provider": "codex", "config_hash": "fixture"}
    store.event(run, "agent.started", started)
    store.checkpoint(run, "rounds/T1", {"round": 7})
    process = SimpleNamespace(cleanup_confirmed=True, record=store.root / "processes/fixture.json",
                             command_pid=1234, pid=1233, start="synthetic-start")
    receipt = retain(store, run, "fixture", operation="review", stage="review", provider="codex",
                     config_hash="fixture", input_identity="fixture-input", process=process, outcome="success")
    if damage == "missing":
        receipt = None
    elif damage == "process":
        process.record.parent.mkdir(exist_ok=True)
        unknown = json.dumps({"version": 3, "status": "starting", "cwd": str(tmp_path), "paths": [str(tmp_path)]})
        process.record.write_text(unknown)
    else:
        receipt = {**receipt, damage: (0 if damage == "command_pid" else "" if damage == "input_identity" else "unrelated")}
    store.checkpoint(run, "provider-cleanup/fixture", receipt)
    with pytest.raises(StateConflict):
        managed_observation(store, run)
    assert store.get(run, "provider-cleanup/fixture") == receipt
    assert store.get(run, "rounds/T1") == {"round": 7}
    assert store.get(run, "skills/policy") is None
    if damage == "process":
        assert process.record.read_text() == unknown
