"""Architecture document entry uses files, sealed review and Git handoff."""
from pathlib import Path

from authority_review_fixtures import authority_review
from test_recovery_policy import ready

from auto_agents_2.design_documents import DesignDocuments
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
