"""Failed-source PlanPatch activation keeps exact preimages and owned postimages."""
import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_unknown_resolution_diagnosis import (
    test_unknown_diagnosis_can_activate_plan_patch_and_authorized_followup as scenario,
)

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery_policy import RecoveryPolicy
from auto_agents_2.store import Store
from auto_agents_2.workspace import WorkspaceManager


def capture_engine(monkeypatch):
    seen = {}
    invoke = WorkflowEngine._task
    async def task(engine, rid, *args, **kwargs):
        seen.update(engine=engine, rid=rid)
        return await invoke(engine, rid, *args, **kwargs)
    monkeypatch.setattr(WorkflowEngine, '_task', task)
    return seen


@pytest.mark.parametrize('drift', ['owner', 'active', 'permit'])
async def test_reviewed_failed_source_plan_cas_refuses_replaced_inputs(tmp_path, monkeypatch, drift):
    seen = capture_engine(monkeypatch)
    activate = Store.activate_plan_patch
    changed = {}
    def race(store, rid, identity):
        journal = store.get(rid, 'plan_revision/journal/' + identity)
        snapshot = next(row for row in journal['snapshots'].values() if row.get('failed_environment_source'))
        key = {'owner': snapshot['failed_environment_source']['owner'], 'active': 'recovery/active',
               'permit': snapshot['failed_environment_permit_key']}[drift]
        value = {**store.get(rid, key), 'concurrent_after_review': drift}
        store.checkpoint(rid, key, value)
        changed.update(key=key, value=value, journal=deepcopy(journal), plan=store.get(rid, 'plan'),
            state=store.get(rid, 'task_state/T1'), consumer=store.get(rid, 'develop/task/T1'),
            counts=store.task_origin_state(rid))
        return activate(store, rid, identity)
    monkeypatch.setattr(Store, 'activate_plan_patch', race)
    with pytest.raises(StateConflict):
        await scenario(tmp_path)
    engine, rid = seen['engine'], seen['rid']
    assert changed and engine.store.get(rid, changed['key']) == changed['value']
    assert engine.store.get(rid, 'plan') == changed['plan']
    assert engine.store.get(rid, 'task_state/T1') == changed['state']
    assert engine.store.get(rid, 'develop/task/T1') == changed['consumer']
    assert engine.store.task_origin_state(rid) == changed['counts'] and engine.agent.implementations == 1


@pytest.mark.parametrize('boundary', ['activation', 'handoff', 'permit_complete'])
async def test_failed_source_plan_restarts_from_exact_owned_boundary(tmp_path, monkeypatch, boundary):
    seen = capture_engine(monkeypatch)
    activate, handoff, complete = Store.activate_plan_patch, WorkspaceManager.handoff_candidate, RecoveryPolicy.complete
    captured = {}
    fired = []
    def stop():
        fired.append(True)
        raise asyncio.CancelledError('Completed owned plan boundary before its next consumer')
    def activated(store, rid, identity):
        journal = store.get(rid, 'plan_revision/journal/' + identity)
        snapshot = next(row for row in journal['snapshots'].values() if row.get('failed_environment_source'))
        binding = snapshot['failed_environment_source']
        captured.update(binding=binding, plan_permit=snapshot['failed_environment_permit_key'],
            source_record=deepcopy(binding['candidate_record']), journal_key='plan_revision/journal/' + identity,
            counts=store.task_origin_state(rid))
        result = activate(store, rid, identity)
        if boundary == 'activation' and not fired:
            stop()
        return result
    def handed(manager, candidates, ref, work):
        result = handoff(manager, candidates, ref, work)
        if boundary == 'handoff' and candidates.record(ref)['spec']['purpose'] == 'plan_amendment' and not fired:
            stop()
        return result
    def completed(policy, rid, key, outcome):
        result = complete(policy, rid, key, outcome)
        if boundary == 'permit_complete' and key == captured.get('plan_permit') and not fired:
            stop()
        return result
    with monkeypatch.context() as patch:
        patch.setattr(Store, 'activate_plan_patch', activated)
        patch.setattr(WorkspaceManager, 'handoff_candidate', handed)
        patch.setattr(RecoveryPolicy, 'complete', completed)
        with pytest.raises(asyncio.CancelledError):
            await scenario(tmp_path)
    engine, rid = seen['engine'], seen['rid']
    assert len(fired) == 1
    ref = CandidateRef.model_validate(captured['binding']['candidate'])
    old_bytes = (Path(ref.source) / 'package-lock.json').read_bytes()
    async def no_author(*args, **kwargs):
        pytest.fail('Completed plan author must never be dispatched again')
    monkeypatch.setattr(engine.authoring, 'generate', no_author)
    await engine.recovery.resume(rid)
    assert engine.store.get(rid, 'recovery/active') is None
    journal = engine.store.get(rid, captured['journal_key'])
    assert journal['phase'] == 'activated' and journal['handoff_completed']
    assert engine.store.get(rid, captured['plan_permit'])['phase'] == 'completed'
    assert engine.authoring.candidates.record(ref) == captured['source_record']
    assert (Path(ref.source) / 'package-lock.json').read_bytes() == old_bytes
    assert engine.store.task_origin_state(rid) == captured['counts'] and engine.agent.implementations == 1
    followup = engine.store.get(rid, 'develop/task/T1')['recovery_permit']
    assert engine.recovery_policy.validate_consumption(rid, followup, expected={'repair'})


@pytest.mark.parametrize('damage', ['missing_cycle', 'missing_consumer', 'extra_consumer', 'other_permit', 'missing_active', 'cycle_owner'])
async def test_plan_followup_dispatch_requires_one_complete_write_set(tmp_path, monkeypatch, damage):
    seen = capture_engine(monkeypatch)
    finish = Store.finish_recovery
    observed = []
    def corrupt(store, rid, updates, pending, **kwargs):
        advanced = next((value for key, value in updates.items() if key.startswith('recovery/completed/')
                         and value.get('patch_permit')), None)
        if advanced:
            updates = deepcopy(updates)
            followup = advanced['permit']
            cycle = 'recovery/cycles/' + updates[followup]['cycle_id']
            task_key = next(key for key in updates if key.startswith('develop/task/'))
            if damage == 'missing_cycle':
                updates.pop(cycle)
            elif damage == 'missing_consumer':
                updates.pop(task_key)
            elif damage == 'extra_consumer':
                updates['develop/task/unrelated'] = deepcopy(updates[task_key])
            elif damage == 'other_permit':
                updates[task_key]['recovery_permit'] = advanced['patch_permit']
            elif damage == 'missing_active':
                updates.pop('recovery/active')
            else:
                updates[cycle]['owner'] = 'unrelated-owner'
            keys = set(updates) | {cycle, task_key, 'recovery/active'}
            observed.append({key: store.get(rid, key) for key in keys})
        return finish(store, rid, updates, pending, **kwargs)
    monkeypatch.setattr(Store, 'finish_recovery', corrupt)
    with pytest.raises(StateConflict):
        await scenario(tmp_path)
    engine, rid = seen['engine'], seen['rid']
    assert len(observed) == 1 and all(engine.store.get(rid, key) == value for key, value in observed[0].items())
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('damage', ['permit_key', 'cycle_id', 'owner', 'source_hash', 'phase', 'cycle_owner'])
async def test_followup_reservation_cannot_change_derived_identity_or_cycle(tmp_path, monkeypatch, damage):
    seen = capture_engine(monkeypatch)
    apply = Store.apply_decision
    observed = []
    def corrupt(store, rid, receipt, request, result, actor, guards, updates, questions, question_keys, **kwargs):
        followup = next((key for key, value in updates.items() if key.startswith('recovery/permits/')
                         and value.get('action', {}).get('action') == 'repair'), None)
        if followup:
            updates = deepcopy(updates)
            cycle = 'recovery/cycles/' + updates[followup]['cycle_id']
            if damage == 'permit_key':
                updates[followup + '-unowned'] = updates.pop(followup)
            elif damage == 'cycle_owner':
                updates[cycle]['owner'] = 'unrelated'
            else:
                updates[followup][damage] = {'phase': 'started', 'source_hash': '0' * 64}.get(damage, 'unrelated')
            observed.append({key: store.get(rid, key) for key in set(updates) | {followup, cycle}})
        return apply(store, rid, receipt, request, result, actor, guards, updates, questions, question_keys, **kwargs)
    monkeypatch.setattr(Store, 'apply_decision', corrupt)
    with pytest.raises(StateConflict):
        await scenario(tmp_path)
    engine, rid = seen['engine'], seen['rid']
    assert len(observed) == 1 and all(engine.store.get(rid, key) == value for key, value in observed[0].items())
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1


@pytest.mark.parametrize('boundary', ['before_git', 'handoff_publication'])
@pytest.mark.parametrize('drift', ['source', 'owner', 'permit', 'budget'])
async def test_failed_plan_handoff_rechecks_original_failure_inputs(tmp_path, monkeypatch, boundary, drift):
    import json

    from auto_agents_2 import plan_candidates
    from auto_agents_2.state_codec import update_wire_db
    seen = capture_engine(monkeypatch)
    finish = plan_candidates.finish_handoff
    publish = Store.finish_plan_candidate_handoff
    handed = WorkspaceManager.handoff_candidate
    changed, git_calls = {}, []
    def mutate(store, rid, journal):
        snapshot = next(row for row in journal['snapshots'].values() if row.get('failed_environment_source'))
        binding = snapshot['failed_environment_source']
        if drift == 'source':
            path = Path(binding['candidate']['source']) / 'package.json'
            path.write_text('{"name":"preserve concurrent failure source"}')
            changed['path'] = path
        else:
            key = {'owner': binding['owner'], 'permit': snapshot['failed_environment_permit_key'],
                   'budget': 'rounds/unrelated'}[drift]
            value = {**store.get(rid, key, {}), 'concurrent_handoff': True}
            if drift == 'budget':
                store.checkpoint(rid, key, value)
            else:
                with store.connect() as db:
                    update_wire_db(db, rid, key, json.dumps(value))
            changed[key] = value
        changed['journal'] = snapshot
    def before(store, rid, work):
        pointer = store.get(rid, 'plan_revision/pending-handoff')
        if boundary == 'before_git' and pointer and not changed:
            mutate(store, rid, store.get(rid, pointer['journal']))
        return finish(store, rid, work)
    def published(store, rid, pointer, journal, candidate):
        if boundary == 'handoff_publication' and not changed:
            mutate(store, rid, journal)
        return publish(store, rid, pointer, journal, candidate)
    def git_handoff(*args, **kwargs):
        git_calls.append(True)
        return handed(*args, **kwargs)
    monkeypatch.setattr(plan_candidates, 'finish_handoff', before)
    monkeypatch.setattr(Store, 'finish_plan_candidate_handoff', published)
    monkeypatch.setattr(WorkspaceManager, 'handoff_candidate', git_handoff)
    with pytest.raises(StateConflict):
        await scenario(tmp_path)
    engine, rid = seen['engine'], seen['rid']
    assert changed and len(git_calls) == (0 if boundary == 'before_git' else 1)
    snapshot = changed.pop('journal')
    path = changed.pop('path', None)
    if path:
        assert path.read_text() == '{"name":"preserve concurrent failure source"}'
    assert all(engine.store.get(rid, key) == value for key, value in changed.items())
    assert engine.store.get(rid, snapshot['failed_environment_permit_key'])['phase'] == 'started'
    assert engine.store.get(rid, 'plan_revision/pending-handoff')
    assert engine.agent.implementations == 1 and engine.store.get(rid, 'rounds/T1')['round'] == 1
