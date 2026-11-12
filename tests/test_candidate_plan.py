"""Initial plan authoring keeps DAG/admission metadata and one actual document."""
import sys
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract, evidence_review
from test_recovery_policy import ready

from auto_agents_2.evidence_admission import admission_context
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import (
    Command,
    Coverage,
    IntakeResult,
    PlanMetadata,
    Requirement,
    TaskSpec,
    parse_plan,
)
from auto_agents_2.plan_revision import materialize_plan
from auto_agents_2.workspace import git


class Planner:
    def __init__(self):
        self.calls = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access):
        self.calls.append((stage, access.mode, work))
        if stage == "plan":
            assert schema is PlanMetadata and access.mode == "candidate_write"
            (work / "docs/aa2").mkdir(parents=True, exist_ok=True)
            (work / "docs/aa2/plan.md").write_text("# Actual plan\nImplement the requirement, check it, then independently review.\n")
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-plan-fixture", "lease": access.lease})
            command = Command(argv=[sys.executable, "-m", "pytest", "tests"], expected_tests=1)
            task = TaskSpec(id="T1", title="implement", description="implement the requirement", requirement_ids=["R1"],
                allowed_paths=["app.py", "tests"], acceptance=["required behavior"], checks=[command])
            return PlanMetadata(summary="one task", tasks=[task], final_checks=[command],
                runtime_probes=[Command(argv=[sys.executable, "-c", "import app"])], evidence_contract=empty_contract(context))
        assert stage == "review" and fresh and access.mode == "read_only"
        assert context["review_kind"] == "plan"
        assert "document" not in context["plan"]
        assert (work / "docs/aa2/plan.md").is_file()
        return evidence_review(context)


def setup(tmp_path):
    agent = Planner()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    assessment = IntakeResult(summary="required behavior", document="Original requirement",
        requirements=[Requirement(id="R1", description="required behavior", acceptance=["required behavior"])],
        coverage=[Coverage(requirement_id="R1", status="changed", rationale="new requirement")])
    engine.store.checkpoints(rid, {"plan": None, "clarify": assessment.model_dump(), "recovery/active": None})
    context = {"specification": assessment.model_dump(), **admission_context(lambda key: engine.store.get(rid, key),
        shared_browsers=engine.config.load().shared_cache.enabled)}
    return engine, rid, work, assessment, context, agent


async def test_initial_plan_keeps_structured_contract_and_single_authored_document(tmp_path, monkeypatch):
    engine, rid, work, assessment, context, agent = setup(tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("New plan cannot render or apply a JSON document")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    monkeypatch.setattr("auto_agents_2.plan_revision.atomic_write", forbidden)
    raw = await engine._candidate_plan(rid, work, context, assessment)
    plan = parse_plan(raw)
    assert isinstance(plan, PlanMetadata) and "document" not in raw
    assert plan.tasks[0].origin_id == "T1" and plan.tasks[0].checks[0].expected_tests == 1
    assert engine.store.get(rid, "task_origins") == {"T1": "T1"}
    pending = engine.store.get(rid, "candidate/plan")
    assert git(work, "rev-parse", "HEAD") == pending["commit"]
    assert (work / "docs/aa2/plan.md").read_bytes() == (Path(pending["candidate"]["source"]) / "docs/aa2/plan.md").read_bytes()
    materialize_plan(engine.store, rid, work, plan)
    assert await engine._candidate_plan(rid, work, context, assessment) == raw
    assert len(agent.calls) == 2


@pytest.mark.parametrize("boundary", ["handoff", "publication"])
async def test_initial_plan_handoff_restart_reuses_author_and_review(tmp_path, monkeypatch, boundary):
    engine, rid, work, assessment, context, agent = setup(tmp_path)
    target = engine.workspaces if boundary == "handoff" else engine.store
    name = "handoff_candidate" if boundary == "handoff" else "publish_candidate_stage"
    original = getattr(target, name)
    def interrupt(*args, **kwargs):
        if boundary == "handoff":
            original(*args, **kwargs)
        raise OSError("injected plan handoff interruption")
    monkeypatch.setattr(target, name, interrupt)
    with pytest.raises(OSError):
        await engine._candidate_plan(rid, work, context, assessment)
    before = engine.store.get(rid, "candidate/plan")
    monkeypatch.setattr(target, name, original)
    await engine._candidate_plan(rid, work, context, assessment)
    after = engine.store.get(rid, "candidate/plan")
    assert after["candidate"] == before["candidate"] and after["review"] == before["review"]
    assert len(agent.calls) == 2


@pytest.mark.parametrize("body", ["user-edited plan\n", "user addition\n" * 100])
async def test_metadata_plan_checkout_drift_is_not_rewritten(tmp_path, body):
    engine, rid, work, assessment, context, _ = setup(tmp_path)
    raw = await engine._candidate_plan(rid, work, context, assessment)
    path = work / "docs/aa2/plan.md"
    path.write_text(body)
    with pytest.raises(StateConflict, match="checkout differs"):
        materialize_plan(engine.store, rid, work, parse_plan(raw))
    assert path.read_text() == body
