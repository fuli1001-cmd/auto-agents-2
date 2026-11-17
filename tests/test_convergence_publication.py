"""Atomic final observation publication; no implementation round or approval."""
import asyncio
import copy
import json

import pytest

from auto_agents_2 import convergence
from auto_agents_2.convergence import Convergence
from auto_agents_2.faults import StateConflict
from auto_agents_2.store import Store
from auto_agents_2.util import digest

TOKEN = ["final", "synthetic-source-bound-observation"]
OBSERVATION = {"criteria": {"actual/check": True}, "source_hash": "synthetic-source"}
PROGRESS = "automation/progress/final"
RECEIPT = "automation/observations/final/" + digest(TOKEN)
RESULT = "owned/final/result"


def setup(tmp_path):
    store = Store(tmp_path)
    run = store.admit("synthetic final observation", {})["id"]
    return store, run, Convergence(store, None)


@pytest.mark.parametrize("legacy", [None, {"round": 9, "stalled": 2}])
def test_final_observation_and_owner_publish_once_without_task_budget_write(tmp_path, legacy):
    store, run, service = setup(tmp_path)
    if legacy is not None:
        store.checkpoint(run, "rounds/final", legacy)
    published, consumed = [], []
    def publish(db, receipt):
        assert store.checkpoint_get_db(db, run, RESULT) is None
        assert receipt["observation"] == OBSERVATION and receipt["approved"] is True
        assert receipt["legacy_budget"] == legacy
        published.append(copy.deepcopy(receipt))
        return {RESULT: receipt}
    def replay(db, receipt):
        assert receipt == store.checkpoint_get_db(db, run, RESULT)
        assert store.checkpoint_get_db(db, run, PROGRESS) == receipt["state"]
        assert store.checkpoint_get_db(db, run, "rounds/final") == legacy
        consumed.append(copy.deepcopy(receipt))
    state = service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish, replay=replay)
    assert state["observations"] == 1 and state["stalled"] == (legacy or {}).get("stalled", 0)
    assert store.get(run, "rounds/final") == legacy
    assert store.get(run, RESULT) == store.get(run, RECEIPT) == published[0]
    assert service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish, replay=replay) == state
    assert consumed == published and len(published) == 1
    assert len([event for event in store.events(run) if event["kind"] == "automation.progress"]) == 1


def test_final_owner_write_and_measurement_roll_back_together_then_replay_once(tmp_path, monkeypatch):
    store, run, service = setup(tmp_path)
    put = store._put
    cuts = []
    def cut(db, rid, name, value):
        put(db, rid, name, value)
        if name == RESULT:
            cuts.append(value)
            raise asyncio.CancelledError("Owner row written before transaction commit")
    monkeypatch.setattr(store, "_put", cut)
    def publish(db, receipt):
        return {RESULT: receipt}
    with pytest.raises(asyncio.CancelledError):
        service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish)
    assert len(cuts) == 1
    assert all(store.get(run, key) is None for key in (PROGRESS, RECEIPT, RESULT, "rounds/final"))
    assert not [event for event in store.events(run) if event["kind"] == "automation.progress"]
    monkeypatch.setattr(store, "_put", put)
    state = service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish)
    assert state["observations"] == 1 and store.get(run, RESULT) == cuts[0]
    with pytest.raises(StateConflict, match="replay guard"):
        service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish)
    assert store.get(run, PROGRESS) == state


@pytest.mark.parametrize("target", [PROGRESS, "rounds/final"])
def test_final_observation_cas_preserves_durable_before_begin_drift(tmp_path, monkeypatch, target):
    store, run, service = setup(tmp_path)
    assess = convergence.assess
    replacement = {"round": 13, "stalled": 7, "preserve": "concurrent state"}
    def drift(*args, **kwargs):
        result = assess(*args, **kwargs)
        store.checkpoint(run, target, replacement)
        return result
    monkeypatch.setattr(convergence, "assess", drift)
    def forbidden(*args):
        pytest.fail("Drift must refuse before the owner publication callback")
    with pytest.raises(StateConflict, match="inputs changed"):
        service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=forbidden)
    assert store.get(run, target) == replacement
    assert store.get(run, RECEIPT) is None and store.get(run, RESULT) is None
    assert not [event for event in store.events(run) if event["kind"] == "automation.progress"]


@pytest.mark.parametrize("target", [PROGRESS, RECEIPT, "rounds/final", "rounds/other-task"])
def test_final_publication_cannot_replace_accounting_keys(tmp_path, target):
    store, run, service = setup(tmp_path)
    with pytest.raises(StateConflict, match="accounting records"):
        service.observe(run, "final", TOKEN, OBSERVATION, publication=lambda db, receipt: {target: {"foreign": True}})
    assert all(store.get(run, key) is None for key in (PROGRESS, RECEIPT, target, "rounds/final"))


@pytest.mark.parametrize("field", ["token", "observation", "approved", "phase", "context"])
def test_owned_final_replay_rejects_foreign_same_key_receipt_without_republishing(tmp_path, field):
    store, run, service = setup(tmp_path)
    def publish(db, receipt):
        return {RESULT: receipt}
    service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=publish)
    original = store.get(run, RECEIPT)
    replacement = {**original, field: {"foreign": "Preserve substituted receipt"}}
    store.checkpoint(run, RECEIPT, replacement)
    def forbidden(*args):
        pytest.fail("Foreign receipt must not publish or reach owner replay")
    with pytest.raises(StateConflict, match="another observation"):
        service.observe(run, "final", TOKEN, OBSERVATION, approved=True, publication=forbidden, replay=forbidden)
    assert store.get(run, RECEIPT) == replacement
    assert store.get(run, RESULT) == original and store.get(run, PROGRESS) == original["state"]


def test_ordinary_final_measurement_keeps_legacy_wire_and_idempotence(tmp_path):
    store, run, service = setup(tmp_path)
    state = service.observe(run, "final", TOKEN, OBSERVATION, approved=True)
    assert set(store.get(run, RECEIPT)) == {"token", "valid", "decision"}
    assert service.observe(run, "final", TOKEN, {"criteria": {"changed": False}}, approved=False) == state
    assert store.get(run, "rounds/final") is None and state["observations"] == 1


def test_owned_measurement_is_stable_across_canonical_artifact_key_order():
    prior = {"evaluations": 1, "stalled": 3, "tracked": {"obligations": {"z": True, "a": True}}}
    canonical_prior = json.loads(json.dumps(prior, sort_keys=True))
    observation = {"criteria": {"z": False, "a": False}}
    actual = Convergence.comparable_state(prior, observation, True, canonical=True)
    assert actual == Convergence.comparable_state(canonical_prior, observation, True, canonical=True)
    assert actual[1]["regressions"] == [["obligations", "a"], ["obligations", "z"]]
    assert actual[0]["stalled"] == 4
    legacy = Convergence.comparable_state(prior, observation, True)
    assert legacy[1]["regressions"] == [["obligations", "z"], ["obligations", "a"]]
