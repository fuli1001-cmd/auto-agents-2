"""A new plan rejection links to, but never rewrites, the old terminal F."""
import asyncio
import copy
import json

import pytest
from evidence_test_fixtures import evidence_review
from test_final_plan_transition import stopped_at_input

from auto_agents_2 import final_plan_transition
from auto_agents_2.candidate_final_recovery import require, terminal_owner_guards
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.recovery import FailureRecord
from auto_agents_2.util import digest


async def rejected(tmp_path, monkeypatch):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, 'reserve', reserve)
    respond, reject = workflow.agent._respond, final_plan_transition.reject
    calls = []

    async def refuse(stage, context, schema, *args, **kwargs):
        if context.get('review_kind') == 'plan_patch':
            return evidence_review(context, ReviewResult(approved=False, summary='Independent plan refusal'))
        return await respond(stage, context, schema, *args, **kwargs)

    def completed(*args, **kwargs):
        result = reject(*args, **kwargs)
        calls.append(result)
        raise asyncio.CancelledError('Actual rejection/source/permit publication completed')

    monkeypatch.setattr(workflow.agent, '_respond', refuse)
    monkeypatch.setattr(final_plan_transition, 'reject', completed)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(calls) == 1
    failure = FailureRecord.model_validate(workflow.store.get(rid, 'recovery/active')['failure'])
    value = require(workflow, rid, failure)
    assert value['candidate'] == record['snapshot']['candidate']
    assert workflow.store.get(rid, record['old_permit']) == record['guards'][record['old_permit']]
    assert workflow.store.task_origin_state(rid) == record['origin_state']
    return workflow, rid, key, record, failure, value


def no_publication(workflow, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Completed rejection consumption must not invoke, execute, publish or recapture')
    for component, name in ((workflow.store, '_put'), (workflow.artifacts, 'put'),
                            (workflow, '_invoke'), (workflow, '_checks')):
        monkeypatch.setattr(component, name, forbidden)


def damage_terminal_records(store, rid, values):
    """Simulate persisted corruption past the normal immutable Store API."""
    from auto_agents_2.state_codec import put_wire_db
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for name, value in values.items():
            put_wire_db(db, rid, name, json.dumps(value))


@pytest.mark.asyncio
@pytest.mark.parametrize('damage', [None, 'input', 'new_permit', 'new_cycle', 'old_permit',
                                   'old_cycle', 'old_cycle_metadata', 'review_invocation', 'review_artifact',
                                   'rejection_record', 'old_artifact'])
async def test_completed_rejection_requires_original_producer_and_both_terminal_actions(tmp_path, monkeypatch, damage):
    workflow, rid, key, record, failure, value = await rejected(tmp_path, monkeypatch)
    receipt = failure.evidence['candidate_final_source']
    ref = CandidateRef.model_validate(value['candidate'])
    source_before = workflow.authoring.candidates.record(ref)
    calls = list(workflow.agent.calls)
    if damage == 'input':
        changed = copy.deepcopy(record)
        changed['baseline_hash'] = '0' * 64
        result = workflow.store.get(rid, key + '/rejection')
        result['input_hash'] = digest(changed)
        workflow.store.checkpoints(rid, {key: changed, key + '/rejection': result})
    elif damage == 'new_permit':
        permit = workflow.store.get(rid, record['permit'])
        permit['outcome'] = {'status': 'verified'}
        permit['outcome_hash'] = digest(permit['outcome'])
        cycle_key = 'recovery/cycles/' + permit['cycle_id']
        cycle = workflow.store.get(rid, cycle_key)
        cycle['outcomes'] = permit['outcome']
        damage_terminal_records(workflow.store, rid, {record['permit']: permit, cycle_key: cycle})
    elif damage in {'new_cycle', 'old_cycle', 'old_cycle_metadata'}:
        permit = workflow.store.get(rid, record['permit'] if damage == 'new_cycle' else record['old_permit'])
        cycle_key = 'recovery/cycles/' + permit['cycle_id']
        cycle = workflow.store.get(rid, cycle_key)
        cycle['id' if damage == 'old_cycle' else 'owner'] = 'unbound-cycle-identity'
        workflow.store.checkpoint(rid, cycle_key, cycle)
    elif damage == 'old_permit':
        permit = workflow.store.get(rid, record['old_permit'])
        permit['phase'] = 'started'
        damage_terminal_records(workflow.store, rid, {record['old_permit']: permit})
    elif damage in {'review_invocation', 'review_artifact'}:
        review = workflow.store.get(rid, key + '/rejection')['evidence']['patch_review']
        authority = workflow.authority.receipt(rid, review)
        operation = 'invocation/' + authority['operation']
        invocation = workflow.store.get(rid, operation)
        if damage == 'review_invocation':
            invocation['execution_provider'] = 'unbound-provider'
            workflow.store.checkpoint(rid, operation, invocation)
        else:
            sha = invocation['artifact']['hash']
            (workflow.store.root / 'artifacts' / sha[:2] / sha).unlink()
    elif damage == 'rejection_record':
        workflow.store.checkpoint(rid, key + '/rejection', None)
    elif damage == 'old_artifact':
        sha = record['failure']['hash']
        (workflow.store.root / 'artifacts' / sha[:2] / sha).unlink()
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        before = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
    budget = workflow.store.task_origin_state(rid)
    count = workflow.store.get(rid, 'recovery/count/' + failure.id)
    no_publication(workflow, monkeypatch)
    if damage is None:
        assert require(workflow, rid, failure) == value
        guards = terminal_owner_guards(workflow, value, receipt)
        assert record['permit'] in guards and record['old_permit'] in guards
    else:
        with pytest.raises(StateConflict):
            require(workflow, rid, failure)
        with pytest.raises(StateConflict):
            terminal_owner_guards(workflow, value, receipt)
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == before
    assert workflow.store.task_origin_state(rid) == budget
    assert workflow.store.get(rid, 'recovery/count/' + failure.id) == count
    assert workflow.authoring.candidates.record(ref) == source_before
    workflow.authoring.candidates.verify_seal(ref, ref.seal)
    assert workflow.agent.calls == calls


@pytest.mark.asyncio
async def test_unbound_older_rejection_is_retained_without_reproducing_its_proof(tmp_path, monkeypatch):
    workflow, rid, _, _, failure, value = await rejected(tmp_path, monkeypatch)
    older = copy.deepcopy(value)
    older['pending']['plan_rejection'].pop('input_hash')
    forged = workflow.artifacts.put(older, 'candidate_final_failure')
    active = workflow.store.get(rid, 'recovery/active')
    no_publication(workflow, monkeypatch)
    with pytest.raises(StateConflict, match='source/input/terminal proof'):
        final_plan_transition.rejected_source(workflow, older, forged)
    assert workflow.store.get(rid, 'recovery/active') == active
    assert require(workflow, rid, failure) == value


def test_readonly_candidate_reader_never_initializes_missing_control_database(tmp_path):
    from auto_agents_2.candidate_workspace import CandidateWorkspace
    from auto_agents_2.errors import AA2Error
    from auto_agents_2.store import Store

    store = Store(tmp_path)
    reader = Store(tmp_path, readonly=True)
    assert CandidateWorkspace(reader, None).artifacts.store.readonly
    original = store.path.read_bytes()
    retained = store.path.with_name('retained-state.sqlite')
    store.path.rename(retained)
    with pytest.raises(AA2Error, match='database does not exist'):
        CandidateWorkspace(reader, None)
    assert not store.path.exists()
    assert retained.read_bytes() == original
