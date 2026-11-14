"""Production candidate acceptance precedes Git and task/permit publication."""
from pathlib import Path

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict


@pytest.mark.parametrize('fault', [None, 'after_gates', 'after_acceptance', 'acceptance_transaction'])
async def test_generator_inspection_accepts_same_source_without_publishing_task(tmp_path, monkeypatch, fault):
    import asyncio
    import sqlite3
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    counts = engine.store.task_origin_state(rid)
    if fault:
        accept = engine.authoring.candidates.accept
        put = engine.store._put
        def interrupted(*args, **kwargs):
            if fault == 'after_gates':
                raise asyncio.CancelledError('Formal gates committed before candidate acceptance')
            accept(*args, **kwargs)
            raise asyncio.CancelledError('Candidate acceptance committed before its consumer')
        def rollback(db, run, name, value):
            put(db, run, name, value)
            if name.startswith('workspace-candidate/') and value.get('status') == 'ACCEPTED':
                raise sqlite3.IntegrityError('Failure after acceptance row within publication transaction')
        with monkeypatch.context() as patch:
            if fault == 'acceptance_transaction':
                patch.setattr(engine.store, '_put', rollback)
                expected = sqlite3.IntegrityError
            else:
                patch.setattr(engine.authoring.candidates, 'accept', interrupted)
                expected = asyncio.CancelledError
            with pytest.raises(expected):
                await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        current = engine.store.get(rid, engine.authoring.candidates._key(original.id))
        reservation = engine.store.get(rid, current['generator_recheck'] + '/acceptance')
        assert reservation['phase'] == ('accepted' if fault == 'after_acceptance' else 'gated')
        assert bool(current.get('acceptance')) is (fault == 'after_acceptance')
        async def no_replay(*args, **kwargs):
            pytest.fail('Acceptance restart must not execute any command or invoke a provider')
        monkeypatch.setattr(engine.sandbox, 'spawn', no_replay)
        monkeypatch.setattr(engine.agent, 'invoke', no_replay)
    with pytest.raises(StateConflict, match='private Git and task consumer handoff remain pending'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    ref = CandidateRef.model_validate(data['ref'])
    key = data['generator_recheck']
    accepted = engine.store.get(rid, key + '/acceptance')
    receipt = engine.artifacts.json(accepted['receipt'])
    assert accepted['phase'] == 'accepted' and data['status'] == 'ACCEPTED'
    assert data['acceptance'] == accepted['receipt']
    assert {'formal_checks', 'implementation_review', 'protection'} <= receipt['gates'].keys()
    assert ref.source == original.source and ref.directory_identity == original.directory_identity
    assert [Path(ref.source).stat().st_dev, Path(ref.source).stat().st_ino] == original.directory_identity
    assert data['writer'] == accepted['before']['writer'] and data['author_seal'] == accepted['before']['author_seal']
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert engine.store.task_origin_state(rid) == counts
    episode = engine.store.get(rid, key)
    assert engine.store.get(rid, episode['permit_key']) == episode['permit']
    assert not data.get('commit') and not engine.store.get(rid, 'develop/done')
    async def forbidden(*args, **kwargs):
        pytest.fail('Accepted candidate replay must not run a command or call a provider')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict, match='private Git and task consumer handoff remain pending'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert engine.store.get(rid, key + '/acceptance') == accepted
    assert engine.authoring.candidates.record(ref) == data


@pytest.mark.parametrize('drift', ['source', 'permit', 'cycle', 'budget', 'authority', 'metadata', 'returned_evidence'])
async def test_generator_acceptance_cas_never_certifies_changed_inputs(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    accept = engine.authoring.candidates.accept
    changed = {}
    def raced(ref, metadata, **kwargs):
        key = engine.authoring.candidates.record(ref)['generator_recheck']
        episode = engine.store.get(rid, key)
        if drift == 'returned_evidence':
            receipt = accept(ref, metadata, **kwargs)
            name = engine.store.get(rid, key + '/checks')['producer']
            value = {**engine.store.get(rid, name), 'concurrent': True}
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
            return receipt
        if drift == 'source':
            (Path(ref.source) / 'calc.py').write_text('preserve user postimage\n')
            changed['source'] = True
        elif drift == 'metadata':
            metadata = {**metadata, 'summary': 'Unreviewed replacement metadata'}
            changed['metadata'] = True
        else:
            name = {'permit': episode['permit_key'], 'cycle': episode['cycle_key'],
                    'budget': 'rounds/unrelated', 'authority': 'clarify'}[drift]
            value = {**engine.store.get(rid, name, {}), 'concurrent': True}
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
        return accept(ref, metadata, **kwargs)
    monkeypatch.setattr(engine.authoring.candidates, 'accept', raced)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    acceptance = engine.store.get(rid, key + '/acceptance')
    assert acceptance['phase'] == ('accepted' if drift == 'returned_evidence' else 'gated')
    assert bool(data.get('acceptance')) is (drift == 'returned_evidence')
    assert engine.store.get(rid, 'develop/task/T1') == saved and not data.get('commit')
    if drift == 'source':
        assert (Path(original.source) / 'calc.py').read_text() == 'preserve user postimage\n'
    elif drift != 'metadata':
        assert changed and all(engine.store.get(rid, name) == value for name, value in changed.items())
    else:
        assert acceptance['metadata']['summary'] == saved['implementation']['summary']
    async def forbidden(*args, **kwargs):
        pytest.fail('Stale acceptance cannot repeat a command/provider or advance a consumer')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    if drift != 'metadata':
        with pytest.raises(StateConflict):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


async def test_changed_review_before_gate_transaction_publishes_nothing(tmp_path, monkeypatch):
    from copy import deepcopy
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, before_acceptance=False)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    put = engine.artifacts.put
    captured = {}
    def replaced(value, kind='document'):
        artifact = put(value, kind)
        if kind == 'candidate_formal_checks' and not captured:
            candidate = engine.store.get(rid, engine.authoring.candidates._key(original.id))
            key = candidate['generator_recheck']
            review = deepcopy(engine.store.get(rid, key + '/review'))
            review['concurrent_revision'] = 'preserve newer review'
            captured.update(candidate=candidate, key=key, review=review,
                            counts=engine.store.task_origin_state(rid))
            engine.store.checkpoint(rid, key + '/review', review)
        return artifact
    monkeypatch.setattr(engine.artifacts, 'put', replaced)
    with pytest.raises(StateConflict, match='review changed before formal gate publication'):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert captured
    assert engine.store.get(rid, captured['key'] + '/acceptance') is None
    assert engine.store.get(rid, captured['key'] + '/review') == captured['review']
    assert engine.store.get(rid, engine.authoring.candidates._key(original.id)) == captured['candidate']
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.task_origin_state(rid) == captured['counts'] and engine.agent.implementations == 1
