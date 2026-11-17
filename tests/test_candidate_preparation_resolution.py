"""Known metadata can produce facts, never another query or execution grant."""
import asyncio
from copy import deepcopy

import pytest
from test_candidate_environment_prerequisite import ready_case

from auto_agents_2.candidate_environment_metadata import probe, resolve
from auto_agents_2.candidate_environment_prerequisite import PREFIX, lookup_ready
from auto_agents_2.faults import StateConflict


async def test_resolution_registered_artifact_interruption_replays_readonly(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    await probe(workflow, ref)
    put, outputs = workflow.artifacts.put, []
    def after_registered(body, kind):
        pointer = put(body, kind)
        if kind == 'environment_resolution':
            outputs.append(pointer)
            raise asyncio.CancelledError('Actual resolution artifact registered before consumer publication')
        return pointer
    monkeypatch.setattr(workflow.artifacts, 'put', after_registered)
    with pytest.raises(asyncio.CancelledError):
        await resolve(workflow, ref)
    original = workflow.store.get(rid, key + '/resolution-input')
    assert original and workflow.store.get(rid, key + '/resolution') is None
    def no_put(*args, **kwargs):
        pytest.fail('Registered resolution is readonly after interrupted publication')
    async def no_command(*args, **kwargs):
        pytest.fail('Resolution cannot run another metadata query')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    assert await resolve(workflow, ref) == outputs[0]
    assert await resolve(workflow, ref) == outputs[0]
    assert workflow.store.get(rid, key + '/resolution-input') == original
    assert len(commands) == 1


@pytest.mark.parametrize('drift', ['budget', 'metadata'])
async def test_resolution_final_publication_rechecks_original_inputs_and_preserves_drift(tmp_path, monkeypatch, drift):
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    await probe(workflow, ref)
    before = workflow.authoring.candidates.record(ref), workflow.store.get(rid, 'candidate-environment/' + ref.id)
    put, changes = workflow.artifacts.put, []
    def before_final(body, kind):
        pointer = put(body, kind)
        if kind == 'environment_resolution':
            slot = 'rounds/T1' if drift == 'budget' else key + '/metadata-observation'
            value = deepcopy(workflow.store.get(rid, slot))
            if drift == 'budget':
                value['stalled'] = 47
            else:
                value['stdout']['text'] = value['stdout']['text'].replace('"1.0"', '"9.0"')
                workflow.store.invalidate(rid, [slot])
            workflow.store.checkpoint(rid, slot, value)
            changes.append((slot, value))
        return pointer
    monkeypatch.setattr(workflow.artifacts, 'put', before_final)
    async def no_command(*args, **kwargs):
        pytest.fail('Final proof CAS does not authorize a query')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    with pytest.raises(StateConflict):
        await resolve(workflow, ref)
    assert changes and workflow.store.get(rid, changes[0][0]) == changes[0][1]
    assert workflow.store.get(rid, key + '/resolution') is None
    assert (workflow.authoring.candidates.record(ref), workflow.store.get(rid, 'candidate-environment/' + ref.id)) == before
    assert len(commands) == 1


async def test_completed_resolution_artifact_loss_cannot_republish_or_query(tmp_path, monkeypatch):
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    pointer = await resolve(workflow, ref)
    path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
    path.unlink()
    def no_put(*args, **kwargs):
        pytest.fail('Known resolution evidence loss must not be repaired')
    async def no_command(*args, **kwargs):
        pytest.fail('Known resolution evidence loss must not repeat the query')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    with pytest.raises(StateConflict):
        await resolve(workflow, ref)
    assert workflow.store.get(rid, key + '/resolution') == pointer
    assert not path.exists() and len(commands) == 1


async def test_invalid_known_metadata_remains_retained_without_another_query(tmp_path, monkeypatch):
    # This interpreter's original, frozen output intentionally lacks complete
    # package/runtime fields. A successful exit alone cannot establish facts.
    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='metadata')
    key = PREFIX + ref.id
    observation = await probe(workflow, ref)
    async def no_command(*args, **kwargs):
        pytest.fail('Invalid completed metadata cannot spend another query')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    for _ in range(2):
        with pytest.raises(StateConflict, match='Original metadata'):
            await resolve(workflow, ref)
    assert workflow.store.get(rid, key + '/metadata-observation') == observation
    assert workflow.store.get(rid, key + '/resolution-input') is None
    assert workflow.store.get(rid, key + '/resolution') is None
    assert len(commands) == 1


async def test_real_environment_reentry_publishes_exact_completion_and_preserves_failed_source(tmp_path, monkeypatch):
    from auto_agents_2 import candidate_environment_metadata as metadata
    from auto_agents_2 import candidate_environment_prerequisite as prerequisite

    workflow, rid, ref, commands, _, _, ready = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    failed = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    archived = workflow.store.get(rid, key)
    original, completed = metadata.complete, []
    async def after_complete(*args):
        value = await original(*args)
        completed.append(value)
        raise asyncio.CancelledError('Actual completed environment published before task checks')
    monkeypatch.setattr(prerequisite, 'lookup_ready', lookup_ready)
    monkeypatch.setattr(metadata, 'complete', after_complete)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(completed) == 1
    value = completed[0]
    assert value == {'version': 1, 'status': 'completed', 'final_seal': ref.seal,
        'plan_hash': failed['plan_hash'], 'environment': {**ready['observation']['environment'],
            'resolution': workflow.store.get(rid, key + '/resolution')}}
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == value
    producer = workflow.artifacts.json(workflow.store.get(rid, key + '/completion'))
    assert producer == workflow.store.get(rid, key + '/completion-input')
    assert producer['before'] == failed and producer['after'] == value
    assert workflow.store.get(rid, key) == archived
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1
    async def no_command(*args, **kwargs):
        pytest.fail('Completed preparation must not execute again')
    def no_put(*args, **kwargs):
        pytest.fail('Completed preparation must consume its exact original producer')
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    assert await original(workflow, ref) == value
    with pytest.raises(StateConflict, match='Failed preparation'):
        workflow.authoring.candidates.execution_binding(ref, [])


async def test_completion_registered_artifact_and_atomic_consumer_cuts_resume_without_commands(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import complete

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    await resolve(workflow, ref)
    failed = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    put, produced = workflow.artifacts.put, []
    def registered_cut(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_environment_revalidated':
            produced.append((deepcopy(body), pointer))
            raise asyncio.CancelledError('Actual completed artifact registered before final transaction')
        return pointer
    monkeypatch.setattr(workflow.artifacts, 'put', registered_cut)
    with pytest.raises(asyncio.CancelledError):
        await complete(workflow, ref)
    assert len(produced) == 1
    assert workflow.store.get(rid, key + '/completion') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == failed
    def no_put(*args, **kwargs):
        pytest.fail('Registered completion must not be produced again')
    async def no_command(*args, **kwargs):
        pytest.fail('Known completion cannot query or install again')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    original_put = workflow.store._put
    cuts = []
    def after_consumer(db, run, slot, body):
        result = original_put(db, run, slot, body)
        if slot == 'candidate-environment/' + ref.id and body['status'] == 'completed':
            cuts.append(True)
            assert workflow.store.checkpoint_get_db(db, run, key + '/completion') == produced[0][1]
            raise asyncio.CancelledError('Both consumer writes exist inside actual uncommitted transaction')
        return result
    monkeypatch.setattr(workflow.store, '_put', after_consumer)
    with pytest.raises(asyncio.CancelledError):
        await complete(workflow, ref)
    assert cuts == [True]
    assert workflow.store.get(rid, key + '/completion') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == failed
    monkeypatch.setattr(workflow.store, '_put', original_put)
    assert await complete(workflow, ref) == produced[0][0]['after']
    assert await complete(workflow, ref) == produced[0][0]['after']
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


@pytest.mark.parametrize('damage', ['environment', 'artifact', 'producer'])
async def test_completed_preparation_loss_or_replacement_is_readonly_refusal(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_environment_metadata import complete

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    value = await complete(workflow, ref)
    pointer = workflow.store.get(rid, key + '/completion')
    if damage == 'environment':
        changed = deepcopy(value)
        changed['environment']['resolution'] = {'hash': 'a' * 64, 'kind': 'environment_resolution', 'bytes': 1}
        workflow.store.checkpoint(rid, 'candidate-environment/' + ref.id, changed)
    elif damage == 'artifact':
        (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
    else:
        workflow.store.invalidate(rid, [key + '/completion-input'])
    before = workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)
    def no_put(*args, **kwargs):
        pytest.fail('Completed corruption cannot be repaired')
    async def no_command(*args, **kwargs):
        pytest.fail('Completed corruption cannot repeat work')
    monkeypatch.setattr(workflow.artifacts, 'put', no_put)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    with pytest.raises(StateConflict):
        await complete(workflow, ref)
    assert workflow.store.get(rid, key + '/completion') == pointer
    if damage == 'environment':
        assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == changed
    assert (workflow.authoring.candidates.record(ref), workflow.store.task_origin_state(rid)) == before
    assert len(commands) == 1


async def test_completion_final_transaction_budget_drift_preserves_failure_and_new_budget(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_metadata import complete

    workflow, rid, ref, commands, _, _, _ = await ready_case(tmp_path, monkeypatch, ready_cache='resolution')
    key = PREFIX + ref.id
    await resolve(workflow, ref)
    failed = workflow.store.get(rid, 'candidate-environment/' + ref.id)
    put, changes = workflow.artifacts.put, []
    def before_publish(body, kind):
        pointer = put(body, kind)
        if kind == 'candidate_environment_revalidated':
            changed = workflow.store.get(rid, 'rounds/T1')
            changed['stalled'] = 47
            workflow.store.checkpoint(rid, 'rounds/T1', changed)
            changes.append(changed)
        return pointer
    monkeypatch.setattr(workflow.artifacts, 'put', before_publish)
    with pytest.raises(StateConflict):
        await complete(workflow, ref)
    assert workflow.store.get(rid, 'rounds/T1') == changes[0]
    assert workflow.store.get(rid, key + '/completion') is None
    assert workflow.store.get(rid, 'candidate-environment/' + ref.id) == failed
    assert len(commands) == 1
