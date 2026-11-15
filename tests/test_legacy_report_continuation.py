"""Historical source enters one native author and the normal acceptance path."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_verification_recovery import blocked_workflow

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.workspace import tree_hash


async def legacy(tmp_path, monkeypatch):
    workflow, rid, plan, base, work, _ = await blocked_workflow(tmp_path)
    assert await workflow._refresh_legacy_task_checks(rid)
    source = tree_hash(work)
    rounds = workflow.store.get(rid, 'rounds/T1')
    def forbidden(*args, **kwargs):
        raise AssertionError('native author must not apply JSON into another source')
    monkeypatch.setattr('auto_agents_2.engine.apply_prepared', forbidden)
    monkeypatch.setattr('auto_agents_2.engine.prepare_changes', forbidden)
    return workflow, rid, plan, base, work, source, rounds


@pytest.mark.parametrize('cut', ['author', 'review', 'accept', 'commit', 'publish'])
async def test_report_continuation_reconciles_completed_boundaries_without_author_replay(tmp_path, monkeypatch, cut):
    workflow, rid, plan, base, work, source, rounds = await legacy(tmp_path, monkeypatch)
    candidates = workflow.authoring.candidates
    target = workflow.authoring if cut == 'author' else candidates if cut == 'accept' else workflow.workspaces if cut == 'commit' else workflow.store
    method = {'author': 'generate', 'accept': 'accept', 'commit': 'accept_candidate', 'publish': 'checkpoint', 'review': 'checkpoint'}[cut]
    original = getattr(target, method)
    calls = []
    if cut == 'author':
        async def after(*args, **kwargs):
            value = await original(*args, **kwargs)
            calls.append(value)
            raise asyncio.CancelledError('completed author before consumer')
    elif cut in {'accept', 'commit'}:
        def after(*args, **kwargs):
            value = original(*args, **kwargs)
            calls.append(value)
            raise asyncio.CancelledError('completed ' + cut)
    else:
        def after(run, key, value):
            original(run, key, value)
            if (cut == 'review' and key == 'develop/task/T1' and value.get('review')
                    or cut == 'publish' and key == 'rounds/T1' and workflow.store.get(rid, 'develop/task/T1', {}).get('commit')):
                calls.append(value)
                raise asyncio.CancelledError('saved ' + cut)
        if cut == 'publish':
            target, method = workflow, '_task_progress'
            original = workflow._task_progress
            def after(run, task, value, **kwargs):
                if value.get('commit'):
                    calls.append(value)
                    raise asyncio.CancelledError('consumer accepted before progress')
                return original(run, task, value, **kwargs)
    monkeypatch.setattr(target, method, after)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    monkeypatch.setattr(target, method, original)
    commit = await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert saved['commit'] == commit and len(calls) == 1
    assert [s for s, _ in workflow.agent.calls].count('implement') == 1
    assert workflow.store.get(rid, 'rounds/T1') == rounds and tree_hash(work) == source
    ref = CandidateRef.model_validate(saved['candidate'])
    assert Path(ref.source, 'calc.py').read_bytes() == (work / 'calc.py').read_bytes()
    assert ref.source != str(work) and candidates.record(ref)['writer']['status'] == 'cleaned'
    before = deepcopy(workflow.agent.calls)
    assert await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}}) == commit
    assert workflow.agent.calls == before


@pytest.mark.parametrize('damage', ['budget', 'consumer', 'review_identity', 'review_provider'])
async def test_report_result_cas_rejects_newer_inputs_without_publication(tmp_path, monkeypatch, damage):
    workflow, rid, plan, base, work, source, rounds = await legacy(tmp_path, monkeypatch)
    complete = ReviewEvidence.complete
    replacements = []
    def changed(self, run, key, checks, **kwargs):
        updates = kwargs.get('updates', {})
        saved = updates.get('develop/task/T1', {})
        if saved.get('legacy_report_author'):
            if damage == 'budget':
                slot, value = 'rounds/new-origin', {'round': 4}
            elif damage == 'consumer':
                slot = 'develop/task/T1'
                value = {**workflow.store.get(rid, slot), 'request': {'newer': True}}
            else:
                result = updates[saved['legacy_report_author'] + '/result']
                slot = next(k for k in result['producers'] if k.startswith('invocation/'))
                value = {**workflow.store.get(rid, slot), 'identity' if damage == 'review_identity' else 'execution_provider': 'replacement'}
            workflow.store.checkpoint(rid, slot, value)
            replacements.append((slot, value))
        return complete(self, run, key, checks, **kwargs)
    monkeypatch.setattr(ReviewEvidence, 'complete', changed)
    with pytest.raises(StateConflict):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert replacements and workflow.store.get(rid, replacements[0][0]) == replacements[0][1]
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert not saved.get('commit') and saved['phase'] != 'accepted'
    assert workflow.store.get(rid, saved['legacy_report_author'] + '/result') is None
    assert workflow.store.get(rid, 'rounds/T1') == rounds and tree_hash(work) == source
    assert [s for s, _ in workflow.agent.calls].count('implement') == 1


async def test_report_completed_replay_repairs_missing_success_measurement_once(tmp_path, monkeypatch):
    from auto_agents_2.util import digest
    workflow, rid, plan, base, _, _, rounds = await legacy(tmp_path, monkeypatch)
    progress = workflow._task_progress
    def cut(run, task, saved, **kwargs):
        if saved.get('commit'):
            raise asyncio.CancelledError('result committed before success observation')
        return progress(run, task, saved, **kwargs)
    monkeypatch.setattr(workflow, '_task_progress', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    monkeypatch.setattr(workflow, '_task_progress', progress)
    saved = workflow.store.get(rid, 'develop/task/T1')
    key = 'automation/observations/T1/' + digest(saved['observation_id'])
    assert workflow.store.get(rid, key) is None
    calls = deepcopy(workflow.agent.calls)
    for _ in range(2):
        assert await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}}) == saved['commit']
    observation = workflow.store.get(rid, key)
    assert observation['approved'] and observation['context']['consumer'] == saved
    assert workflow.store.get(rid, 'automation/progress/T1')['observations'] == 1
    assert workflow.store.get(rid, 'rounds/T1') == rounds and workflow.agent.calls == calls


async def test_report_completed_replay_rejects_producer_key_only_move(tmp_path, monkeypatch):
    workflow, rid, plan, base, _, _, rounds = await legacy(tmp_path, monkeypatch)
    await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    saved = workflow.store.get(rid, 'develop/task/T1')
    result = workflow.store.get(rid, saved['legacy_report_author'] + '/result')
    key = next(k for k in result['producers'] if k.startswith('candidate-verification/'))
    replacement = key + '-moved'
    workflow.store.checkpoint(rid, replacement, workflow.store.get(rid, key))
    workflow.store.checkpoint(rid, key, None)
    calls = deepcopy(workflow.agent.calls)
    with pytest.raises(StateConflict, match='exact formal producer'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert workflow.store.get(rid, key) is None and workflow.store.get(rid, replacement) == result['producers'][key]
    assert workflow.agent.calls == calls and workflow.store.get(rid, 'rounds/T1') == rounds


@pytest.mark.parametrize('kind,cut', [('checks', False), ('review', False), ('review', True)])
async def test_report_real_refusal_publishes_one_failure_without_repeating_work(tmp_path, monkeypatch, kind, cut):
    from authority_review_fixtures import authority_review

    from auto_agents_2.models import Change, ImplementationResult
    from auto_agents_2.recovery import RecoveryNeeded
    workflow, rid, plan, base, work, source, rounds = await legacy(tmp_path, monkeypatch)
    respond = workflow.agent._respond
    async def refused(stage, context, *args, **kwargs):
        result = await respond(stage, context, *args, **kwargs)
        if kind == 'checks' and stage == 'implement':
            return ImplementationResult(summary='actual failing candidate', changes=[Change(path='calc.py', content='def add(a,b): return 0\n')])
        if kind == 'review' and context.get('review_kind') == 'implementation':
            return authority_review(context, approved=False, summary='independent fixture refusal')
        return result
    monkeypatch.setattr(workflow.agent, '_respond', refused)
    observe = workflow.convergence.observe
    if cut:
        def after(*args, **kwargs):
            result = observe(*args, **kwargs)
            if kwargs.get('receipt_context', {}).get('legacy_report_failure'):
                raise asyncio.CancelledError('refusal already atomic')
            return result
        monkeypatch.setattr(workflow.convergence, 'observe', after)
    with pytest.raises(asyncio.CancelledError if cut else RecoveryNeeded):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    monkeypatch.setattr(workflow.convergence, 'observe', observe)
    saved = workflow.store.get(rid, 'develop/task/T1')
    assert saved['phase'] == 'rejected' and saved['legacy_report_failure']['kind'] == kind
    assert workflow.store.get(rid, 'task_state/T1')['evidence'] == 'failed'
    calls, budgets = deepcopy(workflow.agent.calls), workflow.store.task_origin_state(rid)
    with pytest.raises(RecoveryNeeded) as caught:
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert caught.value.failure.model_dump() == saved['legacy_report_failure']
    assert workflow.agent.calls == calls and workflow.store.task_origin_state(rid) == budgets
    assert workflow.store.get(rid, 'rounds/T1')['round'] == rounds['round']
    assert tree_hash(work) == source


async def test_report_missing_consumer_owner_cannot_fall_back_after_acceptance(tmp_path, monkeypatch):
    workflow, rid, plan, base, _, _, rounds = await legacy(tmp_path, monkeypatch)
    accept = workflow.authoring.candidates.accept
    def cut(*args, **kwargs):
        accept(*args, **kwargs)
        raise asyncio.CancelledError('accepted before task publication')
    monkeypatch.setattr(workflow.authoring.candidates, 'accept', cut)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    saved = workflow.store.get(rid, 'develop/task/T1')
    saved.pop('legacy_report_author')
    workflow.store.checkpoint(rid, 'develop/task/T1', saved)
    calls = deepcopy(workflow.agent.calls)
    with pytest.raises(StateConflict, match='immutable initialization owner'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert workflow.store.get(rid, 'develop/task/T1') == saved
    assert workflow.agent.calls == calls and workflow.store.get(rid, 'rounds/T1') == rounds


@pytest.mark.parametrize('damage', ['replacement', 'missing', 'corrupt'])
async def test_report_failure_archive_change_before_atomic_publication_is_preserved(tmp_path, monkeypatch, damage):
    from authority_review_fixtures import authority_review

    from auto_agents_2.util import digest
    workflow, rid, plan, base, work, source, rounds = await legacy(tmp_path, monkeypatch)
    respond = workflow.agent._respond
    async def refused(stage, context, *args, **kwargs):
        value = await respond(stage, context, *args, **kwargs)
        if context.get('review_kind') == 'implementation':
            return authority_review(context, approved=False, summary='real independent refusal')
        return value
    monkeypatch.setattr(workflow.agent, '_respond', refused)
    observe, replacements = workflow.convergence.observe, []
    def before_begin(*args, **kwargs):
        key = kwargs.get('receipt_context', {}).get('legacy_report_failure')
        if key:
            slot = key + '/failure-archive'
            original = workflow.store.get(rid, slot)
            if damage == 'replacement':
                replacement = workflow.artifacts.put({'different': 'retained archive'}, 'legacy_report_failure_observation')
            elif damage == 'missing':
                replacement = None
            else:
                replacement = original
                (workflow.artifacts.root / original['hash'][:2] / original['hash']).write_bytes(b'corrupt retained artifact')
            workflow.store.checkpoint(rid, slot, replacement)
            replacements.append((key, slot, replacement, workflow.store.get(rid, 'develop/task/T1'),
                                 workflow.store.get(rid, 'automation/progress/T1')))
        return observe(*args, **kwargs)
    monkeypatch.setattr(workflow.convergence, 'observe', before_begin)
    with pytest.raises(StateConflict, match='archive'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert len(replacements) == 1
    key, slot, replacement, consumer, progress = replacements[0]
    assert workflow.store.get(rid, slot) == replacement
    assert workflow.store.get(rid, 'develop/task/T1') == consumer and consumer['phase'] == 'tested'
    assert workflow.store.get(rid, key + '/failure-result') is None
    assert workflow.store.get(rid, 'automation/observations/T1/' + digest(consumer['observation_id'])) is None
    assert workflow.store.get(rid, 'automation/progress/T1') == progress
    assert workflow.store.get(rid, 'rounds/T1') == rounds and tree_hash(work) == source
    assert [stage for stage, _ in workflow.agent.calls].count('implement') == 1
