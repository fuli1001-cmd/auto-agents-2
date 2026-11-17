"""Actual successful normal task freezes its next merge without touching integration."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.workspace import git


async def test_normal_success_reserves_exact_handoff_and_preserves_incoming_user_drift(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_success as success
    from auto_agents_2.candidate_preparation_handoff import reserve
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    complete, captured = success.complete, []
    integration = workflow.store.root / 'worktrees' / rid / 'integration'
    def after_success(*args):
        commit = complete(*args)
        plan = parse_plan(workflow.store.get(rid, 'plan'))
        saved = workflow.store.get(rid, 'develop/task/T1')
        context = workflow.store.get(rid, key + '/task-review-input')['context']
        value = reserve(workflow, rid, plan.tasks[0], plan, saved, context, integration)
        captured.append((commit, value))
        raise asyncio.CancelledError('Actual normal success and fixed handoff reservation before any merge')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(success, 'complete', after_success)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(captured) == len(calls) == len(commands) == 1
    commit, value = captured[0]
    assert value['commit'] == commit and git(integration, 'rev-parse', 'HEAD') == value['before']['head']
    assert value['before']['head'] == value['consumer']['base']
    assert workflow.store.get(rid, 'develop/done', []) == []
    pointer = workflow.store.get(rid, key + '/task-integration-input')
    assert workflow.artifacts.json(pointer) == value
    budgets = workflow.store.task_origin_state(rid)
    def no_work(*args, **kwargs):
        pytest.fail('Completed reservation must not merge, commit, invoke, execute or rearchive')
    for component, name in ((workflow.workspaces, 'integrate'), (workflow.workspaces, 'checkpoint'),
            (workflow.workspaces, 'accept_candidate'), (workflow, '_invoke'), (workflow, '_checks'),
            (workflow.artifacts, 'put'), (workflow.store, '_put')):
        monkeypatch.setattr(component, name, no_work)
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert reserve(workflow, rid, plan.tasks[0], plan, saved, context, integration) == value
    user_file = Path(integration) / 'pending-user-input.txt'
    user_file.write_bytes(b'USER_PENDING_INPUT\n')
    with pytest.raises(StateConflict):
        reserve(workflow, rid, plan.tasks[0], plan, saved, context, integration)
    assert user_file.read_bytes() == b'USER_PENDING_INPUT\n'
    assert git(integration, 'rev-parse', 'HEAD') == value['before']['head']
    assert workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, key + '/task-integration-input') == pointer
    assert workflow.store.get(rid, 'develop/done', []) == []
