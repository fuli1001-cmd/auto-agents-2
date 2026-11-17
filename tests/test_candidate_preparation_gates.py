"""Normal candidate gates retain exact original preparation evidence."""
import asyncio
from copy import deepcopy

import pytest
from test_candidate_environment_prerequisite import ready_case
from test_candidate_preparation_review import enable_shared_reviewer

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.environment import Environment
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.store import Store


async def test_normal_candidate_gates_use_original_checks_and_review_without_acceptance_or_new_writer(tmp_path, monkeypatch):
    from pathlib import Path

    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_gates as gate_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    retain, observed = gate_owner.retain, []
    def after_gates(*args):
        value = retain(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual normal candidate gates published before acceptance')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(gate_owner, 'retain', after_gates)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    current = workflow.authoring.candidates.record(ref)
    assert current == observed[0]
    assert current['status'] == before[0]['status'] == 'EXECUTION_AUTHORIZED'
    assert current.get('acceptance') is None
    assert current['spec'] == before[0]['spec'] and current['writer'] == before[0]['writer']
    assert current['ref'] == before[0]['ref'] and current['author_seal'] == before[0]['author_seal']
    assert current['failed_preparation'] == before[0]['failed_preparation']
    assert workflow.store.task_origin_state(rid) == before[1]
    inputs = workflow.store.get(rid, key + '/candidate-gates-input')
    for name in ('formal_checks', 'implementation_review'):
        producer = workflow.store.get(rid, key + '/candidate-gate/' + name)
        assert producer['receipt'] == current['gates'][name]
        gate = workflow.artifacts.json(producer['receipt'])
        assert gate['passed'] is True and gate['kind'] == name and gate['seal'] == ref.seal
        assert gate['evidence'] == [inputs['evidence'][name]['ref']]
    def no_write(*args, **kwargs):
        pytest.fail('Completed gates must not invoke, retain another gate or rebuild artifacts')
    monkeypatch.setattr(workflow.artifacts, 'put', no_write)
    monkeypatch.setattr(workflow.authoring.candidates, 'retain_gate', no_write)
    monkeypatch.setattr(workflow, '_invoke', no_write)
    raw = workflow.store.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(workflow.store.get(rid, 'plan'))
    value = workflow.store.get(rid, key + '/task-review-input')
    assert retain(workflow, rid, plan.tasks[0], plan, workflow.store.get(rid, 'develop/task/T1'), environment, value['context']) == current
    assert workflow.authoring.candidates.record(ref).get('acceptance') is None
    assert len(calls) == len(commands) == 1
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_registered_gate_and_uncommitted_candidate_write_resume_without_duplicate_gate_history(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_gates as gate_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    before = workflow.authoring.candidates.record(ref)
    put, produced = workflow.authoring.candidates.artifacts.put, []
    def after_formal_artifact(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_gate' and body['candidate'] == ref.id and body['kind'] == 'formal_checks':
            produced.append(pointer)
            raise asyncio.CancelledError('Actual normal formal gate artifact registered before publication callback')
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', after_formal_artifact)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(produced) == 1
    assert workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key + '/candidate-gate/formal_checks') is None
    budgets = workflow.store.task_origin_state(rid)
    retain_gate, new_gates = workflow.authoring.candidates.retain_gate, []
    def only_unfinished(candidate, name, *args, **kwargs):
        assert name == 'implementation_review', 'Registered formal gate must use its original artifact without another gate operation'
        new_gates.append(name)
        return retain_gate(candidate, name, *args, **kwargs)
    def only_unfinished_artifacts(body, kind):
        if kind == 'candidate_gate':
            assert body['kind'] == 'implementation_review'
        return put(body, kind)
    async def no_call(*args, **kwargs):
        pytest.fail('Gate recovery cannot repeat reviewer/checks/metadata')
    monkeypatch.setattr(workflow.authoring.candidates, 'retain_gate', only_unfinished)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', only_unfinished_artifacts)
    monkeypatch.setattr(workflow, '_invoke', no_call)
    monkeypatch.setattr(workflow.agent, 'invoke', no_call)
    monkeypatch.setattr(workflow, '_checks', no_call)
    monkeypatch.setattr(workflow.environments, '_command', no_call)
    original_put, cuts = workflow.store._put, []
    def after_candidate(db, run, slot, value):
        result = original_put(db, run, slot, value)
        if slot == workflow.authoring.candidates._key(ref.id) and value['gates'].get('formal_checks') == produced[0]:
            assert workflow.store.checkpoint_get_db(db, run, key + '/candidate-gate/formal_checks')['receipt'] == produced[0]
            cuts.append(True)
            raise asyncio.CancelledError('Actual producer and candidate gate writes before commit')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_candidate)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert cuts == [True] and workflow.authoring.candidates.record(ref) == before
    assert workflow.store.get(rid, key + '/candidate-gate/formal_checks') is None
    monkeypatch.setattr(workflow.store, '_put', original_put)
    retain, observed = gate_owner.retain, []
    def after_complete(*args):
        value = retain(*args)
        observed.append(value)
        raise asyncio.CancelledError('Original gate records reconciled before acceptance')
    monkeypatch.setattr(gate_owner, 'retain', after_complete)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    current = workflow.authoring.candidates.record(ref)
    assert observed == [current]
    assert current['gates']['formal_checks'] == produced[0]
    assert current['gate_history'].count(produced[0]) == 1
    assert new_gates == ['implementation_review']
    assert workflow.store.task_origin_state(rid) == budgets
    assert current.get('acceptance') is None and len(calls) == len(commands) == 1


@pytest.mark.parametrize('drift', ['candidate', 'budget'])
async def test_normal_gate_final_publication_preserves_candidate_or_budget_drift(tmp_path, monkeypatch, drift):
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    original = workflow.authoring.candidates.record(ref)
    put, changes = workflow.authoring.candidates.artifacts.put, []
    def after_actual_gate_artifact(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_gate' and body['candidate'] == ref.id and body['kind'] == 'formal_checks':
            slot = workflow.authoring.candidates._key(ref.id) if drift == 'candidate' else 'rounds/T1'
            value = deepcopy(workflow.store.get(rid, slot))
            if drift == 'candidate':
                value['writer']['status'] = 'concurrent-replacement'
            else:
                value['stalled'] = 47
            workflow.store.checkpoint(rid, slot, value)
            changes.append((slot, value))
        return pointer
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', after_actual_gate_artifact)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(changes) == 1
    assert workflow.store.get(rid, changes[0][0]) == changes[0][1]
    assert workflow.store.get(rid, key + '/candidate-gate/formal_checks') is None
    assert workflow.store.get(rid, key + '/candidate-gate/implementation_review') is None
    current = workflow.authoring.candidates.record(ref)
    assert current['gates'] == original['gates'] and current.get('acceptance') is None
    assert workflow.store.get(rid, 'recovery/current-fault')['reason_code'] == 'state_conflict'
    assert len(calls) == len(commands) == 1


async def test_completed_candidate_gates_readonly_evidence_and_producer_loss_never_rebuilds(tmp_path, monkeypatch):
    from pathlib import Path

    from auto_agents_2 import candidate_environment_prerequisite as prerequisite
    from auto_agents_2 import candidate_preparation_gates as gate_owner
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='checks')
    key = PREFIX + ref.id
    calls = enable_shared_reviewer(workflow, rid, ref, monkeypatch)
    retain, observed = gate_owner.retain, []
    def after_gates(*args):
        value = retain(*args)
        observed.append(value)
        raise asyncio.CancelledError('Actual gates completed before candidate acceptance')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(gate_owner, 'retain', after_gates)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(observed) == len(calls) == 1
    current = observed[0]
    readonly = Store(workflow.project, readonly=True)
    artifacts = ArtifactStore(readonly.root, readonly=True)
    for component in (workflow, workflow.authority, workflow.authoring, workflow.authoring.candidates,
                      workflow.resources, workflow.environments, workflow.environments.resources):
        monkeypatch.setattr(component, 'store', readonly)
    monkeypatch.setattr(workflow, 'artifacts', artifacts)
    monkeypatch.setattr(workflow.authoring.candidates, 'artifacts', artifacts)
    def forbidden(*args, **kwargs):
        pytest.fail('Completed gate consumption cannot retain another gate, write, dispatch or rebuild')
    monkeypatch.setattr(workflow.authoring.candidates, 'retain_gate', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow, '_invoke', forbidden)
    raw = readonly.get(rid, 'candidate-environment/' + ref.id)['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    plan = parse_plan(readonly.get(rid, 'plan'))
    saved = readonly.get(rid, 'develop/task/T1')
    context = readonly.get(rid, key + '/task-review-input')['context']
    assert retain(workflow, rid, plan.tasks[0], plan, saved, environment, context) == current
    budgets = readonly.task_origin_state(rid)
    get, get_db, read, bytes_read = readonly.get, readonly.checkpoint_get_db, artifacts.read, artifacts.bytes
    inputs = get(rid, key + '/candidate-gates-input')
    for damage in ('formal_gate', 'formal_evidence', 'implementation_gate', 'implementation_evidence', 'producer'):
        target = (inputs['evidence']['formal_checks']['ref'] if damage == 'formal_evidence' else
                  inputs['evidence']['implementation_review']['ref'] if damage == 'implementation_evidence' else
                  current['gates']['formal_checks'] if damage == 'formal_gate' else current['gates']['implementation_review'])
        slot = key + '/candidate-gate/formal_checks'
        with monkeypatch.context() as fault:
            def missing_read(pointer):
                if damage != 'producer' and pointer == target:
                    raise OSError('Unavailable original candidate gate/evidence JSON')
                return read(pointer)
            def missing_bytes(pointer):
                if damage != 'producer' and pointer == target:
                    raise OSError('Unavailable original candidate gate/evidence bytes')
                return bytes_read(pointer)
            def missing_get(run, name, *args, **kwargs):
                if damage == 'producer' and run == rid and name == slot:
                    return None
                return get(run, name, *args, **kwargs)
            def missing_db(db, run, name, *args, **kwargs):
                if damage == 'producer' and run == rid and name == slot:
                    return None
                return get_db(db, run, name, *args, **kwargs)
            fault.setattr(artifacts, 'read', missing_read)
            fault.setattr(artifacts, 'bytes', missing_bytes)
            fault.setattr(readonly, 'get', missing_get)
            fault.setattr(readonly, 'checkpoint_get_db', missing_db)
            try:
                with pytest.raises(StateConflict):
                    retain(workflow, rid, plan.tasks[0], plan, saved, environment, context)
            except BaseException as exc:
                raise AssertionError('Completed gate loss target: ' + damage) from exc
        assert get(rid, workflow.authoring.candidates._key(ref.id)) == current
        assert readonly.task_origin_state(rid) == budgets
    assert len(calls) == len(commands) == 1
