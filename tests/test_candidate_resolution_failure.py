"""Recognized dependency failures retain exact inputs before normal submit."""
import asyncio
from pathlib import Path

import pytest
from test_unknown_resolution_diagnosis import configured_case

from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.sandbox import SandboxRunner


def prepared(tmp_path):
    case = configured_case(tmp_path, message="npm error Cannot read properties of null (reading 'edgesOut')")
    engine = case[0]
    engine.sandbox = SandboxRunner(engine.store.root)
    engine.environments.sandbox = engine.verifier.sandbox = engine.sandbox
    return case


def drift(engine, rid, path, kind):
    if kind == 'source':
        target = path / 'package-lock.json'
        target.write_bytes(b'preserve concurrent source')
        return lambda: target.read_bytes() == b'preserve concurrent source'
    if kind == 'answer':
        q = engine.store.request(rid, 'clarify/resolution-source-race/0', 'New input', 'fixture')
        engine.store.answer(q['id'], 'preserve new answer')
        return lambda: engine.store.question(q['id'])['answer'] == 'preserve new answer'
    key = {'budget': 'rounds/another-origin', 'state': 'task_state/T1', 'consumer': 'develop/task/T1'}[kind]
    value = {**engine.store.get(rid, key, {}), 'concurrent': True,
             **({'revision': 9} if kind == 'state' else {})}
    engine.store.checkpoint(rid, key, value)
    return lambda: engine.store.get(rid, key) == value


@pytest.mark.parametrize('kind', ['source', 'answer', 'budget', 'state', 'consumer'])
async def test_recognized_failure_retention_cas_preserves_drift(tmp_path, monkeypatch, kind):
    from auto_agents_2 import candidate_resolution_failure
    engine, rid, plan, base, context = prepared(tmp_path)
    bind = candidate_resolution_failure.diagnosis_binding
    changed = []
    def race(*args):
        binding = bind(*args)
        changed.append(drift(engine, rid, Path(binding['candidate']['source']), kind))
        return binding
    monkeypatch.setattr(candidate_resolution_failure, 'diagnosis_binding', race)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, context)
    assert len(changed) == 1 and changed[0]()
    assert engine.store.get(rid, 'recovery/active') is None
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-diagnosis/')
        assert not engine.store.checkpoint_rows_db(db, rid, prefix='candidate/environment-failures/T1/recognized-')
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('kind', ['source', 'answer', 'budget', 'state', 'consumer'])
async def test_recognized_failure_submit_rechecks_retained_inputs(tmp_path, kind):
    engine, rid, plan, base, context = prepared(tmp_path)
    with pytest.raises(RecoveryNeeded) as caught:
        await engine._task(rid, plan.tasks[0], base, plan, context)
    failure = caught.value.failure
    binding = failure.evidence['candidate_environment_failure']
    owner = engine.store.get(rid, binding['owner'])
    assert owner['phase'] == 'retained'
    check = drift(engine, rid, Path(binding['candidate']['source']), kind)
    with pytest.raises(StateConflict):
        engine.recovery.submit(rid, failure)
    assert check() and engine.store.get(rid, binding['owner']) == owner
    assert engine.store.get(rid, 'recovery/active') is None
    assert engine.store.get(rid, 'recovery/count/' + failure.id) is None
    assert engine.agent.implementations == 1


async def test_recognized_failure_submit_rolls_back_and_replays_without_count_reset(tmp_path, monkeypatch):
    engine, rid, plan, base, context = prepared(tmp_path)
    with pytest.raises(RecoveryNeeded) as caught:
        await engine._task(rid, plan.tasks[0], base, plan, context)
    failure = caught.value.failure
    binding = failure.evidence['candidate_environment_failure']
    owner = engine.store.get(rid, binding['owner'])
    put = engine.store._put
    def interrupted(db, run, key, value):
        put(db, run, key, value)
        if key == 'recovery/active':
            raise asyncio.CancelledError('Active write before the same transaction owner/count publication')
    with monkeypatch.context() as patch:
        patch.setattr(engine.store, '_put', interrupted)
        with pytest.raises(asyncio.CancelledError):
            engine.recovery.submit(rid, failure)
    assert engine.store.get(rid, 'recovery/active') is None
    assert engine.store.get(rid, binding['owner']) == owner
    assert engine.store.get(rid, 'recovery/count/' + failure.id) is None
    engine.recovery.submit(rid, failure)
    active = engine.store.get(rid, 'recovery/active')
    engine.recovery.submit(rid, failure)
    assert engine.store.get(rid, 'recovery/active') == active
    assert engine.store.get(rid, 'recovery/count/' + failure.id) == 1
    assert engine.store.get(rid, binding['owner'])['phase'] == 'admitted'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
