"""Normal independent-review materials, before any provider dispatch."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case

from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.source_history import SourceHistory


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
