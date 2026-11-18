"""One lease primitive under a genuine reservation, without model admission."""
import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2.candidate_environment_failure import require_owner
from auto_agents_2.candidate_initial_repair import (
    require_author_call,
    reserve_author,
    reserve_author_call,
    reserve_writer,
    validate_author_dispatch,
)
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


async def test_reserved_initial_repair_issues_one_exact_lease_without_dispatch(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    before = workflow.authoring.candidates.record(ref)
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    current = workflow.authoring.candidates.record(ref)
    assert access.candidate == ref and access.input_seal == ref.seal and access.purpose == 'task_repair'
    assert current == {**before, 'status': 'WRITING', 'writer': {'lease': access.lease,
        'attempt': record['authoring']['attempt'], 'status': 'reserved',
        'initial_repair_reservation': 'candidate-initial-repair-writer/' + ref.id}}
    assert workflow.store.get(rid, record['authoring_key']) == record['authoring']
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, 'develop/task/T1') == consumer
    with workflow.store.connect() as db:
        assert require_owner(workflow.store, db, rid, saved['candidate_environment_failure'])['phase'] == 'initial_author_reserved'
    with pytest.raises(StateConflict):
        reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    assert workflow.authoring.candidates.record(ref) == current
    # Generic entry remains closed; the primitive alone is not launch authority.
    with pytest.raises(StateConflict, match='writer admission is not yet connected'):
        workflow.authoring.candidates.begin_write(ref, attempt=record['authoring']['attempt'])


async def test_one_logical_call_requires_exact_dispatched_producer_and_current_owner(tmp_path, monkeypatch):
    from auto_agents_2.models import DocumentMetadata, ImplementationMetadata
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    candidates = workflow.authoring.candidates
    access = reserve_writer(candidates, ref, attempt=record['authoring']['attempt'])
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    with pytest.raises(StateConflict, match='dispatched'):
        reserve_author_call(candidates, access, operation)
    workflow.store.checkpoint(rid, record['authoring_key'], {
        **record['authoring'], 'status': 'dispatched', 'access': access.model_dump()})
    reserve_author_call(candidates, access, operation)
    require_author_call(candidates, access, operation)
    context, schema = workflow._prepare_invocation_context('implement', record['authoring']['context'],
        ImplementationMetadata, workflow.authoring.candidates.store.root / 'candidates' / rid / ref.id / 'source',
        rid, operation, access)
    validate_author_dispatch(workflow, 'implement', context, schema, ref.source, rid, operation, access)
    with pytest.raises(StateConflict, match='outgoing request/schema'):
        validate_author_dispatch(workflow, 'implement', {**context, 'unapproved': 'changed prompt'},
            schema, ref.source, rid, operation, access)
    with pytest.raises(StateConflict, match='outgoing request/schema'):
        validate_author_dispatch(workflow, 'implement', context, DocumentMetadata, ref.source, rid, operation, access)
    with pytest.raises(StateConflict, match='already reserved'):
        reserve_author_call(candidates, access, operation)
    with pytest.raises(StateConflict, match='operation/access'):
        require_author_call(candidates, access, operation + '/another')
    workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
    with pytest.raises(StateConflict):
        require_author_call(candidates, access, operation)
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}


@pytest.mark.parametrize('drift', ['journal', 'origin'])
async def test_writer_final_source_validation_drift_cannot_publish_lease(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    candidates = workflow.authoring.candidates
    verify = candidates.verify_seal
    replacements = []

    def changed_after_verify(current, seal):
        result = verify(current, seal)
        if current == ref and not replacements:
            key = record['authoring_key'] if drift == 'journal' else 'rounds/another-origin'
            value = ({**record['authoring'], 'request': 'Preserve changed prepared request'} if drift == 'journal'
                else {'round': 9, 'stalled': 7})
            workflow.store.checkpoint(rid, key, value)
            replacements.append((key, value))
        return result

    monkeypatch.setattr(candidates, 'verify_seal', changed_after_verify)
    with pytest.raises(StateConflict):
        reserve_writer(candidates, ref, attempt=record['authoring']['attempt'])
    assert len(replacements) == 1
    key, value = replacements[0]
    assert workflow.store.get(rid, key) == value
    assert candidates.record(ref) == record['candidate_record']
    assert workflow.store.get(rid, 'candidate-initial-repair-writer/' + ref.id) is None
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


async def test_writer_candidate_write_then_failure_rolls_back_lease_and_record(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    put, reached = workflow.store._put, []

    def fail_after_writing(db, run, key, value):
        put(db, run, key, value)
        if key == 'workspace-candidate/' + ref.id and value.get('status') == 'WRITING':
            reached.append(True)
            raise OSError('Fault after candidate WRITING before writer receipt')

    with monkeypatch.context() as patch:
        patch.setattr(workflow.store, '_put', fail_after_writing)
        with pytest.raises(OSError, match='candidate WRITING'):
            reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    assert reached == [True]
    assert workflow.authoring.candidates.record(ref) == record['candidate_record']
    assert workflow.store.get(rid, 'candidate-initial-repair-writer/' + ref.id) is None
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    assert access.lease and workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', ['marker', 'journal'])
async def test_exact_lease_afterimage_is_readable_but_marker_or_journal_drift_refuses(tmp_path, monkeypatch, damage):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    access = reserve_writer(workflow.authoring.candidates, ref, attempt=record['authoring']['attempt'])
    journal = {**record['authoring'], 'status': 'dispatched', 'access': access.model_dump()}
    workflow.store.checkpoint(rid, record['authoring_key'], journal)
    with workflow.store.connect() as db:
        require_owner(workflow.store, db, rid, saved['candidate_environment_failure'])
    if damage == 'marker':
        key = 'workspace-candidate/' + ref.id
        value = workflow.authoring.candidates.record(ref)
        value['writer'].pop('initial_repair_reservation')
    else:
        key = record['authoring_key']
        value = {**journal, 'request': 'Preserve a substituted dispatched request'}
    workflow.store.checkpoint(rid, key, value)
    for _ in range(2):
        with workflow.store.connect() as db:
            with pytest.raises(StateConflict, match='controlled lease afterimage'):
                require_owner(workflow.store, db, rid, saved['candidate_environment_failure'])
    assert workflow.store.get(rid, key) == value
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
