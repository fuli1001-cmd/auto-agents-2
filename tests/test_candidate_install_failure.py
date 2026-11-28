"""Completed npm-ci observations are distinct from failed lock derivations."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_environment_failure import prepared

from auto_agents_2.candidate_install_failure import require_ci_failure
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.models import Change
from auto_agents_2.resolution_diagnosis import eligible


def with_lock(tmp_path, monkeypatch):
    case = prepared(tmp_path)
    engine = case[0]
    respond = engine.agent._respond
    async def authored(stage, *args, **kwargs):
        result = await respond(stage, *args, **kwargs)
        if stage == 'implement':
            result.changes.append(Change(path='package-lock.json', content='{"lockfileVersion":3,"packages":{}}'))
        return result
    monkeypatch.setattr(engine.agent, '_respond', authored)
    return case


async def failed(case):
    engine, rid, plan, base, context = case
    with pytest.raises(HumanIntervention) as caught:
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    saved = engine.store.get(rid, 'develop/task/T1')
    return caught.value, saved, CandidateRef.model_validate(saved['candidate'])


async def test_real_ci_failure_is_source_bound_readonly_evidence_without_install_retry(tmp_path, monkeypatch):
    from auto_agents_2.artifacts import ArtifactStore
    from auto_agents_2.candidate_install_failure import retain_ci_failure
    from auto_agents_2.candidate_workspace import ExecutionBinding
    case = with_lock(tmp_path, monkeypatch)
    engine, rid, plan, base, context = case
    boundary, saved, ref = await failed(case)
    marker = boundary.requirement.evidence['candidate_failed_installation']
    receipt = require_ci_failure(engine.authoring.candidates, ref, marker['key'])
    data = engine.authoring.candidates.record(ref)
    assert receipt['kind'] == 'failed_npm_ci' and receipt['source'] == ref.seal == data['author_seal']
    assert receipt['input']['execution']['gate'] == data['execution_gate']
    assert receipt['input']['failure']['argv'][1:] == ['ci']
    assert receipt['input']['failure']['cwd'] == ref.source
    assert receipt['input']['cleanup']['status'] == 'cleaned'
    assert receipt['input']['cleanup']['returncode'] == receipt['input']['failure']['exit_code'] == 1
    assert 'candidate_failed_generator' not in boundary.requirement.evidence
    assert not data.get('failed_derivation') and not data.get('pending_derivation')
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert not list((engine.store.root / 'processes').glob('*.json'))
    with monkeypatch.context() as patch:
        def no_archive(*args, **kwargs):
            pytest.fail('Completed CI observation must be verified, never rearchived')
        patch.setattr(ArtifactStore, 'put', no_archive)
        assert retain_ci_failure(engine.authoring.candidates,
            ExecutionBinding.model_validate(receipt['input']['execution']), receipt['input']['directory'],
            receipt['input']['failure'], receipt['input']['cleanup'], await engine.environments.ensure(None)) == marker
    pending = next(iter(engine._environment_waits(rid).values()))
    assert eligible(engine, rid, pending)
    async def no_install(*args, **kwargs):
        pytest.fail('A failed install observation grants no automatic native retry')
    monkeypatch.setattr(engine.environments, '_command', no_install)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    with pytest.raises(StateConflict, match='installation'):
        engine.authoring.candidates.execution_binding(ref, [])
    await engine._wait_prerequisite(rid, boundary)
    active = engine.store.get(rid, 'recovery/active')
    assert active['failure']['evidence']['candidate_environment_failure']['failure_kind'] == 'npm_ci'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    assert engine.authoring.candidates.record(ref) == data


@pytest.mark.parametrize('damage', ['source', 'archive', 'cleanup'])
async def test_ci_observation_rejects_changed_source_or_evidence(tmp_path, monkeypatch, damage):
    case = with_lock(tmp_path, monkeypatch)
    engine, rid, plan, base, context = case
    boundary, saved, ref = await failed(case)
    marker = boundary.requirement.evidence['candidate_failed_installation']
    data = engine.authoring.candidates.record(ref)
    if damage == 'source':
        (Path(ref.source) / 'package-lock.json').write_bytes(b'preserve user change')
    elif damage == 'archive':
        seal = engine.artifacts.json(ref.seal)
        obj = seal['entries']['package-lock.json']['object']
        path = engine.store.root / 'artifacts' / obj['hash'][:2] / obj['hash']
        path.unlink()
    else:
        record = engine.store.get(rid, marker['key'])
        record['input']['cleanup']['status'] = 'unknown'
        engine.store.checkpoint(rid, marker['key'], record)
    with pytest.raises((StateConflict, OSError)):
        require_ci_failure(engine.authoring.candidates, ref, marker['key'])
    pending = next(iter(engine._environment_waits(rid).values()))
    assert eligible(engine, rid, pending) is None
    assert engine.authoring.candidates.record(ref) == data
    assert engine.agent.implementations == 1


async def test_ci_capture_interruption_stays_unknown_without_reinstall(tmp_path, monkeypatch):
    from auto_agents_2.artifacts import ArtifactStore
    from auto_agents_2.candidate_workspace import ExecutionBinding, execution_scope
    case = with_lock(tmp_path, monkeypatch)
    engine, rid, plan, base, context = case
    put = ArtifactStore.put
    def interrupt(store, value, kind, *args, **kwargs):
        result = put(store, value, kind, *args, **kwargs)
        if kind == 'failed_installation_observation':
            raise asyncio.CancelledError('Archive written before completion publication')
        return result
    monkeypatch.setattr(ArtifactStore, 'put', interrupt)
    with pytest.raises(asyncio.CancelledError):
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    with engine.store.connect() as db:
        rows = engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-installation/')
    assert len(rows) == 1 and rows[0][1]['phase'] == 'capturing'
    binding = ExecutionBinding.model_validate(rows[0][1]['input']['execution'])
    candidates = engine.authoring.candidates
    candidate = candidates.record(binding.candidate)
    assert candidate['failed_installation']['phase'] == 'capturing'
    assert candidate['failed_installation']['key'] == rows[0][0]
    with pytest.raises(StateConflict, match='installation'):
        candidates.execution_binding(binding.candidate, [])
    with pytest.raises(StateConflict, match='installation'):
        with execution_scope(binding, candidates):
            pytest.fail('A pre-failure binding cannot enter formal execution during unknown capture')
    with pytest.raises(StateConflict, match='Unfinished controller operations'):
        candidates.accept(binding.candidate, {'output_protocol': 'workspace-files-v1'})
    async def forbidden(*args, **kwargs):
        pytest.fail('Unknown capture must not cause a repeated installer')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    assert engine.store.get(rid, rows[0][0]) == rows[0][1]
    assert candidates.record(binding.candidate) == candidate
    assert engine.agent.implementations == 1


async def test_legacy_retry_and_repeated_resume_cannot_release_failed_npm_runtime(tmp_path, monkeypatch):
    from auto_agents_2.interaction import choice_spec

    case = with_lock(tmp_path, monkeypatch)
    engine, rid, plan, base, context = case
    _, saved, ref = await failed(case)
    store = engine.store
    key = 'candidate-environment/' + ref.id
    started = store.get(rid, key)
    question_key = 'prerequisite/legacy-conda/0'
    question = store.request(rid, question_key, 'Retry Conda preparation', 'conda-receipt',
        choice_spec(['Retry', 'Pause'], ['retry', 'pause'], yes_no=True))
    store.answer(question['id'], 'y', 'conda-receipt')
    store.checkpoint(rid, 'prerequisite/legacy-conda', 1)

    async def forbidden(*args, **kwargs):
        pytest.fail('A legacy answer cannot start an installer, staging or the original checks')

    monkeypatch.setattr(engine.environments, '_command', forbidden)
    monkeypatch.setattr(engine.environments, 'stage_node_cache_only', forbidden)
    monkeypatch.setattr(engine, '_checks', forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict, match='separate cache-only approval'):
            await engine._observed_task(rid, plan.tasks[0], base, plan, context)
        assert store.get(rid, key) == started
        assert store.get(rid, 'develop/task/T1') == saved
        assert store.get(rid, 'prerequisite/legacy-conda') == 1
        store.supersede_questions(rid, question_key, include_answered=True)
    assert store.question(question['id'])['answer'] == 'y'


@pytest.mark.parametrize('fault', ['cleanup', 'argv', 'cwd', 'runtime'])
async def test_ci_capture_requires_exact_completed_command_and_cleanup(tmp_path, monkeypatch, fault):
    from auto_agents_2.errors import EnvironmentCommandError
    case = with_lock(tmp_path, monkeypatch)
    engine, rid, plan, base, context = case
    command = engine.environments._npm_command
    calls = []
    async def alter(*args, **kwargs):
        try:
            return await command(*args, **kwargs)
        except EnvironmentCommandError as exc:
            calls.append(exc.evidence)
            if fault == 'cleanup':
                kwargs['completion'].clear()
            else:
                changed = {'argv': [args[0][0], 'install'], 'cwd': str(tmp_path), 'runtime': 'unproven-runtime'}[fault]
                exc.evidence = {**exc.evidence, ('runtime_identity' if fault == 'runtime' else fault): changed}
            raise
    monkeypatch.setattr(engine.environments, '_npm_command', alter)
    with pytest.raises(HumanIntervention if fault == 'cleanup' else StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    saved = engine.store.get(rid, 'develop/task/T1')
    ref = CandidateRef.model_validate(saved['candidate'])
    assert len(calls) == 1 and not engine.authoring.candidates.record(ref).get('failed_installation')
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-installation/')
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    async def no_retry(*args, **kwargs):
        pytest.fail('Missing completion or mismatched command cannot authorize another install')
    monkeypatch.setattr(engine.environments, '_command', no_retry)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    assert engine.agent.implementations == 1
