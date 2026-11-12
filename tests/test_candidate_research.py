"""Direct report files and original acquisition/independent-review gates."""
import asyncio
from pathlib import Path

import httpx
import pytest
from authority_review_fixtures import authority_review
from test_recovery_policy import ready
from test_research_document_ledger import GOOD, URL, capture, status_error

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.engine import Replan
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata, SourceEvidence
from auto_agents_2.research import ResearchService
from auto_agents_2.research_acquisition import ResearchAcquisitionRecovery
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
