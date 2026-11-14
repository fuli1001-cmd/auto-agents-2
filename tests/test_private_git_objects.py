"""Real combined Git writes keep shared objects outside the index write domain."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate, sealed  # noqa: F401

from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, WorkspaceManager, git


@pytest.mark.parametrize('fault', ['leaf_object', 'unknown_launch', 'observed'])
def test_private_merge_quarantine_preserves_objects_and_does_not_replay_unknown(candidate, monkeypatch, fault):  # noqa: F811
    import asyncio
    import json

    from auto_agents_2 import workspace
    from auto_agents_2.private_git_objects import ObjectQuarantine
    service, ref, project = candidate
    ref = sealed(service, ref, lambda source: (source / 'app.py').write_text('value = 10\n'))
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, ref)
    (project / 'app.py').write_text('value = 20\n')
    git(project, 'add', 'app.py')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'incoming')
    incoming = git(project, 'rev-parse', 'HEAD')
    object_id = git(project, 'rev-parse', 'HEAD:app.py')
    object_path = project / '.git/objects' / object_id[:2] / object_id[2:]
    object_before = object_path.read_bytes()
    index_before = (project / '.git/index').read_bytes()
    native_run = CandidateGit.run
    spawned = workspace.subprocess.run
    finish = ObjectQuarantine.finish
    captured = {}
    def observed_run(controller, *args, **kwargs):
        if 'merge-recursive' in args:
            captured.update(controller=controller, args=args, kwargs=kwargs)
        return native_run(controller, *args, **kwargs)
    def boundary(argv, **kwargs):
        if Path(argv[0]).name == 'bwrap' and 'merge-recursive' in argv:
            captured['calls'] = captured.get('calls', 0) + 1
            assert kwargs['env']['GIT_OBJECT_DIRECTORY'] == '/tmp/aa2-quarantined-objects'
            destination = str(project / '.git/objects')
            positions = [i for i, value in enumerate(argv) if value == destination]
            assert argv[positions[-1] - 2] == '--ro-bind'
            if fault == 'unknown_launch':
                raise asyncio.CancelledError('Interrupted after reservation, before known native result')
            if fault == 'leaf_object':
                index = captured['controller'].index
                index.rename(index.with_name('retained-index'))
                index.symlink_to(object_path)
        return spawned(argv, **kwargs)
    def interrupted(quarantine):
        if fault == 'observed' and quarantine.record['phase'] == 'observed':
            raise asyncio.CancelledError('Completed native result before object promotion')
        return finish(quarantine)
    with monkeypatch.context() as patch:
        patch.setattr(CandidateGit, 'run', observed_run)
        patch.setattr(workspace.subprocess, 'run', boundary)
        patch.setattr(ObjectQuarantine, 'finish', interrupted)
        with pytest.raises(StateConflict if fault == 'leaf_object' else asyncio.CancelledError):
            manager.merge_candidate_trees(service, ref, snapshot, incoming)
    assert captured['calls'] == 1
    controller = captured['controller']
    records = list(controller.control.glob('objects-operation-*/record.json'))
    assert len(records) == 1
    record = json.loads(records[0].read_text())
    assert record['phase'] == {'leaf_object': 'returned', 'unknown_launch': 'launched', 'observed': 'observed'}[fault]
    def no_native(argv, **kwargs):
        if Path(argv[0]).name == 'bwrap' and 'merge-recursive' in argv:
            pytest.fail('Known/unknown retained merge must not execute the command again')
        return spawned(argv, **kwargs)
    monkeypatch.setattr(workspace.subprocess, 'run', no_native)
    if fault == 'observed':
        status, _ = controller.run(*captured['args'], **captured['kwargs'])
        assert status == 1  # The real conflict index, not a fabricated success.
        assert json.loads(records[0].read_text())['phase'] == 'completed'
    else:
        with pytest.raises(StateConflict):
            controller.run(*captured['args'], **captured['kwargs'])
    assert object_path.read_bytes() == object_before and not object_path.with_name(object_path.name + '.lock').exists()
    assert (project / '.git/index').read_bytes() == index_before
    assert git(project, 'rev-parse', 'HEAD') == incoming
    assert (Path(ref.source) / 'app.py').read_text() == 'value = 10\n'


@pytest.mark.parametrize('fault', ['stage_swap', 'missing_object', 'added_object', 'source_during_import', 'record_during_import'])
def test_quarantine_exact_stage_manifest_and_final_cas(candidate, monkeypatch, fault):  # noqa: F811
    import json
    import zlib

    from auto_agents_2 import workspace
    from auto_agents_2.candidate_workspace import CandidateSpec
    from auto_agents_2.private_git_objects import ObjectQuarantine
    from auto_agents_2.util import digest
    service, ref, project = candidate
    (project / 'combine.txt').write_text('a=1\nb=1\nc=1\n')
    git(project, 'add', 'combine.txt')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'merge fixture base')
    spec = CandidateSpec.model_validate(service.record(ref)['spec']).model_copy(update={'operation': 'quarantine-boundary'})
    ref = service.create(spec, git(project, 'rev-parse', 'HEAD'))
    ref = sealed(service, ref, lambda source: (source / 'combine.txt').write_text('a=2\nb=1\nc=1\n'))
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, ref)
    (project / 'combine.txt').write_text('a=1\nb=1\nc=2\n')
    git(project, 'add', 'combine.txt')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'incoming')
    incoming = git(project, 'rev-parse', 'HEAD')
    observed = ObjectQuarantine.observed
    finish = ObjectQuarantine.finish
    run = CandidateGit.run
    spawned = workspace.subprocess.run
    captured = {}
    def swap_stage(quarantine, result):
        captured['path'] = quarantine.path
        old = quarantine.path.with_name(quarantine.path.name + '-retained')
        quarantine.path.rename(old)
        quarantine.path.mkdir()
        (quarantine.path / 'objects').mkdir()
        (quarantine.path / 'record.json').write_text('USER_RECORD_POSTIMAGE')
        (quarantine.path / 'stdout').write_text('USER_STDOUT_POSTIMAGE')
        (quarantine.path / 'stderr').write_text('USER_STDERR_POSTIMAGE')
        captured['retained'] = old
        return observed(quarantine, result)
    def changed_objects(quarantine):
        captured.update(path=quarantine.path, controller=quarantine.controller)
        if fault in {'missing_object', 'added_object'} and not captured.get('changed'):
            objects = quarantine.path / 'objects'
            if fault == 'missing_object':
                # The real disjoint three-way merge produced the combined blob.
                victim = next(path for path in objects.rglob('*') if path.is_file())
                victim.unlink()
                captured['victim'] = victim
            else:
                body = b'not produced by this completed command\n'
                raw = b'blob ' + str(len(body)).encode() + b'\0' + body
                import hashlib
                oid = hashlib.sha1(raw).hexdigest()
                path = objects / oid[:2] / oid[2:]
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(zlib.compress(raw))
                captured['added'] = path
            captured['changed'] = True
        return finish(quarantine)
    def during_import(controller, *args, **kwargs):
        result = run(controller, *args, **kwargs)
        if captured.get('path') and args and args[0] == 'hash-object' and '-w' in args and not captured.get('changed'):
            if fault == 'source_during_import':
                (controller.source / 'user.txt').write_text('preserve concurrent source\n')
                captured['changed'] = True
            elif fault == 'record_during_import':
                path = captured['path'] / 'record.json'
                row = json.loads(path.read_text())
                row['concurrent'] = True
                path.write_text(json.dumps(row))
                captured.update(changed=True, newer=row)
        return result
    native_calls = []
    def counted(argv, **kwargs):
        if Path(argv[0]).name == 'bwrap' and 'merge-recursive' in argv:
            native_calls.append(argv)
        return spawned(argv, **kwargs)
    monkeypatch.setattr(workspace.subprocess, 'run', counted)
    monkeypatch.setattr(CandidateGit, 'run', during_import)
    monkeypatch.setattr(ObjectQuarantine, 'observed', swap_stage if fault == 'stage_swap' else observed)
    monkeypatch.setattr(ObjectQuarantine, 'finish', changed_objects)
    with pytest.raises(StateConflict):
        manager.merge_candidate_trees(service, ref, snapshot, incoming)
    assert len(native_calls) == 1
    if fault == 'stage_swap':
        assert (captured['path'] / 'record.json').read_text() == 'USER_RECORD_POSTIMAGE'
        assert (captured['path'] / 'stdout').read_text() == 'USER_STDOUT_POSTIMAGE'
        assert (captured['path'] / 'stderr').read_text() == 'USER_STDERR_POSTIMAGE'
        assert list(captured['retained'].glob('native-stdout_*'))
    else:
        row = json.loads((captured['path'] / 'record.json').read_text())
        assert row['phase'] == 'observed'
        if fault == 'record_during_import':
            assert row == captured['newer']
        if fault == 'source_during_import':
            assert (captured['controller'].source / 'user.txt').read_text() == 'preserve concurrent source\n'
        if fault == 'missing_object':
            assert not captured['victim'].exists()
        if fault == 'added_object':
            assert captured['added'].exists() and digest(captured['added'].read_bytes())
    assert git(project, 'rev-parse', 'HEAD') == incoming
    assert (Path(ref.source) / 'combine.txt').read_text() == 'a=2\nb=1\nc=1\n'
