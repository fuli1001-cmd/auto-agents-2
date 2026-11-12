"""Production plan coverage follows completed environment derivations on one source."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract, evidence_review
from plan_proposal_fixtures import EvidencePlanPatch, proposal_response
from test_decisions import ApprovingAgent
from test_recovery_contracts import failure
from test_recovery_policy import ready

from auto_agents_2.candidate_workspace import current_execution
from auto_agents_2.environment import EnvironmentManager
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command, Coverage, IntakeResult, PlanResult, Requirement
from auto_agents_2.plan_revision import EvidencePatchReview, PlanPatch
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import git


class CoverageAuthor(ApprovingAgent):
    def __init__(self):
        super().__init__()
        self.authors, self.protections, self.reviews = [], [], []

    async def _respond(self, stage, context, schema, workspace, run, operation, fresh=False):
        if schema is Diagnosis:
            return Diagnosis(action='plan_patch', task_ids=[], evidence_refs=['failure'], reason='Refresh the verification plan')
        if schema is EvidencePlanPatch:
            self.authors.append(workspace)
            return proposal_response(PlanPatch(base_revision=context['base_revision'],
                failure_ids=[context['failure']['id']], reason='Retain existing verification obligations',
                document='# Verify addition\nKeep the existing assertion and record its current evidence.\n',
                evidence_contract=empty_contract(context)), context, schema)
        if context.get('review_kind') == 'test_changes':
            assert (workspace / 'package-lock.json').is_file()
            self.protections.append((workspace, context['candidate_seal']))
        if issubclass(schema, EvidencePatchReview):
            assert 'document' not in context['plan']
            self.reviews.append((workspace, context['plan']['document_refs'][0]))
            return evidence_review(context)
        return await super()._respond(stage, context, schema, workspace, run, operation, fresh)


@pytest.mark.parametrize('boundary', ['normal', 'after_environment', 'unknown_environment', 'unfinished_environment',
                                     'materialization_drift', 'source_drift', 'completion_drift_after_review'])
async def test_production_plan_coverage_reconciles_environment_without_author_or_install_replay(tmp_path, monkeypatch, boundary):
    agent = CoverageAuthor()
    record = failure(task_id='', origin_id='final', step='final')
    workflow, rid, integration, _, _ = ready(tmp_path, agent, record=record)
    workflow.sandbox.test_unconfined = False
    config = workflow.config.load().model_dump(mode='json')
    config['shared_cache']['enabled'] = False
    write_json(workflow.config.path, config)
    (integration / 'calc.py').write_text('def add(a, b): return a + b\n')
    (integration / 'package.json').write_text(json.dumps({
        'name': 'isolated-plan-coverage-fixture', 'version': '1.0.0', 'private': True}))
    git(integration, 'add', 'calc.py', 'package.json')
    git(integration, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
        'commit', '-qm', 'fixture accepted verification inputs')
    command = Command(argv=[sys.executable, '-c', 'from calc import add; assert add(2, 3) == 5'])
    plan = PlanResult(mode='verification_only', summary='Verify addition', document='# Existing plan',
        tasks=[], final_checks=[command], runtime_probes=[command])
    intake = IntakeResult(summary='addition', document='Preserve addition',
        requirements=[Requirement(id='R1', description='addition', acceptance=['2+3==5'])],
        coverage=[Coverage(requirement_id='R1', status='satisfied', evidence_paths=['calc.py'], rationale='Existing code')],
        verification=[command])
    workflow.store.checkpoints(rid, {'plan': plan.model_dump(), 'clarify': intake.model_dump(),
        'capture': {'artifact': workflow.artifacts.put('Preserve addition behavior.', 'original')}})
    counts = {'environment': 0, 'lock': 0, 'install': 0, 'checks': 0}
    ensure = workflow.environments.ensure_candidate
    async def environment(*args, **kwargs):
        counts['environment'] += 1
        if boundary == 'unfinished_environment':
            raise StateConflict('Controlled unknown environment preparation outcome')
        return await ensure(*args, **kwargs)
    workflow.environments.ensure_candidate = environment
    async def lock(*args, **kwargs):
        counts['lock'] += 1
        return await EnvironmentManager.generate_candidate_lock(workflow.environments, *args, **kwargs)
    async def install(*args, **kwargs):
        counts['install'] += 1
        return await EnvironmentManager.install_candidate_node(workflow.environments, *args, **kwargs)
    workflow.environments.generate_candidate_lock = lock
    workflow.environments.install_candidate_node = install
    workflow.environments.generate_candidate_types = EnvironmentManager.generate_candidate_types.__get__(workflow.environments)
    checks = workflow._run_checks
    async def same_source(run, commands, work, selected, *args, **kwargs):
        binding = current_execution()
        assert binding is not None and work == agent.authors[0] == Path(binding.candidate.source)
        assert binding.candidate.seal == agent.protections[0][1]
        counts['checks'] += 1
        return await checks(run, commands, work, selected, *args, **kwargs)
    monkeypatch.setattr(workflow, '_run_checks', same_source)
    def no_body_apply(*args, **kwargs):
        raise AssertionError('Plan coverage must not apply JSON body to another source')
    monkeypatch.setattr('auto_agents_2.engine.apply_prepared', no_body_apply)
    monkeypatch.setattr('auto_agents_2.plan_revision.atomic_write', no_body_apply)
    checkpoint = workflow.store.checkpoint
    interrupted = []
    materializations = []
    def consumer_gap(run, key, value):
        if boundary not in {'normal', 'unfinished_environment', 'completion_drift_after_review'} and key.startswith('candidate/plan-amendment/') and value.get('environment_transition'):
            interrupted.append((key, value))
            raise asyncio.CancelledError()
        result = checkpoint(run, key, value)
        if key.startswith('recovery/patch-materialization/') and not materializations:
            with workflow.store.connect() as db:
                materializations.append(workflow.store.checkpoint_wire_bytes_db(db, run, key))
        return result
    monkeypatch.setattr(workflow.store, 'checkpoint', consumer_gap)
    if boundary == 'completion_drift_after_review':
        activate = workflow.store.activate_plan_patch
        def stale_completion(run, identity):
            journal = workflow.store.get(run, 'plan_revision/journal/' + identity)
            env_key = 'candidate-environment/' + journal['candidate']['id']
            completion = workflow.store.get(run, env_key)
            workflow.store.checkpoint(run, env_key, {**completion, 'status': 'started'})
            return activate(run, identity)
        monkeypatch.setattr(workflow.store, 'activate_plan_patch', stale_completion)
        with pytest.raises(StateConflict, match='environment completion changed'):
            await workflow.recovery.resume(rid)
        assert counts == {'environment': 1, 'lock': 1, 'install': 1, 'checks': 1}
        assert len(agent.authors) == len(agent.protections) == len(agent.reviews) == 1
        assert workflow.store.get(rid, 'plan') == plan.model_dump()
        assert not (integration / 'package-lock.json').exists()
        return
    if boundary == 'unfinished_environment':
        for _ in range(2):
            with pytest.raises(StateConflict):
                await workflow.recovery.resume(rid)
        assert counts == {'environment': 1, 'lock': 0, 'install': 0, 'checks': 0}
        assert len(agent.authors) == 1 and not agent.protections and not agent.reviews
        assert workflow.store.get(rid, 'plan') == plan.model_dump()
        assert not workflow.store.get(rid, f'recovery/patch-rejection/{record.id}/1')
        return
    if boundary != 'normal':
        with pytest.raises(asyncio.CancelledError):
            await workflow.recovery.resume(rid)
        assert counts == {'environment': 1, 'lock': 1, 'install': 1, 'checks': 0}
        assert len(agent.authors) == len(agent.protections) == 1 and not agent.reviews
        key, updated = interrupted[0]
        pending = workflow.store.get(rid, key)
        assert pending['candidate']['seal'] != updated['candidate']['seal']
        monkeypatch.setattr(workflow.store, 'checkpoint', checkpoint)
        if boundary in {'unknown_environment', 'materialization_drift', 'source_drift'}:
            if boundary == 'unknown_environment':
                env_key = 'candidate-environment/' + pending['candidate']['id']
                completion = workflow.store.get(rid, env_key)
                workflow.store.checkpoint(rid, env_key, {**completion, 'status': 'started'})
            elif boundary == 'materialization_drift':
                material_key = f'recovery/patch-materialization/{record.id}/1'
                saved = workflow.store.get(rid, material_key)
                saved['authoring_hash'] = '0' * 64
                saved['binding'] = digest({k: v for k, v in saved.items() if k != 'binding'})
                workflow.store.checkpoint(rid, material_key, saved)
            else:
                Path(pending['candidate']['source'], 'docs/aa2/plan.md').write_text('Preserve operator edit\n')
            with pytest.raises(StateConflict):
                await workflow.recovery.resume(rid)
            assert counts == {'environment': 1, 'lock': 1, 'install': 1, 'checks': 0}
            assert workflow.store.get(rid, 'plan') == plan.model_dump() and not agent.reviews
            return
    await workflow.recovery.resume(rid)
    assert counts == {'environment': 1, 'lock': 1, 'install': 1, 'checks': 1}
    assert len(agent.authors) == len(agent.protections) == len(agent.reviews) == 1
    assert agent.authors[0] == agent.protections[0][0] == agent.reviews[0][0]
    active = workflow.store.get(rid, f'recovery/completed/{record.id}/1')
    assert active
    journal = workflow.store.get(rid, f'plan_revision/journal/{record.id}/1')
    assert journal['phase'] == 'activated' and journal['handoff_completed']
    assert journal['candidate']['seal'] == agent.reviews[0][1]['seal']
    assert journal['candidate']['source'] == str(agent.authors[0])
    assert journal['proposal_materialization']['candidate'] == journal['candidate']
    before = json.loads(materializations[0])
    history = workflow.store.get(rid, f'recovery/patch-materialization-history/{record.id}/1/' + digest(before))
    assert history['record'] == before and workflow.artifacts.bytes(history['wire']) == materializations[0]
    assert workflow.store.get(rid, 'coverage_checks')[0]['process_exit_code'] == 0
    assert (integration / 'package-lock.json').read_bytes() == (agent.authors[0] / 'package-lock.json').read_bytes()
