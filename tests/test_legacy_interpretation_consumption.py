"""Ordinary legacy caches stay usable without becoming submitted user methods.

Model responses are scenario fixtures. Intake parsing, persisted checkpoints,
authority validation, Git, checks and downstream acceptance use the real Engine.
Active research corrections are covered in test_research_correction_handoff.py.
"""
import asyncio
import copy

import pytest
from authority_review_fixtures import authority_review
from test_decisions import ApprovingAgent
from test_delivery import fixture
from test_workflow import engine

from auto_agents_2.models import Coverage, DocumentResult, IntakeResult, Requirement

METHOD = "Use a pure local function for addition."


class LegacyInterpretationAgent(ApprovingAgent):
    def __init__(self, misattribute):
        super().__init__()
        self.misattribute = misattribute
        self.stop_before_design = True
        self.authors = {"clarify": 0, "provider_research": 0}
        self.design_bases = []
        self.research_seen = []

    async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
        if stage == "clarify":
            self.authors[stage] += 1
            result = await super()._respond(stage, context, schema, work, rid, operation, fresh)
            result.document += "\nSuggested implementation: " + METHOD
            return result
        if stage == "provider_research":
            self.authors[stage] += 1
            return DocumentResult(summary="No external provider", document="Suggestion: " + METHOD)
        if stage == "design":
            if self.stop_before_design:
                raise asyncio.CancelledError()
            self.research_seen.append(copy.deepcopy(context["provider_research"]))
            return DocumentResult(summary="Local addition", document=METHOD)
        if context.get("review_kind") == "design":
            self.design_bases.append(copy.deepcopy(context["controller_review_basis"]))
            result = authority_review(context)
            result.authority["technical_choices"] = [{
                "id": "local-function", "clause": METHOD, "goal_ids": ["requirement:R1"],
                "method_origin": "explicit_input_method" if self.misattribute else "derived_choice",
                "method_source": "specification" if self.misattribute else "candidate",
                "input_quote": METHOD if self.misattribute else "",
                "feasibility": "not_yet_verified", "evidence_refs": ["design_documents"],
                "reason": "Preserve the addition goal; selection still needs actual checks.",
            }]
            return result
        return await super()._respond(stage, context, schema, work, rid, operation, fresh)


@pytest.mark.parametrize("misattribute", [False, True], ids=["derived-choice", "false-user-method"])
async def test_ordinary_legacy_caches_are_consumed_with_current_source_authority(tmp_path, misattribute):
    project, request = fixture(tmp_path)
    request.write_text("Add two numbers.")
    agent = LegacyInterpretationAgent(misattribute)
    workflow = engine(project, agent)
    # Admit actual historical inputs before any native candidate/policy exists;
    # never strip a new-protocol result or discard its author journal.
    rid = workflow.store.admit(str(request), workflow.config.load().model_dump(mode="json"),
                              original_project=project)["id"]
    base = workflow.workspaces.committed_baseline(rid, "main")
    workflow.store.checkpoint(rid, "baseline", base)
    workflow.store.update(rid, target_branch="main")
    work = workflow.workspaces.allocate(rid, "integration", base)
    prior_spec = IntakeResult(summary="addition", document="Add two numbers.\nSuggested implementation: " + METHOD,
        requirements=[Requirement(id="R1", description="addition", acceptance=["sum"])],
        coverage=[Coverage(requirement_id="R1", status="changed", rationale="New requirement")]).model_dump()
    prior_research = DocumentResult(summary="No external provider", document="Suggestion: " + METHOD).model_dump()
    specification = {key: prior_spec[key] for key in ("summary", "document", "requirements", "coverage")}
    research = {key: prior_research[key] for key in ("summary", "document", "sources")}
    assert research["sources"] == []
    workflow.store.checkpoints(rid, {
        "clarify": specification, "provider_research": research,
        "invocation/clarify": {"result": prior_spec, "artifact": workflow.artifacts.put(prior_spec, "clarify")},
        "invocation/provider_research": {"result": prior_research,
            "artifact": workflow.artifacts.put(prior_research, "provider_research")},
    })
    report = work / "docs/aa2/provider_research.md"
    report.parent.mkdir(parents=True)
    report.write_text(prior_research["document"])
    assert workflow.store.get(rid, "skills/policy") is None
    assert workflow.store.get(rid, "authority/accepted/clarify") is None
    assert workflow.store.get(rid, "authority/accepted/provider_research") is None
    async def pause_before_design(*args):
        raise asyncio.CancelledError()
    workflow._candidate_design = pause_before_design
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    capture = workflow.store.get(rid, "capture")
    assert workflow.store.get(rid, "authority/correction") is None
    authors = dict(agent.authors)
    agent.stop_before_design = False

    resumed = engine(project, agent)
    result = await resumed.start(run_id=rid)
    # One retained response per stage, zero current author calls on either start.
    assert agent.authors == authors == {"clarify": 0, "provider_research": 0}
    assert agent.research_seen == [research]
    assert resumed.store.get(rid, "clarify") == specification
    assert resumed.store.get(rid, "provider_research") == research
    assert resumed.store.get(rid, "capture") == capture
    assert resumed.store.get(rid, "authority/accepted/clarify") is None
    assert resumed.store.get(rid, "authority/accepted/provider_research") is None
    assert resumed.store.get(rid, "authority/correction") is None
    assert result["data"]["replans"] == 0

    for basis in agent.design_bases:
        sources = basis["sources"]
        assert sources["input"]["kind"] == "submitted_input"
        assert sources["input"]["text"] == request.read_text()
        assert METHOD not in sources["input"]["text"]
        assert sources["specification"]["kind"] == "accepted_interpretation"
        assert METHOD in sources["specification"]["text"]
        assert sources["candidate"]["kind"] == "proposal"
        assert METHOD in sources["candidate"]["text"]
        assert not any(row["kind"] == "submitted_answer" for row in sources.values())

    invalid = [e for e in resumed.store.events(rid) if e["kind"] == "review.authority_invalid"]
    if misattribute:
        assert result["status"] == "PAUSED"
        assert len(agent.design_bases) == len(invalid) == 2
        assert {e["data"]["code"] for e in invalid} == {"method_does_not_quote_submitted_input"}
        assert resumed.store.get(rid, "recovery/path-exhausted")
        assert resumed.store.get(rid, "authority/accepted/design") is None
        assert resumed.store.get(rid, "plan") is None
        assert not any(stage == "implement" for stage, _ in agent.calls)
        assert resumed.store.get(rid, "delivery/receipt") is None
    else:
        assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "DELIVERED"
        assert not invalid and len(agent.design_bases) == 1
        accepted = resumed.store.get(rid, "authority/accepted/design")
        review = resumed.store.get(rid, accepted["review_key"])["review"]
        assert review["authority"]["technical_choices"][0]["method_origin"] == "derived_choice"
        assert (project / "calc.py").is_file()
        checks = resumed.store.get(rid, "verify/checks")
        assert checks and all(row["exit_code"] == 0 and not row["failure_reasons"] for row in checks)
        assert resumed.store.get(rid, "rounds/T1")["round"] == 1
