"""Same-candidate normal acceptance, separate from task publication/delivery."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.store import Store


async def test_normal_preparation_candidate_acceptance_preserves_source_writer_and_budget_and_replays_readonly(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_acceptance as acceptance_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    accept, observed = acceptance_owner.accept, []
    def after_accepted(*args):
        receipt = accept(*args)
        observed.append(receipt)
        raise asyncio.CancelledError('Actual normal same-source candidate accepted before task/Git publication')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(acceptance_owner, 'accept', after_accepted)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    candidate = workflow.authoring.candidates.record(ref)
    assert candidate['status'] == 'ACCEPTED' and candidate['acceptance'] == observed[0]
    assert candidate['ref'] == before[0]['ref'] and candidate['spec'] == before[0]['spec']
    assert candidate['writer'] == before[0]['writer'] and candidate['author_seal'] == before[0]['author_seal']
    assert candidate['failed_preparation'] == before[0]['failed_preparation']
    assert workflow.store.task_origin_state(rid) == before[1]
    proof = workflow.store.get(rid, key + '/candidate-acceptance')
    assert proof['after'] == candidate and proof['receipt'] == observed[0]
    normal = workflow.artifacts.json(observed[0])
    assert normal['candidate'] == ref.id and normal['seal'] == ref.seal
    assert normal['gates'] == candidate['gates'] and normal['contracts'] == candidate['spec']['contracts']
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'task_state/T1')['implementation'] != 'accepted'
    def no_write(*args, **kwargs):
        pytest.fail('Completed candidate acceptance must consume full proof without accept/review/check/write replay')
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', no_write)
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', no_write)
    monkeypatch.setattr(workflow, '_invoke', no_write)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    saved = workflow.store.get(rid, 'develop/task/T1')
    context = workflow.store.get(rid, key + '/task-review-input')['context']
    assert accept(workflow, rid, plan.tasks[0], plan, saved, environment, context) == observed[0]
    assert workflow.authoring.candidates.record(ref) == candidate
    assert len(calls) == len(commands) == 1
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_registered_acceptance_and_uncommitted_candidate_transition_resume_without_accept_or_model_replay(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_acceptance as acceptance_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    put, produced = workflow.authoring.candidates.artifacts.put, []
    def after_receipt(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_acceptance' and body['candidate'] == ref.id:
            produced.append(pointer)
            raise asyncio.CancelledError('Actual normal acceptance receipt registered before publication callback')
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', after_receipt)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == len(calls) == 1
    before = workflow.authoring.candidates.record(ref)
    assert before['status'] == 'EXECUTION_AUTHORIZED' and before.get('acceptance') is None
    assert workflow.store.get(rid, key + '/candidate-acceptance') is None
    budgets = workflow.store.task_origin_state(rid)
    async def no_call(*args, **kwargs):
        pytest.fail('Acceptance record recovery cannot repeat reviewer/checks/metadata')
    def no_record(*args, **kwargs):
        pytest.fail('Registered normal acceptance must not call accept or rearchive its artifacts')
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', no_record)
    monkeypatch.setattr(workflow.artifacts, 'put', no_record)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', no_record)
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    original_put, cuts = workflow.store._put, []
    def after_candidate(db, run, slot, value):
        result = original_put(db, run, slot, value)
        if slot == workflow.authoring.candidates._key(ref.id) and value['status'] == 'ACCEPTED':
            assert workflow.store.checkpoint_get_db(db, run, key + '/candidate-acceptance')['receipt'] == produced[0]
            cuts.append(True)
            raise asyncio.CancelledError('Both accepted candidate and producer written before commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_candidate)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True]
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key + '/candidate-acceptance') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    accept, observed = acceptance_owner.accept, []
    def after_accepted(*args):
        value = accept(*args)
        observed.append(value)
        raise asyncio.CancelledError('Original acceptance finally published before Task/Git success')
    monkeypatch.setattr(acceptance_owner, 'accept', after_accepted)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    candidate = workflow.authoring.candidates.record(ref)
    assert observed == produced
    assert candidate['status'] == 'ACCEPTED' and candidate['acceptance'] == produced[0]
    assert candidate['writer'] == before['writer'] and candidate['author_seal'] == before['author_seal']
    assert workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'task_state/T1')['implementation'] != 'accepted'
    assert len(calls) == len(commands) == 1


@pytest.mark.parametrize('drift', ['budget', 'review_identity'])
async def test_normal_acceptance_final_receipt_return_drift_preserves_new_value_and_unaccepted_candidate(tmp_path, monkeypatch, drift):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    put, changes = workflow.authoring.candidates.artifacts.put, []
    def before_publication(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_acceptance' and body['candidate'] == ref.id:
            value = workflow.store.get(rid, key + '/task-review-input')
            slot = 'rounds/T1' if drift == 'budget' else 'invocation/' + value['operation']
            changed = deepcopy(workflow.store.get(rid, slot))
            if drift == 'budget':
                changed['stalled'] = 47
            else:
                changed['identity'] = 'substituted-after-normal-acceptance-artifact'
            workflow.store.checkpoint(rid, slot, changed)
            changes.append((slot, changed))
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', before_publication)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(changes) == 1
    assert workflow.store.get(rid, changes[0][0]) == changes[0][1]
    assert workflow.store.get(rid, key + '/candidate-acceptance') is None
    candidate = workflow.authoring.candidates.record(ref)
    assert candidate['status'] == 'EXECUTION_AUTHORIZED' and candidate.get('acceptance') is None
    assert candidate['writer']['status'] == 'cleaned'
    assert workflow.store.get(rid, 'develop/task/T1')['phase'] == 'tested'
    assert workflow.store.get(rid, 'task_state/T1')['implementation'] != 'accepted'
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert len(calls) == len(commands) == 1


async def test_completed_acceptance_readonly_loss_and_candidate_substitution_refuse_without_rebuild(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_acceptance as acceptance_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    accept, observed = acceptance_owner.accept, []
    def after_accepted(*args):
        value = accept(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual accepted candidate before task terminal')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(acceptance_owner, 'accept', after_accepted)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    candidate = workflow.authoring.candidates.record(ref)
    receipt = workflow.artifacts.json(observed[0])
    original_protection = workflow.artifacts.json(candidate['protection_observation'])['invocation']['artifact']
    readonly = Store(workflow.project, readonly=True)
    artifacts = ArtifactStore(readonly.root, readonly=True)
    for component in (workflow, workflow.authority, workflow.authoring, workflow.authoring.candidates,
                      workflow.resources, workflow.environments, workflow.environments.resources):
        monkeypatch.setattr(component, 'store', readonly)
    monkeypatch.setattr(workflow, 'artifacts', artifacts)
    monkeypatch.setattr(workflow.authoring.candidates, 'artifacts', artifacts)
    def forbidden(*args, **kwargs):
        pytest.fail('Completed acceptance consumption cannot accept, invoke or rebuild again')
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', forbidden)
    monkeypatch.setattr(artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow, '_invoke', forbidden)
    raw = readonly.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(readonly.get(rid, 'plan'))
    saved = readonly.get(rid, 'develop/task/T1')
    context = readonly.get(rid, key + '/task-review-input')['context']
    assert accept(workflow, rid, plan.tasks[0], plan, saved, environment, context) == observed[0]
    get, get_db, read, bytes_read = readonly.get, readonly.checkpoint_get_db, artifacts.read, artifacts.bytes
    budgets = readonly.task_origin_state(rid)
    for damage in ('receipt', 'metadata', 'protection', 'gate', 'producer', 'candidate'):
        target = (observed[0] if damage == 'receipt' else receipt['metadata'] if damage == 'metadata' else
                  original_protection if damage == 'protection' else candidate['gates']['formal_checks'])
        slot = key + '/candidate-acceptance' if damage == 'producer' else workflow.authoring.candidates._key(ref.id)
        replacement = None if damage == 'producer' else {**candidate, 'status': 'EXECUTION_AUTHORIZED'}
        with monkeypatch.context() as fault:
            def absent_read(pointer):
                if damage not in {'producer', 'candidate'} and pointer == target:
                    raise OSError('Unavailable original acceptance/protection/gate JSON')
                return read(pointer)
            def absent_bytes(pointer):
                if damage not in {'producer', 'candidate'} and pointer == target:
                    raise OSError('Unavailable original acceptance/protection/gate bytes')
                return bytes_read(pointer)
            def changed_get(run, name, *args, **kwargs):
                if damage in {'producer', 'candidate'} and run == rid and name == slot:
                    return deepcopy(replacement)
                return get(run, name, *args, **kwargs)
            def changed_db(db, run, name, *args, **kwargs):
                if damage in {'producer', 'candidate'} and run == rid and name == slot:
                    return deepcopy(replacement)
                return get_db(db, run, name, *args, **kwargs)
            fault.setattr(artifacts, 'read', absent_read)
            fault.setattr(artifacts, 'bytes', absent_bytes)
            fault.setattr(readonly, 'get', changed_get)
            fault.setattr(readonly, 'checkpoint_get_db', changed_db)
            try:
                with pytest.raises(StateConflict):
                    accept(workflow, rid, plan.tasks[0], plan, saved, environment, context)
            except BaseException as exc:
                raise AssertionError('Completed acceptance fault target: ' + damage) from exc
        assert get(rid, workflow.authoring.candidates._key(ref.id)) == candidate
        assert readonly.task_origin_state(rid) == budgets
    assert len(calls) == len(commands) == 1
