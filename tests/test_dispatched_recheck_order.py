"""Formal rechecks of retained repairs precede stale dependency evidence."""
import asyncio
import copy
from pathlib import Path

import pytest
from test_dispatched_repair_order import COMPILE, joint_engine, paused_at_joint_repair, paused_at_repair

from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ImplementationResult, RecoveryRequest
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.task_repair_order import dispatched_repair
from auto_agents_2.workspace import tree_hash


async def paused_at_joint_recheck(tmp_path, monkeypatch):
    from auto_agents_2 import final_task_repair
    workflow, rid, plan, base, agent, repair_owner, repair_record = await paused_at_joint_repair(tmp_path, monkeypatch)
    original = agent._respond
    async def requested(stage, context, schema, workspace, run_id, operation, fresh=False):
        if stage == 'implement' and context['task']['id'] == 'C':
            agent.implementations.append('C')
            assert (workspace / 'child.py').read_text() == 'value = 2\n'
            return ImplementationResult(summary='Retained fix needs complete checks',
                recovery_request=RecoveryRequest(reason='Run the accepted complete compile contract without another edit',
                    suggested_action='recheck', evidence_refs=['verification_contract']))
        if stage == 'recovery_diagnosis' and context['failure']['evidence'].get('author_request'):
            agent.diagnoses.append(('C', 'proposal'))
            return Diagnosis(action='recheck', task_ids=['C'], evidence_refs=['child.py', 'plan'],
                             reason='Recheck the actual retained fixed source under its accepted checks')
        return await original(stage, context, schema, workspace, run_id, operation, fresh)
    monkeypatch.setattr(agent, '_respond', requested)
    resumed = joint_engine(workflow.project, agent)
    reserve = final_task_repair.reserve_author
    observed = []
    def stopped(*args, **kwargs):
        key, record = reserve(*args, **kwargs)
        if record['author'].get('readonly') and record['author'].get('same_source'):
            observed.append((key, copy.deepcopy(record)))
            raise asyncio.CancelledError('Actual independent recheck permit owns the authored directory')
        return key, record
    with monkeypatch.context() as patch:
        patch.setattr(final_task_repair, 'reserve_author', stopped)
        with pytest.raises(asyncio.CancelledError):
            await resumed.start()
    assert len(observed) == 1 and agent.implementations == ['P', 'C', 'C', 'C']
    key, record = observed[0]
    old = resumed.store.get(rid, repair_record['input']['permit'])
    permit = resumed.store.get(rid, record['input']['permit'])
    assert old['phase'] == 'completed' and old['outcome']['status'] == 'rejected'
    assert resumed.store.get(rid, repair_owner)['phase'] == 'rejected'
    assert record['input']['permit'] != repair_record['input']['permit']
    assert permit['action']['action'] == 'recheck' and permit['phase'] == 'started' and permit['outcome']['tasks'] == {}
    assert record['author']['spec']['purpose'] == 'final_task_repair'  # Historical writer/spec are immutable.
    assert resumed.store.get(rid, 'rounds/P')['round'] == 1 and resumed.store.get(rid, 'rounds/C')['round'] == 3
    return resumed, rid, plan, base, agent, key, record


async def paused_at_recheck(tmp_path, monkeypatch):
    from authority_review_fixtures import authority_review
    from legacy_dispatch_fixtures import freeze_next_legacy_repair

    workflow, rid, plan, base, agent = await paused_at_repair(tmp_path, monkeypatch)
    resumed = joint_engine(workflow.project, agent)
    await freeze_next_legacy_repair(resumed, rid, agent, monkeypatch)
    original = agent._respond

    async def retained(stage, context, schema, workspace, run_id, operation, fresh=False):
        if context.get('review_kind') == 'implementation' and context['task']['id'] == 'C':
            assert agent.implementations == ['P', 'C', 'C', 'C']
            assert (workspace / 'child.py').read_text() == 'value = 2\n'
            agent.reviews.append(('C', context['source_hash']))
            return authority_review(context, approved=False,
                summary='Retained fixed source requires another independent verification observation')
        if stage == 'recovery_diagnosis' and context['failure']['kind'] == 'review':
            assert context['failure']['task_id'] == 'C'
            agent.diagnoses.append(('C', 'review'))
            return Diagnosis(action='recheck', task_ids=['C'], evidence_refs=['failure', 'plan'],
                reason='Recheck the retained fixed source under its unchanged accepted checks without editing')
        return await original(stage, context, schema, workspace, run_id, operation, fresh)

    observe = resumed._observed_task
    scheduled = []
    answered = []
    async def authorize_one_diagnosis(question):
        # This historical scenario has consumed its prior automatic diagnosis
        # grant. Use the real persisted question; never reset the budget or seed
        # an authorization/permit in Store.
        assert not answered and question['key'].startswith('recovery-cycle/')
        assert '允许范围：C: child.py' in question['prompt'] and '先执行：diagnose' in question['prompt']
        assert question['interaction']['options'][0]['value'] == 'continue'
        answered.append(question['id'])
        return 'y'
    async def before_recheck(run_id, task, *args):
        saved = resumed.store.get(run_id, 'develop/task/C')
        permit = resumed.store.get(run_id, saved.get('recovery_permit', ''), {})
        if permit.get('action', {}).get('action') == 'recheck':
            assert task.id == 'C'
            scheduled.append(task.id)
            raise asyncio.CancelledError('Real legacy readonly permit dispatched; no inspection yet')
        return await observe(run_id, task, *args)

    with monkeypatch.context() as patch:
        patch.setattr(agent, '_respond', retained)
        patch.setattr(resumed, '_observed_task', before_recheck)
        patch.setattr(resumed, 'question_handler', authorize_one_diagnosis)
        with pytest.raises(asyncio.CancelledError):
            await resumed.start()
    saved = resumed.store.get(rid, 'develop/task/C')
    permit = resumed.store.get(rid, saved['recovery_permit'])
    assert saved['phase'] == 'reverify' and not saved.get('patch')
    assert 'output_protocol' not in saved and 'candidate' not in saved
    assert permit['phase'] == 'started' and permit['outcome']['tasks'] == {}
    assert permit['source_hash'] == saved['source_hash'] == tree_hash(Path(saved['workspace']))
    assert agent.implementations == ['P', 'C', 'C', 'C'] and scheduled == ['C']
    assert len(answered) == 1 and resumed.store.question(answered[0])['answer'] == 'y'
    return resumed, rid, plan, base, agent, scheduled


async def test_formal_recheck_runs_before_stale_parent_and_delivers(tmp_path, monkeypatch):
    from auto_agents_2 import final_task_repair
    workflow, rid, plan, base, agent, key, record = await paused_at_joint_recheck(tmp_path, monkeypatch)
    parent = copy.deepcopy(workflow.store.get(rid, 'develop/task/P'))
    final_task_repair.require_inputs(workflow, rid, key, record)
    assert workflow.store.get(rid, 'develop/task/P') == parent
    assert workflow.store.get(rid, 'task_state/P')['evidence'] == 'stale'
    permit_key = record['input']['permit']
    with pytest.raises(StateConflict, match='another responsibility'):
        workflow.recovery_policy.task_authorized(rid, {'recovery_permit': permit_key}, plan.tasks[1])
    implementations = list(agent.implementations)
    final = joint_engine(workflow.project, agent)
    result = await final.start()
    assert result['data']['outcome'] == 'DELIVERED' and agent.implementations == implementations
    assert final.store.get(rid, 'rounds/C')['round'] == 3 and final.store.get(rid, 'rounds/P')['round'] == 1
    assert final.store.get(rid, 'develop/done') == ['C', 'P']
    assert final.store.get(rid, permit_key)['outcome']['tasks']['C']['status'] == 'verified'
    for task in ['P', 'C']:
        accepted = final.store.get(rid, 'develop/task/' + task)
        assert accepted['review']['approved'] and all(check['exit_code'] == 0 for check in accepted['checks'])
        assert accepted['candidate']['id'] == record['input']['candidate']['id']
    assert (workflow.project / 'child.py').read_text() == 'value = 2\n'


@pytest.mark.parametrize('invalid', ['proposal_only', 'reserved', 'consumed', 'completed_empty',
    'rejected', 'implementing', 'patch', 'stale_revision', 'wrong_observation', 'wrong_source',
    'changed_source', 'missing_workspace', 'wrong_scope', 'stale_plan', 'stale_authority',
    'new_base', 'parent_needs_repair'])
async def test_recheck_priority_requires_exact_readonly_candidate(tmp_path, monkeypatch, invalid):
    workflow, rid, plan, base, agent, _ = await paused_at_recheck(tmp_path, monkeypatch)
    store = workflow.store
    saved = store.get(rid, 'develop/task/C')
    key = saved['recovery_permit']
    permit = store.get(rid, key)
    if invalid == 'proposal_only':
        saved.pop('recovery_permit')
    elif invalid in {'rejected', 'implementing'}:
        saved['phase'] = invalid
    elif invalid == 'patch':
        saved['patch'] = [{'path': 'child.py', 'content': 'value = 99\n'}]
    elif invalid == 'stale_revision':
        saved['revision'] += 1
    elif invalid == 'wrong_observation':
        saved['observation_id'][1] = 'unrelated_failure'
    elif invalid == 'wrong_source':
        saved['source_hash'] = '0'*64
    elif invalid == 'changed_source':
        (Path(saved['workspace'])/'child.py').write_text('value = 100\n')
    elif invalid == 'missing_workspace':
        saved['workspace'] = str(tmp_path/'missing')
    elif invalid == 'new_base':
        integration = store.root/'worktrees'/rid/'integration'
        parent = integration/'parent.py'
        parent.write_text(parent.read_text() + '# new dependency input\n')
        base = workflow.workspaces.checkpoint(integration, f'refs/aa2/{rid}/test-new-base',
                                             'Test new input after recheck dispatch')
    elif invalid == 'parent_needs_repair':
        state = store.get(rid, 'task_state/P')
        store.checkpoint(rid, 'task_state/P', {**state, 'implementation': 'needs_repair'})
    elif invalid == 'reserved':
        permit['phase'] = 'reserved'
    elif invalid == 'consumed':
        permit['outcome']['tasks']['C'] = {'status': 'failed'}
    elif invalid == 'completed_empty':
        permit['phase'] = 'completed'
    elif invalid == 'wrong_scope':
        permit['task_scopes']['C'] = ['parent.py']
    elif invalid == 'stale_plan':
        permit['plan_hash'] = '0'*64
    elif invalid == 'stale_authority':
        permit['authority_sources']['plan'] = 'stale'
    store.checkpoints(rid, {'develop/task/C': saved, key: permit})
    keys = ['develop/done', 'rounds/P', 'rounds/C', 'task_state/P', 'task_state/C', key]
    before = {k: store.get(rid, k) for k in keys}
    assert dispatched_repair(workflow, rid, plan, set(), base) is None
    assert {k: store.get(rid, k) for k in keys} == before


@pytest.mark.parametrize('boundary', ['applied', 'tested', 'accepted', 'integrated'])
async def test_recheck_interruption_resumes_without_implementation(tmp_path, monkeypatch, boundary):
    workflow, rid, plan, base, agent, key, record = await paused_at_joint_recheck(tmp_path, monkeypatch)
    resumed = joint_engine(workflow.project, agent)
    permit_key = record['input']['permit']
    before = {name: resumed.store.get(rid, name) for name in ('develop/task/P', 'develop/task/C', 'develop/done')}
    checkpoint, accept, handoff = resumed.store.checkpoint, resumed.authoring.candidates.accept, resumed.workspaces.handoff_candidate
    interrupted = False
    def pause_checkpoint(run_id, slot, value):
        nonlocal interrupted
        checkpoint(run_id, slot, value)
        if not interrupted and slot == key + '/candidate':
            # "applied" now means the actual inspection consumer/preparation;
            # no file application or new writer is manufactured.
            ready = (boundary == 'applied' and value.get('inspection_input') and not value.get('environment_completion')
                     or boundary == 'tested' and value.get('task_observations', {}).get('C', {}).get('phase') == 'checks_completed')
            if ready:
                interrupted = True
                raise asyncio.CancelledError()
    def pause_acceptance(ref, metadata):
        nonlocal interrupted
        result = accept(ref, metadata)
        if boundary == 'accepted' and not interrupted and resumed.authoring.candidates.record(ref).get('inspection_owner') == key:
            interrupted = True
            raise asyncio.CancelledError()
        return result
    def pause_handoff(candidates, ref, work):
        nonlocal interrupted
        result = handoff(candidates, ref, work)
        if boundary == 'integrated' and not interrupted and candidates.record(ref).get('inspection_owner') == key:
            interrupted = True
            assert candidates.record(ref)['handoff_receipt']['status'] == 'completed'
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(resumed.store, 'checkpoint', pause_checkpoint)
    monkeypatch.setattr(resumed.authoring.candidates, 'accept', pause_acceptance)
    monkeypatch.setattr(resumed.workspaces, 'handoff_candidate', pause_handoff)
    with pytest.raises(asyncio.CancelledError):
        await resumed.start()
    assert interrupted and {name: resumed.store.get(rid, name) for name in before} == before
    prior = copy.deepcopy(resumed.store.get(rid, permit_key))
    assert prior['phase'] == 'started' and prior['outcome']['tasks'] == {}  # No partial task-first acceptance.
    implementations = list(agent.implementations)
    final = joint_engine(workflow.project, agent)
    result = await final.start()
    assert result['data']['outcome'] == 'DELIVERED' and agent.implementations == implementations
    assert final.store.get(rid, 'rounds/C')['round'] == 3
    assert final.store.get(rid, permit_key)['phase'] == 'completed'
    assert final.store.get(rid, 'develop/task/C')['candidate']['id'] == record['input']['candidate']['id']


async def test_failed_recheck_preserves_both_failures_without_edit_permission(tmp_path, monkeypatch):
    workflow, rid, plan, base, agent, key, record = await paused_at_joint_recheck(tmp_path, monkeypatch)
    resumed = joint_engine(workflow.project, agent)
    permit_key = record['input']['permit']
    before = {name: resumed.store.get(rid, name) for name in ('develop/task/P', 'develop/task/C', 'develop/done')}
    original, respond = resumed.verifier._check, agent._respond
    async def fail_check(command, *args, **kwargs):
        result = await original(command, *args, **kwargs)
        pending = resumed.store.get(rid, key + '/candidate', {})
        if command.argv == COMPILE.argv and pending.get('task_observations', {}).get('C', {}).get('phase') == 'checking':
            # Inject a controller-side observation failure after real execution,
            # before the batch and review consumer freeze that same result.
            result = result.model_copy(update={'exit_code': 1,
                'failure_reasons': [*result.failure_reasons, 'controlled_fixture_failure']})
        return result
    async def stop_diagnosis(stage, *args, **kwargs):
        if stage == 'recovery_diagnosis':
            raise asyncio.CancelledError()
        return await respond(stage, *args, **kwargs)
    monkeypatch.setattr(resumed.verifier, '_check', fail_check)
    monkeypatch.setattr(agent, '_respond', stop_diagnosis)
    with pytest.raises(asyncio.CancelledError):
        await resumed.start()
    assert {name: resumed.store.get(rid, name) for name in before} == before
    consumer = resumed.store.get(rid, key + '/candidate')
    assert consumer['phase'] == 'rejected' and not consumer.get('commit')
    assert any(check['exit_code'] for check in consumer['task_observations']['C']['checks'])
    permit = resumed.store.get(rid, permit_key)
    assert permit['phase'] == 'completed' and permit['outcome']['status'] == 'rejected'
    assert all(value['status'] == 'not_accepted' for value in permit['outcome']['tasks'].values())
    assert resumed.store.get(rid, 'task_state/P')['evidence'] == 'stale'
    assert resumed.store.get(rid, 'rounds/C')['round'] == 3 and agent.implementations == ['P', 'C', 'C', 'C']
    assert not resumed.recovery_policy.task_authorized(rid, {'recovery_permit': permit_key}, plan.tasks[1])
