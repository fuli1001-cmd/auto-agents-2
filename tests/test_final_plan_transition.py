"""A rejected joint child is a frozen unaccepted plan input, not task success."""
import asyncio
import copy
from pathlib import Path

import pytest
from test_dispatched_repair_order import RepairOrderAgent
from test_workflow import engine

from auto_agents_2 import final_plan_transition
from auto_agents_2.candidate_workspace import CandidateRef, current_execution
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import parse_plan
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git


async def stopped_at_input(tmp_path, monkeypatch, *, agent=None, expected_authors=None):
    project = tmp_path / "project"
    project.mkdir()
    request = tmp_path / "request.md"
    request.write_text("Add two numbers")
    agent = agent or RepairOrderAgent()
    workflow = engine(project, agent)
    workflow.sandbox = SandboxRunner(workflow.store.root)
    workflow.verifier.sandbox = workflow.sandbox
    workflow.authoring.agent.sandbox = workflow.sandbox
    reserve = final_plan_transition.reserve
    seen = []

    def stopped(*args, **kwargs):
        result = reserve(*args, **kwargs)
        seen.append(copy.deepcopy(result))
        raise asyncio.CancelledError("Stopped after exact final-plan input CAS")

    monkeypatch.setattr(final_plan_transition, "reserve", stopped)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(str(request))
    rid = workflow.store.current()["id"]
    assert len(seen) == 1 and agent.implementations == (expected_authors or ["P", "C", "C"])
    assert agent.patch_calls == 0
    key, record = seen[0]
    assert record["snapshot"]["accepted"] is False
    assert workflow.store.get(rid, record["joint_owner"])["phase"] == "rejected"
    assert workflow.store.get(rid, record["old_permit"])["phase"] == "completed"
    assert record["permit"] != record["old_permit"]
    source = Path(record["snapshot"]["candidate"]["source"])
    assert (source / "child.py").read_text() == "value = 2\n"
    assert (source / "README.md").is_file()
    assert git(Path(record["integration"]), "rev-parse", "HEAD") == record["base"]
    assert workflow.store.get(rid, "plan_revision/current", {"revision": 1})["revision"] == 1
    assert workflow.store.get(rid, "rounds/P")["round"] == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    return workflow, rid, key, record, reserve, seen


async def test_final_plan_input_restart_reuses_exact_child_without_author_or_acceptance(tmp_path, monkeypatch):
    workflow, rid, key, record, reserve, seen = await stopped_at_input(tmp_path, monkeypatch)
    old_permit = workflow.store.get(rid, record["old_permit"])
    child = Path(record["snapshot"]["candidate"]["source"])
    files = {p: (child / p).read_bytes() for p in ("README.md", "AGENTS.md", "child.py")}
    diagnoses = copy.deepcopy(workflow.agent.diagnoses)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert seen == [(key, record), (key, record)]
    assert workflow.agent.diagnoses == diagnoses
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 0
    assert workflow.store.get(rid, record["old_permit"]) == old_permit
    assert {p: (child / p).read_bytes() for p in files} == files
    assert workflow.store.get(rid, "verify/candidate") is None and workflow.store.get(rid, "readme") is None
    active = workflow.store.get(rid, "recovery/active")
    assert reserve(workflow, rid, active, parse_plan(workflow.store.get(rid, "plan"))) == (key, record)


async def test_final_plan_prepare_reviews_failed_child_without_activating_or_losing_it(tmp_path, monkeypatch):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    prepare = final_plan_transition.prepare
    prepared = []

    async def stop(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        prepared.append(copy.deepcopy(result))
        raise asyncio.CancelledError("Stopped after independent plan preparation")

    monkeypatch.setattr(final_plan_transition, "prepare", stop)
    invoke = workflow.agent.invoke
    views = []

    async def inspect(stage, context, schema, work, run, operation, fresh=False, *, access=None):
        if context.get("plan_patch") or context.get("review_kind") == "plan_patch":
            final = context["retained_candidates"]["final_source"]["state"]
            assert final == record["snapshot"] and final["accepted"] is False
            assert context["final_source_input"]["owner"] == key
            assert str(work) != final["candidate"]["source"]
            assert (work / "child.py").read_text() == "value = (\n"
            assert Path(final["candidate"]["source"], "child.py").read_text() == "value = 2\n"
            assert access.mode == ("candidate_write" if stage == "plan" else "read_only")
            views.append((stage, str(work)))
        return await invoke(stage, context, schema, work, run, operation, fresh, access=access)

    monkeypatch.setattr(workflow.agent, "invoke", inspect)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    assert prepared[0] == prepared[1]
    assert [row[0] for row in views] == ["plan", "review"]
    assert views[0][1] == views[1][1]
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "plan") == record["plan"]
    assert git(Path(record["integration"]), "rev-parse", "HEAD") == record["base"]
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, record["joint_owner"]) == record["guards"][record["joint_owner"]]
    assert workflow.store.get(rid, record["old_permit"]) == record["guards"][record["old_permit"]]
    assert workflow.store.get(rid, "candidate/readme") == record["guards"]["candidate/readme"]
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    journal = workflow.store.get(rid, prepared[0]["journal"])
    assert journal["phase"] == "prepared" and journal["review"]["approved"]
    assert journal["final_source_input"]["snapshot"] == record["snapshot"]


@pytest.mark.parametrize("boundary", [None, "before_activation", "after_activation", "after_ff"])
async def test_bound_final_plan_activation_and_git_resume_keep_child_unaccepted(tmp_path, monkeypatch, boundary):
    from auto_agents_2.workspace import WorkspaceManager
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    active = workflow.store.get(rid, "recovery/active")
    prepared = await final_plan_transition.prepare(
        workflow, rid, active, parse_plan(workflow.store.get(rid, "plan")), key, record)
    owner = WorkspaceManager if boundary == "after_ff" else workflow.store
    name = "verify_stage_checkout" if boundary == "after_ff" else "activate_plan_patch"
    original = getattr(owner, name)

    def interrupt(*args, **kwargs):
        if boundary == "after_activation":
            original(*args, **kwargs)
        raise asyncio.CancelledError("Stopped at final-source-bound plan activation/handoff")

    if boundary:
        monkeypatch.setattr(owner, name, staticmethod(interrupt) if boundary == "after_ff" else interrupt)
        with pytest.raises(asyncio.CancelledError):
            final_plan_transition.activate(workflow, rid, key)
        if boundary == "after_ff":
            assert git(Path(record["integration"]), "rev-parse", "HEAD") == prepared["commit"]
            data = workflow.store.get(rid, "workspace-candidate/" + prepared["candidate"]["id"])
            assert not data.get("handoff_receipt")
        monkeypatch.setattr(owner, name, staticmethod(original) if boundary == "after_ff" else original)
    result = final_plan_transition.activate(workflow, rid, key)
    assert final_plan_transition.activate(workflow, rid, key) == result
    journal = workflow.store.get(rid, prepared["journal"])
    assert journal["handoff_completed"]
    assert workflow.store.get(rid, "plan_revision/current")["revision"] == 2
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    assert workflow.store.get(rid, key) == record
    assert workflow.store.get(rid, record["joint_owner"]) == record["guards"][record["joint_owner"]]
    assert workflow.store.get(rid, record["old_permit"]) == record["guards"][record["old_permit"]]
    child = record["snapshot"]["candidate"]
    assert not workflow.store.get(rid, "workspace-candidate/" + child["id"]).get("acceptance")
    assert Path(child["source"], "child.py").read_text() == "value = 2\n"
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None


async def test_final_plan_followup_binds_failed_child_and_new_plan_without_new_round(tmp_path, monkeypatch):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    prepare = final_plan_transition.prepare
    completed = []

    async def stop(*args, **kwargs):
        await prepare(*args, **kwargs)
        completed.append(await final_plan_transition.reserve_followup(workflow, rid, key))
        raise asyncio.CancelledError("Stopped after the normally running follow-up authorization")

    monkeypatch.setattr(final_plan_transition, "prepare", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    result = completed[0]
    assert await final_plan_transition.reserve_followup(workflow, rid, key) == result
    permit = result["permit_record"]
    assert permit["action"]["task_ids"] == ["C"] and permit["action"]["action"] == "repair"
    assert permit["source_hash"] == record["snapshot"]["source_hash"]
    assert permit["authority_transition"]["after"] == workflow.authority.identity(rid)
    assert permit["phase"] == "reserved" and not permit["outcome"]
    assert workflow.store.get(rid, record["permit"])["outcome"] == {"status": "applied", "plan_revision": 2}
    assert workflow.store.get(rid, record["old_permit"]) == record["guards"][record["old_permit"]]
    assert workflow.store.get(rid, "rounds/C")["round"] == 2 and workflow.store.get(rid, "rounds/P")["round"] == 1
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    assert not workflow.store.get(rid, "workspace-candidate/" + record["snapshot"]["candidate"]["id"]).get("acceptance")


async def test_final_plan_completion_rejects_user_edit_after_completed_git_handoff(tmp_path, monkeypatch):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    active = workflow.store.get(rid, "recovery/active")
    await final_plan_transition.prepare(workflow, rid, active, parse_plan(workflow.store.get(rid, "plan")), key, record)
    final_plan_transition.activate(workflow, rid, key)
    assert workflow.store.get(rid, "plan_revision/pending-handoff") is None
    assert workflow.store.get(rid, key + "/handoff") is None
    path = Path(record["integration"], "child.py")
    path.write_text("Preserve the user's post-handoff edit\n")
    permit = workflow.store.get(rid, record["permit"])
    for _ in range(2):
        with pytest.raises(StateConflict):
            final_plan_transition.complete_plan(workflow, rid, key)
    assert path.read_text() == "Preserve the user's post-handoff edit\n"
    assert workflow.store.get(rid, record["permit"]) == permit
    assert all(workflow.store.get(rid, key + suffix) is None for suffix in ("/handoff", "/followup", "/merge"))
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1


@pytest.mark.parametrize("change", ["upstream_checks", "reopened_descendant"])
async def test_final_plan_cannot_omit_new_obligations_or_invent_readonly_acceptance(tmp_path, monkeypatch, change):
    import sys

    from auto_agents_2.models import Change, Command, ImplementationResult, TaskSpec

    class Agent(RepairOrderAgent):
        async def _respond(self, stage, context, schema, work, *items, **options):
            if stage == "implement" and context["task"]["id"] == "D":
                self.implementations.append("D")
                return ImplementationResult(summary="Dependent marker", changes=[Change(path="dependent.py", content="value = 3\n")])
            result = await super()._respond(stage, context, schema, work, *items, **options)
            if stage == "plan" and context.get("plan_patch"):
                plan = parse_plan(context["plan"])
                affected = next(task for task in plan.tasks if task.id == ("P" if change == "upstream_checks" else "D")).model_copy(deep=True)
                if change == "upstream_checks":
                    affected.checks.append(Command(argv=[sys.executable, "-c", "from parent import value; assert value == 1"], inputs=["parent.py"]))
                else:
                    affected.description += "; implement expanded marker behavior"
                result.upsert_tasks.append(affected)
            elif stage == "plan" and change == "reopened_descendant":
                result.tasks.append(TaskSpec(id="D", origin_id="D", title="Dependent marker", description="Implement marker",
                    requirement_ids=["R1"], depends_on=["C"], allowed_paths=["dependent.py"], acceptance=["marker exists"],
                    checks=[Command(argv=[sys.executable, "-c", "from pathlib import Path; assert Path('dependent.py').is_file()"], inputs=["dependent.py"])]))
            return result

    expected = ["P", "C", "D", "C"] if change == "reopened_descendant" else ["P", "C", "C"]
    workflow, rid, key, record, reserve, _ = await stopped_at_input(
        tmp_path, monkeypatch, agent=Agent(), expected_authors=expected)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    active = workflow.store.get(rid, "recovery/active")
    await final_plan_transition.prepare(workflow, rid, active, parse_plan(workflow.store.get(rid, "plan")), key, record)
    with pytest.raises(StateConflict, match="unsupported affected/reopened"):
        await final_plan_transition.reserve_followup(workflow, rid, key)
    assert workflow.store.get(rid, "plan_revision/current")["revision"] == 2
    assert workflow.agent.implementations == expected and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    assert workflow.store.get(rid, key + "/followup") is None and workflow.store.get(rid, key + "/merge") is None
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None
    assert Path(record["snapshot"]["candidate"]["source"], "child.py").read_text() == "value = 2\n"


async def test_rejected_plan_hands_over_same_failed_source_and_preserves_observation_budget(tmp_path, monkeypatch):
    from evidence_test_fixtures import evidence_review

    from auto_agents_2.candidate_final_recovery import require, scope
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.recovery import FailureRecord
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    respond = workflow.agent._respond

    async def refuse(stage, context, schema, *args, **kwargs):
        if context.get("review_kind") == "plan_patch":
            return evidence_review(context, ReviewResult(approved=False, summary="Independent plan reviewer rejects this amendment"))
        return await respond(stage, context, schema, *args, **kwargs)

    monkeypatch.setattr(workflow.agent, "_respond", refuse)
    reject = final_plan_transition.reject
    seen = []

    def completed(*args, **kwargs):
        result = reject(*args, **kwargs)
        seen.append(result)
        raise asyncio.CancelledError("After source-bound plan rejection publication")

    monkeypatch.setattr(final_plan_transition, "reject", completed)
    old_active = record["guards"]["recovery/active"]
    old_source = workflow.artifacts.json(record["failure"])
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    active = workflow.store.get(rid, "recovery/active")
    failure = FailureRecord.model_validate(active["failure"])
    source = require(workflow, rid, failure)
    assert source["candidate"] == record["snapshot"]["candidate"]
    assert failure.id == old_active["failure"]["id"] and active["attempt"] == old_active["attempt"] + 1
    assert failure.evidence["patch_review"]["approved"] is False
    assert failure.evidence["candidate_final_source"] != record["failure"]
    assert failure.evidence["previous_final_source"] == record["failure"]
    assert workflow.artifacts.json(record["failure"]) == old_source
    assert workflow.store.get(rid, record["old_permit"]) == record["guards"][record["old_permit"]]
    assert workflow.store.get(rid, record["permit"])["outcome"]["status"] == "rejected"
    assert workflow.store.get(rid, "plan") == record["plan"]
    identity = f"{failure.id}/{old_active['attempt']}"
    basis = workflow.store.get(rid, "recovery/patch-progress-basis/" + identity)
    ledger = workflow.store.get(rid, "recovery/no-progress/plan_patch/" + basis)
    assert list(ledger["operations"]) == ["recovery/patch/" + identity]
    with scope(workflow, source):
        context = workflow.recovery_policy.progress.inputs(rid, failure, Path(source["candidate"]["source"]), parse_plan(record["plan"]))
        assert workflow.recovery_policy.progress.basis(context, record["snapshot"]["source_hash"], "plan_patch") == basis

    async def reentered(run, *, final_source=None):
        assert final_source == source and run == rid
        raise asyncio.CancelledError("New observation admitted without replaying author or plan review")

    monkeypatch.setattr(workflow.recovery, "_resume", reentered)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(seen) == 1 and workflow.agent.patch_calls == 1
    assert workflow.agent.implementations == ["P", "C", "C"]
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None


@pytest.mark.parametrize("boundary", ["complete_plan", "reserve_followup", "prepare_merge", "reserve_joint"])
async def test_final_plan_publication_cas_observes_new_answer_inside_transaction(tmp_path, monkeypatch, boundary):
    import sys
    from contextlib import contextmanager
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    connect = workflow.store.connect
    questions, refusals = [], []

    @contextmanager
    def raced():
        caller = sys._getframe(2)
        if not questions and caller.f_code.co_name == boundary and caller.f_code.co_filename.endswith("/final_plan_transition.py"):
            questions.append(None)  # Guard the request/answer's own independent connections.
            question = workflow.store.request(rid, "clarify/concurrent/0", "Changed requirement before CAS", "fixture")
            workflow.store.answer(question["id"], "Preserve this newly submitted answer")
            questions[0] = question["id"]
        with connect() as db:
            yield db

    monkeypatch.setattr(workflow.store, "connect", raced)
    prepare = final_plan_transition.prepare

    async def stop(*args, **kwargs):
        await prepare(*args, **kwargs)
        try:
            await final_plan_transition.reserve_joint(workflow, rid, key)
        except StateConflict as exc:
            refusals.append(str(exc))
            raise asyncio.CancelledError("Observed the authoritative answer at publication CAS") from exc
        raise AssertionError("New answer must prevent stale continuation publication")

    monkeypatch.setattr(final_plan_transition, "prepare", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    assert len(questions) == len(refusals) == 1
    assert workflow.store.question(questions[0])["answer"] == "Preserve this newly submitted answer"
    if boundary == "prepare_merge":
        assert workflow.store.get(rid, key + "/merge")["phase"] == "started"
    elif boundary == "reserve_joint":
        from auto_agents_2.final_task_repair import owner
        assert workflow.store.get(rid, owner(workflow.store.get(rid, "recovery/active"))) is None
    else:
        assert workflow.store.get(rid, key + ("/handoff" if boundary == "complete_plan" else "/followup")) is None
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2
    assert workflow.store.get(rid, "readme") is None and workflow.store.get(rid, "verify/candidate") is None


async def test_prior_published_joint_writer_is_a_genuine_readonly_implementation(tmp_path, monkeypatch):
    import test_final_task_joint as original
    import test_workflow

    from auto_agents_2.final_task_repair import require_retained_implementation
    create, captured = test_workflow.engine, []

    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        captured.append(workflow)
        return workflow

    monkeypatch.setattr(test_workflow, "engine", configured)
    await original.test_joint_final_repair_uses_one_successor_and_does_not_repeat_completed_work(tmp_path, monkeypatch, None)
    workflow = captured[0]
    rid = workflow.store.current()["id"]
    task = parse_plan(workflow.store.get(rid, "plan")).tasks[0]
    saved = workflow.store.get(rid, "develop/task/" + task.id)
    state = workflow.store.get(rid, "task_state/" + task.id)
    assert saved["final_task_repair"]
    guards = {"develop/task/" + task.id: saved, "task_state/" + task.id: state}
    require_retained_implementation(workflow, rid, task, guards, guards)
    prior = workflow.store.get(rid, saved["final_task_repair"])
    workflow.store.checkpoint(rid, saved["final_task_repair"], {**prior, "phase": "rejected"})
    with pytest.raises(StateConflict, match="multi-task acceptance"):
        require_retained_implementation(workflow, rid, task, guards, guards)


@pytest.mark.parametrize("interrupted", [False, True])
async def test_final_plan_private_merge_preserves_failed_files_and_accepted_plan(tmp_path, monkeypatch, interrupted):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    monkeypatch.setattr(final_plan_transition, "reserve", reserve)
    prepare = final_plan_transition.prepare
    merge = workflow.workspaces.merge_candidate_trees
    calls = []
    completed = []

    def actual_merge(*args, **kwargs):
        calls.append(kwargs)
        result = merge(*args, **kwargs)
        if interrupted:
            raise asyncio.CancelledError("Completed private merge before its final-owner consumer checkpoint")
        return result

    monkeypatch.setattr(workflow.workspaces, "merge_candidate_trees", actual_merge)

    async def stop(*args, **kwargs):
        await prepare(*args, **kwargs)
        completed.append(await final_plan_transition.prepare_merge(workflow, rid, key))
        raise asyncio.CancelledError("Stopped after exact private initialization M")

    monkeypatch.setattr(final_plan_transition, "prepare", stop)
    with pytest.raises(asyncio.CancelledError):
        await workflow.start(run_id=rid)
    if interrupted:
        assert not completed and workflow.store.get(rid, key + "/merge")["phase"] == "started"
        completed.append(await final_plan_transition.prepare_merge(workflow, rid, key))
    assert await final_plan_transition.prepare_merge(workflow, rid, key) == completed[0]
    assert calls == [{}]  # Exactly one ordinary unaccepted-baseline merge.
    initialization = completed[0]["initialization"]
    assert initialization["candidate"] == record["snapshot"]["candidate"]
    assert initialization["incoming"] == workflow.store.get(rid, key + "/handoff")["commit"]
    assert not initialization["conflicts"] and "ancestry" not in initialization
    assert git(workflow.project, "show", initialization["tree"] + ":child.py") == "value = 2"
    assert git(workflow.project, "show", initialization["tree"] + ":README.md") == Path(
        record["snapshot"]["candidate"]["source"], "README.md").read_text().strip()
    assert git(workflow.project, "show", initialization["tree"] + ":docs/aa2/plan.md") == Path(
        record["integration"], "docs/aa2/plan.md").read_text().strip()
    assert Path(record["integration"], "child.py").read_text() == "value = (\n"
    assert Path(record["snapshot"]["candidate"]["source"], "child.py").read_text() == "value = 2\n"
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 1
    assert workflow.store.get(rid, "rounds/C")["round"] == 2


@pytest.mark.parametrize("explicit_inputs", [False, True, "nonroot"])
async def test_original_named_task_plan_repair_delivers_from_one_actual_merged_candidate(tmp_path, monkeypatch, explicit_inputs):
    import test_dispatched_repair_order as original
    calls, checks, state = [], [], {}
    create = original.engine

    def configured(*args, **kwargs):
        workflow = create(*args, **kwargs)
        workflow.sandbox = SandboxRunner(workflow.store.root)
        workflow.verifier.sandbox = workflow.sandbox
        workflow.authoring.agent.sandbox = workflow.sandbox
        state["workflow"] = workflow
        respond = workflow.agent._respond

        async def observe(stage, context, schema, work, *items, **options):
            if stage == "implement" and context["task"]["id"] == "C" and workflow.agent.implementations.count("C") == 2:
                assert (work / "child.py").read_text() == "value = 2\n"
                assert (work / "README.md").is_file()
                state["successor"] = str(work)
            if str(work) == state.get("successor"):
                calls.append((stage, context.get("review_kind"), context.get("task", {}).get("id")))
            result = await respond(stage, context, schema, work, *items, **options)
            if explicit_inputs and stage == "plan" and not context.get("plan_patch"):
                result.tasks[0].checks = [command.model_copy(update={"inputs": ["child.py"]})
                                          for command in result.tasks[0].checks]
                if explicit_inputs == "nonroot":
                    import sys

                    from auto_agents_2.models import Command
                    result.tasks[0].allowed_paths.append("checks/runner.txt")
                    result.tasks[0].checks = [Command(argv=[sys.executable, "-c",
                        "from pathlib import Path; [compile(p.read_text(),str(p),'exec') for p in Path('..').glob('*.py')]"],
                        cwd="checks", inputs=["child.py"])]
            if explicit_inputs == "nonroot" and stage == "implement" and context["task"]["id"] == "P":
                from auto_agents_2.models import Change
                result.changes.append(Change(path="checks/runner.txt", content="Controlled command execution directory\n"))
            return result

        monkeypatch.setattr(workflow.agent, "_respond", observe)
        check = workflow._checks

        async def actual_checks(*items, **options):
            binding = current_execution()
            if binding and binding.candidate.source == state.get("successor"):
                checks.append((binding.candidate.id, binding.candidate.source,
                               items[4].id if len(items) > 4 and items[4] else None))
            return await check(*items, **options)

        monkeypatch.setattr(workflow, "_checks", actual_checks)
        return workflow

    monkeypatch.setattr(original, "engine", configured)
    await original.test_real_patch_repair_runs_before_stale_parent_and_delivers(tmp_path)
    assert len([row for row in calls if row[0] == "implement"]) == 1
    assert sorted(row[2] for row in calls if row[1] == "implementation") == ["C", "P"]
    assert len([row for row in calls if row[0] == "verify"]) == 1
    assert {row[2] for row in checks} == {"C", "P", None}
    assert len({row[:2] for row in checks}) == 1
    workflow = state["workflow"]
    rid = workflow.store.current()["id"]
    pending = workflow.store.get(rid, "candidate/readme")
    data = workflow.authoring.candidates.record(CandidateRef.model_validate(pending["candidate"]))
    assert {"formal_checks", "implementation_review", "final_checks", "final_review"} <= data["gates"].keys()
    assert data["spec"]["contracts"]["final_plan_transition"]


@pytest.mark.parametrize("damage", ["source", "permit", "owner", "answer", "budget", "integration"])
async def test_final_plan_input_drift_preserves_reservation_and_never_dispatches(tmp_path, monkeypatch, damage):
    workflow, rid, key, record, reserve, _ = await stopped_at_input(tmp_path, monkeypatch)
    source = Path(record["snapshot"]["candidate"]["source"])
    if damage == "source":
        (source / "child.py").write_text("Preserve this user change\n")
    elif damage in {"permit", "owner"}:
        target = record["permit"] if damage == "permit" else record["joint_owner"]
        value = workflow.store.get(rid, target)
        value["phase"] = "unbound"
        workflow.store.checkpoint(rid, target, value)
    elif damage == "answer":
        question = workflow.store.request(rid, "clarify/concurrent/0", "Changed requirement", "fixture")
        workflow.store.answer(question["id"], "Keep the newly submitted requirement")
    elif damage == "budget":
        value = workflow.store.get(rid, "rounds/C")
        workflow.store.checkpoint(rid, "rounds/C", {**value, "round": value["round"] + 1})
    else:
        (Path(record["integration"]) / "user-notes.txt").write_text("Keep this integration input")
    counters = workflow.store.task_origin_state(rid)
    active = workflow.store.get(rid, "recovery/active")
    for _ in range(2):
        with pytest.raises(StateConflict):
            reserve(workflow, rid, active, parse_plan(workflow.store.get(rid, "plan")))
    assert workflow.store.get(rid, key) == record
    assert workflow.store.task_origin_state(rid) == counters
    assert workflow.agent.implementations == ["P", "C", "C"] and workflow.agent.patch_calls == 0
    assert workflow.store.get(rid, "verify/candidate") is None and workflow.store.get(rid, "readme") is None
    if damage == "source":
        assert (source / "child.py").read_text() == "Preserve this user change\n"
