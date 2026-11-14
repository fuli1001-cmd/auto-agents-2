"""An authorized plan writer uses a separate candidate; failed task stays readonly."""
import asyncio
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract, seed_requirements
from plan_proposal_fixtures import EvidencePlanPatch, proposal_response
from test_unknown_resolution_diagnosis import configured_case

from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.plan_revision import PlanPatch
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.util import digest


@pytest.mark.parametrize('drift', [None, 'answer', 'permit', 'failed_source', 'native_bytes', 'native_status',
                                  'native_lost_access', 'native_probe'])
async def test_plan_author_has_own_scope_and_preserves_failed_input(tmp_path, monkeypatch, drift):
    engine, rid, plan, base, context = configured_case(tmp_path)
    seed_requirements(engine, rid, plan)
    engine.workspaces.allocate(rid, 'integration', base)
    with pytest.raises(HumanIntervention) as caught:
        await engine._observed_task(rid, plan.tasks[0], base, plan, context)
    original = engine.store.get(rid, 'develop/task/T1')
    old_path = Path(original['workspace'])
    old_bytes = {p.relative_to(old_path).as_posix(): p.read_bytes() for p in old_path.rglob('*') if p.is_file()}
    respond = engine.agent._respond
    authors = []
    async def propose(stage, ctx, schema, work, run, operation, fresh=False):
        if schema is Diagnosis:
            return Diagnosis(action='plan_patch', task_ids=['T1'], evidence_refs=['failure.evidence'],
                             reason='Clarify the same dependency preparation contract')
        if schema in (PlanPatch, EvidencePlanPatch):
            authors.append(str(work))
            assert str(work) != str(old_path)
            revised = parse_plan(ctx['plan']).tasks[0].model_copy(deep=True)
            revised.description += '; preserve all original checks'
            return proposal_response(PlanPatch(base_revision=ctx['base_revision'], failure_ids=[ctx['failure']['id']],
                reason='Clarify preparation', document='Same obligations and owned task.', upsert_tasks=[revised],
                evidence_contract=empty_contract(ctx)), ctx, schema)
        return await respond(stage, ctx, schema, work, run, operation, fresh)
    monkeypatch.setattr(engine.agent, '_respond', propose)
    await engine._wait_prerequisite(rid, caught.value)
    create = engine.authoring.candidates.begin_write
    changes = {}
    def race(ref, *, attempt):
        access = create(ref, attempt=attempt)
        if engine.authoring.candidates.record(ref)['spec']['purpose'] == 'plan_amendment' and drift and not drift.startswith('native_'):
            if drift == 'answer':
                question = engine.store.request(rid, 'clarify/plan-source-race/0', 'Concurrent input', 'fixture')
                engine.store.answer(question['id'], 'preserve new answer')
                changes['question'] = question['id']
            elif drift == 'permit':
                key = engine.store.get(rid, 'recovery/active')['permit']
                value = {**engine.store.get(rid, key), 'concurrent': True}
                engine.store.checkpoint(rid, key, value)
                changes[key] = value
            else:
                (old_path / 'package.json').write_text('{"name":"preserve concurrent source"}')
        return access
    monkeypatch.setattr(engine.authoring.candidates, 'begin_write', race)
    native_changes = []
    if drift and drift.startswith('native_'):
        from types import SimpleNamespace

        from auto_agents_2.providers import ProviderRouter
        from auto_agents_2.transports import CodexTransport
        transport = CodexTransport()
        native = engine.store.root / 'fake-plan-native'
        native.mkdir()
        monkeypatch.setattr(transport, 'native_home', lambda _: native)
        router = ProviderRouter(engine.config, engine.store, engine.sandbox, transports={'codex': transport})
        effective = {'kind': 'codex', 'provider': 'codex', 'binary': '/usr/bin/false', 'model': 'EXAMPLE_MODEL',
            'effort': 'high', 'native_profile': '', 'level': 'fixture', 'prompt_profile': '', 'args': [],
            'environment': {'CODEX_HOME': str(native)}, 'fingerprint': digest('no-launch-plan-fixture')}
        monkeypatch.setattr(router, 'effective', lambda *args: effective)
        prepare_context = router._prepare_context
        monkeypatch.setattr(router, '_prepare_context', lambda *args: prepare_context(*args) if args[0] == 'material_probe'
            else SimpleNamespace(payload={'fixture': 'inline plan'},
                version='fixture-inline', purpose='plan', selections=[], reference_map={}))
        probe_id = digest('controlled-plan-material-probe')
        async def material_identity(*args, **kwargs):
            from auto_agents_2.workspace import file_digest
            return {'key': probe_id, 'binary': effective['binary'], 'binary_hash': file_digest(Path(effective['binary'])),
                    'version_hash': digest('synthetic version; no installed qualification')}
        monkeypatch.setattr(router, '_material_identity', material_identity)
        argv = transport.argv
        def changed_argv(*args, **kwargs):
            result = argv(*args, **kwargs)
            if drift in {'native_lost_access', 'native_probe'}:
                return result
            access = kwargs['access']
            if drift == 'native_bytes':
                target = Path(access.candidate.source) / 'concurrent-plan-input.txt'
                target.write_text('preserve concurrent plan input')
                native_changes.append(target)
            else:
                data = engine.authoring.candidates.record(access.candidate)
                data.update(status='QUIESCENT', writer={**data['writer'], 'status': 'cleaned'})
                key = 'workspace-candidate/' + access.candidate.id
                engine.store.checkpoint(rid, key, data)
                native_changes.append((key, data))
            return result
        monkeypatch.setattr(transport, 'argv', changed_argv)
        async def forbidden_spawn(*args, **kwargs):
            if drift == 'native_probe':
                native_changes.append('controlled_probe_launch_boundary')
                raise asyncio.CancelledError('Controlled probe reached launch boundary; no process/capability produced')
            pytest.fail('Changed writer lifecycle/input after argv preparation must not spawn')
        monkeypatch.setattr(router.sandbox, 'spawn', forbidden_spawn)
        invoke = engine.agent.invoke
        async def route(stage, ctx, schema, work, run, operation, fresh=False, *, access=None):
            if stage == 'plan' and drift == 'native_lost_access':
                native_changes.append('ordinary_review_without_access')
                from auto_agents_2.models import ReviewResult
                return await router._call(effective, 'review', ctx, ReviewResult, work, run, 'ordinary-review-without-access', True)
            if stage == 'plan' and drift == 'native_probe':
                return await router._ensure_material_read(effective, work, run, False)
            target = router.invoke if stage == 'plan' else invoke
            return await target(stage, ctx, schema, work, run, operation, fresh, access=access)
        monkeypatch.setattr(engine.agent, 'invoke', route)
    generate = engine.authoring.generate
    sealed = []
    async def after_author(*args, **kwargs):
        result = await generate(*args, **kwargs)
        sealed.append(result.candidate_ref)
        raise asyncio.CancelledError('Author sealed; plan consumer not yet published')
    monkeypatch.setattr(engine.authoring, 'generate', after_author)
    with pytest.raises(StateConflict if drift and drift != 'native_probe' else asyncio.CancelledError):
        await engine.recovery.resume(rid)
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1 and engine.agent.implementations == 1
    assert not engine.store.get(rid, 'develop/task/T1').get('commit')
    if drift:
        assert not authors and not sealed
        if drift.startswith('native_'):
            assert len(native_changes) == 1
            if drift in {'native_lost_access', 'native_probe'}:
                assert engine.store.get(rid, 'material-capability/' + probe_id) is None
                assert not list((engine.store.root / 'processes').glob('*.json'))
            if drift == 'native_bytes':
                assert native_changes[0].read_text() == 'preserve concurrent plan input'
            elif drift == 'native_status':
                key, data = native_changes[0]
                assert engine.store.get(rid, key) == data
        for key, value in changes.items():
            assert (engine.store.question(value)['answer'] == 'preserve new answer' if key == 'question'
                    else engine.store.get(rid, key) == value)
    else:
        assert len(authors) == len(sealed) == 1
        journal = engine.store.get(rid, 'authoring/' + digest([
            engine.authoring.candidates.record(sealed[0])['spec']['operation'], 1]))
        assert journal['status'] == 'sealed'
        with pytest.raises(asyncio.CancelledError):
            await engine.recovery.resume(rid)
        assert len(authors) == 1 and sealed[0] == sealed[1]
    actual = {p.relative_to(old_path).as_posix(): p.read_bytes() for p in old_path.rglob('*') if p.is_file()}
    assert actual == ({**old_bytes, 'package.json': b'{"name":"preserve concurrent source"}'}
                      if drift == 'failed_source' else old_bytes)
