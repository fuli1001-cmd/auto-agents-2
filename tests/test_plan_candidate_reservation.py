"""Plan author reservations retain actual files and cannot replay on input drift."""
import asyncio

import pytest
from test_plan_proposals import sample
from test_recovery_policy import ready

from auto_agents_2.faults import StateConflict
from auto_agents_2.plan_candidates import PlanCandidates
from auto_agents_2.plan_proposals import PROTOCOL_KEY, EvidencePlanMetadata, protocol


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
