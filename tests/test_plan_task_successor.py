"""A real accepted rename/permit cannot launder a failed candidate's actual delta."""
import asyncio
from pathlib import Path

import pytest
from evidence_test_fixtures import empty_contract
from plan_proposal_fixtures import proposal_response
from test_workflow import CodingAgent, engine

from auto_agents_2 import plan_task_successor
from auto_agents_2.errors import AA2Error
from auto_agents_2.models import ImplementationResult, TaskSpec, parse_plan
from auto_agents_2.plan_revision import PlanPatch
from auto_agents_2.recovery import Diagnosis
from auto_agents_2.workspace import git


class RenameAgent(CodingAgent):
    def __init__(self, mutation=None):
        super().__init__()
        self.mutation, self.authors, self.original = mutation, 0, None

    async def _respond(self, stage, context, schema, workspace, rid, operation, fresh=False):
        if stage == "implement":
            self.authors += 1
            if self.authors == 1:
                self.original = Path(workspace)
                if self.mutation == "deletion":
                    (workspace / "outside.txt").unlink()
                elif self.mutation == "rename":
                    (workspace / "outside.txt").rename(workspace / "calc.py")
                elif self.mutation == "directory_mode":
                    (workspace / "outside-directory").chmod(0o700)
                return ImplementationResult(summary="Need the reviewed task-name change", replan_stage="plan",
                                            replan_reason="Rename without changing task obligations")
        if context.get("review_kind") == "recovery_diagnosis":
            return Diagnosis(action="plan_patch", reason="Preserve the task contract while renaming",
                             evidence_refs=context["failure"]["evidence_refs"])
        if context.get("plan_patch"):
            task = TaskSpec.model_validate(context["plan"]["tasks"][0])
            task.id, task.origin_id = "T1_REVISED", "T1"
            return proposal_response(PlanPatch(evidence_contract=empty_contract(context), base_revision=context["base_revision"],
                failure_ids=[context["failure"]["id"]], reason="Reviewed exact rename", document="# Reviewed renamed task",
                upsert_tasks=[task], remove_tasks=["T1"]), context, schema)
        return await super()._respond(stage, context, schema, workspace, rid, operation, fresh)


async def paused(tmp_path, monkeypatch, mutation=None):
    agent = RenameAgent(mutation)
    workflow = engine(tmp_path, agent)
    (tmp_path / "outside.txt").write_text("preserve original outside scope\n")
    (tmp_path / "outside-directory").mkdir()
    (tmp_path / "outside-directory/keep.txt").write_text("preserve directory mode\n")
    git(tmp_path, "add", "outside.txt", "outside-directory")
    git(tmp_path, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture baseline")
    prepare = plan_task_successor.prepare
    def stop(*args, **kwargs):
        raise asyncio.CancelledError("controlled pause after real plan activation and repair permit")
    monkeypatch.setattr(plan_task_successor, "prepare", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(requirements_text="Add two numbers")
    monkeypatch.setattr(plan_task_successor, "prepare", prepare)
    rid = workflow.store.current()["id"]
    plan = parse_plan(workflow.store.get(rid, "plan"))
    saved = workflow.store.get(rid, "develop/task/T1_REVISED")
    permit = workflow.store.get(rid, saved["recovery_permit"])
    journal_key = permit["authority_transition"]["journal"]
    journal = workflow.store.get(rid, journal_key)
    assert journal["phase"] == "activated" and journal["handoff_completed"]
    assert permit["phase"] == "started" and agent.authors == 1
    return workflow, rid, plan.tasks[0], plan, saved, journal_key, journal


@pytest.mark.parametrize("mutation", ["deletion", "rename", "directory_mode", "source", "activation", "permit"])
async def test_rename_successor_rejects_scope_or_owned_input_drift_without_new_author(tmp_path, monkeypatch, mutation):
    workflow, rid, task, plan, saved, journal_key, journal = await paused(tmp_path, monkeypatch, mutation)
    if mutation == "source":
        (workflow.agent.original / "operator.txt").write_text("preserve concurrent source")
    elif mutation == "activation":
        workflow.store.checkpoint(rid, journal_key, {**journal, "handoff_completed": False})
    elif mutation == "permit":
        permit = workflow.store.get(rid, saved["recovery_permit"])
        workflow.store.checkpoint(rid, saved["recovery_permit"], {**permit, "source_hash": "unrelated"})
    counters = workflow.store.get(rid, "rounds/T1")
    with pytest.raises(AA2Error):
        await workflow._task(rid, task, journal["candidate_commit"], plan, {"specification": workflow.store.get(rid, "clarify")})
    assert workflow.agent.authors == 1 and workflow.store.get(rid, "rounds/T1") == counters
    assert workflow.store.get(rid, "develop/task/T1_REVISED") == saved
    assert (tmp_path / "outside.txt").read_text() == "preserve original outside scope\n"
    assert (tmp_path / "outside-directory").stat().st_mode & 0o777 == 0o755
    if mutation in {"deletion", "rename"}:
        assert not (workflow.agent.original / "outside.txt").exists()
    if mutation == "rename":
        assert (workflow.agent.original / "calc.py").read_text() == "preserve original outside scope\n"
    if mutation == "directory_mode":
        assert (workflow.agent.original / "outside-directory").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("completed", [False, True])
async def test_rename_merge_interruption_reconciles_only_completed_owned_result(tmp_path, monkeypatch, completed):
    workflow, rid, task, plan, _, _, journal = await paused(tmp_path, monkeypatch)
    merge = workflow.workspaces.merge_candidate_trees
    calls = []
    def interrupted(*args, **kwargs):
        calls.append(True)
        if completed:
            merge(*args, **kwargs)
        raise asyncio.CancelledError("controlled merge handoff interruption")
    monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await workflow._task(rid, task, journal["candidate_commit"], plan, {"specification": workflow.store.get(rid, "clarify")})
    assert workflow.agent.authors == 1 and workflow.store.get(rid, "rounds/T1")["round"] == 1
    monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", lambda *a, **k: pytest.fail("unknown or completed merge repeated"))
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", lambda *a, **k: pytest.fail("new author used JSON application"))
    if not completed:
        for _ in range(2):
            with pytest.raises(AA2Error, match="outcome unknown"):
                await workflow._task(rid, task, journal["candidate_commit"], plan, {"specification": workflow.store.get(rid, "clarify")})
        assert workflow.agent.authors == 1 and workflow.store.get(rid, "rounds/T1")["round"] == 1
    else:
        result = await workflow.start()
        assert result["status"] == "SUCCEEDED" and workflow.agent.authors == 2
        assert workflow.store.get(rid, "rounds/T1")["round"] == 2
        assert workflow.store.get(rid, "rounds/T1_REVISED") is None
    assert calls == [True]
