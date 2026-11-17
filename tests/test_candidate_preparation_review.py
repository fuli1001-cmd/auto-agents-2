"""Normal independent-review materials, before any provider dispatch."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_workflow import CodingAgent

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.source_history import SourceHistory
from auto_agents_2.store import Store
from auto_agents_2.util import digest


async def test_normal_review_input_uses_real_history_checks_and_readonly_cache_without_dispatch(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    original, inputs = review_owner.prepare, []
    def after_input(*args):
        result = original(*args)
        inputs.append(result)
        raise asyncio.CancelledError('Actual normal implementation-review input frozen before provider dispatch')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(review_owner, 'prepare', after_input)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(inputs) == 1
    value = inputs[0]
    assert workflow.store.get(rid, key + '/task-review-input') == value
    assert value['request']['review_kind'] == 'implementation'
    assert value['request']['checks'] == workflow.store.get(rid, key + '/task-checks')['checks']
    assert value['request']['source_history'] == value['history']['record']
    assert workflow.store.get(rid, value['history']['producer']) == value['history']['record']
    assert workflow.artifacts.json(value['history']['record']['artifact']) == value['history']['manifest']
    assert value['normalized']['controller_review_basis']['source_identity'] == value['authority']
    assert value['access']['mode'] == 'read_only' and value['access']['candidate'] == ref.model_dump()
    assert workflow.store.get(rid, 'invocation/' + value['operation']) is None
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    def no_build(*args, **kwargs):
        pytest.fail('Cached review input must not collect history, publish artifacts or dispatch a provider')
    monkeypatch.setattr(SourceHistory, 'collect_task', no_build)
    monkeypatch.setattr(workflow, '_implementation_review_context', no_build)
    monkeypatch.setattr(workflow.artifacts, 'put', no_build)
    monkeypatch.setattr(workflow.agent, 'invoke', no_build)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert original(workflow, rid, plan.tasks[0], plan, saved, environment, value['context']) == value
    assert workflow.store.get(rid, 'invocation/' + value['operation']) is None


async def review_input_case(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    prepare, observed = review_owner.prepare, []
    def after_input(*args):
        value = prepare(*args)
        observed.append(value)
        raise asyncio.CancelledError('Normal review input committed before any provider')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(review_owner, 'prepare', after_input)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == 1
    return workflow, rid, ref, commands, prepare, observed[0]


@pytest.mark.parametrize('damage', ['history_cache', 'history_diff', 'normalized'])
async def test_review_input_loss_or_normalized_replacement_cannot_recollect_or_dispatch(tmp_path, monkeypatch, damage):
    workflow, rid, ref, commands, prepare, value = await review_input_case(tmp_path, monkeypatch)
    key = PREFIX + ref.id
    if damage == 'history_cache':
        workflow.store.invalidate(rid, [value['history']['producer']])
    elif damage == 'history_diff':
        sealed = workflow.artifacts.json(ref.seal)
        unavailable = {row.get('object', {}).get('hash') for row in sealed['entries'].values()}
        unavailable |= {pointer['hash'] for check in value['checks']['checks']
                        for pointer in [check['report'], *check['logs']]}
        targets = [pointer for pointer in value['history']['objects']
                   if pointer['kind'] == 'source_diff' and pointer['bytes'] > 0 and pointer['hash'] not in unavailable]
        assert targets, 'Fault must target a real distinct history diff, not original source/check proof'
        pointer = targets[0]
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
        workflow.authoring.candidates.verify_seal(ref, ref.seal)
    else:
        changed = deepcopy(value)
        changed['normalized']['controller_review_basis']['source_hash'] = 'f' * 64
        with pytest.raises(StateConflict, match='immutable'):
            workflow.store.checkpoint(rid, key + '/task-review-input', changed)
        workflow.store.invalidate(rid, [key + '/task-review-input'])
        workflow.store.checkpoint(rid, key + '/task-review-input', changed)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def forbidden(*args, **kwargs):
        pytest.fail('Lost/replaced review input cannot recollect history or dispatch')
    monkeypatch.setattr(SourceHistory, 'collect_task', forbidden)
    monkeypatch.setattr(workflow, '_implementation_review_context', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    with pytest.raises(StateConflict):
        prepare(workflow, rid, plan.tasks[0], plan, workflow.store.get(rid, 'develop/task/T1'), environment, value['context'])
    assert workflow.store.get(rid, 'invocation/' + value['operation']) is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    if damage == 'normalized':
        assert workflow.store.get(rid, key + '/task-review-input') == changed
    assert len(commands) == 1


async def test_review_input_final_store_transaction_rejects_budget_drift_before_publication(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    checkpoints, changes = workflow.store.checkpoints, []
    def before_transaction(run, updates, **kwargs):
        publication = kwargs.get('publication')
        if publication and publication.__module__.endswith('candidate_preparation_review'):
            value = workflow.store.get(run, 'rounds/T1')
            value['stalled'] = 47
            checkpoints(run, {'rounds/T1': value})
            changes.append(value)
        return checkpoints(run, updates, **kwargs)
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.store, 'checkpoints', before_transaction)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changes and workflow.store.get(rid, 'rounds/T1') == changes[0]
    assert workflow.store.get(rid, key + '/task-review-input') is None
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(commands) == 1


async def test_normal_readonly_reviewer_runs_once_and_completed_receipts_replay_without_dispatch(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    calls, observed = [], []
    shared_invoke = CodingAgent.invoke.__get__(workflow.agent, CodingAgent)
    async def reviewer_only(stage, context, schema, workspace, run, operation, fresh=False, **kwargs):
        assert stage == 'review' and context['review_kind'] == 'implementation'
        assert str(workspace) == ref.source and run == rid
        assert kwargs['access'].mode == 'read_only' and kwargs['access'].candidate == ref
        assert workflow.authoring.candidates.record(ref)['writer'] == before[0]['writer']
        calls.append(operation)
        return await shared_invoke(stage, context, schema, workspace, run, operation, fresh, **kwargs)
    original = review_owner.review
    async def after_review(*args):
        result = await original(*args)
        observed.append(result)
        raise asyncio.CancelledError('Actual independent review result retained before acceptance')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.agent, 'invoke', reviewer_only)
    monkeypatch.setattr(review_owner, 'review', after_review)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    result = observed[0]
    value = workflow.store.get(rid, key + '/task-review-input')
    assert calls == [value['operation']]
    assert result['review']['approved'] is True
    assert result['candidate'] == ref.model_dump()
    assert result['invocation'] == workflow.store.get(rid, 'invocation/' + value['operation'])
    assert result['authority'] == workflow.authority.receipt(rid, result['review'])
    assert result['provider_result'] is None  # Explicit synthetic shared adapter, not native qualification.
    assert workflow.store.get(rid, key + '/task-review') == result
    assert workflow.store.get(rid, key + '/task-review-launch')['input'] == result['input']
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    def forbidden(*args, **kwargs):
        pytest.fail('Completed independent review must not dispatch, collect or write again')
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    monkeypatch.setattr(workflow, '_invoke', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.store, '_put', forbidden)
    monkeypatch.setattr(SourceHistory, 'collect_task', forbidden)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert await original(workflow, rid, plan.tasks[0], plan, saved, environment, value['context']) == result
    assert len(calls) == 1


async def reviewed_case(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    shared = CodingAgent.invoke.__get__(workflow.agent, CodingAgent)
    calls, results = [], []
    async def only_review(stage, context, schema, workspace, run, operation, fresh=False, **kwargs):
        assert stage == 'review' and context['review_kind'] == 'implementation'
        assert str(workspace) == ref.source and kwargs['access'].mode == 'read_only'
        calls.append(operation)
        return await shared(stage, context, schema, workspace, run, operation, fresh, **kwargs)
    review = review_owner.review
    async def after_result(*args):
        result = await review(*args)
        results.append(result)
        raise asyncio.CancelledError('Actual complete review producer before task admission')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.agent, 'invoke', only_review)
    monkeypatch.setattr(review_owner, 'review', after_result)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(results) == len(calls) == 1
    value = workflow.store.get(rid, PREFIX + ref.id + '/task-review-input')
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    return workflow, rid, ref, commands, plan, environment, review, value, results[0], calls


async def test_completed_review_readonly_database_and_each_receipt_corruption_refuse_without_replay(tmp_path, monkeypatch):
    workflow, rid, ref, commands, plan, environment, review, value, result, calls = await reviewed_case(tmp_path, monkeypatch)
    key, project = PREFIX + ref.id, workflow.project
    # Reuse the actual same-test source/input-bound proof, without reconstructing
    # inherited runtime variables or making another model/command observation.
    readonly = Store(project, readonly=True)
    artifacts = ArtifactStore(readonly.root, readonly=True)
    for component in (workflow, workflow.authority, workflow.authoring, workflow.authoring.candidates,
                      workflow.resources, workflow.environments, workflow.environments.resources):
        monkeypatch.setattr(component, 'store', readonly)
    monkeypatch.setattr(workflow, 'artifacts', artifacts)
    monkeypatch.setattr(workflow.authoring.candidates, 'artifacts', artifacts)
    def forbidden(*args, **kwargs):
        pytest.fail('Completed review fault consumption must be readonly, without dispatch/rebuild')
    monkeypatch.setattr(workflow, '_invoke', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(SourceHistory, 'collect_task', forbidden)
    saved = readonly.get(rid, 'develop/task/T1')
    budgets = readonly.task_origin_state(rid)
    assert await review(workflow, rid, plan.tasks[0], plan, saved, environment, value['context']) == result
    get, get_db, bytes_read, text_read = readonly.get, readonly.checkpoint_get_db, artifacts.bytes, artifacts.read
    invocation_key = 'invocation/' + value['operation']
    authority_key = 'authority/reviews/' + digest(result['review'])
    for damage in ('identity', 'provider', 'authority', 'launch', 'artifact', 'result'):
        with monkeypatch.context() as fault:
            target = (authority_key if damage == 'authority' else key + '/task-review-launch' if damage == 'launch'
                      else key + '/task-review' if damage == 'result' else invocation_key)
            replacement = deepcopy(get(rid, target))
            if damage == 'identity':
                replacement['identity'] = 'f' * 64
            elif damage == 'provider':
                replacement['execution_provider'] = 'substituted-provider'
            elif damage == 'authority':
                replacement['operation'] = 'develop/task/foreign/candidate-review/substituted'
            elif damage == 'launch':
                replacement = None
            elif damage == 'result':
                replacement['review']['approved'] = False
            def altered_get(run, name, *args, **kwargs):
                if damage != 'artifact' and run == rid and name == target:
                    return deepcopy(replacement)
                return get(run, name, *args, **kwargs)
            def altered_db(db, run, name, *args, **kwargs):
                if damage != 'artifact' and run == rid and name == target:
                    return deepcopy(replacement)
                return get_db(db, run, name, *args, **kwargs)
            def lost_artifact(pointer):
                if pointer == result['invocation']['artifact']:
                    raise OSError('Injected unavailable actual review artifact')
                return bytes_read(pointer)
            def lost_json(pointer):
                if pointer == result['invocation']['artifact']:
                    raise OSError('Injected unavailable actual review JSON artifact')
                return text_read(pointer)
            fault.setattr(readonly, 'get', altered_get)
            fault.setattr(readonly, 'checkpoint_get_db', altered_db)
            if damage == 'artifact':
                fault.setattr(artifacts, 'bytes', lost_artifact)
                fault.setattr(artifacts, 'read', lost_json)
            try:
                with pytest.raises(StateConflict):
                    await review(workflow, rid, plan.tasks[0], plan, saved, environment, value['context'])
            except BaseException as exc:
                raise AssertionError('Completed review fault target: ' + damage) from exc
        assert get(rid, key + '/task-review') == result
        assert readonly.task_origin_state(rid) == budgets
    assert len(calls) == len(commands) == 1


@pytest.mark.parametrize('boundary', ['context', 'schema', 'budget'])
async def test_actual_review_storage_await_mutation_refuses_before_reviewer_call(tmp_path, monkeypatch, boundary):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    original_once, storage = workflow._invoke_once, workflow._storage_boundary
    outgoing, changes, actor_calls = [], [], []
    async def capture_actual(stage, context, schema, workspace, run, operation, *args, **kwargs):
        if stage == 'review' and context.get('review_kind') == 'implementation':
            outgoing.append((context, schema))
        return await original_once(stage, context, schema, workspace, run, operation, *args, **kwargs)
    async def after_storage(run, phase, *args, **kwargs):
        value = await storage(run, phase, *args, **kwargs)
        if phase == 'provider' and outgoing and not changes:
            actual_context, actual_schema = outgoing[-1]
            if boundary == 'context':
                actual_context['unexpected_outgoing_mutation'] = True
                changes.append(True)
            elif boundary == 'schema':
                schema_value = actual_schema.model_json_schema()
                def changed_schema(cls, *args, **kwargs):
                    return {**schema_value, 'title': schema_value['title'] + '-changed-after-await'}
                monkeypatch.setattr(actual_schema, 'model_json_schema', classmethod(changed_schema))
                changes.append(True)
            else:
                budget = workflow.store.get(rid, 'rounds/T1')
                budget['stalled'] = 47
                workflow.store.checkpoint(rid, 'rounds/T1', budget)
                changes.append(budget)
        return value
    async def forbidden_actor(*args, **kwargs):
        actor_calls.append(True)
        pytest.fail('Actual last storage await drift must refuse before reviewer invocation')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow, '_invoke_once', capture_actual)
    monkeypatch.setattr(workflow, '_storage_boundary', after_storage)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden_actor)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changes and outgoing and actor_calls == []
    value = workflow.store.get(rid, key + '/task-review-input')
    assert value and workflow.store.get(rid, 'invocation/' + value['operation']) is None
    assert workflow.store.get(rid, key + '/task-review-launch') is None
    assert workflow.store.get(rid, key + '/task-review') is None
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    fault = workflow.store.get(rid, 'recovery/current-fault')
    assert fault['reason_code'] == 'state_conflict'
    if boundary == 'budget':
        assert workflow.store.get(rid, 'rounds/T1') == changes[0]
    else:
        assert 'actual outgoing' in fault['human_requirement']['reason']
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(commands) == 1


def enable_shared_reviewer(workflow, rid, ref, monkeypatch):
    shared = CodingAgent.invoke.__get__(workflow.agent, CodingAgent)
    calls = []
    async def only_review(stage, context, schema, workspace, run, operation, fresh=False, **kwargs):
        assert stage == 'review' and context['review_kind'] == 'implementation'
        assert run == rid and str(workspace) == ref.source
        assert kwargs['access'].mode == 'read_only' and kwargs['access'].candidate == ref
        calls.append(operation)
        return await shared(stage, context, schema, workspace, run, operation, fresh, **kwargs)
    monkeypatch.setattr(workflow.agent, 'invoke', only_review)
    return calls


async def test_review_call_interrupted_without_result_is_not_repeated_by_normal_resume(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key, calls = PREFIX + ref.id, []
    async def unknown_call(stage, context, schema, workspace, run, operation, fresh=False, **kwargs):
        assert stage == 'review' and run == rid and str(workspace) == ref.source
        assert kwargs['access'].mode == 'read_only'
        calls.append(operation)
        raise asyncio.CancelledError('Actual reviewer entered after durable claim; no completed response')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.agent, 'invoke', unknown_call)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    value = workflow.store.get(rid, key + '/task-review-input')
    launch = workflow.store.get(rid, key + '/task-review-launch')
    assert launch and calls == [value['operation']]
    assert workflow.store.get(rid, 'invocation/' + value['operation']) is None
    assert workflow.store.get(rid, key + '/task-review') is None
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    async def no_call(*args, **kwargs):
        pytest.fail('An interrupted reviewer with unknown result cannot be dispatched again')
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert workflow.store.get(rid, key + '/task-review-launch') == launch
    assert workflow.store.get(rid, key + '/task-review') is None
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert 'no complete result' in workflow.store.get(rid, 'recovery/current-fault')['human_requirement']['reason']
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(calls) == len(commands) == 1


async def test_completed_engine_review_and_uncommitted_owner_result_reconcile_without_reviewer(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    invoke = workflow._invoke
    async def after_engine(*args, **kwargs):
        await invoke(*args, **kwargs)
        raise asyncio.CancelledError('Actual Engine invocation/authority committed before owner receives response')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow, '_invoke', after_engine)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    value = workflow.store.get(rid, key + '/task-review-input')
    invocation = workflow.store.get(rid, 'invocation/' + value['operation'])
    assert invocation and workflow.store.get(rid, key + '/task-review') is None
    authority = workflow.authority.receipt(rid, invocation['result'])
    budgets = workflow.store.task_origin_state(rid)
    async def no_call(*args, **kwargs):
        pytest.fail('Completed Engine review must be consumed, never invoked again')
    def no_put(*args, **kwargs):
        pytest.fail('Completed Engine review reconciliation cannot regenerate artifacts')
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    original_put, cuts = workflow.store._put, []
    def after_result_write(db, run, slot, body):
        result = original_put(db, run, slot, body)
        if slot == key + '/task-review':
            assert body['invocation'] == invocation and body['authority'] == authority
            cuts.append(True)
            raise asyncio.CancelledError('Actual owner review result written before commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_result_write)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True] and workflow.store.get(rid, key + '/task-review') is None
    assert workflow.store.get(rid, 'invocation/' + value['operation']) == invocation
    monkeypatch.setattr(workflow.store, '_put', original_put)
    review, observed = review_owner.review, []
    async def after_completed(*args):
        result = await review(*args)
        observed.append(result)
        raise asyncio.CancelledError('Same actual Engine review finally consumed before acceptance')
    monkeypatch.setattr(review_owner, 'review', after_completed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == 2 and observed[0] == observed[1]
    assert workflow.store.get(rid, key + '/task-review') == observed[0]
    assert workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(calls) == len(commands) == 1


@pytest.mark.parametrize('field', ['identity', 'execution_provider'])
async def test_actual_reviewer_return_identity_replacement_is_retained_and_not_accepted(tmp_path, monkeypatch, field):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_review as review_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    invoke, changes = workflow._invoke, []
    async def after_engine(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        value = workflow.store.get(rid, key + '/task-review-input')
        slot = 'invocation/' + value['operation']
        changed = deepcopy(workflow.store.get(rid, slot))
        changed[field] = 'substituted-after-actual-engine-return'
        workflow.store.checkpoint(rid, slot, changed)
        changes.append((slot, changed))
        return result
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow, '_invoke', after_engine)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert changes and workflow.store.get(rid, changes[0][0]) == changes[0][1]
    assert workflow.store.get(rid, key + '/task-review') is None
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    value = workflow.store.get(rid, key + '/task-review-input')
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    def no_call(*args, **kwargs):
        pytest.fail('Changed completed review receipt cannot authorize a replacement reviewer')
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    with pytest.raises(StateConflict):
        await review_owner.review(workflow, rid, plan.tasks[0], plan, workflow.store.get(rid, 'develop/task/T1'), environment, value['context'])
    assert workflow.store.get(rid, changes[0][0]) == changes[0][1]
    assert len(calls) == len(commands) == 1
