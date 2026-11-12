"""Architecture document entry uses files, sealed review and Git handoff."""
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_recovery_policy import ready

from auto_agents_2.design_documents import DesignDocuments
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentMetadata
from auto_agents_2.workspace import git


class Architect:
    def __init__(self):
        self.calls = []

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access):
        self.calls.append((stage, work, access.mode))
        if stage == "design":
            assert schema is DocumentMetadata and access.mode == "candidate_write"
            (work / "docs/aa2/design").mkdir(parents=True)
            (work / "docs/aa2/design.md").write_text("# Architecture\nSee design/storage.md.\n")
            (work / "docs/aa2/design/storage.md").write_text("# Storage\nDurable evidence precedes acceptance.\n")
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-architecture-fixture", "lease": access.lease})
            return DocumentMetadata(summary="Architecture in two actual documents")
        assert stage == "review" and access.mode == "read_only" and fresh
        assert (work / "docs/aa2/design/storage.md").is_file()
        assert set(context["design_documents"]) == {"docs/aa2/design.md", "docs/aa2/design/storage.md"}
        assert "document" not in context["design"] and "files" not in context["design"]
        return authority_review(context)


async def test_architecture_review_and_git_handoff_without_body_transport(tmp_path, monkeypatch):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    def forbidden(*args, **kwargs):
        raise AssertionError("new architecture cannot use legacy apply")
    monkeypatch.setattr("auto_agents_2.design_documents.apply_prepared", forbidden)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    data = await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")})
    assert data["output_protocol"] == "workspace-files-v1"
    assert {d["path"] for d in data["document_refs"]} == {"docs/aa2/design.md", "docs/aa2/design/storage.md"}
    assert "document" not in data and "files" not in data
    pending = engine.store.get(rid, "candidate/design")
    assert pending["integrated"]
    assert git(work, "merge-base", "--is-ancestor", pending["commit"], "HEAD") == ""
    assert (work / "docs/aa2/design.md").read_bytes() == (Path(pending["candidate"]["source"]) / "docs/aa2/design.md").read_bytes()
    assert DesignDocuments(engine).context(rid, work)["status"] == "approved"
    assert await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")}) == data
    assert len(agent.calls) == 2


@pytest.mark.parametrize("boundary", ["acceptance", "commit_intent", "handoff", "publication_before", "publication_after"])
async def test_design_restart_reconciles_exact_acceptance_git_and_publication(tmp_path, monkeypatch, boundary):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    context = {"specification": engine.store.get(rid, "clarify")}
    candidates = engine.authoring.candidates
    if boundary in {"acceptance", "commit_intent"}:
        original = candidates._save
        def interrupt(ref, data):
            original(ref, data)
            if (boundary == "acceptance" and data["status"] == "ACCEPTED"
                    or boundary == "commit_intent" and data.get("commit_intent")):
                raise OSError("injected design persistence interruption")
        target, name = candidates, "_save"
    elif boundary == "handoff":
        original = engine.workspaces.handoff_candidate
        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected design persistence interruption")
        target, name = engine.workspaces, "handoff_candidate"
    else:
        original = engine.store.publish_candidate_stage
        def interrupt(*args, **kwargs):
            if boundary == "publication_after":
                original(*args, **kwargs)
            raise OSError("injected design persistence interruption")
        target, name = engine.store, "publish_candidate_stage"
    monkeypatch.setattr(target, name, interrupt)
    with pytest.raises(OSError, match="design persistence"):
        await engine._candidate_design(rid, work, context)
    before = engine.store.get(rid, "candidate/design")
    monkeypatch.setattr(target, name, original)
    result = await engine._candidate_design(rid, work, context)
    after = engine.store.get(rid, "candidate/design")
    assert after["candidate"] == before["candidate"] and after["review"] == before["review"]
    assert engine.store.get(rid, "design") == result
    assert git(work, "rev-parse", "HEAD") == after["commit"]
    assert len(agent.calls) == 2


@pytest.mark.parametrize("change", ["specification", "answers", "research"])
async def test_design_stale_upstream_cannot_reuse_candidate_or_review(tmp_path, monkeypatch, change):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    original = engine.workspaces.accept_candidate
    def interrupt(*args, **kwargs):
        raise OSError("stop after acceptance")
    monkeypatch.setattr(engine.workspaces, "accept_candidate", interrupt)
    with pytest.raises(OSError):
        await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")})
    pending = engine.store.get(rid, "candidate/design")
    if change == "answers":
        question = engine.store.request(rid, "design/0", "Fixture product choice", "fixture-question")
        engine.store.answer(question["id"], "New user requirement")
    else:
        key = "clarify" if change == "specification" else "provider_research"
        engine.store.checkpoint(rid, key, {**(engine.store.get(rid, key) or {}), "summary": "changed upstream"})
    monkeypatch.setattr(engine.workspaces, "accept_candidate", original)
    with pytest.raises(StateConflict, match="upstream"):
        await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")})
    assert engine.store.get(rid, "candidate/design") == pending
    assert not engine.store.get(rid, "design") and len(agent.calls) == 2


async def test_design_git_third_postimage_is_preserved(tmp_path, monkeypatch):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    original = engine.store.publish_candidate_stage
    def interrupt(*args, **kwargs):
        raise OSError("stop after handoff")
    monkeypatch.setattr(engine.store, "publish_candidate_stage", interrupt)
    context = {"specification": engine.store.get(rid, "clarify")}
    with pytest.raises(OSError):
        await engine._candidate_design(rid, work, context)
    (work / "user.txt").write_text("preserve third postimage\n")
    git(work, "add", "user.txt")
    git(work, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "user change")
    head = git(work, "rev-parse", "HEAD")
    monkeypatch.setattr(engine.store, "publish_candidate_stage", original)
    with pytest.raises(StateConflict, match="third user postimage"):
        await engine._candidate_design(rid, work, context)
    assert git(work, "rev-parse", "HEAD") == head
    assert (work / "user.txt").read_text() == "preserve third postimage\n"
    assert not engine.store.get(rid, "design")


async def test_design_publication_cas_checks_answer_arriving_after_git(tmp_path, monkeypatch):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    original = engine.store.publish_candidate_stage
    def concurrent_answer(*args, **kwargs):
        question = engine.store.request(rid, "design/0", "Fixture product choice", "fixture-question")
        engine.store.answer(question["id"], "New requirement at publication boundary")
        return original(*args, **kwargs)
    monkeypatch.setattr(engine.store, "publish_candidate_stage", concurrent_answer)
    with pytest.raises(StateConflict, match="submitted answers"):
        await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")})
    assert not engine.store.get(rid, "design")
    assert engine.store.get(rid, "candidate/design")["review"]["approved"]


async def test_stage_handoff_preserves_ignored_user_file(tmp_path, monkeypatch):
    agent = Architect()
    engine, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = engine
    (work / ".gitignore").write_text("docs/aa2/design.md\n")
    engine.workspaces.checkpoint(work, f"refs/aa2/{rid}/ignored-fixture", "fixture ignore rule")
    original = engine.workspaces.handoff_candidate
    def user_file(candidates, ref, target):
        path = target / "docs/aa2/design.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ignored user content\n")
        return original(candidates, ref, target)
    monkeypatch.setattr(engine.workspaces, "handoff_candidate", user_file)
    with pytest.raises(StateConflict, match="unowned path"):
        await engine._candidate_design(rid, work, {"specification": engine.store.get(rid, "clarify")})
    assert (work / "docs/aa2/design.md").read_text() == "ignored user content\n"
    assert not engine.store.get(rid, "design")
