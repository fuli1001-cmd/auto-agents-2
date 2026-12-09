"""Clarification source, coverage, answer authority and publication are distinct gates."""
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from test_recovery_policy import ready
from test_workflow import engine as make_engine

from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import Command, Coverage, ScopedIntakeMetadata, Requirement
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


class Clarifier:
    def __init__(self, *, satisfied=False):
        self.calls = []
        self.satisfied = satisfied
        self.after_review = None

    async def invoke(self, stage, context, schema, work, rid, operation, fresh=False, *, access):
        self.calls.append((stage, access.mode, work))
        if stage == "clarify":
            assert schema is ScopedIntakeMetadata and access.mode == "candidate_write"
            path = work / context["workspace_authoring"]["allowed_paths"][0]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# Actual requirement\nKeep the required behavior.\n")
            writer = self.engine.authoring.candidates.record(access.candidate)["writer"]
            self.engine.store.checkpoint(rid, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"],
                "supervisor": "controlled-intake-fixture", "lease": access.lease})
            return schema(summary="required behavior", acceptance_schedule=[{
                    "key": "value", "requirement_id": "R1", "acceptance_index": 0, "behavior": "value is seven",
                    "source_ref": "specification", "quote": "Keep the required behavior.", "owner": "develop",
                    "due": "verify", "evidence": "execution"}],
                requirements=[Requirement(id="R1", description="required behavior", acceptance=["value is seven"])],
                coverage=[Coverage(requirement_id="R1", status="satisfied" if self.satisfied else "changed",
                    evidence_paths=["app.py"] if self.satisfied else [], rationale="fixture source inspected")],
                verification=[Command(argv=[sys.executable, "-m", "pytest", "-q", "tests"], expected_tests=1)] if self.satisfied else [])
        assert stage == "coverage_review" and access.mode == "read_only" and fresh
        document = context["assessment"]["document_refs"][0]
        assert "document" not in context["assessment"]
        body = (work / document["path"]).read_text()
        assert "value is seven" in body and "aa2:acceptance:start" in body
        result = authority_review(context)
        if self.after_review:
            self.after_review(work)
        return result


def setup(tmp_path, *, satisfied=False):
    agent = Clarifier(satisfied=satisfied)
    workflow, rid, work, _, _ = ready(tmp_path, agent)
    agent.engine = workflow
    workflow.store.checkpoints(rid, {"clarify": None, "plan": None, "recovery/active": None})
    (work / "app.py").write_text("value = 7\n")
    (work / "tests").mkdir()
    (work / "tests/test_app.py").write_text("from app import value\ndef test_value(): assert value == 7\n")
    workflow.workspaces.checkpoint(work, f"refs/aa2/{rid}/intake-fixture", "fixture source")
    workflow.verifier.sandbox = SandboxRunner(workflow.store.root)
    capture = workflow.store.get(rid, "capture")
    context = {"raw_requirements": workflow.artifacts.read(capture["artifact"]), "submitted_answers": [],
               "project": workflow.contexts.build(work)}
    return workflow, rid, work, context, agent


def answer(workflow, rid):
    question = workflow.store.request(rid, "clarify/0/0", "Fixture product choice", "fixture-intake-question")
    workflow.store.answer(question["id"], "New actual requirement answer")


def publish(workflow, rid, metadata, review):
    updates = {"clarify": metadata.model_dump(), **workflow.authority.acceptance(rid, "clarify", metadata.model_dump(), review)}
    workflow._publish_intake(rid, metadata, review, updates)


async def test_intake_actual_document_annotations_and_private_acceptance(tmp_path, monkeypatch):
    workflow, rid, work, context, agent = setup(tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("New intake must not apply file JSON")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    before = git(work, "rev-parse", "HEAD")
    metadata = await workflow._candidate_intake(rid, work, context)
    review = await workflow._candidate_intake_review(rid, metadata, context, 0)
    publish(workflow, rid, metadata, review)
    pending = workflow.store.get(rid, "candidate/clarify")
    ref = CandidateRef.model_validate(pending["candidate"])
    data = workflow.authoring.candidates.record(ref)
    assert data["author_seal"] != ref.seal and len(data["derivations"]) == 1
    assert data["status"] == "COMMITTED" and git(work, "rev-parse", "HEAD") == before
    assert "document" not in metadata.model_dump()
    assert len(agent.calls) == 2 and {call[2] for call in agent.calls} == {Path(ref.source)}
    workflow._handoff_intake(rid, work, metadata)
    assert git(work, "rev-parse", "HEAD") == pending["commit"]


async def test_existing_coverage_checks_the_same_private_intake_source(tmp_path):
    workflow, rid, work, context, agent = setup(tmp_path, satisfied=True)
    before = git(work, "rev-parse", "HEAD")
    metadata = await workflow._candidate_intake(rid, work, context)
    review = await workflow._candidate_intake_review(rid, metadata, context, 0)
    publish(workflow, rid, metadata, review)
    checks = workflow._intake_checks(rid, metadata.verification)
    pending = workflow.store.get(rid, "candidate/clarify")
    assert checks[0].exit_code == 0 and len(checks[0].passed_test_ids) == 1
    assert pending["coverage_execution"]["binding"]["candidate"]["source"] == str(agent.calls[0][2])
    assert git(work, "rev-parse", "HEAD") == before  # NO_CHANGES need not integrate the private specification.


@pytest.mark.parametrize("change", ["answer", "candidate", "baseline"])
async def test_concurrent_review_changes_cannot_accept_intake(tmp_path, change):
    workflow, rid, work, context, agent = setup(tmp_path)
    metadata = await workflow._candidate_intake(rid, work, context)
    def mutate(candidate):
        if change == "answer":
            answer(workflow, rid)
        elif change == "candidate":
            (candidate / metadata.document_refs[0]["path"]).write_text("third user document\n")
        else:
            (work / "app.py").write_text("third user baseline\n")
    agent.after_review = mutate
    error = StateConflict if change == "answer" else (StateConflict, PolicyViolation)
    with pytest.raises(error):
        await workflow._candidate_intake_review(rid, metadata, context, 0)
    assert workflow.store.get(rid, "clarify") is None
    assert workflow.store.get(rid, "authority/accepted/clarify") is None
    pending = workflow.store.get(rid, "candidate/clarify")
    data = workflow.authoring.candidates.record(CandidateRef.model_validate(pending["candidate"]))
    assert not data.get("acceptance")
    if change == "answer":
        assert len(agent.calls) == 2  # Input drift is not a schema-format retry.
        assert workflow.store.submitted_answers(rid)
    if change == "candidate":
        assert (Path(pending["candidate"]["source"]) / metadata.document_refs[0]["path"]).read_text() == "third user document\n"
    elif change == "baseline":
        assert (work / "app.py").read_text() == "third user baseline\n"


@pytest.mark.parametrize("change", ["answer", "source"])
async def test_intake_publication_cas_rejects_late_changes(tmp_path, monkeypatch, change):
    workflow, rid, work, context, _ = setup(tmp_path)
    metadata = await workflow._candidate_intake(rid, work, context)
    review = await workflow._candidate_intake_review(rid, metadata, context, 0)
    original = workflow.store.publish_candidate_stage
    def concurrent(*args, **kwargs):
        if change == "answer":
            answer(workflow, rid)
        else:
            pending = workflow.store.get(rid, "candidate/clarify")
            (Path(pending["candidate"]["source"]) / metadata.document_refs[0]["path"]).write_text("third source postimage\n")
        return original(*args, **kwargs)
    monkeypatch.setattr(workflow.store, "publish_candidate_stage", concurrent)
    with pytest.raises(StateConflict):
        publish(workflow, rid, metadata, review)
    assert workflow.store.get(rid, "clarify") is None
    assert workflow.store.get(rid, "authority/accepted/clarify") is None
    assert workflow.store.get(rid, "candidate/clarify")["commit"]


async def test_answer_after_formal_coverage_blocks_acceptance(tmp_path, monkeypatch):
    workflow, rid, work, context, _ = setup(tmp_path, satisfied=True)
    original = workflow._run_checks
    async def concurrent(*args, **kwargs):
        checks = await original(*args, **kwargs)
        answer(workflow, rid)
        return checks
    monkeypatch.setattr(workflow, "_run_checks", concurrent)
    metadata = await workflow._candidate_intake(rid, work, context)
    with pytest.raises(StateConflict, match="submitted answers"):
        await workflow._candidate_intake_review(rid, metadata, context, 0)
    pending = workflow.store.get(rid, "candidate/clarify")
    assert pending["coverage_execution"]["checks"][0]["exit_code"] == 0
    assert not pending.get("commit") and workflow.store.get(rid, "clarify") is None


async def test_restart_after_intake_acceptance_before_publication_reuses_calls(tmp_path):
    workflow, rid, work, context, agent = setup(tmp_path)
    metadata = await workflow._candidate_intake(rid, work, context)
    review = await workflow._candidate_intake_review(rid, metadata, context, 0)
    original = workflow.store.get(rid, "candidate/clarify")
    assert workflow.store.get(rid, "clarify") is None
    resumed = make_engine(tmp_path, agent)
    agent.engine = resumed
    retained = await resumed._candidate_intake(rid, work, context)
    retained_review = await resumed._candidate_intake_review(rid, retained, context, 0)
    publish(resumed, rid, retained, retained_review)
    assert retained.model_dump() == metadata.model_dump()
    assert retained_review.model_dump() == review.model_dump()
    assert len(agent.calls) == 2
    assert resumed.store.get(rid, "candidate/clarify")["commit"] == original["commit"]
