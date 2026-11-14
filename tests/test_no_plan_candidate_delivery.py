"""External-baseline coverage survives target advance without a fabricated plan."""
import asyncio
from pathlib import Path

import pytest
from test_delivery import commit
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.errors import AA2Error
from auto_agents_2.review_evidence import ReviewEvidence
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


@pytest.mark.parametrize("fault", ["environment", "acceptance", "handoff", "publication", "source", "answer",
                                   "verification_owner", "research"])
async def test_no_plan_reintegration_retains_one_inspection_and_exact_publication_guards(tmp_path, monkeypatch, fault):
    project = tmp_path / "project"
    project.mkdir()
    reviews, inspected, prepared, refs = [], [], [], []
    incoming = None

    class Agent(CodingAgent):
        async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
            nonlocal incoming
            if stage == "verify":
                binding = current_execution()
                assert binding and Path(binding.candidate.source) == work
                reviews.append((operation, str(work)))
                if operation == "no-change-review":
                    (project / "user.txt").write_text("concurrent accepted work\n")
                    incoming = commit(project, "Concurrent accepted work")
                else:
                    assert operation == "reintegration-review/1" and context["incoming"] == incoming
                    assert (work / "user.txt").read_text() == "concurrent accepted work\n"
            return await super()._respond(stage, context, schema, work, rid, operation, fresh)

    workflow = engine(project, Agent())
    (project / "calc.py").write_text("def add(a, b): return a + b\n")
    (project / "tests").mkdir()
    (project / "tests/test_calc.py").write_text("from calc import add\ndef test_sum(): assert add(2, 3) == 5\n")
    commit(project, "Existing implementation without aa2 plan")
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    async def blocked(rid, boundary):
        raise boundary
    monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new no-plan source used JSON apply"))
    checks, ensure = workflow._checks, workflow.environments.ensure_candidate
    async def check(*args, **kwargs):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "delivery_recheck":
            inspected.append(binding.candidate.source)
        return await checks(*args, **kwargs)
    async def prepare(binding, *args, **kwargs):
        if workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "delivery_recheck":
            prepared.append(binding.candidate.source)
        return await ensure(binding, *args, **kwargs)
    monkeypatch.setattr(workflow, "_checks", check)
    monkeypatch.setattr(workflow.environments, "ensure_candidate", prepare)
    checkpoint, accept = workflow.store.checkpoint, workflow.authoring.candidates.accept
    handoff, complete = workflow.workspaces.handoff_candidate, ReviewEvidence.complete
    fired = False
    replacement = None
    def is_target(ref):
        return workflow.authoring.candidates.record(ref)["spec"]["purpose"] == "delivery_recheck"
    def cut():
        nonlocal fired
        fired = True
        raise asyncio.CancelledError("completed owned no-plan boundary")
    def checkpoint_cut(rid, key, value):
        if key.startswith("candidate/delivery-recheck/") and value.get("candidate"):
            ref = CandidateRef.model_validate(value["candidate"])
            if not refs:
                refs.append(ref)
            if fault == "environment" and value.get("environment_completion") and not fired:
                cut()  # Environment completed, consumer checkpoint has not.
        return checkpoint(rid, key, value)
    def accept_cut(ref, metadata):
        nonlocal fired
        if is_target(ref) and not fired and fault in {"source", "answer"}:
            if fault == "source":
                Path(ref.source, "user.txt").write_text("preserve operator postimage\n")
            else:
                question = workflow.store.request(ref.run, "clarify/delivery-race/0", "Additional requirement?", "fixture-answer")
                workflow.store.answer(question["id"], "New explicit product requirement", question["artifact_hash"])
            fired = True
        result = accept(ref, metadata)
        if is_target(ref) and fault == "acceptance" and not fired:
            cut()
        return result
    def handoff_cut(candidates, ref, work):
        result = handoff(candidates, ref, work)
        if is_target(ref) and fault == "handoff" and not fired:
            cut()
        return result
    def publication_cut(service, rid, key, checks, **kwargs):
        nonlocal fired, replacement
        binding = (kwargs.get("updates") or {}).get("verify/candidate")
        if (binding and is_target(CandidateRef.model_validate(binding["candidate"]))
                and fault in {"verification_owner", "research"} and not fired):
            # Simulate a competing checkpoint revision, not a new approval.
            slot = "verify/candidate" if fault == "verification_owner" else "provider_research"
            replacement = {**(workflow.store.get(rid, slot) or {}), "concurrent_revision": "preserve this postimage"}
            checkpoint(rid, slot, replacement)
            fired = True
        result = complete(service, rid, key, checks, **kwargs)
        if binding and is_target(CandidateRef.model_validate(binding["candidate"])) and fault == "publication" and not fired:
            cut()
        return result
    monkeypatch.setattr(workflow.store, "checkpoint", checkpoint_cut)
    monkeypatch.setattr(workflow.authoring.candidates, "accept", accept_cut)
    monkeypatch.setattr(workflow.workspaces, "handoff_candidate", handoff_cut)
    monkeypatch.setattr(ReviewEvidence, "complete", publication_cut)
    rejected = fault in {"source", "answer", "verification_owner", "research"}
    with pytest.raises(AA2Error if rejected else asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    assert fired and len(refs) == 1
    rid, ref = workflow.store.current()["id"], refs[0]
    calls, old_checks, old_reviews = list(workflow.agent.calls), list(inspected), list(reviews)
    if rejected:
        assert not workflow.store.get(rid, "delivery/receipt")
        assert git(project, "rev-parse", "HEAD") == incoming
        assert workflow.store.get(rid, "verify/candidate")["candidate"]["id"] != ref.id
        if fault == "source":
            assert Path(ref.source, "user.txt").read_text() == "preserve operator postimage\n"
        elif fault == "answer":
            assert workflow.store.submitted_answers(rid)
        else:
            slot = "verify/candidate" if fault == "verification_owner" else "provider_research"
            assert workflow.store.get(rid, slot) == replacement
            assert workflow.store.get(rid, "plan") is None and workflow.store.get(rid, "rounds/T1") is None
            assert not workflow.authoring.candidates.record(ref).get("writer")
            assert inspected == prepared == [ref.source]
            assert not any(stage in {"plan", "implement", "readme"} for stage, _ in workflow.agent.calls)
        return
    result = await workflow.start()
    assert result["status"] == "SUCCEEDED" and result["data"]["outcome"] == "NO_CHANGES"
    assert workflow.store.get(rid, "plan") is None and workflow.store.get(rid, "rounds/T1") is None
    binding = workflow.store.get(rid, "verify/candidate")
    assert binding["candidate"]["id"] == ref.id and binding["candidate"]["source"] == ref.source
    assert prepared == inspected == [ref.source]
    assert len(reviews) == 2 and reviews[-1] == ("reintegration-review/1", ref.source)
    assert not any(stage in {"plan", "implement", "readme"} for stage, _ in workflow.agent.calls)
    if fault != "environment":
        assert workflow.agent.calls == calls and inspected == old_checks and reviews == old_reviews
    assert not workflow.authoring.candidates.record(ref).get("writer")
    assert (project / "user.txt").read_text() == "concurrent accepted work\n"
