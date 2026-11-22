import asyncio

import pytest
from authority_review_fixtures import authority_review, seed_original
from test_patch_repair import Corrector, replacement, setup
from test_workflow import engine

from auto_agents_2.engine import PROTOTYPE_BROWSER_VERSION
from auto_agents_2.models import DocumentResult, ImplementationResult, IntakeResult
from auto_agents_2.util import digest
from auto_agents_2.workspace import git


@pytest.mark.parametrize("approve", [True, False])
async def test_implementation_correction_still_requires_protected_test_review(tmp_path, monkeypatch, approve):
    from copy import deepcopy

    from auto_agents_2.recovery import RecoveryNeeded
    from auto_agents_2.workspace import tree_hash

    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / "tests").mkdir()
    test = tmp_path / "tests/test_calc.py"
    test.write_text("from calc import add\n\ndef test_sum():\n    assert add(2, 3) == 5\n")
    reviewed, old_invocations = [], []

    class Agent(Corrector):
        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if stage == "implement" and not context.get("patch_repair"):
                assert operation == "develop/task/T1" and schema is ImplementationResult
                old_invocations.append(operation)
                return ImplementationResult(summary="addition", changes=[
                    replacement("calc.py", "return a - b", "return a + b"),
                    replacement("tests/test_calc.py", "assert add(2,3) == 5",
                                "assert add(2, 3) == 5\n    assert add(0, 0) == 0")])
            if operation == "develop/task/T1/test-change-review":
                assert context.get("review_kind") == "test_changes"
                candidate = context["candidate_changes"]
                assert candidate["changes"][1]["old_text"] == "assert add(2, 3) == 5"
                assert "assert add(0, 0)" not in (workspace / "tests/test_calc.py").read_text()
                assert "return a - b" in (workspace / "calc.py").read_text()
                reviewed.append(candidate)
                return authority_review(context, approved=approve, summary="fixture protected review")
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    agent = Agent([{"old_text": "assert add(2, 3) == 5", "content": "assert add(2, 3) == 5\n    assert add(0, 0) == 0"}])
    workflow = engine(tmp_path, agent)
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Add two numbers")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
    normal_develop = workflow._develop

    async def restore_legacy_author_result(rid, integration, plan, context):
        # The normal front stages still run. Seed only a once-authored,
        # unversioned task at the historical recovery boundary.
        assert not old_invocations
        task = plan.tasks[0]
        assert task.id == "T1"
        source = git(integration, "rev-parse", "HEAD")
        work = workflow.workspaces.allocate(rid, "T1-p0", source)
        operation = "develop/task/T1"
        proposal = await workflow._invoke("implement", {**context, "task": task.model_dump(),
            "project": workflow.contexts.build(work)}, ImplementationResult, work, rid, operation)
        state = workflow.store.get(rid, "task_state/T1", {"version": 1, "revision": 1, "evidence": "absent"})
        saved = {"phase": "implementing", "workspace": str(work), "source_hash": tree_hash(work),
            "implementation": proposal.model_dump(), "authority_sources": workflow.authority.identity(rid),
            "observation_id": ["implementation", "T1", 1]}
        assert workflow.store.get(rid, "invocation/" + operation)["result"] == saved["implementation"]
        workflow.store.checkpoints(rid, {operation: saved, "rounds/T1": {"round": 1, "stalled": 0, "failure": ""},
            "task_state/T1": {**deepcopy(state), "implementation": "in_progress"}})
        if approve:
            return await normal_develop(rid, integration, plan, context)
        with pytest.raises(RecoveryNeeded) as refused:
            await workflow._task(rid, task, source, plan, context)
        assert refused.value.failure.step == "candidate"
        rejected = workflow.store.get(rid, operation)
        assert rejected["phase"] == "rejected" and not rejected.get("patch") and not rejected.get("commit")
        assert tree_hash(work) == saved["source_hash"]
        raise asyncio.CancelledError("fixture stops after the actual protected refusal, before any new recovery")

    monkeypatch.setattr(workflow, "_develop", restore_legacy_author_result)
    if approve:
        result = await workflow.start(str(requirements))
        assert result["status"] == "SUCCEEDED"
        assert "assert add(0, 0)" in test.read_text()
    else:
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(str(requirements))
        assert "assert add(0, 0)" not in test.read_text()
        assert "return a - b" in (tmp_path / "calc.py").read_text()
    assert len(old_invocations) == len(agent.repairs) == len(reviewed) == 1


async def test_readme_replacement_is_repaired_in_complete_workflow(tmp_path, monkeypatch):
    (tmp_path / "README.md").write_text("Old documentation\n")

    class Agent(Corrector):
        response_operations = []

        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if stage == "readme" and not context.get("patch_repair"):
                assert schema is DocumentResult and operation == "readme"
                self.response_operations.append(operation)
                return DocumentResult(summary="updated", document="# Done",
                    files=[replacement("README.md", "Old  documentation", "# Calculator\nRun pytest tests.")])
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    agent = Agent([{"old_text": "Old documentation", "content": "# Calculator\nRun pytest tests."}])
    workflow = engine(tmp_path, agent)
    requirements = tmp_path / "requirements.md"
    requirements.write_text("Add two numbers")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
    normal_develop = workflow._develop

    async def restore_legacy_readme(rid, work, plan, context):
        await normal_develop(rid, work, plan, context)
        proposal = await workflow._invoke("readme", {**context, "project": workflow.contexts.build(work)}, DocumentResult,
            work, rid, "readme")
        assert (work / "README.md").read_text() == "Old documentation\n"
        workflow.store.checkpoint(rid, "candidate/readme", {"document": proposal.model_dump()})

    monkeypatch.setattr(workflow, "_develop", restore_legacy_readme)
    # Prior policy admission is a prerequisite of the historical README path.
    # A new run owns a v3 skill policy and must not simulate a pre-policy one.
    rid = workflow.store.admit(str(requirements), workflow.config.load().model_dump(mode="json"),
        original_project=workflow.project)["id"]
    baseline = workflow.workspaces.committed_baseline(rid, "main")
    workflow.store.checkpoint(rid, "baseline", baseline)
    workflow.store.update(rid, target_branch="main")
    assert workflow.store.get(rid, "skills/policy") is None
    result = await workflow.start(run_id=rid)
    assert result["status"] == "SUCCEEDED" and len(agent.repairs) == 1
    assert agent.response_operations == ["readme"] and agent.repairs[0][0] == "readme"
    assert "# Calculator" in (tmp_path / "README.md").read_text()


async def test_legacy_prototype_candidate_repaired_before_browser_review_and_approval(tmp_path, monkeypatch):
    path = tmp_path / "design/prototypes/page.css"
    path.parent.mkdir(parents=True)
    path.write_text("width: minmax(0, 1fr);\n")
    workflow, agent, rid = setup(tmp_path, [{"old_text": "minmax(0, 1fr);", "content": "1fr;"}])
    baseline = workflow.workspaces.checkpoint(tmp_path, f"refs/aa2/{rid}/base", "fixture")
    specification = IntakeResult(summary="fixture", document="# UI", frontend=True,
                                prototype_paths=["design/prototypes/page.css"])
    assessment = specification.model_dump()
    document = DocumentResult(summary="style", document="# Prototype",
        files=[replacement("design/prototypes/page.css", "minmax(0, 1fr)  ;", "1fr;")])
    workflow.store.checkpoints(rid, {"baseline": baseline, "prototype/pending": {
        "identity": digest([assessment, baseline, None]), "document": document.model_dump(),
        "design_candidates": [], "question_refresh_version": PROTOTYPE_BROWSER_VERSION}})
    gates = []

    async def browser(*args):
        assert path.read_text() == "width: 1fr;\n"
        gates.append("browser")
        return {"error": "", "results": []}

    async def approval(rid, work, proposed, review, visuals):
        assert review["approved"]
        assert proposed.files[0].old_text == "minmax(0, 1fr);"
        gates.append("human_approval")
        return {"status": "approved"}

    monkeypatch.setattr(workflow, "_prototype_browser_report", browser)
    monkeypatch.setattr(workflow, "_record_prototype_approval", approval)
    repaired, _ = await workflow._prepare_prototype(rid, tmp_path, specification, assessment, {}, "fixture")
    assert gates == ["browser", "human_approval"]
    assert ("review", True) in agent.calls
    assert len(agent.repairs) == 1 and repaired.files[0].old_text == "minmax(0, 1fr);"
    assert workflow.store.get(rid, "prototype/pending")["prepared"]
    # Resuming the applied patch uses its postimage, not the old anchor/model again.
    await workflow._prepare_prototype(rid, tmp_path, specification, assessment, {}, "fixture")
    assert len(agent.repairs) == 1


def retain_legacy_delivery_proposal(workflow, rid, work, feedback, scopes, proposal):
    from auto_agents_2.workspace import tree_hash

    source, feedback_identity = tree_hash(work), digest([feedback, scopes])
    trigger = digest([source, feedback_identity])
    identity = digest([trigger, feedback_identity])
    workflow.store.checkpoints(rid, {"candidate/delivery-repair": {
        "identity": identity, "trigger": trigger, "feedback_identity": feedback_identity,
        "phase": "proposed", "base_source": source, "base_head": git(work, "rev-parse", "HEAD"),
        "feedback": feedback, "scopes": scopes, "round": 1, "proposal": proposal.model_dump()},
        "rounds/delivery": {"round": 1, "stalled": 0, "failure": ""}})
    return identity


async def test_delivery_repair_uses_corrected_proposal_for_independent_review(tmp_path, monkeypatch):
    (tmp_path / "app.txt").write_text("old")
    reviewed, original = [], []

    class Agent(Corrector):
        async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
            if stage == "implement" and not context.get("patch_repair"):
                assert schema is ImplementationResult and operation == "delivery-repair/1"
                original.append(operation)
                return ImplementationResult(summary="delivery repair", changes=[replacement("app.txt", "old ", "new")])
            if context.get("review_kind") == "test_changes":
                assert context["candidate_changes"]["changes"][0]["old_text"] == "old"
                assert (workspace / "app.txt").read_text() == "old"
                reviewed.append(operation)
            return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)

    agent = Agent([{"old_text": "old", "content": "new"}])
    workflow = engine(tmp_path, agent)
    rid = workflow.store.admit("fixture", workflow.config.load().model_dump(mode="json"))["id"]
    seed_original(workflow, rid)
    workflow.workspaces.checkpoint(tmp_path, f"refs/aa2/{rid}/base", "fixture")
    feedback, scopes = {"failure": "fixture"}, ["app.txt"]
    proposal = await workflow._invoke("implement", {"feedback": feedback}, ImplementationResult,
        tmp_path, rid, "delivery-repair/1")
    identity = retain_legacy_delivery_proposal(workflow, rid, tmp_path, feedback, scopes, proposal)
    # Seed the actual owned correction of the historical action; recovery must
    # not reissue a retired JSON author or correction.
    corrected, _ = await workflow.patch_repair.prepare(rid, tmp_path, proposal.changes, scopes,
        stage="implement", context={"feedback": feedback}, operation="delivery-repair/1", artifact_owner="develop")
    assert corrected[0].old_text == "old" and (tmp_path / "app.txt").read_text() == "old"

    async def repair(*args, **kwargs):
        return "repair"

    monkeypatch.setattr(workflow.recovery, "delivery_decision", repair)
    await workflow._delivery_repair(rid, tmp_path, feedback, scopes)
    assert (tmp_path / "app.txt").read_text() == "new"
    assert len(original) == len(reviewed) == len(agent.repairs) == 1
    pending = workflow.store.get(rid, "candidate/delivery-repair")
    assert pending["proposal"]["changes"][0]["old_text"] == "old"
    assert pending["commit"] == git(tmp_path, "rev-parse", "HEAD")
    archived = workflow.store.get(rid, "legacy-delivery-operation/" + identity)
    assert workflow.artifacts.json(archived["wires"]["consumer"])["proposal"] == proposal.model_dump()
