"""Real fixed task merge survives Git-success-before-database without replay."""
import asyncio

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.models import parse_plan
from auto_agents_2.workspace import git


async def test_actual_task_merge_git_before_store_reconciles_without_merge_or_done_repeat(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_success as success
    from auto_agents_2.candidate_preparation_handoff import integrate
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    integration = workflow.store.root / 'worktrees' / rid / 'integration'
    complete, put, cuts = success.complete, workflow.store._put, []
    def after_success(*args):
        complete(*args)
        plan = parse_plan(workflow.store.get(rid, 'plan'))
        saved = workflow.store.get(rid, 'develop/task/T1')
        context = workflow.store.get(rid, key + '/task-review-input')['context']
        return integrate(workflow, rid, plan.tasks[0], plan, saved, context, integration)
    def cut_completed(db, run, slot, body):
        result = put(db, run, slot, body)
        if slot == key + '/task-integration' and body['phase'] == 'completed':
            assert git(integration, 'rev-parse', 'HEAD') == body['after']['head']
            cuts.append(body)
            raise asyncio.CancelledError('Actual merge completed, journal completion not committed')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(success, 'complete', after_success)
    monkeypatch.setattr(workflow.store, '_put', cut_completed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(cuts) == len(calls) == len(commands) == 1
    record = workflow.store.get(rid, key + '/task-integration')
    assert record['phase'] == 'prepared' and 'after' not in record
    assert git(integration, 'rev-parse', 'HEAD') == cuts[0]['after']['head']
    budgets = workflow.store.task_origin_state(rid)
    def no_work(*args, **kwargs):
        pytest.fail('Known Git postimage must reconcile read-only without another merge/check/author/checkpoint')
    monkeypatch.setattr(workflow.store, '_put', put)
    for component, name in ((workflow.workspaces, 'integrate'), (workflow.workspaces, 'checkpoint'),
            (workflow.artifacts, 'put'), (workflow, '_invoke'), (workflow, '_checks')):
        monkeypatch.setattr(component, name, no_work)
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert integrate(workflow, rid, plan.tasks[0], plan, saved, context, integration) == cuts[0]['after']
    assert workflow.store.get(rid, key + '/task-integration') == cuts[0]
    monkeypatch.setattr(workflow.store, '_put', no_work)
    # The generic handoff re-publishes an identical completed record. Test its
    # real protocol without pretending this is a no-write API on completed use.
    assert workflow.store.get(rid, 'develop/done', []) == []
    assert workflow.store.task_origin_state(rid) == budgets
    assert git(integration, 'rev-parse', 'HEAD') == cuts[0]['after']['head']
