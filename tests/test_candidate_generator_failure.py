"""Real failed checks are retained once without another writer or execution."""
import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.recovery import RecoveryNeeded


@pytest.mark.parametrize('fault', [None, 'transaction', 'missing_report', 'contract'])
async def test_real_failed_checks_retain_exact_inspection_before_terminal_handoff(tmp_path, monkeypatch, fault):
    import sqlite3
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, broken_implementation=True)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    counts = engine.store.task_origin_state(rid)
    if fault == 'transaction':
        put = engine.store._put
        def failed_put(db, run, name, value):
            put(db, run, name, value)
            if name.startswith('candidate-generator-recheck/') and name.endswith('/terminal'):
                raise sqlite3.IntegrityError('Fail after actual terminal row before transaction commit')
        with monkeypatch.context() as patch:
            patch.setattr(engine.store, '_put', failed_put)
            with pytest.raises(sqlite3.IntegrityError):
                await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
        key = data['generator_recheck']
        episode = engine.store.get(rid, key)
        assert engine.store.get(rid, key + '/terminal') is None
        assert engine.store.get(rid, episode['permit_key']) == episode['permit']
        assert engine.store.get(rid, episode['cycle_key']) == episode['cycle']
        assert engine.store.get(rid, 'develop/task/T1') == saved
        assert engine.store.task_origin_state(rid) == counts
        async def no_replay(*args, **kwargs):
            pytest.fail('Rolled-back publication must reuse completed checks, not execute again')
        monkeypatch.setattr(engine.sandbox, 'spawn', no_replay)
        monkeypatch.setattr(engine.agent, 'invoke', no_replay)
    with pytest.raises(RecoveryNeeded) as observed:
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    failure = engine.store.get(rid, key + '/failure')
    terminal = engine.store.get(rid, key + '/terminal')
    episode = engine.store.get(rid, key)
    assert observed.value.failure.model_dump() == failure['failure']
    assert terminal['failure'] == failure
    assert engine.store.get(rid, episode['permit_key']) == terminal['permit']
    assert engine.store.get(rid, episode['cycle_key']) == terminal['cycle']
    assert terminal['permit']['phase'] == terminal['cycle']['phase'] == 'completed'
    assert terminal['permit']['outcome']['tasks']['T1']['status'] == 'failed'
    assert failure['failure']['kind'] == 'checks'
    assert failure['failure'] == engine.store.get(rid, key + '/verification-problem')
    checks = failure['checks']['checks']
    assert checks[0]['exit_code'] != 0 and checks[0]['process_exit_code'] != 0
    assert checks[0]['tests'] == 0 and checks[0]['report_status'] == 'valid'
    assert checks[0]['test_ids'] == ['tests.test_calc::test_sum']
    assert 'test_report_failed' in checks[0]['failure_reasons']
    assert b'<failure' in engine.artifacts.bytes(checks[0]['report'])
    assert failure['candidate']['source'] == original.source
    assert failure['candidate']['directory_identity'] == original.directory_identity
    assert engine.store.get(rid, key + '/review') is None
    async def forbidden(*args, **kwargs):
        pytest.fail('Known failed checks cannot rerun or dispatch a reviewer/author')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    completed_counts = engine.store.task_origin_state(rid)
    with pytest.raises(RecoveryNeeded) as replay:
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert replay.value.failure == observed.value.failure
    assert engine.store.get(rid, key + '/failure') == failure
    assert engine.store.get(rid, 'develop/task/T1') == terminal['consumer']
    assert terminal['consumer']['phase'] == 'rejected' and terminal['consumer']['request'] == saved['request']
    assert engine.store.task_origin_state(rid) == completed_counts and engine.agent.implementations == 1
    assert completed_counts['budgets']['T1']['round'] == counts['budgets']['T1']['round'] == 1
    assert not data.get('acceptance') and not list((engine.store.root / 'processes').glob('*.json'))
    if fault == 'missing_report':
        report = checks[0]['report']
        path = engine.artifacts.root / report['hash'][:2] / report['hash']
        path.unlink()  # Exact isolated fault: producer/report metadata stays unchanged.
        with pytest.raises(FileNotFoundError):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        assert not path.exists() and engine.store.get(rid, key + '/terminal') == terminal
        assert engine.store.task_origin_state(rid) == completed_counts
    if fault == 'contract':
        from auto_agents_2.candidate_generator_failure import finish
        from auto_agents_2.faults import StateConflict
        with pytest.raises(StateConflict, match='task or plan contract'):
            finish(engine, rid, key, plan.tasks[0].model_copy(update={'description': 'Different responsibility'}), plan, {})
        with pytest.raises(StateConflict, match='task or plan contract'):
            finish(engine, rid, key, plan.tasks[0], plan.model_copy(update={'summary': 'Different accepted plan'}), {})
        with pytest.raises(StateConflict, match='baseline changed'):
            await engine._candidate_task(rid, plan.tasks[0], '0' * 40, plan, {})
        assert engine.store.get(rid, key + '/terminal') == terminal
        assert engine.store.task_origin_state(rid) == completed_counts


@pytest.mark.parametrize('drift', ['permit', 'cycle', 'budget', 'source', 'review_invocation'])
async def test_inspection_failure_terminal_cas_preserves_drift_without_partial_progress(tmp_path, monkeypatch, drift):
    import json
    from pathlib import Path

    from authority_review_fixtures import authority_review

    from auto_agents_2.candidate_generator_failure import progress_token
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.state_codec import put_wire_db
    from auto_agents_2.util import digest
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True, broken_implementation=drift != 'review_invocation')
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    if drift == 'review_invocation':
        respond = engine.agent._respond
        async def rejected(stage, context, *args, **kwargs):
            if stage == 'review' and context.get('review_kind') == 'implementation':
                return authority_review(context, approved=False, summary='Reject the inspected implementation')
            return await respond(stage, context, *args, **kwargs)
        monkeypatch.setattr(engine.agent, '_respond', rejected)
    observe = engine.convergence.observe
    prior_progress = engine.store.get(rid, 'automation/progress/T1')
    changed = {}
    def raced(*args, **kwargs):
        key = kwargs['receipt_context']['generator_inspection']
        episode = engine.store.get(rid, key)
        if drift == 'source':
            (Path(original.source) / 'calc.py').write_text('preserve concurrent source\n')
            changed['source'] = True
        else:
            name = {'permit': episode['permit_key'], 'cycle': episode['cycle_key'], 'budget': 'rounds/unrelated',
                    'review_invocation': 'invocation/' + key + '/implementation-review'}[drift]
            value = engine.store.get(rid, name, {})
            if drift == 'review_invocation':
                value['identity'] = 'concurrent replacement'
            else:
                value['concurrent'] = True
            with engine.store.connect() as db:
                put_wire_db(db, rid, name, json.dumps(value))
            changed[name] = value
        return observe(*args, **kwargs)
    monkeypatch.setattr(engine.convergence, 'observe', raced)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    episode = engine.store.get(rid, key)
    assert changed and engine.store.get(rid, key + '/failure')
    assert engine.store.get(rid, key + '/terminal') is None
    assert engine.store.get(rid, 'automation/observations/T1/' + digest(progress_token(key))) is None
    assert engine.store.get(rid, 'automation/progress/T1') == prior_progress
    assert engine.store.get(rid, 'develop/task/T1') == saved
    assert engine.store.get(rid, episode['permit_key']) == changed.get(episode['permit_key'], episode['permit'])
    assert engine.store.get(rid, episode['cycle_key']) == changed.get(episode['cycle_key'], episode['cycle'])
    if drift == 'source':
        assert (Path(original.source) / 'calc.py').read_text() == 'preserve concurrent source\n'
    else:
        assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1 and engine.agent.implementations == 1
    assert not data.get('acceptance')


@pytest.mark.parametrize('drift', ['identity', 'authority'])
async def test_terminal_review_refusal_rechecks_current_invocation_and_authority(tmp_path, monkeypatch, drift):
    from authority_review_fixtures import authority_review

    from auto_agents_2.faults import StateConflict
    from auto_agents_2.util import digest
    engine, rid, plan, base, original, saved = await dispatched(tmp_path, monkeypatch,
        successful_recheck=True, metadata_runtime=True)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    respond = engine.agent._respond
    async def rejected(stage, context, *args, **kwargs):
        if stage == 'review' and context.get('review_kind') == 'implementation':
            return authority_review(context, approved=False, summary='Retain this independently rejected source')
        return await respond(stage, context, *args, **kwargs)
    monkeypatch.setattr(engine.agent, '_respond', rejected)
    with pytest.raises(RecoveryNeeded):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    terminal = engine.store.get(rid, key + '/terminal')
    review = terminal['failure']['review']
    counts = engine.store.task_origin_state(rid)
    name = ('invocation/' + review['input']['operation'] if drift == 'identity'
            else 'authority/reviews/' + digest(review['review']))
    changed = engine.store.get(rid, name)
    changed['identity' if drift == 'identity' else 'operation'] = 'concurrent-replacement'
    engine.store.checkpoint(rid, name, changed)
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed terminal review evidence must not rerun checks or provider')
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    assert engine.store.get(rid, name) == changed
    assert engine.store.get(rid, key + '/terminal') == terminal
    assert engine.store.get(rid, 'develop/task/T1') == terminal['consumer']
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 1
