"""Pure record reconciliation, with the external complete-owner validator isolated.

These real Store transactions do not construct or qualify task/model authority.
The genuine full source/evidence/Git route is exercised by the separate 601 case.
"""
import asyncio
from types import SimpleNamespace

import pytest

from auto_agents_2 import candidate_preparation_handoff as handoff
from auto_agents_2.candidate_environment_prerequisite import PREFIX
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.store import Store


@pytest.mark.parametrize('fault', ['normal', 'owner_refusal', 'journal_drift', 'done_drift', 'write_cut'])
def test_known_completed_journal_record_reconciliation_is_exact_and_atomic(tmp_path, monkeypatch, fault):
    store = Store(tmp_path)
    rid = store.admit('synthetic pure done-record transaction', {})['id']
    ref = CandidateRef(run=rid, id='record-probe', source=str(tmp_path / 'source'), baseline={},
                       directory_identity=[1, 2], directory_mode=0o755)
    key = PREFIX + ref.id
    saved, value = {'candidate': ref.model_dump()}, {'task': {'id': 'T1'}}
    original = {'phase': 'completed', 'after': {'head': 'known-fixed-postimage'}}
    pointer = {'unit_record': 'original-controller-input'}
    store.checkpoints(rid, {key + '/input': {'input': {'controls': {'develop/done': None}}},
        key + '/task-integration-input': pointer, key + '/task-integration': original})
    engine = SimpleNamespace(store=store)
    checked = []
    def require(*args):
        checked.append(True)
        if fault == 'owner_refusal':
            raise StateConflict('Complete source/authority owner refuses publication')
        return value
    monkeypatch.setattr(handoff, 'require_reserved', require)
    if fault == 'journal_drift':
        store.checkpoint(rid, key + '/task-integration', {**original, 'after': {'head': 'external-postimage'}})
    if fault == 'done_drift':
        store.checkpoint(rid, 'develop/done', ['external-task'])
    frozen_record, frozen_done = store.get(rid, key + '/task-integration'), store.get(rid, 'develop/done')
    put = store._put
    if fault == 'write_cut':
        def cut(db, run, slot, body):
            result = put(db, run, slot, body)
            if slot == key + '/task-integration-done':
                raise asyncio.CancelledError('Known completion proof written before transaction commit')
            return result
        monkeypatch.setattr(store, '_put', cut)
    args = (engine, rid, object(), object(), saved, {}, tmp_path / 'integration', value, original)
    if fault == 'normal':
        assert handoff.finish_done(*args) == original['after']
    else:
        with pytest.raises(asyncio.CancelledError if fault == 'write_cut' else StateConflict):
            handoff.finish_done(*args)
        assert store.get(rid, key + '/task-integration') == frozen_record
        assert store.get(rid, 'develop/done') == frozen_done
        assert store.get(rid, key + '/task-integration-done') is None
    if fault == 'write_cut':
        monkeypatch.setattr(store, '_put', put)
        assert handoff.finish_done(*args) == original['after']
    if fault in {'normal', 'write_cut'}:
        assert store.get(rid, 'develop/done') == ['T1']
        assert store.get(rid, key + '/task-integration-done') == {
            'version': 1, 'input': pointer, 'journal': original, 'before': None, 'after': ['T1']}
    assert checked
