"""Normal retained failure/diagnosis uses original source, without a retry."""
from pathlib import Path

import pytest
from test_candidate_initial_resolution import prepared

from auto_agents_2.candidate_environment_failure import require_owner
from auto_agents_2.candidate_initial_resolution import PREFIX
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.faults import StateConflict
from auto_agents_2.recovery import RecoveryNeeded


async def test_initial_resolution_enters_normal_failure_owner_and_replays_without_work(tmp_path, monkeypatch):
    workflow, rid, plan, base = prepared(tmp_path)
    with pytest.raises(RecoveryNeeded) as observed:
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    failure = observed.value.failure
    saved = workflow.store.get(rid, 'develop/task/T1')
    binding = saved['candidate_environment_failure']
    ref = CandidateRef.model_validate(saved['candidate'])
    capture = workflow.store.get(rid, PREFIX + ref.id)
    assert binding['failure_kind'] == 'initial_resolution' and binding['source'] == ref.seal
    assert binding['capture_record'] == capture
    assert binding['observation']['receipt'] == capture['receipt']
    assert binding['initial_consumer'] == capture['input']['input']['controls']['develop/task/T1']
    assert saved['phase'] == 'rejected' and failure.evidence['candidate_environment_failure'] == binding
    with workflow.store.connect() as db:
        owner = require_owner(workflow.store, db, rid, binding)
    assert owner['phase'] == 'retained' and owner['direct_failure'] == failure.model_dump()
    assert not saved.get('commit') and not saved.get('checks')
    assert not workflow.store.get(rid, 'recovery/active')
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert (Path(ref.source) / 'environment.yml').read_text() == 'dependencies:\n  - python=3.12\n'

    def forbidden(*args, **kwargs):
        pytest.fail('Retained resolution reentry must not execute, write source or reproduce evidence')
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    monkeypatch.setattr(workflow.authoring, 'generate', forbidden)
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    for _ in range(2):
        with pytest.raises(RecoveryNeeded) as replayed:
            await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
        assert replayed.value.failure.model_dump() == failure.model_dump()
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert workflow.store.get(rid, 'develop/task/T1') == saved


async def test_normal_diagnosis_dispatches_exact_manifest_scope_without_install_or_new_writer(tmp_path, monkeypatch):
    from auto_agents_2.decisions import DecisionResult
    workflow, rid, plan, base = prepared(tmp_path, manifest_scope=True)
    with pytest.raises(RecoveryNeeded) as observed:
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    old = workflow.store.get(rid, 'develop/task/T1')
    binding = old['candidate_environment_failure']
    ref = CandidateRef.model_validate(old['candidate'])
    invoke = workflow.agent.invoke
    reads = []

    async def readonly(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if stage in {'recovery_diagnosis', 'decision'}:
            assert work == Path(ref.source) and access.candidate == ref
            assert access.mode == 'read_only' and not access.lease and access.input_seal == ref.seal
            assert access.purpose == ('diagnosis' if stage == 'recovery_diagnosis' else 'decision')
            reads.append(stage)
        if stage == 'decision':
            request = context['decision_request']
            return DecisionResult(action='approve', selected_action='repair',
                reason='Fixture selects only the controller supplied manifest task scope',
                expected_result='A later separately initialized author may repair the declared input',
                evidence_refs=list(request['evidence']))
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)

    async def no_command(*args, **kwargs):
        pytest.fail('Diagnosis and action dispatch cannot repeat the failed installer or start another author')
    monkeypatch.setattr(workflow.agent, 'invoke', readonly)
    monkeypatch.setattr(workflow.environments, '_command', no_command)
    monkeypatch.setattr(workflow.authoring, 'generate', no_command)
    workflow.recovery.submit(rid, observed.value.failure)
    await workflow.recovery.resume(rid)
    saved = workflow.store.get(rid, 'develop/task/T1')
    permit = workflow.store.get(rid, saved['recovery_permit'])
    assert reads.count('recovery_diagnosis') == 1
    assert permit['phase'] == 'started' and permit['action']['action'] == 'repair'
    assert permit['task_scopes'] == {'T1': plan.tasks[0].allowed_paths}
    assert permit['source_hash'] == binding['source_hash']
    assert not workflow.store.get(rid, 'recovery/active')
    assert workflow.store.get(rid, binding['owner'])['phase'] == 'dispatched'
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    # Admission to a decision never substitutes the distinct new-source writer
    # initialization, which remains explicitly unimplemented for this kind.
    with pytest.raises(StateConflict, match='Initial resolver repair requires its own'):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    assert (Path(ref.source) / 'environment.yml').read_text() == 'dependencies:\n  - python=3.12\n'


@pytest.mark.parametrize('drift', ['answer', 'origin', 'consumer', 'state', 'receipt'])
async def test_diagnosis_return_drift_cannot_consume_or_dispatch_resolution_action(tmp_path, monkeypatch, drift):
    from auto_agents_2.decisions import DecisionResult
    workflow, rid, plan, base = prepared(tmp_path, manifest_scope=True)
    with pytest.raises(RecoveryNeeded) as observed:
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    saved = workflow.store.get(rid, 'develop/task/T1')
    binding = saved['candidate_environment_failure']
    ref = CandidateRef.model_validate(saved['candidate'])
    invoke, replacements, diagnoses = workflow.agent.invoke, [], []

    async def changed_response(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if stage == 'decision':
            assert not replacements, 'Drift must stop before another model decision'
            request = context['decision_request']
            choices = request['scope']['candidates']
            return DecisionResult(action='approve', selected_action='diagnose' if 'diagnose' in choices else 'repair',
                reason='Fixture selects the existing controller action', expected_result='Observe without extending scope',
                evidence_refs=list(request['evidence']))
        result = await invoke(stage, context, schema, work, run, operation, fresh, access=access)
        if stage == 'recovery_diagnosis':
            assert not diagnoses and access.candidate == ref and work == Path(ref.source)
            diagnoses.append(True)
            if drift == 'answer':
                question = workflow.store.request(rid, 'clarify/97/0', 'Additional input', 'original-scope')
                workflow.store.answer(question['id'], 'Preserve this new input')
                replacements.append(lambda: workflow.store.question(question['id'])['answer'] == 'Preserve this new input')
            elif drift == 'receipt':
                pointer = binding['capture_record']['receipt']
                path = workflow.artifacts.root / pointer['hash'][:2] / pointer['hash']
                path.unlink()
                replacements.append(lambda: not path.exists())
            else:
                key = {'origin': 'rounds/another-origin', 'consumer': 'develop/task/T1', 'state': 'task_state/T1'}[drift]
                changed = ({'round': 9, 'stalled': 7} if drift == 'origin' else
                    {**workflow.store.get(rid, key), **({'implementation': 'accepted'} if drift == 'state' else
                        {'concurrent': 'Preserve same-directory consumer replacement'})})
                workflow.store.checkpoint(rid, key, changed)
                replacements.append(lambda: workflow.store.get(rid, key) == changed)
        return result

    async def no_work(*args, **kwargs):
        pytest.fail('A changed diagnosis binding cannot launch an installer or writer')
    monkeypatch.setattr(workflow.agent, 'invoke', changed_response)
    monkeypatch.setattr(workflow.environments, '_command', no_work)
    monkeypatch.setattr(workflow.authoring, 'generate', no_work)
    workflow.recovery.submit(rid, observed.value.failure)
    for _ in range(2):
        with pytest.raises(StateConflict):
            await workflow.recovery.resume(rid)
    assert diagnoses == [True] and len(replacements) == 1 and replacements[0]()
    active = workflow.store.get(rid, 'recovery/active')
    permit = workflow.store.get(rid, active['diagnosis_permit'])
    assert permit['action']['action'] == 'diagnose' and permit['phase'] == 'started' and not permit['outcome']
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
    with workflow.store.connect() as db:
        permits = workflow.store.checkpoint_rows_db(db, rid, prefix='recovery/permits/')
    assert all(value['action']['action'] == 'diagnose' for _, value in permits)


@pytest.mark.parametrize('slot', ['initial_consumer.implementation',
    'capture_record.input.input.controls.develop/task/T1.implementation',
    'capture_record.input.input.controls.invocation/example.result',
    'capture_record.input.input.controls.provider-result/example.result'])
def test_archived_initial_resolution_responses_remain_proposals(tmp_path, slot):
    from test_manifest_references import plan as source_plan

    from auto_agents_2.errors import AA2Error
    from auto_agents_2.evidence_refs import controller_context_catalog, reference_catalog
    from auto_agents_2.recovery import Diagnosis, FailureRecord, adjudicate
    response = {'summary': 'Author claims checks passed; no controller observation', 'hash': 'a' * 64}
    binding = {'failure_kind': 'initial_resolution', 'initial_consumer': {'implementation': response},
        'capture_record': {'input': {'failure': {'exit_code': 1}, 'input': {'controls': {
            'develop/task/T1': {'implementation': response}, 'invocation/example': {'result': response},
            'provider-result/example': {'result': response}}}}}}
    failure = FailureRecord.create(kind='environment', component='environment', origin_id='T1', task_id='T1',
        step='environment', obligations=['R1'], evidence_refs=['failure.evidence.command'],
        evidence={'candidate_environment_failure': binding, 'command': {'exit_code': 1}})
    plan = source_plan()
    context = {'failure': failure.model_dump(), 'plan': plan.model_dump()}
    reference = 'failure.evidence.candidate_environment_failure.' + slot + '.summary'
    for catalog in (reference_catalog(context), controller_context_catalog(context)):
        assert reference in catalog.proposals and reference not in catalog.factual
        assert 'a' * 64 not in catalog.controller
        assert 'failure.evidence.command.exit_code' in catalog.factual
    diagnosis = Diagnosis(action='recheck', task_ids=['T1'], reason='Observe actual command facts', evidence_refs=[reference])
    with pytest.raises(AA2Error, match='requires controller evidence'):
        adjudicate(failure, plan=plan, diagnosis=diagnosis, evidence_context=context, workspace=tmp_path)
    assert adjudicate(failure, plan=plan,
        diagnosis=diagnosis.model_copy(update={'evidence_refs': ['failure.evidence.command.exit_code']}),
        evidence_context=context, workspace=tmp_path).action == 'recheck'


async def test_diagnostic_binding_cannot_replace_historical_inputs(tmp_path, monkeypatch):
    from copy import deepcopy

    from auto_agents_2.candidate_initial_resolution import require_diagnosis_source
    workflow, rid, plan, base = prepared(tmp_path)
    with pytest.raises(RecoveryNeeded):
        await workflow._task(rid, plan.tasks[0], base, plan, {'specification': {}})
    binding = workflow.store.get(rid, 'develop/task/T1')['candidate_environment_failure']
    candidates = workflow.authoring.candidates

    def forbidden(*args, **kwargs):
        pytest.fail('Corrupt diagnostic metadata cannot reproduce evidence or run commands')
    monkeypatch.setattr(workflow.artifacts, 'put', forbidden)
    monkeypatch.setattr(workflow.environments, '_command', forbidden)
    for field in ('candidate', 'initial_state', 'initial_consumer', 'origin_state', 'source_hash',
                  'authority_sources', 'candidate_record', 'capture_record'):
        changed = deepcopy(binding)
        changed.pop(field)
        with pytest.raises(StateConflict):
            require_diagnosis_source(candidates, changed)
    for field, value in (('source_hash', 'not-the-original-source'),
                         ('environment', {**binding['environment'], 'plan_hash': 'another-plan'}),
                         ('initial_state', {**binding['initial_state'], 'implementation': 'accepted'})):
        changed = {**deepcopy(binding), field: value}
        with pytest.raises(StateConflict):
            require_diagnosis_source(candidates, changed)
    assert require_diagnosis_source(candidates, binding).model_dump() == binding['candidate']
    assert workflow.store.get(rid, 'rounds/T1')['round'] == 1
