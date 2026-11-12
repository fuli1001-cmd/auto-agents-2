"""A scoped repair edits the merged candidate itself and retains earlier source."""
import asyncio
from pathlib import Path

import pytest
from test_candidate_task import fixture

from auto_agents_2.candidate_workspace import CandidateRef, source_identity_scope
from auto_agents_2.decisions import DecisionResult
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import ImplementationMetadata
from auto_agents_2.recovery import RecoveryDecision, RecoveryNeeded
from auto_agents_2.workspace import git


@pytest.mark.parametrize('conflict,fault', [(False, None), (True, None), (False, 'receipt'),
    (False, 'source'), (False, 'scope'), (False, 'completed_permit'), (False, 'after_author'), (False, 'recheck'),
    (False, 'recheck_after_init'), (True, 'recheck_conflict'), (False, 'recheck_completed_permit')])
async def test_authorized_repair_uses_merged_candidate_with_no_json_application(tmp_path, monkeypatch, conflict, fault):
    workflow, rid, base, task, plan, agent, prepared = fixture(tmp_path, monkeypatch, reject=True)
    with pytest.raises(RecoveryNeeded) as rejected:
        await workflow._task(rid, task, base, plan, {'specification': {}})
    key = 'develop/task/' + task.id
    old = workflow.store.get(rid, key)
    old_ref = CandidateRef.model_validate(old['candidate'])
    old_record = workflow.authoring.candidates.record(old_ref)
    old_files = {p.relative_to(old_ref.source).as_posix(): p.read_bytes()
                 for p in Path(old_ref.source).rglob('*') if p.is_file()}
    invoke = agent.invoke
    inspection = bool(fault and fault.startswith('recheck'))
    action = 'recheck' if inspection else 'repair'
    async def scoped(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        if stage == 'decision':
            return DecisionResult(action='approve', selected_action=action, reason='Controlled scoped repair fixture',
                evidence_refs=['failure'], expected_result='A separately reviewed and verified retained-source repair')
        if stage == 'implement':
            assert not inspection, 'A baseline recheck must never dispatch another author'
            assert (workspace / 'dependency.py').read_text() == 'dependency = 20\n'
            assert (workspace / 'payload.bin').read_bytes() == b'\x00\xff'
            if conflict:
                assert access.purpose == 'merge_repair' and '<<<<<<<' in (workspace / 'part.py').read_text()
                conflicts = context['feedback']['baseline_refresh']['conflicts']
                assert {row['stage'] for row in conflicts} == {2, 3}
                assert all(workflow.artifacts.bytes(row['object']) for row in conflicts)
                agent.calls.append((stage, None, workspace, access.mode))
                (workspace / 'part.py').write_text('upstream = 20\nvalue = 7\n')
                (workspace / 'tests/test_part.py').write_text(
                    'from part import value, upstream\ndef test_value(): assert value == 7 and upstream == 20\n')
                writer = workflow.authoring.candidates.record(access.candidate)['writer']
                workflow.store.checkpoint(run, 'candidate-cleanup/' + writer['attempt'], {
                    'version': 1, 'status': 'cleaned', 'attempt': writer['attempt'],
                    'supervisor': 'controlled-conflict-author', 'lease': access.lease})
                return ImplementationMetadata(summary='Resolved actual conflict while preserving both obligations')
        return await invoke(stage, context, schema, workspace, run, operation, fresh, access=access)
    agent.invoke = scoped
    workflow.recovery.submit(rid, rejected.value.failure)
    active = workflow.store.get(rid, 'recovery/active')
    decision = RecoveryDecision(failure_id=rejected.value.failure.id, action=action, task_ids=[task.id],
        budget_owner=task.id, reason='Repair the rejected candidate', evidence_refs=['failure'])
    with source_identity_scope(old_ref, old_record['spec']['sensitive_paths'], old_record['placeholders']):
        _, permit = await workflow.recovery_policy.authorize(rid, rejected.value.failure, active,
            Path(old_ref.source), plan, decision, operation='fixture-baseline-repair', force_decision=True,
            candidates={action: decision})
    active.update(permit=permit, decision=decision.model_dump())
    workflow.store.checkpoints(rid, workflow.recovery_policy.dispatch_updates(rid, active, [task.id]))
    old = {**old, 'recovery_permit': permit}
    if inspection:
        old.update(phase='reverify', observation_id=['recheck', rejected.value.failure.id, active['attempt'], task.id])
    workflow.store.checkpoint(rid, key, old)
    integration = workflow.store.root / 'worktrees' / rid / 'integration'
    (integration / 'dependency.py').write_text('dependency = 20\n')
    if conflict:
        (integration / 'part.py').write_text('upstream = 20\n')
    incoming = workflow.workspaces.checkpoint(integration, f'refs/aa2/{rid}/accepted-dependency', 'fixture accepted dependency')
    agent.reject = False
    if fault == 'recheck_conflict':
        before = workflow.store.get(rid, 'rounds/' + task.id)
        with pytest.raises(AA2Error, match='conflict needs scoped author repair'):
            await workflow._task(rid, task, incoming, plan, {'specification': {}})
        assert not prepared and len([c for c in agent.calls if c[0] == 'implement']) == 1
        assert workflow.store.get(rid, 'rounds/' + task.id) == before
        assert workflow.store.get(rid, key)['baseline_initialization']['conflicts']
        return
    if fault in {'receipt', 'source', 'scope', 'completed_permit', 'recheck_completed_permit'}:
        if fault == 'receipt':
            from auto_agents_2.task_baselines import prepare_candidate_repair
            staged = prepare_candidate_repair(workflow, rid, task, old, incoming)
            staged['baseline_initialization']['tree'] = '0' * 40
            workflow.store.checkpoint(rid, key, staged)
        elif fault == 'source':
            Path(old_ref.source, 'operator-note.txt').write_text('Preserve concurrent user work\n')
        elif fault == 'scope':
            task.allowed_paths.append('unrelated.py')
        else:
            grant = workflow.store.get(rid, permit)
            grant['outcome']['tasks'][task.id] = {'status': 'already completed'}
            workflow.store.checkpoint(rid, permit, grant)
        before = workflow.store.get(rid, 'rounds/' + task.id)
        with pytest.raises(AA2Error):
            await workflow._task(rid, task, incoming, plan, {'specification': {}})
        assert workflow.store.get(rid, 'rounds/' + task.id) == before
        assert len([call for call in agent.calls if call[0] == 'implement']) == 1
        assert not prepared and not workflow.store.get(rid, key).get('commit')
        assert git(integration, 'rev-parse', 'HEAD') == incoming
        if fault == 'source':
            assert Path(old_ref.source, 'operator-note.txt').read_text() == 'Preserve concurrent user work\n'
        return
    if fault == 'recheck_after_init':
        checkpoints = workflow.store.checkpoints
        def initialization_gap(run, values):
            if values.get(key, {}).get('baseline_recheck'):
                raise asyncio.CancelledError()
            return checkpoints(run, values)
        monkeypatch.setattr(workflow.store, 'checkpoints', initialization_gap)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, task, incoming, plan, {'specification': {}})
        assert not prepared and workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1
        monkeypatch.setattr(workflow.store, 'checkpoints', checkpoints)
    if fault == 'after_author':
        checkpoint = workflow.store.checkpoint
        def interrupted(run, name, value):
            if name == key and value.get('generation') == 2 and value.get('phase') == 'sealed':
                raise asyncio.CancelledError()
            return checkpoint(run, name, value)
        monkeypatch.setattr(workflow.store, 'checkpoint', interrupted)
        with pytest.raises(asyncio.CancelledError):
            await workflow._task(rid, task, incoming, plan, {'specification': {}})
        assert len([call for call in agent.calls if call[0] == 'implement']) == 2
        assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 2
        monkeypatch.setattr(workflow.store, 'checkpoint', checkpoint)
    commit = await workflow._task(rid, task, incoming, plan, {'specification': {}})
    saved = workflow.store.get(rid, key)
    assert saved['phase'] == 'accepted' and saved['commit'] == commit
    assert saved['workspace'] != old_ref.source
    if inspection:
        assert workflow.authoring.candidates.record(CandidateRef.model_validate(saved['candidate']))['parent'] == old_ref.model_dump()
        assert saved['baseline_recheck'] and workflow.store.get(rid, 'rounds/' + task.id)['round'] == 1
    else:
        assert saved['parent_candidate'] == old_ref.model_dump() and saved['baseline_initialization']['incoming'] == incoming
        assert workflow.store.get(rid, 'rounds/' + task.id)['round'] == 2
    calls = [row for row in agent.calls if row[0] == 'implement']
    assert len(calls) == (1 if inspection else 2)
    if not inspection:
        assert str(calls[-1][2]) == saved['workspace']
    assert prepared == [saved['workspace']]
    assert saved['checks'][0]['exit_code'] == 0 and saved['checks'][0]['tests'] == 1
    assert {p.relative_to(old_ref.source).as_posix(): p.read_bytes()
            for p in Path(old_ref.source).rglob('*') if p.is_file()} == old_files
    assert workflow.authoring.candidates.record(old_ref) == old_record
    assert git(workflow.project, 'show', commit + ':dependency.py') == 'dependency = 20'
    assert workflow.workspaces.is_ancestor(incoming, commit)
    if conflict:
        assert git(workflow.project, 'show', commit + ':part.py') == 'upstream = 20\nvalue = 7'
        assert saved['baseline_initialization']['conflict_tree']
