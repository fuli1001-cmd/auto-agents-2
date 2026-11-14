"""Formal checks retain the real writer directory without granting acceptance."""
from pathlib import Path

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.faults import StateConflict
from auto_agents_2.verification import VerificationService


@pytest.mark.parametrize('cut', [None, 'completed_verifier', 'unknown'])
async def test_production_generator_recheck_runs_formal_checks_on_original_source(tmp_path, monkeypatch, cut):
    import asyncio
    engine, rid, plan, base, original, saved = await dispatched(
        tmp_path, monkeypatch, successful_recheck=True, metadata_runtime=True)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    engine.verifier = VerificationService(engine.store.root, engine.sandbox, engine.resources)
    verify = engine.verifier.run_candidate
    calls = []
    async def observed(binding, environment):
        assert binding.candidate.source == original.source
        assert binding.candidate.directory_identity == original.directory_identity
        work = Path(binding.candidate.source)
        assert [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        calls.append(binding)
        if cut == 'unknown':
            raise asyncio.CancelledError('Reserved checks interrupted before durable verifier observation')
        result = await verify(binding, environment)
        if cut == 'completed_verifier':
            raise asyncio.CancelledError('Durable verifier complete before episode consumer')
        return result
    monkeypatch.setattr(engine.verifier, 'run_candidate', observed)
    counts = engine.store.task_origin_state(rid)
    if cut:
        with pytest.raises(asyncio.CancelledError):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        monkeypatch.setattr(engine.verifier, 'run_candidate', verify)
        async def forbidden(*args, **kwargs):
            pytest.fail('Interrupted inspection must not launch another native command')
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict, match='unknown outcome' if cut == 'unknown' else 'formal task verification and acceptance still require'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    record = engine.store.get(rid, key + '/checks')
    if cut == 'unknown':
        assert record['phase'] == 'started' and 'checks' not in record
    else:
        assert record['phase'] == 'completed' and record['checks']
        assert all(row['exit_code'] == 0 for row in record['checks'])
        assert record['observation'] == engine.store.get(rid, record['producer'])
    assert record['environment'] == engine.store.get(rid, key + '/environment')
    assert len(calls) == 1 and engine.agent.implementations == 1
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.task_origin_state(rid) == counts
    assert not data.get('acceptance') and data['writer']['status'] == 'cleaned'
    assert not list((engine.store.root / 'processes').glob('*.json'))


@pytest.mark.parametrize('drift', ['permit', 'environment-raw', 'budget'])
async def test_formal_checks_refuse_prespawn_drift_without_overwriting(tmp_path, monkeypatch, drift):
    import json

    from test_candidate_generator_protection import successful

    from auto_agents_2 import candidate_generator_checks as checks
    from auto_agents_2.candidate_generator_completion import complete
    from auto_agents_2.candidate_generator_environment import install
    from auto_agents_2.candidate_generator_protection import protect
    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    await complete(engine, rid, key)
    engine.verifier = VerificationService(engine.store.root, engine.sandbox, engine.resources)
    guard = checks.before_check
    changed = {}
    def substituted(*args):
        name = {'permit': engine.store.get(rid, key)['permit_key'],
                'environment-raw': key + '/environment-raw', 'budget': 'rounds/unrelated'}[drift]
        value = {**engine.store.get(rid, name, {}), 'concurrent': True}
        with engine.store.connect() as db:
            put_wire_db(db, rid, name, json.dumps(value))
        changed[name] = value
        return guard(*args)
    monkeypatch.setattr(checks, 'before_check', substituted)
    async def forbidden(*args, **kwargs):
        pytest.fail('Drifted formal inspection must not spawn')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await checks.run(engine, rid, key, plan.tasks[0], plan)
    assert changed and all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.store.get(rid, key + '/checks')['phase'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert not engine.authoring.candidates.record(ref).get('acceptance')


async def test_formal_checks_keep_required_prototype_human_gate(tmp_path, monkeypatch):
    from test_candidate_generator_protection import successful

    from auto_agents_2.candidate_generator_checks import run
    from auto_agents_2.candidate_generator_completion import complete
    from auto_agents_2.candidate_generator_environment import install
    from auto_agents_2.candidate_generator_protection import protect
    from auto_agents_2.engine import ApprovalBoundary
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    await complete(engine, rid, key)
    async def forbidden(*args, **kwargs):
        pytest.fail('Missing human prototype approval must not launch formal checks')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(ApprovalBoundary):
        await run(engine, rid, key, plan.tasks[0], plan, {'specification': {'frontend': True}})
    assert engine.store.get(rid, key + '/checks') is None
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('field', ['execution', 'resolution'])
async def test_formal_checks_cannot_recapture_replaced_environment_at_await_return(tmp_path, monkeypatch, field):
    from copy import deepcopy

    from test_candidate_generator_protection import successful

    from auto_agents_2 import candidate_generator_completion as completion
    from auto_agents_2.candidate_generator_checks import run
    from auto_agents_2.candidate_generator_environment import install
    from auto_agents_2.candidate_generator_protection import protect
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    await completion.complete(engine, rid, key)
    producer_names = [key + '/environment-' + name for name in ['raw', 'result', 'observation']]
    producers = {name: engine.store.get(rid, name) for name in producer_names}
    complete = completion.complete
    changed = {}
    async def replaced(*args, **kwargs):
        result = await complete(*args, **kwargs)
        row = deepcopy(engine.store.get(rid, key + '/environment'))
        if field == 'execution':
            row['execution']['commands'] = [{'argv': ['unrelated-command']}]
        else:
            raw = engine.artifacts.json(row['environment']['resolution'])
            raw['python']['packages'][0]['version'] = '9.9.9'
            row['environment']['resolution'] = engine.artifacts.put(raw, 'environment_resolution')
        engine.store.checkpoint(rid, key + '/environment', row)
        changed.update(row)
        return result
    monkeypatch.setattr(completion, 'complete', replaced)
    async def forbidden(*args, **kwargs):
        pytest.fail('Replaced environment must not rerun installation/metadata or launch formal checks')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await run(engine, rid, key, plan.tasks[0], plan)
    assert engine.store.get(rid, key + '/checks') is None
    assert engine.store.get(rid, key + '/environment') == changed
    assert all(engine.store.get(rid, name) == value for name, value in producers.items())
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
