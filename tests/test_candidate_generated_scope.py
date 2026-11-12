"""Controller output scope never becomes permission for an author to write it."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import git

candidate = candidate_fixture


def plan_source(candidate, *, author_lock=False):
    service, initial, project = candidate
    spec = CandidateSpec(run=initial.run, operation='fixture-plan', stage='plan', purpose='plan_amendment',
        generation=1, allowed_paths=['docs/aa2/plan.md'], generated_paths=['package-lock.json'])
    ref = service.create(spec, git(project, 'rev-parse', 'HEAD'))
    def author(work):
        (work / 'docs/aa2').mkdir(parents=True)
        (work / 'docs/aa2/plan.md').write_text('# Actual plan\n')
        if author_lock:
            (work / 'package-lock.json').write_text('{"lockfileVersion":3}')
    return service, sealed(service, ref, author)


def generated_plan(candidate):
    service, ref = plan_source(candidate)
    service.precheck(ref)
    service.authorize_execution(ref)
    intent = service.begin_derivation(ref, generator='fixture-controller-lock', version='1', outputs=['package-lock.json'])
    Path(ref.source, 'package-lock.json').write_text('{"lockfileVersion":3}')
    updated, receipt = service.finish_derivation(ref, intent,
        cleanup={'status': 'cleaned', 'identity': 'controlled-static-generator-fixture'})
    return service, updated, receipt


def test_exact_completed_controller_delta_is_prechecked_but_still_requires_protection(candidate):
    service, ref, receipt = generated_plan(candidate)
    record = service.record(ref)
    assert record['spec']['allowed_paths'] == ['docs/aa2/plan.md']
    assert service.artifacts.json(receipt)['intent'] in record['derivation_intents']
    assert service.artifacts.json(record['precheck'])['protected_paths'] == ['package-lock.json']
    assert not record.get('acceptance') and not record.get('execution_gate')
    with pytest.raises(StateConflict):
        service.execution_binding(ref, [])


def test_declared_generator_path_does_not_authorize_an_author_write(candidate):
    service, ref = plan_source(candidate, author_lock=True)
    with pytest.raises(PolicyViolation, match='outside its accepted scope'):
        service.precheck(ref)
    assert Path(ref.source, 'package-lock.json').read_text() == '{"lockfileVersion":3}'
    assert service.record(ref)['status'] == 'AUTHOR_SEALED'
    assert not service.record(ref).get('execution_gate')


@pytest.mark.parametrize('damage', ['missing', 'unowned_intent', 'delta', 'cleanup', 'owner', 'output', 'pending', 'generator'])
def test_forged_or_incomplete_derivation_never_admits_extra_source_scope(candidate, damage):
    service, ref, receipt = generated_plan(candidate)
    record = service.record(ref)
    raw = service.artifacts.json(receipt)
    if damage == 'missing':
        record['derivations'] = []
    elif damage == 'pending':
        record['pending_derivation'] = {'unfinished': True}
    else:
        if damage == 'unowned_intent':
            raw['intent'] = service.artifacts.put({'different': 'unreserved'}, 'candidate_derivation_intent')
        elif damage == 'delta':
            raw['delta'] = []
        elif damage == 'cleanup':
            raw['cleanup'] = {'status': 'unknown', 'identity': 'unconfirmed'}
        elif damage == 'owner':
            raw['candidate'] = 'candidate_unrelated'
        elif damage == 'generator':
            raw['generator'] = 'unreserved-generator'
        else:
            raw['outputs'] = ['README.md']
        record['derivations'] = [service.artifacts.put(raw, 'candidate_derivation')]
    service._save(ref, record)
    with pytest.raises(StateConflict):
        service.precheck(ref)
    assert not service.record(ref).get('execution_gate')
    assert not service.record(ref).get('acceptance')


async def test_scope_proof_cannot_be_replaced_after_protection_before_execution(candidate):
    from auto_agents_2.authoring import AuthoringService
    from auto_agents_2.models import ReviewResult
    service, ref, _ = generated_plan(candidate)
    class Reviewer:
        async def invoke(self, stage, request, schema, workspace, run, operation, fresh=False, *, access):
            assert stage == 'review' and access.mode == 'read_only' and request['candidate_seal'] == ref.seal
            result = ReviewResult(approved=True, summary='Controlled protection fixture; no real provider')
            service.store.checkpoint(run, 'invocation/' + operation, {'result': result.model_dump()})
            return result
    await AuthoringService(service.store, service.resources, Reviewer()).review_protection(ref, {})
    record = service.record(ref)
    record['derivation_intents'] = []
    service._save(ref, record)
    with pytest.raises(StateConflict, match='scope evidence changed'):
        service.execution_binding(ref, [])
    with pytest.raises(StateConflict, match='scope evidence changed'):
        service.accept(ref, {'output_protocol': 'workspace-files-v1'})
