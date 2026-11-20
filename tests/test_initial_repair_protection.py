"""Independent protection observation grants no execution or task acceptance."""
from copy import deepcopy
from pathlib import Path

import pytest
from test_initial_repair_response import written

from auto_agents_2 import candidate_initial_protection as protection
from auto_agents_2 import candidate_initial_repair as repair
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('boundary', [None, 'await_origin', 'result_loss', 'history_loss', 'history_cache_loss'])
async def test_initial_protection_uses_same_readonly_source_and_never_reissues_completed_review(tmp_path, monkeypatch, boundary):
    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    repair.precheck_author_output(workflow, rid, record)
    row = deepcopy(store.get(rid, candidates._key(original.id)))
    ref = CandidateRef.model_validate(row['ref'])
    calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    key = consumer['initial_resolution_repair'] + '/protection'
    respond, seen = workflow.agent._respond, []

    async def actual_source(stage, context, schema, work, run, operation, fresh=False):
        if stage == 'review':
            assert Path(work) == Path(ref.source)
            info = Path(work).stat()
            assert [info.st_dev, info.st_ino] == ref.directory_identity
            seen.append(str(work))
        return await respond(stage, context, schema, work, run, operation, fresh)

    monkeypatch.setattr(workflow.agent, '_respond', actual_source)
    if boundary == 'await_origin':
        storage = workflow._storage_boundary
        cuts = []

        async def changed(*args, **kwargs):
            await storage(*args, **kwargs)
            if not cuts:
                cuts.append(True)
                store.checkpoint(rid, 'rounds/protection-foreign', {'round': 8, 'stalled': 5})

        async def forbidden(*args, **kwargs):
            pytest.fail('Last-await owner drift must block the actual reviewer')

        monkeypatch.setattr(workflow, '_storage_boundary', changed)
        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
        with pytest.raises(StateConflict):
            await protection.observe(workflow, rid, record)
        assert cuts == [True] and store.get(rid, key + '/launch') is None
        assert store.get(rid, key + '/result') is None
        assert store.get(rid, 'rounds/protection-foreign') == {'round': 8, 'stalled': 5}
        assert workflow.agent.calls == calls
        assert not seen
    else:
        result = await protection.observe(workflow, rid, record)
        value = store.get(rid, key + '/input')
        invocation = store.get(rid, 'invocation/' + value['operation'])
        assert result['invocation'] == invocation and result['review']['approved']
        assert invocation['candidate_seal'] == ref.seal
        assert len(workflow.agent.calls) == len(calls) + 1 and workflow.agent.calls[-1][0] == 'review'
        assert seen == [ref.source]
        if boundary == 'result_loss':
            store.checkpoint(rid, 'invocation/' + value['operation'], None)
        elif boundary == 'history_loss':
            pointer = value['history']['record']['artifact']
            (workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']).unlink()
        elif boundary == 'history_cache_loss':
            store.checkpoint(rid, value['history']['producer'], None)

        def forbidden(*args, **kwargs):
            pytest.fail('Completed protection cannot recollect history, rewrite proof or redispatch')

        from auto_agents_2.source_history import SourceHistory
        for component, method in ((store, '_put'), (workflow.artifacts, 'put'),
                (candidates.artifacts, 'put'), (workflow.agent, 'invoke'), (SourceHistory, 'collect_task')):
            monkeypatch.setattr(component, method, forbidden)
        if boundary:
            with pytest.raises(StateConflict):
                await protection.observe(workflow, rid, record)
        else:
            assert await protection.observe(workflow, rid, record) == result
        assert store.get(rid, key + '/result') == result
        assert store.task_origin_state(rid) == origins
    assert candidates.record(ref) == row and not row.get('execution_gate')
    assert store.get(rid, 'develop/task/T1') == consumer


async def test_returned_initial_protection_finishes_record_after_restart_without_review_replay(tmp_path, monkeypatch):
    import asyncio

    workflow, rid, consumer, record, original = await written(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    invoke = workflow._invoke
    key = consumer['initial_resolution_repair'] + '/protection'
    before_calls, origins = list(workflow.agent.calls), store.task_origin_state(rid)
    cuts = []

    async def interrupted(stage, *args, **kwargs):
        result = await invoke(stage, *args, **kwargs)
        assert stage == 'review'
        cuts.append(result.model_dump())
        raise asyncio.CancelledError('After real completed review before controller observation')

    with monkeypatch.context() as cut:
        cut.setattr(workflow, '_invoke', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await protection.observe(workflow, rid, record)
    assert len(cuts) == 1 and store.get(rid, key + '/result') is None
    assert store.get(rid, key + '/launch') is not None
    calls = list(workflow.agent.calls)
    assert len(calls) == len(before_calls) + 1
    ref = CandidateRef.model_validate(store.get(rid, candidates._key(original.id))['ref'])
    before = deepcopy(candidates.record(ref))

    async def forbidden(*args, **kwargs):
        pytest.fail('A real returned review cannot be requested again during record recovery')

    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    result = await protection.observe(workflow, rid, record)
    assert result['review'] == cuts[0] and store.get(rid, key + '/result') == result
    assert candidates.record(ref) == before and not before.get('execution_gate')
    assert workflow.agent.calls == calls and store.task_origin_state(rid) == origins


async def test_initial_native_protection_cannot_borrow_legacy_script_admission(tmp_path, monkeypatch):
    from test_initial_repair_response import controlled_cli_response
    workflow, rid, consumer, record, original = await controlled_cli_response(tmp_path, monkeypatch)
    repair.precheck_author_output(workflow, rid, record)
    store, candidates = workflow.store, workflow.authoring.candidates
    before = deepcopy(store.get(rid, candidates._key(original.id)))
    calls = [event for event in store.events(rid) if event['kind'] == 'agent.started']
    origins = store.task_origin_state(rid)
    assert store.get(rid, 'skills/policy') is None  # Natural explicit legacy fixture, never stripped.

    def forbidden(*args, **kwargs):
        pytest.fail('Unknown normal native admission must refuse before publication or provider access')

    monkeypatch.setattr(store, '_put', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='initial_repair_native_protection_unqualified'):
        await protection.observe(workflow, rid, record)
    assert store.get(rid, consumer['initial_resolution_repair'] + '/protection/input') is None
    assert store.get(rid, candidates._key(original.id)) == before
    assert [event for event in store.events(rid) if event['kind'] == 'agent.started'] == calls
    assert store.task_origin_state(rid) == origins
