"""Exercise controller authorization and bounded, scoped initial-plan repair."""
from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from evidence_test_fixtures import evidence_plan
from test_decisions import setup
from test_recovery_contracts import plan

from auto_agents_2.engine import Replan
from auto_agents_2.errors import AA2Error, PlanRepairStopped
from auto_agents_2.evidence_admission import admission_context
from auto_agents_2.models import ReviewResult
from auto_agents_2.plan_repair_progress import CONTEXT, ROOT, _advance, author_context, validate_scope
from auto_agents_2.plan_review_completion import INVOCATION, PREFIX
from auto_agents_2.util import digest


def rejected_review(engine, rid, candidate, blocked, generation):
    store = engine.store
    context, _ = engine.authority.prepare(rid, "review", {"review_kind": "plan", "plan": candidate},
                                          ReviewResult, engine.project, "plan-review")
    basis = context["controller_review_basis"]
    review = authority_review(context, approved=False, summary=f"Review {generation}")
    template = review.findings[0]
    review.findings = [template.model_copy(update={"location": key}) for key in blocked]
    by_id = {row["id"]: row for row in basis["criteria"]}
    review.authority["findings"] = [
        {"finding_index": index, "criterion_id": key, "kind": "source_dispute", "owner": "plan",
         "source_quote": by_id[key]["statement"], "observation_refs": ["candidate"],
         "method_source": "candidate", "method_quote": "four", "rationale": "Independently reviewed missing check"}
        for index, key in enumerate(blocked)
    ]
    for row in review.authority["coverage"]:
        row["status"] = "unverified" if row["criterion_id"] in blocked else "satisfied"
    engine.authority.record(rid, review, context, "plan-review")
    body = review.model_dump()
    identity = digest([candidate, generation])
    key = PREFIX + identity
    seal = {"hash": identity}
    artifact = engine.artifacts.put(body, "completed_plan_review")
    before = store.get(rid, INVOCATION)
    updates = ({INVOCATION + "/history/" + digest(before): before} if before else {})
    store.checkpoints(rid, {**updates, key: {"generation": generation, "result": artifact},
        "candidate/plan": {"metadata": candidate, "candidate": {"seal": seal}},
        INVOCATION: {"identity": identity, "plan_review_completion": key, "generation": generation,
                     "candidate_seal": seal, "artifact": artifact, "result": body}})
    return review


@pytest.mark.asyncio
async def test_plan_repair_continues_past_old_limit_then_stops_on_two_stalls(tmp_path, monkeypatch):
    engine, rid = setup(tmp_path)
    store = engine.store

    async def forbidden(*args, **kwargs):
        pytest.fail("Verified plan-only progress should use the controller rule")

    monkeypatch.setattr(engine, "_ask", forbidden)
    monkeypatch.setattr(engine.decisions, "propose", forbidden)
    context = admission_context(lambda key: store.get(rid, key))
    candidate = evidence_plan(plan(), context).model_dump()
    for generation in range(6):
        # Fix one old blocker per revision, then repeat the very last blocker.
        blocked = [f"requirement:R{i}" for i in range(min(generation, 3) + 1, 5)]
        if 0 < generation < 4:
            candidate["tasks"][generation - 1]["acceptance"].append(f"Require the missing assertion for R{generation}")
        candidate = deepcopy(candidate)
        review = rejected_review(engine, rid, candidate, blocked, generation)
        with pytest.raises(Replan) as routed:
            engine.authority.route_dispute(rid, review)
        engine._controller_replan(rid, routed.value)
        if generation == 5:
            for _ in range(2):
                with pytest.raises(PlanRepairStopped, match="连续两轮"):
                    await engine._resume_replan(rid)
            assert store.get(rid, ROOT + "5")["no_progress"] == 2
            assert store.get(rid, "candidate/plan")["metadata"] == candidate
            break
        await engine._resume_replan(rid)
        measured = store.get(rid, ROOT + str(generation))
        assert measured["no_progress"] == int(generation == 4)
        assert measured["closed"] == ([f"requirement:R{generation}"] if 0 < generation < 4 else [])
        scoped = author_context(engine, rid)[CONTEXT]
        assert scoped["tasks"] == [key.replace("requirement:R", "T") for key in blocked]
        validate_scope(scoped, candidate)
        if generation >= 1:
            unrelated = deepcopy(candidate)
            unrelated["tasks"][0]["acceptance"].append("An unrelated change")
            with pytest.raises(AA2Error, match="范围外的任务"):
                validate_scope(scoped, unrelated)
    assert store.run(rid)["data"]["replans"] == 5
    assert not store.pending(rid) and store.get(rid, "plan") is None


def test_rephrasing_and_recovering_a_regressed_item_do_not_earn_progress():
    old = {"verified": ["A"], "blocked": ["B", "C"], "content": "v0"}
    regression = _advance(old, {"verified": ["B"], "blocked": ["A", "C"], "content": "v1"})
    assert regression["closed"] == ["B"] and regression["regression"] == ["A"]
    assert regression["no_progress"] == 1
    regained = _advance(regression, {"verified": ["A", "B"], "blocked": ["C"], "content": "v2"})
    assert regained["closed"] == [] and regained["no_progress"] == 2
    same_plan = _advance(old, {"verified": ["A", "B"], "blocked": ["C"], "content": "v0"})
    assert same_plan["no_progress"] == 1


def test_cli_surfaces_plan_stall_as_error(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from auto_agents_2.cli import app
    from auto_agents_2.engine import WorkflowEngine

    engine, rid = setup(tmp_path)

    async def stopped(*args, **kwargs):
        return {"id": rid, "status": "PAUSED", "data": {
            "last_error": PlanRepairStopped.code, "pause_reason": PlanRepairStopped.reason}}

    monkeypatch.setattr(WorkflowEngine, "start", stopped)
    result = CliRunner().invoke(app, ["run", "--project", str(engine.project)])
    assert result.exit_code == 2
    assert PlanRepairStopped.code in result.output and "连续两轮" in result.output
