"""Actual Git must never resolve a swapped private index through the user repo."""
import os
from pathlib import Path

import pytest
from test_candidate_workspace import candidate  # noqa: F401

from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, git


@pytest.mark.parametrize('fault', ['control_link', 'index_link', 'index_hardlink', 'after_fd_open', 'leaf_after_check', 'normal'])
def test_private_index_writes_cannot_follow_user_index(candidate, monkeypatch, fault):  # noqa: F811
    from auto_agents_2 import workspace
    service, ref, project = candidate
    control = service.store.root / 'candidate-control' / ref.run / ref.id
    user_git = Path(git(project, 'rev-parse', '--absolute-git-dir'))
    user_index = user_git / 'index'
    before = user_index.read_bytes()
    status_before = git(project, 'status', '--porcelain')
    head_before = git(project, 'rev-parse', 'HEAD')
    assert not (user_git / 'index.lock').exists()
    controller = CandidateGit(project, Path(ref.source), control)
    if fault == 'control_link':
        control.rename(control.with_name(control.name + '-retained'))
        control.symlink_to(user_git, target_is_directory=True)
    elif fault in {'index_link', 'index_hardlink'}:
        index = control / 'index'
        if index.exists():
            index.unlink()
        if fault == 'index_link':
            index.symlink_to(user_index)
        else:
            os.link(user_index, index)
    elif fault in {'after_fd_open', 'leaf_after_check'}:
        run = workspace.subprocess.run
        def swapped(argv, **kwargs):
            if Path(argv[0]).name == 'bwrap' and 'read-tree' in argv:
                assert kwargs['env']['GIT_INDEX_FILE'].startswith('/tmp/aa2-controller-index/')
                assert kwargs['pass_fds']
                if fault == 'after_fd_open':
                    control.rename(control.with_name(control.name + '-retained'))
                    control.symlink_to(user_git, target_is_directory=True)
                else:
                    index = control / 'index'
                    if index.exists():
                        index.unlink()
                    index.symlink_to(user_index)
            return run(argv, **kwargs)
        monkeypatch.setattr(workspace.subprocess, 'run', swapped)
    if fault in {'after_fd_open', 'normal'}:
        controller.run('read-tree', '--empty')
    else:
        with pytest.raises(StateConflict):
            controller.run('read-tree', '--empty')
    assert user_index.read_bytes() == before
    assert git(project, 'status', '--porcelain') == status_before
    assert git(project, 'rev-parse', 'HEAD') == head_before
    assert not (user_git / 'index.lock').exists()
    if fault == 'leaf_after_check':
        assert (control / 'index').is_symlink() and (control / 'index').readlink() == user_index


def test_readonly_observer_does_not_create_a_private_index_or_admit_writes(candidate):  # noqa: F811
    service, ref, project = candidate
    missing = service.store.root / 'candidate-control' / ref.run / 'absent-observer'
    controller = CandidateGit(project, Path(ref.source), missing, readonly=True)
    assert controller.entries(git(project, 'rev-parse', 'HEAD'))
    assert not missing.exists()
    with pytest.raises(StateConflict):
        controller.run('read-tree', '--empty')


@pytest.mark.parametrize('command', ['read-tree', 'update-index', 'write-tree'])
def test_index_leaf_cannot_overwrite_an_existing_shared_object(candidate, monkeypatch, command):  # noqa: F811
    from auto_agents_2 import workspace
    service, ref, project = candidate
    control = service.store.root / 'candidate-control' / ref.run / ref.id
    controller = CandidateGit(project, Path(ref.source), control)
    head = git(project, 'rev-parse', 'HEAD')
    controller.run('read-tree', head)
    expected_tree = controller.tree(head)
    oid = controller.run('hash-object', '-w', '--stdin', raw=b'keep this existing shared object\n').decode().strip()
    obj = controller.git_dir / 'objects' / oid[:2] / oid[2:]
    before = obj.read_bytes()
    shared_index = controller.git_dir / 'index'
    index_before = shared_index.read_bytes()
    run = workspace.subprocess.run
    def swapped(argv, **kwargs):
        if Path(argv[0]).name == 'bwrap' and command in argv:
            leaf = control / 'index'
            leaf.rename(control / 'index-retained')
            leaf.symlink_to(obj)
        result = run(argv, **kwargs)
        if Path(argv[0]).name == 'bwrap' and command == 'write-tree' and command in argv:
            assert result.returncode == 0, result.stderr.decode(errors='replace')
        return result
    monkeypatch.setattr(workspace.subprocess, 'run', swapped)
    if command == 'write-tree':
        assert controller.run('write-tree').decode().strip() == expected_tree
    else:
        with pytest.raises(StateConflict):
            controller.run(command, *(['--empty'] if command == 'read-tree' else ['--refresh']))
    assert obj.read_bytes() == before and not obj.with_name(obj.name + '.lock').exists()
    assert shared_index.read_bytes() == index_before and git(project, 'rev-parse', 'HEAD') == head


@pytest.mark.parametrize('selected', ['common', 'public'])
def test_common_repository_replacement_cannot_substitute_object_write_destination(candidate, monkeypatch, selected):  # noqa: F811
    from auto_agents_2.sandbox import SandboxRunner
    service, ref, project = candidate
    control = service.store.root / 'candidate-control' / ref.run / ref.id
    controller = CandidateGit(project, Path(ref.source), control)
    original_git = controller.git_dir
    retained_git = original_git.with_name(original_git.name + '-retained')
    old_index = (original_git / 'index').read_bytes()
    old_head = (original_git / 'HEAD').read_bytes()
    prepare = SandboxRunner.command
    moved = []
    def replaced(runner, argv, *args, **kwargs):
        launch = prepare(runner, argv, *args, **kwargs)
        if 'hash-object' in argv and '-w' in argv and not moved:
            original_git.rename(retained_git)
            original_git.mkdir()
            (original_git / 'objects').mkdir()
            (original_git / 'index').write_bytes(b'USER_INDEX_POSTIMAGE')
            (original_git / 'HEAD').write_bytes(b'USER_HEAD_POSTIMAGE')
            moved.append(True)
        return launch
    monkeypatch.setattr(SandboxRunner, 'command', replaced)
    if selected == 'public':
        with pytest.raises(StateConflict, match='common Git directory identity changed'):
            controller.run('hash-object', '-w', '--stdin', raw=b'owned object\n',
                           git_dir=Path(ref.source).parent / 'public-git')
    else:
        oid = controller.run('hash-object', '-w', '--stdin', raw=b'owned object\n').decode().strip()
        assert (retained_git / 'objects' / oid[:2] / oid[2:]).is_file()
    assert moved and not list((original_git / 'objects').iterdir())
    assert (original_git / 'index').read_bytes() == b'USER_INDEX_POSTIMAGE'
    assert (original_git / 'HEAD').read_bytes() == b'USER_HEAD_POSTIMAGE'
    assert (retained_git / 'index').read_bytes() == old_index
    assert (retained_git / 'HEAD').read_bytes() == old_head
