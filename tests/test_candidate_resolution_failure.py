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


@pytest.mark.parametrize('boundary', ['retained', 'observed'])
async def test_normal_task_reentry_recovers_retained_failure_without_in_memory_exception(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import candidate_resolution_failure
    from auto_agents_2.util import digest
    engine, rid, plan, base, context = prepared(tmp_path)
    original = getattr(candidate_resolution_failure, 'retain' if boundary == 'retained' else 'observe')
    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise asyncio.CancelledError('Committed retention/progress, caller lost the in-memory exception')
    with monkeypatch.context() as patch:
        patch.setattr(candidate_resolution_failure, 'retain' if boundary == 'retained' else 'observe', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, plan.tasks[0], base, plan, context)
    saved = engine.store.get(rid, 'develop/task/T1')
    binding = saved['candidate_environment_failure']
    assert engine.store.get(rid, binding['owner'])['phase'] == 'retained'
    assert engine.store.get(rid, 'recovery/active') is None and not saved.get('recovery_permit')
    async def forbidden(*args, **kwargs):
        pytest.fail('Retained failure reentry cannot install, capture or dispatch an author')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    monkeypatch.setattr(engine.authoring, 'generate', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    def no_retain(*args, **kwargs):
        pytest.fail('Retained failure must not be captured again')
    monkeypatch.setattr(candidate_resolution_failure, 'retain', no_retain)
    for _ in range(2):
        with pytest.raises(RecoveryNeeded) as recovered:
            await engine._task(rid, plan.tasks[0], base, plan, context)
    assert recovered.value.failure.model_dump() == engine.store.get(rid, binding['owner'])['direct_failure']
    receipt = engine.store.get(rid, 'automation/observations/T1/' + digest(saved['observation_id']))
    assert receipt['budget_before'] == receipt['budget_after'] == engine.store.get(rid, 'rounds/T1')
    assert receipt['state']['observations'] == 1
    engine.recovery.submit(rid, recovered.value.failure)
    assert engine.store.get(rid, 'recovery/count/' + recovered.value.failure.id) == 1
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'develop/task/T1') == saved


async def test_environment_observation_does_not_overwrite_concurrent_stalled_budget(tmp_path, monkeypatch):
    from auto_agents_2.recovery import FailureRecord
    engine, rid, plan, base, context = prepared(tmp_path)
    observe = engine.convergence.observe
    changed = []
    def raced(*args, **kwargs):
        result = observe(*args, **kwargs)
        if kwargs.get('receipt_context', {}).get('recognized_resolution'):
            value = {**engine.store.get(rid, 'rounds/T1'), 'stalled': 17, 'concurrent_budget': True}
            engine.store.checkpoint(rid, 'rounds/T1', value)
            changed.append(value)
        return result
    monkeypatch.setattr(engine.convergence, 'observe', raced)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, context)
    saved = engine.store.get(rid, 'develop/task/T1')
    owner = engine.store.get(rid, saved['candidate_environment_failure']['owner'])
    assert len(changed) == 1 and engine.store.get(rid, 'rounds/T1') == changed[0]
    with pytest.raises(StateConflict):
        engine.recovery.submit(rid, FailureRecord.model_validate(owner['direct_failure']))
    assert engine.store.get(rid, 'rounds/T1') == changed[0] and engine.store.get(rid, 'recovery/active') is None


@pytest.mark.parametrize('damage', ['owner_missing', 'direct_marker_missing'])
async def test_typed_submit_cannot_fall_back_when_owner_is_missing(tmp_path, damage):
    engine, rid, plan, base, context = prepared(tmp_path)
    with pytest.raises(RecoveryNeeded) as caught:
        await engine._task(rid, plan.tasks[0], base, plan, context)
    failure = caught.value.failure
    key = failure.evidence['candidate_environment_failure']['owner']
    owner = engine.store.get(rid, key)
    replacement = None if damage == 'owner_missing' else {k: v for k, v in owner.items() if k != 'direct_failure'}
    engine.store.checkpoint(rid, key, replacement)
    counts = engine.store.task_origin_state(rid)
    with pytest.raises(StateConflict):
        engine.recovery.submit(rid, failure)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, context)
    assert engine.store.get(rid, key) == replacement
    assert engine.store.get(rid, 'recovery/active') is None
    assert engine.store.get(rid, 'recovery/count/' + failure.id) is None
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix='recovery/failures/' + failure.id)
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1


async def test_unknown_admission_submit_uses_its_own_explicit_receipt(tmp_path):
    from test_unknown_resolution_diagnosis import failed_command

    from auto_agents_2.recovery import FailureRecord
    engine, rid, plan, base, context, boundary = await failed_command(tmp_path)
    await engine._wait_prerequisite(rid, boundary)
    active = engine.store.get(rid, 'recovery/active')
    failure = FailureRecord.model_validate(active['failure'])
    binding = failure.evidence['candidate_environment_failure']
    owner = engine.store.get(rid, binding['owner'])
    assert failure.evidence['resolution_diagnosis'] and not owner.get('direct_failure')
    engine.recovery.submit(rid, failure)
    assert engine.store.get(rid, 'recovery/active') == active
    assert engine.store.get(rid, 'recovery/count/' + failure.id) == 1
    engine.store.checkpoint(rid, binding['owner'], None)
    with pytest.raises(StateConflict):
        engine.recovery.submit(rid, failure)
    assert engine.store.get(rid, binding['owner']) is None
    assert engine.store.get(rid, 'recovery/active') == active
    assert engine.store.get(rid, 'recovery/count/' + failure.id) == 1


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
