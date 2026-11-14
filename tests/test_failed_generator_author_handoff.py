"""Typed failed-source author reservation, lease and final-publication fault cases."""
import asyncio

import pytest
from test_candidate_environment_repair import dispatched

from auto_agents_2.faults import StateConflict
from auto_agents_2.util import digest


async def before_writer(tmp_path, monkeypatch):
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    candidates = engine.authoring.candidates
    captured = {}
    def stop(ref, *, attempt):
        assert candidates.record(ref)['spec']['generation'] == 2
        captured.update(ref=ref, attempt=attempt)
        raise asyncio.CancelledError('Prepared producer retained before lease')
    with monkeypatch.context() as patch:
        patch.setattr(candidates, 'begin_write', stop)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    assert captured and engine.agent.implementations == 1
    assert engine.store.get(rid, 'rounds/T1')['round'] == 2
    return engine, rid, plan, base, old, captured['ref'], captured['attempt']


@pytest.mark.parametrize('drift', ['answer', 'completed_permit', 'cycle', 'state', 'producer'])
async def test_lease_transaction_rejects_drift_after_seal_validation(tmp_path, monkeypatch, drift):
    engine, rid, plan, base, old, ref, attempt = await before_writer(tmp_path, monkeypatch)
    candidates = engine.authoring.candidates
    saved = engine.store.get(rid, 'develop/task/T1')
    journal_key = 'authoring/' + digest(['develop/task/T1', 2])
    verify = candidates.verify_seal
    changed = {}
    seen = []
    def race(candidate, seal):
        result = verify(candidate, seal)
        if candidate.id == ref.id and not seen:
            seen.append(True)
            if drift == 'answer':
                q = engine.store.request(rid, 'clarify/lease-race/0', 'Concurrent answer', 'fixture')
                engine.store.answer(q['id'], 'preserve newer input')
                changed['question'] = q['id']
            else:
                key = (saved['recovery_permit'] if drift == 'completed_permit' else
                    'recovery/cycles/' + engine.store.get(rid, saved['recovery_permit'])['cycle_id'] if drift == 'cycle' else
                    'task_state/T1' if drift == 'state' else journal_key)
                value = engine.store.get(rid, key)
                if drift == 'completed_permit':
                    value = {**value, 'phase': 'completed', 'outcome': {'expected_tasks': ['T1'], 'tasks': {
                        'T1': {'status': 'verified', 'commit': '0' * 40}}}}
                elif drift == 'state':
                    value = {**value, 'implementation': 'accepted', 'evidence': 'valid'}
                elif drift == 'producer':
                    value = {**value, 'context': {**value['context'], 'concurrent_producer': True}}
                else:
                    value = {**value, 'concurrent_cycle': True}
                engine.store.checkpoint(rid, key, value)
                changed[key] = engine.store.get(rid, key)
        return result
    monkeypatch.setattr(candidates, 'verify_seal', race)
    with pytest.raises(StateConflict):
        candidates.begin_write(ref, attempt=attempt)
    assert seen and candidates.record(ref)['status'] == 'PREPARED' and not candidates.record(ref).get('writer')
    assert engine.store.get(rid, 'candidate-failed-repair-writer/' + ref.id) is None
    for key, value in changed.items():
        assert (engine.store.question(value)['answer'] == 'preserve newer input' if key == 'question'
                else engine.store.get(rid, key) == value)
    assert engine.store.get(rid, 'rounds/T1')['round'] == 2 and engine.agent.implementations == 1


@pytest.mark.parametrize('drift', ['answer', 'permit', 'cycle', 'budget'])
async def test_terminal_transaction_cannot_publish_over_new_inputs(tmp_path, monkeypatch, drift):
    from auto_agents_2.review_evidence import ReviewEvidence
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    complete = ReviewEvidence.complete
    before = {}
    def race(service, run, key, checks, **kwargs):
        updates = kwargs.get('updates', {})
        terminal = next((row for name, row in updates.items()
            if name.startswith('candidate-failed-repair-author/') and name.endswith('/result')), None)
        if terminal:
            if drift == 'answer':
                q = engine.store.request(rid, 'clarify/terminal-race/0', 'Concurrent answer', 'fixture')
                engine.store.answer(q['id'], 'keep this answer')
            else:
                name = (saved['recovery_permit'] if drift == 'permit' else terminal['cycle_key'] if drift == 'cycle'
                        else 'rounds/parallel-origin')
                value = engine.store.get(rid, name, {})
                engine.store.checkpoint(rid, name, {**value, 'concurrent_terminal_input': True,
                    **({'round': 7} if drift == 'budget' else {})})
            before.update({name: engine.store.get(rid, name) for name in updates})
        return complete(service, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', race)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    assert before and {name: engine.store.get(rid, name) for name in before} == before
    assert not engine.store.get(rid, 'develop/task/T1').get('commit')
    assert engine.agent.implementations == 2 and engine.store.get(rid, 'rounds/T1')['round'] == 2
    assert not any(value for key, value in before.items() if key.endswith('/result'))


async def test_completed_repair_replays_readonly_but_cannot_issue_writer(tmp_path, monkeypatch):
    from auto_agents_2.candidate_environment_repair import require_initialization
    from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    commit = await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    accepted = engine.store.get(rid, 'develop/task/T1')
    ref = CandidateRef.model_validate(accepted['candidate'])
    spec = CandidateSpec.model_validate(engine.authoring.candidates.record(ref)['spec'])
    counters = engine.store.get(rid, 'rounds/T1')
    async def forbidden(*args, **kwargs):
        pytest.fail('Completed action must not author, install or check again')
    monkeypatch.setattr(engine.authoring, 'generate', forbidden)
    monkeypatch.setattr(engine, '_checks', forbidden)
    monkeypatch.setattr(engine.environments, '_command', forbidden)
    assert await engine._task(rid, plan.tasks[0], base, plan, {'specification': {}}) == commit
    with pytest.raises(StateConflict, match='unused original permit'):
        require_initialization(engine.authoring.candidates, spec, base, accepted['baseline_initialization'],
            writing=True, ref=ref, attempt='completed-action-cannot-write')
    assert engine.store.get(rid, 'rounds/T1') == counters and engine.agent.implementations == 2


@pytest.mark.parametrize('cut', ['native_reservation', 'pre_spawn'])
async def test_removed_writer_marker_cannot_fall_through_to_native_spawn(tmp_path, monkeypatch, cut):
    from types import SimpleNamespace

    from auto_agents_2.candidate_workspace import CandidateWorkspace
    from auto_agents_2.models import ImplementationMetadata
    from auto_agents_2.providers import ProviderRouter
    from auto_agents_2.transports import CodexTransport
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    captured = {}
    async def before_agent(stage, context, schema, work, run, operation, fresh=False, *, access):
        captured.update(stage=stage, context=context, schema=schema, work=work, run=run, operation=operation, access=access)
        raise asyncio.CancelledError('Logical call reserved; no transport started')
    with monkeypatch.context() as patch:
        patch.setattr(engine.authoring.agent, 'invoke', before_agent)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    assert captured['schema'] is ImplementationMetadata and engine.agent.implementations == 1
    access = captured['access']
    native = engine.store.root / 'fake-native'
    native.mkdir()
    transport = CodexTransport()
    monkeypatch.setattr(transport, 'native_home', lambda _: native)
    router = ProviderRouter(engine.config, engine.store, engine.sandbox, transports={'codex': transport})
    effective = {'kind': 'codex', 'provider': 'codex', 'binary': '/usr/bin/false', 'model': 'EXAMPLE_MODEL',
        'effort': 'high', 'native_profile': '', 'level': 'fixture', 'prompt_profile': '', 'args': [],
        'environment': {'CODEX_HOME': str(native)}, 'fingerprint': digest('no-launch-repair-fixture')}
    monkeypatch.setattr(router, 'effective', lambda *args: effective)
    monkeypatch.setattr(router, '_prepare_context', lambda *args: SimpleNamespace(
        payload={'fixture': 'inlined writer transport'}, version='fixture-inline', purpose='implement', selections=[], reference_map={}))
    changed = []
    def remove_marker():
        data = engine.authoring.candidates.record(access.candidate)
        data['writer'].pop('failed_repair_reservation')
        engine.store.checkpoint(rid, 'workspace-candidate/' + access.candidate.id, data)
        changed.append(data)
    if cut == 'native_reservation':
        verify = CandidateWorkspace.verify_seal
        def race(candidates, candidate, seal):
            value = verify(candidates, candidate, seal)
            if candidate.id == access.candidate.id and not changed:
                remove_marker()
            return value
        monkeypatch.setattr(CandidateWorkspace, 'verify_seal', race)
    else:
        argv = transport.argv
        def race(*args, **kwargs):
            result = argv(*args, **kwargs)
            remove_marker()
            return result
        monkeypatch.setattr(transport, 'argv', race)
    async def no_spawn(*args, **kwargs):
        pytest.fail('Missing typed writer reservation cannot launch any process')
    monkeypatch.setattr(router.sandbox, 'spawn', no_spawn)
    with pytest.raises(StateConflict, match='reservation'):
        await router.invoke(captured['stage'], captured['context'], captured['schema'], captured['work'], rid,
                            captured['operation'], fresh=True, access=access)
    assert len(changed) == 1
    assert engine.authoring.candidates.record(access.candidate) == changed[0]
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 2
    assert not list((engine.store.root / 'processes').glob('*.json'))


@pytest.mark.parametrize('damage', ['failed_accepted_task', 'failed_valid_state', 'permit_scope', 'cycle_field'])
async def test_terminal_postimages_must_derive_from_this_consumer(tmp_path, monkeypatch, damage):
    from auto_agents_2.review_evidence import ReviewEvidence
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    complete = ReviewEvidence.complete
    observed = []
    def corrupt(service, run, key, checks, **kwargs):
        import copy
        updates = kwargs.get('updates', {})
        terminal_key = next((name for name in updates if name.startswith('candidate-failed-repair-author/') and name.endswith('/result')), None)
        if terminal_key:
            updates = copy.deepcopy(updates)
            terminal = updates[terminal_key]
            if damage.startswith('failed_'):
                terminal['outcome'] = {'status': 'failed', 'kind': 'checks', 'evidence': 'develop/task/T1', 'observation': digest('forged failure')}
                terminal['consumer'] = engine.store.get(rid, 'develop/task/T1')
                result = {'expected_tasks': ['T1'], 'tasks': {'T1': terminal['outcome']}}
                terminal['permit'].update(outcome=result, outcome_hash=digest(result))
                terminal['cycle']['outcomes'] = result
                if damage == 'failed_valid_state':
                    updates['develop/task/T1'] = terminal['consumer']
            elif damage == 'permit_scope':
                terminal['permit']['task_scopes']['T1'].append('unapproved.py')
            else:
                terminal['cycle']['owner'] = 'another-origin'
            updates[saved['recovery_permit']] = terminal['permit']
            updates[terminal['cycle_key']] = terminal['cycle']
            observed.append({name: engine.store.get(rid, name) for name in updates})
            kwargs = {**kwargs, 'updates': updates}
        return complete(service, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', corrupt)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    assert len(observed) == 1 and {name: engine.store.get(rid, name) for name in observed[0]} == observed[0]
    assert not engine.store.get(rid, 'develop/task/T1').get('commit')
    assert engine.agent.implementations == 2 and engine.store.get(rid, 'rounds/T1')['round'] == 2


@pytest.mark.parametrize('target', ['task', 'state'])
async def test_completed_terminal_cannot_republish_different_postimages(tmp_path, monkeypatch, target):
    from auto_agents_2.review_evidence import ReviewEvidence
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    consumer = engine.store.get(rid, 'develop/task/T1')
    terminal_key = consumer['failed_generator_repair'] + '/result'
    terminal = engine.store.get(rid, terminal_key)
    updates = {terminal_key: terminal, 'develop/task/T1': consumer,
        'task_state/T1': engine.store.get(rid, 'task_state/T1'), saved['recovery_permit']: terminal['permit'],
        terminal['cycle_key']: terminal['cycle']}
    # An actual identical retry is allowed; it cannot turn into a mutation.
    ReviewEvidence(engine.store).complete(rid, 'develop/review-evidence/T1', consumer['checks'], updates=updates)
    name = 'develop/task/T1' if target == 'task' else 'task_state/T1'
    before = {key: engine.store.get(rid, key) for key in updates}
    updates[name] = {**updates[name], 'unrelated_republication': True}
    with pytest.raises(StateConflict, match='exact no-op'):
        ReviewEvidence(engine.store).complete(rid, 'develop/review-evidence/T1', consumer['checks'], updates=updates)
    assert {key: engine.store.get(rid, key) for key in before} == before
    assert engine.agent.implementations == 2 and engine.store.get(rid, 'rounds/T1')['round'] == 2


async def test_terminal_hash_must_come_from_real_seal_at_first_publication(tmp_path, monkeypatch):
    import copy

    from auto_agents_2.review_evidence import ReviewEvidence
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    complete = ReviewEvidence.complete
    observed = []
    def race(service, run, key, checks, **kwargs):
        updates = kwargs.get('updates', {})
        result_key = next((name for name in updates if name.startswith('candidate-failed-repair-author/') and name.endswith('/result')), None)
        if result_key:
            current = engine.store.get(rid, 'develop/task/T1')
            engine.store.checkpoint(rid, 'develop/task/T1', {**current, 'source_hash': '0' * 64})
            updates = copy.deepcopy(updates)
            terminal = updates[result_key]
            terminal['consumer']['source_hash'] = '0' * 64
            terminal['outcome']['source_hash'] = '0' * 64
            terminal['permit']['outcome']['tasks']['T1']['source_hash'] = '0' * 64
            terminal['permit']['outcome_hash'] = digest(terminal['permit']['outcome'])
            terminal['cycle']['outcomes'] = terminal['permit']['outcome']
            updates['develop/task/T1'] = terminal['consumer']
            updates[saved['recovery_permit']] = terminal['permit']
            updates[terminal['cycle_key']] = terminal['cycle']
            observed.append({name: engine.store.get(rid, name) for name in updates})
            kwargs = {**kwargs, 'updates': updates}
        return complete(service, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', race)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    assert observed and {name: engine.store.get(rid, name) for name in observed[0]} == observed[0]
    assert not engine.store.get(rid, 'develop/task/T1').get('commit')


@pytest.mark.parametrize('refusal', ['checks', 'review'])
async def test_actual_repair_refusal_is_terminal_without_repeating_author(tmp_path, monkeypatch, refusal):
    from pathlib import Path

    from authority_review_fixtures import authority_review

    from auto_agents_2.models import Change
    from auto_agents_2.recovery import RecoveryNeeded
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    respond = engine.agent._respond
    reviews = []
    async def reject(stage, context, schema, work, run, operation, fresh=False):
        result = await respond(stage, context, schema, work, run, operation, fresh)
        if stage == 'implement' and refusal == 'checks':
            result.changes.append(Change(path='calc.py', content='def add(a, b):\n    return 0\n'))
        if '/candidate-review/' in operation:
            reviews.append(operation)
            if refusal == 'review':
                result = authority_review(context, approved=False, summary='Independent fixture rejection')
        return result
    monkeypatch.setattr(engine.agent, '_respond', reject)
    with pytest.raises(RecoveryNeeded) as caught:
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    consumer = engine.store.get(rid, 'develop/task/T1')
    terminal = engine.store.get(rid, consumer['failed_generator_repair'] + '/result')
    assert terminal['outcome']['status'] == 'failed'
    assert caught.value.failure.kind == refusal
    assert consumer['phase'] == 'rejected' and not consumer.get('commit')
    assert bool(reviews) == (refusal == 'review')
    assert (Path(old.source) / 'package-lock.json').read_bytes() == b''
    counts = engine.store.task_origin_state(rid)
    permit = engine.store.get(rid, consumer['recovery_permit'])
    assert permit['phase'] == 'completed' and permit['outcome']['tasks']['T1']['status'] == 'failed'
    async def forbidden(*args, **kwargs):
        pytest.fail('Terminal refusal needs a new independent decision, never repeat work')
    monkeypatch.setattr(engine.authoring, 'generate', forbidden)
    monkeypatch.setattr(engine, '_checks', forbidden)
    with pytest.raises(RecoveryNeeded) as resumed:
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert resumed.value.failure == caught.value.failure
    assert engine.store.get(rid, 'develop/task/T1') == consumer
    assert engine.store.get(rid, consumer['recovery_permit']) == permit
    assert engine.store.task_origin_state(rid) == counts and engine.agent.implementations == 2


@pytest.mark.parametrize('refusal', ['checks', 'review'])
@pytest.mark.parametrize('interrupt', [False, True])
async def test_failed_repair_progress_preserves_historical_budget_and_recovers(tmp_path, monkeypatch, refusal, interrupt):
    from authority_review_fixtures import authority_review

    from auto_agents_2.models import Change
    from auto_agents_2.recovery import RecoveryNeeded
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    # A retained controller evaluation fixes the historical best. This synthetic
    # history grants no authority; the new failure below runs real fixture checks.
    engine.convergence.observe(rid, 'T1', ['prior-completed-fixture-check'],
        {'criteria': {'historical-required-check': True}})
    respond = engine.agent._respond
    async def reject(stage, context, schema, work, run, operation, fresh=False):
        result = await respond(stage, context, schema, work, run, operation, fresh)
        if stage == 'implement' and refusal == 'checks':
            result.changes.append(Change(path='calc.py', content='def add(a, b):\n    return 0\n'))
        if '/candidate-review/' in operation and refusal == 'review':
            return authority_review(context, approved=False, summary='Actual independent fixture rejection')
        return result
    monkeypatch.setattr(engine.agent, '_respond', reject)
    progress = engine._task_progress
    cuts = []
    def cut(*args, **kwargs):
        result = progress(*args, **kwargs)
        if interrupt and kwargs.get('checked') and not cuts:
            cuts.append(True)
            raise asyncio.CancelledError('Completed atomic failure observation before terminal publication')
        return result
    monkeypatch.setattr(engine, '_task_progress', cut)
    with pytest.raises(asyncio.CancelledError if interrupt else RecoveryNeeded):
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    consumer = engine.store.get(rid, 'develop/task/T1')
    count = engine.store.get(rid, 'rounds/T1')
    assert count['round'] == 2 and count['stalled'] == 1
    observation_key = 'automation/observations/T1/' + digest(consumer['observation_id'])
    observed = engine.store.get(rid, observation_key)
    assert observed['budget_before']['stalled'] == 0 and observed['budget_after'] == count
    if interrupt:
        assert engine.store.get(rid, consumer['failed_generator_repair'] + '/result') is None
        assert engine.store.get(rid, consumer['recovery_permit'])['phase'] == 'started'
    async def no_repeat(*args, **kwargs):
        pytest.fail('Completed observation must finish the same refusal without repeated work')
    monkeypatch.setattr(engine, '_checks', no_repeat)
    monkeypatch.setattr(engine.authoring, 'generate', no_repeat)
    monkeypatch.setattr(engine.agent, 'invoke', no_repeat)
    monkeypatch.setattr(engine.environments, '_command', no_repeat)
    for _ in range(2):
        with pytest.raises(RecoveryNeeded) as caught:
            await engine._task(rid, plan.tasks[0], base, plan, {'specification': {}})
        assert caught.value.failure.kind == refusal
    assert engine.store.get(rid, 'rounds/T1') == count
    assert engine.store.get(rid, observation_key) == observed
    terminal = engine.store.get(rid, consumer['failed_generator_repair'] + '/result')
    assert terminal['permit']['phase'] == 'completed' and terminal['outcome']['status'] == 'failed'
    assert engine.store.get(rid, 'develop/task/T1') == terminal['consumer']
    assert engine.agent.implementations == 2


@pytest.mark.parametrize('drift', ['budget', 'new_origin', 'observation'])
async def test_failed_progress_receipt_does_not_authorize_external_budget_changes(tmp_path, monkeypatch, drift):
    from auto_agents_2.models import Change
    engine, rid, plan, base, old, saved = await dispatched(tmp_path)
    respond = engine.agent._respond
    async def broken(stage, context, schema, work, run, operation, fresh=False):
        result = await respond(stage, context, schema, work, run, operation, fresh)
        if stage == 'implement':
            result.changes.append(Change(path='calc.py', content='def add(a, b):\n    return 0\n'))
        return result
    monkeypatch.setattr(engine.agent, '_respond', broken)
    progress = engine._task_progress
    changed = {}
    def race(*args, **kwargs):
        result = progress(*args, **kwargs)
        if kwargs.get('checked'):
            consumer = engine.store.get(rid, 'develop/task/T1')
            name = ('rounds/T1' if drift == 'budget' else 'rounds/unrelated-origin' if drift == 'new_origin'
                    else 'automation/observations/T1/' + digest(consumer['observation_id']))
            value = engine.store.get(rid, name, {})
            value = {**value, 'stalled': 9} if drift != 'observation' else {**value, 'budget_after': {'round': 2, 'stalled': 9}}
            engine.store.checkpoint(rid, name, value)
            changed[name] = engine.store.get(rid, name)
            changed['consumer'] = consumer
            changed['permit'] = engine.store.get(rid, consumer['recovery_permit'])
        return result
    monkeypatch.setattr(engine, '_task_progress', race)
    with pytest.raises(StateConflict):
        await engine._task(rid, plan.tasks[0], base, plan, {'specification': {'description': 'addition'}})
    consumer = changed.pop('consumer')
    permit = changed.pop('permit')
    assert {name: engine.store.get(rid, name) for name in changed} == changed
    assert engine.store.get(rid, 'develop/task/T1') == consumer
    assert engine.store.get(rid, consumer['recovery_permit']) == permit and permit['phase'] == 'started'
    assert engine.store.get(rid, consumer['failed_generator_repair'] + '/result') is None
    assert engine.agent.implementations == 2


async def test_terminal_cannot_substitute_another_genuinely_accepted_candidate(tmp_path, monkeypatch):
    import copy

    from test_candidate_environment_failure import fail, prepared
    from test_workflow import CodingAgent

    from auto_agents_2.candidate_workspace import CandidateRef
    from auto_agents_2.review_evidence import ReviewEvidence
    case = prepared(tmp_path)
    engine, rid, plan, base, context = case
    other_task = plan.tasks[0].model_copy(update={'id': 'T2', 'origin_id': 'T2'})
    plan.tasks.append(other_task)
    engine.store.checkpoints(rid, {'plan': plan.model_dump(), 'task_origins': {'T1': 'T1', 'T2': 'T2'}})
    respond = engine.agent._respond
    async def other_author(stage, ctx, schema, work, run, operation, fresh=False):
        if stage == 'implement' and ctx['task']['id'] == 'T2':
            return await CodingAgent._respond(engine.agent, stage, ctx, schema, work, run, operation, fresh)
        return await respond(stage, ctx, schema, work, run, operation, fresh)
    monkeypatch.setattr(engine.agent, '_respond', other_author)
    other_commit = await engine._task(rid, other_task, base, plan, context)
    other = engine.store.get(rid, 'develop/task/T2')
    other_data = engine.authoring.candidates.record(CandidateRef.model_validate(other['candidate']))
    assert other['commit'] == other_commit and other_data['acceptance']
    boundary, saved, old = await fail(case)
    await engine._wait_prerequisite(rid, boundary)
    await engine.recovery.resume(rid)
    complete = ReviewEvidence.complete
    observed = []
    def replace(service, run, key, checks, **kwargs):
        updates = kwargs.get('updates', {})
        terminal_key = next((name for name in updates if name.startswith('candidate-failed-repair-author/') and name.endswith('/result')), None)
        if terminal_key:
            updates = copy.deepcopy(updates)
            terminal = updates[terminal_key]
            terminal['consumer'].update({name: other[name] for name in ('candidate', 'workspace', 'source_hash', 'commit', 'checks', 'review')})
            terminal['candidate_record'] = other_data
            terminal['outcome'].update(commit=other_commit, source_hash=other['source_hash'])
            terminal['permit']['outcome']['tasks']['T1'] = terminal['outcome']
            terminal['permit']['outcome_hash'] = digest(terminal['permit']['outcome'])
            terminal['cycle']['outcomes'] = terminal['permit']['outcome']
            updates['develop/task/T1'] = terminal['consumer']
            updates[terminal['consumer']['recovery_permit']] = terminal['permit']
            updates[terminal['cycle_key']] = terminal['cycle']
            observed.append({name: engine.store.get(rid, name) for name in updates})
            kwargs = {**kwargs, 'updates': updates}
        return complete(service, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', replace)
    with pytest.raises(StateConflict, match='cannot replace the checked candidate'):
        await engine._task(rid, plan.tasks[0], base, plan, context)
    assert observed and {name: engine.store.get(rid, name) for name in observed[0]} == observed[0]
    assert engine.store.get(rid, 'develop/task/T2') == other
    assert engine.authoring.candidates.record(CandidateRef.model_validate(other['candidate'])) == other_data
