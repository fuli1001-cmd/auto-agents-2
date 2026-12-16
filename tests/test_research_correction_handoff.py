"""Isolated real-Engine counterexamples; no historical project is accessed.

Model and external-research responses use existing scenario fixtures. Git,
verification, checkpoints, authority validation and recovery are production code.
"""
import asyncio

import pytest
from authority_review_fixtures import authority_review
from test_authority_workflow import BAD_METHOD, GOOD_METHOD
from test_decisions import ApprovingAgent
from test_research_document_ledger import capture
from test_workflow import engine

from auto_agents_2.models import DocumentResult, Finding, SourceEvidence
from auto_agents_2.research import ResearchService
from auto_agents_2.research_report import END, START


class ResearchCorrectionAgent(ApprovingAgent):
    def __init__(self, drop_sources=False):
        super().__init__()
        self.authors = 0
        self.reviews = 0
        self.drop_sources = drop_sources

    async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
        if stage == "provider_research":
            self.authors += 1
            return DocumentResult(summary="research", document=(
                BAD_METHOD if self.authors == 1 or self.drop_sources else GOOD_METHOD),
                sources=[] if self.drop_sources and self.authors > 1 else [
                    SourceEvidence(url="https://fixture.invalid/reference", claim="fixture")])
        if context.get("review_kind") == "research":
            self.reviews += 1
            if self.authors == 1:
                result = authority_review(context, approved=False, summary="Research invented a mandatory method",
                    findings=[Finding(severity="major", location="research", description="Misattributed method",
                        evidence="candidate and original input", resolution="Correct the responsible research")])
                finding = result.authority["findings"][0]
                finding.update(kind="source_dispute", owner="provider_research",
                    method_source="candidate", method_quote=BAD_METHOD)
                for row in result.authority["coverage"]:
                    if row["criterion_id"] == finding["criterion_id"]:
                        row["status"] = "unverified"
                return result
            if self.drop_sources:
                assert context["controller_review_basis"]["correction"]
                raise asyncio.CancelledError()
            result = authority_review(context)
            correction = context["controller_review_basis"]["correction"]
            result.authority["amendments"] = [{"source": "previous_contract", "old_quote": clause,
                "new_quote": GOOD_METHOD, "preserve_ids": correction["preserve_ids"],
                "reason": "Preserve the business goal, remove the invented method"}
                for clause in correction["clauses"]]
            return result
        if stage == "design":
            raise asyncio.CancelledError()
        return await super()._respond(stage, context, schema, work, rid, operation, fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_sources", [False, True])
async def test_research_correction_must_be_reviewed_and_closed(tmp_path, local_research, drop_sources):
    project = tmp_path / "project"
    project.mkdir()
    request = tmp_path / "request.md"
    request.write_text("Add two numbers and preserve all assertions.")
    agent = ResearchCorrectionAgent(drop_sources)
    workflow = engine(project, agent)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    rid = workflow.store.current()["id"]
    assert agent.reviews == 2, "A pending correction cannot skip independent review when sources are removed"
    correction = workflow.store.get(rid, "authority/correction")
    if drop_sources:
        assert workflow.store.get(rid, "provider_research") is None
    else:
        assert correction.get("completed"), "Accepted research must close its original correction"
        assert workflow.authority.author_scope(rid, "provider_research")["correction"] is None


class CorrectedEmptyAgent(ResearchCorrectionAgent):
    async def _respond(self, stage, context, schema, *args, **kwargs):
        result = await super()._respond(stage, context, schema, *args, **kwargs)
        if stage == "provider_research" and self.authors > 1:
            result.sources = []
        return result


@pytest.fixture
def local_research(monkeypatch):
    async def retrieve(service, url):
        assert url == "https://fixture.invalid/reference"
        return capture(service.artifacts, url, "Offline reference for the proposed research method.")
    monkeypatch.setattr(ResearchService, "capture", retrieve)


def scenario(tmp_path, agent):
    project = tmp_path / "project"
    project.mkdir()
    request = tmp_path / "request.md"
    request.write_text("Add two numbers and preserve all assertions.")
    return engine(project, agent), request


async def test_corrected_empty_research_closes_same_dispute_without_changing_budget(tmp_path, local_research):
    from auto_agents_2.util import digest
    agent = CorrectedEmptyAgent()
    workflow, request = scenario(tmp_path, agent)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    rid = workflow.store.current()["id"]
    document = workflow.store.get(rid, "provider_research")
    correction = workflow.store.get(rid, "authority/correction")
    assert document["sources"] == [] and "document" not in document
    assert workflow.authority.document_text(document["document_refs"][0]) == GOOD_METHOD
    previous = workflow.authority.document_text(correction["previous"]["document_refs"][0])
    body, marker, appendix = previous.partition("\n\n" + START)
    assert body == BAD_METHOD and marker and appendix.rstrip().endswith(END)
    assert (workflow.store.root / "worktrees" / rid / "integration/docs/aa2/provider_research.md").read_text() == GOOD_METHOD
    assert correction["completed"]["artifact_hash"] == digest(document)
    assert agent.reviews == 2 and workflow.store.run(rid)["data"]["replans"] == 1


@pytest.mark.parametrize("when", ["before", "after"])
async def test_research_acceptance_and_correction_close_atomically_on_resume(tmp_path, monkeypatch, local_research, when):
    agent = CorrectedEmptyAgent()
    workflow, request = scenario(tmp_path, agent)
    publish = workflow.store.publish_candidate_stage

    def interrupt(rid, owner, pending, candidate, sources, updates):
        if "provider_research" in updates and updates.get("authority/correction", {}).get("completed"):
            if when == "after":
                publish(rid, owner, pending, candidate, sources, updates)
            raise asyncio.CancelledError()
        return publish(rid, owner, pending, candidate, sources, updates)

    monkeypatch.setattr(workflow.store, "publish_candidate_stage", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    rid = workflow.store.current()["id"]
    assert bool(workflow.store.get(rid, "provider_research")) == (when == "after")
    assert bool(workflow.store.get(rid, "authority/correction").get("completed")) == (when == "after")
    previous_reviews = agent.reviews
    resumed = engine(workflow.project, agent)
    with pytest.raises(asyncio.CancelledError):
        await resumed.start()
    assert agent.authors == 2
    assert resumed.store.get(rid, "authority/correction")["completed"]
    assert resumed.store.run(rid)["data"]["replans"] == 1
    if when == "after":
        assert agent.reviews == previous_reviews
    assert resumed.authority.author_scope(rid, "provider_research")["correction"] is None


@pytest.mark.parametrize("hard_hold", [False, True])
async def test_cached_legacy_research_reaudits_active_dispute_and_retains_controller_metadata(tmp_path, monkeypatch, local_research, hard_hold):
    from test_recovery_policy import ready

    from auto_agents_2.engine import Replan
    from auto_agents_2.models import Coverage, IntakeResult, Requirement, ReviewResult
    from auto_agents_2.util import digest
    from auto_agents_2.workspace import git, tree_hash

    agent = CorrectedEmptyAgent()
    project = tmp_path / "project"
    project.mkdir()
    workflow, rid, work, _, _ = ready(project, agent)
    capture = workflow.store.get(rid, "capture")
    specification = IntakeResult(summary="addition", document="Legacy accepted specification",
        requirements=[Requirement(id="R1", description="addition", acceptance=["sum"])],
        coverage=[Coverage(requirement_id="R1", status="changed", rationale="new requirement")])
    base = git(work, "rev-parse", "HEAD")
    workflow.store.checkpoints(rid, {"capture": {**capture, "hash": capture["artifact"]["hash"]},
        "clarify": specification.model_dump(), "recovery/active": None,
        "baseline": base, "target_base": base, "rounds/legacy-retained": {"round": 7}})
    workflow.store.invalidate(rid, ["plan"])
    workflow.store.update(rid, target_branch="main", project_source_hash=tree_hash(project))
    # Arrange genuinely historical JSON responses and their exact owned review
    # receipts. No workspace-files candidate or new publication journal is seeded.
    bad = await workflow._invoke("provider_research", {}, DocumentResult, work, rid, "legacy-research-author/1")
    with pytest.raises(Replan):
        await workflow._invoke("review", {"review_kind": "research", "research": bad.model_dump(),
            "retrieved_sources": []}, ReviewResult, work, rid, "legacy-research-review/1", fresh=True)
    good = await workflow._invoke("provider_research", {}, DocumentResult, work, rid, "legacy-research-author/2")
    report = work / "docs/aa2/provider_research.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(good.document)
    review = await workflow._invoke("review", {"review_kind": "research", "research": good.model_dump(),
        "retrieved_sources": []}, ReviewResult, work, rid, "legacy-research-review/2", fresh=True)
    doc = {**good.model_dump(), "verified_sources": [{"source": "retained-controller-metadata"}]}
    accepted = workflow.authority.acceptance(rid, "provider_research", doc, review)
    # The old marker existed, but the correction completion write was missing.
    workflow.store.checkpoints(rid, {"provider_research": doc,
        "authority/accepted/provider_research": accepted["authority/accepted/provider_research"]})
    saved = workflow.store.get(rid, "provider_research")
    assert "output_protocol" not in saved and saved["document"] == GOOD_METHOD
    assert workflow.store.get(rid, "candidate/provider_research") is None
    assert agent.authors == agent.reviews == 2
    assert workflow.authority.accepted(rid, "provider_research", saved)
    assert not workflow.store.get(rid, "authority/correction").get("completed")
    from auto_agents_2.research_acquisition import ResearchAcquisitionRecovery
    def no_reacquisition(*args):
        pytest.fail("Accepted cache must not prepare a new acquisition")
    monkeypatch.setattr(ResearchAcquisitionRecovery, "prepare", no_reacquisition)
    before = agent.reviews
    resumed = engine(workflow.project, agent)
    if hard_hold:
        from auto_agents_2.faults import StateConflict
        from auto_agents_2.research_acquisition import HARD
        held = {"operation": "fixture-recording", "error_type": "fixture-failure"}
        resumed.store.checkpoint(rid, HARD, held)
        with pytest.raises(StateConflict, match="remains unverified"):
            await resumed._execute(rid)
        assert resumed.store.get(rid, HARD) == held
        assert agent.reviews == before and agent.authors == 2
        return
    with pytest.raises(asyncio.CancelledError):
        await resumed.start()
    assert agent.reviews == before + 1 and agent.authors == 2
    assert resumed.store.get(rid, "provider_research") == saved
    assert resumed.store.get(rid, "rounds/legacy-retained") == {"round": 7}
    assert resumed.store.get(rid, "authority/correction")["completed"]["artifact_hash"] == digest(saved)
    assert resumed.authority.accepted(rid, "provider_research", saved)


async def test_new_source_free_report_has_independent_review_without_a_correction(tmp_path, monkeypatch):
    class OrdinaryAgent(ApprovingAgent):
        async def _respond(self, stage, context, schema, *args, **kwargs):
            if stage == "provider_research":
                return DocumentResult(summary="no external source", document="No external provider needed.")
            if context.get("review_kind") == "research":
                assert context["research"]["output_protocol"] == "workspace-files-v1"
                assert not context["controller_review_basis"]["correction"]
                return authority_review(context)
            if stage == "design":
                raise asyncio.CancelledError()
            return await super()._respond(stage, context, schema, *args, **kwargs)
    workflow, request = scenario(tmp_path, OrdinaryAgent())
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    rid = workflow.store.current()["id"]
    assert workflow.store.get(rid, "provider_research")["sources"] == []
    assert workflow.authority.accepted(rid, "provider_research", workflow.store.get(rid, "provider_research"))
    assert workflow.store.get(rid, "authority/correction") is None
