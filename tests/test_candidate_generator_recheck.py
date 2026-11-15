"""A readonly generator inspection retains the original failed directory and count."""
from pathlib import Path

import pytest
from test_candidate_environment_failure import fail, prepared

from auto_agents_2.candidate_generator_recheck import reserve
from auto_agents_2.faults import StateConflict


async def dispatched(tmp_path, monkeypatch, *, successful_recheck=False, variable_exit=False, browser_package=False, shared_cache_root=None, browser_native=False, metadata_runtime=False, broken_implementation=False, before_acceptance=True, before_commit=True, before_success=True):
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
    if before_acceptance:
        from auto_agents_2 import candidate_generator_acceptance
        def boundary(*args, **kwargs):
            raise StateConflict('Generator environment prepared; formal task verification and acceptance still require their own consumers')
        monkeypatch.setattr(candidate_generator_acceptance, 'accept', boundary)
    if before_commit:
        from auto_agents_2 import candidate_generator_commit
        def commit_boundary(*args, **kwargs):
            raise StateConflict('Generator candidate accepted; private Git and task consumer handoff remain pending')
        monkeypatch.setattr(candidate_generator_commit, 'commit', commit_boundary)
    if before_success:
        from auto_agents_2 import candidate_generator_success
        def success_boundary(*args, **kwargs):
            raise StateConflict('Generator private commit retained; task consumer handoff remains pending')
        monkeypatch.setattr(candidate_generator_success, 'finish', success_boundary)
    if broken_implementation:
        original_author_response = engine.agent._respond
        async def broken(stage, *args, **kwargs):
            result = await original_author_response(stage, *args, **kwargs)
            if stage == 'implement':
                for change in result.changes:
                    if change.path == 'calc.py':
                        change.content = 'def add(a, b): return 0\n'
            return result
        monkeypatch.setattr(engine.agent, '_respond', broken)
    if shared_cache_root is not None:
        from auto_agents_2.shared_cache import SharedCache
        from auto_agents_2.util import write_json
        body = engine.config.load().model_dump(mode='json')
        body['shared_cache'] = {'enabled': True, 'root': str(shared_cache_root)}
        write_json(engine.config.path, body)
        engine.environments.shared = SharedCache(engine.config)
    if successful_recheck or variable_exit or browser_package or browser_native or metadata_runtime:
        import json

        from auto_agents_2.environment import Environment, EnvironmentManager
        prefix = engine.store.root / 'environments/fixture-node'
        npm = prefix / 'bin/npm'
        script = npm.read_text()
        if successful_recheck:
            script = script.replace("if json.loads(Path('package.json').read_text())['version'] == '1.0.0':",
                "if json.loads(Path('package.json').read_text())['version'] == '1.0.0' and not os.environ.get('AA2_SYNTHETIC_RESOLVER_READY'):")
        if variable_exit:
            script = script.replace('sys.exit(1)', "sys.exit(int(os.environ.get('AA2_SYNTHETIC_EXIT', '1')))")
        if browser_package:
            script = script.replace("    Path('node_modules').mkdir(exist_ok=True)",
                "    Path('node_modules/playwright').mkdir(parents=True, exist_ok=True)\n"
                "    Path('node_modules/playwright/cli.js').write_text('throw new Error(\"browser stage must be separate\");')\n"
                "    Path('node_modules/playwright-core').mkdir(exist_ok=True)\n"
                "    Path('node_modules/playwright-core/package.json').write_text(json.dumps({'name':'playwright-core','version':'1.55.1'}))\n"
                "    Path('node_modules/playwright-core/browsers.json').write_text(json.dumps({'browsers':[{'name':'chromium','revision':'123'}]}))")
        if browser_native:
            browser_script = """import os, sys
from pathlib import Path
root = Path(os.environ['PLAYWRIGHT_BROWSERS_PATH'])
if '--dry-run' in sys.argv:
    print('unsupported fixture dry-run format' if os.environ.get('AA2_SYNTHETIC_BROWSER_FORMAT') else 'browser: chromium\\n  Install location: ' + str(root / 'chromium-123'))
else:
    assert sys.argv[1:] == ['install', 'chromium']
    component = root / 'chromium-123'
    component.mkdir(parents=True)
    (component / 'INSTALLATION_COMPLETE').touch()
    binary = component / 'chrome'
    binary.write_text('#!/bin/sh\\nexit 0\\n')
    binary.chmod(0o755)
    (root / '.links').mkdir()
    (root / '.links/client').write_text('synthetic package client')
    print('installed synthetic browser material')
"""
            first, rest = script.split("\n", 1)
            script = first + "\nBROWSER_SCRIPT = " + repr(browser_script) + "\n" + rest
            script = script.replace("write_text('throw new Error(\"browser stage must be separate\");')", "write_text(BROWSER_SCRIPT)")
            node = prefix / 'bin/node'
            node.write_text(f"#!{__import__('sys').executable}\n" + """import json, os, sys
from pathlib import Path
if sys.argv[1] == '-e':
    print(json.dumps([str(Path(os.environ['PLAYWRIGHT_BROWSERS_PATH']) / 'chromium-123/chrome') for _ in sys.argv[4:]]))
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
""")
            node.chmod(0o755)
        npm.write_text(script)
        if metadata_runtime:
            import sys

            from auto_agents_2.environment_evidence import PYTHON_METADATA
            from auto_agents_2.util import digest, write_json
            python = prefix / 'bin/python'
            python.unlink()
            snapshot = {'prefix': str(prefix), 'runtime': {'python': '3.11.18', 'platform': 'linux'}, 'packages': [
                {'name': 'fixture-package', 'version': '1.0.0', 'requires_python': '>=3.11',
                 'requires_dist': [], 'provides_extra': []}]}
            python.write_text(f"#!{sys.executable}\n" + 'import json, os, sys\n' +
                'EXPECTED=' + repr(PYTHON_METADATA) + '\nSNAPSHOT=' + repr(snapshot) + '\n' +
                "if sys.argv[1:] == ['-I', '-c', EXPECTED]:\n    print(json.dumps(SNAPSHOT))\n" +
                "else:\n    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n")
            python.chmod(0o755)
            (prefix / 'aa2-pip.lock').write_text('fixture-package==1.0.0\n')
            (prefix / 'aa2-conda.lock').write_text('@EXPLICIT\nhttps://packages.example.invalid/python-3.11.18-0.conda\n')
            write_json(prefix / 'conda-meta/python.json', {'name': 'python', 'version': '3.11.18', 'build': '0',
                'depends': [], 'constrains': []})
        (prefix / 'aa2-ready.json').write_text(json.dumps({
            'fingerprint': 'fixture-node', 'integrity': EnvironmentManager.integrity(prefix)}))
        if metadata_runtime:
            ready = json.loads((prefix / 'aa2-ready.json').read_text())
            ready.update(pip_hash=digest((prefix / 'aa2-pip.lock').read_bytes()),
                         conda_hash=digest((prefix / 'aa2-conda.lock').read_bytes()))
            (prefix / 'aa2-ready.json').write_text(json.dumps(ready))
            monkeypatch.setattr(engine.environments, 'with_resolution', EnvironmentManager.with_resolution.__get__(engine.environments))
        runtime = Environment(prefix, EnvironmentManager.installed_identity(prefix))
        async def ensure(*args):
            return runtime
        monkeypatch.setattr(engine.environments, 'ensure', ensure)
    boundary, original, ref = await fail(case)
    await engine._wait_prerequisite(rid, boundary)
    respond = engine.agent._respond
    async def recheck(stage, *args, **kwargs):
        result = await respond(stage, *args, **kwargs)
        return result.model_copy(update={'action': 'recheck'}) if stage == 'recovery_diagnosis' else result
    monkeypatch.setattr(engine.agent, '_respond', recheck)
    await engine.recovery.resume(rid)
    return engine, rid, plan, base, ref, engine.store.get(rid, 'develop/task/T1')


async def test_recheck_reservation_keeps_same_candidate_and_no_writer_or_round(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    data = engine.authoring.candidates.record(ref)
    counts = engine.store.task_origin_state(rid)
    key, record = reserve(engine, rid, plan.tasks[0], base, plan, saved)
    assert reserve(engine, rid, plan.tasks[0], base, plan, saved) == (key, record)
    assert record['candidate'] == ref.model_dump() and record['candidate_record'] == data
    assert record['output_preimages'] == {'package-lock.json': None}
    assert engine.authoring.candidates.record(ref) == {**data, 'generator_recheck': key} and data['writer']['status'] == 'cleaned'
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == b''
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['source', 'permit', 'cycle', 'budget'])
async def test_recheck_reserved_inputs_cannot_refresh_after_drift(tmp_path, monkeypatch, drift):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    key, record = reserve(engine, rid, plan.tasks[0], base, plan, saved)
    if drift == 'source':
        (Path(ref.source) / 'package-lock.json').write_bytes(b'preserve user postimage')
    else:
        name = {'permit': record['permit_key'], 'cycle': record['cycle_key'], 'budget': 'rounds/unrelated'}[drift]
        value = {**engine.store.get(rid, name, {}), 'concurrent': True}
        if drift in {'permit', 'cycle'}:
            import json

            from auto_agents_2.state_codec import update_wire_db
            with engine.store.connect() as db:
                update_wire_db(db, rid, name, json.dumps(value))
        else:
            engine.store.checkpoint(rid, name, value)
    with pytest.raises(StateConflict):
        reserve(engine, rid, plan.tasks[0], base, plan, saved)
    assert engine.store.get(rid, key) == record and engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_bytes() == b'preserve user postimage'
    else:
        assert engine.store.get(rid, name) == value


@pytest.mark.parametrize('drift', ['owner', 'budget', 'control_fd'])
async def test_move_rechecks_owner_and_actual_descriptors_in_transaction(tmp_path, monkeypatch, drift):
    import asyncio
    import json
    import os
    from contextlib import contextmanager

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2 import safe_files
    from auto_agents_2.state_codec import update_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    move = inspection._move
    def before_move(*args):
        raise asyncio.CancelledError('Restoration intent persisted; no move yet')
    with monkeypatch.context() as patch:
        patch.setattr(inspection, '_move', before_move)
        with pytest.raises(asyncio.CancelledError):
            inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    key, record = reserve(engine, rid, plan.tasks[0], base, plan, saved)
    restoration = engine.store.get(rid, key + '/restore')
    control = Path(restoration['quarantine']).parent
    wrong = tmp_path / 'wrong-control'
    wrong.mkdir()
    scene = inspection.restoration_scene
    fired = []
    changed = {}
    def observe(*args):
        value = scene(*args)
        # reserve/require checks first; inject after restore_outputs' direct
        # scene observation and before it reopens the movement descriptors.
        import inspect
        if inspect.currentframe().f_back.f_code.co_name == 'restore_outputs' and not fired:
            fired.append(True)
            if drift != 'control_fd':
                name = record['binding']['owner'] if drift == 'owner' else 'rounds/unrelated'
                data = {**engine.store.get(rid, name, {}), 'concurrent_before_move': True}
                if drift == 'owner':
                    with engine.store.connect() as db:
                        update_wire_db(db, rid, name, json.dumps(data))
                else:
                    engine.store.checkpoint(rid, name, data)
                changed[name] = data
        return value
    monkeypatch.setattr(inspection, 'restoration_scene', observe)
    directory = safe_files.directory_fd
    @contextmanager
    def substituted(path, **kwargs):
        import inspect
        movement = inspect.currentframe().f_back.f_code.co_name == '__enter__'
        # The restore_outputs direct open is the first control open after the
        # injected direct scene; scene validation keeps opening the real path.
        stack = inspect.stack()
        direct = len(stack) > 2 and stack[2].function == 'restore_outputs'
        target = wrong if drift == 'control_fd' and fired and movement and direct and Path(path) == control else path
        with directory(target, **kwargs) as fd:
            yield fd
    monkeypatch.setattr(safe_files, 'directory_fd', substituted)
    moved = []
    def forbidden(*args):
        moved.append(True)
        return move(*args)
    monkeypatch.setattr(inspection, '_move', forbidden)
    with pytest.raises(StateConflict):
        inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    assert fired and not moved and (Path(ref.source) / 'package-lock.json').read_bytes() == b''
    assert not os.path.lexists(restoration['quarantine'])
    assert engine.store.get(rid, key + '/restore') == restoration
    assert all(engine.store.get(rid, name) == data for name, data in changed.items())


@pytest.mark.parametrize('damage', ['historical_control', 'preimages', 'candidate', 'candidate_record', 'base', 'phase'])
async def test_episode_cannot_lose_old_control_or_replace_restoration_inputs(tmp_path, monkeypatch, damage):
    import json
    from copy import deepcopy

    from auto_agents_2.state_codec import update_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    key, record = reserve(engine, rid, plan.tasks[0], base, plan, saved)
    if damage == 'historical_control':
        name = next(name for name in record['previous_owner']['controls']
                    if name.startswith('recovery/permits/') and name != record['permit_key'])
        value = {**engine.store.get(rid, name), 'concurrent_old_diagnosis': True}
    else:
        name, value = key, deepcopy(record)
        if damage == 'preimages':
            value['output_preimages']['unapproved.py'] = None
        elif damage == 'candidate':
            value['candidate']['source'] += '-substitute'
        elif damage == 'candidate_record':
            value['candidate_record']['spec']['generated_paths'].append('unapproved.py')
        elif damage == 'phase':
            value['phase'] = 'restored'
        else:
            value['base'] = '0' * 40
    with engine.store.connect() as db:
        update_wire_db(db, rid, name, json.dumps(value))
    with pytest.raises(StateConflict):
        reserve(engine, rid, plan.tasks[0], base, plan, saved)
    assert engine.store.get(rid, name) == value
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == b''
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('boundary', [None, 'before_move', 'after_move'])
async def test_same_directory_output_restoration_preserves_failed_file_and_reconciles(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.candidate_workspace import _shape, collect
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    original = engine.authoring.candidates.record(ref)
    counts = engine.store.task_origin_state(rid)
    move = inspection._move
    moved = []
    def interrupted(*args):
        if boundary == 'after_move':
            move(*args)
            moved.append(True)
        raise asyncio.CancelledError('Exact filesystem restoration boundary')
    if boundary:
        with monkeypatch.context() as patch:
            patch.setattr(inspection, '_move', interrupted)
            with pytest.raises(asyncio.CancelledError):
                inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    def once(*args):
        if moved:
            pytest.fail('Completed move must not replay')
        move(*args)
        moved.append(True)
    monkeypatch.setattr(inspection, '_move', once)
    key, receipt = inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    assert inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved) == (key, receipt)
    assert receipt['phase'] == 'completed' and len(moved) == 1
    assert Path(receipt['quarantine']).read_bytes() == b''
    assert not (Path(ref.source) / 'package-lock.json').exists()
    expected = engine.artifacts.json(ref.seal)['entries']
    assert _shape(collect(Path(ref.source), placeholders=original['placeholders'])) == _shape(expected)
    assert engine.authoring.candidates.record(ref) == {**original, 'generator_recheck': key}
    assert engine.store.task_origin_state(rid) == counts and engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1
    with pytest.raises(StateConflict, match='single-command'):
        engine.authoring.candidates.execution_binding(ref, [])


@pytest.mark.parametrize('drift', ['replacement', 'other_source'])
async def test_output_restoration_preserves_concurrent_user_postimages(tmp_path, monkeypatch, drift):
    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.util import atomic_write
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    move = inspection._move
    changed = []
    def race(src, name, dst, target):
        if target == 'failed-output' and drift == 'replacement' and not changed:
            atomic_write(Path(ref.source) / 'package-lock.json', b'preserve concurrent replacement', 0o644)
            changed.append(True)
        move(src, name, dst, target)
        if target == 'failed-output' and drift == 'other_source' and not changed:
            (Path(ref.source) / 'user-note').write_text('preserve unrelated source')
            changed.append(True)
    monkeypatch.setattr(inspection, '_move', race)
    with pytest.raises(StateConflict):
        inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    assert changed and engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    assert engine.store.get(rid, 'develop/task/T1') == saved
    if drift == 'replacement':
        assert (Path(ref.source) / 'package-lock.json').read_bytes() == b'preserve concurrent replacement'
    else:
        assert (Path(ref.source) / 'user-note').read_text() == 'preserve unrelated source'
    def forbidden(*args):
        pytest.fail('Changed restoration outcome cannot be retried')
    monkeypatch.setattr(inspection, '_move', forbidden)
    with pytest.raises(StateConflict):
        inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)


@pytest.mark.parametrize('replacement', ['symlink', 'directory', 'open_failure', 'occupied_original'])
async def test_restoration_returns_unexpected_entry_without_following_or_overwriting(tmp_path, monkeypatch, replacement):
    import os

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2 import safe_files
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    path = Path(ref.source) / 'package-lock.json'
    secret = tmp_path / 'outside-placeholder'
    secret.write_text('EXAMPLE_PRIVATE_FILE_NOT_TO_BE_READ')
    move, opened = inspection._move, safe_files.regular_file
    calls = []
    def race(src, name, dst, target):
        if target == 'failed-output' and not calls:
            calls.append(True)
            if replacement in {'symlink', 'directory', 'occupied_original'}:
                path.unlink()
                if replacement == 'directory':
                    path.mkdir()
                    (path / 'user-entry').write_text('preserve directory')
                else:
                    path.symlink_to(secret)
        move(src, name, dst, target)
        if target == 'failed-output' and replacement == 'occupied_original':
            path.write_text('preserve newly occupied original name')
    def opening(folder, name):
        if replacement == 'open_failure' and name == 'failed-output' and calls:
            raise OSError('injected open failure after move')
        return opened(folder, name)
    monkeypatch.setattr(inspection, '_move', race)
    monkeypatch.setattr(safe_files, 'regular_file', opening)
    with pytest.raises(StateConflict):
        inspection.restore_outputs(engine, rid, plan.tasks[0], base, plan, saved)
    assert len(calls) == 1 and secret.read_text() == 'EXAMPLE_PRIVATE_FILE_NOT_TO_BE_READ'
    if replacement == 'directory':
        assert (path / 'user-entry').read_text() == 'preserve directory'
    elif replacement == 'occupied_original':
        assert path.read_text() == 'preserve newly occupied original name'
        with engine.store.connect() as db:
            records = engine.store.checkpoint_rows_db(db, rid, prefix='candidate-generator-recheck/')
        record = next(value for key, value in records if key.endswith('/restore'))
        assert Path(record['quarantine']).is_symlink()
    elif replacement == 'symlink':
        assert path.is_symlink() and os.readlink(path) == str(secret)
    else:
        assert path.read_bytes() == b''
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


async def test_new_permitted_generator_command_runs_once_on_original_source(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.candidate_workspace import current_execution
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    old = engine.authoring.candidates.record(ref)
    old_capture = engine.store.get(rid, old['failed_derivation']['key'])
    counts = engine.store.task_origin_state(rid)
    command = engine.environments._command
    calls = []
    async def once(argv, work, *args, **kwargs):
        assert current_execution().candidate.id == ref.id and work == Path(ref.source)
        assert [work.stat().st_dev, work.stat().st_ino] == ref.directory_identity
        calls.append(list(argv))
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', once)
    key, result = await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert result['phase'] == 'failed' and result['cleanup']['status'] == 'cleaned'
    assert result['failure']['evidence']['capture_status'] == 'complete'
    assert result['failure']['evidence']['candidate_failed_generator'] != old['failed_derivation']
    assert result['intent']['inspection_episode'] == key
    async def forbidden(*args, **kwargs):
        pytest.fail('A completed recheck command cannot be repeated')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved) == (key, result)
    assert len(calls) == 1 and engine.agent.implementations == 1
    assert engine.store.task_origin_state(rid) == counts and engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, old['failed_derivation']['key']) == old_capture
    current = engine.authoring.candidates.record(ref)
    assert current['spec'] == old['spec'] and current['writer'] == old['writer']
    assert current['author_seal'] == old['author_seal'] and current['ref'] == old['ref']
    with pytest.raises(StateConflict):
        engine.authoring.candidates.execution_binding(ref, [])


@pytest.mark.parametrize('boundary', ['before_spawn', 'after_command_before_capture'])
async def test_unknown_new_command_outcome_never_replays(tmp_path, monkeypatch, boundary):
    import asyncio

    from auto_agents_2 import candidate_environment_failure, candidate_generator_recheck
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    calls = []
    spawn = engine.sandbox.spawn
    async def observed(*args, **kwargs):
        calls.append(True)
        if boundary == 'before_spawn':
            raise asyncio.CancelledError('Launch boundary reserved; no process returned')
        return await spawn(*args, **kwargs)
    monkeypatch.setattr(engine.sandbox, 'spawn', observed)
    if boundary == 'after_command_before_capture':
        def interrupted(*args, **kwargs):
            raise asyncio.CancelledError('Command returned and cleaned, but no durable failure capture yet')
        monkeypatch.setattr(candidate_environment_failure, 'retain_lock_failure', interrupted)
    with pytest.raises(asyncio.CancelledError):
        await candidate_generator_recheck.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    key = engine.authoring.candidates.record(ref)['generator_recheck']
    retained = engine.store.get(rid, key + '/command')
    assert retained['phase'] == 'launch_reserved'
    async def forbidden(*args, **kwargs):
        pytest.fail('An unknown new command outcome must not launch again')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict, match='unknown'):
        await candidate_generator_recheck.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert engine.store.get(rid, key + '/command') == retained
    assert len(calls) == 1 and engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('drift', ['placeholder', 'argv', 'owner', 'budget'])
async def test_new_command_launch_rechecks_exact_operation_and_current_owner(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2 import candidate_generator_recheck
    from auto_agents_2.state_codec import update_wire_db
    from auto_agents_2.util import atomic_write
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch)
    command = engine.environments._command
    changed = {}
    async def race(argv, work, *args, **kwargs):
        if drift == 'placeholder':
            atomic_write(work / 'package-lock.json', b'preserve replaced output', 0o644)
        elif drift == 'argv':
            argv = [argv[0], 'ci']
        else:
            name = saved['candidate_environment_failure']['owner'] if drift == 'owner' else 'rounds/unrelated'
            value = {**engine.store.get(rid, name, {}), 'concurrent_before_launch': True}
            if drift == 'owner':
                with engine.store.connect() as db:
                    update_wire_db(db, rid, name, json.dumps(value))
            else:
                engine.store.checkpoint(rid, name, value)
            changed[name] = value
        return await command(argv, work, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', race)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed command/placeholder/owner/budget must not reach native spawn')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await candidate_generator_recheck.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    if drift == 'placeholder':
        assert (Path(ref.source) / 'package-lock.json').read_bytes() == b'preserve replaced output'
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('cut', [None, 'success_completion', 'failure_completion'])
async def test_completed_command_receipt_reconciles_without_native_replay(tmp_path, monkeypatch, cut):
    import asyncio

    from auto_agents_2 import candidate_generator_recheck as inspection
    success = cut != 'failure_completion'
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=success)
    original = engine.authoring.candidates.record(ref)
    counts = engine.store.task_origin_state(rid)
    command = engine.environments._command
    calls = []
    async def execute(argv, work, env, *args, **kwargs):
        calls.append(work)
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', execute)
    publish = inspection.publish_command
    def interrupted(*args):
        raise asyncio.CancelledError('Candidate completion durable; command publication not started')
    if cut:
        with monkeypatch.context() as patch:
            patch.setattr(inspection, 'publish_command', interrupted)
            with pytest.raises(asyncio.CancelledError):
                await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    else:
        await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    async def forbidden(*args, **kwargs):
        pytest.fail('A completed native command cannot run again')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    key, result = await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert result['phase'] == ('succeeded' if success else 'failed')
    assert result['cleanup']['status'] == 'cleaned' and calls == [Path(ref.source)]
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1
    assert engine.store.get(rid, 'develop/task/T1') == saved
    current = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
    for name in ('spec', 'writer', 'author_seal'):
        assert current[name] == original[name]
    if success:
        assert result['receipt'] in current['derivations']
        assert (Path(ref.source) / 'package-lock.json').read_text() == '{"lockfileVersion":3,"packages":{}}'
        assert current['status'] == 'PRECHECKED' and not current.get('acceptance')
        assert engine.store.get(rid, key + '/precheck')['receipt'] == current['precheck']
    assert inspection.publish_command(engine.authoring.candidates, rid, key) == (key, result)
    assert publish is inspection.publish_command


@pytest.mark.parametrize('success', [False, True])
@pytest.mark.parametrize('drift', ['owner', 'permit', 'cycle', 'budget', 'authority', 'spec', 'writer'])
async def test_returned_command_cannot_publish_over_changed_inputs(tmp_path, monkeypatch, success, drift):
    import json

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=success)
    command = engine.environments._command
    async def execute(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', execute)
    put = engine.artifacts.put
    changed = {}
    def race(value, kind, *args, **kwargs):
        result = put(value, kind, *args, **kwargs)
        if kind == ('candidate_derivation' if success else 'failed_generator_observation') and not changed:
            candidate = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
            owner = engine.store.get(rid, candidate['generator_recheck'])
            name = {'owner': owner['binding']['owner'], 'permit': owner['permit_key'],
                    'cycle': owner['cycle_key'], 'budget': 'rounds/unrelated', 'authority': 'clarify',
                    'spec': engine.authoring.candidates._key(ref.id),
                    'writer': engine.authoring.candidates._key(ref.id)}[drift]
            current = engine.store.get(rid, name, {})
            if drift in {'spec', 'writer'}:
                current[drift]['concurrent_postimage'] = True
            else:
                current['concurrent_postimage'] = True
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(current))
            changed[name] = current
        return result
    monkeypatch.setattr(engine.artifacts, 'put', race)
    # CandidateWorkspace has a separate ArtifactStore instance over the same root.
    monkeypatch.setattr(engine.authoring.candidates.artifacts, 'put', race)
    with pytest.raises(StateConflict):
        await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert changed and all(engine.store.get(rid, name) == value for name, value in changed.items())
    data = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
    key = data['generator_recheck']
    assert engine.store.get(rid, key + '/observation')['phase'] == ('succeeded' if success else 'failed')
    assert engine.store.get(rid, key + '/completion') is None
    assert engine.store.get(rid, key + '/command')['phase'] == 'launch_reserved'
    assert data['ref'] == ref.model_dump() and not data.get('acceptance')
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('drift', ['permit', 'cycle', 'budget', 'authority', 'spec', 'writer', 'source'])
async def test_completed_candidate_still_requires_final_publication_cas(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True)
    command = engine.environments._command
    async def execute(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', execute)
    publish = inspection.publish_command
    changed = {}
    def race(candidates, run, key):
        record = engine.store.get(rid, key)
        if drift == 'source':
            (Path(ref.source) / 'package-lock.json').write_text('preserve concurrent source')
        else:
            name = {'permit': record['permit_key'], 'cycle': record['cycle_key'],
                    'budget': 'rounds/unrelated', 'authority': 'clarify', 'spec': candidates._key(ref.id),
                    'writer': candidates._key(ref.id)}[drift]
            value = engine.store.get(rid, name, {})
            if drift in {'spec', 'writer'}:
                value[drift]['concurrent_postimage'] = True
            else:
                value['concurrent_postimage'] = True
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
        return publish(candidates, run, key)
    monkeypatch.setattr(inspection, 'publish_command', race)
    with pytest.raises(StateConflict):
        await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    key = engine.store.get(rid, engine.authoring.candidates._key(ref.id))['generator_recheck']
    assert engine.store.get(rid, key + '/completion')['phase'] == 'succeeded'
    assert engine.store.get(rid, key + '/command')['phase'] == 'launch_reserved'
    assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve concurrent source'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('success', [False, True])
async def test_lost_episode_marker_cannot_fall_back_to_ordinary_publication(tmp_path, monkeypatch, success):
    import json

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=success)
    command = engine.environments._command
    changed = {}
    async def execute(argv, work, env, *args, **kwargs):
        try:
            return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
        finally:
            name = engine.authoring.candidates._key(ref.id)
            value = engine.store.get(rid, name)
            changed['key'] = value.pop('generator_recheck')
            changed['candidate'] = value
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
    monkeypatch.setattr(engine.environments, '_command', execute)
    with pytest.raises(StateConflict, match='episode marker'):
        await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    assert engine.authoring.candidates.record(ref) == changed['candidate']
    assert engine.store.get(rid, changed['key'] + '/completion') is None
    assert engine.store.get(rid, changed['key'] + '/observation')['phase'] == ('succeeded' if success else 'failed')
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['permit', 'budget', 'writer', 'source'])
async def test_success_precheck_publication_revalidates_frozen_owner_and_source(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2 import candidate_generator_recheck as inspection
    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True)
    command = engine.environments._command
    async def success(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', success)
    put = engine.authoring.candidates.artifacts.put
    changed = {}
    def race(value, kind, *args, **kwargs):
        result = put(value, kind, *args, **kwargs)
        if kind == 'candidate_precheck' and not changed:
            candidate = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
            key = candidate['generator_recheck']
            record = engine.store.get(rid, key)
            if drift == 'source':
                (Path(ref.source) / 'package-lock.json').write_text('preserve post-precheck user change')
                changed['source'] = True
            else:
                name = {'permit': record['permit_key'], 'budget': 'rounds/unrelated',
                        'writer': engine.authoring.candidates._key(ref.id)}[drift]
                data = engine.store.get(rid, name, {})
                if drift == 'writer':
                    data['writer']['concurrent'] = True
                else:
                    data['concurrent'] = True
                with engine.store.connect() as db:
                    put_wire_db(db, rid, name, json.dumps(data))
                changed[name] = data
        return result
    monkeypatch.setattr(engine.authoring.candidates.artifacts, 'put', race)
    with pytest.raises(StateConflict):
        await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    data = engine.store.get(rid, engine.authoring.candidates._key(ref.id))
    key = data['generator_recheck']
    assert changed and engine.store.get(rid, key + '/precheck') is None
    assert data['status'] == 'AUTHOR_SEALED' and not data.get('execution_gate') and not data.get('acceptance')
    assert engine.store.get(rid, key + '/command')['phase'] == 'succeeded'
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
    if drift == 'source':
        assert (Path(ref.source) / 'package-lock.json').read_text() == 'preserve post-precheck user change'
    else:
        assert all(engine.store.get(rid, name) == value for name, value in changed.items())


async def test_published_success_precheck_reuses_receipt_without_command_or_recheck(tmp_path, monkeypatch):
    import asyncio

    from auto_agents_2 import candidate_generator_recheck as inspection
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path, monkeypatch, successful_recheck=True)
    command = engine.environments._command
    async def success(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', success)
    precheck = inspection.precheck_success
    def completed_then_interrupted(*args):
        precheck(*args)
        raise asyncio.CancelledError('Precheck receipt and candidate postimage committed')
    with monkeypatch.context() as patch:
        patch.setattr(inspection, 'precheck_success', completed_then_interrupted)
        with pytest.raises(asyncio.CancelledError):
            await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved)
    candidates = engine.authoring.candidates
    data = engine.store.get(rid, candidates._key(ref.id))
    key = data['generator_recheck']
    receipt = engine.store.get(rid, key + '/precheck')
    assert 'package-lock.json' in engine.artifacts.json(receipt['receipt'])['protected_paths']
    assert data['status'] == 'PRECHECKED' and not data.get('execution_gate') and not data.get('acceptance')
    def forbidden(*args, **kwargs):
        pytest.fail('Completed command and published precheck must only consume their receipts')
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    monkeypatch.setattr(candidates, 'precheck', forbidden)
    assert (await inspection.run_generator(engine, rid, plan.tasks[0], base, plan, saved))[0] == key
    assert engine.store.get(rid, key + '/precheck') == receipt
    assert engine.store.get(rid, candidates._key(ref.id)) == data
    from auto_agents_2.candidate_workspace import CandidateRef
    current = CandidateRef.model_validate(data['ref'])
    assert current.id == ref.id and current.source == ref.source and current.directory_identity == ref.directory_identity
    with pytest.raises(StateConflict):
        candidates.execution_binding(current, [])
    with pytest.raises(StateConflict):
        candidates.accept(current, {'output_protocol': 'workspace-files-v1', 'summary': 'No formal acceptance proof'})
    assert engine.store.get(rid, 'candidate-environment/' + ref.id)['status'] == 'started'
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
