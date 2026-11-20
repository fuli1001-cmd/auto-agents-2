"""Permitted output bytes do not relax any dispatch or controller-state gate."""
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched
from test_initial_repair_response import hold_completion

from auto_agents_2.candidate_initial_repair import (
    require_author_owner,
    require_post_call_controls,
    reserve_author,
)
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


@pytest.mark.parametrize('drift', [None, 'origin'])
async def test_actual_scoped_source_edit_keeps_strict_dispatch_and_post_call_controls(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    consumer = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, consumer['initial_resolution_repair'])
    candidates = workflow.authoring.candidates
    ref = CandidateRef.model_validate(record['candidate'])
    original = CandidateRef.model_validate(saved['candidate'])
    original_data = candidates.record(original)
    original_bytes = Path(original.source, 'calc.py').read_bytes()
    respond = workflow.agent._respond

    async def actual_edit(stage, context, schema, work, run, operation, fresh=False):
        if stage == 'implement':
            workflow.agent.calls.append((stage, fresh))
            assert Path(work) == Path(ref.source)
            return ImplementationResult(summary='Scoped output remains unaccepted', changes=[Change(
                path='calc.py', content='# actual reserved repair output\n' + original_bytes.decode())])
        return await respond(stage, context, schema, work, run, operation, fresh)

    monkeypatch.setattr(workflow.agent, '_respond', actual_edit)
    with hold_completion(monkeypatch), pytest.raises(StateConflict, match='typed completion handover'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            consumer['request'], initialization=consumer['baseline_initialization'])
    data = candidates.record(ref)
    assert data['status'] == 'WRITING' and not data.get('author_seal') and not data.get('acceptance')
    assert Path(ref.source, 'calc.py').read_text() == '# actual reserved repair output\n' + original_bytes.decode()
    cleanup = workflow.store.get(rid, 'candidate-cleanup/' + record['authoring']['attempt'])
    assert cleanup['status'] == 'cleaned' and cleanup['lease'] == data['writer']['lease']
    assert cleanup['supervisor'] == 'controlled-workflow-author'  # Explicit synthetic shared adapter, not native qualification.
    if drift:
        workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
    with workflow.store.connect() as db:
        db.execute('BEGIN')
        owner = workflow.store.checkpoint_get_db(db, rid, saved['candidate_environment_failure']['owner'])
        before = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
        with pytest.raises(StateConflict):
            require_author_owner(workflow.store, db, rid, saved['candidate_environment_failure'], owner)
        if drift:
            with pytest.raises(StateConflict):
                require_post_call_controls(workflow.store, db, rid, saved['candidate_environment_failure'], owner)
        else:
            assert require_post_call_controls(workflow.store, db, rid, saved['candidate_environment_failure'], owner) == record
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == before
    assert candidates.record(ref) == data
    assert candidates.record(original) == original_data
    assert Path(original.source, 'calc.py').read_bytes() == original_bytes
    candidates.verify_seal(original, original.seal)
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) is None
    if drift:
        assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}
