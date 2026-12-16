"""Recovery quotes and resumes a retained mode mismatch through AA2's controller."""
import asyncio
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_intake import setup
from typer.testing import CliRunner

from auto_agents_2 import clarify_anchor_recovery as recovery
from auto_agents_2.candidate_workspace import CandidateRef, CandidateSpec
from auto_agents_2.cli import app
from auto_agents_2.errors import BusyProject, PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.ordinary_managed_launch import controller_lock
from auto_agents_2.review_authority import VERSION
from auto_agents_2.sandbox import process_start
from auto_agents_2.skill_candidates import ANCHOR_MODE_MISMATCH, INITIALIZATION_UNKNOWN
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.util import digest, file_lock, write_json
from auto_agents_2.workspace import git


class Interrupted(BaseException):
    pass


def cli(wait, command, *args):
    options = ["--project", str(wait.workflow.project), "--run", wait.rid]
    if command != "resume":
        options.extend(["--question", wait.question["id"]])
    return CliRunner().invoke(app, [command, *options, *args])


async def pause_wait(workflow, rid):
    async def operator(question):
        pytest.fail("Anchor recovery requires an explicit operator command")

    workflow.question_handler = operator
    result = await workflow.start(run_id=rid, stop_after="provider_research")
    assert result["status"] == "PAUSED" and result["data"]["last_error"] == "RECOVERY_STOPPED"
    fault = workflow.store.get(rid, "recovery/current-fault")
    identity = digest([fault["reason_code"], fault["phase"], fault["human_requirement"]])
    question, = [row for row in workflow.store.pending(rid) if row["artifact_hash"] == identity]
    return question


def write_snapshot(wait):
    """Exact controller wire bytes and on-disk predecessor and coverage snapshots."""
    with wait.store.connect() as db:
        keys = wait.store.checkpoint_keys_db(db, wait.rid)
        rows = {key: wait.store.checkpoint_wire_sha256_db(db, wait.rid, key)
                for key in keys if (key in wait.old_keys or key.endswith(wait.cid)
                                    or key.startswith(f"skills/anchor/{wait.cid}/"))}
        resources = db.execute("SELECT * FROM resources WHERE path LIKE ? OR path LIKE ? ORDER BY path",
                               (str(wait.source.parent) + "%", str(wait.control) + "%")).fetchall()
        holds = db.execute("SELECT * FROM resource_holds WHERE path LIKE ? OR path LIKE ? ORDER BY path",
                           (str(wait.source.parent) + "%", str(wait.control) + "%")).fetchall()
    paths = [wait.source.parent, wait.control, *wait.source.parent.rglob("*"), *wait.control.rglob("*")]
    files = {path: (path.stat().st_ino, path.stat().st_mode, path.read_bytes() if path.is_file() else None)
             for path in paths}
    return rows, [tuple(row) for row in resources], [tuple(row) for row in holds], files


@pytest.fixture
async def waiting(tmp_path, monkeypatch, request):
    scenario = getattr(request, "param", "default")
    historical_coverage = scenario == "coverage"
    workflow, rid, work, context, agent = setup(tmp_path, satisfied=historical_coverage)
    store = workflow.store
    store.invalidate(rid, ["plan"])
    config = workflow.config.load()
    service = SkillPolicyService(store)
    (workflow.project / "README.md").write_text("Fixture original skill policy inputs\n")
    head = workflow.workspaces.checkpoint(workflow.project, f"refs/aa2/{rid}/policy-fixture", "fixture policy inputs")
    target = git(workflow.project, "branch", "--show-current")
    origin = service.bind_observed_origin(rid, workflow.project, head, target=target)
    policy = service.freeze_once(rid, head, {}, {}, origin_worktree_ref=origin, package_paths=[])
    captured = store.get(rid, "capture")
    store.checkpoints(rid, {"baseline": git(work, "rev-parse", "HEAD"),
                            "capture": {**captured, "hash": captured["artifact"]["hash"]},
                            "authority/protocol": VERSION, "rounds/T1": {"round": 7},
                            "recovery/permits/historical": {"phase": "completed", "actor": "human"}})

    # A real earlier candidate owns seven independent observations on its own seal.
    invoke = agent.invoke

    async def with_checks(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        if args[0] == "clarify" and agent.satisfied:
            command, = result.verification
            result.verification = [command.model_copy(update={"timeout": 200 + index}) for index in range(7)]
        return result

    agent.invoke = with_checks
    historical = await workflow._candidate_intake(rid, work, context)
    review = await workflow._candidate_intake_review(rid, historical, context, 0)
    assert review.approved
    accepted = store.get(rid, recovery.OWNER)
    coverage = accepted.get("coverage_execution")
    if historical_coverage:
        assert len(coverage["checks"]) == 7 and all(row["exit_code"] == 0 for row in coverage["checks"])
    ref = CandidateRef.model_validate(accepted["candidate"])
    history_key = recovery.OWNER + "-history/" + digest(accepted)
    store.checkpoints(rid, {recovery.OWNER: None, history_key: accepted,
                           **({"coverage_checks": coverage["checks"]} if historical_coverage else {})})
    with store.connect() as db:
        historical_keys = {key for key in store.checkpoint_keys_db(db, rid) if key == history_key
            or key.startswith(("authority/reviews/", "authoring/", "coverage_checks", "skills/", "invocation/",
                               "candidate-cleanup/", "workspace-candidate/", "recovery/permits/", "rounds/"))}
    agent.satisfied = False
    agent.calls.clear()
    mkdir = os.mkdir

    target = "skills" if scenario == "receipt-prefix" else ".agents"

    def fail_exact_anchor(path, mode=0o777, *, dir_fd=None):
        return mkdir(path, 0o700 if path == target and dir_fd is not None else mode, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "mkdir", fail_exact_anchor)
        question = await pause_wait(workflow, rid)
    owner = store.get(rid, recovery.OWNER)
    assert store.get(rid, "recovery/current-fault")["human_requirement"]["reason"] == ANCHOR_MODE_MISMATCH
    assert owner["spec"]["generation"] == 2 and owner["spec"]["contracts"]["task_skill_policy"] == policy["hash"]
    assert owner["spec"]["sensitive_paths"] == config.sensitive_paths and not agent.calls
    with store.connect() as db:
        guard = "skills/candidate-reservation/" + digest(["clarify", 2])
        cid = store.checkpoint_get_db(db, rid, guard)["candidate"]
        spec = CandidateSpec.model_validate(owner["spec"])
        slot, _, _, _ = recovery.reservation_inputs(spec, owner["base"], None, None, None)
    source = store.root / "candidates" / rid / cid / "source"
    control = store.root / "candidate-control" / rid / cid
    anchor = source / (".agents/skills" if scenario == "receipt-prefix" else ".agents")
    assert anchor.stat().st_mode & 0o777 == 0o700
    return SimpleNamespace(workflow=workflow, rid=rid, store=store, agent=agent, owner=owner, question=question,
        cid=cid, source=source, control=control, work=work, old=ref, coverage=coverage,
        old_keys=historical_keys | {guard, slot})


def quote(wait):
    result = cli(wait, "plan-clarify-anchor-recovery")
    assert result.exit_code == 0, (result.output, result.exception)
    result = json.loads(result.output)
    assert result["status"] == "eligible" and digest(result["plan"]) == result["plan_sha256"]
    assert result["plan"]["predecessor"] == wait.cid
    return result


def apply(wait, approval):
    return cli(wait, "recover-clarify-anchor", "--expected-sha256", approval)


def permit_rows(wait):
    with wait.store.connect() as db:
        return wait.store.checkpoint_rows_db(db, wait.rid, prefix=recovery.PREFIX)


@pytest.mark.parametrize("waiting", ["coverage"], indirect=True)
async def test_native_recovery_retains_predecessor_and_coverage_and_resumes_through_review(waiting, monkeypatch):
    wait = waiting
    before = write_snapshot(wait)
    sequence = wait.store.get(wait.rid, recovery.SEQUENCE)
    with pytest.raises(StateConflict, match="initialization_unknown"):
        wait.workflow.authoring.candidates.create(CandidateSpec.model_validate(wait.owner["spec"]), wait.owner["base"])
    previous = wait.question
    wait.store.answer(previous["id"], "y")
    wait.question = await pause_wait(wait.workflow, wait.rid)
    assert wait.store.question(previous["id"])["answer"] == "y"
    assert wait.store.get(wait.rid, "recovery/current-fault")["human_requirement"]["reason"] == INITIALIZATION_UNKNOWN
    assert wait.store.get(wait.rid, recovery.SEQUENCE) == sequence and write_snapshot(wait) == before

    plan = quote(wait)
    result = apply(wait, plan["plan_sha256"])
    assert result.exit_code == 0, (result.output, result.exception)
    receipt = json.loads(result.output)
    assert receipt["status"] == "authorized" and receipt["successor"] not in {wait.cid, wait.old.id}
    assert receipt["generation"] == sequence + 1 and len(permit_rows(wait)) == 2 and not wait.agent.calls
    assert wait.store.question(wait.question["id"]) == {**wait.question, "superseded": 1}
    assert wait.store.get(wait.rid, "prerequisite/" + wait.question["artifact_hash"]) is None
    assert wait.store.get(wait.rid, recovery.OWNER + "-history/" + digest(wait.owner)) == wait.owner
    assert write_snapshot(wait) == before

    def engine(project, **kwargs):
        assert project == wait.workflow.project
        return wait.workflow

    async def stop_after_clarification(*args, **kwargs):
        assert wait.store.get(wait.rid, "authority/accepted/clarify")
        assert wait.store.get(wait.rid, recovery.OWNER)["integrated"]
        raise asyncio.CancelledError

    monkeypatch.setattr("auto_agents_2.cli.WorkflowEngine", engine)
    monkeypatch.setattr(wait.workflow, "_candidate_research", stop_after_clarification)
    result = await asyncio.to_thread(cli, wait, "resume", "--stop-after", "provider_research")
    assert result.exit_code == 0, (result.output, result.exception)
    current = wait.store.get(wait.rid, recovery.OWNER)
    new_ref = CandidateRef.model_validate(current["candidate"])
    assert new_ref.id == receipt["successor"] and new_ref.seal != wait.old.seal
    assert current["review"]["approved"] and current["phase"] == "accepted"
    assert "coverage_execution" not in current
    assert [(stage, mode, path) for stage, mode, path in wait.agent.calls] == [
        ("clarify", "candidate_write", Path(new_ref.source)), ("coverage_review", "read_only", Path(new_ref.source))]
    review = wait.store.get(wait.rid, "invocation/coverage-review/2")
    assert review["result"]["approved"]
    assert wait.store.get(wait.rid, "coverage_checks") == wait.coverage["checks"]
    assert write_snapshot(wait) == before and len(permit_rows(wait)) == 3
    assert json.loads(apply(wait, plan["plan_sha256"]).output) == receipt


@pytest.mark.parametrize("waiting", ["receipt-prefix"], indirect=True)
async def test_replay_question_preserves_completed_anchors_and_retires_its_stale_original_wait(waiting):
    wait = waiting
    original = wait.question
    wait.question = await pause_wait(wait.workflow, wait.rid)
    assert len(wait.store.pending(wait.rid)) == 2
    with pytest.raises(StateConflict, match="question"):
        recovery.prepare(wait.workflow.project, wait.rid, original["id"])
    before = write_snapshot(wait)
    result = apply(wait, quote(wait)["plan_sha256"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert wait.store.question(original["id"]) == {**original, "superseded": 1}
    assert not wait.store.pending(wait.rid) and write_snapshot(wait) == before


@pytest.mark.parametrize("damage", ["stale_digest", "denied_answer", "policy", "native_refusal", "unexpected_file", "symlink",
    "writer", "invoking", "running_process", "mode", "ref", "authority", "baseline", "occupation"])
async def test_refuses_inexact_or_contested_authorization(waiting, damage):
    wait = waiting
    approval = quote(wait)["plan_sha256"]
    if damage == "stale_digest":
        approval = "0" * 64
    elif damage == "denied_answer":
        wait.store.answer(wait.question["id"], "n")
    elif damage == "policy":
        wait.store.checkpoint(wait.rid, "recovery/output-limit-once", {"state": "stopped"})
    elif damage == "native_refusal":
        ref = wait.workflow.artifacts.put({"run_id": wait.rid, "attempt": "fixture", "terminal_failures": [],
            "last_terminal": {"denied_actions_present": True}}, "provider_failure")
        wait.store.checkpoint(wait.rid, "provider-failure/fixture", ref)
    elif damage == "unexpected_file":
        (wait.source / ".agents/extra.txt").write_text("unexplained partial file")
    elif damage == "symlink":
        (wait.source / "app.py").unlink()
        (wait.source / "app.py").symlink_to(wait.work / "app.py")
    elif damage == "writer":
        key = "workspace-candidate/" + wait.cid
        wait.store.checkpoint(wait.rid, key, {**wait.store.get(wait.rid, key), "writer": {"status": "running"}})
    elif damage == "invoking":
        wait.store.checkpoint(wait.rid, "infra/clarify/workspace/2/codex", {"status": "invoking"})
    elif damage == "running_process":
        path = wait.store.root / "processes/process_fixture.json"
        path.parent.mkdir(exist_ok=True)
        write_json(path, {"version": 3, "status": "running", "cwd": str(wait.source), "paths": [str(wait.source)],
                          "pid": os.getpid(), "start": process_start(os.getpid())})
    elif damage == "mode":
        (wait.source / ".agents").chmod(0o755)
    elif damage == "ref":
        git(wait.workflow.project, "update-ref", f"refs/aa2/{wait.rid}/candidates/{wait.cid}", wait.owner["base"])
    elif damage == "authority":
        wait.store.checkpoint(wait.rid, "clarify_context", {"changed": True})
    elif damage == "baseline":
        (wait.work / "app.py").write_text("changed after quote\n")
    else:
        wait.store.checkpoint(wait.rid, "skills/candidate-reservation/" + digest(["clarify", 3]), {"occupied": True})
    result = apply(wait, approval)
    assert result.exit_code == 2, (damage, result.output, result.exception)
    assert wait.store.get(wait.rid, recovery.OWNER) == wait.owner and not wait.agent.calls
    assert wait.store.get(wait.rid, recovery.SEQUENCE) == 2 and not permit_rows(wait)


async def test_controller_lock_and_competing_claims_publish_one_successor(waiting):
    wait = waiting
    approval = quote(wait)["plan_sha256"]
    args = wait.workflow.project, wait.rid, wait.question["id"], approval
    with file_lock(wait.store.root / "controller.lock"):
        with pytest.raises(BusyProject):
            recovery.recover(*args)
    barrier = threading.Barrier(2)

    def compete():
        barrier.wait(timeout=10)
        try:
            return recovery.recover(*args)
        except BusyProject:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: compete(), range(2)))
    receipt = recovery.recover(*args)
    assert any(rows) and all(row is None or row == receipt for row in rows)
    assert wait.store.get(wait.rid, recovery.SEQUENCE) == 3 and len(permit_rows(wait)) == 2
    with wait.store.connect() as db:
        assert len(wait.store.checkpoint_rows_db(db, wait.rid, prefix="skills/candidate-slot/")) == 3


async def test_publication_rollback_and_post_commit_replay(waiting, monkeypatch):
    wait = waiting
    approval = quote(wait)["plan_sha256"]
    args = wait.workflow.project, wait.rid, wait.question["id"], approval
    event = recovery.Store._event
    with monkeypatch.context() as patch:
        def fail_before_commit(self, db, rid, kind, body):
            if kind == "clarification.anchor_successor_authorized":
                raise Interrupted
            return event(self, db, rid, kind, body)
        patch.setattr(recovery.Store, "_event", fail_before_commit)
        with pytest.raises(Interrupted):
            recovery.recover(*args)
    assert not permit_rows(wait) and wait.store.question(wait.question["id"]) == wait.question
    assert wait.store.get(wait.rid, recovery.OWNER) == wait.owner

    with monkeypatch.context() as patch:
        # Disconnect after the publication commits, before the receipt reaches the operator.
        store_connect = recovery.Store.connect
        from contextlib import contextmanager

        @contextmanager
        def disconnect_after_commit(self):
            with store_connect(self) as db:
                yield db
            if not self.readonly:
                with store_connect(self) as db:
                    if self.checkpoint_get_db(db, wait.rid, recovery._permit_key(wait.question["id"])):
                        raise Interrupted

        patch.setattr(recovery.Store, "connect", disconnect_after_commit)
        with pytest.raises(Interrupted):
            recovery.recover(*args)
    receipt = recovery.recover(*args)
    assert receipt["generation"] == 3 and wait.store.get(wait.rid, recovery.SEQUENCE) == 3
    assert len(permit_rows(wait)) == 2 and wait.store.question(wait.question["id"])["superseded"] == 1


async def test_materialization_claim_requires_controller_and_survives_interruption(waiting, monkeypatch):
    wait = waiting
    approval = quote(wait)["plan_sha256"]
    result = apply(wait, approval)
    assert result.exit_code == 0, (result.output, result.exception)
    pending = wait.store.get(wait.rid, recovery.OWNER)
    spec = CandidateSpec.model_validate(pending["spec"])
    candidates = wait.workflow.authoring.candidates
    with pytest.raises(PolicyViolation, match="controller lock"):
        candidates.create(spec, pending["base"])
    assert len(permit_rows(wait)) == 2

    def interrupt(*args, **kwargs):
        raise Interrupted

    with controller_lock(wait.store.root), monkeypatch.context() as patch:
        patch.setattr(candidates.resources, "register", interrupt)
        with pytest.raises(Interrupted):
            candidates.create(spec, pending["base"])
        with pytest.raises(StateConflict, match="initialization_unknown"):
            candidates.create(spec, pending["base"])
    assert len(permit_rows(wait)) == 3 and wait.store.get(wait.rid, recovery.SEQUENCE) == spec.generation
    assert apply(wait, approval).output == result.output
