"""NO_CHANGES is a source-bound inspection, not a fresh author or legacy checkout execution."""
import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec, current_execution
from auto_agents_2.errors import AA2Error
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


@pytest.mark.parametrize("stage,purpose", [("implement", "implementation"), ("readme", "documentation"), ("plan", "planning")])
def test_only_explicit_controller_inspection_can_have_empty_author_scope(stage, purpose):
    with pytest.raises(ValidationError):
        CandidateSpec(run="fixture", operation="fixture", stage=stage, purpose=purpose, generation=1, allowed_paths=[])


async def test_missing_reuse_consumer_blocks_before_reading_or_overwriting_inherited_evidence(tmp_path):
    workflow = engine(tmp_path, CodingAgent())
    rid = workflow.store.admit("controlled missing-consumer refusal", {})["id"]
    retained = {"invocation/no-change-review": {"workspace_access": "retained-new-protocol-identity"},
                "verify/checks": [{"retained": "unchanged observation"}], "rounds/T1": {"round": 7}}
    workflow.store.checkpoints(rid, retained)
    with pytest.raises(AA2Error, match="do not enter legacy"):
        await workflow._finish_no_changes(rid, tmp_path, "unavailable-inherited-run")
    assert all(workflow.store.get(rid, key) == value for key, value in retained.items())
    assert not workflow.agent.calls


@pytest.mark.parametrize("fault", [None, "after_environment", "after_acceptance", "source_at_publication", "answer_at_publication"])
async def test_no_changes_uses_one_protected_candidate_and_reconciles_handoff_without_empty_commit(tmp_path, monkeypatch, fault):
    calls = []
    class Agent(CodingAgent):
        async def invoke(self, stage, context, schema, workspace, rid, operation, fresh=False, *, access=None):
            calls.append((stage, str(workspace), access.model_dump() if access else None))
            return await super().invoke(stage, context, schema, workspace, rid, operation, fresh, access=access)
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, Agent())
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    async def stop_boundary(rid, boundary):
        raise boundary
    monkeypatch.setattr(workflow, "_wait_prerequisite", stop_boundary)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new reuse applied JSON"))
    first = await workflow.start(requirements_text="Add two numbers")
    original = git(project, "rev-parse", "HEAD")
    start = len(calls)
    preparations, inspected = [], []
    ensure, checks = workflow.environments.ensure_candidate, workflow._checks
    initialize = workflow.authoring.candidates.initialize_baseline_inspection
    def no_writer(ref, owner):
        with pytest.raises(AA2Error, match="cannot issue an author lease"):
            workflow.authoring.candidates.begin_write(ref, attempt="forbidden-inspection-writer")
        return initialize(ref, owner)
    monkeypatch.setattr(workflow.authoring.candidates, "initialize_baseline_inspection", no_writer)
    async def environment(binding, *args, **kwargs):
        record = workflow.authoring.candidates.record(binding.candidate)
        if record["spec"]["purpose"] == "reuse_verification":
            assert record["execution_gate"] == binding.gate and record["precheck"]
            assert not record.get("writer") and not record["spec"]["allowed_paths"]
            preparations.append(binding.candidate.source)
        return await ensure(binding, *args, **kwargs)
    async def observe(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "reuse_verification":
            inspected.append(binding.candidate.source)
        return await checks(*args, **kwargs)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", environment)
    monkeypatch.setattr(workflow, "_checks", observe)
    checkpoint, accept, complete = workflow.store.checkpoint, workflow.authoring.candidates.accept, ReviewEvidence.complete
    def checkpoint_cut(rid, key, value):
        if (fault == "after_environment" and key == "candidate/readme" and value.get("environment_completion")
                and value.get("spec", {}).get("purpose") == "reuse_verification"):
            raise asyncio.CancelledError("controlled environment completion before consumer checkpoint")
        return checkpoint(rid, key, value)
    def acceptance_cut(ref, metadata):
        value = accept(ref, metadata)
        if fault == "after_acceptance":
            raise asyncio.CancelledError("controlled reuse acceptance interruption")
        return value
    def publication_drift(service, rid, key, checks, **kwargs):
        binding = (kwargs.get("updates") or {}).get("verify/candidate")
        if binding and fault == "source_at_publication":
            Path(binding["candidate"]["source"], "operator.txt").write_text("preserve concurrent source")
        if binding and fault == "answer_at_publication":
            question = workflow.store.request(rid, "clarify/reuse-race/0", "New requirement?", "fixture-reuse-answer")
            workflow.store.answer(question["id"], "Preserve a concurrent explicit requirement", question["artifact_hash"])
        return complete(service, rid, key, checks, **kwargs)
    monkeypatch.setattr(workflow.store, "checkpoint", checkpoint_cut)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", acceptance_cut)
    monkeypatch.setattr(ReviewEvidence, "complete", publication_drift)
    if fault in {"source_at_publication", "answer_at_publication"}:
        with pytest.raises(AA2Error):
            await workflow.start(requirements_text="Add two numbers")
        rid = workflow.store.current()["id"]
        pending = workflow.store.get(rid, "candidate/readme")
        assert pending["phase"] != "published" and not workflow.store.get(rid, "verify/candidate")
        assert git(project, "rev-parse", "HEAD") == original
        assert len(preparations) == len(inspected) == 1
        assert [row[0] for row in calls[start:]] == ["verify"]
        if fault == "source_at_publication":
            assert Path(pending["candidate"]["source"], "operator.txt").read_text() == "preserve concurrent source"
        return
    if fault:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text="Add two numbers")
        monkeypatch.setattr(workflow.store, "checkpoint", checkpoint)
        monkeypatch.setattr(workflow.authoring.candidates, "accept", accept)
        result = await workflow.start()
    else:
        result = await workflow.start(requirements_text="Add two numbers")
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "NO_CHANGES"
    assert result["data"]["delivery_commit"] == first["data"]["delivery_commit"] == original
    pending = workflow.store.get(result["id"], "candidate/readme")
    ref = CandidateRef.model_validate(pending["candidate"])
    data = workflow.authoring.candidates.record(ref)
    assert pending["phase"] == "published" and data["commit_intent"]["kind"] == "verified_existing_tree"
    assert preparations == inspected == [ref.source]
    assert not data.get("writer") and not data.get("cleanup")
    assert [row[0] for row in calls[start:]] == ["verify"]
    assert calls[-1][1] == ref.source and calls[-1][2]["mode"] == "read_only"
    assert workflow.store.get(result["id"], "rounds/T1") is None
    assert workflow.store.get(result["id"], "delivery/journal")["identity_version"] == 3


async def test_no_changes_preserves_new_run_untracked_ignored_skill_inputs_without_importing_them(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    workflow = engine(project, CodingAgent())
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    first = await workflow.start(requirements_text="Add two numbers")
    package = project / ".agents/skills/demo"
    (package / "empty/nested").mkdir(parents=True)
    (package / "SKILL.md").write_text("# Existing untracked fixture skill\n")
    (package / "helper.py").write_text("print('fixture helper')\n")
    (package / "helper.py").chmod(0o755)
    (package / "payload.bin").write_bytes(b"\x00\xffretained fixture")
    with (project / ".git/info/exclude").open("a") as stream:
        stream.write("\n.agents/skills/demo/payload.bin\n")
    before = {p.relative_to(package).as_posix(): (p.stat().st_ino, p.stat().st_mode, p.read_bytes())
              for p in package.rglob("*") if p.is_file()}
    calls = len(workflow.agent.calls)
    second = await workflow.start(requirements_text="Add two numbers")
    assert second["data"]["outcome"] == "NO_CHANGES" and second["data"]["delivery_commit"] == first["data"]["delivery_commit"]
    assert [stage for stage, _ in workflow.agent.calls[calls:]] == ["verify"]
    pending = workflow.store.get(second["id"], "candidate/readme")
    ref = CandidateRef.model_validate(pending["candidate"])
    assert not Path(ref.source, ".agents/skills/demo").exists()
    journal = workflow.store.get(second["id"], "delivery/journal")
    preserved = workflow.artifacts.json(journal["retained_skill_inputs"])
    assert preserved["run"] == second["id"] and ".agents/skills/demo/payload.bin" in preserved["files"]
    assert before == {p.relative_to(package).as_posix(): (p.stat().st_ino, p.stat().st_mode, p.read_bytes())
                      for p in package.rglob("*") if p.is_file()}
    assert (package / "empty/nested").is_dir()
    snapshot = workflow.workspaces.snapshot_candidate(workflow.authoring.candidates, ref)
    assert snapshot["phase"] == "completed" and snapshot["kind"] == "unaccepted_recovery"
    assert git(project, "rev-parse", "HEAD") == first["data"]["delivery_commit"]
    from auto_agents_2.candidate_reuse import CandidateReuse
    workflow.store.checkpoint(second["id"], "candidate/readme", None)
    count = len(workflow.agent.calls)
    with pytest.raises(AA2Error, match="owning consumer journal"):
        await CandidateReuse(workflow).execute(second["id"], Path(journal["work"]), None, {}, first["id"], first["id"], {})
    assert len(workflow.agent.calls) == count
    with pytest.raises(AA2Error, match="do not enter legacy"):
        await workflow._finish_no_changes(second["id"], Path(ref.source), first["id"])
    assert len(workflow.agent.calls) == count
