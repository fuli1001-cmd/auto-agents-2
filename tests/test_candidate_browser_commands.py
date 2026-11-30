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


@pytest.mark.parametrize('proxy', [False, True])
async def test_browser_install_consumes_dry_run_once_without_probe_or_cache_publication(tmp_path, monkeypatch, proxy):
    from auto_agents_2.candidate_browser_commands import install_browser
    from auto_agents_2.util import write_json
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    ambient = 'http://ambient.example.test:8080'
    selected = 'http://selected.example.test:8080'
    monkeypatch.setenv('https_proxy', ambient)
    if proxy:
        config = engine.config.load().model_dump()
        config.update(chromium_download_use_proxy=True, download_proxy_url=selected,
                      chromium_download_timeout_seconds=1800)
        write_json(engine.config.path, config)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    command = engine.environments._command
    calls = []
    async def observed(argv, work, env, *args, **kwargs):
        calls.append((argv[2:], kwargs['timeout']))
        assert str(work) == original.source and [work.stat().st_dev, work.stat().st_ino] == original.directory_identity
        if proxy and '--dry-run' not in argv:
            assert env['HTTPS_PROXY'] == selected and 'https_proxy' not in env
            assert selected in kwargs['log_secrets'] and ambient in kwargs['log_secrets']
        else:
            assert env['https_proxy'] == ambient
        return await command(argv, work, env, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observed)
    result = await install_browser(engine, rid, key)
    assert result['phase'] == 'completed' and result['result']['probe'] == 'pending'
    assert (Path(result['install']) / 'chromium-123/chrome').is_file()
    assert calls == [(['install', '--dry-run', 'chromium'], 60), (['install', 'chromium'], 1800 if proxy else 900)]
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


async def test_completed_install_cannot_adopt_synchronously_replaced_binary_and_manifest(tmp_path, monkeypatch):
    from copy import deepcopy

    from auto_agents_2.candidate_browser_commands import install_browser
    from auto_agents_2.shared_cache import manifest_tree
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    result = await install_browser(engine, rid, key)
    changed = deepcopy(result)
    (Path(result['install']) / 'chromium-123/chrome').write_text('preserve substituted binary')
    changed['result']['manifest'] = manifest_tree(Path(result['install']))
    engine.store.checkpoint(rid, key + '/browser-install', changed)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed canonical result cannot authorize reinstall')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict):
        await install_browser(engine, rid, key)
    assert engine.store.get(rid, key + '/browser-install') == changed
    assert (Path(result['install']) / 'chromium-123/chrome').read_text() == 'preserve substituted binary'


@pytest.mark.parametrize('stage', ['install', 'probe'])
async def test_browser_reservation_does_not_refreeze_changed_observation_after_await(tmp_path, monkeypatch, stage):
    from copy import deepcopy

    from auto_agents_2 import candidate_browser_commands as commands
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    dependency = commands.dry_run if stage == 'install' else commands.install_browser
    name = key + ('/browser-dry-run/observation' if stage == 'install' else '/browser-install/observation')
    changed = {}
    async def after_return(*args):
        result = await dependency(*args)
        value = deepcopy(engine.store.get(rid, name))
        value['cleanup']['identity'] = str(engine.store.root / 'processes/concurrent-observation.json')
        engine.store.checkpoint(rid, name, value)
        changed.update(value)
        return result
    monkeypatch.setattr(commands, 'dry_run' if stage == 'install' else 'install_browser', after_return)
    target = commands.install_browser if stage == 'install' else commands.probe_browser
    with pytest.raises(StateConflict, match='verified'):
        await target(engine, rid, key)
    assert changed and engine.store.get(rid, name) == changed
    assert engine.store.get(rid, key + '/browser-' + stage) is None
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('interrupted', [False, True])
async def test_browser_publication_uses_only_probed_material_and_reconciles_cache(tmp_path, monkeypatch, interrupted):
    import asyncio

    from auto_agents_2.candidate_browser_commands import publish_browser
    from auto_agents_2.shared_cache import SharedCache
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    original_publish = SharedCache.publish
    calls = []
    def observed(self, *args, **kwargs):
        calls.append(True)
        result = original_publish(self, *args, **kwargs)
        if interrupted:
            raise asyncio.CancelledError('Immutable object and index published before consumer checkpoint')
        return result
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(SharedCache, 'publish', observed)
            with pytest.raises(asyncio.CancelledError):
                await publish_browser(engine, rid, key)
        assert engine.store.get(rid, key + '/browser-publication')['phase'] == 'publishing'
        def no_publish(*args, **kwargs):
            pytest.fail('Known published cache material must not be published again')
        monkeypatch.setattr(SharedCache, 'publish', no_publish)
        async def no_command(*args, **kwargs):
            pytest.fail('Completed browser commands cannot repeat after cache publication')
        monkeypatch.setattr(engine.environments, '_command', no_command)
    else:
        monkeypatch.setattr(SharedCache, 'publish', observed)
    result = await publish_browser(engine, rid, key)
    assert result['kind'] == 'shared_browser_cache' and result['phase'] == 'completed'
    published = engine.store.get(rid, key + '/browser-publication')
    assert published['phase'] == 'published' and published['object']['object_id'] == result['object']['object_id']
    assert published['object']['files'] == engine.store.get(rid, key + '/browser-probe')['result']['manifest']
    assert await publish_browser(engine, rid, key) == result
    assert len(calls) == 1 and engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.agent.implementations == 1 and not engine.authoring.candidates.record(ref).get('acceptance')


@pytest.mark.parametrize('fault', ['manifest', 'unknown_publication', 'dependency'])
async def test_browser_cache_publication_rejects_unproved_material_or_dependency(tmp_path, monkeypatch, fault):
    import asyncio
    from copy import deepcopy

    from auto_agents_2 import candidate_browser_commands as commands
    from auto_agents_2.errors import AA2Error
    from auto_agents_2.shared_cache import SharedCache
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    probe = await commands.probe_browser(engine, rid, key)
    calls = []
    publish = SharedCache.publish
    def interrupted_or_changed(self, spec, source, *args, **kwargs):
        calls.append(True)
        if fault == 'unknown_publication':
            raise asyncio.CancelledError('Publication boundary entered, no returned result')
        (source / 'chromium-123/chrome').write_text('preserve changed after probe')
        return publish(self, spec, source, *args, **kwargs)
    if fault == 'dependency':
        original_probe = commands.probe_browser
        async def changed_after_await(*args):
            result = await original_probe(*args)
            row = deepcopy(engine.store.get(rid, key + '/browser-probe'))
            row['result']['concurrent'] = True
            engine.store.checkpoint(rid, key + '/browser-probe', row)
            return result
        monkeypatch.setattr(commands, 'probe_browser', changed_after_await)
        def forbidden(*args, **kwargs):
            pytest.fail('Changed probe dependency must not publish cache')
        monkeypatch.setattr(SharedCache, 'publish', forbidden)
    else:
        monkeypatch.setattr(SharedCache, 'publish', interrupted_or_changed)
    with pytest.raises(asyncio.CancelledError if fault == 'unknown_publication' else AA2Error):
        await commands.publish_browser(engine, rid, key)
    assert engine.store.get(rid, key + '/browser') is None
    if fault == 'unknown_publication':
        with pytest.raises(StateConflict, match='unknown'):
            await commands.publish_browser(engine, rid, key)
        assert calls == [True]
    if fault == 'manifest':
        assert (Path(probe['install']) / 'chromium-123/chrome').read_text() == 'preserve changed after probe'
        assert not list((shared / 'objects').iterdir())
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


async def test_production_cache_miss_runs_finite_browser_chain_without_acceptance(tmp_path, monkeypatch):
    from test_candidate_generator_recheck import dispatched
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, browser_package=True, shared_cache_root=shared, browser_native=True, metadata_runtime=True)
    command = engine.environments._command
    calls = []
    async def observe(argv, work, env, *args, **kwargs):
        calls.append(argv)
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', observe)
    with pytest.raises(StateConflict, match='formal task verification and acceptance still require'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
    key = data['generator_recheck']
    assert len(calls) == 6  # Lock, ci, dry-run/install/probe, then readonly Python metadata.
    assert engine.store.get(rid, key + '/environment')['phase'] == 'completed'
    assert engine.store.get(rid, key + '/browser')['phase'] == 'completed'
    assert engine.store.get(rid, key + '/browser-publication')['phase'] == 'published'
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert not data.get('acceptance')


@pytest.mark.parametrize('reentry', [False, True])
async def test_published_browser_cannot_bind_same_spec_different_object(tmp_path, monkeypatch, reentry):
    import asyncio

    from test_shared_cache import browser_source

    from auto_agents_2 import candidate_generator_browser as browsers
    from auto_agents_2.candidate_browser_commands import publish_browser
    from auto_agents_2.shared_cache import SharedCache
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    prepare = browsers.prepare
    replacement = {}
    def replace_index(*args):
        publication = engine.store.get(rid, key + '/browser-publication')
        assert publication['phase'] == 'published' and engine.store.get(rid, key + '/browser') is None
        cache = SharedCache(engine.config)
        payload = browser_source(tmp_path.parent / (tmp_path.name + '-other-valid-payload'), value='different valid object bytes')
        other = cache.publish(publication['input']['spec'], payload, Path(publication['input']['consumer']), rid,
                              provenance=publication['input']['provenance'])
        assert other['object_id'] != publication['object']['object_id']
        cache.object(other['object_id'])  # Both objects are independently valid immutable cache entries.
        replacement.update(other)
        if reentry:
            raise asyncio.CancelledError('Index advanced after published checkpoint, before alias reservation')
        return prepare(*args)
    with monkeypatch.context() as patch:
        patch.setattr(browsers, 'prepare', replace_index)
        with pytest.raises(asyncio.CancelledError if reentry else StateConflict):
            await publish_browser(engine, rid, key)
    publication = engine.store.get(rid, key + '/browser-publication')
    alias = Path(publication['input']['consumer'])
    assert replacement and not alias.exists() and not alias.is_symlink()
    assert engine.store.get(rid, key + '/browser') is None
    async def forbidden(*args, **kwargs):
        pytest.fail('Cache handoff conflict must not rerun any browser command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    with pytest.raises(StateConflict, match='exact probed publication'):
        await publish_browser(engine, rid, key)
    assert engine.store.get(rid, key + '/browser-publication') == publication
    assert not alias.exists() and not alias.is_symlink()
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('dependency', ['browser-probe', 'browser-probe/observation'])
async def test_normal_cache_hit_cannot_bypass_changed_published_dependencies(tmp_path, monkeypatch, dependency):
    import asyncio
    from copy import deepcopy

    from auto_agents_2 import candidate_generator_browser as browsers
    from auto_agents_2.candidate_browser_commands import publish_browser
    shared = tmp_path.parent / (tmp_path.name + '-isolated-shared')
    engine, rid, plan, base, original, saved, key, ref = await successful(
        tmp_path, monkeypatch, browser_package=True, shared_cache_root=shared, browser_native=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    def before_alias(*args):
        assert engine.store.get(rid, key + '/browser-publication')['phase'] == 'published'
        raise asyncio.CancelledError('Published cache before normal alias entry')
    with monkeypatch.context() as patch:
        patch.setattr(browsers, 'prepare', before_alias)
        with pytest.raises(asyncio.CancelledError):
            await publish_browser(engine, rid, key)
    publication = engine.store.get(rid, key + '/browser-publication')
    name = key + '/' + dependency
    changed = deepcopy(engine.store.get(rid, name))
    changed['concurrent_producer'] = True
    engine.store.checkpoint(rid, name, changed)
    async def forbidden(*args, **kwargs):
        pytest.fail('Normal cache-hit recovery must not rerun any command')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    alias = Path(publication['input']['consumer'])
    with pytest.raises(StateConflict, match='dependency'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert not alias.exists() and not alias.is_symlink()
    assert engine.store.get(rid, key + '/browser') is None
    assert engine.store.get(rid, name) == changed
    assert engine.store.get(rid, key + '/browser-publication') == publication
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
