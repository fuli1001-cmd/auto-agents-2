"""Typed report-recovery lease and launch checks; no native provider starts."""
from copy import deepcopy

import pytest
from test_verification_recovery import blocked_workflow

from auto_agents_2.authoring import author_context
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.legacy_report_author import (
    require_native_call,
    reserve,
    reserve_author_call,
    reserve_native_call,
)
from auto_agents_2.util import digest


async def prepared(tmp_path):
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    task = plan.tasks[0]
    original = workflow.store.get(rid, 'develop/task/T1')
    consumer = reserve(workflow, rid, task, base, plan, original, {'specification': {}})
    owner = workflow.store.get(rid, consumer['legacy_report_author'])
    spec = CandidateSpec.model_validate(owner['spec'])
    candidates = workflow.authoring.candidates
    ref = candidates.create(spec, base, initialization=consumer['baseline_initialization'])
    context = author_context(spec, consumer['request'])
    journal = {'version': 1, 'request': digest([spec.model_dump(), base, context, None, owner['initialization']]),
        'candidate': ref.model_dump(), 'context': context, 'attempt': 'report-fixture', 'status': 'prepared',
        'initialization': owner['initialization']}
    key = 'authoring/' + digest([spec.operation, spec.generation])
    workflow.store.checkpoint(rid, key, journal)
    return workflow, rid, candidates, ref, key, journal, work


@pytest.mark.parametrize('damage', [None, 'budget', 'journal', 'consumer', 'source'])
async def test_report_writer_lease_uses_original_reservation_cas(tmp_path, monkeypatch, damage):
    workflow, rid, candidates, ref, key, journal, work = await prepared(tmp_path)
    before = candidates.record(ref)
    verify = candidates.verify_seal
    mutated = []
    def changed(*args, **kwargs):
        result = verify(*args, **kwargs)
        if damage and not mutated:
            mutated.append(True)
            if damage == 'budget':
                workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
            elif damage == 'journal':
                workflow.store.checkpoint(rid, key, {**journal, 'context': {'different': True}})
            elif damage == 'consumer':
                current = workflow.store.get(rid, 'develop/task/T1')
                workflow.store.checkpoint(rid, 'develop/task/T1', {**current, 'feedback': {}})
            else:
                (work / 'operator.txt').write_text('preserve')
        return result
    # Mutate at the pretransaction validation boundary, never inside its write lock.
    monkeypatch.setattr(candidates, 'require_initialization', lambda *a, **k: changed(ref, ref.seal))
    if damage:
        with pytest.raises(StateConflict):
            candidates.begin_write(ref, attempt='report-fixture')
        assert candidates.record(ref) == before
    else:
        access = candidates.begin_write(ref, attempt='report-fixture')
        assert access.candidate == ref and candidates.record(ref)['writer']['status'] == 'reserved'
    assert not workflow.agent.calls and workflow.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('damage', [None, 'marker', 'source', 'status', 'journal', 'budget'])
async def test_report_native_launch_rechecks_same_writer_without_provider(tmp_path, damage):
    workflow, rid, candidates, ref, key, journal, _ = await prepared(tmp_path)
    access = candidates.begin_write(ref, attempt='report-fixture')
    workflow.store.checkpoint(rid, key, {**journal, 'status': 'dispatched', 'access': access.model_dump()})
    operation = 'develop/task/T1/workspace/2'
    reserve_author_call(candidates, access, operation)
    native = {'input': 'fixture-native-input', 'status': 'reserved'}
    reserve_native_call(candidates, access, operation, 'candidate-dispatch/' + access.lease, native)
    data = candidates.record(ref)
    if damage == 'marker':
        data['writer'].pop('legacy_report_reservation')
    elif damage == 'status':
        data['status'] = 'QUIESCENT'
    elif damage == 'source':
        from pathlib import Path
        Path(ref.source, 'operator.txt').write_text('preserve user bytes')
    elif damage == 'journal':
        workflow.store.checkpoint(rid, key, {**journal, 'status': 'unknown'})
    elif damage == 'budget':
        workflow.store.checkpoint(rid, 'rounds/new-origin', {'round': 1})
    if damage in {'marker', 'status'}:
        workflow.store.checkpoint(rid, candidates._key(ref.id), data)
    before = deepcopy(workflow.store.get(rid, 'legacy-report-writer/' + ref.id))
    if damage:
        with pytest.raises(StateConflict):
            require_native_call(candidates, access, operation)
    else:
        require_native_call(candidates, access, operation)
        with pytest.raises(StateConflict):
            reserve_author_call(candidates, access, operation)
    assert workflow.store.get(rid, 'legacy-report-writer/' + ref.id) == before
    assert not workflow.agent.calls and workflow.store.get(rid, 'rounds/T1')['round'] == 2


async def test_report_owner_cannot_issue_second_candidate_lease_with_reset_journal(tmp_path):
    workflow, rid, candidates, first, key, journal, _ = await prepared(tmp_path)
    first_access = candidates.begin_write(first, attempt='report-fixture')
    first_record = candidates.record(first)
    owner_key = first_record['spec']['operation']
    owner = workflow.store.get(rid, workflow.store.get(rid, owner_key)['legacy_report_author'])
    spec = CandidateSpec.model_validate(owner['spec'])
    initialization = workflow.store.get(rid, owner_key)['baseline_initialization']
    second = candidates.create(spec, first_record['baseline']['commit'], initialization=initialization)
    changed = {**journal, 'candidate': second.model_dump(), 'attempt': 'second-attempt'}
    workflow.store.checkpoint(rid, key, changed)
    with pytest.raises(StateConflict, match='lease reservation'):
        candidates.begin_write(second, attempt='second-attempt')
    assert candidates.record(second)['status'] == 'PREPARED'
    assert candidates.record(first) == first_record
    binding = workflow.store.get(rid, workflow.store.get(rid, owner_key)['legacy_report_author'] + '/writer-binding')
    assert binding['candidate'] == first.model_dump() and binding['lease'] == first_access.lease
    assert workflow.store.get(rid, key) == changed and not workflow.agent.calls
