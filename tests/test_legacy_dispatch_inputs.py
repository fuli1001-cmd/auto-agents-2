"""Establish real old task acceptance before historical dispatch tests."""
import asyncio

import pytest
from legacy_dispatch_fixtures import admitted_plan, persist_first_task
from test_dispatched_repair_order import RepairOrderAgent, joint_engine

from auto_agents_2.candidate_final import CandidateFinal
from auto_agents_2.workspace import git


@pytest.mark.parametrize('retention', [None, 'source_changed', 'workspace_missing'])
async def test_old_dispatch_inputs_are_checked_reviewed_and_committed(tmp_path, monkeypatch, retention):
    project = tmp_path / 'project'
    project.mkdir()
    agent = RepairOrderAgent()
    workflow = joint_engine(project, agent)
    rid = await admitted_plan(workflow, agent, project, monkeypatch)
    task, invoke = workflow._task, agent.invoke
    retained = {}

    async def consume(run, spec, base, plan, context):
        if not workflow.store.get(run, 'develop/task/' + spec.id):
            retained[spec.id] = await persist_first_task(workflow, agent, run, spec, base, plan, context)
        return await task(run, spec, base, plan, context)

    async def no_new_json(stage, *args, **kwargs):
        assert stage != 'implement', 'Historical proposals must not dispatch a new author'
        return await invoke(stage, *args, **kwargs)

    async def before_final(*args, **kwargs):
        raise asyncio.CancelledError('Both genuine old tasks accepted; final author not started')

    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_task', consume)
        patch.setattr(agent, 'invoke', no_new_json)
        patch.setattr(CandidateFinal, 'execute', before_final)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert set(retained) == {'P', 'C'}
    assert agent.implementations == ['P', 'C']
    assert workflow.store.get(rid, 'develop/done') == ['C', 'P']
    for name, (_, call) in retained.items():
        saved = workflow.store.get(rid, 'develop/task/' + name)
        assert saved['phase'] == 'tested' and saved['commit']
        assert workflow.store.get(rid, 'task_state/' + name)['implementation'] == 'accepted'
        assert 'output_protocol' not in saved and 'candidate' not in saved
        assert saved['review']['approved'] and all(row['exit_code'] == 0 for row in saved['checks'])
        receipt = workflow.authority.receipt(rid, saved['review'])
        assert receipt['operation'] == 'develop/task/' + name + '/review'
        assert receipt['basis']['source_hash'] == saved['source_hash']
        assert workflow.store.get(rid, 'invocation/develop/task/' + name) == call
        assert workflow.store.get(rid, 'rounds/' + name)['round'] == 1
        assert workflow.workspaces.is_ancestor(saved['commit'], git(
            workflow.store.root / 'worktrees' / rid / 'integration', 'rev-parse', 'HEAD'))

    if retention:
        from pathlib import Path

        from auto_agents_2.faults import StateConflict
        from auto_agents_2.legacy_inspection import admit
        from auto_agents_2.models import parse_plan

        plan = parse_plan(workflow.store.get(rid, 'plan'))
        parent = plan.tasks[0]
        old = workflow.store.get(rid, 'develop/task/P')
        # An old ungrounded verdict requires reassessment; it cannot authorize
        # acceptance. Keep the original completed operation as historical input.
        old['review'].pop('authority')
        workflow.store.checkpoint(rid, 'develop/task/P', old)
        counts = workflow.store.get(rid, 'rounds/P')
        retained = workflow.authority.retain_task(rid, parent, old)
        assert retained['workspace'] == old['workspace'] and retained['source_hash'] == old['source_hash']
        assert retained['previous_evidence'] == old
        work = Path(old['workspace'])
        if retention == 'source_changed':
            (work / 'parent.py').write_text('value = 999\n')
        else:
            work.rename(work.with_name(work.name + '-retained-user-move'))
        with pytest.raises(StateConflict):
            admit(workflow, rid, parent, plan, retained, old['commit'])
        assert workflow.store.get(rid, 'develop/task/P') == retained
        assert workflow.store.get(rid, 'rounds/P') == counts
        assert agent.implementations == ['P', 'C']


async def test_historical_dispatch_uses_real_permission_and_accepted_parent(tmp_path, monkeypatch):
    from legacy_dispatch_fixtures import paused_legacy_repair

    from auto_agents_2.task_repair_order import dispatched_repair
    workflow, rid, plan, base, agent = await paused_legacy_repair(tmp_path, monkeypatch)
    selected = dispatched_repair(workflow, rid, plan, set(), base)
    assert selected and selected[0].id == 'C'
    assert selected[1]['mode'] == 'execute_dispatched_repair'
    assert [row['task'] for row in selected[1]['dependencies']] == ['P']
    assert workflow.store.get(rid, 'rounds/P')['round'] == 1
    assert workflow.store.get(rid, 'rounds/C')['round'] == 2
    assert agent.implementations == ['P', 'C', 'C']


async def test_failed_historical_inspection_reconciles_merge_before_checkpoint(tmp_path, monkeypatch):
    from pathlib import Path

    from legacy_dispatch_fixtures import paused_before_parent_recheck

    from auto_agents_2.util import digest
    workflow, args, agent = await paused_before_parent_recheck(tmp_path, monkeypatch)
    rid = args['rid']
    saved = workflow.store.get(rid, 'develop/task/P')
    counts = workflow.store.get(rid, 'rounds/P')
    work = Path(saved['workspace'])
    integrate = workflow.workspaces.integrate
    cuts = []
    def after_merge(target, commit):
        result = integrate(target, commit)
        if target == work and commit == args['base']:
            cuts.append(commit)
            raise asyncio.CancelledError('Actual historical inspection merge finished before SQLite publication')
        return result
    with monkeypatch.context() as patch:
        patch.setattr(workflow.workspaces, 'integrate', after_merge)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(**args)
    journal_key = 'recovery/task-baselines/P/' + digest([str(work), args['base']])[:16]
    journal = workflow.store.get(rid, journal_key)
    assert cuts == [args['base']] and journal['phase'] == 'prepared'
    assert journal['previous_task'] == saved and workflow.store.get(rid, 'develop/task/P') == saved
    def no_second_merge(*args):
        pytest.fail('A completed controlled Git merge must not be repeated')
    monkeypatch.setattr(workflow.workspaces, 'integrate', no_second_merge)
    commit = await workflow._task(**args)
    assert commit == workflow.store.get(rid, 'develop/task/P')['commit']
    assert workflow.store.get(rid, journal_key)['phase'] == 'merged'
    assert workflow.store.get(rid, 'rounds/P')['round'] == counts['round'] == 1
    assert workflow.store.get(rid, 'rounds/C')['round'] == 3
    assert agent.implementations == ['P', 'C', 'C', 'C']


@pytest.mark.parametrize('incomplete', ['timeout', 'test_report_missing', 'incomplete_log_capture', 'execution_inputs_changed'])
async def test_unknown_historical_inspection_is_not_a_completed_failure(tmp_path, monkeypatch, incomplete):
    from pathlib import Path

    from legacy_dispatch_fixtures import paused_legacy_repair

    from auto_agents_2.faults import StateConflict
    from auto_agents_2.legacy_inspection import require_observation
    workflow, rid, plan, base, agent = await paused_legacy_repair(tmp_path, monkeypatch, incomplete=incomplete)
    saved = workflow.store.get(rid, 'develop/task/P')
    record = workflow.store.get(rid, saved['legacy_inspection_observation'])
    assert saved['phase'] == 'rejected' and saved['checks'][0]['exit_code'] != 0
    assert record['checks'] == saved['checks'] and not record['assessments'][0]['valid']
    counts = workflow.store.get(rid, 'rounds/P')
    def forbidden(*args, **kwargs):
        pytest.fail('Unknown observation cannot authorize another installer, check or writer')
    monkeypatch.setattr(workflow, '_environment', forbidden)
    monkeypatch.setattr(workflow, '_checks', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='complete source-bound'):
        require_observation(workflow, rid, plan.tasks[0], saved, Path(saved['workspace']), plan)
    assert workflow.store.get(rid, 'develop/task/P') == saved
    assert workflow.store.get(rid, 'rounds/P') == counts
    assert workflow.store.get(rid, saved['legacy_inspection_observation']) == record
    assert agent.implementations == ['P', 'C', 'C']
