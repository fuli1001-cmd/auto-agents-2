"""Direct report files and original acquisition/independent-review gates."""
import asyncio
from pathlib import Path

import httpx
import pytest
from authority_review_fixtures import authority_review
from test_recovery_policy import ready
from test_research_document_ledger import GOOD, URL, capture, status_error

from auto_agents_2.action_authority import reentry_reason
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.engine import Replan
from auto_agents_2.errors import ResearchURLRejected
from auto_agents_2.faults import StateConflict, known_exception
from auto_agents_2.interaction import choice_spec
from auto_agents_2.models import DocumentMetadata, SourceEvidence
from auto_agents_2.research import ResearchService
from auto_agents_2.research_acquisition import ResearchAcquisitionRecovery, ResearchPrerequisiteAdmission
from auto_agents_2.research_contract import research_source_url_error
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


class Researcher:
    def __init__(self, *, urls=(URL,), interrupt=False):
        self.urls, self.interrupt = urls, interrupt
        self.calls = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access):
        self.calls.append((stage, work, access.mode))
        if stage == "provider_research":
            assert schema is DocumentMetadata and access.mode == "candidate_write"
            assert context["controller_research_output"]["version"] == 2
            path = work / "docs/aa2/provider_research.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Complete report\nAll current claims and versions are recorded here.\n")
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-research-fixture", "lease": access.lease})
            return DocumentMetadata(summary="Complete fixture report", sources=[
                SourceEvidence(url=url, claim="Fixture claim", version="fixture-v1") for url in self.urls])
        assert stage == "review" and context["review_kind"] == "research" and access.mode == "read_only"
        assert context["controller_research_output"]["version"] == 2
        assert "document" not in context["research"] and "files" not in context["research"]
        ref = context["research"]["document_refs"][0]
        assert digest((work / ref["path"]).read_bytes()) == ref["object"]["hash"]
        assert len(context["retrieved_sources"]) == len(self.urls)
        if self.interrupt:
            self.interrupt = False
            raise asyncio.CancelledError()
        return authority_review(context)


def setup(tmp_path, monkeypatch, **options):
    agent = Researcher(**options)
    workflow, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = workflow
    workflow.store.checkpoints(rid, {"plan": None, "recovery/active": None})
    captures = []
    async def fetch(service, url):
        captures.append(url)
        return capture(service.artifacts, url, "Complete offline primary-source fixture")
    async def no_network(*args, **kwargs):
        raise AssertionError("This controller fixture must not access a real network")
    monkeypatch.setattr(ResearchService, "capture", fetch)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_network)
    def no_apply(*args, **kwargs):
        raise AssertionError("New research must never apply a JSON report")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_apply)
    context = {"specification": workflow.store.get(rid, "clarify")}
    return workflow, rid, work, context, agent, captures


@pytest.mark.parametrize("urls", [(URL,), ()])
async def test_complete_report_is_independently_reviewed_even_without_sources(tmp_path, monkeypatch, urls):
    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch, urls=urls)
    result = await workflow._candidate_research(rid, work, context)
    assert result["output_protocol"] == "workspace-files-v1" and "document" not in result and "files" not in result
    assert [call[0] for call in agent.calls] == ["provider_research", "review"]
    assert len(captures) == len(urls)
    pending = workflow.store.get(rid, "candidate/provider_research")
    assert pending["document"]["sources"] == result["sources"] and pending["integrated"]
    assert git(work, "rev-parse", "HEAD") == pending["commit"]
    assert (work / "docs/aa2/provider_research.md").read_bytes() == (
        Path(pending["candidate"]["source"]) / "docs/aa2/provider_research.md").read_bytes()
    episode = ResearchAcquisitionRecovery(workflow).episode(rid)
    assert episode["completed"]["candidate_hash"] == digest(pending["document"])
    assert await workflow._candidate_research(rid, work, context) == result
    assert len(agent.calls) == 2 and len(captures) == len(urls)


async def test_research_review_restart_preserves_completed_capture_and_writer(tmp_path, monkeypatch):
    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch, interrupt=True)
    with pytest.raises(asyncio.CancelledError):
        await workflow._candidate_research(rid, work, context)
    original = workflow.store.get(rid, "candidate/provider_research")
    async def forbidden(*args, **kwargs):
        raise AssertionError("Completed research batch must not be recollected")
    monkeypatch.setattr(ResearchService, "verify", forbidden)
    await workflow._candidate_research(rid, work, context)
    retained = workflow.store.get(rid, "candidate/provider_research")
    assert retained["candidate"] == original["candidate"] and retained["retrieved"] == original["retrieved"]
    assert captures == [URL] and sum(stage == "provider_research" for stage, *_ in agent.calls) == 1


async def test_research_git_handoff_restart_keeps_episode_and_review(tmp_path, monkeypatch):
    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch)
    original = workflow.store.publish_candidate_stage
    def interrupt(*args, **kwargs):
        raise OSError("injected research publication interruption")
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", interrupt)
    with pytest.raises(OSError):
        await workflow._candidate_research(rid, work, context)
    pending = workflow.store.get(rid, "candidate/provider_research")
    head = git(work, "rev-parse", "HEAD")
    assert not ResearchAcquisitionRecovery(workflow).episode(rid).get("completed")
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", original)
    await workflow._candidate_research(rid, work, context)
    assert git(work, "rev-parse", "HEAD") == head
    assert workflow.store.get(rid, "candidate/provider_research")["candidate"] == pending["candidate"]
    assert captures == [URL] and len(agent.calls) == 2


async def test_failed_source_preserves_successful_sibling_and_unaccepted_report(tmp_path, monkeypatch):
    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch, urls=(URL, GOOD))
    async def fetch(service, url):
        captures.append(url)
        if url == URL:
            raise status_error(url, 404)
        return capture(service.artifacts, url)
    monkeypatch.setattr(ResearchService, "capture", fetch)
    with pytest.raises(Replan):
        await workflow._candidate_research(rid, work, context)
    pending = workflow.store.get(rid, "candidate/provider_research")
    assert Path(pending["candidate"]["source"], "docs/aa2/provider_research.md").is_file()
    data = workflow.authoring.candidates.record(CandidateRef.model_validate(pending["candidate"]))
    assert not data.get("acceptance") and data["holds"]
    assert workflow.store.get(rid, "provider_research") is None
    with pytest.raises(Replan):
        ResearchAcquisitionRecovery(workflow).prepare(rid)
    assert captures.count(URL) == captures.count(GOOD) == 1
    assert len(agent.calls) == 1


@pytest.mark.parametrize("state", ["new", "legacy_wait", "legacy_paused"])
async def test_local_requirement_source_revises_research_before_collection(tmp_path, monkeypatch, state):
    workflow, rid, work, context, agent, captures = setup(
        tmp_path, monkeypatch, urls=(URL, "docs/requirements/fixture.md"))
    store = workflow.store
    recovery = ResearchAcquisitionRecovery(workflow)
    stage = "provider_research"
    candidate_key = "candidate/" + stage
    specification = store.get(rid, "clarify")
    store.update(rid, stage=stage)
    question = None
    if state != "new":
        with monkeypatch.context() as old:
            old.setattr("auto_agents_2.engine.replan_invalid_source_urls", lambda document: None)
            with pytest.raises(ResearchURLRejected) as rejected:
                await workflow._candidate_research(rid, work, context)
        boundary = known_exception(rejected.value, stage)
        requirement = boundary.requirement.model_dump()
        fault = {"route": "human", "reason_code": boundary.reason_code, "phase": stage,
                 "human_requirement": requirement}
        store.record_fault(rid, fault)
        identity = digest([boundary.reason_code, stage, requirement])
        question = store.request(rid, f"prerequisite/{identity}/0", boundary.requirement.prompt(), identity,
                                 choice_spec(["Retry", "Pause"], ["retry", "pause"], yes_no=True))
        store.update(rid, status="WAITING_USER")
        with pytest.raises(ResearchPrerequisiteAdmission):
            recovery.prepare_wait(rid, network=True)
        original = store.get(rid, candidate_key)
        store.checkpoint(rid, candidate_key, {**original, "document": {**original["document"], "summary": "Changed"}})
        with pytest.raises(ResearchPrerequisiteAdmission):
            recovery.prepare_wait(rid)
        store.checkpoint(rid, candidate_key, original)
        if state == "legacy_paused":
            store.answer(question["id"], "n", identity)
            store.supersede_questions(rid, question["key"], include_answered=True)
            store.update(rid, status="PAUSED")
            question = store.question(question["id"])

    store.update(rid, status="RUNNING")
    with pytest.raises(Replan, match=r"sources\[1\]\.url") as revision:
        await workflow._candidate_research(rid, work, context)
    assert revision.value.stage == stage
    assert "docs/requirements/fixture.md" not in revision.value.reason
    assert not captures
    original = store.get(rid, candidate_key)
    document = original["document"]
    moved = research_source_url_error({**document, "sources": document["sources"][::-1]})
    assert "sources[0].url" in moved and reentry_reason(moved) == reentry_reason(revision.value.reason)
    episode = recovery.episode(rid)
    if state != "new":
        assert episode["attempts"] == [] and episode["documents"] == {}
    else:
        assert episode is None

    workflow._controller_replan(rid, revision.value)
    await workflow._resume_replan(rid)
    assert store.get(rid, "recovery/gate-history/0")["checkpoints"][candidate_key] == original
    assert store.get(rid, "clarify") == specification
    if question:
        assert store.get(rid, "recovery/faults/" + digest(fault)) == fault
        assert store.question(question["id"]) == {**question, "superseded": 1}

    agent.urls = (URL,)
    result = await workflow._candidate_research(rid, work, {**context, "feedback": store.get(rid, "replan_feedback")})
    assert [row["url"] for row in result["verified_sources"]] == captures == [URL]
    assert [stage for stage, *_ in agent.calls] == ["provider_research", "provider_research", "review"]


async def test_changed_answers_cannot_publish_research_or_complete_acquisition(tmp_path, monkeypatch):
    workflow, rid, work, context, _, _ = setup(tmp_path, monkeypatch)
    original = workflow.store.publish_candidate_stage
    def concurrent(*args, **kwargs):
        q = workflow.store.request(rid, "provider_research/0", "Fixture product choice", "fixture-binding")
        workflow.store.answer(q["id"], "New actual requirement")
        return original(*args, **kwargs)
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", concurrent)
    with pytest.raises(StateConflict, match="submitted answers"):
        await workflow._candidate_research(rid, work, context)
    assert workflow.store.get(rid, "provider_research") is None
    assert not ResearchAcquisitionRecovery(workflow).episode(rid).get("completed")


def citation_responses(workflow, invoke, material_gap=False):
    from auto_agents_2.models import ReviewResult

    calls = []
    async def respond(stage, ctx, schema, workspace, run, operation, fresh=False, *, access):
        value = await invoke(stage, ctx, schema, workspace, run, operation, fresh, access=access)
        calls.append(operation)
        if stage == "provider_research":
            report = workspace / "docs/aa2/provider_research.md"
            if "citation_correction" in ctx:
                assert "Updated December 8" in ctx["citation_correction"]["previous_report"]
                assert ctx["retrieved_sources"][0]["retrieval"]["captured_at"] > 0
                report.write_text("Complete report. The article has no verified update date. Fixture claim.")
                value.sources[0].version = "API v1"
            else:
                report.write_text("Complete report. Updated December 8. Fixture claim.")
                value.sources[0].version = "Updated December 8"
            return value
        if operation != "research-review":
            assert any(c["id"].startswith("stage:citation-correction:") for c in ctx["controller_review_basis"]["criteria"])
            return value
        basis = ctx["controller_review_basis"]
        marker, doc = next(iter(basis["citation_documents"].items()))
        quote = workflow.artifacts.read(doc["text"]).strip()
        review = value.model_dump()
        review.update(approved=False, summary="Only the date attribution is wrong",
                      findings=[dict(severity="major", description="Misattributed site date",
                          resolution="Remove the unsupported update date", location="report and version field",
                          evidence=quote)])
        row = next(r for r in review["authority"]["coverage"] if r["criterion_id"] == "stage:research")
        row["status"] = "unverified"
        review["authority"]["findings"] = [dict(finding_index=0, criterion_id="stage:research",
            kind="source_dispute", owner="provider_research", source_quote=quote, observation_refs=[marker],
            method_source="candidate", method_quote="Updated December 8",
            rationale="The captured text supports Fixture claim without an article date.")]
        if material_gap:
            target = next(r for r in basis["criteria"] if r["id"].startswith("requirement:"))
            coverage = next(r for r in review["authority"]["coverage"] if r["criterion_id"] == target["id"])
            coverage["status"] = "unverified"
            review["findings"].append(dict(severity="major", location="capabilities",
                description="Required feature depends on the newer version", evidence="No corresponding body",
                resolution="Collect the specified revision or keep this feature unverified"))
            review["authority"]["findings"].append(dict(finding_index=1, criterion_id=target["id"],
                kind="evidence_gap", owner="provider_research", source_quote=target["statement"],
                observation_refs=["retrieved_sources"], rationale="Version changes the supported feature"))
        return ReviewResult.model_validate(review)

    return respond, calls


@pytest.mark.parametrize("material_gap", [False, True])
async def test_date_only_rejection_revises_report_in_stage_and_rechecks(tmp_path, monkeypatch, material_gap):
    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch)
    respond, calls = citation_responses(workflow, agent.invoke, material_gap)
    monkeypatch.setattr(agent, "invoke", respond)
    if material_gap:
        with pytest.raises(Replan) as rejected:
            await workflow._candidate_research(rid, work, context)
        assert rejected.value.stage == "provider_research" and len(calls) == 2
        pending = workflow.store.get(rid, "candidate/provider_research")
        assert not pending.get("citation_predecessor") and not pending.get("integrated")
        return
    accepted = await workflow._candidate_research(rid, work, context)
    assert accepted["sources"][0]["version"] == "API v1"
    assert [op for op in calls if op.startswith("provider_research/workspace/")] == [
        "provider_research/workspace/1", "provider_research/workspace/2"]
    assert len(calls) == 4 and calls[-1].startswith("research-review/candidate/")
    assert captures == [URL]
    assert workflow.store.get(rid, "replanning/pending") is None
    assert "Updated December 8" not in (work / "docs/aa2/provider_research.md").read_text()
    assert await workflow._candidate_research(rid, work, context) == accepted
    assert len(calls) == 4


@pytest.mark.parametrize("problem", ["wrong_quote", "wrong_document", "explicit_requirement", "mixed_evidence",
                                      "unclassified_version"])
def test_incidental_date_requires_scoped_readable_evidence(problem):
    from types import SimpleNamespace

    from auto_agents_2.research_dates import validate_citations
    from auto_agents_2.review_authority import FindingAuthority

    marker = "citation-date:one"
    doc = {"text": {"hash": "fixture"}, "claimed_versions": ["December 8"]}
    basis = {"citation_documents": {marker: doc}}
    f = FindingAuthority(finding_index=0, criterion_id="stage:research", kind="source_dispute",
        owner="provider_research", source_quote="title updated December 5", observation_refs=[marker],
        method_source="candidate", method_quote="December 8", rationale="The same snapshot supports the capability.")
    def fail(code):
        raise ValueError(code)
    artifacts = SimpleNamespace(read=lambda ref: "Article title updated December 5. Site index updated December 8.")
    result = SimpleNamespace(findings=[f])
    validate_citations(result, basis, artifacts, fail)
    if problem == "wrong_quote":
        f.source_quote = "title updated December 8"
    elif problem == "wrong_document":
        f.observation_refs = ["citation-date:missing"]
    elif problem == "explicit_requirement":
        f.criterion_id = "requirement:required-version"
    elif problem == "mixed_evidence":
        f.observation_refs.append("citation-version:one")
    else:
        f.observation_refs = ["candidate"]
    with pytest.raises(ValueError, match="research_"):
        validate_citations(result, basis, artifacts, fail)


async def test_capture_appendix_resumes_after_seal_without_refetch(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from auto_agents_2 import research_report

    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch)
    persist = workflow.store.checkpoints
    def interrupt(run, updates, **kwargs):
        if (updates.get("candidate/provider_research") or {}).get("capture_appendix"):
            raise RuntimeError("interrupt after deriving the appendix")
        return persist(run, updates, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(workflow.store, "checkpoints", interrupt)
        with pytest.raises(RuntimeError, match="interrupt after deriving"):
            await workflow._candidate_research(rid, work, context)

    accepted = await workflow._candidate_research(rid, work, context)
    source, = accepted["verified_sources"]
    captured_at = datetime.fromtimestamp(source["retrieval"]["captured_at"], timezone.utc).isoformat(timespec="seconds")
    text = (work / research_report.PATH).read_text()
    assert text.count(research_report.START) == text.count(research_report.END) == 1
    assert captured_at in text and source["retrieval"]["artifact"]["hash"] in text
    assert captures == [URL]
    assert [stage for stage, *_ in agent.calls] == ["provider_research", "review"]


async def test_research_repair_uses_archived_report_sources_and_checks_preservation(tmp_path, monkeypatch):
    from auto_agents_2.context_plan import ContextPlanner
    from auto_agents_2.research_rereview import _capture_evidence

    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch)
    invoke = agent.invoke
    calls = []
    first = None

    async def respond(stage, ctx, schema, workspace, run, op, fresh=False, *, access):
        value = await invoke(stage, ctx, schema, workspace, run, op, fresh, access=access)
        calls.append(op)
        if stage == "provider_research":
            if first is not None:
                old = ctx["research_revision"]
                assert old["report"] == first["document"]["document_refs"][0]
                assert old["feedback"] and ctx["retrieved_sources"] == first["retrieved"]
                presentation = ContextPlanner(workflow.artifacts).prepare(stage, ctx, workspace, op, run_id=rid).payload
                assert presentation["research_revision"]["report"]["required_read"]
                assert "full_text" in presentation["retrieved_sources"][0]
                assert "raw_response" not in presentation["retrieved_sources"][0]
                (workspace / "docs/aa2/provider_research.md").write_text("Retained existing rules. Added upload format limit.\n")
            return value
        basis = ctx["controller_review_basis"]
        criteria = {c["id"]: c for c in basis["criteria"]}
        assert {key for key in criteria if key.startswith("stage:research-operation-")} == {
            "stage:research-operation-input", "stage:research-operation-limits",
            "stage:research-operation-rejections", "stage:research-operation-results"}
        criterion = criteria["stage:research-operation-limits"]
        if first is not None:
            assert "stage:research-revision-retention" in criteria
            assert "research_revision" in basis["observations"]
            return value
        review = authority_review(ctx, approved=False, summary="The upload limits are incomplete")
        review.authority["findings"][0].update(criterion_id=criterion["id"], source_quote=criterion["statement"],
                                             observation_refs=["retrieved_sources"])
        for row in review.authority["coverage"]:
            row["status"] = ("violated" if row["criterion_id"] == criterion["id"] else
                             "later_stage" if criteria[row["criterion_id"]].get("later") else "satisfied")
        return review

    monkeypatch.setattr(agent, "invoke", respond)
    with pytest.raises(Replan) as failed:
        await workflow._candidate_research(rid, work, context)
    first = workflow.store.get(rid, "candidate/provider_research")
    assert _capture_evidence(workflow, rid, first, lambda name: workflow.store.get(rid, name), {})
    workflow._controller_replan(rid, failed.value)
    await workflow._resume_replan(rid)
    accepted = await workflow._candidate_research(rid, work, context)
    assert accepted["verified_sources"]
    assert "Added upload format limit" in (work / "docs/aa2/provider_research.md").read_text()
    assert len(calls) == 4 and len(captures) == 1


@pytest.mark.parametrize(("problem", "evidence"), [
    ("missing_scope", "document"), ("missing_source", "document"), ("missing_source", "external")])
async def test_operation_checklist_is_checked_before_review_and_reused_on_repair(tmp_path, monkeypatch, problem, evidence):
    from auto_agents_2.context_plan import ContextPlanner
    from auto_agents_2.research_gate import KEY, notes
    from auto_agents_2.research_operations import (
        DIAGNOSTIC,
        DIMENSIONS,
        REVIEW,
        SCOPE,
        ResearchOperationsMetadata,
    )
    from auto_agents_2.review_authority import InvalidAuthorityReview, validate_review

    workflow, rid, work, context, agent, captures = setup(tmp_path, monkeypatch)
    spec = context["specification"]
    requirement = spec["requirements"][0]
    spec["acceptance_schedule"] = [dict(requirement_id=requirement["id"], acceptance_index=0,
        key="media-upload", behavior="Document what the upload accepts and returns", source_ref="input",
        quote=requirement["acceptance"][0], owner="provider_research", due="provider_research", evidence=evidence)]
    workflow.store.checkpoint(rid, "clarify", spec)
    invoke = agent.invoke

    async def respond(stage, ctx, schema, workspace, run, op, fresh=False, *, access):
        if stage == "provider_research":
            assert issubclass(schema, ResearchOperationsMetadata)
            original = await invoke(stage, ctx, DocumentMetadata, workspace, run, op, fresh, access=access)
            clause, = ctx[SCOPE]
            row = {"id": "media-upload", "name": "Media upload", "clause_ids": [clause],
                   **{key: {"status": "documented", "detail": f"Documented upload {key}",
                            "citations": [{"source": 1, "section": "Upload reference"}]} for key in DIMENSIONS}}
            if op.endswith("/1"):
                row["input"]["citations"][0]["source"] = 2
                return schema(**original.model_dump(), research_operations={
                    "operations": [] if problem == "missing_scope" else [row], "non_operation_clauses": []})
            repair = ctx["research_revision"]
            reason = "without checklist coverage" if problem == "missing_scope" else "unknown source"
            assert reason in repair["feedback"][0]["description"]
            assert bool(repair["checklist"]["operations"]) == (problem == "missing_source")
            assert len(ctx["retrieved_sources"]) == 1
            account = dict(basis_hash=ctx["workspace_authoring"]["repair_basis"], trigger="Missing checklist coverage",
                cause_and_evidence="The original checklist did not include upload", affected_scope="Media upload",
                change="Added all four dimensions", original_case="Send media bytes", related_case="Supply a media URL",
                counterexample="Unsupported file size", expected_observation="Cited upload rules cover each case")
            return schema(**original.model_dump(), repair_account=account,
                          research_operations={"operations": [row], "non_operation_clauses": []})
        rendered = ContextPlanner(workflow.artifacts).prepare(stage, ctx, workspace, op, run_id=rid).payload
        checklist = rendered[REVIEW]
        row, = checklist["operations"]
        assert row["id"] == "media-upload" and set(DIMENSIONS) <= set(row)
        assert set(row["clause_ids"]) == set(checklist["scope"])
        basis = ctx["controller_review_basis"]
        assert basis["observations"][REVIEW] == digest(ctx[REVIEW])
        assert {c["id"] for c in basis["criteria"] if c["id"].startswith("stage:research-operation")} == {
            "stage:research-operations-scope", "stage:research-operation-media-upload"}
        assert basis[KEY]["blocking_clauses"] == row["clause_ids"]
        await invoke(stage, ctx, schema, workspace, run, op, fresh, access=access)

        required = authority_review(ctx, approved=False, summary="The required upload route has no supporting evidence")
        assert validate_review(required, basis)
        wrong_scope = required.model_dump()
        operation = "stage:research-operation-media-upload"
        statement = next(c["statement"] for c in basis["criteria"] if c["id"] == operation)
        wrong_scope["authority"]["findings"][0].update(criterion_id=operation, source_quote=statement)
        for value in wrong_scope["authority"]["coverage"]:
            if value["criterion_id"] == operation:
                value["status"] = "violated"
            elif value["criterion_id"] in row["clause_ids"]:
                value["status"] = "satisfied"
        with pytest.raises(InvalidAuthorityReview, match="cite_specific_due_acceptance_clause"):
            validate_review(wrong_scope, basis)

        advisory = {"severity": "minor", "location": "Upload reference", "description": "Optional response label",
                    "evidence": "The usable route has documented output with an optional label.",
                    "resolution": "Consider displaying the optional label during design."}
        approved = authority_review(ctx, findings=[advisory])
        approved.authority["findings"][0].update(criterion_id=operation, owner="design", source_quote=statement)
        if evidence == "external":
            decision, = (c for c in basis["criteria"] if c["id"] in row["clause_ids"])
            assert len(decision["witnesses"]) == 1
            version, = (ref for ref in basis["observations"] if ref.startswith("citation-version:"))
            approved.authority["findings"][0].update(observation_refs=[version])
        return approved

    monkeypatch.setattr(agent, "invoke", respond)
    with pytest.raises(Replan) as failed:
        await workflow._candidate_research(rid, work, context)
    assert failed.value.diagnostic == DIAGNOSTIC
    assert [stage for stage, *_ in agent.calls] == ["provider_research"]
    workflow._controller_replan(rid, failed.value)
    await workflow._resume_replan(rid)
    research = await workflow._candidate_research(rid, work, context)
    assert [stage for stage, *_ in agent.calls] == ["provider_research", "provider_research", "review"]
    assert captures == [URL]
    assert research["research_operations"]["operations"][0]["id"] == "media-upload"
    assert "未见明确日期" in (work / "docs/aa2/provider_research.md").read_text()
    followup, = notes(workflow, rid, research)
    assert followup["owner"] == "design" and followup["description"] == "Optional response label"
    if evidence == "external":
        assert followup["source_refs"][0].startswith("citation-version:")
