"""A repaired upstream task cannot stand in for independent descendant acceptance."""
import asyncio
import sys
from collections import Counter

import pytest
from authority_review_fixtures import authority_review
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import current_execution
from auto_agents_2.models import (
    Change,
    Command,
    Coverage,
    Finding,
    ImplementationResult,
    Requirement,
    TaskSpec,
)
from auto_agents_2.recovery import Diagnosis, RepairTarget
from auto_agents_2.sandbox import SandboxRunner


@pytest.mark.parametrize("refuse_descendant,independent", [(False, False), (True, False), (False, True)])
async def test_final_upstream_repair_independently_reverifies_accepted_descendant(tmp_path, monkeypatch, refuse_descendant, independent):
    authors, reviews, checks = Counter(), [], []
    class Agent(CodingAgent):
        finals = 0
        readmes = 0

        async def _respond(self, stage, context, schema, work, rid, operation, fresh=False):
            if stage == "implement":
                task = context["task"]["id"]
                authors[task] += 1
                if task == "T3":
                    assert authors[task] == 1
                    return ImplementationResult(summary="Independent marker", changes=[
                        Change(path="standalone.py", content="def marker(): return 7\n")])
                if task == "T2":
                    assert authors[task] == 1
                    return ImplementationResult(summary="Dependent double-sum wrapper", changes=[
                        Change(path="dependent.py", content="from calc import add\ndef twice(a,b): return 2 * add(a,b)\n"),
                        Change(path="tests/test_dependent.py", content="from dependent import twice\ndef test_double(): assert twice(2,3)==10\n")])
                return ImplementationResult(summary="Addition", changes=[
                    Change(path="calc.py", content="def add(a,b):\n    return " + ("5\n" if authors[task] == 1 else "a + b\n")),
                    Change(path="tests/test_calc.py", content="from calc import add\ndef test_sum(): assert add(2,3)==5\n" +
                        ("def test_general(): assert add(1,1)==2\n" if authors[task] > 1 else ""))])
            if stage == "recovery_diagnosis":
                return Diagnosis(action="repair", task_ids=["T1"], evidence_refs=["calc.py", "failure.evidence.review"],
                    reason="Repair the upstream constant addition", repair_targets=[RepairTarget(task_id="T1",
                        paths=["calc.py", "tests/test_calc.py"], evidence_refs=["calc.py", "tests/test_calc.py"],
                        reason="Retain the existing assertion and add general addition coverage")])
            if context.get("review_kind") == "implementation":
                task = context["task"]["id"]
                reviews.append((task, str(work), bool(context.get("reverification"))))
                if task == "T2" and authors["T1"] == 2:
                    assert context["reverification"] and context["verification_observation"]["status"] == "valid_at_gate_entry"
                    if refuse_descendant:
                        return authority_review(context, approved=False, summary="Independent descendant refusal")
            if stage == "verify":
                self.finals += 1
                if self.finals == 1:
                    return authority_review(context, approved=False, summary="Constant addition is not general",
                        findings=[Finding(severity="major", location="calc.py:2", description="Constant result",
                            evidence="Source always returns 5", resolution="Repair the upstream implementation")])
                assert not refuse_descendant and "a + b" in (work / "calc.py").read_text()
                assert any(task == "T2" and source == str(work) and recheck for task, source, recheck in reviews)
                return authority_review(context)
            result = await super()._respond(stage, context, schema, work, rid, operation, fresh)
            if stage == "clarify":
                result = result.model_copy(update={"document": result.document + "\nExpose a double-sum wrapper.\n",
                    "requirements": [*result.requirements, Requirement(id="R2", description="double-sum wrapper", acceptance=["twice(2,3)==10"])],
                    "coverage": [*result.coverage, Coverage(requirement_id="R2", status="changed", rationale="Wrapper must be implemented")]})
                if independent:
                    result = result.model_copy(update={"document": result.document + "\nExpose an independent constant marker.\n",
                        "requirements": [*result.requirements, Requirement(id="R3", description="independent marker", acceptance=["marker()==7"])],
                        "coverage": [*result.coverage, Coverage(requirement_id="R3", status="changed", rationale="Marker must be implemented")]})
            elif stage == "plan":
                one = result.tasks[0].model_copy(update={"allowed_paths": ["calc.py", "tests/test_calc.py"],
                    "checks": [Command(argv=[sys.executable, "-m", "pytest", "-q", "tests/test_calc.py"], expected_tests=1)]})
                two = TaskSpec(id="T2", title="Dependent wrapper", description="Implement double-sum wrapper", requirement_ids=["R2"],
                    depends_on=["T1"], allowed_paths=["dependent.py", "tests/test_dependent.py"], acceptance=["twice(2,3)==10"],
                    checks=[Command(argv=[sys.executable, "-m", "pytest", "-q", "tests/test_dependent.py"], expected_tests=1)])
                tasks = [one, two]
                if independent:
                    tasks.append(TaskSpec(id="T3", title="Independent marker", description="Expose a constant marker",
                        requirement_ids=["R3"], allowed_paths=["standalone.py"], acceptance=["marker()==7"],
                        checks=[Command(argv=[sys.executable, "-c", "from standalone import marker; assert marker()==7"])]))
                result = result.model_copy(update={"tasks": tasks})
            elif stage == "readme":
                self.readmes += 1
            return result
    project = tmp_path / "project"
    project.mkdir()
    agent = Agent()
    workflow = engine(project, agent)
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("New author used JSON apply"))
    run_checks = workflow._checks
    async def observed(*items, **options):
        binding = current_execution()
        if binding and workflow.authoring.candidates.record(binding.candidate)["spec"]["purpose"] == "final_task_repair":
            checks.append((items[4].id if len(items) > 4 else None, binding.candidate.id, binding.candidate.source))
        return await run_checks(*items, **options)
    monkeypatch.setattr(workflow, "_checks", observed)
    resume = workflow.recovery.resume
    async def paused(run):
        active = workflow.store.get(run, "recovery/active")
        if refuse_descendant and active and active["failure"]["evidence"].get("joint_owner"):
            assert active["failure"]["evidence"]["joint_failure"]["task_id"] == "T2"
            raise asyncio.CancelledError("Retain descendant refusal before any new diagnosis")
        return await resume(run)
    monkeypatch.setattr(workflow.recovery, "resume", paused)
    request = "Add two numbers and expose a double-sum wrapper." + (" Also expose an independent constant marker." if independent else "")
    if refuse_descendant:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(requirements_text=request)
    else:
        result = await workflow.start(requirements_text=request)
        assert result["status"] == "SUCCEEDED"
    rid = workflow.store.current()["id"]
    assert authors == {"T1": 2, "T2": 1, **({"T3": 1} if independent else {})} and agent.readmes == 1
    assert workflow.store.get(rid, "rounds/T1")["round"] == 2 and workflow.store.get(rid, "rounds/T2")["round"] == 1
    assert len({candidate for _, candidate, _ in checks}) == 1
    successor = checks[0][2]
    assert [(task, recheck) for task, source, recheck in reviews if source == successor] == [("T1", False), ("T2", True)]
    if refuse_descendant:
        assert {task for task, _, _ in checks} == {"T1", "T2"}
        assert workflow.store.get(rid, "develop/done") == [] and workflow.store.get(rid, "readme") is None
        assert workflow.store.get(rid, "verify/candidate") is None and agent.finals == 1
    else:
        assert {task for task, _, _ in checks} == {"T1", "T2", None}
        assert workflow.store.get(rid, "develop/done") == ["T1", "T2", *(["T3"] if independent else [])] and agent.finals == 2
        for task in ("T1", "T2"):
            saved = workflow.store.get(rid, "develop/task/" + task)
            assert saved["workspace"] == successor and saved["review"]["approved"]
            assert workflow.store.get(rid, "develop/review-evidence/" + task)["phase"] == "consumed"
        pending = workflow.store.get(rid, "candidate/readme")
        assert pending["spec"]["allowed_paths"] == ["calc.py", "tests/test_calc.py"]
        assert set(pending["task_observations"]) == {"T1", "T2"}
        if independent:
            assert workflow.store.get(rid, "rounds/T3")["round"] == 1
