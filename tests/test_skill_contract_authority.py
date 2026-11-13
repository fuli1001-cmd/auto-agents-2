"""Normal accepted intent grants skill scope; fixture policy is not native proof."""
import asyncio
import sys
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from evidence_test_fixtures import empty_contract
from test_workflow import CodingAgent, engine

from auto_agents_2.candidate_workspace import directory_identity
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import Change, Command, DocumentResult, ImplementationResult, PlanResult, TaskSpec
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

PACKAGE = ".agents/skills/demo"
REQUEST = "Update the skill .agents/skills/demo to document addition."


class SkillAuthor(CodingAgent):
    explicit = True

    async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
        if stage == "design":
            self.calls.append((stage, fresh))
            return DocumentResult(summary="explicit skill development", document="# Design\n" + REQUEST)
        if context.get("controller_review_basis", {}).get("scope") == "design":
            self.calls.append((stage, fresh))
            result = authority_review(context)
            raw = result.model_dump()
            raw["authority"]["technical_choices"] = [{"id": "skill-development:" + PACKAGE,
                "clause": REQUEST, "goal_ids": ["requirement:R1"],
                "method_origin": "explicit_input_method" if self.explicit else "derived_choice",
                "input_quote": REQUEST, "method_source": "input", "feasibility": "supported",
                "evidence_refs": [], "reason": "The submitted request explicitly names this skill."}]
            return schema.model_validate(raw)
        if stage == "plan":
            self.calls.append((stage, fresh))
            check = Command(argv=[sys.executable, "-c",
                "from pathlib import Path; assert 'addition' in Path('.agents/skills/demo/SKILL.md').read_text()"])
            return PlanResult(evidence_contract=empty_contract(context), summary="update requested skill", document="# Skill plan",
                tasks=[TaskSpec(id="T1", title="skill development", description=REQUEST, requirement_ids=["R1"],
                    allowed_paths=[PACKAGE], acceptance=["documents addition"], checks=[check])],
                final_checks=[check], runtime_probes=[check])
        if stage == "implement":
            self.calls.append((stage, fresh))
            return ImplementationResult(summary="updated requested skill", changes=[
                Change(path=PACKAGE + "/SKILL.md", content="# Fixture skill\nUse addition.\n")])
        return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "derived_choice", "submitted_input", "accepted_plan"])
async def test_submitted_skill_request_and_real_accepted_contract_issue_one_direct_author(tmp_path, monkeypatch, drift):
    project = tmp_path / "project"
    project.mkdir()
    agent = SkillAuthor()
    agent.explicit = drift != "derived_choice"
    workflow = engine(project, agent)
    package = project / PACKAGE
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text("# Fixture skill v1\n")
    git(project, "add", PACKAGE)
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "initial skill")
    original_task = workflow._task
    completed = []

    async def task(rid, task, base, plan, context):
        # Isolate the still-unwired startup policy producer. No development
        # grant or authority acceptance is injected: all above stages ran.
        assert workflow.store.get(rid, "authority/accepted/design")
        assert workflow.store.get(rid, "authority/accepted/plan")
        service = SkillPolicyService(workflow.store)
        boundary = {"version": 1, "run": rid, "source": str(project),
            "root_identity": [*directory_identity(project), project.stat().st_mode & 0o7777], "status": "quiescent",
            "evidence": service.artifacts.put({"producer": "controlled synchronous fixture"}, "fixture_boundary")}
        workflow.store.checkpoint(rid, "fixture/skill-boundary", boundary)
        baseline = git(project, "rev-parse", "HEAD")
        origin = service.bind_origin(rid, project, baseline, boundary_key="fixture/skill-boundary")
        policy = service.freeze_once(rid, baseline, {"codex": {"status": "unqualified"}},
            workflow.authority.identity(rid), origin_worktree_ref=origin, package_paths=[PACKAGE],
            guards={"plan": workflow.store.get(rid, "plan")})
        if drift == "submitted_input":
            capture = workflow.store.get(rid, "capture")
            workflow.store.checkpoint(rid, "capture", {**capture, "hash": "concurrent-input-revision"})
        elif drift == "accepted_plan":
            accepted = workflow.store.get(rid, "plan")
            workflow.store.checkpoint(rid, "plan", {**accepted, "summary": "concurrent-plan-revision"})
        if drift:
            with pytest.raises(AA2Error, match="skill_development_"):
                await original_task(rid, task, base, plan, context)
            assert not workflow.store.get(rid, "authoring/" + digest(["develop/task/T1", 1]))
            completed.append((rid, policy, None))
            raise asyncio.CancelledError("bounded refusal after authority drift")
        result = await original_task(rid, task, base, plan, context)
        completed.append((rid, policy, result))
        raise asyncio.CancelledError("bounded test stops after accepted task")

    monkeypatch.setattr(workflow, "_task", task)
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new author used legacy apply"))
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text=REQUEST)
    assert len(completed) == 1
    rid, policy, _ = completed[0]
    saved = workflow.store.get(rid, "develop/task/T1")
    if drift:
        assert not saved or not saved.get("commit")
        assert "implement" not in [stage for stage, _ in agent.calls]
    else:
        assert saved["output_protocol"] == "workspace-files-v1" and saved["commit"]
        ref = saved["candidate"]
        assert "addition" in (Path(ref["source"]) / PACKAGE / "SKILL.md").read_text()
        assert [stage for stage, _ in agent.calls].count("implement") == 1
    with workflow.store.connect() as db:
        assert not db.execute("SELECT id FROM questions WHERE run_id=? AND key LIKE 'skill-development/%'", (rid,)).fetchall()
    frozen, = SkillPolicyService(workflow.store).require_policy(rid, policy).packages
    assert workflow.artifacts.bytes(frozen.entries["SKILL.md"]["object"]) == b"# Fixture skill v1\n"
