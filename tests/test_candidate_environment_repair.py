"""Private repair input construction; no new writer or environment retry yet."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_environment_failure import fail, prepared

from auto_agents_2.candidate_environment_failure import require_failure
from auto_agents_2.candidate_environment_repair import prepare
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, file_digest, git


async def dispatched(tmp_path):
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
    boundary, saved, ref = await fail(case)
    await engine._wait_prerequisite(rid, boundary)
    await engine.recovery.resume(rid)
    return engine, rid, plan, base, ref, engine.store.get(rid, 'develop/task/T1')


async def test_failed_lock_private_input_preserves_author_source_and_shared_git(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path)
    candidates = engine.authoring.candidates
    original = candidates.record(ref)
    failure = require_failure(candidates, ref, original['failed_derivation']['key'])
    counts = engine.store.task_origin_state(rid)
    index = Path(git(engine.project, 'rev-parse', '--path-format=absolute', '--git-path', 'index'))
    before = {'index': file_digest(index), 'refs': git(engine.project, 'show-ref'),
              'head': git(engine.project, 'rev-parse', 'HEAD'), 'source': failure['source']}
    value = prepare(engine, rid, plan.tasks[0], base, plan, saved)
    assert value['kind'] == 'failed_generator_repair_input'
    assert value['restored_output_preimages'] == {'package-lock.json': None}
    assert value['retained_failed_outputs']['package-lock.json']['size'] == 0
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == b''
    with engine.store.connect() as db:
        rows = engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-repair-input/')
    assert len(rows) == 1 and rows[0][1]['phase'] == 'completed'
    controller = CandidateGit(engine.project, Path(ref.source), Path(rows[0][1]['control']))
    files = controller.entries(value['tree'])
    assert 'package-lock.json' not in files
    for name in ('calc.py', 'tests/test_calc.py', 'package.json'):
        assert controller.blob(files[name]['oid']) == (Path(ref.source) / name).read_bytes()
    def no_rebuild(*args, **kwargs):
        pytest.fail('Completed private input must not be rebuilt on repeat')
    monkeypatch.setattr(CandidateGit, 'build_tree', no_rebuild)
    assert prepare(engine, rid, plan.tasks[0], base, plan, saved) == value
    assert {'index': file_digest(index), 'refs': git(engine.project, 'show-ref'),
            'head': git(engine.project, 'rev-parse', 'HEAD'),
            'source': require_failure(candidates, ref, original['failed_derivation']['key'])['source']} == before
    assert candidates.record(ref) == original and engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1


@pytest.mark.parametrize('fault', ['source', 'permit', 'budget', 'unknown_process'])
async def test_failed_repair_input_drift_cannot_reserve_a_writer(tmp_path, fault):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path)
    if fault == 'source':
        (Path(ref.source) / 'package.json').write_text('{"name":"preserve-user-edit"}')
    elif fault == 'permit':
        permit = engine.store.get(rid, saved['recovery_permit'])
        engine.store.checkpoint(rid, saved['recovery_permit'], {**permit, 'task_scopes': {'T1': ['other.py']}})
    elif fault == 'budget':
        engine.store.checkpoint(rid, 'rounds/unrelated', {'round': 4})
    else:
        directory = engine.store.root / 'processes'
        directory.mkdir(exist_ok=True)
        (directory / 'unknown.json').write_text('{"status":"starting"}')
    counts = engine.store.task_origin_state(rid)
    permit = engine.store.get(rid, saved['recovery_permit'])
    with pytest.raises(StateConflict):
        prepare(engine, rid, plan.tasks[0], base, plan, saved)
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, saved['recovery_permit']) == permit
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-repair-input/')
    if fault == 'source':
        assert (Path(ref.source) / 'package.json').read_text() == '{"name":"preserve-user-edit"}'
    if fault == 'unknown_process':
        assert (directory / 'unknown.json').read_text() == '{"status":"starting"}'


async def test_private_input_interruption_is_retained_without_rebuild(tmp_path, monkeypatch):
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path)
    build = CandidateGit.build_tree
    calls = []
    def interrupted(*args, **kwargs):
        tree = build(*args, **kwargs)
        calls.append(tree)
        raise asyncio.CancelledError('Private tree built; completion not published')
    monkeypatch.setattr(CandidateGit, 'build_tree', interrupted)
    with pytest.raises(asyncio.CancelledError):
        prepare(engine, rid, plan.tasks[0], base, plan, saved)
    with engine.store.connect() as db:
        rows = engine.store.checkpoint_rows_db(db, rid, prefix='candidate-failed-repair-input/')
    assert len(rows) == 1 and rows[0][1]['phase'] == 'started'
    with pytest.raises(StateConflict, match='unknown or changed'):
        prepare(engine, rid, plan.tasks[0], base, plan, saved)
    assert len(calls) == 1 and engine.store.get(rid, rows[0][0]) == rows[0][1]
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1 and engine.agent.implementations == 1
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == b''


async def test_repair_candidate_consumes_full_entries_and_root_mode_before_writer(tmp_path, monkeypatch):
    from auto_agents_2.candidate_workspace import CandidateSpec, _shape
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
    boundary, old, ref = await fail(case)
    await engine._wait_prerequisite(rid, boundary)
    await engine.recovery.resume(rid)
    saved = engine.store.get(rid, 'develop/task/T1')
    value = prepare(engine, rid, plan.tasks[0], base, plan, saved)
    original = engine.authoring.candidates.record(ref)
    spec = CandidateSpec.model_validate({**original['spec'], 'purpose': 'task_repair', 'generation': 2,
        'permits': [saved['recovery_permit']]})
    child = engine.authoring.candidates.create(spec, base, initialization=value)
    seal = engine.authoring.candidates.verify_seal(child, child.seal)
    assert _shape(seal.entries) == _shape(value['entries']) and child.directory_mode == value['root_mode']
    assert not (Path(child.source) / 'package-lock.json').exists()
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == b''
    assert child.directory_identity != ref.directory_identity
    with pytest.raises(StateConflict, match='author reservation'):
        engine.authoring.candidates.begin_write(child, attempt='must-not-issue-a-writer')
    reserved = []
    def before_lease(candidate, *, attempt):
        # The standalone materialization above has no authoring journal. The
        # normal controller owns a separately created PREPARED input; neither
        # directory has been authored, so no authored source is copied here.
        data = engine.authoring.candidates.record(candidate)
        actual = engine.authoring.candidates.verify_seal(candidate, candidate.seal)
        assert data['initialization'] == value['receipt']
        assert _shape(actual.entries) == _shape(value['entries'])
        assert candidate.directory_mode == value['root_mode']
        reserved.append(candidate)
        raise asyncio.CancelledError('Controller reserved the real next round; writer not started')
    monkeypatch.setattr(engine.authoring.candidates, 'begin_write', before_lease)
    with pytest.raises(asyncio.CancelledError):
        await engine._task(rid, plan.tasks[0], base, plan, context)
    assert engine.authoring.candidates.record(child)['status'] == 'PREPARED'
    assert not engine.authoring.candidates.record(child).get('writer')
    assert len(reserved) == 1
    assert engine.authoring.candidates.record(reserved[0])['status'] == 'PREPARED'
    assert not engine.authoring.candidates.record(reserved[0]).get('writer')
    assert engine.store.get(rid, 'rounds/T1')['round'] == 2 and engine.agent.implementations == 1
    assert engine.authoring.candidates.record(ref) == original


def test_directory_materializer_preserves_nested_empty_dirs_and_modes(tmp_path):
    import stat

    from auto_agents_2.candidate_workspace import directory_identity, materialize_directory_metadata
    source = tmp_path / 'owned-new-input'
    source.mkdir()
    contract = [*directory_identity(source), stat.S_IMODE(source.stat().st_mode)]
    entries = {'empty': {'kind': 'directory', 'mode': 0o750},
               'empty/nested': {'kind': 'directory', 'mode': 0o700}}
    materialize_directory_metadata(source, entries, contract, 0o750)
    assert contract == [*directory_identity(source), 0o750]
    for name, entry in entries.items():
        assert (source / name).is_dir() and stat.S_IMODE((source / name).stat().st_mode) == entry['mode']
    assert not list((source / 'empty/nested').iterdir())


async def test_independent_author_empty_directory_stops_before_generator(tmp_path, monkeypatch):
    from auto_agents_2.recovery import RecoveryNeeded
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
    respond = engine.agent._respond
    async def empty(stage, ctx, schema, work, run, operation, fresh=False):
        result = await respond(stage, ctx, schema, work, run, operation, fresh)
        if stage == 'implement':
            (work / 'tests/empty/nested').mkdir(parents=True)
        return result
    async def no_generator(*args, **kwargs):
        pytest.fail('Unrepresentable author source cannot execute a generator')
    monkeypatch.setattr(engine.agent, '_respond', empty)
    monkeypatch.setattr(engine.environments, 'generate_candidate_lock', no_generator)
    with pytest.raises(RecoveryNeeded) as observed:
        await engine._task(rid, plan.tasks[0], base, plan, context)
    assert observed.value.failure.kind == 'proposal'
    saved = engine.store.get(rid, 'develop/task/T1')
    assert 'empty directory' in saved['candidate_error']
    assert (Path(saved['workspace']) / 'tests/empty/nested').is_dir()
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('damage', ['root_replaced', 'directory_link'])
def test_directory_materialization_refuses_unowned_paths(tmp_path, damage):
    import stat

    from auto_agents_2.candidate_workspace import directory_identity, materialize_directory_metadata
    source = tmp_path / 'owned'
    source.mkdir()
    contract = [*directory_identity(source), stat.S_IMODE(source.stat().st_mode)]
    original = list(contract)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'user.txt').write_text('preserve me')
    if damage == 'root_replaced':
        source.rename(tmp_path / 'retained-original')
        source.mkdir()
        (source / 'user.txt').write_text('new root belongs to user')
    else:
        (source / 'empty').symlink_to(outside, target_is_directory=True)
    with pytest.raises((StateConflict, OSError)):
        materialize_directory_metadata(source, {'empty': {'kind': 'directory', 'mode': 0o755},
            'empty/nested': {'kind': 'directory', 'mode': 0o755}}, contract, 0o750)
    assert contract == original and (outside / 'user.txt').read_text() == 'preserve me'
    assert not (outside / 'nested').exists()
    if damage == 'root_replaced':
        assert (source / 'user.txt').read_text() == 'new root belongs to user'
        assert not (source / 'empty').exists()
    else:
        assert (source / 'empty').is_symlink()


@pytest.mark.parametrize('field', ['revision', 'generated_paths'])
async def test_repair_input_rejects_changed_revision_or_generator_scope(tmp_path, field):
    from auto_agents_2.candidate_workspace import CandidateSpec
    engine, rid, plan, base, ref, saved = await dispatched(tmp_path)
    value = prepare(engine, rid, plan.tasks[0], base, plan, saved)
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    spec = CandidateSpec.model_validate({**data['spec'], 'purpose': 'task_repair', 'generation': 2,
        'permits': [saved['recovery_permit']]})
    spec = spec.model_copy(update={field: '999' if field == 'revision' else [*spec.generated_paths, 'unapproved-output.txt']})
    with engine.store.connect() as db:
        keys = engine.store.checkpoint_keys_db(db, rid, prefix='workspace-candidate/')
    counts = engine.store.task_origin_state(rid)
    with pytest.raises(StateConflict):
        candidates.create(spec, base, initialization=value)
    with engine.store.connect() as db:
        assert engine.store.checkpoint_keys_db(db, rid, prefix='workspace-candidate/') == keys
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1
    assert candidates.record(ref) == data
