"""A real incoming conflict keeps its owned merge through a new scoped permit."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_delivery_refusal import refused

from auto_agents_2 import candidate_delivery_successor
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


@pytest.mark.parametrize('damage', [None, 'missing_merge'])
async def test_conflicted_scope_successor_consumes_original_merge_and_fresh_permission(tmp_path, monkeypatch, damage):
    workflow, rid, (old_key, refused_consumer), runtime_calls = await refused(
        tmp_path, monkeypatch, conflict=True, stop_after_authorization=False, stop_after_reservation=False)
    candidates = workflow.authoring.candidates
    bad = CandidateRef.model_validate(refused_consumer['candidate'])
    parent = CandidateRef.model_validate(refused_consumer['parent'])
    old_record = candidates.record(bad)
    old_permit = workflow.store.get(rid, refused_consumer['permit'])
    merge = refused_consumer['merge']
    assert merge['conflicts'] and merge['candidate'] == parent.model_dump()
    assert candidates.record(parent)['commit'] != refused_consumer['base'] == merge['incoming']
    old_files = {p: Path(bad.source, p).read_bytes() for p in ('calc.py', 'outside.py')}
    original_tests = Path(parent.source, 'tests/test_calc.py').read_bytes()
    reserve = candidate_delivery_successor.reserve
    reservations = []
    removed = []

    def exact_reservation(*args, **kwargs):
        before_head = git(workflow.project, 'rev-parse', 'HEAD')
        index = workflow.project / '.git/index'
        before_index = index.read_bytes()
        if damage:
            key = 'candidate-baseline-merge/' + merge['receipt']['hash']
            removed.append((key, workflow.store.get(rid, key)))
            assert removed[-1][1]['receipt'] == merge['receipt']
            workflow.store.checkpoint(rid, key, None)
        try:
            result = reserve(*args, **kwargs)
            reservations.append(result)
            return result
        finally:
            assert git(workflow.project, 'rev-parse', 'HEAD') == before_head
            assert index.read_bytes() == before_index

    monkeypatch.setattr(candidate_delivery_successor, 'reserve', exact_reservation)
    if damage:
        with pytest.raises(StateConflict, match='exact owned merge'):
            await workflow.start()
        assert len(removed) == 1 and workflow.store.get(rid, removed[0][0]) is None
        assert workflow.store.get(rid, 'rounds/delivery') == {'round': 1}
        assert workflow.agent.repair_calls == 1 and not reservations
        assert not list((workflow.store.root / 'worktrees' / rid).glob('delivery-scope-successor-*'))
    else:
        result = await workflow.start()
        assert result['status'] == 'SUCCEEDED' and result['data']['outcome'] == 'DELIVERED'
        assert len(reservations) == 1
        successor_key, reserved = reservations[0]
        successor = workflow.store.get(rid, successor_key)
        assert reserved['merge'] == successor['merge'] == merge
        assert successor['phase'] == 'published' and successor['spec']['allowed_paths'] == ['calc.py']
        assert successor['candidate']['id'] != bad.id
        data = candidates.record(CandidateRef.model_validate(successor['candidate']))
        assert data['initialization'] == merge['receipt'] and data['parent'] == parent.model_dump()
        assert data.get('acceptance') and data['writer']['status'] == 'cleaned'
        assert workflow.store.get(rid, successor['permit'])['outcome']['status'] == 'verified'
        assert workflow.store.get(rid, 'rounds/delivery') == {'round': 2}
        assert workflow.agent.repair_calls == 2 and workflow.store.get(rid, 'rounds/T1')['round'] == 1
        assert (workflow.project / 'calc.py').read_text() == '# user comment\ndef add(a,b): return a + b\n'
        assert (workflow.project / 'tests/test_calc.py').read_bytes() == original_tests
        assert not (workflow.project / 'outside.py').exists()
    authorization = workflow.store.get(rid, old_key + '/scope-successor-authorization')
    assert authorization['permit'] != refused_consumer['permit']
    assert authorization['permit_record']['authority_failure']['evidence']['candidate_scope_refusal']['candidate'] == bad.model_dump()
    if damage:
        successor_key = old_key + '/scope-successor/' + digest(authorization['permit'])
        assert workflow.store.get(rid, successor_key + '/preparation') is None
        assert workflow.store.get(rid, authorization['permit']) == authorization['permit_record']
    assert workflow.store.get(rid, old_key) == refused_consumer
    assert workflow.store.get(rid, refused_consumer['permit']) == old_permit
    assert candidates.record(bad) == old_record
    assert {p: Path(bad.source, p).read_bytes() for p in old_files} == old_files
    assert runtime_calls == []  # This fixture reached an actual merge conflict, not a fabricated runtime fault.


@pytest.mark.parametrize('damage', ['initialization', 'journal'])
async def test_conflict_successor_real_prepared_author_cannot_lose_merge_binding(tmp_path, monkeypatch, damage):
    from auto_agents_2.candidate_workspace import CandidateSpec

    workflow, rid, (old_key, _), _ = await refused(
        tmp_path, monkeypatch, conflict=True, stop_after_authorization=False)
    with pytest.raises(StateConflict, match='successor reserved'):
        await workflow.start()
    authorization = workflow.store.get(rid, old_key + '/scope-successor-authorization')
    key = old_key + '/scope-successor/' + digest(authorization['permit'])
    consumer = workflow.store.get(rid, key)
    spec = CandidateSpec.model_validate(consumer['spec'])
    parent = CandidateRef.model_validate(consumer['parent'])
    candidates = workflow.authoring.candidates
    prepared = []

    def before_writer(ref, *, attempt):
        prepared.append((ref, attempt))
        raise asyncio.CancelledError('Real author preparation committed before its first writer lease')

    with monkeypatch.context() as pause:
        pause.setattr(candidates, 'begin_write', before_writer)
        with pytest.raises(asyncio.CancelledError):
            await workflow.authoring.generate(spec, consumer['base'], consumer['request'],
                parent=parent, initialization=consumer['merge'])
    assert len(prepared) == 1
    ref, attempt = prepared[0]
    journal_key = 'authoring/' + digest([spec.operation, spec.generation])
    journal = workflow.store.get(rid, journal_key)
    data = candidates.record(ref)
    assert journal['status'] == 'prepared' and journal['attempt'] == attempt
    assert journal['initialization'] == data['initialization'] == consumer['merge']['receipt']
    if damage == 'initialization':
        data['initialization'] = None
        workflow.store.checkpoint(rid, candidates._key(ref.id), data)
    else:
        journal['initialization'] = None
        workflow.store.checkpoint(rid, journal_key, journal)
    before = candidates.record(ref)
    calls = list(workflow.agent.calls)
    budget = workflow.store.get(rid, 'rounds/delivery')

    def forbidden(*args, **kwargs):
        pytest.fail('Existing prepared source must not be recreated or dispatched after merge binding loss')

    monkeypatch.setattr(candidates, 'create', forbidden)
    monkeypatch.setattr(workflow.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='owner/source/producer'):
        await workflow.authoring.generate(spec, consumer['base'], consumer['request'],
            parent=parent, initialization=consumer['merge'])
    assert candidates.record(ref) == before and not before.get('writer')
    assert workflow.store.get(rid, journal_key) == journal
    assert workflow.store.get(rid, key + '/writer') is None
    assert workflow.store.get(rid, 'rounds/delivery') == budget == {'round': 2}
    assert workflow.agent.calls == calls and workflow.agent.repair_calls == 1
    candidates.verify_seal(ref, ref.seal)
