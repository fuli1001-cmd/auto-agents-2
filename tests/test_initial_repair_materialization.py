"""Distinct initial resolver source materialization is not writer admission."""
from pathlib import Path

import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2.candidate_initial_repair import ANCHOR, materialize
from auto_agents_2.candidate_workspace import _shape
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import git


async def test_initial_repair_materializes_exact_source_once_without_lease_or_round(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    original = saved['candidate']
    source = candidates.artifacts.json(original['seal'])
    before = (workflow.project / '.git/index').read_bytes(), git(workflow.project, 'rev-parse', 'HEAD')
    rounds = workflow.store.get(rid, 'rounds/T1')
    ref = materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    data = candidates.record(ref)
    seal = candidates.verify_seal(ref, ref.seal)
    assert ref.id != original['id'] and ref.source != original['source']
    assert ref.directory_identity != original['directory_identity']
    assert data['status'] == 'PREPARED' and not data.get('writer')
    assert data['spec']['purpose'] == 'task_repair' and data['spec']['allowed_paths'] == plan.tasks[0].allowed_paths
    assert data['spec']['generation'] == rounds['round'] + 1
    assert ANCHOR in candidates.artifacts.json(ref.baseline)['contracts']
    assert _shape(seal.entries) == _shape(source['entries']) and seal.root_mode == source['root_mode']
    assert (Path(ref.source) / 'tests/nested/payload.txt').stat().st_mode & 0o777 == 0o755
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.store.get(rid, 'rounds/T1') == rounds
    assert ((workflow.project / '.git/index').read_bytes(), git(workflow.project, 'rev-parse', 'HEAD')) == before

    def forbidden(*args, **kwargs):
        pytest.fail('Prepared source cannot be recreated or dispatched')
    monkeypatch.setattr(candidates, 'create', forbidden)
    monkeypatch.setattr(candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    assert materialize(workflow, rid, plan.tasks[0], base, plan, saved) == ref
    for action in (lambda: candidates.begin_write(ref, attempt='unreserved'),
                   lambda: candidates.precheck(ref),
                   lambda: candidates.execution_binding(ref, []),
                   lambda: candidates.accept(ref, {'summary': 'unaccepted source'})):
        with pytest.raises(StateConflict, match='writer admission is not yet connected'):
            action()
    assert candidates.record(ref) == data and workflow.store.get(rid, 'rounds/T1') == rounds


async def test_creation_completed_before_materialization_consumer_reuses_exact_candidate(tmp_path, monkeypatch):
    import asyncio

    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    create, created = candidates.create, []

    def completed_then_interrupted(*args, **kwargs):
        ref = create(*args, **kwargs)
        created.append(ref)
        raise asyncio.CancelledError('Actual candidate and creation witness committed before materialization consumer')

    with monkeypatch.context() as patch:
        patch.setattr(candidates, 'create', completed_then_interrupted)
        with pytest.raises(asyncio.CancelledError):
            materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    assert len(created) == 1
    before = candidates.record(created[0])
    def forbidden(*args, **kwargs):
        pytest.fail('Known creation must not recreate a source, rewrite artifacts or start work')
    monkeypatch.setattr(candidates, 'create', forbidden)
    monkeypatch.setattr(candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    assert materialize(workflow, rid, plan.tasks[0], base, plan, saved) == created[0]
    assert materialize(workflow, rid, plan.tasks[0], base, plan, saved) == created[0]
    assert candidates.record(created[0]) == before
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('drift', ['candidate', 'origin'])
async def test_creation_return_drift_cannot_be_resampled_as_prepared_source(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    create, replacements = candidates.create, []

    def changed_after_creation(*args, **kwargs):
        ref = create(*args, **kwargs)
        key = 'workspace-candidate/' + ref.id if drift == 'candidate' else 'rounds/another-origin'
        value = ({**candidates.record(ref), 'execution_gate': {'concurrent': 'Preserve this replacement'}}
            if drift == 'candidate' else {'round': 9, 'stalled': 7})
        workflow.store.checkpoint(rid, key, value)
        replacements.append((key, value))
        return ref

    monkeypatch.setattr(candidates, 'create', changed_after_creation)
    with pytest.raises(StateConflict):
        materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    assert len(replacements) == 1
    key, value = replacements[0]
    assert workflow.store.get(rid, key) == value
    with workflow.store.connect() as db:
        rows = workflow.store.checkpoint_rows_db(db, rid, prefix='candidate-initial-repair-materialization/')
    consumers = [value for name, value in rows if not name.endswith('/created')]
    assert len(consumers) == 1 and consumers[0]['phase'] == 'creating'
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert workflow.store.get(rid, 'develop/task/T1') == saved


async def test_prepared_type_survives_mutable_marker_deletion_and_refuses_writer(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    ref = materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    data = candidates.record(ref)
    data.pop('initialization')
    data['spec'].pop('purpose')
    data['spec']['contracts'].pop(ANCHOR)
    data['baseline']['contracts'].pop(ANCHOR)
    workflow.store.checkpoint(rid, 'workspace-candidate/' + ref.id, data)
    with pytest.raises(StateConflict, match='writer admission is not yet connected'):
        candidates.begin_write(ref, attempt='must-never-reserve')
    assert candidates.record(ref) == data
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
