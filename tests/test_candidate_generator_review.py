"""Same-source implementation review is independent and does not accept the task."""
from pathlib import Path

import pytest
from test_candidate_generator_recheck import dispatched

from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryNeeded
from auto_agents_2.verification import VerificationService


@pytest.mark.parametrize('boundary', [None, 'reject', 'completed_invocation', 'unknown'])
async def test_production_generator_recheck_independent_review_same_source(tmp_path, monkeypatch, boundary):
    import asyncio

    from authority_review_fixtures import authority_review
    engine, rid, plan, base, original, saved = await dispatched(
        tmp_path, monkeypatch, successful_recheck=True, metadata_runtime=True)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    engine.verifier = VerificationService(engine.store.root, engine.sandbox, engine.resources)
    invoke = engine.agent.invoke
    calls = []
    async def observed(stage, context, schema, workspace, run, operation, *args, **kwargs):
        if operation.endswith('/implementation-review'):
            access = kwargs['access']
            assert access.mode == 'read_only' and not access.lease
            assert access.candidate.source == original.source and workspace == Path(original.source)
            assert [workspace.stat().st_dev, workspace.stat().st_ino] == original.directory_identity
            assert context['source_history'] and context['verification_observation']['status'] == 'valid_at_gate_entry'
            calls.append(operation)
        return await invoke(stage, context, schema, workspace, run, operation, *args, **kwargs)
    monkeypatch.setattr(engine.agent, 'invoke', observed)
    if boundary == 'reject':
        respond = engine.agent._respond
        async def rejected(stage, context, *args, **kwargs):
            if stage == 'review' and context.get('review_kind') == 'implementation':
                return authority_review(context, approved=False, summary='This same-source implementation is rejected')
            return await respond(stage, context, *args, **kwargs)
        monkeypatch.setattr(engine.agent, '_respond', rejected)
    counts = engine.store.task_origin_state(rid)
    if boundary in {'completed_invocation', 'unknown'}:
        invoke_controller = engine._invoke
        async def interrupted(stage, context, schema, work, run, operation, *args, **kwargs):
            if operation.endswith('/implementation-review'):
                if boundary == 'completed_invocation':
                    await invoke_controller(stage, context, schema, work, run, operation, *args, **kwargs)
                raise asyncio.CancelledError('Independent review boundary interrupted')
            return await invoke_controller(stage, context, schema, work, run, operation, *args, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(engine, '_invoke', interrupted)
            with pytest.raises(asyncio.CancelledError):
                await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        async def forbidden(*args, **kwargs):
            pytest.fail('Review restart must not spawn checks or another provider call')
        monkeypatch.setattr(engine.agent, 'invoke', forbidden)
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    if boundary == 'reject':
        with pytest.raises(RecoveryNeeded) as rejected:
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    else:
        with pytest.raises(StateConflict, match='outcome is unknown' if boundary == 'unknown' else 'formal task verification and acceptance still require'):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    reviewed = engine.store.get(rid, key + '/review')
    if boundary == 'unknown':
        assert reviewed['phase'] == 'launched' and not calls
    else:
        assert reviewed['phase'] == ('rejected' if boundary == 'reject' else 'approved')
        assert reviewed['review']['approved'] is (boundary != 'reject')
        assert reviewed['authority']['operation'] == calls[0] and len(calls) == 1
    assert engine.agent.implementations == 1 and not data.get('acceptance')
    if boundary != 'reject':
        assert engine.store.get(rid, 'develop/task/T1') == saved
        assert engine.store.task_origin_state(rid) == counts
    if boundary == 'reject':
        async def forbidden(*args, **kwargs):
            pytest.fail('Persisted rejected review cannot dispatch again or rerun checks')
        monkeypatch.setattr(engine.agent, 'invoke', forbidden)
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
        terminal = engine.store.get(rid, key + '/terminal')
        after = engine.store.task_origin_state(rid)
        assert terminal['failure']['failure'] == rejected.value.failure.model_dump()
        assert terminal['permit']['phase'] == terminal['cycle']['phase'] == 'completed'
        assert terminal['permit']['outcome']['tasks']['T1']['kind'] == 'review'
        assert after['budgets']['T1']['round'] == counts['budgets']['T1']['round'] == 1
        with pytest.raises(RecoveryNeeded) as replay:
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
        assert replay.value.failure == rejected.value.failure
        assert engine.store.get(rid, key + '/review') == reviewed
        assert engine.store.get(rid, 'develop/task/T1') == terminal['consumer']
        assert terminal['consumer']['request'] == saved['request']
        assert engine.store.task_origin_state(rid) == after


@pytest.mark.parametrize('drift', ['checks', 'environment', 'authority', 'source', 'cached_invocation',
                                  'identity', 'provider'])
async def test_generator_review_rejects_replaced_evidence_and_authority(tmp_path, monkeypatch, drift):
    import json

    from auto_agents_2.state_codec import put_wire_db
    engine, rid, plan, base, original, saved = await dispatched(
        tmp_path, monkeypatch, successful_recheck=True, metadata_runtime=True)
    command = engine.environments._command
    async def resolver(argv, work, env, *args, **kwargs):
        return await command(argv, work, {**env, 'AA2_SYNTHETIC_RESOLVER_READY': '1'}, *args, **kwargs)
    monkeypatch.setattr(engine.environments, '_command', resolver)
    engine.verifier = VerificationService(engine.store.root, engine.sandbox, engine.resources)
    invoke = engine._invoke
    changed = {}
    async def replaced(stage, context, schema, work, run, operation, *args, **kwargs):
        result = await invoke(stage, context, schema, work, run, operation, *args, **kwargs)
        if operation.endswith('/implementation-review') and drift != 'cached_invocation':
            key = operation.removesuffix('/implementation-review')
            if drift == 'source':
                (work / 'calc.py').write_text('preserve concurrent user modification\n')
                changed['source'] = True
            else:
                name = {'checks': engine.store.get(rid, key + '/checks')['producer'],
                        'environment': key + '/environment-result', 'authority': 'clarify',
                        'identity': 'invocation/' + operation, 'provider': 'invocation/' + operation}[drift]
                value = engine.store.get(rid, name, {})
                if drift in {'identity', 'provider'}:
                    value['identity' if drift == 'identity' else 'execution_provider'] = 'unrelated-invocation'
                else:
                    value['concurrent'] = True
                with engine.store.connect() as db:
                    put_wire_db(db, rid, name, json.dumps(value))
                changed[name] = value
        return result
    monkeypatch.setattr(engine, '_invoke', replaced)
    with pytest.raises(StateConflict):
        await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    data = engine.store.get(rid, engine.authoring.candidates._key(original.id))
    key = data['generator_recheck']
    if drift == 'cached_invocation':
        operation = key + '/implementation-review'
        protection = engine.store.get(rid, key + '/protection')['operation']
        other = engine.store.get(rid, 'invocation/' + protection)
        engine.store.checkpoint(rid, 'invocation/' + operation, other)
        changed['invocation/' + operation] = other
        async def forbidden(*args, **kwargs):
            pytest.fail('Substituted complete invocation cannot trigger another provider or command')
        monkeypatch.setattr(engine.agent, 'invoke', forbidden)
        monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
        with pytest.raises(StateConflict):
            await engine._observed_task(rid, plan.tasks[0], base, plan, {})
    else:
        assert engine.store.get(rid, key + '/review')['phase'] == 'launched'
    assert changed
    if drift == 'source':
        assert (Path(original.source) / 'calc.py').read_text() == 'preserve concurrent user modification\n'
    else:
        assert all(engine.store.get(rid, name) == value for name, value in changed.items())
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert not data.get('acceptance') and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('field', ['output', 'exit_code', 'process_exit_code', 'failure_reasons',
                                  'execution', 'producer', 'status', 'prespawn'])
async def test_review_requires_whole_independent_completed_check_envelope(tmp_path, monkeypatch, field):
    from test_candidate_generator_protection import successful

    from auto_agents_2.candidate_generator_checks import run
    from auto_agents_2.candidate_generator_environment import install
    from auto_agents_2.candidate_generator_protection import protect
    from auto_agents_2.candidate_generator_review import review
    engine, rid, plan, base, original, saved, key, ref = await successful(tmp_path, monkeypatch, metadata_runtime=True)
    await protect(engine, rid, key)
    await install(engine, rid, key)
    await run(engine, rid, key, plan.tasks[0], plan)
    checked = engine.store.get(rid, key + '/checks')
    original_producer = engine.store.get(rid, checked['producer'])
    changed = {}
    def replace():
        row = engine.store.get(rid, key + '/checks')
        if field in {'output', 'prespawn'}:
            row['checks'][0]['output'] += '\nUnverified replacement output'
        elif field in {'exit_code', 'process_exit_code'}:
            row['checks'][0][field] = 17
        elif field == 'failure_reasons':
            row['checks'][0][field] = ['unverified_replacement']
        elif field == 'execution':
            row['execution']['commands'] = []
        elif field == 'producer':
            row['producer'] += '-replacement'
            engine.store.checkpoint(rid, row['producer'], original_producer)
        else:
            row['observation']['status'] = 'started'
        engine.store.checkpoint(rid, key + '/checks', row)
        changed.update(row)
    if field == 'prespawn':
        invoke = engine._invoke
        async def before_dispatch(*args, **kwargs):
            replace()
            return await invoke(*args, **kwargs)
        monkeypatch.setattr(engine, '_invoke', before_dispatch)
    else:
        replace()
    async def forbidden(*args, **kwargs):
        pytest.fail('Changed independent check envelope cannot dispatch or rerun anything')
    monkeypatch.setattr(engine.agent, 'invoke', forbidden)
    monkeypatch.setattr(engine.sandbox, 'spawn', forbidden)
    with pytest.raises(StateConflict):
        await review(engine, rid, key, plan.tasks[0], plan, {})
    assert engine.store.get(rid, key + '/checks') == changed
    assert engine.store.get(rid, checked['producer']) == original_producer
    assert engine.store.get(rid, 'invocation/' + key + '/implementation-review') is None
    assert engine.store.get(rid, key + '/review') is None or engine.store.get(rid, key + '/review')['phase'] == 'launched'
    assert engine.store.get(rid, 'develop/task/T1') == saved and engine.agent.implementations == 1
    assert not engine.authoring.candidates.record(ref).get('acceptance')
