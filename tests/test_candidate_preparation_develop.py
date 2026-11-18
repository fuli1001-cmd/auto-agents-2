"""Normal development consumes the proved task/merge/done without unsafe tail writes."""
import asyncio
import shlex
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.workspace import git


async def test_real_develop_handoff_and_restart_keep_one_author_and_never_checkpoint_user_bytes(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    original = workflow.authoring.candidates.record(ref)
    integration = workflow.store.root / 'worktrees' / rid / 'integration'
    project_head = git(workflow.project, 'rev-parse', 'HEAD')
    project_index = (workflow.project / '.git/index').read_bytes()
    checkpoint, tail, observed = workflow.workspaces.checkpoint, workflow._finish_preparation_batch, []
    marker = tmp_path / 'tail-reference-hook-ran'
    def no_generic_tail(path, target, message, *args, **kwargs):
        if message == 'aa2: integrated tasks':
            pytest.fail('Prepared task must not stage/commit current integration bytes at the normal tail')
        return checkpoint(path, target, message, *args, **kwargs)
    def after_actual_tail(*args):
        hook = workflow.project / '.git/hooks/reference-transaction'
        hook.write_text('#!/bin/sh\nprintf hook > ' + shlex.quote(str(marker)) + '\n')
        hook.chmod(0o755)
        tail(*args)
        observed.append(workflow.store.get(rid, key + '/task-integration-anchor'))
        raise asyncio.CancelledError('Actual normal develop handoff/done/safe anchor, before final gates')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.workspaces, 'checkpoint', no_generic_tail)
    monkeypatch.setattr(workflow, '_finish_preparation_batch', after_actual_tail)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == len(commands) == 1
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert saved['phase'] == 'accepted' and workflow.store.get(rid, 'develop/done') == ['T1']
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert workflow.store.get(rid, 'automation/progress/T1')['observations'] == 1
    candidate = workflow.authoring.candidates.record(ref)
    assert candidate['ref'] == original['ref'] and candidate['spec'] == original['spec']
    assert candidate['writer'] == original['writer'] and candidate['author_seal'] == original['author_seal']
    scene = workflow.store.get(rid, key + '/task-integration')['after']
    assert observed[0]['commit'] == scene['head'] == git(integration, 'rev-parse', 'HEAD')
    assert not marker.exists()
    budgets = workflow.store.task_origin_state(rid)
    def no_work(*args, **kwargs):
        pytest.fail('Completed develop restart must not author/check/review/merge/checkpoint/ref-write again')
    for component, name in ((workflow, '_invoke'), (workflow, '_checks'), (workflow, '_task_progress'),
            (workflow.workspaces, 'integrate'), (workflow.workspaces, 'checkpoint'),
            (workflow.workspaces, 'accept_candidate'), (workflow.environments, '_command'),
            (workflow.artifacts, 'put')):
        monkeypatch.setattr(component, name, no_work)
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    await workflow._develop(rid, integration, plan, context)
    assert observed == [workflow.store.get(rid, key + '/task-integration-anchor')]
    assert workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, 'develop/done') == ['T1']
    user_file = Path(integration) / 'user-pending-after-develop.txt'
    user_file.write_bytes(b'USER_PENDING_AFTER_DEVELOP\n')
    with pytest.raises(StateConflict):
        await workflow._develop(rid, integration, plan, context)
    assert user_file.read_bytes() == b'USER_PENDING_AFTER_DEVELOP\n'
    assert git(integration, 'rev-parse', 'HEAD') == scene['head']
    assert git(workflow.project, 'rev-parse', 'HEAD') == project_head
    assert (workflow.project / '.git/index').read_bytes() == project_index
    assert workflow.store.task_origin_state(rid) == budgets
    assert not marker.exists()
