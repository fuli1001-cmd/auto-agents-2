"""Synthetic guard-keyset probes only; no source acceptance or task approval."""
import copy
from types import SimpleNamespace

import pytest

from auto_agents_2.delivery_design_reentry import DeliveryDesignReentry
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command, PlanResult

PROGRESS = "automation/progress/final"


@pytest.mark.parametrize("shape", ["absent", "null", "value"])
@pytest.mark.parametrize("drift", [None, "accounting", "unrelated"])
def test_historical_guard_image_restores_exact_original_key_presence(shape, drift):
    plan = PlanResult(summary="Unit keyset only", document="# Unit plan", mode="verification_only", tasks=[],
        final_checks=[Command(argv=["synthetic-not-executed"])])
    original = {"unchanged": "bound value"}
    prior = None if shape in {"absent", "null"} else {"observations": 3}
    if shape != "absent":
        original[PROGRESS] = prior
    after = {"observations": 4}
    actual = {"unchanged": "bound value", PROGRESS: after}
    if drift == "accounting":
        actual[PROGRESS] = {"foreign": True}
    elif drift == "unrelated":
        actual["unrelated-new-record"] = {"preserve": 47}
    cursor, pointer = {"phase": "unit"}, {"hash": "unit-mapping"}
    frozen = {"version": 1, "run": "unit", "owner": "unit-owner", "cursor": cursor,
        "mapping": pointer, "plan": plan.model_dump(), "guards": original, "tasks": {}}
    service = object.__new__(DeliveryDesignReentry)
    service.store = SimpleNamespace(checkpoint_get_db=lambda db, rid, key: plan.model_dump() if key == "plan" else None)
    service.require_task_transition_db = lambda *_: (pointer, {"tasks": {}})
    service.require_current_db = lambda *_: cursor
    service._guards = lambda *_: copy.deepcopy(actual)
    service.final_progress_projection = lambda *_: {"before": {PROGRESS: prior}, "after": {PROGRESS: after}}
    preserved = copy.deepcopy(actual)
    if drift:
        with pytest.raises(StateConflict):
            service._require_recorded_final_input(None, "unit", "unit-owner", frozen)
    else:
        assert service._require_recorded_final_input(None, "unit", "unit-owner", frozen) == frozen
    assert actual == preserved
    assert (PROGRESS in frozen["guards"]) == (shape != "absent")
