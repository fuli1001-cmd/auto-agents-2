"""The next environment attempt may not reuse the failed solver recipe."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from test_candidate_initial_repair import dispatched

from auto_agents_2 import candidate_initial_environment as initial_environment
from auto_agents_2 import candidate_initial_task as initial_task
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Change, ImplementationResult


@pytest.mark.parametrize('case', ['changed', 'cosmetic', 'budget_drift'])
async def test_initial_repair_environment_reserves_only_a_distinct_sealed_solver_recipe(tmp_path, monkeypatch, case):
    workflow, rid, plan, base, failed = await dispatched(tmp_path, monkeypatch)
    store, candidates = workflow.store, workflow.authoring.candidates
    old = CandidateRef.model_validate(failed['candidate'])
    task = plan.tasks[0]
    before, origins = deepcopy(candidates.record(old)), store.task_origin_state(rid)
    calls = []

    async def response(stage, context, schema, *args, **kwargs):
        calls.append(stage)
        if stage == 'implement':
            version = '3.12' if case == 'cosmetic' else '3.11'
            return ImplementationResult(summary='Use the original task repair permission', changes=[
                Change(path='environment.yml', content=f'# revised formatting\nname: fixture\ndependencies:\n - python={version}\n')])
        return schema.model_validate(authority_review(context, approved=True).model_dump())

    monkeypatch.setattr(workflow.agent, '_respond', response)
    sealed = await initial_task.prepare(workflow, rid, task, base, plan, failed, {'specification': {}})
    record = store.get(rid, sealed['initial_resolution_repair'])
    new = CandidateRef.model_validate(sealed['candidate'])
    key = sealed['initial_resolution_repair'] + '/environment-input'

    async def forbidden(*args, **kwargs):
        pytest.fail('A resolver-input reservation cannot dispatch or prepare an environment')

    for obj, name in ((workflow.agent, 'invoke'), (workflow.environments, 'ensure_candidate'),
                      (workflow.environments, '_command'), (workflow, '_candidate_environment')):
        monkeypatch.setattr(obj, name, forbidden)
    if case == 'budget_drift':
        store.checkpoint(rid, 'rounds/environment-other-task', {'round': 9, 'stalled': 5})
    if case != 'changed':
        with pytest.raises(StateConflict, match='unchanged Conda' if case == 'cosmetic' else 'round afterimage'):
            initial_environment.reserve(workflow, rid, record)
        assert store.get(rid, key) is None
    else:
        result = initial_environment.reserve(workflow, rid, record)
        assert result == store.get(rid, key)
        assert result['author_seal'] == result['validation_input_seal'] == new.seal
        assert result['candidate'] == new.model_dump() and result['original_failed_candidate'] == old.model_dump()
        assert result['resolver_before']['conda_solver'] != result['resolver_after']['conda_solver']
        assert result['resolver_before']['conda_file'] == result['resolver_after']['conda_file'] == 'environment.yml'

        def no_write(*args, **kwargs):
            pytest.fail('A known environment input cannot be refreshed')

        monkeypatch.setattr(store, '_put', no_write)
        assert initial_environment.reserve(workflow, rid, record) == result
    assert candidates.record(old) == before
    assert store.get(rid, 'develop/task/' + task.id) == sealed and not sealed.get('commit')
    assert store.get(rid, 'candidate-environment/' + new.id) is None and calls == ['implement', 'review']
    assert store.get(rid, 'rounds/T1')['round'] == origins['budgets']['T1']['round'] + 1


def test_initial_repair_input_checks_sealed_selector_before_reading(tmp_path, monkeypatch):
    from types import SimpleNamespace

    unsealed = tmp_path / 'unsealed.yml'
    unsealed.write_text('local unsealed fixture, must not be opened')
    ref = SimpleNamespace(source=str(tmp_path))
    plan = SimpleNamespace(environment_file='unsealed.yml')
    cfg = SimpleNamespace()

    def forbidden(*args, **kwargs):
        pytest.fail('Unsealed selector reached the dependency source parser')

    monkeypatch.setattr(initial_environment, 'dependency_source_inputs', forbidden)
    with pytest.raises(StateConflict, match='selector is not part of the exact sealed source'):
        initial_environment._dependency_inputs(cfg, ref, [], {}, plan, SimpleNamespace(entries={}))
