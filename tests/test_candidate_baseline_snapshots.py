"""Private recovery trees preserve unfinished source and never certify acceptance."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, WorkspaceManager, git

candidate = candidate_fixture


@pytest.mark.parametrize('boundary', ['normal', 'after_git'])
def test_unaccepted_recovery_snapshot_preserves_raw_tree_and_reconciles_commit(candidate, monkeypatch, boundary):
    service, ref, project = candidate
    def edit(source):
        (source / 'ignored.bin').write_bytes(b'\x00\xffactual-source')
        (source / 'app.py').write_text('value = 2\n')
        (source / 'app.py').chmod(0o755)
    ref = sealed(service, ref, edit)
    state = service.record(ref)
    original_index = (project / '.git/index').read_bytes()
    manager = WorkspaceManager(project)
    checkpoint = service.store.checkpoint
    def interrupted(run, key, value):
        if key.startswith('candidate-recovery-snapshot/') and value.get('phase') == 'completed':
            raise RuntimeError('controlled consumer interruption after Git')
        return checkpoint(run, key, value)
    if boundary == 'after_git':
        monkeypatch.setattr(service.store, 'checkpoint', interrupted)
        with pytest.raises(RuntimeError, match='consumer interruption'):
            manager.snapshot_candidate(service, ref)
        key = 'candidate-recovery-snapshot/' + ref.id + '/' + ref.seal['hash']
        prepared = service.store.get(ref.run, key)
        assert prepared['phase'] == 'prepared'
        before = git(project, 'rev-parse', prepared['intent']['ref'])
        monkeypatch.setattr(service.store, 'checkpoint', checkpoint)
    snapshot = manager.snapshot_candidate(service, ref)
    assert snapshot == manager.snapshot_candidate(service, ref)
    if boundary == 'after_git':
        assert snapshot['commit'] == before
    assert snapshot['kind'] == 'unaccepted_recovery' and service.record(ref) == state
    assert not state.get('acceptance') and not state.get('commit')
    assert (project / '.git/index').read_bytes() == original_index
    controller = CandidateGit(project, Path(ref.source), service.store.root / 'candidate-control' / ref.run / ref.id)
    entries = controller.entries(snapshot['commit'])
    assert entries['app.py']['mode'] == '100755'
    assert controller.blob(entries['ignored.bin']['oid']) == b'\x00\xffactual-source'
    assert git(project, 'rev-parse', 'HEAD') == state['baseline']['commit']
    with pytest.raises(StateConflict):
        manager.handoff_candidate(service, ref, project)


@pytest.mark.parametrize('state', ['writer', 'drift'])
def test_recovery_snapshot_cannot_adopt_live_writer_or_changed_source(candidate, state):
    service, ref, project = candidate
    if state == 'writer':
        service.begin_write(ref, attempt='still-running')
    else:
        ref = sealed(service, ref, lambda source: (source / 'app.py').write_text('value = 2\n'))
        Path(ref.source, 'app.py').write_text('preserve_operator_edit = True\n')
    with pytest.raises(StateConflict):
        WorkspaceManager(project).snapshot_candidate(service, ref)
    assert not service.record(ref).get('acceptance')
    assert not service.store.get(ref.run, 'candidate-recovery-snapshot/' + ref.id + '/' + ref.seal['hash'])


@pytest.mark.parametrize('conflict', [False, True])
def test_private_baseline_merge_keeps_shared_git_and_retained_source_unchanged(candidate, conflict):
    service, ref, project = candidate
    def edit(source):
        (source / 'notes.bin').write_bytes(b'\x00retained\xff')
        if conflict:
            (source / 'app.py').write_text('value = 10\n')
    ref = sealed(service, ref, edit)
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, ref)
    (project / 'app.py').write_text('value = 20\n')
    git(project, 'add', 'app.py')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
        'commit', '-qm', 'fixture accepted dependency')
    incoming = git(project, 'rev-parse', 'HEAD')
    index = (project / '.git/index').read_bytes()
    refs = git(project, 'show-ref')
    state = service.record(ref)
    source_bytes = {p.relative_to(ref.source).as_posix(): p.read_bytes()
                    for p in Path(ref.source).rglob('*') if p.is_file()}
    service.store.checkpoint(ref.run, 'rounds/fixture', {'round': 7, 'stalled': 2})
    merged = manager.merge_candidate_trees(service, ref, snapshot, incoming)
    assert merged['kind'] == 'unaccepted_baseline_merge'
    assert bool(merged['conflicts']) is conflict
    assert (project / '.git/index').read_bytes() == index
    assert git(project, 'rev-parse', 'HEAD') == incoming and git(project, 'show-ref') == refs
    assert service.record(ref) == state and not state.get('acceptance')
    assert {p.relative_to(ref.source).as_posix(): p.read_bytes()
            for p in Path(ref.source).rglob('*') if p.is_file()} == source_bytes
    assert service.store.get(ref.run, 'rounds/fixture') == {'round': 7, 'stalled': 2}
    private = Path(merged['workspace'])
    assert not (private / '.env').exists()  # Inherited nonpublic Git entries were never checked out.
    assert merged['inherited']['.env'] == state['baseline']['inherited']['.env']
    assert (private / 'notes.bin').read_bytes() == b'\x00retained\xff'
    if conflict:
        assert merged['tree'] is None and {row['stage'] for row in merged['conflicts']} == {1, 2, 3}
        assert {row['path'] for row in merged['conflicts']} == {'app.py'}
        assert '<<<<<<<' in (private / 'app.py').read_text()
        controller = CandidateGit(project, private, private.parent)
        assert controller.run('ls-files', '-u', '-z')  # Building conflict material did not erase the unmerged index.
        assert merged['conflict_tree'] and all(service.artifacts.bytes(row['object']) for row in merged['conflicts'])
    else:
        assert (private / 'app.py').read_text() == 'value = 20\n'
        controller = CandidateGit(project, private, private.parent)
        entries = controller.entries(merged['tree'])
        assert '.env' not in entries and controller.blob(entries['notes.bin']['oid']) == b'\x00retained\xff'


@pytest.mark.parametrize('driver', ['merge', 'filter', 'default'])
def test_private_merge_refuses_external_programs_without_executing_them(candidate, driver):
    service, ref, project = candidate
    ref = sealed(service, ref, lambda source: (source / 'app.py').write_text('value = 2\n'))
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, ref)
    sentinel = project / 'must-not-execute'
    if driver == 'merge':
        git(project, 'config', 'merge.fixture.driver', 'touch ' + str(sentinel))
    elif driver == 'filter':
        git(project, 'config', 'filter.fixture.smudge', 'touch ' + str(sentinel))
    else:
        git(project, 'config', 'merge.default', 'unsupported-fixture')
    index, refs = (project / '.git/index').read_bytes(), git(project, 'show-ref')
    incoming = git(project, 'rev-parse', 'HEAD')
    with pytest.raises(StateConflict, match='merge.*driver'):
        manager.merge_candidate_trees(service, ref, snapshot, incoming)
    assert not sentinel.exists()
    assert (project / '.git/index').read_bytes() == index and git(project, 'show-ref') == refs
    assert Path(ref.source, 'app.py').read_text() == 'value = 2\n'


@pytest.mark.parametrize('damage', [None, 'receipt', 'parent'])
def test_owned_merge_initializes_new_candidate_without_relabeling_dependency_changes(candidate, damage):
    service, parent, project = candidate
    parent = sealed(service, parent, lambda source: (source / 'notes.bin').write_bytes(b'\x00retained\xff'))
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, parent)
    (project / 'app.py').write_text('value = 20\n')
    git(project, 'add', 'app.py')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'accepted dependency')
    incoming = git(project, 'rev-parse', 'HEAD')
    merged = manager.merge_candidate_trees(service, parent, snapshot, incoming)
    spec = CandidateSpec(run=parent.run, operation='fixture-repair', stage='implement', purpose='task_repair',
                         generation=2, allowed_paths=['notes.bin'])
    if damage == 'receipt':
        merged = {**merged, 'tree': snapshot['intent']['tree']}
    elif damage == 'parent':
        Path(parent.source, 'app.py').write_text('preserve concurrent change\n')
    if damage:
        with pytest.raises(StateConflict):
            service.create(spec, incoming, parent=parent, initialization=merged)
        assert not service.record(parent).get('acceptance')
        return
    child = service.create(spec, incoming, parent=parent, initialization=merged)
    assert child.source != parent.source
    assert Path(child.source, 'app.py').read_text() == 'value = 20\n'
    assert Path(parent.source, 'app.py').read_text() == 'value = 1\n'
    assert Path(child.source, 'notes.bin').read_bytes() == b'\x00retained\xff'
    assert not Path(child.source, '.env').exists()
    # The accepted dependency is baseline, while the retained task delta remains
    # visible to scope and protection checks even before another writer edits it.
    data = service.record(child)
    assert data['baseline']['commit'] == incoming and data['parent'] == parent.model_dump()
    child = sealed(service, child, lambda source: (source / 'notes.bin').write_bytes(b'\x00repaired\xff'))
    service.precheck(child)
    seal = service.artifacts.json(child.seal)
    assert {row['path'] for row in seal['delta']} == {'notes.bin'}
    assert {row['path'] for row in seal['author_delta']} == {'notes.bin'}
    assert not service.record(child).get('acceptance') and not service.record(parent).get('acceptance')


@pytest.mark.parametrize('fault', [None, 'after_git', 'missing', 'substituted', 'uninitialized'])
def test_controller_initialized_source_can_be_preserved_for_another_baseline(candidate, monkeypatch, fault):
    service, parent, project = candidate
    parent = sealed(service, parent, lambda source: (source / 'notes.bin').write_bytes(b'\x00retained\xff'))
    manager = WorkspaceManager(project)
    snapshot = manager.snapshot_candidate(service, parent)
    (project / 'app.py').write_text('value = 20\n')
    git(project, 'add', 'app.py')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'first dependency')
    incoming = git(project, 'rev-parse', 'HEAD')
    merged = manager.merge_candidate_trees(service, parent, snapshot, incoming)
    spec = CandidateSpec(run=parent.run, operation='fixture-recheck', stage='implement', purpose='implementation',
                         generation=1, allowed_paths=['notes.bin'])
    child = service.create(spec, incoming, parent=parent, initialization=merged)
    if fault != 'uninitialized':
        service.initialize_recheck(child)
    data = service.record(child)
    assert not data.get('writer') and not data.get('cleanup')
    if fault == 'missing':
        data.pop('initialization_observation')
        # A made-up clean writer result does not close a controller input.
        data['cleanup'] = {'status': 'cleaned', 'lease': 'invented'}
    elif fault == 'substituted':
        observation = service.artifacts.json(data['initialization_observation'])
        data['initialization_observation'] = service.artifacts.put(
            {**observation, 'parent': child.model_dump()}, 'candidate_initialization_observation')
    service._save(child, data)
    index, head = (project / '.git/index').read_bytes(), git(project, 'rev-parse', 'HEAD')
    refs = git(project, 'show-ref')
    if fault in {'missing', 'substituted', 'uninitialized'}:
        with pytest.raises(StateConflict):
            manager.snapshot_candidate(service, child)
        assert git(project, 'show-ref') == refs
        assert (project / '.git/index').read_bytes() == index and git(project, 'rev-parse', 'HEAD') == head
        assert service.record(child) == data and not data.get('acceptance')
        return
    checkpoint = service.store.checkpoint
    key = 'candidate-recovery-snapshot/' + child.id + '/' + child.seal['hash']
    if fault == 'after_git':
        def interrupted(run, name, value):
            if name == key and value.get('phase') == 'completed':
                raise RuntimeError('controlled no-author snapshot consumer interruption')
            return checkpoint(run, name, value)
        monkeypatch.setattr(service.store, 'checkpoint', interrupted)
        with pytest.raises(RuntimeError, match='consumer interruption'):
            manager.snapshot_candidate(service, child)
        journal = service.store.get(child.run, key)
        retained_commit = git(project, 'rev-parse', journal['intent']['ref'])
        monkeypatch.setattr(service.store, 'checkpoint', checkpoint)
    retained = manager.snapshot_candidate(service, child)
    if fault == 'after_git':
        assert retained['commit'] == retained_commit
    assert (project / '.git/index').read_bytes() == index and git(project, 'rev-parse', 'HEAD') == head
    assert service.record(child) == data and not data.get('acceptance')
    (project / 'dependency.py').write_text('dependency = 30\n')
    git(project, 'add', 'dependency.py')
    git(project, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'second dependency')
    next_base = git(project, 'rev-parse', 'HEAD')
    before_merge = (project / '.git/index').read_bytes(), git(project, 'show-ref')
    result = manager.merge_candidate_trees(service, child, retained, next_base)
    assert not result['conflicts'] and not service.record(child).get('writer')
    assert Path(result['workspace'], 'notes.bin').read_bytes() == b'\x00retained\xff'
    assert Path(result['workspace'], 'app.py').read_text() == 'value = 20\n'
    assert Path(result['workspace'], 'dependency.py').read_text() == 'dependency = 30\n'
    assert not Path(child.source, 'dependency.py').exists()
    assert before_merge == ((project / '.git/index').read_bytes(), git(project, 'show-ref'))
