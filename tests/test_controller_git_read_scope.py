"""Readonly controller Git is not provider dispatch or a formal-runtime grant."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate as candidate_fixture

from auto_agents_2.candidate_environment_prerequisite import _readiness_scope
from auto_agents_2.candidate_workspace import (
    _execution_scope,
    controller_git_read_scope,
    current_execution,
    provider_scope,
)
from auto_agents_2.faults import StateConflict
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import CandidateGit, git

candidate = candidate_fixture


def test_readonly_controller_query_detaches_formal_mounts_but_keeps_provider_and_writer_denied(candidate, monkeypatch):  # noqa: F811
    candidates, ref, project = candidate
    control = candidates.store.root / 'candidate-control' / ref.run / ref.id
    observer = CandidateGit(project, Path(ref.source), control, readonly=True)
    base, head = candidates.record(ref)['baseline']['commit'], git(project, 'rev-parse', 'HEAD')
    index = (project / '.git/index').read_bytes()
    formal = object()
    command, queries = SandboxRunner.command, []
    def detached(self, *args, **kwargs):
        assert current_execution() is None
        queries.append(True)
        return command(self, *args, **kwargs)
    monkeypatch.setattr(SandboxRunner, 'command', detached)
    source_token = _readiness_scope.set(SimpleNamespace(engine=SimpleNamespace(project=project), ref=ref))
    runtime_token = _execution_scope.set(formal)
    try:
        assert observer.tree(base) == git(project, 'rev-parse', base + '^{tree}')
        assert queries == [True] and current_execution() is formal
        with pytest.raises(StateConflict, match='model/provider'):
            with provider_scope():
                pytest.fail('Provider scope must remain denied')
        with pytest.raises(StateConflict, match='cannot perform index'):
            observer.run('read-tree', base)
        with pytest.raises(StateConflict, match='cannot authorize a Git writer'):
            with controller_git_read_scope(SimpleNamespace(readonly=False)):
                pytest.fail('A writer cannot enter the read scope')
        with pytest.raises(StateConflict, match='another controller Git source'):
            with controller_git_read_scope(SimpleNamespace(readonly=True, project=project, source=project)):
                pytest.fail('A different source cannot borrow the read scope')
    finally:
        _execution_scope.reset(runtime_token)
        _readiness_scope.reset(source_token)
    assert git(project, 'rev-parse', 'HEAD') == head
    assert (project / '.git/index').read_bytes() == index


def test_exact_managed_input_observer_keeps_provider_and_writer_denied(candidate):  # noqa: F811
    import stat

    from auto_agents_2.candidate_environment_prerequisite import controller_input_read
    from auto_agents_2.workspace import WorkspaceManager
    candidates, ref, project = candidate
    base = candidates.record(ref)['baseline']['commit']
    work = WorkspaceManager(project).allocate(ref.run, 'integration', base)
    info = work.stat()
    before = {'path': str(work), 'root': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]}
    observer = CandidateGit(project, work, candidates.store.root / 'candidate-control' / 'input-observer', readonly=True)
    engine = SimpleNamespace(project=project, store=candidates.store)
    token = _readiness_scope.set(SimpleNamespace(engine=engine, ref=ref))
    try:
        with pytest.raises(StateConflict, match='another controller Git source'):
            observer.tree(base)
        with controller_input_read(engine, ref, before):
            assert observer.tree(base) == git(project, 'rev-parse', base + '^{tree}')
            with pytest.raises(StateConflict, match='model/provider'):
                with provider_scope():
                    pytest.fail('Input observation cannot authorize a provider')
            with pytest.raises(StateConflict, match='cannot perform index'):
                observer.run('read-tree', '--empty')
        with pytest.raises(StateConflict, match='frozen integration root'):
            with controller_input_read(engine, ref, {**before, 'root': [info.st_dev, info.st_ino + 1, before['root'][2]]}):
                pytest.fail('Changed input identity cannot enter read scope')
        with pytest.raises(StateConflict, match='original managed integration'):
            with controller_input_read(engine, ref, {**before, 'path': str(project)}):
                pytest.fail('Another input cannot enter read scope')
    finally:
        _readiness_scope.reset(token)
