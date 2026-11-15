"""Actual delivery author scope refusal precedes all formal execution."""
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.delivery import RuntimeVerificationError
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


async def refused(tmp_path, monkeypatch):
    class Agent(CodingAgent):
        repair_calls = 0
        async def _respond(self, stage, context, schema, workspace, rid, operation, fresh=False):
            if operation.startswith('delivery-repair/'):
                self.repair_calls += 1
                return ImplementationResult(summary='actual outside-scope fixture edit',
                    changes=[Change(path='outside.py', content='retained illegal delta\n')])
            return await super()._respond(stage, context, schema, workspace, rid, operation, fresh)
    project = tmp_path / 'project'
    project.mkdir()
    workflow = engine(project, Agent())
    runtime, calls = workflow.delivery.runtime, []
    async def fail_once(*args):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeVerificationError([{'failure': 'controlled completed published runtime observation'}])
        return await runtime(*args)
    monkeypatch.setattr(workflow.delivery, 'runtime', fail_once)
    async def boundary(rid, error):
        raise error
    monkeypatch.setattr(workflow, '_wait_prerequisite', boundary)
    with pytest.raises(StateConflict, match='Delivery candidate scope refused'):
        await workflow.start(requirements_text='Addition')
    rid = workflow.store.current()['id']
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, rid, prefix='candidate/delivery-runtime/')
    matches = [(key, value) for key, value in rows if value.get('phase') == 'rejected' and value.get('scope_refusal')]
    assert len(matches) == 1
    return workflow, rid, matches[0], calls


async def test_delivery_scope_refusal_atomically_closes_old_permit_without_formal_execution(tmp_path, monkeypatch):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    ref = CandidateRef.model_validate(pending['candidate'])
    data = workflow.authoring.candidates.record(ref)
    assert data['status'] == 'AUTHOR_SEALED' and data['writer']['status'] == 'cleaned'
    assert Path(ref.source, 'outside.py').read_text() == 'retained illegal delta\n'
    assert not (workflow.project / 'outside.py').exists()
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
    assert not data.get('precheck') and not data.get('acceptance') and not data.get('gates')
    permit = workflow.store.get(rid, pending['permit'])
    assert permit['phase'] == 'completed' and permit['outcome']['status'] == 'rejected'
    assert permit['outcome']['reason_code'] == 'candidate_scope'
    assert workflow.store.get(rid, 'recovery/cycles/' + permit['cycle_id'])['outcomes'] == permit['outcome']
    assert workflow.store.get(rid, 'rounds/delivery')['round'] == 1
    calls = list(workflow.agent.calls)
    from auto_agents_2.candidate_delivery_refusal import require_rejected
    require_rejected(workflow, rid, key, pending)
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1 and runtime_calls == [True]
    assert workflow.store.get(rid, key) == pending


async def test_delivery_scope_successor_gets_new_normal_permission_before_any_writer(tmp_path, monkeypatch):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    old_permit = workflow.store.get(rid, pending['permit'])
    old_rounds = workflow.store.get(rid, 'rounds/delivery')
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    authorized = workflow.store.get(rid, key + '/scope-successor-authorization')
    assert authorized['permit'] != pending['permit']
    permit = workflow.store.get(rid, authorized['permit'])
    assert permit['phase'] == 'started' and permit['action']['action'] == 'repair'
    assert permit['authority_failure']['evidence']['candidate_scope_refusal']['candidate'] == pending['candidate']
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.store.get(rid, 'rounds/delivery') == old_rounds
    assert workflow.agent.repair_calls == 1 and runtime_calls == [True]
    assert workflow.store.get(rid, key) == pending
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    assert workflow.store.get(rid, key + '/scope-successor-authorization') == authorized
    assert workflow.agent.calls == calls


@pytest.mark.parametrize('damage', ['cycle_missing', 'cycle_changed', 'inputs_corrupt', 'inputs_replaced'])
async def test_authorized_delivery_scope_successor_rechecks_frozen_input_and_cycle(tmp_path, monkeypatch, damage):
    workflow, rid, (key, pending), runtime_calls = await refused(tmp_path, monkeypatch)
    with pytest.raises(StateConflict, match='successor authorized'):
        await workflow.start()
    slot = key + '/scope-successor-authorization'
    authorized = workflow.store.get(rid, slot)
    budget = workflow.store.get(rid, 'rounds/delivery')
    old_permit = workflow.store.get(rid, pending['permit'])
    if damage.startswith('cycle'):
        changed_key = authorized['cycle_key']
        changed = None if damage == 'cycle_missing' else {**authorized['cycle'], 'newer': True}
        workflow.store.checkpoint(rid, changed_key, changed)
    elif damage == 'inputs_corrupt':
        ref = authorized['inputs']
        (workflow.artifacts.root / ref['hash'][:2] / ref['hash']).write_bytes(b'corrupted frozen authorization input')
        changed_key, changed = slot, authorized
    else:
        replacement = workflow.artifacts.put({'newer': 'different input'}, 'delivery_scope_successor_input')
        changed_key, changed = slot, {**authorized, 'inputs': replacement}
        workflow.store.checkpoint(rid, changed_key, changed)
    calls = list(workflow.agent.calls)
    with pytest.raises(StateConflict):
        await workflow.start()
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1
    assert workflow.store.get(rid, changed_key) == changed
    assert workflow.store.get(rid, pending['permit']) == old_permit
    assert workflow.store.get(rid, key) == pending
    assert workflow.store.get(rid, 'rounds/delivery') == budget and runtime_calls == [True]
