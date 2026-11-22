"""Ordinary repaired task route reaches an independent readonly review."""
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_initial_repair_environment_runtime import managed_runtime_fixture

from auto_agents_2 import candidate_initial_review as review
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.workspace import CandidateGit, git


@pytest.mark.parametrize('drift', [False, True])
async def test_initial_repair_runs_the_actual_independent_readonly_review_once(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch))
    store, candidates = workflow.store, workflow.authoring.candidates
    origin = store.task_origin_state(rid)
    context = {'specification': {}}
    key = owner + '/independent-review'
    called = []
    invoke = workflow.agent.invoke

    async def role(stage, request, schema, work, run, operation, fresh=False, *, access=None):
        if request.get('review_kind') == 'implementation':
            assert stage == 'review' and run == rid and fresh
            assert work == Path(ref.source) and access is not None and access.mode == 'read_only'
            assert access.purpose == 'implementation_review' and access.candidate == ref
            assert request['verification_observation']
            assert any(row['report_status'] == 'valid' for row in request['checks'])
            called.append(operation)
            return schema.model_validate(authority_review(request, approved=True).model_dump())
        return await invoke(stage, request, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(workflow.agent, 'invoke', role)
    if drift:
        storage = workflow._storage_boundary

        async def storage_drift(run, phase, **kwargs):
            result = await storage(run, phase, **kwargs)
            if phase == 'provider' and review._scope.get() is not None:
                store.checkpoint(rid, 'rounds/foreign-review-budget', {'round': 7, 'stalled': 2})
            return result

        monkeypatch.setattr(workflow, '_storage_boundary', storage_drift)
        with pytest.raises(StateConflict, match='round afterimage'):
            await workflow._task(rid, task, base, plan, context)
        assert called == [] and store.get(rid, key + '/input') is not None
        assert store.get(rid, key + '/launch') is None and store.get(rid, key + '/result') is None
        assert store.get(rid, 'develop/task/T1') == saved
        assert store.get(rid, owner + '/terminal-success') is None
    else:
        target = git(workflow.project, 'rev-parse', 'HEAD')
        real_commit = CandidateGit.commit
        recorded = []

        def interrupt(git_controller, intent):
            recorded.append(real_commit(git_controller, intent))
            raise InterruptedError('injected transport loss after actual private ref CAS')

        monkeypatch.setattr(CandidateGit, 'commit', interrupt)
        with pytest.raises(InterruptedError, match='after actual private ref CAS'):
            await workflow._task(rid, task, base, plan, context)
        data = candidates.record(ref)
        acceptance = candidates.artifacts.json(data['acceptance'])
        assert data['status'] == 'ACCEPTED' and acceptance['seal'] == ref.seal and not data.get('commit')
        assert {'formal_checks', 'implementation_review'} <= acceptance['gates'].keys()
        assert candidates.artifacts.json(acceptance['metadata'])['output_protocol'] == 'workspace-files-v1'
        with pytest.raises(StateConflict, match='writer admission'):
            candidates.retain_gate(ref, 'implementation_review', [data['acceptance']], passed=True)
        assert data['commit_intent']['parents'] == [base] and recorded
        private_ref = data['commit_intent']['ref']
        assert git(workflow.project, 'rev-parse', private_ref) == recorded[0]
        assert git(workflow.project, 'rev-parse', 'HEAD') == target
        with pytest.raises(StateConflict, match='exact owned private Git handoff'):
            workflow.workspaces.accept_candidate(candidates, ref, data['acceptance'], 'unowned')
        result = store.get(rid, key + '/result')
        assert result['review']['approved'] is True and called == [store.get(rid, key + '/launch')['operation']]
        assert result['invocation'] == store.get(rid, 'invocation/' + called[0])

        async def forbidden(*args, **kwargs):
            pytest.fail('Completed repair must not repeat the author, checks, runtime or readonly reviewer')

        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
        monkeypatch.setattr(workflow, '_run_checks', forbidden)
        monkeypatch.setattr(workflow.environments, '_command', forbidden)
        def forbid_git(*args, **kwargs):
            pytest.fail('An exact already-published private Git ref must be observed, not rerun')

        monkeypatch.setattr(CandidateGit, 'commit', forbid_git)
        assert await workflow._task(rid, task, base, plan, context) == recorded[0]
        assert store.get(rid, key + '/result') == result
        assert candidates.record(ref) == {**data, 'status': 'COMMITTED', 'commit': recorded[0]}
        accepted = store.get(rid, 'develop/task/T1')
        checked = store.get(rid, owner + '/formal-checks/result')
        assert accepted == {**saved, 'checks': checked['checks'], 'review': result['review'],
                            'phase': 'accepted', 'commit': recorded[0]}
        terminal = store.get(rid, owner + '/terminal-success')
        assert terminal['updates']['develop/task/T1'] == accepted
        assert store.get(rid, 'task_state/T1')['evidence'] == 'valid'
        permit_key, cycle_key = (record['inputs'][name] for name in ('permit_key', 'cycle_key'))
        permit, cycle = store.get(rid, permit_key), store.get(rid, cycle_key)
        assert permit['phase'] == cycle['phase'] == 'completed'
        assert permit['outcome']['tasks']['T1']['commit'] == recorded[0]
        assert cycle['outcomes'] == permit['outcome']
        assert store.get(rid, 'develop/review-evidence/T1')['phase'] == 'consumed'
        assert store.task_origin_state(rid)['budgets']['T1']['round'] == origin['budgets']['T1']['round']
        assert store.get(rid, 'automation/progress/T1')['last']
        assert await workflow._task(rid, task, base, plan, context) == recorded[0]
        assert store.get(rid, owner + '/terminal-success') == terminal
        assert git(workflow.project, 'rev-parse', 'HEAD') == target
    assert bool(candidates.record(ref).get('acceptance')) is (not drift)
    assert candidates.record(failed_ref) == failed_candidate
    assert log.read_text().splitlines() == ['old', 'new']


@pytest.mark.parametrize('mode', ['formal_failure', 'review_rejection'])
async def test_initial_repair_unpassed_task_records_only_exact_terminal_failure(tmp_path, monkeypatch, mode):
    workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch, mode))
    store, candidates = workflow.store, workflow.authoring.candidates
    context = {'specification': {}}
    origin = store.task_origin_state(rid)
    approvals = []
    current = workflow.agent.invoke

    async def reject(stage, request, schema, work, run, operation, fresh=False, *, access=None):
        if request.get('review_kind') == 'implementation':
            assert access.mode == 'read_only' and access.candidate == ref
            approvals.append(operation)
            return schema.model_validate(authority_review(request, approved=False).model_dump())
        return await current(stage, request, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(workflow.agent, 'invoke', reject)
    with pytest.raises(RecoveryNeeded) as first:
        await workflow._task(rid, task, base, plan, context)
    checked = store.get(rid, owner + '/formal-checks/result')
    assert checked['passed'] is (mode == 'review_rejection')
    assert len(approvals) == (1 if mode == 'review_rejection' else 0)
    assert first.value.failure.kind == ('review' if approvals else 'checks')
    terminal = store.get(rid, owner + '/terminal-failure')
    assert terminal['failure'] == first.value.failure.model_dump()
    assert store.get(rid, owner + '/terminal-success') is None
    rejected = store.get(rid, 'develop/task/T1')
    assert terminal['updates']['develop/task/T1'] == rejected
    assert rejected['phase'] == 'rejected' and not rejected.get('commit')
    assert rejected['candidate'] == saved['candidate'] and rejected['checks'] == checked['checks']
    permit_key, cycle_key = (record['inputs'][name] for name in ('permit_key', 'cycle_key'))
    permit, cycle = store.get(rid, permit_key), store.get(rid, cycle_key)
    assert permit['phase'] == cycle['phase'] == 'completed'
    assert permit['outcome']['tasks']['T1']['status'] == 'failed' and cycle['outcomes'] == permit['outcome']
    assert store.get(rid, 'develop/review-evidence/T1')['phase'] == 'consumed'
    assert store.task_origin_state(rid)['budgets']['T1']['round'] == origin['budgets']['T1']['round']
    assert not candidates.record(ref).get('acceptance') and not candidates.record(ref).get('commit_intent')
    assert candidates.record(failed_ref) == failed_candidate

    async def forbid(*args, **kwargs):
        pytest.fail('An exact terminal failure is evidence, not authority to repeat the task or any command')

    monkeypatch.setattr(workflow.agent, 'invoke', forbid)
    monkeypatch.setattr(workflow.environments, '_command', forbid)
    monkeypatch.setattr(workflow, '_run_checks', forbid)
    with pytest.raises(RecoveryNeeded) as again:
        await workflow._task(rid, task, base, plan, context)
    assert again.value.failure == first.value.failure
    assert store.get(rid, owner + '/terminal-failure') == terminal
    assert log.read_text().splitlines() == ['old', 'new']


async def test_initial_repair_scheduler_reconciles_actual_git_integration_before_done(tmp_path, monkeypatch):
    """The existing develop loop must consume, not repeat, an accepted repair."""
    import asyncio

    from auto_agents_2.engine import WorkflowEngine

    workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch))
    store = workflow.store
    integration = workflow.workspaces.allocate(rid, 'integration', base)
    original_integrate = workflow.workspaces.integrate
    cuts = []

    def cut_after_git(target, commit):
        assert target == integration and git(target, 'rev-parse', 'HEAD') == base
        original_integrate(target, commit)
        assert workflow.workspaces.is_ancestor(commit, git(target, 'rev-parse', 'HEAD'))
        cuts.append(commit)
        raise asyncio.CancelledError('Synthetic interruption after actual accepted Git merge, before done')

    with monkeypatch.context() as cut:
        cut.setattr(workflow.workspaces, 'integrate', cut_after_git)
        with pytest.raises(asyncio.CancelledError):
            await workflow._develop(rid, integration, plan, {'specification': {}})

    terminal = store.get(rid, owner + '/terminal-success')
    task_slot = 'develop/task/' + task.id
    assert terminal['updates'][task_slot] == store.get(rid, task_slot)
    assert cuts == [store.get(rid, task_slot)['commit']] and not store.get(rid, 'develop/done')
    integrated = git(integration, 'rev-parse', 'HEAD')
    assert integrated != base and log.read_text().splitlines() == ['old', 'new']

    async def no_worker(*args, **kwargs):
        pytest.fail('Restart must use the already accepted source, never another provider or managed child')

    restart = WorkflowEngine(workflow.project, agent=workflow.agent, sandbox=workflow.sandbox)
    monkeypatch.setattr(restart.agent, 'invoke', no_worker)
    monkeypatch.setattr(restart.environments, '_command', no_worker)
    monkeypatch.setattr(restart, '_run_checks', no_worker)
    await restart._develop(rid, integration, plan, {'specification': {}})

    assert store.get(rid, 'develop/done') == [task.id]
    assert git(integration, 'rev-parse', 'HEAD') == integrated
    assert git(integration, 'status', '--porcelain') == ''
    assert store.get(rid, owner + '/terminal-success') == terminal
    assert restart.authoring.candidates.record(failed_ref) == failed_candidate
    assert log.read_text().splitlines() == ['old', 'new']
