"""Protected npm-ci runs once on the real source; partial outcomes cannot replay."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_generator_protection import successful

from auto_agents_2 import candidate_generator_environment as installation
from auto_agents_2.candidate_generator_protection import protect
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('cut', [None, 'after_receipt'])
async def test_protected_node_install_runs_on_same_source_and_recovers_receipt(tmp_path, monkeypatch, cut):
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    await protect(engine, rid, key)
    candidates = engine.authoring.candidates
    before = candidates.record(ref)
    counts = engine.store.task_origin_state(rid)
    command = engine.environments._command
    calls = []
    async def observe(argv, work, *args, **kwargs):
        assert argv == [engine.store.get(rid, key + '/command')['argv'][0], 'ci']
        assert str(work) == original.source and [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        assert candidates.record(ref)['gates']['protection'] == engine.store.get(rid, key + '/protection')['receipt']
        calls.append(argv)
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observe)
    if cut:
        finish = installation.finish_installation
        def stop(*args):
            assert engine.store.get(rid, key + '/node-ci-observation')['completion']['node_installation']
            raise asyncio.CancelledError('Completed producer receipt retained before consumer publication')
        with monkeypatch.context() as patch:
            patch.setattr(installation, 'finish_installation', stop)
            with pytest.raises(asyncio.CancelledError):
                await installation.install(engine, rid, key)
        assert installation.finish_installation is finish
    else:
        await installation.install(engine, rid, key)
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed npm-ci must not execute again')
    monkeypatch.setattr(engine.environments, 'install_candidate_node', forbidden)
    result = await installation.install(engine, rid, key)
    assert await installation.install(engine, rid, key) == result
    assert result['phase'] == 'completed' and result['observation']['completion']['returncode'] == 0
    assert len(calls) == 1 and result['material']['record']['integrity'] == result['material']['integrity']
    current = candidates.record(ref)
    assert current == {**before, 'status': 'EXECUTION_AUTHORIZED', 'execution_gate': before['gates']['protection']}
    assert current['ref'] == ref.model_dump() and engine.store.task_origin_state(rid) == counts
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert not list((engine.store.root / 'processes').glob('*.json'))
    with pytest.raises(StateConflict):
        candidates.execution_binding(ref, [])
    with pytest.raises(StateConflict):
        candidates.accept(ref, {'output_protocol': 'workspace-files-v1', 'summary': 'No final environment or verification'})
    assert Path(ref.source, 'package-lock.json').is_file()


@pytest.mark.parametrize('drift', ['observation', 'cleanup', 'execution'])
async def test_completed_ci_replay_requires_original_observation_and_execution(tmp_path, monkeypatch, drift):
    from copy import deepcopy
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    await protect(engine, rid, key)
    result = await installation.install(engine, rid, key)
    name = key + ('/node-ci-observation' if drift == 'cleanup' else '/node-ci')
    changed = deepcopy(engine.store.get(rid, name))
    if drift == 'cleanup':
        changed['completion']['identity'] = str(engine.store.root / 'processes/another-command.json')
    elif drift == 'observation':
        changed['observation']['completion']['returncode'] = 2
    else:
        changed['execution']['environment']['fingerprint'] = 'another-runtime'
    engine.store.checkpoint(rid, name, changed)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed completed receipt must reject, never reinstall')
    monkeypatch.setattr(engine.environments, 'install_candidate_node', forbidden)
    with pytest.raises(StateConflict):
        await installation.install(engine, rid, key)
    assert engine.store.get(rid, name) == changed
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert result['observation']['completion']['returncode'] == 0


async def test_ci_with_playwright_package_leaves_browser_stage_and_full_ready_pending(tmp_path, monkeypatch):
    from auto_agents_2.util import digest
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, browser_package=True)
    await protect(engine, rid, key)
    async def no_browser(*args, **kwargs):
        pytest.fail('A bounded npm-ci episode must not invoke browser dry-run or installation')
    monkeypatch.setattr(engine.environments, 'prepare_node_browsers', no_browser)
    result = await installation.install(engine, rid, key)
    assert Path(result['material']['mount']['backing'], 'playwright/cli.js').is_file()
    assert result['material']['record']['browser_preparation'] == 'pending'
    assert not (engine.store.root / 'node-records' / (digest(ref.source) + '.json')).exists()
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(ref, [])


async def test_unknown_ci_launch_does_not_repeat_or_finish_material(tmp_path, monkeypatch):
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    await protect(engine, rid, key)
    calls = []
    async def unknown(*args, **kwargs):
        calls.append(True)
        raise asyncio.CancelledError('Native launch reserved but no process result returned')
    monkeypatch.setattr(engine.sandbox, 'spawn', unknown)
    with pytest.raises(asyncio.CancelledError):
        await installation.install(engine, rid, key)
    pending = engine.store.get(rid, key + '/node-ci')
    assert pending['phase'] == 'launch_reserved' and engine.store.get(rid, key + '/node-ci-observation') is None
    with pytest.raises(StateConflict, match='do not repeat'):
        await installation.install(engine, rid, key)
    assert calls == [True] and engine.store.get(rid, key + '/node-ci') == pending
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['permit', 'cycle', 'budget', 'source', 'material'])
async def test_ci_result_publication_requires_original_owner_source_and_material(tmp_path, monkeypatch, drift):
    from auto_agents_2.candidate_workspace import execution_path, execution_scope
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch)
    await protect(engine, rid, key)
    install = engine.environments.install_candidate_node
    changed = {}
    async def race(binding, environment, directory='.', **kwargs):
        await install(binding, environment, directory, **kwargs)
        record = engine.store.get(rid, key)
        if drift == 'source':
            (Path(ref.source) / 'package-lock.json').write_text('preserve current lock')
        elif drift == 'material':
            with execution_scope(binding, engine.authoring.candidates):
                (execution_path(Path(ref.source) / 'node_modules') / 'user.txt').write_text('preserve dependency postimage')
        else:
            name = {'permit': record['permit_key'], 'cycle': record['cycle_key'], 'budget': 'rounds/unrelated'}[drift]
            value = {**engine.store.get(rid, name, {}), 'concurrent_postimage': True}
            # Inject a concurrent producer, not an authorized controller transition.
            import json

            from auto_agents_2.state_codec import put_wire_db
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
    monkeypatch.setattr(engine.environments, 'install_candidate_node', race)
    with pytest.raises(StateConflict):
        await installation.install(engine, rid, key)
    assert engine.store.get(rid, key + '/node-ci')['phase'] == 'launch_reserved'
    assert engine.store.get(rid, key + '/node-ci-observation')['completion']['returncode'] == 0
    assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve current lock'
    if drift == 'material':
        data = engine.authoring.candidates.record(ref)
        modules = Path(next(m['backing'] for m in data['runtime_mounts'] if m['path'] == 'node_modules'))
        assert (modules / 'user.txt').read_text() == 'preserve dependency postimage'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_production_without_playwright_records_bounded_browser_absence(tmp_path, monkeypatch):
    from test_candidate_generator_recheck import dispatched

    from auto_agents_2.candidate_generator_browser import prepare
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True, metadata_runtime=True)
    command = engine.environments._command
    calls = []
    async def observe(argv, work, env, *args, **kwargs):
        calls.append(argv[1:])
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observe)
    async def forbidden(*args, **kwargs):
        pytest.fail('Absent Playwright must not dispatch any browser/cache command')
    monkeypatch.setattr(engine.environments, 'prepare_node_browsers', forbidden)
    with pytest.raises(StateConflict, match='formal task verification and acceptance still require'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
    key = data['generator_recheck']
    receipt = engine.store.get(rid, key + '/browser')
    assert receipt['kind'] == 'browser_not_required'
    assert prepare(engine, rid, key) == receipt
    assert calls[:2] == [['install', '--package-lock-only', '--ignore-scripts'], ['ci']]
    assert len(calls) == 3 and calls[-1][:2] == ['-I', '-c']
    assert engine.store.get(rid, key + '/environment')['phase'] == 'completed'
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and not data.get('acceptance')
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
