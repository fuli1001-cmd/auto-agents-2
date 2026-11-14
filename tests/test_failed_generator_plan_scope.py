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


@pytest.mark.parametrize('drift', [None, 'answer', 'permit', 'failed_source'])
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
        if engine.authoring.candidates.record(ref)['spec']['purpose'] == 'plan_amendment' and drift:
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
    generate = engine.authoring.generate
    sealed = []
    async def after_author(*args, **kwargs):
        result = await generate(*args, **kwargs)
        sealed.append(result.candidate_ref)
        raise asyncio.CancelledError('Author sealed; plan consumer not yet published')
    monkeypatch.setattr(engine.authoring, 'generate', after_author)
    with pytest.raises(StateConflict if drift else asyncio.CancelledError):
        await engine.recovery.resume(rid)
    assert engine.store.get(rid, 'rounds/T1')['round'] == 1 and engine.agent.implementations == 1
    assert not engine.store.get(rid, 'develop/task/T1').get('commit')
    if drift:
        assert not authors and not sealed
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
