"""A normal scoped permit reserves one prospective author round, never a lease."""
import pytest
from test_candidate_initial_repair import dispatched

from auto_agents_2.candidate_environment_failure import require_owner
from auto_agents_2.candidate_initial_repair import materialize, reserve_author
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.faults import StateConflict


async def test_initial_repair_round_reservation_is_atomic_and_reused_without_dispatch(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    binding = saved['candidate_environment_failure']
    permit = workflow.store.get(rid, saved['recovery_permit'])
    before = workflow.store.get(rid, 'rounds/T1')
    updated = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    key = updated['initial_resolution_repair']
    record = workflow.store.get(rid, key)
    ref = CandidateRef.model_validate(record['candidate'])
    assert record['phase'] == 'reserved' and updated['phase'] == 'authoring'
    assert updated['previous_evidence'] == saved
    assert workflow.store.get(rid, 'rounds/T1') == {**before, 'round': before['round'] + 1}
    assert workflow.store.get(rid, saved['recovery_permit']) == permit
    data = workflow.authoring.candidates.record(ref)
    assert data['status'] == 'PREPARED' and not data.get('writer')
    assert workflow.store.get(rid, record['authoring_key']) == record['authoring']
    assert updated['generation'] == data['spec']['generation'] == before['round'] + 1
    with workflow.store.connect() as db:
        owner = require_owner(workflow.store, db, rid, binding)
    assert owner['phase'] == 'initial_author_reserved' and owner['handoff'] == key

    def forbidden(*args, **kwargs):
        pytest.fail('Reserved author round cannot allocate, rewrite evidence, install or dispatch')
    monkeypatch.setattr(workflow.authoring.candidates, 'create', forbidden)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    assert reserve_author(workflow, rid, plan.tasks[0], base, plan, updated, {'specification': {}}) == updated
    assert workflow.store.get(rid, 'rounds/T1') == {**before, 'round': before['round'] + 1}
    with pytest.raises(StateConflict, match='writer admission is not yet connected'):
        workflow.authoring.candidates.begin_write(ref, attempt='no-native-admission')


@pytest.mark.parametrize('drift', ['answer', 'origin', 'candidate'])
async def test_author_request_return_drift_cannot_reserve_round_or_replace_consumer(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    ref = materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    before_rounds = workflow.store.get(rid, 'rounds/T1')
    old_owner = workflow.store.get(rid, saved['candidate_environment_failure']['owner'])
    request, replacements = workflow._candidate_task_request, []

    def changed_request(*args, **kwargs):
        result = request(*args, **kwargs)
        if drift == 'answer':
            question = workflow.store.request(rid, 'clarify/123/0', 'Changed input', 'before-author')
            workflow.store.answer(question['id'], 'Preserve this author input change')
            replacements.append(lambda: workflow.store.question(question['id'])['answer'] == 'Preserve this author input change')
        else:
            key = 'rounds/another-origin' if drift == 'origin' else 'workspace-candidate/' + ref.id
            value = ({'round': 9, 'stalled': 7} if drift == 'origin' else
                {**workflow.authoring.candidates.record(ref), 'concurrent': 'Preserve candidate replacement'})
            workflow.store.checkpoint(rid, key, value)
            replacements.append(lambda: workflow.store.get(rid, key) == value)
        return result

    monkeypatch.setattr(workflow, '_candidate_task_request', changed_request)
    with pytest.raises(StateConflict):
        reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    assert len(replacements) == 1 and replacements[0]()
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.store.get(rid, 'rounds/T1') == before_rounds
    assert workflow.store.get(rid, saved['candidate_environment_failure']['owner']) == old_owner
    with workflow.store.connect() as db:
        assert not workflow.store.checkpoint_rows_db(db, rid, prefix='candidate-initial-repair-author/')


async def test_author_round_publication_rolls_back_every_shared_afterimage(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    materialize(workflow, rid, plan.tasks[0], base, plan, saved)
    store = workflow.store
    binding = saved['candidate_environment_failure']
    before = {key: store.get(rid, key) for key in ('develop/task/T1', 'task_state/T1', 'rounds/T1', binding['owner'])}
    put, reached = store._put, []

    def fail_after_round(db, run, key, value):
        put(db, run, key, value)
        if run == rid and key == 'rounds/T1' and value['round'] == 2:
            reached.append(True)
            raise OSError('Fault after actual round write, before owner publication')

    with monkeypatch.context() as patch:
        patch.setattr(store, '_put', fail_after_round)
        with pytest.raises(OSError, match='actual round write'):
            reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    assert reached == [True]
    assert {key: store.get(rid, key) for key in before} == before
    with store.connect() as db:
        assert not store.checkpoint_rows_db(db, rid, prefix='candidate-initial-repair-author/')
    result = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    assert result['generation'] == 2 and store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', ['origin', 'creation', 'baseline'])
async def test_reserved_author_replay_rejects_changed_budget_or_missing_original_proof(tmp_path, monkeypatch, damage):
    from auto_agents_2.state_codec import delete_query_db
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    updated = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, updated['initial_resolution_repair'])
    ref = CandidateRef.model_validate(record['candidate'])
    if damage == 'origin':
        workflow.store.checkpoint(rid, 'rounds/another-origin', {'round': 9, 'stalled': 7})
    elif damage == 'creation':
        key = 'candidate-initial-repair-materialization/' + record['initialization']['hash'] + '/created'
        with workflow.store.connect() as db:
            delete_query_db(db, 'SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?', (rid, key))
    else:
        pointer = ref.baseline
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    def forbidden(*args, **kwargs):
        pytest.fail('Reserved proof loss cannot recreate, rewrite artifacts or dispatch work')
    monkeypatch.setattr(workflow.authoring.candidates, 'create', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict):
            reserve_author(workflow, rid, plan.tasks[0], base, plan, updated, {'specification': {}})
    assert workflow.store.get(rid, 'develop/task/T1') == updated
    assert workflow.store.get(rid, updated['initial_resolution_repair']) == record
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
    if damage == 'origin':
        assert workflow.store.get(rid, 'rounds/another-origin') == {'round': 9, 'stalled': 7}


async def test_shared_authoring_service_selects_reserved_candidate_and_never_creates_another(tmp_path, monkeypatch):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    updated = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, updated['initial_resolution_repair'])
    candidates = workflow.authoring.candidates
    expected = CandidateRef.model_validate(record['candidate'])
    seen = []
    begin = candidates.begin_write

    def actual_begin(ref, *, attempt):
        assert ref == expected and attempt == record['authoring']['attempt']
        seen.append(True)
        return begin(ref, attempt=attempt)

    def forbidden(*args, **kwargs):
        pytest.fail('Shared adapter cannot create a second candidate or dispatch a still-blocked author')
    monkeypatch.setattr(candidates, 'create', forbidden)
    monkeypatch.setattr(candidates, 'begin_write', actual_begin)
    monkeypatch.setattr(workflow.authoring.agent, 'invoke', forbidden)
    # The shared service revalidates initialization before asking for the lease;
    # the next slice must supply its typed reservation context, not skip it.
    with pytest.raises(StateConflict, match='owned materialization context'):
        await workflow.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
            updated['request'], initialization=updated['baseline_initialization'])
    assert not seen
    assert workflow.store.get(rid, record['authoring_key']) == record['authoring']
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('field', ['attempt', 'request', 'candidate'])
async def test_reserved_shared_journal_replacement_cannot_reopen_or_refresh_author(tmp_path, monkeypatch, field):
    workflow, rid, plan, base, saved = await dispatched(tmp_path, monkeypatch)
    updated = reserve_author(workflow, rid, plan.tasks[0], base, plan, saved, {'specification': {}})
    record = workflow.store.get(rid, updated['initial_resolution_repair'])
    journal = {**record['authoring']}
    if field == 'candidate':
        journal[field] = saved['candidate']
    else:
        journal[field] = 'Preserve a replacement prepared journal'
    workflow.store.checkpoint(rid, record['authoring_key'], journal)

    def forbidden(*args, **kwargs):
        pytest.fail('A replacement author journal cannot allocate, regenerate or dispatch')
    monkeypatch.setattr(workflow.authoring.candidates, 'create', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring.candidates.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    for _ in range(2):
        with pytest.raises(StateConflict, match='authoring producer'):
            reserve_author(workflow, rid, plan.tasks[0], base, plan, updated, {'specification': {}})
    assert workflow.store.get(rid, record['authoring_key']) == journal
    assert workflow.store.get(rid, 'develop/task/T1') == updated
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 2
