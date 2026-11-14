"""Finite browser dry-run uses real managed execution, never a model success claim."""
from pathlib import Path

import pytest
from test_candidate_generator_protection import successful

from auto_agents_2.candidate_browser_commands import dry_run
from auto_agents_2.candidate_generator_browser import prepare
from auto_agents_2.candidate_generator_environment import install
from auto_agents_2.candidate_generator_protection import protect
from auto_agents_2.faults import StateConflict


async def test_exact_browser_dry_run_records_result_once_without_install(tmp_path, monkeypatch):
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    with pytest.raises(StateConflict, match='finite dry-run/install/probe'):
        prepare(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observed(argv, work, *args, **kwargs):
        assert argv[2:] == ['install', '--dry-run', *engine.config.load().environment.playwright_browsers]
        assert str(work) == original.source and [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        calls.append(argv)
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observed)
    result = await dry_run(engine, rid, key)
    assert result['phase'] == 'completed' and result['result']['expected'] == ['chromium-123']
    assert result['result']['cleanup']['status'] == 'cleaned' and result['result']['cleanup']['returncode'] == 0
    assert not any(Path(result['install']).iterdir())
    async def forbidden(*args, **kwargs):
        pytest.fail('A completed dry-run must not dispatch again or install')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await dry_run(engine, rid, key) == result
    assert len(calls) == 1 and engine.agent.implementations == 1
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, key + '/browser') is None
    assert not engine.authoring.candidates.record(ref).get('acceptance')


@pytest.mark.parametrize('drift', ['execution', 'cleanup', 'observation'])
async def test_completed_dry_run_rejects_changed_producer_without_command(tmp_path, monkeypatch, drift):
    from copy import deepcopy
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    await dry_run(engine, rid, key)
    name = key + '/browser-dry-run' + ('/observation' if drift == 'observation' else '')
    value = deepcopy(engine.store.get(rid, name))
    if drift == 'execution':
        value['execution']['environment']['fingerprint'] = 'changed-runtime'
    elif drift == 'cleanup':
        value['result']['cleanup']['identity'] = str(engine.store.root / 'processes/another-command.json')
    else:
        value['cleanup']['returncode'] = 2
    engine.store.checkpoint(rid, name, value)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed dry-run receipt must refuse without another command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict):
        await dry_run(engine, rid, key)
    assert engine.store.get(rid, name) == value
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_unknown_dry_run_launch_keeps_occupied_reservation(tmp_path, monkeypatch):
    import asyncio
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    calls = []
    async def unknown(*args, **kwargs):
        calls.append(True)
        raise asyncio.CancelledError('Reserved native launch with no returned process')
    monkeypatch.setattr(engine.sandbox, 'spawn', unknown)
    with pytest.raises(asyncio.CancelledError):
        await dry_run(engine, rid, key)
    original_record = engine.store.get(rid, key + '/browser-dry-run')
    assert original_record['phase'] == 'launch_reserved'
    with pytest.raises(StateConflict, match='unknown'):
        await dry_run(engine, rid, key)
    assert calls == [True] and engine.store.get(rid, key + '/browser-dry-run') == original_record
    assert engine.store.get(rid, 'develop/task/T1') == saved


@pytest.mark.parametrize('boundary', ['scratch', 'install', 'download_primary', 'download_fallback'])
async def test_dry_run_prespawn_identity_and_actual_download_config(tmp_path, monkeypatch, boundary):
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    command = engine.environments._command
    replacements = []
    async def race(argv, work, env, *args, **kwargs):
        record = engine.store.get(rid, key + '/browser-dry-run')
        if boundary in {'scratch', 'install'}:
            target = Path(record[boundary])
            retained = target.with_name(target.name + '-retained-original')
            target.rename(retained)
            target.mkdir()
            if boundary == 'scratch':
                (target / 'browser').mkdir()
            (target / 'user.txt').write_text('preserve replacement')
            replacements.append(target)
        else:
            name = 'PLAYWRIGHT_DOWNLOAD_HOST' if boundary == 'download_primary' else 'npm_config_playwright_download_host'
            env = {k: v for k, v in env.items() if k != 'PLAYWRIGHT_DOWNLOAD_HOST'}
            env[name] = 'https://example.invalid/changed-source'
        return await command(argv, work, env, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', race)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed directory or actual download configuration must not spawn')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await dry_run(engine, rid, key)
    assert engine.store.get(rid, key + '/browser-dry-run')['phase'] == 'reserved'
    assert engine.store.get(rid, key + '/browser-dry-run/observation') is None
    assert all((path / 'user.txt').read_text() == 'preserve replacement' for path in replacements)


@pytest.mark.parametrize('boundary', ['parse', 'authority', 'after_observation'])
async def test_dry_run_retains_known_output_before_parse_or_publication(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2 import candidate_browser_commands as commands
    from auto_agents_2.errors import AA2Error
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observe(argv, work, env, *args, **kwargs):
        calls.append(argv)
        if boundary == 'parse':
            env = {**env, 'AA2_SYNTHETIC_BROWSER_FORMAT': 'invalid'}
        result = await command(argv, work, env, *args, **kwargs)
        if boundary == 'authority':
            engine.store.checkpoint(rid, 'clarify', {**engine.store.get(rid, 'clarify', {}), 'changed_after_command': True})
        return result
    monkeypatch.setattr(engine.environments, '_command', observe)
    with monkeypatch.context() as patch:
        if boundary == 'after_observation':
            def interrupted(*args):
                raise asyncio.CancelledError('Actual observation durable before parsing/publication')
            patch.setattr(commands, 'finish_dry_run', interrupted)
        with pytest.raises(asyncio.CancelledError if boundary == 'after_observation' else AA2Error):
            await dry_run(engine, rid, key)
    observation = engine.store.get(rid, key + '/browser-dry-run/observation')
    assert observation['cleanup']['status'] == 'cleaned' and observation['cleanup']['returncode'] == 0
    assert engine.artifacts.read(observation['stdout'])
    assert engine.store.get(rid, key + '/browser-dry-run')['phase'] == 'launch_reserved'
    async def forbidden(*args, **kwargs):
        pytest.fail('A retained native result must never rerun its command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    if boundary == 'after_observation':
        assert (await dry_run(engine, rid, key))['phase'] == 'completed'
    else:
        with pytest.raises(AA2Error):
            await dry_run(engine, rid, key)
    assert len(calls) == 1 and engine.agent.implementations == 1
    assert engine.store.get(rid, 'develop/task/T1') == saved


async def test_browser_install_consumes_dry_run_once_without_probe_or_cache_publication(tmp_path, monkeypatch):
    from auto_agents_2.candidate_browser_commands import install_browser
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observed(argv, work, *args, **kwargs):
        calls.append(argv[2:])
        assert str(work) == original.source and [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observed)
    result = await install_browser(engine, rid, key)
    assert result['phase'] == 'completed' and result['result']['probe'] == 'pending'
    assert (Path(result['install']) / 'chromium-123/chrome').is_file()
    assert calls == [['install', '--dry-run', 'chromium'], ['install', 'chromium']]
    async def forbidden(*args, **kwargs):
        pytest.fail('A completed browser install must never run again')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await install_browser(engine, rid, key) == result
    assert engine.store.get(rid, key + '/browser') is None
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_finite_browser_probe_uses_actual_installed_material_once(tmp_path, monkeypatch):
    from auto_agents_2.candidate_browser_commands import BROWSER_PROBE, probe_browser
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observed(argv, work, *args, **kwargs):
        calls.append(argv)
        assert str(work) == original.source
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observed)
    result = await probe_browser(engine, rid, key)
    assert len(calls) == 3 and calls[-1][1:3] == ['-e', BROWSER_PROBE]
    assert result['phase'] == 'completed' and result['result']['publication'] == 'pending'
    assert all(Path(path).is_file() for path in result['result']['executables'])
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed finite browser commands must not run again')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await probe_browser(engine, rid, key) == result
    assert engine.store.get(rid, key + '/browser') is None
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('stage', ['install', 'probe'])
@pytest.mark.parametrize('boundary', ['output_before', 'dependency_before', 'dependency_after', 'material_after_observation'])
async def test_browser_command_preserves_frozen_dependencies_and_producer_material(tmp_path, monkeypatch, stage, boundary):
    from copy import deepcopy

    from auto_agents_2.candidate_browser_commands import install_browser, probe_browser
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    dry = await dry_run(engine, rid, key)
    if stage == 'probe':
        await install_browser(engine, rid, key)
    target = install_browser if stage == 'install' else probe_browser
    command_key = key + '/browser-' + stage
    dependency = key + ('/browser-dry-run' if stage == 'install' else '/browser-install')
    output = Path(dry['install'])
    command = engine.environments._command
    changed = {}
    def change_dependency():
        value = deepcopy(engine.store.get(rid, dependency))
        value['result']['concurrent_dependency'] = True
        engine.store.checkpoint(rid, dependency, value)
        changed['dependency'] = value
    async def inject(argv, work, *args, **kwargs):
        if boundary == 'output_before':
            (output / 'user.txt').write_text('preserve user output')
        elif boundary == 'dependency_before':
            change_dependency()
        result = await command(argv, work, *args, **kwargs)
        if boundary == 'dependency_after':
            change_dependency()
        return result
    monkeypatch.setattr(engine.environments, '_command', inject)
    if boundary in {'output_before', 'dependency_before'}:
        async def no_spawn(*args, **kwargs):
            pytest.fail('Changed output/dependency must not dispatch a native command')
        monkeypatch.setattr(engine.sandbox, 'spawn', no_spawn)
    if boundary == 'material_after_observation':
        put = engine.store._put
        def alter(db, run, name, value):
            result = put(db, run, name, value)
            if name == command_key + '/observation':
                (output / 'chromium-123/chrome').write_text('preserve changed binary')
            return result
        monkeypatch.setattr(engine.store, '_put', alter)
    with pytest.raises(StateConflict):
        await target(engine, rid, key)
    current = engine.store.get(rid, command_key)
    assert current['phase'] == ('reserved' if boundary in {'output_before', 'dependency_before'} else 'launch_reserved')
    if boundary == 'output_before':
        assert (output / 'user.txt').read_text() == 'preserve user output'
    elif boundary == 'material_after_observation':
        assert (output / 'chromium-123/chrome').read_text() == 'preserve changed binary'
        assert engine.store.get(rid, command_key + '/observation')['material']
    else:
        assert engine.store.get(rid, dependency) == changed['dependency']
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_browser_install_normalization_interruption_does_not_reinstall(tmp_path, monkeypatch):
    import asyncio

    from auto_agents_2 import browser_cache
    from auto_agents_2.candidate_browser_commands import install_browser
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    normalize = browser_cache.validate_installation
    def interrupted(*args):
        normalize(*args)
        raise asyncio.CancelledError('Owned .links normalization completed before result publication')
    with monkeypatch.context() as patch:
        patch.setattr(browser_cache, 'validate_installation', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await install_browser(engine, rid, key)
    record = engine.store.get(rid, key + '/browser-install')
    assert record['phase'] == 'launch_reserved' and not (Path(record['install']) / '.links').exists()
    assert engine.store.get(rid, key + '/browser-install/normalization')
    async def forbidden(*args, **kwargs):
        pytest.fail('Normalization recovery must not repeat any command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    result = await install_browser(engine, rid, key)
    assert result['phase'] == 'completed' and result['result']['probe'] == 'pending'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'develop/task/T1') == saved
