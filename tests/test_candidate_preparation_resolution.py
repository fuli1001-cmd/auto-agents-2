"""Known metadata can produce facts, never another query or execution grant."""
import asyncio
from copy import deepcopy

import pytest
from test_candidate_environment_prerequisite import ready_case

from auto_agents_2.candidate_environment_metadata import probe, resolve
from auto_agents_2.candidate_environment_prerequisite import PREFIX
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
