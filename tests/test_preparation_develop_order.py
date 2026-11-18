"""Scheduler ordering only: a delegated handoff never replaces the real validator.

No authority, acceptance or source proof is constructed by these negative probes.
The real owner validator is represented by an explicit refusal at the boundary.
"""
from types import SimpleNamespace

import pytest

from auto_agents_2 import (
    candidate_preparation_handoff,
    candidate_preparation_success,
    candidate_task_handoff,
    delivery_design_reentry,
    engine,
    task_repair_order,
)
from auto_agents_2.candidate_environment_prerequisite import PREFIX
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.store import Store


@pytest.mark.parametrize('drift', ['source', 'done'])
async def test_post_handoff_refusal_precedes_integrated_event_and_anchor_tail(tmp_path, monkeypatch, drift):
    store = Store(tmp_path)
    rid = store.admit('synthetic scheduler ordering refusal', {})['id']
    key = PREFIX + 'synthetic-candidate'
    saved = {'candidate': {'id': 'synthetic-candidate'}, 'commit': 'synthetic-commit', 'phase': 'pending'}
    store.checkpoints(rid, {'develop/task/T1': saved, key + '/input': {'unit_probe': True},
                           key + '/task-review-input': {'context': {}}})
    task = SimpleNamespace(id='T1', title='ordering probe', depends_on=[], requirement_ids=[], origin_id='T1')
    plan = SimpleNamespace(tasks=[task])
    integration = tmp_path / 'integration'
    integration.mkdir()
    scene = {'head': 'synthetic-base'}
    tail, refused = [], []
    async def boundary(*args, **kwargs):
        return None
    async def observed(*args, **kwargs):
        return saved['commit']
    def returned(*args, **kwargs):
        if drift == 'source':
            (integration / 'user-pending.txt').write_bytes(b'USER_PENDING_INPUT\n')
        else:
            store.checkpoint(rid, 'develop/done', ['T1', 'external-change'])
        return scene
    def refuse(*args, **kwargs):
        refused.append(True)
        assert ((integration / 'user-pending.txt').exists() if drift == 'source'
                else store.get(rid, 'develop/done') == ['T1', 'external-change'])
        raise StateConflict('Complete owner/evidence validator refuses post-return drift')
    def forbidden_tail(*args, **kwargs):
        tail.append(True)
        raise StateConflict('The tail is too late for integrated-event publication')
    workflow = SimpleNamespace(store=store, config=SimpleNamespace(load=lambda: SimpleNamespace(
        execution=SimpleNamespace(max_parallel_tasks=1))), _storage_boundary=boundary,
        _observed_task=observed, _finish_preparation_batch=forbidden_tail)
    monkeypatch.setattr(delivery_design_reentry, 'current_published_plan_consumer', lambda *a: None)
    monkeypatch.setattr(candidate_preparation_success, 'entry', lambda *a: None)
    monkeypatch.setattr(candidate_preparation_success, 'require_completed', refuse)
    monkeypatch.setattr(candidate_preparation_handoff, 'integrate', returned)
    monkeypatch.setattr(candidate_task_handoff, 'snapshot', lambda *a: scene)
    monkeypatch.setattr(task_repair_order, 'dispatched_repair', lambda *a: None)
    monkeypatch.setattr(engine, 'git', lambda *a: scene['head'])
    from auto_agents_2 import task_plan_continuity
    monkeypatch.setattr(task_plan_continuity, 'retained_record', lambda *a: False)
    with pytest.raises(StateConflict):
        await WorkflowEngine._develop(workflow, rid, integration, plan, {})
    assert refused == [True] and tail == []
    assert not any(row['kind'] == 'task.integrated' for row in store.events(rid))
    assert (integration / 'user-pending.txt').read_bytes() == b'USER_PENDING_INPUT\n' if drift == 'source' else (
        store.get(rid, 'develop/done') == ['T1', 'external-change'])
