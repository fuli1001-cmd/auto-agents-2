"""Original author input stays intact while accepted dependencies advance."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_task import fixture

from auto_agents_2.faults import StateConflict
from auto_agents_2.task_pending_baseline import reserve


async def pending(tmp_path, monkeypatch, *, shape=None):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch)
    if shape:
        invoke = agent.invoke
        async def shaped(stage, context, schema, workspace, *args, **kwargs):
            result = await invoke(stage, context, schema, workspace, *args, **kwargs)
            if stage == 'implement':
                if shape == 'empty':
                    (workspace / 'tests/empty/nested').mkdir(parents=True)
                else:
                    (workspace / 'part.py').chmod(0o600)
            return result
        monkeypatch.setattr(agent, 'invoke', shaped)
    environment = workflow._candidate_environment
    async def cut(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(workflow, '_candidate_environment', cut)
    from auto_agents_2.recovery import RecoveryNeeded
    with pytest.raises(RecoveryNeeded if shape else asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    monkeypatch.setattr(workflow, '_candidate_environment', environment)
    saved = workflow.store.get(rid, 'develop/task/' + task.id)
    work = workflow.store.root / 'worktrees' / rid / 'integration'
    (work / 'dependency.py').write_text('accepted = 1\n')
    incoming = workflow.workspaces.checkpoint(work, f'refs/aa2/{rid}/dependency', 'fixture accepted dependency')
    return workflow, rid, incoming, task, plan, saved, agent, prepared


@pytest.mark.parametrize('damage', [None, 'consumer', 'source', 'budget', 'environment'])
async def test_pending_baseline_reservation_is_exact_and_idempotent(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    key, record = reserve(workflow, rid, task, base, plan, saved, saved['contracts'])
    before_calls, origins = deepcopy(agent.calls), workflow.store.task_origin_state(rid)
    if damage == 'consumer':
        workflow.store.checkpoint(rid, 'develop/task/' + task.id, {**saved, 'request': {'replacement': True}})
    elif damage == 'source':
        Path(saved['workspace'], 'operator.txt').write_text('preserve user change')
    elif damage == 'budget':
        workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
    elif damage == 'environment':
        workflow.store.checkpoint(rid, 'candidate-environment/' + saved['candidate']['id'], {'status': 'started'})
    if damage:
        with pytest.raises(StateConflict):
            reserve(workflow, rid, task, base, plan, saved, saved['contracts'])
    else:
        assert reserve(workflow, rid, task, base, plan, saved, saved['contracts']) == (key, record)
        assert workflow.store.task_origin_state(rid) == origins
    assert workflow.store.get(rid, key) == record
    assert agent.calls == before_calls and not prepared
    assert not workflow.store.get(rid, 'develop/task/' + task.id).get('commit')


async def test_pending_baseline_runs_fresh_gates_without_author_or_round(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    from auto_agents_2.candidate_workspace import CandidateRef
    parent = CandidateRef.model_validate(saved['candidate'])
    old_record = workflow.authoring.candidates.record(parent)
    origins = workflow.store.task_origin_state(rid)
    commit = await workflow._task(rid, task, base, plan, {'specification': {}})
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    assert current['commit'] == commit and current['phase'] == 'accepted'
    assert current['candidate']['id'] != parent.id and current['previous_evidence'] == saved
    assert workflow.authoring.candidates.record(parent) == old_record
    workflow.authoring.candidates.verify_seal(parent, parent.seal)
    assert [c[0] for c in agent.calls].count('implement') == 1
    assert workflow.store.task_origin_state(rid) == origins
    assert prepared == [current['workspace']]
    assert Path(current['workspace'], 'dependency.py').read_text() == 'accepted = 1\n'
    assert not current.get('recovery_permit')
    data = workflow.authoring.candidates.record(CandidateRef.model_validate(current['candidate']))
    assert 'writer' not in data and data['spec']['purpose'] == 'task_pending_baseline'
    assert set(data['gates']) >= {'formal_checks', 'implementation_review'}


@pytest.mark.parametrize('boundary', ['merge', 'create', 'initialize', 'accept'])
async def test_pending_baseline_reconciles_known_boundary_without_replay(tmp_path, monkeypatch, boundary):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    owner = workflow.workspaces if boundary == 'merge' else candidates
    method = {'merge': 'merge_candidate_trees', 'create': 'create',
              'initialize': 'initialize_recheck', 'accept': 'accept'}[boundary]
    original = getattr(owner, method)
    calls = []
    def cut(*args, **kwargs):
        result = original(*args, **kwargs)
        calls.append(result)
        raise asyncio.CancelledError('completed ' + boundary)
    monkeypatch.setattr(owner, method, cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    def no_repeat(*args, **kwargs):
        raise AssertionError('must adopt the exact completed ' + boundary)
    monkeypatch.setattr(owner, method, no_repeat)
    commit = await workflow._task(rid, task, base, plan, {'specification': {}})
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    assert current['commit'] == commit and len(calls) == 1
    assert [c[0] for c in agent.calls].count('implement') == 1
    assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1
    assert len(prepared) == 1
    assert current['previous_evidence'] == saved


@pytest.mark.parametrize('damage', ['budget', 'integration', 'consumer'])
async def test_pending_baseline_final_consumer_cas_preserves_concurrent_change(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, _ = await pending(tmp_path, monkeypatch)
    from auto_agents_2.review_evidence import ReviewEvidence
    complete = ReviewEvidence.complete
    changed = []
    def intercept(self, run, key, checks, **kwargs):
        if (kwargs.get('updates') or {}).get('develop/task/' + task.id, {}).get('pending_baseline'):
            if damage == 'budget':
                workflow.store.checkpoint(rid, 'rounds/concurrent-origin', {'round': 5})
            elif damage == 'integration':
                Path(workflow.store.root, 'worktrees', rid, 'integration', 'operator.txt').write_text('keep user bytes')
            else:
                value = workflow.store.get(rid, 'develop/task/' + task.id)
                workflow.store.checkpoint(rid, 'develop/task/' + task.id, {**value, 'request': {'newer': True}})
            changed.append(workflow.store.get(rid, 'develop/task/' + task.id))
        return complete(self, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', intercept)
    with pytest.raises(StateConflict):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert changed and workflow.store.get(rid, 'develop/task/' + task.id) == changed[0]
    assert not changed[0].get('commit') and changed[0]['phase'] != 'accepted'
    assert [c[0] for c in agent.calls].count('implement') == 1
    assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1
    if damage == 'integration':
        assert Path(workflow.store.root, 'worktrees', rid, 'integration', 'operator.txt').read_text() == 'keep user bytes'


@pytest.mark.parametrize('damage', [None, 'invocation', 'environment', 'progress'])
async def test_pending_baseline_completed_replay_verifies_retained_producers(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    commit = await workflow._task(rid, task, base, plan, {'specification': {}})
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    result = workflow.store.get(rid, current['pending_baseline'] + '/result')
    calls = deepcopy(agent.calls)
    if damage:
        if damage == 'invocation':
            name = next(key for key in result['producers'] if key.startswith('invocation/'))
        elif damage == 'environment':
            name = next(key for key in result['producers'] if key.startswith('candidate-environment/'))
        else:
            name = 'automation/progress/' + (task.origin_id or task.id)
        replacement = {**workflow.store.get(rid, name), 'concurrent': True}
        workflow.store.checkpoint(rid, name, replacement)
        with pytest.raises(StateConflict):
            await workflow._task(rid, task, base, plan, {'specification': {}})
        assert workflow.store.get(rid, name) == replacement
    else:
        assert await workflow._task(rid, task, base, plan, {'specification': {}}) == commit
    assert agent.calls == calls and len(prepared) == 1


@pytest.mark.parametrize('damage', ['rejected', 'permit', 'environment', 'cleanup', 'revision', 'status', 'context'])
async def test_pending_baseline_never_admits_recovery_or_unfinished_writer(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    from auto_agents_2.candidate_workspace import CandidateRef
    ref = CandidateRef.model_validate(saved['candidate'])
    if damage == 'rejected':
        saved['phase'] = 'rejected'
    elif damage == 'permit':
        saved['recovery_permit'] = 'recovery/permits/unrelated'
    elif damage == 'environment':
        workflow.store.checkpoint(rid, 'candidate-environment/' + ref.id, {'status': 'started'})
    elif damage == 'context':
        saved['request'] = {**saved['request'], 'different_input': True}
    else:
        data = workflow.authoring.candidates.record(ref)
        if damage == 'cleanup':
            data['writer']['status'] = 'unknown'
        elif damage == 'status':
            data['status'] = 'PRECHECKED'
        else:
            data['spec']['revision'] = '999'
        workflow.store.checkpoint(rid, workflow.authoring.candidates._key(ref.id), data)
    workflow.store.checkpoint(rid, 'develop/task/' + task.id, saved)
    before = workflow.store.task_origin_state(rid)
    with pytest.raises(StateConflict):
        reserve(workflow, rid, task, base, plan, saved, saved['contracts'])
    assert workflow.store.task_origin_state(rid) == before and not prepared
    assert [c[0] for c in agent.calls].count('implement') == 1


@pytest.mark.parametrize('conflict', [False, True])
async def test_pending_baseline_conflict_or_unknown_merge_never_retries_writer(tmp_path, monkeypatch, conflict):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    if conflict:
        work = workflow.store.root / 'worktrees' / rid / 'integration'
        (work / 'part.py').write_text('upstream = 99\n')
        base = workflow.workspaces.checkpoint(work, f'refs/aa2/{rid}/conflict', 'conflicting accepted dependency fixture')
    else:
        def unknown(*args, **kwargs):
            raise asyncio.CancelledError('unknown merge')
        monkeypatch.setattr(workflow.workspaces, 'merge_candidate_trees', unknown)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, task, base, plan, {'specification': {}})
    with pytest.raises(StateConflict, match='conflict|unknown'):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert [c[0] for c in agent.calls].count('implement') == 1 and not prepared
    assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1


async def refused_pending(tmp_path, monkeypatch, kind, cut):
    from authority_review_fixtures import authority_review

    from auto_agents_2.recovery import RecoveryNeeded
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    if kind == 'checks':
        work = workflow.store.root / 'worktrees' / rid / 'integration'
        (work / 'tests').mkdir(exist_ok=True)
        (work / 'tests/test_dependency.py').write_text('def test_dependency(): assert False\n')
        base = workflow.workspaces.checkpoint(work, f'refs/aa2/{rid}/broken-dependency', 'fixture failing dependency')
    else:
        invoke = agent.invoke
        async def refused(stage, context, *args, **kwargs):
            result = await invoke(stage, context, *args, **kwargs)
            if context.get('review_kind') == 'implementation':
                return authority_review(context, approved=False, summary='actual independent fixture refusal')
            return result
        monkeypatch.setattr(agent, 'invoke', refused)
    observe = workflow.convergence.observe
    if cut:
        def interrupted(*args, **kwargs):
            result = observe(*args, **kwargs)
            if kwargs.get('receipt_context', {}).get('pending_baseline_failure'):
                raise asyncio.CancelledError('atomic refusal already published')
            return result
        monkeypatch.setattr(workflow.convergence, 'observe', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, task, base, plan, {'specification': {}})
        monkeypatch.setattr(workflow.convergence, 'observe', observe)
    else:
        with pytest.raises(RecoveryNeeded):
            await workflow._task(rid, task, base, plan, {'specification': {}})
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    assert current['phase'] == 'rejected' and current['pending_baseline_failure']['kind'] == kind
    calls, origins = deepcopy(agent.calls), workflow.store.task_origin_state(rid)
    with pytest.raises(RecoveryNeeded) as caught:
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert caught.value.failure.model_dump() == current['pending_baseline_failure']
    assert workflow.store.task_origin_state(rid) == origins
    assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1
    assert agent.calls == calls and len(prepared) == 1
    assert not current.get('commit') and not current.get('recovery_permit')
    return workflow, rid, base, task, plan, agent, prepared, current


@pytest.mark.parametrize('kind,cut', [('checks', False), ('review', False), ('review', True)])
async def test_pending_baseline_real_refusal_is_durable_and_never_rechecks(tmp_path, monkeypatch, kind, cut):
    await refused_pending(tmp_path, monkeypatch, kind, cut)


@pytest.mark.parametrize('damage', ['checks', 'review', 'source_hash'])
async def test_pending_baseline_acceptance_restart_rejects_consumer_evidence_swap(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    accept = workflow.authoring.candidates.accept
    def cut(*args, **kwargs):
        accept(*args, **kwargs)
        raise asyncio.CancelledError('accepted source before task publication')
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    if damage == 'checks':
        current['checks'][0]['exit_code'] = 43
    elif damage == 'review':
        current['review']['summary'] = 'a different review'
    else:
        current['source_hash'] = '0' * 64
    workflow.store.checkpoint(rid, 'develop/task/' + task.id, current)
    calls = deepcopy(agent.calls)
    with pytest.raises(StateConflict):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert workflow.store.get(rid, 'develop/task/' + task.id) == current
    assert agent.calls == calls and len(prepared) == 1 and not current.get('commit')


@pytest.mark.parametrize('damage', ['reserved', 'missing_ref'])
async def test_pending_baseline_creation_adopts_only_complete_known_records(tmp_path, monkeypatch, damage):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    create = candidates.create
    captured = []
    def interrupted(*args, **kwargs):
        ref = create(*args, **kwargs)
        captured.append(ref)
        raise asyncio.CancelledError('created before consumer checkpoint')
    monkeypatch.setattr(candidates, 'create', interrupted)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    data = candidates.record(captured[0])
    if damage == 'reserved':
        data['status'] = 'RESERVED'
    else:
        data.pop('ref')
    workflow.store.checkpoint(rid, candidates._key(captured[0].id), data)
    with pytest.raises(StateConflict, match='creation outcome unknown'):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert len(captured) == 1 and not prepared
    assert workflow.store.get(rid, candidates._key(captured[0].id)) == data
    assert [c[0] for c in agent.calls].count('implement') == 1


@pytest.mark.parametrize('shape', ['empty', 'mode'])
async def test_pending_baseline_refuses_unrepresentable_git_metadata_without_loss(tmp_path, monkeypatch, shape):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch, shape=shape)
    from auto_agents_2.candidate_workspace import CandidateRef
    ref = CandidateRef.model_validate(saved['candidate'])
    before = workflow.authoring.candidates.record(ref)
    assert saved['phase'] == 'rejected' and 'Git' in saved['candidate_error']
    with pytest.raises(StateConflict, match='exact cleaned unfinished'):
        reserve(workflow, rid, task, base, plan, saved, saved['contracts'])
    workflow.authoring.candidates.verify_seal(ref, ref.seal)
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert not prepared and [c[0] for c in agent.calls].count('implement') == 1


@pytest.mark.parametrize('damage', ['missing', 'replaced'])
async def test_pending_baseline_failed_replay_requires_atomic_progress_receipt(tmp_path, monkeypatch, damage):
    from auto_agents_2.util import digest
    workflow, rid, base, task, plan, agent, prepared, saved = await refused_pending(tmp_path, monkeypatch, 'review', False)
    key = 'automation/observations/' + task.id + '/' + digest(['pending-baseline', saved['pending_baseline']])
    original = workflow.store.get(rid, key)
    assert original['budget_before'] == original['budget_after']
    replacement = None if damage == 'missing' else {**original, 'replaced': True}
    workflow.store.checkpoint(rid, key, replacement)
    calls, origins = deepcopy(agent.calls), workflow.store.task_origin_state(rid)
    with pytest.raises(StateConflict, match='atomic progress receipt'):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    assert workflow.store.get(rid, key) == replacement
    assert workflow.store.get(rid, 'develop/task/' + task.id) == saved
    assert workflow.store.task_origin_state(rid) == origins
    assert agent.calls == calls and len(prepared) == 1


async def test_pending_baseline_success_before_progress_remains_recoverable(tmp_path, monkeypatch):
    workflow, rid, base, task, plan, saved, agent, prepared = await pending(tmp_path, monkeypatch)
    progress = workflow._task_progress
    def cut(run, current_task, consumer, **kwargs):
        if consumer.get('pending_baseline') and kwargs.get('approved'):
            raise asyncio.CancelledError('success consumer published before progress')
        return progress(run, current_task, consumer, **kwargs)
    monkeypatch.setattr(workflow, '_task_progress', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, base, plan, {'specification': {}})
    monkeypatch.setattr(workflow, '_task_progress', progress)
    current = workflow.store.get(rid, 'develop/task/' + task.id)
    calls = deepcopy(agent.calls)
    assert await workflow._task(rid, task, base, plan, {'specification': {}}) == current['commit']
    assert agent.calls == calls and len(prepared) == 1
