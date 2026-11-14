"""Historical inputs for dispatch tests, consumed by the current controller.

These are literal old response records. No new author invocation, candidate
protocol conversion, historical approval, or recovery permission is fabricated.
"""
import asyncio

from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.evidence import invocation_identity
from auto_agents_2.models import ImplementationResult, PlanResult
from auto_agents_2.util import digest
from auto_agents_2.workspace import prepare_changes, prepared_before_hash, tree_hash


async def admitted_plan(workflow, agent, project, monkeypatch):
    request = project.parent / 'legacy-request.md'
    request.write_text('Add two numbers')
    rid = workflow.store.admit(str(request), workflow.config.load().model_dump(mode='json'),
                              original_project=project)['id']
    base = workflow.workspaces.committed_baseline(rid, 'main')
    workflow.store.checkpoint(rid, 'baseline', base)
    workflow.store.update(rid, target_branch='main')

    async def persisted_plan(run, work, context, *args):
        assert run == rid and workflow.store.get(rid, 'candidate/plan') is None
        plan = await agent._respond('plan', context, PlanResult, work, rid, 'plan')
        raw = plan.model_dump()
        assert 'output_protocol' not in raw
        workflow.store.checkpoints(rid, {
            'candidate/plan': {'document': raw},
            'invocation/plan': {'identity': invocation_identity('plan', context, PlanResult,
                work, workflow.config.load(), tree_hash(work)), 'result': raw}})
        raise asyncio.CancelledError('Historical plan persisted before any new planner dispatch')

    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_candidate_plan', persisted_plan)
        with_cancel = False
        try:
            await workflow.start(run_id=rid)
        except asyncio.CancelledError:
            with_cancel = True
        assert with_cancel
    async def before_task(*args, **kwargs):
        raise asyncio.CancelledError('Historical plan independently accepted before task execution')
    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_task', before_task)
        try:
            await workflow.start(run_id=rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Task entry was not reached')
    assert workflow.store.run(rid)['status'] == 'PAUSED'
    assert workflow.store.get(rid, 'skills/policy') is None
    assert workflow.authority.accepted(rid, 'plan', workflow.store.get(rid, 'plan'))
    return rid


async def persist_first_task(workflow, agent, rid, task, base, plan, context):
    """Freeze an untouched round-one response and its full original task input."""
    key = 'develop/task/' + task.id
    assert not workflow.store.get(rid, key)
    assert not workflow.store.get(rid, 'rounds/' + task.id)
    work = workflow.workspaces.allocate(rid, task.id + '-p0', base)
    workflow.resources.hold(work, 'Historical dispatch fixture retains its original task source', rid)
    original = {**context, 'task': task.model_dump(),
                'verification_contract': workflow._verification_contract(task.checks)}
    proposal = await agent._respond('implement', original, ImplementationResult, work, rid, key)
    raw, source = proposal.model_dump(), tree_hash(work)
    call = {'identity': invocation_identity('implement', original, ImplementationResult,
        work, workflow.config.load(), source), 'result': raw}
    saved = {'phase': 'implementing', 'workspace': str(work), 'source_hash': source,
             'implementation': raw,
             'patch': prepare_changes(work, proposal.changes, task.allowed_paths, protected=False)}
    prepared = ContextPlanner(workflow.artifacts).prepare('implement', original, work, key, run_id=rid)
    workflow.store.checkpoints(rid, {key: saved, 'invocation/' + key: call,
        'presentation/' + key + '/' + call['identity']: {
            'identity': call['identity'], 'artifact': workflow.artifacts.put(prepared.record(), 'prepared_context')},
        'rounds/' + task.id: {'round': 1, 'stalled': 0, 'failure': ''},
        'task_state/' + task.id: {'version': 1, 'revision': 1,
                                'implementation': 'in_progress', 'evidence': 'absent'}})
    return saved, call


async def persist_repair_task(workflow, agent, rid, task, base, plan, context):
    """An old completed repair response, under a genuinely dispatched permit."""
    key = 'develop/task/' + task.id
    previous = workflow.store.get(rid, key)
    assert previous['phase'] == 'rejected' and not previous.get('output_protocol')
    assert not any(name in previous for name in ('candidate', 'parent_candidate', 'output_protocol'))
    with workflow.store.connect() as db:
        assert not any(row.get('spec', {}).get('task') == task.id for _, row in
                       workflow.store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/'))
    assert workflow.recovery_policy.task_authorized(rid, previous, task)
    permit = workflow.recovery_policy.validate_consumption(rid, previous['recovery_permit'], expected={'repair'})
    assert permit['phase'] == 'started' and task.id not in permit['outcome']['tasks']
    assert task.id in permit['action']['task_ids'] and task.id in permit['outcome']['expected_tasks']
    assert permit['plan_hash'] == digest(plan.model_dump())
    assert permit['authority_sources'] == workflow.authority.identity(rid)
    counters = workflow.store.get(rid, 'rounds/' + task.id)
    state = workflow.store.get(rid, 'task_state/' + task.id)
    round_number = counters['round'] + 1
    work = workflow.workspaces.allocate(rid, f'{task.id}-historical-r{round_number}', base)
    original = {**context, 'task': task.model_dump(), 'feedback': previous.get('feedback', {}),
                'verification_contract': workflow._verification_contract(task.checks)}
    proposal = await agent._respond('implement', original, ImplementationResult, work, rid, key)
    source, raw = tree_hash(work), proposal.model_dump()
    call = {'identity': invocation_identity('implement', original, ImplementationResult,
        work, workflow.config.load(), source), 'result': raw}
    saved = {'phase': 'implementing', 'workspace': str(work), 'source_hash': source,
        'authority_sources': workflow.authority.identity(rid), 'revision': state['revision'],
        'recovery_permit': previous['recovery_permit'], 'feedback': previous.get('feedback', {}),
        'observation_id': ['implementation', task.origin_id or task.id, round_number],
        'implementation': raw, 'patch': prepare_changes(work, proposal.changes, task.allowed_paths, protected=False)}
    assert prepared_before_hash(work, saved['patch']) == source == permit['source_hash']
    prepared = ContextPlanner(workflow.artifacts).prepare('implement', original, work, key, run_id=rid)
    workflow.store.checkpoints(rid, {key: saved, 'invocation/' + key: call,
        'presentation/' + key + '/' + call['identity']: {
            'identity': call['identity'], 'artifact': workflow.artifacts.put(prepared.record(), 'prepared_context')},
        'rounds/' + task.id: {**counters, 'round': round_number},
        'task_state/' + task.id: {**state, 'implementation': 'in_progress'}})
    return saved, call


async def freeze_next_legacy_repair(workflow, rid, agent, monkeypatch):
    """Persist the next old response against the actual dispatched task input."""
    captured = {}
    task_entry = workflow._task
    async def before_task(run, task, base, plan, context):
        if task.id == 'C':
            captured.update(run=run, task=task, base=base, plan=plan, context=context)
            raise asyncio.CancelledError('Historical response boundary, before a native writer')
        return await task_entry(run, task, base, plan, context)
    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_task', before_task)
        try:
            await workflow.start(run_id=rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Dispatched historical task was not reached')
    assert captured['run'] == rid
    return await persist_repair_task(workflow, agent, rid, captured['task'],
        captured['base'], captured['plan'], captured['context'])


async def freeze_legacy_readme(workflow, rid, agent, monkeypatch):
    """Freeze old response bytes at the actual normalized controller call boundary."""
    from auto_agents_2.candidate_final import CandidateFinal
    from auto_agents_2.models import DocumentResult
    invoke_once = workflow._invoke_once
    frozen = []
    async def persist(stage, context, schema, work, run, operation, fresh=False, **kwargs):
        if stage != 'readme':
            return await invoke_once(stage, context, schema, work, run, operation, fresh, **kwargs)
        assert schema is DocumentResult and kwargs.get('_persisted_only')
        assert run == rid and operation == 'readme'
        old = workflow.store.get(rid, 'invocation/readme')
        if old:
            with workflow.store.connect() as db:
                wire = workflow.store.checkpoint_wire_bytes_db(db, rid, 'invocation/readme')
            workflow.store.checkpoint(rid, 'fixture/old-readme-wire/' + digest(old),
                                      workflow.artifacts.put(wire, 'historical_fixture_invocation'))
        proposal = await agent._respond(stage, context, schema, work, run, operation, fresh)
        call = {'identity': invocation_identity(stage, context, schema, work,
            workflow.config.load(), tree_hash(work)), 'result': proposal.model_dump(),
            'artifact': workflow.artifacts.put(proposal.model_dump(), 'readme')}
        workflow.store.checkpoint(rid, 'invocation/readme', call)
        frozen.append(call)
        raise asyncio.CancelledError('Exact historical README response persisted; ordinary resume must consume it')
    async def before_candidate(service, run, work, plan, context, *args, **kwargs):
        assert service.engine is workflow and not workflow.store.get(rid, 'candidate/readme')
        return await workflow._invoke('readme', {**context, 'project': workflow.contexts.build(work)},
            DocumentResult, work, run, 'readme', _persisted_only=True)
    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_invoke_once', persist)
        patch.setattr(CandidateFinal, 'execute', before_candidate)
        try:
            await workflow.start(run_id=rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Historical README persistence boundary was not reached')
    assert len(frozen) == 1
    return frozen[0]


async def paused_legacy_repair(tmp_path, monkeypatch, *, incomplete=None):
    from plan_proposal_fixtures import freeze_legacy_author
    from test_dispatched_repair_order import RepairOrderAgent, joint_engine

    from auto_agents_2.models import parse_plan
    from auto_agents_2.plan_candidates import PlanCandidates
    from auto_agents_2.recovery import FailureRecord, RecoveryNeeded
    from auto_agents_2.task_repair_order import dispatched_repair
    from auto_agents_2.workspace import git

    project = tmp_path / 'project'
    project.mkdir()
    agent = RepairOrderAgent()
    workflow = joint_engine(project, agent)
    rid = await admitted_plan(workflow, agent, project, monkeypatch)
    integration = workflow.store.root / 'worktrees' / rid / 'integration'
    task_entry = workflow._task

    async def historical_tasks(run, task, base, plan, context):
        saved = workflow.store.get(run, 'develop/task/' + task.id)
        if agent.patch_calls and task.id == 'C':
            assert workflow.store.get(run, 'task_state/P')['implementation'] == 'accepted'
            assert workflow.store.get(run, 'task_state/P')['evidence'] == 'failed'
            raise asyncio.CancelledError('Historical followup dispatched before another author')
        if not saved:
            await persist_first_task(workflow, agent, run, task, base, plan, context)
        elif task.id == 'C' and saved['phase'] == 'rejected':
            assert workflow.store.get(run, 'rounds/C')['round'] == 1
            await persist_repair_task(workflow, agent, run, task, base, plan, context)
        try:
            return await task_entry(run, task, base, plan, context)
        except RecoveryNeeded:
            if incomplete and task.id == 'P' and agent.patch_calls:
                raise asyncio.CancelledError('Retain the real incomplete inspection before recovery dispatch') from None
            raise

    async def before_new_patch(*args, **kwargs):
        raise asyncio.CancelledError('Freeze genuine historical plan response before new author')

    skipped_once = False
    def old_schedule(engine, run, plan, done, base):
        nonlocal skipped_once
        if agent.patch_calls and not skipped_once:
            skipped_once = True
            return None
        return dispatched_repair(engine, run, plan, done, base)

    with monkeypatch.context() as patch:
        patch.setattr(workflow, '_task', historical_tasks)
        patch.setattr('auto_agents_2.task_repair_order.dispatched_repair', old_schedule)
        if incomplete:
            check = workflow.verifier._check
            async def incomplete_result(command, work, *args, **kwargs):
                row = await check(command, work, *args, **kwargs)
                if work.name == 'P-p0' and agent.patch_calls:
                    return row.model_copy(update=({'timed_out': True} if incomplete == 'timeout' else
                        {'failure_reasons': [*row.failure_reasons, incomplete]}))
                return row
            patch.setattr(workflow.verifier, '_check', incomplete_result)
        await freeze_legacy_readme(workflow, rid, agent, monkeypatch)
        with monkeypatch.context() as author:
            author.setattr(PlanCandidates, 'author', before_new_patch)
            try:
                await workflow.start(run_id=rid)
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError('Historical patch boundary was not reached')
        active = workflow.store.get(rid, 'recovery/active')
        assert active['failure']['kind'] == 'review' and active['failure']['task_id'] == 'C'
        assert 'candidate_final_source' not in active['failure']['evidence']
        await freeze_legacy_author(workflow, rid, FailureRecord.model_validate(active['failure']))
        try:
            await workflow.start(run_id=rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Historical dispatched task boundary was not reached')
    assert agent.implementations == ['P', 'C', 'C'] and agent.patch_calls == 1
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    assert 'output_protocol' not in plan.model_dump()
    assert workflow.store.get(rid, 'skills/policy') is None
    return workflow, rid, plan, git(integration, 'rev-parse', 'HEAD'), agent


async def paused_before_parent_recheck(tmp_path, monkeypatch):
    from test_dispatched_repair_order import joint_engine
    workflow, rid, plan, base, agent = await paused_legacy_repair(tmp_path, monkeypatch)
    resumed = joint_engine(workflow.project, agent)
    await freeze_next_legacy_repair(resumed, rid, agent, monkeypatch)
    entry = resumed._task
    captured = {}
    async def before_parent(run, task, base, plan, context):
        if task.id == 'P':
            assert resumed.store.get(run, 'develop/done') == ['C']
            captured.update(rid=run, task=task, base=base, plan=plan, context=context)
            raise asyncio.CancelledError('Accepted child integrated; failed parent inspection not repeated')
        return await entry(run, task, base, plan, context)
    with monkeypatch.context() as patch:
        patch.setattr(resumed, '_task', before_parent)
        try:
            await resumed.start(run_id=rid)
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('Parent inspection boundary was not reached')
    assert captured and agent.implementations == ['P', 'C', 'C', 'C']
    return resumed, captured, agent
