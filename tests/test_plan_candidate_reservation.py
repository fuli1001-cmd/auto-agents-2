"""Plan author reservations retain actual files and cannot replay on input drift."""
import asyncio
import json
from pathlib import Path

import pytest
from test_plan_proposals import sample
from test_recovery_policy import ready

from auto_agents_2.faults import StateConflict
from auto_agents_2.plan_candidates import PlanCandidates
from auto_agents_2.plan_proposals import PROTOCOL_KEY, EvidencePlanMetadata, protocol
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


class Author:
    def __init__(self, wire):
        self.wire, self.calls = wire, 0
        self.after_write = None

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access):
        assert stage == "plan" and schema is EvidencePlanMetadata and access.mode == "candidate_write"
        self.calls += 1
        path = work / "docs/aa2/plan.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Revised plan\nKeep all substantive obligations.\n")
        writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
        self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
            "version": 1, "status": "cleaned", "attempt": writer["attempt"],
            "supervisor": "controlled-plan-author", "lease": access.lease})
        if self.after_write:
            self.after_write()
        return schema.model_validate(self.wire)


def setup(tmp_path):
    previous, context, legacy = sample()
    context = {**context, PROTOCOL_KEY: protocol("workspace-files-v1")}
    agent = Author(legacy.model_dump(exclude={"document"}))
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    engine.store.checkpoint(rid, "plan", previous.model_dump())
    return engine, rid, work, context, agent


async def test_saved_writer_response_reconciles_before_plan_consumer_checkpoint(tmp_path, monkeypatch):
    engine, rid, work, context, agent = setup(tmp_path)
    plans = PlanCandidates(engine)
    checkpoint = engine.store.checkpoint
    def interrupt(run, key, value):
        if key == plans.key("fixture/1") and value.get("phase") == "sealed":
            raise asyncio.CancelledError()
        return checkpoint(run, key, value)
    monkeypatch.setattr(engine.store, "checkpoint", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await plans.author(rid, "fixture/1", work, context)
    assert agent.calls == 1
    assert engine.store.get(rid, plans.key("fixture/1"))["phase"] == "reserved"
    original = engine.store.get(rid, "invocation/recovery/patch/fixture/1/workspace/1")
    monkeypatch.setattr(engine.store, "checkpoint", checkpoint)
    proposal, ref, pending = await plans.author(rid, "fixture/1", work, context)
    assert agent.calls == 1 and pending["phase"] == "sealed"
    assert proposal.document_refs[0]["seal"] == ref.seal
    assert engine.authority.document_text(proposal.document_refs[0]).startswith("# Revised plan")
    assert engine.store.get(rid, "invocation/recovery/patch/fixture/1/workspace/1") == original
    assert not engine.authoring.candidates.record(ref).get("acceptance")
    assert not (work / "docs/aa2/plan.md").exists()


@pytest.mark.parametrize("change", ["answer", "budget", "source"])
async def test_input_drift_retains_response_without_another_plan_author(tmp_path, monkeypatch, change):
    engine, rid, work, context, agent = setup(tmp_path)
    plans = PlanCandidates(engine)
    def alter():
        if change == "answer":
            q = engine.store.request(rid, "clarify/late/0", "Changed requirement", "fixture")
            engine.store.answer(q["id"], "Keep the new requirement")
        elif change == "budget":
            engine.store.checkpoint(rid, "rounds/T1", {"round": 9})
        else:
            (work / "user-change.txt").write_text("Preserve this")
    agent.after_write = alter
    with pytest.raises(StateConflict, match="changed"):
        await plans.author(rid, "fixture/1", work, context)
    with pytest.raises(StateConflict, match="changed"):
        await plans.author(rid, "fixture/1", work, context)
    assert agent.calls == 1 and engine.store.get(rid, plans.key("fixture/1"))["phase"] == "reserved"
    assert engine.store.get(rid, "invocation/recovery/patch/fixture/1/workspace/1")["result"]


@pytest.mark.parametrize('completion', ['completed', 'started'])
async def test_plan_environment_consumer_reconciles_only_a_completed_owned_seal(tmp_path, completion):
    engine, rid, work, context, agent = setup(tmp_path)
    (work / 'package.json').write_text('{"name":"fixture","version":"1.0.0"}')
    git(work, 'add', 'package.json')
    git(work, '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
        'commit', '-qm', 'fixture node manifest')
    plans = PlanCandidates(engine)
    proposal, original, pending = await plans.author(rid, 'fixture/1', work, context)
    assert 'package-lock.json' in pending['spec']['generated_paths']
    with engine.store.connect() as db:
        old_wire = engine.store.checkpoint_wire_bytes_db(db, rid, plans.key('fixture/1'))
    invocation = engine.store.get(rid, 'invocation/recovery/patch/fixture/1/workspace/1')
    candidates = engine.authoring.candidates
    intent = candidates.begin_derivation(original, generator='fixture-environment-lock', version='1',
                                        outputs=['package-lock.json'])
    Path(original.source, 'package-lock.json').write_text('{"name":"fixture","lockfileVersion":3,"packages":{}}')
    updated, _ = candidates.finish_derivation(original, intent,
        cleanup={'status': 'cleaned', 'identity': 'controlled-static-generator-fixture'})
    engine.store.checkpoint(rid, 'candidate-environment/' + original.id, {
        'status': completion, 'final_seal': updated.seal, 'plan_hash': digest(engine.store.get(rid, 'plan'))})
    if completion != 'completed':
        with pytest.raises(StateConflict, match='environment derivation is incomplete'):
            plans.environment_outcome(rid, pending, updated)
        assert engine.store.get(rid, plans.key('fixture/1')) == pending
    else:
        result = plans.environment_outcome(rid, pending, updated)
        assert result['candidate']['source'] == original.source
        assert result['proposal']['document_refs'][0]['seal'] == updated.seal
        assert result['proposal']['document_refs'][0]['object'] == proposal.document_refs[0]['object']
        archived = engine.artifacts.bytes(result['environment_transition']['previous_wire'])
        assert archived == old_wire and json.loads(archived) == pending
        assert plans.environment_outcome(rid, result, updated) == result
        assert not candidates.record(updated).get('acceptance')
        with pytest.raises(StateConflict):
            candidates.execution_binding(updated, [])  # The required supplemental protection review remains separate.
    assert agent.calls == 1
    assert engine.store.get(rid, 'invocation/recovery/patch/fixture/1/workspace/1') == invocation
