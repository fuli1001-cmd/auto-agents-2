"""Historical descendant obligations cannot become new write authority."""
import asyncio
from copy import deepcopy

import pytest
from test_recovery_contracts import (
    test_repair_t3_preserves_t1_t2_and_rechecks_t4_without_implementation as scenario,
)

from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.legacy_successor_inspection import reserve
from auto_agents_2.workspace import git


async def retained_case(tmp_path, monkeypatch):
    call = WorkflowEngine._task
    seen = {}
    async def retain(engine, rid, task, base, plan, context):
        if task.id == 'T4':
            saved = engine.store.get(rid, 'develop/task/T4')
            key, record = reserve(engine, rid, task, base, plan, saved)
            seen.update(engine=engine, rid=rid, task=task, base=base, plan=plan, saved=saved, key=key, record=record)
            raise asyncio.CancelledError('Readonly historical input reserved before any reconstruction or execution')
        return await call(engine, rid, task, base, plan, context)
    with monkeypatch.context() as patch:
        patch.setattr(WorkflowEngine, '_task', retain)
        with pytest.raises(asyncio.CancelledError):
            await scenario(tmp_path, 'T3')
    assert seen
    return seen


async def test_historical_successor_input_binds_real_dispatch_and_accepted_predecessor(tmp_path, monkeypatch):
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    record = case['record']
    value = record['input']
    assert value['permit']['task_scopes'] == {'T3': ['part3.py', 'tests/test_3.py']}
    assert value['permit']['outcome']['expected_tasks'] == ['T3', 'T4']
    assert value['completed']['previous_tasks']['develop/task/T4'] == case['saved']['previous_evidence']
    assert value['predecessor']['review']['approved'] and value['predecessor_candidate']['acceptance']
    with engine.store.connect() as db:
        wire = engine.store.checkpoint_wire_bytes_db(db, rid, 'develop/task/T4')
    assert engine.artifacts.bytes(record['original_wire']) == wire
    counts = engine.store.task_origin_state(rid)
    head, refs = git(engine.project, 'rev-parse', 'HEAD'), git(engine.project, 'show-ref')
    assert reserve(engine, rid, case['task'], case['base'], case['plan'], case['saved']) == (case['key'], record)
    assert engine.store.get(rid, 'develop/task/T4') == case['saved']
    assert engine.store.task_origin_state(rid) == counts and counts['budgets']['T4']['round'] == 1
    assert engine.agent.implementations == ['T3']
    assert git(engine.project, 'rev-parse', 'HEAD') == head and git(engine.project, 'show-ref') == refs
    assert not list((engine.store.root / 'worktrees' / rid).glob('T4-*'))


@pytest.mark.parametrize('drift', ['source', 'permit', 'completed', 'state', 'budget', 'new_head',
    'consumer', 'predecessor_state', 'predecessor_review', 'assume_unchanged', 'skip_worktree', 'mode', 'empty_directory'])
async def test_historical_successor_reservation_cannot_refresh_changed_inputs(tmp_path, monkeypatch, drift):
    from pathlib import Path
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    value = case['record']['input']
    integration = Path(value['integration'])
    before = engine.store.task_origin_state(rid)
    base = case['base']
    changed = {}
    if drift == 'source':
        (integration / 'operator-note.txt').write_text('preserve user modification')
    elif drift in {'assume_unchanged', 'skip_worktree'}:
        flag = '--assume-unchanged' if drift == 'assume_unchanged' else '--skip-worktree'
        git(integration, 'update-index', flag, 'part4.py')
        (integration / 'part4.py').write_text('preserve hidden user bytes\n')
        assert git(integration, 'status', '--porcelain') == ''
    elif drift == 'mode':
        (integration / 'part4.py').chmod(0o640)
        assert git(integration, 'status', '--porcelain') == ''
    elif drift == 'empty_directory':
        (integration / 'user-empty/nested').mkdir(parents=True)
        assert git(integration, 'status', '--porcelain') == ''
    elif drift == 'new_head':
        git(integration, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--allow-empty', '-m', 'fixture unknown empty commit')
        base = git(integration, 'rev-parse', 'HEAD')
    else:
        key = {'permit': value['permit_key'], 'completed': value['completed_key'],
               'state': 'task_state/T4', 'budget': 'rounds/T4', 'consumer': 'develop/task/T4',
               'predecessor_state': value['predecessor_state_key'], 'predecessor_review': value['predecessor_review_key']}[drift]
        current = deepcopy(engine.store.get(rid, key))
        if drift == 'permit':
            current['outcome']['tasks']['T4'] = {'status': 'unexpected completed observation'}
        elif drift == 'completed':
            current['previous_tasks']['develop/task/T4'] = {'commit': value['predecessor']['commit']}
        elif drift == 'state':
            current['implementation'] = 'needs_repair'
        elif drift == 'predecessor_state':
            current['evidence'] = 'stale'
        elif drift == 'predecessor_review':
            current['operation'] = 'another-operation'
        elif drift == 'consumer':
            current['concurrent'] = True
        else:
            current['stalled'] = 9
        engine.store.checkpoint(rid, key, current)
        changed[key] = current
    with pytest.raises(StateConflict):
        reserve(engine, rid, case['task'], base, case['plan'], case['saved'])
    assert engine.store.get(rid, case['key']) == case['record']
    assert engine.store.get(rid, 'develop/task/T4') == changed.get('develop/task/T4', case['saved'])
    assert all(engine.store.get(rid, key) == value for key, value in changed.items())
    if drift == 'source':
        assert (integration / 'operator-note.txt').read_text() == 'preserve user modification'
    if drift in {'assume_unchanged', 'skip_worktree'}:
        assert (integration / 'part4.py').read_text() == 'preserve hidden user bytes\n'
    if drift == 'mode':
        assert (integration / 'part4.py').stat().st_mode & 0o777 == 0o640
    if drift == 'empty_directory':
        assert (integration / 'user-empty/nested').is_dir()
    if drift != 'budget':
        assert engine.store.task_origin_state(rid) == before
    assert engine.agent.implementations == ['T3']


@pytest.mark.parametrize('damage', ['consumer', 'raw_wire'])
async def test_reserved_reentry_compares_consumer_and_raw_wire_inside_transaction(tmp_path, monkeypatch, damage):
    import json

    from auto_agents_2 import legacy_successor_inspection
    from auto_agents_2.state_codec import update_wire_db
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    inputs = legacy_successor_inspection.inputs
    changed = []
    def race(*args):
        value = inputs(*args)
        if not changed:
            body = deepcopy(case['saved'])
            if damage == 'consumer':
                body['concurrent_after_read'] = True
            wire = json.dumps(body, indent=2)
            with engine.store.connect() as db:
                update_wire_db(db, rid, 'develop/task/T4', wire)
            changed.append(wire.encode())
        return value
    monkeypatch.setattr(legacy_successor_inspection, 'inputs', race)
    with pytest.raises(StateConflict, match='before reservation'):
        reserve(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
    with engine.store.connect() as db:
        assert engine.store.checkpoint_wire_bytes_db(db, rid, 'develop/task/T4') == changed[0]
    assert engine.store.get(rid, case['key']) == case['record']
    assert engine.store.get(rid, 'rounds/T4')['round'] == 1 and engine.agent.implementations == ['T3']


@pytest.mark.parametrize('boundary', [None, 'completed_files', 'partial_files'])
async def test_historical_source_materialization_preserves_scope_and_unknown_outcomes(tmp_path, monkeypatch, boundary):
    from pathlib import Path

    from auto_agents_2 import legacy_successor_inspection as inspection
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    counts = engine.store.task_origin_state(rid)
    permit = engine.store.get(rid, case['record']['input']['permit_key'])
    refs, head = git(engine.project, 'show-ref'), git(engine.project, 'rev-parse', 'HEAD')
    source_key = case['key'] + '/source'
    with monkeypatch.context() as patch:
        if boundary == 'completed_files':
            verify = inspection.verify_materialization
            def stop(*args):
                verify(*args)
                raise asyncio.CancelledError('Complete source before its completion receipt')
            patch.setattr(inspection, 'verify_materialization', stop)
        elif boundary == 'partial_files':
            publish = inspection._publish_blob
            def stop(*args):
                publish(*args)
                raise asyncio.CancelledError('Only one owned file published; do not repeat copying')
            patch.setattr(inspection, '_publish_blob', stop)
        if boundary:
            with pytest.raises(asyncio.CancelledError):
                inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
        else:
            inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
    def no_copy(*args, **kwargs):
        pytest.fail('Reentry must reconcile completed source, never replay copying')
    monkeypatch.setattr(inspection, '_publish_blob', no_copy)
    if boundary == 'partial_files':
        original = engine.store.get(rid, source_key)
        with pytest.raises(StateConflict):
            inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
        assert engine.store.get(rid, source_key) == original
    else:
        key, ready = inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
        assert key == case['key'] and ready['phase'] == 'ready'
        work = Path(ready['workspace'])
        assert (work / 'part3.py').read_text() == 'value = 3\n'
        assert (work / 'part4.py').read_text() == 'value = 4\n'
        assert ready['source_hash'] == case['record']['input']['source_hash']
    assert engine.store.get(rid, 'develop/task/T4') == case['saved']
    assert engine.store.task_origin_state(rid) == counts
    assert engine.store.get(rid, case['record']['input']['permit_key']) == permit
    assert engine.agent.implementations == ['T3']
    assert git(engine.project, 'show-ref') == refs and git(engine.project, 'rev-parse', 'HEAD') == head


@pytest.mark.parametrize('damage', ['integration_substitute', 'replacement_root', 'raw_wire'])
async def test_materialization_reentry_keeps_original_owner_wire_and_isolated_root(tmp_path, monkeypatch, damage):
    import json
    import shutil
    import stat
    from pathlib import Path

    from auto_agents_2 import legacy_successor_inspection as inspection
    from auto_agents_2.candidate_workspace import directory_identity
    from auto_agents_2.safe_files import read_regular
    from auto_agents_2.state_codec import update_wire_db
    from auto_agents_2.util import digest
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    key, ready = inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
    root_record = engine.store.get(rid, key + '/root')
    work = Path(ready['workspace'])
    source = dict(ready)
    if damage == 'integration_substitute':
        frozen = case['record']['input']
        source.update(workspace=frozen['integration'], root=frozen['root'], git_marker=frozen['git_marker'])
    elif damage == 'replacement_root':
        retained = work.with_name(work.name + '-retained-user-directory')
        work.rename(retained)
        shutil.copytree(retained, work)
        info = (work / '.git').stat()
        source.update(root=[*directory_identity(work), stat.S_IMODE(work.stat().st_mode)], git_marker={
            'identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
            'hash': digest(read_regular(work / '.git', 4096))})
        with pytest.raises(StateConflict, match='immutable'):
            engine.store.checkpoint(rid, key + '/root', {**root_record, 'root': source['root']})
    else:
        with engine.store.connect() as db:
            update_wire_db(db, rid, 'develop/task/T4', json.dumps(case['saved'], indent=2))
    engine.store.checkpoint(rid, key + '/source', source)
    def forbidden(*args, **kwargs):
        pytest.fail('Changed owner or source must not trigger re-materialization')
    monkeypatch.setattr(inspection, '_publish_blob', forbidden)
    with pytest.raises(StateConflict):
        inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
    assert engine.store.get(rid, key + '/source') == source
    assert engine.store.get(rid, key + '/root') == root_record
    assert engine.store.get(rid, key) == case['record']
    assert (work / 'part4.py').read_text() == 'value = 4\n'
    assert engine.agent.implementations == ['T3'] and engine.store.get(rid, 'rounds/T4')['round'] == 1


async def test_changed_reservation_blocks_creating_before_any_directory_is_written(tmp_path, monkeypatch):
    from auto_agents_2 import legacy_successor_inspection as inspection
    case = await retained_case(tmp_path, monkeypatch)
    engine, rid = case['engine'], case['rid']
    reserve_input = inspection.reserve
    changed = []
    def race(*args, **kwargs):
        key, record = reserve_input(*args, **kwargs)
        replacement = {**record, 'concurrent_owner': True}
        engine.store.checkpoint(rid, key, replacement)
        changed.append(replacement)
        return key, record
    monkeypatch.setattr(inspection, 'reserve', race)
    with pytest.raises(StateConflict):
        inspection.materialize(engine, rid, case['task'], case['base'], case['plan'], case['saved'])
    assert changed and engine.store.get(rid, case['key']) == changed[0]
    assert engine.store.get(rid, case['key'] + '/source') is None
    assert not inspection.source_path(engine, rid, case['record']['input']).exists()
    assert engine.store.get(rid, 'develop/task/T4') == case['saved']
    assert engine.agent.implementations == ['T3'] and engine.store.get(rid, 'rounds/T4')['round'] == 1
