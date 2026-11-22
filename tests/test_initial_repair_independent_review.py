"""Ordinary repaired task route reaches an independent readonly review."""
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_initial_repair_environment_runtime import managed_runtime_fixture

from auto_agents_2 import candidate_initial_review as review
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('drift', [False, True])
async def test_initial_repair_runs_the_actual_independent_readonly_review_once(tmp_path, monkeypatch, drift):
    workflow, rid, plan, base, failed_ref, failed_candidate, log, task, saved, owner, record, ref = (
        await managed_runtime_fixture(tmp_path, monkeypatch))
    store, candidates = workflow.store, workflow.authoring.candidates
    origin = store.task_origin_state(rid)
    context = {'specification': {}}
    key = owner + '/independent-review'
    called = []
    invoke = workflow.agent.invoke

    async def role(stage, request, schema, work, run, operation, fresh=False, *, access=None):
        if request.get('review_kind') == 'implementation':
            assert stage == 'review' and run == rid and fresh
            assert work == Path(ref.source) and access is not None and access.mode == 'read_only'
            assert access.purpose == 'implementation_review' and access.candidate == ref
            assert request['verification_observation']
            assert any(row['report_status'] == 'valid' for row in request['checks'])
            called.append(operation)
            return schema.model_validate(authority_review(request, approved=True).model_dump())
        return await invoke(stage, request, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(workflow.agent, 'invoke', role)
    if drift:
        storage = workflow._storage_boundary

        async def storage_drift(run, phase, **kwargs):
            result = await storage(run, phase, **kwargs)
            if phase == 'provider' and review._scope.get() is not None:
                store.checkpoint(rid, 'rounds/foreign-review-budget', {'round': 7, 'stalled': 2})
            return result

        monkeypatch.setattr(workflow, '_storage_boundary', storage_drift)
        with pytest.raises(StateConflict, match='round afterimage'):
            await workflow._task(rid, task, base, plan, context)
        assert called == [] and store.get(rid, key + '/input') is not None
        assert store.get(rid, key + '/launch') is None and store.get(rid, key + '/result') is None
    else:
        with pytest.raises(StateConflict, match='repair accepted; exact task terminal continuation'):
            await workflow._task(rid, task, base, plan, context)
        data = candidates.record(ref)
        acceptance = candidates.artifacts.json(data['acceptance'])
        assert data['status'] == 'ACCEPTED' and acceptance['seal'] == ref.seal and not data.get('commit')
        assert {'formal_checks', 'implementation_review'} <= acceptance['gates'].keys()
        assert candidates.artifacts.json(acceptance['metadata'])['output_protocol'] == 'workspace-files-v1'
        with pytest.raises(StateConflict, match='writer admission'):
            candidates.retain_gate(ref, 'implementation_review', [data['acceptance']], passed=True)
        result = store.get(rid, key + '/result')
        assert result['review']['approved'] is True and called == [store.get(rid, key + '/launch')['operation']]
        assert result['invocation'] == store.get(rid, 'invocation/' + called[0])

        async def forbidden(*args, **kwargs):
            pytest.fail('Completed repair must not repeat the author, checks, runtime or readonly reviewer')

        monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
        monkeypatch.setattr(workflow, '_run_checks', forbidden)
        monkeypatch.setattr(workflow.environments, '_command', forbidden)
        with pytest.raises(StateConflict, match='repair accepted; exact task terminal continuation'):
            await workflow._task(rid, task, base, plan, context)
        assert store.get(rid, key + '/result') == result and store.task_origin_state(rid) == origin
        assert candidates.record(ref) == data
    assert store.get(rid, 'develop/task/T1') == saved
    assert bool(candidates.record(ref).get('acceptance')) is (not drift)
    assert candidates.record(failed_ref) == failed_candidate
    assert log.read_text().splitlines() == ['old', 'new']
