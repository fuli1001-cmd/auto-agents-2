"""Completed journal and exact done consumer publish atomically after real Git."""
import asyncio

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.workspace import git


async def test_actual_merge_done_transaction_rolls_back_and_reconciles_once(tmp_path, monkeypatch):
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
    def after_done(db, run, slot, body):
        result = put(db, run, slot, body)
        if slot == 'develop/done' and body == ['T1']:
            proof = workflow.store.checkpoint_get_db(db, run, key + '/task-integration-done')
            journal = workflow.store.checkpoint_get_db(db, run, key + '/task-integration')
            assert proof['after'] == body and proof['journal'] == journal
            assert journal['phase'] == 'completed' and git(integration, 'rev-parse', 'HEAD') == journal['after']['head']
            cuts.append((proof, journal))
            raise asyncio.CancelledError('Actual completed journal, done producer and done writes before commit')
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(success, 'complete', after_success)
    monkeypatch.setattr(workflow.store, '_put', after_done)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(cuts) == len(calls) == len(commands) == 1
    proof, completed = cuts[0]
    assert workflow.store.get(rid, key + '/task-integration')['phase'] == 'prepared'
    assert workflow.store.get(rid, key + '/task-integration-done') is None
    assert workflow.store.get(rid, 'develop/done') == proof['before']
    budgets = workflow.store.task_origin_state(rid)
    def no_work(*args, **kwargs):
        pytest.fail('Known merge/done recovery cannot repeat Git/checkpoint/model/check/artifact production')
    monkeypatch.setattr(workflow.store, '_put', put)
    for component, name in ((workflow.workspaces, 'integrate'), (workflow.workspaces, 'checkpoint'),
            (workflow.artifacts, 'put'), (workflow, '_invoke'), (workflow, '_checks')):
        monkeypatch.setattr(component, name, no_work)
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert integrate(workflow, rid, plan.tasks[0], plan, saved, context, integration) == completed['after']
    assert workflow.store.get(rid, key + '/task-integration') == completed
    assert workflow.store.get(rid, key + '/task-integration-done') == proof
    assert workflow.store.get(rid, 'develop/done') == ['T1']
    monkeypatch.setattr(workflow.store, '_put', no_work)
    assert integrate(workflow, rid, plan.tasks[0], plan, saved, context, integration) == completed['after']
    assert workflow.store.task_origin_state(rid) == budgets
    with monkeypatch.context() as external:
        external.setattr(workflow.store, '_put', put)
        workflow.store.checkpoint(rid, 'develop/done', ['T1', 'external-change'])
    with pytest.raises(StateConflict):
        integrate(workflow, rid, plan.tasks[0], plan, saved, context, integration)
    assert workflow.store.get(rid, 'develop/done') == ['T1', 'external-change']
    assert workflow.store.get(rid, key + '/task-integration-done') == proof
    assert workflow.store.task_origin_state(rid) == budgets
    assert git(integration, 'rev-parse', 'HEAD') == completed['after']['head']
