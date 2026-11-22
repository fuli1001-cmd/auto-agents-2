"""Production native parser -> Engine recovery -> actual check closure -> delivery.

The provider is a local deterministic CLI, not a live model. Commands, schema
validation, reference remapping, journal activation and evidence gates are real.
"""
import asyncio
import sys
from pathlib import Path

import pytest
import test_dispatched_recheck_order as recheck_fixture
import test_dispatched_repair_order as repair_fixture
from test_workflow import CodingAgent
from test_workflow import engine as base_engine

from auto_agents_2.check_production import ACTIVE_KEY, REQUIRED_KEY, active_receipt
from auto_agents_2.models import CheckProducer, parse_plan
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.util import write_json


class NativeFixture(ProviderRouter):
    """Deterministic CLI and real legacy-layout router, never a v2 qualification."""

    def __init__(self, workflow, semantic_agent):
        self.inner = semantic_agent
        self.observations = []
        self._response_lock = asyncio.Lock()
        root = workflow.store.root
        # Keep the executable outside the protected temporary project. A
        # real private runtime mount must not reopen the project's .aa2 tree.
        binary = workflow.project.parent / f'{workflow.project.name}-closure-native-provider'
        native = root/'closure-native-home'
        self.response = native / 'scenario.json'
        native.mkdir(exist_ok=True)
        binary.write_text(f'#!{sys.executable}\n' + '''import os,sys,json,pathlib
args=sys.argv[1:]
if args == ['--version']:
    print('closure-native-fixture 1'); sys.exit(0)
wire=sys.stdin.read()
schema=json.loads(pathlib.Path(args[args.index('--output-schema')+1]).read_text())
if 'text_token' in schema['properties']:
    context=json.loads(wire.split('<context>\\n',1)[1].split('\\n</context>',1)[0])
    response={'text_token':pathlib.Path(context['context_files'][0]).read_text(),'image_token':''}
else:
    packet=json.loads((pathlib.Path(os.environ['CODEX_HOME'])/'scenario.json').read_text())
    response=packet['output']
    if packet['source'] is not None:
        work=pathlib.Path(args[args.index('-C')+1]).resolve()
        assert str(work)==packet['source'] and args[args.index('-s')+1]=='workspace-write'
        for edit in packet['edits']:
            target=work/edit['path']
            assert target.resolve().is_relative_to(work) and not target.is_symlink()
            if edit['operation']=='delete':
                target.unlink()
                continue
            target.parent.mkdir(parents=True,exist_ok=True)
            body=edit['content']
            if edit['operation']=='replace':
                previous=target.read_text()
                assert previous.count(edit['old_text'])==1
                body=previous.replace(edit['old_text'],body,1)
            target.write_text(body)
    else:
        assert not packet['edits'] and args[args.index('-s')+1]=='read-only'
pathlib.Path(args[args.index('-o')+1]).write_text(json.dumps(response))
print(json.dumps({'type':'thread.started','thread_id':'closure-native-fixture'}))
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':1,'output_tokens':1}}))
''')
        binary.chmod(0o755)
        config = workflow.config.load().model_dump(mode='json')
        codex = config['providers']['codex']
        codex.update(binary=str(binary), environment={'CODEX_HOME': str(native)},
                     profile_map={key: {'model': 'test'} for key in ('balanced', 'deep', 'max')})
        config['execution']['infra_retries'] = 0
        config.update(active_provider='codex', providers={'codex': codex})
        write_json(workflow.config.path, config)
        super().__init__(workflow.config, workflow.store, workflow.sandbox)

    def _session_overlay(self, eff, run_id, operation, *, cache_invocation=None):
        overlays = super()._session_overlay(eff, run_id, operation, cache_invocation=cache_invocation)
        # Project only the fixture's own reply into the existing isolated
        # native session. The real mount still hides all other host state.
        if self.response.is_file():
            [(mirror, native)] = overlays
            assert native == self.response.parent
            (mirror / self.response.name).write_bytes(self.response.read_bytes())
        return overlays

    async def invoke(self, stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
        from auto_agents_2.plan_proposals import EvidencePlanMetadata, EvidencePlanPatch

        if context.get('verification_observation', {}).get('check_production'):
            assert context['verification_observation']['check_production']['closed']
            self.observations.append(operation)
        writing = access is not None and access.mode == 'candidate_write'
        scenario = EvidencePlanPatch if schema is EvidencePlanMetadata else schema
        async with self._response_lock:
            if writing:
                # Compute fixture data only; the managed child alone edits the
                # source under its explicit production lease.
                proposal = await self.inner._respond(stage, context, scenario, workspace, run_id, operation, fresh)
            else:
                proposal = await self.inner.invoke(stage, context, scenario, workspace, run_id, operation, fresh)
            assessment = getattr(proposal, 'evidence_assessment', None)
            if assessment and assessment.check_production:
                plan = parse_plan(context['plan'])
                tasks = {t.id: t for t in plan.tasks}
                for row in assessment.check_production.bindings:
                    if row.target == 'acceptance':
                        row.kind = 'command'
                        row.producers = [CheckProducer(index=i, command=c) for i,c in enumerate(tasks[row.task_id].checks)]
                        row.reason = 'Scenario explicitly requires all declared source checks'
            raw = proposal.model_dump(mode='json')
            edits = []
            if writing:
                edits = list(raw.get('changes', raw.get('files', [])))
                destination = {'clarify': f'docs/requirements/{run_id}.md',
                    'provider_research': 'docs/aa2/provider_research.md', 'design': 'docs/aa2/design.md',
                    'plan': 'docs/aa2/plan.md', 'prototype': 'docs/aa2/prototype.md'}.get(stage)
                if destination:
                    edits.append({'path': destination, 'operation': 'write', 'content': raw['document']})
                if raw.get('replan_stage') and not raw.get('recovery_request'):
                    raw['recovery_request'] = {'reason': raw['replan_reason'],
                        'suggested_action': 'plan_patch' if raw['replan_stage'] == 'plan' else raw['replan_stage'],
                        'evidence_refs': []}
                raw = {key: raw[key] for key in schema.model_fields if key in raw}
            # Match the actual outgoing strict schema, while still parsing its
            # full response in the production native router.
            output = schema.model_validate(raw).model_dump(mode='json')
            write_json(self.response, {'source': str(workspace.resolve()) if writing else None,
                                      'edits': edits, 'output': output})
            return await super().invoke(stage, context, schema, workspace, run_id, operation, fresh=fresh, access=access)


def native_engine(project, agent):
    workflow = base_engine(project, agent)
    router = NativeFixture(workflow, agent)
    workflow.agent = router
    start = workflow.start

    async def start_fixture(source=None, provider=None, run_id=None, **kwargs):
        if source is not None or kwargs.get('requirements_text') is not None:
            assert run_id is None and workflow.store.current(unfinished=True) is None
            if source is None:
                source = str(project.parent / 'native-fixture-requirements.md')
                Path(source).write_text(kwargs.pop('requirements_text'))
            run_id = workflow.store.admit(source, workflow.config.load().model_dump(mode='json'),
                original_project=workflow.project)['id']
            base = workflow.workspaces.committed_baseline(run_id, 'main')
            workflow.store.checkpoint(run_id, 'baseline', base)
            workflow.store.update(run_id, target_branch='main')
            # Model a genuine pre-policy admission; do not disable or discard
            # a present policy to evade the modern native qualification gate.
            assert workflow.store.get(run_id, 'skills/policy') is None
            source = None
        router.sandbox = workflow.sandbox
        return await start(source, provider=provider, run_id=run_id, **kwargs)

    workflow.start = start_fixture
    return workflow


def install_native(monkeypatch):
    workflows = []
    def create(project, agent):
        workflow = native_engine(project, agent)
        workflows.append(workflow)
        return workflow
    monkeypatch.setattr(repair_fixture, 'engine', create)
    # Current recheck fixtures import the genuine joint factory. Its underlying
    # repair module resolves engine above; do not invent the removed attribute.
    monkeypatch.setattr(recheck_fixture, 'joint_engine', repair_fixture.joint_engine)
    return workflows


def test_native_fixture_installation_binds_existing_factory_without_dispatch(monkeypatch):
    workflows = install_native(monkeypatch)
    assert workflows == []
    assert recheck_fixture.joint_engine is repair_fixture.joint_engine


@pytest.mark.asyncio
async def test_native_repair_patch_and_final_closure_deliver_without_repeating_parent(tmp_path, monkeypatch):
    workflows = install_native(monkeypatch)
    await repair_fixture.test_real_patch_repair_runs_before_stale_parent_and_delivers(tmp_path)
    from auto_agents_2.store import Store
    store = Store(tmp_path/'project')
    rid = store.current()['id']
    receipt = active_receipt(lambda k: store.get(rid, k))
    assert receipt and store.get(rid, REQUIRED_KEY)
    # Successful delivery intentionally cleans native temporary prompts. Observe
    # the actual production call boundary instead of assuming those files survive.
    operations = [op for workflow in workflows for op in workflow.agent.observations]
    assert any(op == 'develop/task/C/review' or op.startswith('develop/task/C/candidate-review/') for op in operations)
    assert any(op == 'final-review' or (op.startswith('candidate/final-task-repair/')
               and op.endswith('/final-review')) for op in operations)
    parsed = [e for e in store.events(rid) if e['kind'] == 'agent.finished']
    assert parsed  # Native process -> actual production parser, not model_validate_json only.


@pytest.mark.parametrize('boundary', ['applied', 'tested', 'accepted', 'integrated'])
async def test_native_recheck_interruptions_preserve_readonly_closure_and_outcome(tmp_path, monkeypatch, boundary):
    install_native(monkeypatch)
    await recheck_fixture.test_recheck_interruption_resumes_without_implementation(tmp_path, monkeypatch, boundary)
    from auto_agents_2.store import Store
    store = Store(tmp_path/'project')
    rid = store.current()['id']
    assert store.current()['data']['outcome'] == 'DELIVERED'
    assert active_receipt(lambda k: store.get(rid,k))
    assert store.get(rid, 'task_state/P')['evidence'] == 'valid'
    assert store.get(rid, 'rounds/P')['round'] == 1


@pytest.mark.parametrize('damage', ['missing_receipt', 'stale_receipt', 'missing_outcome'])
async def test_native_retained_state_cannot_bypass_receipt_or_atomic_outcome(tmp_path, monkeypatch, damage):
    from auto_agents_2 import final_task_repair
    from auto_agents_2.faults import StateConflict

    install_native(monkeypatch)
    workflow, rid, plan, _, agent, owner, record = await recheck_fixture.paused_at_joint_recheck(tmp_path, monkeypatch)
    def get(key):
        return workflow.store.get(rid, key)

    assert get(REQUIRED_KEY) and active_receipt(get, plan)
    final_task_repair.require_inputs(workflow, rid, owner, record)
    permit_key = record['input']['permit']
    permit = get(permit_key)
    assert permit['phase'] == 'started' and permit['outcome']['tasks'] == {}
    before = list(agent.implementations)
    if damage == 'missing_outcome':
        # A completed marker with no exact task outcome cannot substitute the
        # real atomic publication. Keep every other original consumer intact.
        broken = {**permit, 'phase': 'completed', 'outcome': {'tasks': {}}}
        workflow.store.checkpoint(rid, permit_key, broken)
        with pytest.raises(StateConflict, match='scope, permit or cumulative budget changed'):
            final_task_repair.require_inputs(workflow, rid, owner, record)
    else:
        receipt = get(ACTIVE_KEY)
        damaged = None if damage == 'missing_receipt' else {**receipt, 'candidate_hash': 'stale'}
        workflow.store.checkpoint(rid, ACTIVE_KEY, damaged)
        with pytest.raises(StateConflict, match='Accepted check production receipt is missing, damaged or bound'):
            active_receipt(get, plan)
    consumer_key = owner + '/candidate'
    assert get(consumer_key) is None
    keys = [owner, permit_key, ACTIVE_KEY, REQUIRED_KEY,
            'develop/task/P', 'develop/task/C', 'develop/done', 'rounds/P', 'rounds/C']
    preserved = {key: get(key) for key in keys}
    resumed = native_engine(workflow.project, agent)
    stopped = []
    async def stop_question(question):
        assert question['key'].startswith('prerequisite/')
        stopped.append(question['key'])
        raise asyncio.CancelledError()
    resumed.question_handler = stop_question
    with pytest.raises(asyncio.CancelledError):
        await resumed.start()
    assert len(stopped) == 1 and resumed.store.current()['status'] != 'SUCCEEDED'
    fault = get('recovery/current-fault')
    assert fault['reason_code'] == 'state_conflict'
    requirement = fault['human_requirement']
    if damage == 'missing_outcome':
        assert 'scope, permit or cumulative budget changed' in requirement['reason']
        assert get(consumer_key) is None
    else:
        assert requirement['evidence_refs'] == [ACTIVE_KEY, REQUIRED_KEY, 'plan']
        # The real controller may prepare the exact read-only recheck and run
        # its previously accepted raw commands. With no valid receipt it must
        # stop at evidence closure, not review, accept, commit, or dispatch a writer.
        consumer = get(consumer_key)
        assert consumer['candidate']['id'] == record['input']['candidate']['id']
        assert consumer['inspection_input']['permit'] == permit_key
        assert consumer['inspection_input']['same_source'] is True
        assert consumer['phase'] == 'sealed' and 'commit' not in consumer
        observation = consumer['task_observations']['C']
        assert observation['phase'] == 'checks_completed' and 'review' not in observation
        assert 'verification_observation' not in observation
    assert {key: get(key) for key in keys} == preserved
    assert agent.implementations == before


@pytest.mark.parametrize('change', ['legacy_migration', 'new_producer', 'unchanged'])
async def test_real_prepared_patch_rebinds_mapping_without_reopening_unrelated_implementation(tmp_path, monkeypatch, change):
    from test_contract_activation_contexts import prepare
    from test_stage_contract_corrections import setup_correction

    from auto_agents_2.plan_revision import EvidencePatchReview
    workflow, rid, work, old, record, agent = setup_correction(tmp_path)
    if change == 'legacy_migration':
        workflow.store.checkpoints(rid, {ACTIVE_KEY: None, REQUIRED_KEY: None})
    invoke = agent.invoke
    async def mapped(stage, context, schema, *args, **kwargs):
        result = await invoke(stage, context, schema, *args, **kwargs)
        if change == 'new_producer' and issubclass(schema, EvidencePatchReview):
            row = next(r for r in result.evidence_assessment.check_production.bindings if r.task_id == 'T1')
            from auto_agents_2.models import Command
            row.kind, row.producers = 'command', [CheckProducer(index=0, command=Command.model_validate(context['plan']['tasks'][0]['checks'][0]))]
        return result
    agent.invoke = mapped
    identity, key, journal = await prepare(workflow, rid, record, monkeypatch)
    assert journal['phase'] == 'prepared' and workflow.store.get(rid, 'plan') == old.model_dump()
    assert ('T1' in journal['affected']) == (change != 'unchanged')
    assert 'T1' not in journal['reopen']
    workflow.store.activate_plan_patch(rid, identity)
    workflow.store.activate_plan_patch(rid, identity)
    assert workflow.store.get(rid, 'plan_revision/current')['revision'] == 2
    assert workflow.store.get(rid, 'rounds/T3') == {'round':17}
    assert ('T1' in workflow.store.get(rid, 'develop/done')) == (change == 'unchanged')
    assert active_receipt(lambda key: workflow.store.get(rid, key))


@pytest.mark.parametrize('advance', [False, True])
async def test_final_postreview_gate_keeps_originals_and_nochange_preserves_admission_source(tmp_path, monkeypatch, advance):
    from test_delivery import commit, fixture

    from auto_agents_2.models import parse_plan
    from auto_agents_2.review_evidence import consumer_key, review_consumer
    project, requirements = fixture(tmp_path)
    class FilesAgent(CodingAgent):
        final_returned = False
        advanced = False
        async def invoke(self, stage, context, schema, *args, **kwargs):
            result = await super().invoke(stage, context, schema, *args, **kwargs)
            if getattr(result, 'evidence_assessment', None):
                plan = parse_plan(context['plan'])
                for row in result.evidence_assessment.check_production.bindings:
                    row.kind, row.attachment_formats = 'attachments', ['json']
                    if row.target == 'acceptance':
                        row.producers = [CheckProducer(index=0, command=plan.tasks[0].checks[0])]
            if stage == 'verify':
                self.final_returned = True
                operation = args[2]
                if advance and not self.advanced and operation == 'final-review':
                    self.advanced = True
                    (project/'user.txt').write_text('concurrent user work')
                    commit(project)
            return result
    agent = FilesAgent()
    workflow = base_engine(project, agent)
    (project/'initial.txt').write_text('initial')
    commit(project)
    from auto_agents_2 import check_production
    real_observe, phases = check_production.observe, []
    def record_observe(*args, **kwargs):
        result = real_observe(*args, **kwargs)
        if result:
            phases.append(kwargs['phase'])
        return result
    monkeypatch.setattr(check_production, 'observe', record_observe)
    checked = workflow.verifier._check
    async def with_file(*args, **kwargs):
        result = await checked(*args, **kwargs)
        if review_consumer.get():
            result.attachments = [{'path': 'state.json', 'artifact': workflow.artifacts.put(b'{"actual":true}', 'test_diagnostic')}]
        return result
    monkeypatch.setattr(workflow.verifier, '_check', with_file)
    gate = workflow._require_candidate_evidence
    observed = []
    def final_gate(rid, *args, **kwargs):
        if agent.final_returned and kwargs.get('phase') in {'final', 'reintegration', 'reuse'}:
            owner = workflow.store.get(rid, consumer_key())
            assert owner['phase'] == 'pending'
            workflow.resources.collect_artifacts()
            observed.append(kwargs['phase'])
        return gate(rid, *args, **kwargs)
    monkeypatch.setattr(workflow, '_require_candidate_evidence', final_gate)
    first = await workflow.start(str(requirements))
    assert first['data']['outcome'] == 'DELIVERED' and 'final' in observed
    assert ('reintegration' in phases) == ('reintegration' in observed) == advance
    receipt = workflow.store.get(first['id'], ACTIVE_KEY)
    agent.final_returned = False
    second = await workflow.start(str(requirements))
    assert second['data']['outcome'] == 'NO_CHANGES' and 'reuse' in observed
    assert workflow.store.get(second['id'], ACTIVE_KEY) == receipt
    assert workflow.store.get(second['id'], 'evidence_admission/inherited')['run_id'] == first['id']
