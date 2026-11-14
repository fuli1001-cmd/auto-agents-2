"""Complete environment facts use one readonly command on the original candidate."""

import pytest
from test_candidate_generator_protection import successful

from auto_agents_2.candidate_generator_browser import prepare
from auto_agents_2.candidate_generator_completion import complete
from auto_agents_2.candidate_generator_environment import install
from auto_agents_2.candidate_generator_protection import protect
from auto_agents_2.environment_evidence import PYTHON_METADATA
from auto_agents_2.faults import StateConflict


async def test_complete_environment_keeps_original_failure_and_same_source(tmp_path, monkeypatch):
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    previous = engine.store.get(rid, 'candidate-environment/' + ref.id)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observed(argv, work, *args, **kwargs):
        assert argv[1:] == ['-I', '-c', PYTHON_METADATA]
        assert str(work) == original.source and [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        calls.append(argv)
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observed)
    current, environment = await complete(engine, rid, key)
    assert current == ref and environment.resolution['kind'] == 'environment_resolution'
    evidence = engine.artifacts.json(environment.resolution)
    assert evidence['environment_hash'] == environment.fingerprint
    assert evidence['python']['packages'][0]['name'] == 'fixture-package'
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed environment metadata must not execute or install again')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await complete(engine, rid, key) == (current, environment)
    assert len(calls) == 1 and engine.agent.implementations == 1
    assert engine.store.get(rid, 'candidate-environment/' + ref.id) == previous
    assert engine.store.get(rid, key + '/environment')['phase'] == 'completed'
    assert engine.store.get(rid, 'develop/task/T1') == saved
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(ref, [])
    assert not engine.authoring.candidates.record(ref).get('acceptance')


async def test_environment_observation_interruption_reconciles_without_command(tmp_path, monkeypatch):
    import asyncio

    from auto_agents_2 import candidate_generator_completion as completion
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare(engine, rid, key)
    def interrupted(*args):
        assert engine.store.get(rid, key + '/environment-observation')
        raise asyncio.CancelledError('Environment result captured before final consumer publication')
    with monkeypatch.context() as patch:
        patch.setattr(completion, 'finish', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await complete(engine, rid, key)
    async def forbidden(*args, **kwargs):
        pytest.fail('Known metadata result must not rerun any command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    current, environment = await complete(engine, rid, key)
    assert current == ref and environment.resolution
    assert engine.store.get(rid, key + '/environment')['phase'] == 'completed'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['delete_observation', 'cleanup', 'execution', 'resolution', 'seal'])
async def test_completed_environment_rejects_changed_exact_consumer(tmp_path, monkeypatch, drift):
    from copy import deepcopy
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare(engine, rid, key)
    await complete(engine, rid, key)
    name = key + '/environment'
    value = deepcopy(engine.store.get(rid, name))
    if drift == 'delete_observation':
        name = key + '/environment-observation'
        value = None
    elif drift == 'cleanup':
        value['observation']['cleanup']['identity'] = str(engine.store.root / 'processes/other.json')
    elif drift == 'execution':
        value['execution']['environment']['fingerprint'] = 'other'
    elif drift == 'seal':
        value['final_seal'] = original.seal
    else:
        raw = engine.artifacts.json(value['environment']['resolution'])
        raw['python']['packages'][0]['version'] = '9.9.9'
        value['environment']['resolution'] = engine.artifacts.put(raw, 'environment_resolution')
    engine.store.checkpoint(rid, name, value)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed environment receipt must not rerun metadata or installation')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict):
        await complete(engine, rid, key)
    assert engine.store.get(rid, name) == value
    assert engine.store.get(rid, 'develop/task/T1') == saved


@pytest.mark.parametrize('boundary', ['prespawn', 'after_return'])
@pytest.mark.parametrize('dependency', ['node-ci', 'browser'])
async def test_metadata_execution_and_publication_keep_frozen_environment_dependencies(tmp_path, monkeypatch, boundary, dependency):
    from copy import deepcopy
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare(engine, rid, key)
    command = engine.environments._command
    changed = {}
    def alter():
        name = key + '/' + dependency
        value = deepcopy(engine.store.get(rid, name))
        value['concurrent_dependency'] = True
        engine.store.checkpoint(rid, name, value)
        changed[name] = value
    async def intercepted(*args, **kwargs):
        if boundary == 'prespawn':
            alter()
        result = await command(*args, **kwargs)
        if boundary == 'after_return':
            alter()
        return result
    monkeypatch.setattr(engine.environments, '_command', intercepted)
    if boundary == 'prespawn':
        async def forbidden(*args, **kwargs):
            pytest.fail('Changed dependency must be refused before native metadata spawn')
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await complete(engine, rid, key)
    assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.store.get(rid, key + '/environment')['phase'] != 'completed'
    if boundary == 'after_return':
        assert engine.store.get(rid, key + '/environment-raw')['cleanup']['status'] == 'cleaned'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('boundary', ['resolution_before_finish', 'raw_after_await'])
async def test_environment_result_cannot_rebind_native_or_resolution_producer(tmp_path, monkeypatch, boundary):
    from copy import deepcopy

    from auto_agents_2 import candidate_generator_completion as completion
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare(engine, rid, key)
    changed = {}
    if boundary == 'resolution_before_finish':
        finish = completion.finish
        def substituted(*args):
            native = engine.store.get(rid, key + '/environment-raw')
            row = deepcopy(engine.store.get(rid, key + '/environment-observation'))
            artifact = engine.artifacts.json(row['environment']['resolution'])
            artifact['python']['packages'][0]['version'] = '9.9.9'
            row['environment']['resolution'] = engine.artifacts.put(artifact, 'environment_resolution')
            engine.store.checkpoint(rid, key + '/environment-observation', row)
            changed.update(row)
            assert engine.store.get(rid, key + '/environment-raw') == native
            return finish(*args)
        monkeypatch.setattr(completion, 'finish', substituted)
    else:
        resolve = engine.environments.with_resolution
        async def replaced(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            row = deepcopy(engine.store.get(rid, key + '/environment-raw'))
            row['concurrent_raw'] = True
            engine.store.checkpoint(rid, key + '/environment-raw', row)
            changed.update(row)
            return result
        monkeypatch.setattr(engine.environments, 'with_resolution', replaced)
    with pytest.raises(StateConflict):
        await complete(engine, rid, key)
    assert engine.store.get(rid, key + '/environment')['phase'] == 'launch_reserved'
    assert engine.store.get(rid, key + '/environment-result')
    name = key + ('/environment-observation' if boundary == 'resolution_before_finish' else '/environment-raw')
    assert engine.store.get(rid, name) == changed
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed exact native/result producer must not rerun a command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict):
        await complete(engine, rid, key)
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
