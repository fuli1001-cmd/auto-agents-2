"""Final documentation is authored, derived and verified on the same source."""
import asyncio
import sys
from pathlib import Path

import pytest
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.environment import Environment
from auto_agents_2.faults import HumanIntervention, InternalWorkflowError
from auto_agents_2.models import DocumentMetadata
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


@pytest.mark.parametrize("fault", [None, "after_environment", "after_acceptance", "after_git", "answer", "source",
                                   "publication_source", "after_export", "environment_unknown", "new_generation",
                                   "publication_budget"])
async def test_production_final_candidate_uses_no_json_application_and_same_source(tmp_path, monkeypatch, fault):
    calls = []
    class Agent(CodingAgent):
        async def invoke(self, stage, context, schema, workspace, run_id, operation, fresh=False, *, access=None):
            if stage == "readme":
                assert schema is DocumentMetadata and access.mode == "candidate_write"
                calls.append((stage, str(workspace), access.candidate.id))
            if stage == "verify" and operation == "final-review":
                assert access.mode == "read_only" and access.purpose == "final_review"
                assert calls[-1][1:] == (str(workspace), access.candidate.id)
                assert "<!-- aa2:begin -->" in (workspace / "AGENTS.md").read_text()
                assert "<!-- aa2:runtime:begin -->" in (workspace / "README.md").read_text()
                calls.append((stage, str(workspace), access.candidate.id))
            response = await super().invoke(stage, context, schema, workspace, run_id, operation, fresh, access=access)
            if stage == "verify" and operation == "final-review":
                if fault == "answer":
                    question = workflow.store.request(run_id, "clarify/final-fixture/0", "Keep the new requirement?", "fixture-answer")
                    workflow.store.answer(question["id"], "Preserve this concurrently submitted requirement")
                elif fault == "source":
                    (workspace / "operator-note.txt").write_text("Preserve concurrent user source\n")
            return response
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, Agent())
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    async def retain_boundary(run, boundary):
        raise boundary
    monkeypatch.setattr(workflow, "_wait_prerequisite", retain_boundary)
    def no_json(*args, **kwargs):
        raise AssertionError("New stage authors must never apply JSON file bodies")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", no_json)
    finish = workflow.delivery.finish
    observed = []
    async def verified_handoff(rid, **kwargs):
        pending = workflow.store.get(rid, "candidate/readme")
        ref = CandidateRef.model_validate(pending["candidate"])
        record = workflow.authoring.candidates.record(ref)
        assert pending["phase"] == "published" and record["status"] == "INTEGRATED"
        assert pending["metadata"]["output_protocol"] == "workspace-files-v1"
        assert "files" not in pending["metadata"] and "document" not in pending["metadata"]
        assert record["acceptance"] and record["handoff_receipt"]["status"] == "completed"
        assert all(check["source_hash"] == pending["final"]["checks"][0]["source_hash"]
                   for check in pending["final"]["checks"])
        assert Path(ref.source) != kwargs["work"]  # Checkout occurs only after same-source acceptance.
        assert git(project, "show", kwargs["candidate"] + ":README.md") == Path(ref.source, "README.md").read_text().rstrip()
        if fault == "after_export":
            exported = Path(ref.source) / "docs/aa2/environments" / kwargs["environment"].fingerprint
            assert (exported / "requirements.lock").read_text() == "-e .\n"
            assert (exported / "conda-explicit.lock").read_text() == "@EXPLICIT\n# Controlled export fixture\n"
            assert record.get("protection_history")  # The earlier protection receipt was archived, not overwritten.
        observed.append(pending)
        return await finish(rid, **kwargs)
    monkeypatch.setattr(workflow.delivery, "finish", verified_handoff)
    preparations = []
    formal_sources = []
    checks = workflow._checks
    async def counted_checks(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["stage"] == "readme":
            formal_sources.append(binding.candidate.source)
        return await checks(*args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", counted_checks)
    ensure = workflow.environments.ensure_candidate
    valid = workflow.environments.valid
    export_prefix = workflow.store.root / "fixture-export-environment"
    async def counted_environment(binding, *args, **kwargs):
        if workflow.authoring.candidates.record(binding.candidate)["spec"]["stage"] == "readme":
            preparations.append(binding.candidate.source)
            if fault == "environment_unknown":
                raise OSError("Controlled unknown environment completion")
            if fault == "after_export":
                original = await ensure(binding, *args, **kwargs)
                export_prefix.mkdir()
                (export_prefix / "bin").symlink_to(Path(sys.prefix) / "bin", target_is_directory=True)
                (export_prefix / "aa2-pip.lock").write_text("-e " + str(export_prefix / "aa2-source") + "\n")
                (export_prefix / "aa2-conda.lock").write_text("@EXPLICIT\n# Controlled export fixture\n")
                monkeypatch.setattr(workflow.environments, "valid", lambda prefix, identity:
                    valid(prefix, identity) or prefix == export_prefix and identity == original.fingerprint)
                return Environment(export_prefix, original.fingerprint)
        return await ensure(binding, *args, **kwargs)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", counted_environment)
    checkpoint = workflow.store.checkpoint
    accept = workflow.authoring.candidates.accept
    complete = ReviewEvidence.complete
    def interrupted_checkpoint(run, key, value):
        if fault == "after_environment" and key == "candidate/readme" and value.get("environment_completion"):
            raise asyncio.CancelledError()
        if (fault == "after_export" and key == "candidate/readme"
                and any(name.startswith("environment_export/") and step.get("receipt")
                        for name, step in value.get("static", {}).items())):
            raise asyncio.CancelledError()
        return checkpoint(run, key, value)
    def interrupted_accept(ref, metadata):
        if fault == "new_generation" and workflow.authoring.candidates.record(ref)["spec"]["stage"] == "readme":
            raise asyncio.CancelledError()
        result = accept(ref, metadata)
        if fault == "after_acceptance" and workflow.authoring.candidates.record(ref)["spec"]["stage"] == "readme":
            raise asyncio.CancelledError()
        return result
    def interrupted_publication(service, run, key, checks, **kwargs):
        final = (kwargs.get("updates") or {}).get("verify/candidate")
        if final:
            if fault == "after_git":
                raise asyncio.CancelledError()
            if fault == "publication_source":
                Path(final["candidate"]["source"], "operator-note.txt").write_text("Preserve publication-time source\n")
            if fault == "publication_budget":
                workflow.store.checkpoint(run, "automation/final-round", 42)
        return complete(service, run, key, checks, **kwargs)
    monkeypatch.setattr(workflow.store, "checkpoint", interrupted_checkpoint)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", interrupted_accept)
    monkeypatch.setattr(ReviewEvidence, "complete", interrupted_publication)
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Add two numbers")
    if fault == "environment_unknown":
        with pytest.raises(InternalWorkflowError):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        pending = workflow.store.get(rid, "candidate/readme")
        assert workflow.store.get(rid, "candidate-environment/" + pending["candidate"]["id"])["status"] == "started"
        with pytest.raises(HumanIntervention):
            await workflow.start()
        assert len(preparations) == 1 and [row[0] for row in calls] == ["readme"]
        assert not observed and workflow.store.get(rid, "readme") is None
        assert not (project / "README.md").exists()
        return
    if fault in {"answer", "source", "publication_source", "publication_budget"}:
        with pytest.raises(HumanIntervention):
            await workflow.start(str(requirements))
        rid = workflow.store.current()["id"]
        assert workflow.store.get(rid, "readme") is None and not observed
        assert not (project / "README.md").exists()
        assert [row[0] for row in calls] == ["readme", "verify"] and len(preparations) == 1
        if fault == "answer":
            assert workflow.store.submitted_answers(rid)[-1]["answer"] == "Preserve this concurrently submitted requirement"
        elif fault in {"source", "publication_source"}:
            assert Path(calls[0][1], "operator-note.txt").is_file()
        else:
            assert workflow.store.get(rid, "automation/final-round") == 42
        assert not list((workflow.store.root / "processes").glob("*.json"))
        return
    if fault in {"after_environment", "after_acceptance", "after_git", "after_export", "new_generation"}:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
        assert len(preparations) == 1
        assert workflow.store.get(workflow.store.current()["id"], "readme") is None
        monkeypatch.setattr(workflow.store, "checkpoint", checkpoint)
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accept)
        monkeypatch.setattr(ReviewEvidence, "complete", complete)
        if fault == "new_generation":
            rid = workflow.store.current()["id"]
            first = workflow.store.get(rid, "candidate/readme")
            workflow.store.checkpoint(rid, "fixture/retained-final-generation", first)
            workflow.store.checkpoint(rid, "candidate/readme", None)
            workflow.store.update(rid, replans=workflow.store.run(rid)["data"].get("replans", 0) + 1)
        if fault in {"after_acceptance", "after_git"}:
            run_checks = workflow.verifier.run
            async def no_checks(*args, **kwargs):
                assert args[1] == project, "Completed candidate checks cannot execute again after acceptance"
                return await run_checks(*args, **kwargs)  # The first published runtime check remains mandatory.
            monkeypatch.setattr(workflow.verifier, "run", no_checks)
        result = await workflow.start()
    else:
        result = await workflow.start(str(requirements))
    assert result["status"] == "SUCCEEDED" and len(observed) == 1
    assert [row[0] for row in calls] == ["readme", "verify"] * (2 if fault == "new_generation" else 1)
    assert len(preparations) == (2 if fault == "new_generation" else 1)
    if fault == "new_generation":
        assert len(set(formal_sources)) == 2  # Equal file content does not verify a different edited directory.
        assert first["final"]["checks"][0]["source_hash"] == observed[0]["final"]["checks"][0]["source_hash"]
        assert first["final"]["verification_identity"] != observed[0]["final"]["verification_identity"]
    assert not list((workflow.store.root / "processes").glob("*.json"))
