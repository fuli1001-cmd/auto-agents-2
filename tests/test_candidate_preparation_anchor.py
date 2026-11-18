"""Actual private Git anchor boundary, isolating the outer task-owner validator.

This fixture supplies no model/provider qualification or task acceptance. Full
task evidence consumption remains covered by the distinct workflow cases.
"""
import asyncio
import shlex
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate  # noqa: F401

from auto_agents_2 import candidate_preparation_handoff as handoff
from auto_agents_2.candidate_environment_prerequisite import PREFIX
from auto_agents_2.candidate_task_handoff import snapshot
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, WorkspaceManager, git


@pytest.mark.parametrize('fault', ['normal', 'git_before_store', 'delete_after_update', 'source_after_update',
                                 'completed_input_loss', 'completed_ref_loss'])
def test_actual_private_anchor_cas_never_commits_user_bytes_or_replays_known_git(candidate, monkeypatch, fault):  # noqa: F811
    candidates, ref, project = candidate
    store, artifacts = candidates.store, candidates.artifacts
    rid, key = ref.run, PREFIX + ref.id
    base = candidates.record(ref)['baseline']['commit']
    integration = WorkspaceManager(project).allocate(rid, 'integration', base)
    engine = SimpleNamespace(project=project, store=store, artifacts=artifacts)
    scene = snapshot(engine, integration, base)
    saved, value = {'candidate': ref.model_dump()}, {'task': {'id': 'T1'}}
    journal = {'phase': 'completed', 'after': scene}
    store.checkpoints(rid, {key + '/input': {'input': {'controls': {'develop/done': None}}},
        key + '/task-integration-input': {'unit_record': 'original-input'}, key + '/task-integration': journal,
        'develop/done': ['T1']})
    with store.connect() as db:
        db.execute('BEGIN')
        done = handoff.done_value(engine, db, rid, key, value, journal)
    store.checkpoint(rid, key + '/task-integration-done', done)
    def original_owner(*args):
        if snapshot(engine, integration, base) != scene:
            raise StateConflict('Actual controlled integration input drifted')
        return value
    monkeypatch.setattr(handoff, 'require_reserved', original_owner)
    marker = project.parent / 'external-git-hook-ran'
    hook = project / '.git/hooks/reference-transaction'
    hook.write_text('#!/bin/sh\nprintf hook > ' + shlex.quote(str(marker)) + '\n')
    hook.chmod(0o755)
    head, index = git(project, 'rev-parse', 'HEAD'), (project / '.git/index').read_bytes()
    native, updates = CandidateGit.run, []
    target = f'refs/aa2/{rid}/preparation/{ref.id}/integration'
    def boundary(self, *args, **kwargs):
        result = native(self, *args, **kwargs)
        if args[:2] == ('update-ref', target):
            updates.append(True)
            if fault == 'git_before_store':
                raise asyncio.CancelledError('Actual safe private ref CAS succeeded before completion row')
            if fault == 'delete_after_update':
                (self.git_dir / target).unlink()
            if fault == 'source_after_update':
                (integration / 'user-pending.txt').write_bytes(b'USER_INPUT_AFTER_REF\n')
        return result
    monkeypatch.setattr(CandidateGit, 'run', boundary)
    args = (engine, rid, SimpleNamespace(id='T1'), object(), saved, {}, integration)
    if fault in {'git_before_store', 'delete_after_update', 'source_after_update'}:
        with pytest.raises(asyncio.CancelledError if fault == 'git_before_store' else StateConflict):
            handoff.finish_anchor(*args)
        assert store.get(rid, key + '/task-integration-anchor') is None
    else:
        result = handoff.finish_anchor(*args)
        assert result['commit'] == base
    assert updates == [True]
    def no_update(self, *args, **kwargs):
        if args[:1] == ('update-ref',):
            pytest.fail('Known/completed anchor must not write its ref again')
        return native(self, *args, **kwargs)
    monkeypatch.setattr(CandidateGit, 'run', no_update)
    def no_put(*args, **kwargs):
        pytest.fail('Registered anchor input must not be regenerated')
    monkeypatch.setattr(artifacts, 'put', no_put)
    if fault in {'normal', 'git_before_store'}:
        result = handoff.finish_anchor(*args)
        assert result['ref'] == target and result['commit'] == base
        assert handoff.finish_anchor(*args) == result
    elif fault in {'completed_input_loss', 'completed_ref_loss'}:
        original = store.get(rid, key + '/task-integration-anchor')
        if fault == 'completed_input_loss':
            pointer = store.get(rid, key + '/task-integration-anchor/input')
            (artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
        else:
            (project / '.git' / target).unlink()
        with pytest.raises(StateConflict):
            handoff.finish_anchor(*args)
        assert store.get(rid, key + '/task-integration-anchor') == original
    if fault == 'delete_after_update':
        assert not (project / '.git' / target).exists()
    if fault == 'source_after_update':
        assert (integration / 'user-pending.txt').read_bytes() == b'USER_INPUT_AFTER_REF\n'
    assert not marker.exists()
    assert git(project, 'rev-parse', 'HEAD') == head and (project / '.git/index').read_bytes() == index
    assert git(integration, 'rev-parse', 'HEAD') == base
