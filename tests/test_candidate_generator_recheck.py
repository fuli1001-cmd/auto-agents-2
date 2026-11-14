"""A readonly generator inspection retains the original failed directory and count."""
from pathlib import Path

import pytest
from test_candidate_environment_failure import fail, prepared

from auto_agents_2.candidate_generator_recheck import reserve
from auto_agents_2.faults import StateConflict


async def dispatched(tmp_path, monkeypatch):
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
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
