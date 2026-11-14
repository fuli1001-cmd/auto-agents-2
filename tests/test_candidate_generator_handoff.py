"""Actual same-source failed command recovery, never a fabricated author response."""
import asyncio
import json

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2 import candidate_generator_handoff as handoff
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.state_codec import put_wire_db


async def failed_again(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    with pytest.raises(HumanIntervention) as caught:
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    current = engine.store.get(rid, 'develop/task/T1')
    key = current['generator_recheck_episode']
    return engine, rid, plan, base, ref, saved, key, caught.value


async def test_persisted_failed_consumer_rethrows_without_command_or_author(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    prepare = handoff.prepare_failure
    def interrupted(*args):
        prepare(*args)
        raise asyncio.CancelledError('Consumer durable, exception and queue not published')
    with monkeypatch.context() as patch:
        patch.setattr(handoff, 'prepare_failure', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    current = engine.store.get(rid, 'develop/task/T1')
    key = current['generator_recheck_episode']
    command = engine.store.get(rid, key + '/command')
    counts = engine.store.task_origin_state(rid)
    async def forbidden(*args, **kwargs):
        pytest.fail('Retained failure cannot rerun its command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(HumanIntervention) as caught:
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert caught.value.requirement.evidence['candidate_failed_generator'] == command['failure']['evidence']['candidate_failed_generator']
    await engine._wait_prerequisite(rid, caught.value)
    result = engine.store.get(rid, key + '/handoff')
    assert result['permit']['phase'] == result['cycle']['phase'] == 'completed'
    assert engine.store.get(rid, 'recovery/active')['failure']['evidence']['candidate_environment_failure']['candidate'] == ref.model_dump()
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1
    assert engine.store.get(rid, saved['recovery_permit']) == result['permit']


async def test_diagnosis_handoff_rolls_back_all_consumers_then_reuses_command(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved, key, boundary = await failed_again(tmp_path, monkeypatch)
    reservation = engine.store.get(rid, key)
    names = ['develop/task/T1', 'task_state/T1', 'recovery/active', reservation['permit_key'],
             reservation['cycle_key'], reservation['binding']['owner'], key + '/handoff']
    before = {name: engine.store.get(rid, name) for name in names}
    put = engine.store._put
    def interrupted(db, run, name, value):
        result = put(db, run, name, value)
        if name == key + '/handoff':
            raise asyncio.CancelledError('Terminal write occurred inside uncommitted transaction')
        return result
    with monkeypatch.context() as patch:
        patch.setattr(engine.store, '_put', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await engine._wait_prerequisite(rid, boundary)
    assert {name: engine.store.get(rid, name) for name in names} == before
    async def forbidden(*args, **kwargs):
        pytest.fail('Admission reconciliation must not execute another command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    await engine._wait_prerequisite(rid, boundary)
    assert engine.store.get(rid, key + '/handoff')
    assert engine.store.get(rid, saved['recovery_permit'])['phase'] == 'completed'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('drift', ['owner', 'permit', 'cycle', 'budget', 'consumer', 'source'])
async def test_diagnosis_handoff_checks_old_episode_inside_final_transaction(tmp_path, monkeypatch, drift):
    from pathlib import Path
    engine, rid, plan, base, ref, saved, key, boundary = await failed_again(tmp_path, monkeypatch)
    record = engine.store.get(rid, key)
    admit = engine.store.admit_resolution_diagnosis
    changed = {}
    def race(*args):
        if drift == 'source':
            (Path(ref.source) / 'package-lock.json').write_text('preserve concurrent output')
        else:
            name = {'owner': record['binding']['owner'], 'permit': record['permit_key'],
                    'cycle': record['cycle_key'], 'budget': 'rounds/unrelated', 'consumer': 'develop/task/T1'}[drift]
            value = {**engine.store.get(rid, name, {}), 'concurrent_postimage': True}
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
        return admit(*args)
    monkeypatch.setattr(engine.store, 'admit_resolution_diagnosis', race)
    with pytest.raises(StateConflict):
        await engine._wait_prerequisite(rid, boundary)
    assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.store.get(rid, key + '/handoff') is None and engine.store.get(rid, 'recovery/active') is None
    if drift != 'permit':
        assert engine.store.get(rid, saved['recovery_permit']) == record['permit']
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve concurrent output'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


async def test_upgrade_after_historical_first_diagnosis_preserves_progress(tmp_path, monkeypatch):
    from test_unknown_resolution_diagnosis import test_actual_diagnosis_no_progress_limit_is_not_increased

    from auto_agents_2.recovery_progress import RecoveryProgress
    original = RecoveryProgress.diagnosis_basis
    first = []
    def historical_first(self, rid, failure, work, plan, operation):
        if not first:
            from auto_agents_2.workspace import tree_hash
            first.append(operation)
            context = self.inputs(rid, failure, work, plan)
            old = self.basis(context, tree_hash(work), 'diagnose', _retained_capture_wire=True)
            self.store.checkpoint(rid, 'recovery/diagnosis-progress-basis/' + operation, old)
        return original(self, rid, failure, work, plan, operation)
    monkeypatch.setattr(RecoveryProgress, 'diagnosis_basis', historical_first)
    # The shared production case executes real first diagnosis, real dispatched
    # recheck, second command, then requires exhaustion with unchanged counts.
    await test_actual_diagnosis_no_progress_limit_is_not_increased(tmp_path)


async def test_actual_exit_change_does_not_merge_previous_same_source_progress(tmp_path, monkeypatch):
    from pathlib import Path

    from auto_agents_2.recovery import FailureRecord
    from auto_agents_2.workspace import tree_hash
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, variable_exit=True)
    permit = engine.store.get(rid, saved['recovery_permit'])
    previous = FailureRecord.model_validate(permit['authority_failure'])
    guard = engine.recovery_policy.progress
    source = tree_hash(Path(ref.source))
    old_context = guard.inputs(rid, previous, Path(ref.source), plan)
    old_variants = guard.equivalent_bases(old_context, source, 'diagnose')
    command = engine.environments._command
    async def exit_two(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_EXIT': '2'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', exit_two)
    with pytest.raises(HumanIntervention) as caught:
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert caught.value.requirement.evidence['exit_code'] == 2
    await engine._wait_prerequisite(rid, caught.value)
    current = FailureRecord.model_validate(engine.store.get(rid, 'recovery/active')['failure'])
    old, new = previous.evidence['environment_failure'], current.evidence['environment_failure']
    assert old['exit_code'] == 1 and new['exit_code'] == 2
    assert [r['hash'] for r in old['logs']] == [r['hash'] for r in new['logs']]
    assert tree_hash(Path(ref.source)) == source
    context = guard.inputs(rid, current, Path(ref.source), plan)
    variants = guard.retained_equivalent_bases(rid, context, source, 'diagnose')
    assert not set(old_variants) & set(variants)
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    assert engine.store.get(rid, saved['recovery_permit'])['phase'] == 'completed'
