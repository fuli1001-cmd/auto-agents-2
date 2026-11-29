"""Exercise the CLI and real controller with a local inert native response stream."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from authority_review_fixtures import authority_review
from test_contract_reentry import rollback
from test_ordinary_dispatch import fixture_runtime
from typer.testing import CliRunner

from auto_agents_2 import cli, coverage_rereview, research_rereview
from auto_agents_2.config import ConfigStore
from auto_agents_2.contract_reentry import ACTIVE, state
from auto_agents_2.coverage_rereview import PREFIX
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import IntakeResult, ReviewResult
from auto_agents_2.ordinary_managed_launch import OrdinaryManagedLaunch, controller_lock
from auto_agents_2.requirements import capture
from auto_agents_2.util import digest, file_lock
from auto_agents_2.workspace import WorkspaceManager, git

PARENT = "coverage-review/0"
CHILD = PARENT + "/operator-rereview/1"
SLOT = PREFIX + PARENT
REASON = "Synthetic operator observation of two startup failures and the fixed read-only launcher."


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    async def create(case, *, rebuilding=False):
        project = tmp_path / "synthetic-project"
        project.mkdir()
        (project / "README.md").write_text("Original synthetic material.\n")
        ConfigStore(project).initialize()
        WorkspaceManager(project).initialize()
        git(project, "add", "README.md")
        baseline = git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                       "commit-tree", git(project, "write-tree"), "-m", "Synthetic baseline")
        git(project, "update-ref", "refs/heads/main", baseline)
        engine = WorkflowEngine(project)
        fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case="coverage-rereview-" + case)

        async def preflight(*args, **kwargs):
            return {"ok": True, "fixture": True}

        async def no_storage_change(*args, **kwargs):
            pass

        async def unexpected(*args, **kwargs):
            driver = project.parent / "inert-driver-error"
            pytest.fail(f"Unexpected fallback, verification, or question: {args} "
                        + (driver.read_text() if driver.exists() else ""))

        monkeypatch.setattr(engine.toolchain, "check", preflight)
        monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
        for name in ("_wait_prerequisite", "_ask", "_candidate_environment", "_run_checks"):
            monkeypatch.setattr(engine, name, unexpected)
        for name in ("_legacy_effective", "_ensure_material_read", "_session_overlay"):
            monkeypatch.setattr(engine.agent, name, unexpected)
        monkeypatch.setattr(cli, "WorkflowEngine", lambda *args, **kwargs: engine)
        with monkeypatch.context() as patch:
            if rebuilding:
                execute = engine._execute

                async def start_after_rollback(rid, **options):
                    store = engine.store
                    store.checkpoint(rid, "capture", await capture(store.run(rid)["data"]["source"], engine.artifacts))
                    previous = IntakeResult(summary="Previously accepted fixture requirements", document="Original specification",
                        requirements=[{"id": "R1", "description": "Preserve the committed README",
                                       "acceptance": ["The fixture README remains present"]}], ui_changes=False).model_dump()
                    context, _ = engine.authority.prepare(rid, "coverage_review", {"assessment": previous},
                                                          ReviewResult, project, "fixture-prior-coverage")
                    review = authority_review(context)
                    engine.authority.record(rid, review, context, "fixture-prior-coverage")
                    store.checkpoints(rid, {"clarify": previous, **engine.authority.acceptance(rid, "clarify", previous, review)})
                    rollback(engine, rid, "clarify")
                    assert store.get(rid, ACTIVE)["head"] is None
                    return await execute(rid, **options)

                patch.setattr(engine, "_execute", start_after_rollback)
            session = await engine.start(requirements_text="Preserve the fixture README.", provider="codex")
        assert session["status"] == "PAUSED" and session["data"]["last_error"] == RecoveryPathExhausted.code
        run = session["id"]
        store = engine.store
        old = {}
        for operation in (PARENT, PARENT + "/response-retry/1"):
            claim = store.get(run, "infra/" + operation + "/codex")
            assert claim["pending"]
            for key in ("infra/" + operation + "/codex", "provider-failure/" + claim["attempt"],
                        "provider-cleanup/" + claim["attempt"], "materials/" + operation):
                old[key] = store.get(run, key)
            assert store.get(run, "provider-result/" + operation) is None
        with store.connect() as db:
            for prefix in ("proposal-recovery/", "recovery/permits/", "recovery/cycles/"):
                old.update(store.checkpoint_rows_db(db, run, prefix=prefix))
        old["recovery/path-exhausted"] = store.get(run, "recovery/path-exhausted")
        # Seven retained passes on their own historical inputs and operation.
        old["verify/checks"] = [{"command_hash": digest(["historic", n]), "source_hash": digest("historic source"),
                                 "environment_hash": digest("historic environment"), "exit_code": 0} for n in range(7)]
        store.checkpoint(run, "verify/checks", old["verify/checks"])
        return engine, run, old

    return create


def cli_call(engine, run, command, *args, success=True):
    result = CliRunner().invoke(cli.app, [command, "--project", str(engine.project), "--run", run, *args],
                                terminal_width=500)
    assert result.exit_code == (0 if success else 2), (result.output, result.exception)
    return result.output


async def command(engine, run, name, *args, **kwargs):
    return await asyncio.to_thread(cli_call, engine, run, name, *args, **kwargs)


async def authorize(engine, run):
    quote = json.loads(await command(engine, run, "plan-coverage-rereview", "--reason", REASON))
    args = ("--reason", REASON, "--expected-sha256", quote["plan_sha256"])
    receipt = await command(engine, run, "authorize-coverage-rereview", *args)
    assert json.loads(receipt)["plan"] == quote["plan"]
    assert await command(engine, run, "authorize-coverage-rereview", *args) == receipt
    return args


def launches(engine):
    return (engine.project.parent / "inert-coverage-launches").read_text().splitlines()


def history(engine, run, old, count):
    assert launches(engine) == ["original", "retry", "original"][:count]
    assert {key: engine.store.get(run, key) for key in old} == old
    assert engine.store.get(run, "provider-result/" + PARENT) is None
    assert engine.store.get(run, "provider-result/" + PARENT + "/response-retry/1") is None
    with engine.store.connect() as db:
        rows = engine.store.checkpoint_keys_db(db, run, prefix="infra/")
    assert len(rows) <= 5


def checkpoints(store, run):
    with store.connect() as db:
        return dict(store.checkpoint_rows_db(db, run, prefix=""))


def accepted_rebuild(store, run):
    pending = store.get(run, "candidate/clarify")
    assert pending["phase"] == "accepted"
    accepted = store.get(run, "authority/accepted/clarify")
    head = state(lambda key: store.get(run, key))["receipts"][-1]
    assert head["key"] == store.get(run, ACTIVE)["head"] and head["owner"] == "clarify"
    assert head["document"] == pending["metadata"] == store.get(run, "clarify")
    assert head["review_key"] == accepted["review_key"]
    assert head["review_hash"] == accepted["review_hash"] == digest(pending["review"])
    return {**store.get(run, SLOT + "/spent"), "disposition": "approved", "review_hash": head["review_hash"]}


async def test_rebuilding_acceptance_finishes_atomically(workflow, monkeypatch):
    engine, run, old = await workflow("approval", rebuilding=True)
    store = engine.store
    await authorize(engine, run)
    event = store._event

    def fail_after_acceptance_writes(db, rid, kind, data):
        if kind == "contract.accepted":
            assert store.checkpoint_get_db(db, rid, SLOT + "/finished")["disposition"] == "approved"
            assert store.checkpoint_get_db(db, rid, "clarify") is not None
            raise asyncio.CancelledError
        return event(db, rid, kind, data)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_event", fail_after_acceptance_writes)
        await command(engine, run, "resume")
    assert store.get(run, "clarify") is None and store.get(run, SLOT + "/finished") is None
    assert store.get(run, ACTIVE)["head"] is None
    assert not store.has_event(run, "coverage_rereview.finished")

    await command(engine, run, "resume")
    assert store.get(run, SLOT + "/finished") == accepted_rebuild(store, run)
    assert store.get(run, "candidate/provider_research") is None
    assert "accepted intake is retained" in store.run(run)["data"]["pause_reason"]
    history(engine, run, old, 3)


@pytest.mark.parametrize("case", ["integrated", "completed-correction", "unfinished-correction", "committed", "cleanup", "alias", "authority", "head",
                                  "commit", "cancel", "permit", "config-lock", "controller-lock"])
async def test_reconciles_legacy_rebuilt_acceptance_without_dispatch(workflow, monkeypatch, case):
    engine, run, old = await workflow("approval", rebuilding=True)
    store = engine.store
    accept, plan = store.accept_contract, coverage_rereview._plan

    def legacy_plan(*args, **kwargs):
        quote, review, rows = plan(*args, **kwargs)
        return {**quote, "controller": digest("synthetic pre-fix controller")}, review, rows

    def legacy_accept(rid, owner, document, review, updates, *, publication=None):
        assert publication is not None
        accept(rid, owner, document, review, updates)

    # Preserve the genuine workflow up to contract acceptance. Only the legacy
    # branch's omission of the finish callback and intake pause is reproduced.
    publish = engine._publish_intake

    def legacy_publish(*args, **kwargs):
        try:
            publish(*args, **kwargs)
        except coverage_rereview.Paused as exc:
            assert "accepted intake is retained" in str(exc)
            if case == "committed":
                raise

    with monkeypatch.context() as patch:
        patch.setattr(coverage_rereview, "_plan", legacy_plan)
        await authorize(engine, run)
        patch.setattr(store, "accept_contract", legacy_accept)
        patch.setattr(engine, "_publish_intake", legacy_publish)
        await command(engine, run, "resume")
    expected = accepted_rebuild(store, run)
    assert store.get(run, SLOT + "/finished") is None
    assert store.run(run)["stage"] == "coverage_review"
    pending = store.get(run, "candidate/clarify")
    candidate = store.get(run, "workspace-candidate/" + pending["candidate"]["id"])
    if case == "committed":
        assert candidate["status"] == "COMMITTED"
    else:
        assert candidate["status"] == "INTEGRATED"
        assert "Another invocation cannot run" in store.run(run)["data"]["pause_reason"]
        assert store.get(run, "candidate/provider_research")["spec"]["stage"] == "provider_research"
    history(engine, run, old, 3)

    child = store.get(run, "invocation/" + CHILD)
    if case == "cleanup":
        store.checkpoint(run, "provider-cleanup/" + child["provider_receipt"]["attempt"], None)
    elif case == "alias":
        store.checkpoint(run, "invocation/" + PARENT, None)
    elif case == "authority":
        store.checkpoint(run, "authority/accepted/clarify", None)
    elif case == "head":
        store.checkpoint(run, ACTIVE, {**store.get(run, ACTIVE), "head": None})
    elif case == "commit":
        store.checkpoint(run, "candidate/clarify", {**pending, "commit": pending["base"]})
    elif case == "cancel":
        store.checkpoint(run, "control/cancel", True)
    elif case == "permit":
        store.checkpoint(run, "recovery/permits/synthetic-competitor", {"phase": "started"})

    if case in {"completed-correction", "unfinished-correction"}:
        correction = {"owner": "clarify"}
        if case == "completed-correction":
            correction["completed"] = {"review_key": "historical review", "artifact_hash": digest("former intake")}
        store.checkpoint(run, "authority/correction", correction)

    def forbidden(*args, **kwargs):
        pytest.fail("Accepted reconciliation entered quote replay or workflow execution")

    monkeypatch.setattr(coverage_rereview, "_check_plan", forbidden)
    monkeypatch.setattr(engine, "_execute", forbidden)
    monkeypatch.setattr(engine.sandbox, "confirm_record", forbidden)
    before, before_run, events = checkpoints(store, run), store.run(run), store.events(run)
    repaired = case in {"committed", "integrated", "completed-correction"}
    if case == "config-lock":
        with file_lock(store.root / "config.lock"):
            await command(engine, run, "resume", "--stop-after", "provider_research", success=False)
    elif case == "controller-lock":
        with controller_lock(store.root):
            await command(engine, run, "resume", "--stop-after", "provider_research", success=False)
    else:
        await command(engine, run, "resume", success=repaired)
    if repaired:
        assert checkpoints(store, run) == {**before, SLOT + "/finished": expected}
        assert [(row["kind"], row["data"]) for row in store.events(run, events[-1]["seq"])] == [
            ("coverage_rereview.finished", {"key": SLOT + "/finished"})]
    else:
        assert checkpoints(store, run) == before and store.events(run) == events
    assert store.run(run) == before_run
    history(engine, run, old, 3)


@pytest.mark.parametrize("case", ["approval", "negative", "dispute", "invalid", "checks"])
async def test_cli_consumes_one_genuine_verdict(workflow, case):
    engine, run, old = await workflow(case)
    store = engine.store
    await command(engine, run, "resume")
    assert store.run(run)["data"]["last_error"] == RecoveryPathExhausted.code
    history(engine, run, old, 2)
    await authorize(engine, run)
    assert store.get(run, SLOT + "/spent") is None
    await command(engine, run, "resume")
    assert store.run(run)["status"] == "PAUSED"
    history(engine, run, old, 3)
    spent = store.get(run, SLOT + "/spent")
    assert spent["child"] == CHILD
    claim = store.get(run, "infra/" + CHILD + "/codex")
    assert claim["controller"] == spent["controller"]
    cleanup = store.get(run, "provider-cleanup/" + claim["attempt"])
    assert cleanup["outcome"] == ("error" if case == "invalid" else "success")
    if case == "invalid":
        assert store.get(run, SLOT + "/rejected")["failure"]["kind"] == "provider_failure"
        assert store.get(run, "invocation/" + PARENT) is None
        assert store.get(run, "provider-result/" + CHILD) is None
        await command(engine, run, "resume")
        history(engine, run, old, 3)
    else:
        alias = store.get(run, "invocation/" + PARENT)
        child = store.get(run, "invocation/" + CHILD)
        assert alias == {**child, "recovered_from": CHILD}
        assert store.get(run, "candidate/clarify")["review"] == child["result"]
        assert store.get(run, "authority/reviews/" + digest(child["result"]))["operation"] == PARENT
    assert bool(store.get(run, "clarify")) == (case == "approval")
    assert bool(store.get(run, "authority/accepted/clarify")) == (case == "approval")
    if case == "checks":
        assert store.get(run, SLOT + "/finished") is None
        await command(engine, run, "resume")
        assert "Exact completed proof" in store.run(run)["data"]["pause_reason"]
        history(engine, run, old, 3)
    elif case in {"negative", "dispute", "approval"}:
        assert store.get(run, SLOT + "/finished")["disposition"] == {
            "approval": "approved", "negative": "rejected", "dispute": "disputed"}[case]


@pytest.mark.parametrize("defect", [None, "new_reservation", "missing_authority"])
async def test_research_quiescence_requires_exact_superseded_coverage_attempts(workflow, defect):
    engine, run, old = await workflow("approval")
    await authorize(engine, run)
    await command(engine, run, "resume")
    store = engine.store
    history(engine, run, old, 3)
    assert store.get(run, SLOT + "/finished")["disposition"] == "approved"

    if defect == "new_reservation":
        key = "infra/" + PARENT + "/response-retry/1/codex"
        store.checkpoint(run, key, {**old[key], "attempt": "new-pending-attempt"})
    elif defect == "missing_authority":
        receipt = store.get(run, "authority/accepted/clarify")
        store.invalidate(run, [receipt["review_key"]])

    before, events = checkpoints(store, run), store.events(run)
    with store.connect() as db:
        get = research_rereview._get(store, db, run)
        if defect is None:
            research_rereview._quiescent(engine, db, run, get)
        else:
            with pytest.raises(StateConflict, match="Another managed invocation is unresolved"):
                research_rereview._quiescent(engine, db, run, get)
    assert checkpoints(store, run) == before and store.events(run) == events
    assert launches(engine) == ["original", "retry", "original"]


@pytest.mark.parametrize("boundary", ["spend", "claim", "raw", "normalized", "intake", "forged-alias", "damaged-raw"])
async def test_resume_after_interruption(workflow, monkeypatch, boundary):
    engine, run, old = await workflow("approval")
    store = engine.store
    await authorize(engine, run)
    with monkeypatch.context() as patch:
        if boundary == "spend":
            invoke = engine._invoke_once

            async def stop_at_child(stage, request, schema, work, rid, operation, *args, **kwargs):
                if operation == CHILD:
                    assert store.get(run, SLOT + "/spent")
                    raise asyncio.CancelledError
                return await invoke(stage, request, schema, work, rid, operation, *args, **kwargs)

            patch.setattr(engine, "_invoke_once", stop_at_child)
        elif boundary == "claim":
            claim = OrdinaryManagedLaunch.claim

            def stop_after_claim(self, *args, **kwargs):
                result = claim(self, *args, **kwargs)
                if self.ticket.operation == CHILD:
                    raise asyncio.CancelledError
                return result

            patch.setattr(OrdinaryManagedLaunch, "claim", stop_after_claim)
        elif boundary == "intake":
            def stop_after_review(*args, **kwargs):
                assert store.get(run, "candidate/clarify")["review"]["approved"]
                raise asyncio.CancelledError

            patch.setattr(engine.authoring.candidates, "retain_gate", stop_after_review)
        else:
            checkpoint = store.checkpoints

            def stop_after_publication(rid, values, **options):
                result = checkpoint(rid, values, **options)
                key = "invocation/" + (PARENT if boundary == "normalized" else CHILD)
                if key in values and (boundary == "normalized" or "ordinary_transport" in values[key]):
                    raise asyncio.CancelledError
                return result

            patch.setattr(store, "checkpoints", stop_after_publication)
        await command(engine, run, "resume")
    assert store.get(run, SLOT + "/spent")
    assert store.get(run, "clarify") is None
    if boundary == "forged-alias":
        raw = store.get(run, "invocation/" + CHILD)
        store.checkpoint(run, "invocation/" + PARENT, {**raw, "recovered_from": CHILD})
    if boundary == "damaged-raw":
        raw = store.get(run, "invocation/" + CHILD)
        store.checkpoint(run, "provider-cleanup/" + raw["attempt"], None)
    if boundary == "claim":
        assert store.get(run, "infra/" + CHILD + "/codex")["pending"]
    await command(engine, run, "resume")
    assert bool(store.get(run, "clarify")) == (boundary in {"raw", "normalized", "intake"})
    if boundary in {"spend", "claim", "forged-alias", "damaged-raw"}:
        await command(engine, run, "resume")
    history(engine, run, old, 2 if boundary in {"spend", "claim"} else 3)


@pytest.mark.parametrize("damage", ["stale-digest", "reason", "running", "competing-permit",
                                     "seal", "attachment", "cancel", "old-partial", "wire", "provider"])
async def test_declines_before_child_reservation(workflow, monkeypatch, damage):
    engine, run, old = await workflow("approval")
    store = engine.store
    quote = json.loads(await command(engine, run, "plan-coverage-rereview", "--reason", REASON))
    if damage == "stale-digest":
        await command(engine, run, "authorize-coverage-rereview", "--reason", REASON,
                      "--expected-sha256", "0" * 64, success=False)
    elif damage in {"running", "competing-permit"}:
        if damage == "running":
            store.update(run, status="RUNNING")
        else:
            store.checkpoint(run, "recovery/permits/synthetic-competitor", {"phase": "reserved"})
        await command(engine, run, "authorize-coverage-rereview", "--reason", REASON,
                      "--expected-sha256", quote["plan_sha256"], success=False)
    else:
        args = await authorize(engine, run)
        if damage == "reason":
            await command(engine, run, "authorize-coverage-rereview", "--reason", "Different synthetic attestation",
                          *args[2:], success=False)
        elif damage == "seal":
            work = Path(store.get(run, "candidate/clarify")["candidate"]["source"])
            (work / "README.md").write_text("Altered synthetic sealed source.")
        elif damage == "attachment":
            manifest = old["materials/" + PARENT]["review_inputs"]
            admitted = next(Path(name) for name in manifest["files"] if Path(name).is_relative_to(engine.artifacts.root))
            admitted.chmod(0o640)
        elif damage == "cancel":
            store.checkpoint(run, "control/cancel", True)
        elif damage == "old-partial":
            store.checkpoint(run, "invocation/" + PARENT, {"result": {"approved": True}})
        elif damage == "wire":
            def changed(context, metadata, ref):
                return {**WorkflowEngine._coverage_request(engine, context, metadata, ref), "changed_wire": True}
            monkeypatch.setattr(engine, "_coverage_request", changed)
        if damage != "reason":
            args = ("--provider", "codex") if damage == "provider" else ()
            await command(engine, run, "resume", *args)
            assert store.run(run)["status"] == "PAUSED"
            if damage == "cancel":
                assert store.get(run, "control/cancel") is True
    assert store.get(run, SLOT + "/spent") is None
    assert store.get(run, "clarify") is None
    history(engine, run, old, 2)


async def test_concurrent_authorization_creates_one_slot(workflow):
    from auto_agents_2.coverage_rereview import authorize as record_authorization
    from auto_agents_2.coverage_rereview import prepare
    from auto_agents_2.errors import BusyProject

    engine, run, old = await workflow("approval")
    quote = prepare(engine.project, run, REASON)
    rendezvous = Barrier(2)

    def competing_writer():
        rendezvous.wait()
        try:
            return record_authorization(engine.project, run, REASON, quote["plan_sha256"])
        except BusyProject:
            return None

    with ThreadPoolExecutor(2) as pool:
        first, second = [pool.submit(competing_writer) for _ in range(2)]
        receipts = [result for future in (first, second) if (result := future.result(timeout=15))]
    assert receipts and all(receipt == receipts[0] for receipt in receipts)
    assert sum(event["kind"] == "coverage_rereview.authorized" for event in engine.store.events(run)) == 1
    await command(engine, run, "resume")
    history(engine, run, old, 3)


@pytest.mark.parametrize("proof_state", ["exact", "wrong_command", "stale_after_candidate_commit"])
async def test_reuses_only_exact_completed_intake_proof(workflow, monkeypatch, proof_state):
    from auto_agents_2.candidate_workspace import CandidateRef, execution_scope
    from auto_agents_2.environment import Environment
    from auto_agents_2.evidence import CHECKER_VERSION, input_identity, runtime_configuration
    from auto_agents_2.models import CheckResult, IntakeMetadata
    from auto_agents_2.util import write_json
    from auto_agents_2.workspace import tree_hash

    engine, run, old = await workflow("checks")
    store = engine.store
    pending = store.get(run, "candidate/clarify")
    ref = CandidateRef.model_validate(pending["candidate"])
    work = Path(ref.source)
    prefix = engine.project.parent / "synthetic-environment"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/python").touch()
    environment = Environment(prefix, digest("synthetic environment"), {}, None)
    write_json(prefix / "aa2-ready.json", {"fingerprint": environment.fingerprint,
                                           "integrity": engine.environments.integrity(prefix)})
    assert engine.environments.valid(prefix, environment.fingerprint)
    commands = engine._intake_coverage_commands(IntakeMetadata.model_validate(pending["metadata"]), engine.config.load())
    command_spec, = commands
    candidates = engine.authoring.candidates
    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
    with execution_scope(binding, candidates):
        result = CheckResult(argv=command_spec.argv, cwd=command_spec.cwd, exit_code=0, process_exit_code=0,
            output="Synthetic complete proof", duration=0.1, source_hash=tree_hash(work),
            environment_hash=environment.fingerprint, checker_version=CHECKER_VERSION,
            command_hash=digest(command_spec.model_dump()), input_hash=input_identity(work, command_spec),
            runtime_config_hash=runtime_configuration(work, command_spec, environment))
    batch = "candidate-verification/" + digest([binding.model_dump(), None])
    old[batch] = {"version": 1, "status": "completed", "binding": binding.model_dump(),
                  "checks": [result.model_dump()]}
    if proof_state == "wrong_command":
        old[batch]["checks"][0]["command_hash"] = digest("different command")
    environment_key = "candidate-environment/" + ref.id
    old[environment_key] = {"version": 1, "status": "completed", "input_seal": ref.seal, "final_seal": ref.seal,
                            "plan_hash": engine._coverage_environment_contract(commands),
                            "environment": {"prefix": str(prefix), "fingerprint": environment.fingerprint,
                                            "resolution": {}, "candidate_source": None}}
    store.checkpoints(run, {key: old[key] for key in (batch, environment_key)})
    await authorize(engine, run)
    if proof_state == "stale_after_candidate_commit":
        with monkeypatch.context() as patch:
            def before_publication(*args, **kwargs):
                assert store.get(run, "candidate/clarify")["phase"] == "accepted"
                assert store.get(run, "clarify") is None
                raise asyncio.CancelledError

            patch.setattr(engine, "_publish_intake", before_publication)
            await command(engine, run, "resume")
        (prefix / "aa2-ready.json").unlink()
    await command(engine, run, "resume")
    complete = proof_state == "exact"
    assert bool(store.get(run, "clarify")) is complete
    await command(engine, run, "resume")
    assert ("Separate no-change certification" if complete else "Exact completed proof") in store.run(run)["data"]["pause_reason"]
    assert store.get(run, "candidate/readme") is None
    assert store.get(run, "coverage_checks") is None
    history(engine, run, old, 3)


async def test_changed_prepared_prompt_spends_without_launch(workflow, monkeypatch):
    engine, run, old = await workflow("approval")
    await authorize(engine, run)
    compile_prompt = engine.agent.compiler.compile

    def changed(*args, **kwargs):
        prompt, family = compile_prompt(*args, **kwargs)
        return prompt + "\nSynthetic pre-spawn drift.", family

    monkeypatch.setattr(engine.agent.compiler, "compile", changed)
    await command(engine, run, "resume")
    assert "match the quoted delivery" in engine.store.run(run)["data"]["pause_reason"]
    assert engine.store.get(run, SLOT + "/spent")
    assert engine.store.get(run, "infra/" + CHILD + "/codex") is None
    await command(engine, run, "resume")
    history(engine, run, old, 2)


async def test_cancellation_after_startup_revalidation_is_preserved(workflow, monkeypatch):
    engine, run, old = await workflow("approval")
    await authorize(engine, run)
    store = engine.store
    reap = engine.sandbox.reap_orphans

    def cancel_after_revalidation():
        reap()
        store.checkpoint(run, "control/cancel", True)

    monkeypatch.setattr(engine.sandbox, "reap_orphans", cancel_after_revalidation)
    await command(engine, run, "resume")
    assert store.get(run, "control/cancel") is True
    assert store.get(run, SLOT + "/spent") is None
    history(engine, run, old, 2)


async def test_missing_original_presentation_after_spend_is_never_regenerated(workflow, monkeypatch):
    engine, run, old = await workflow("approval")
    await authorize(engine, run)
    store = engine.store
    key = store.get(run, SLOT + "/authorized")["plan"]["presentation"]
    call = engine.agent._call_with_materials

    async def discard_frozen(effective, stage, context, schema, work, rid, operation, *args, **kwargs):
        if operation == CHILD:
            store.checkpoint(run, key, None)
        return await call(effective, stage, context, schema, work, rid, operation, *args, **kwargs)

    monkeypatch.setattr(engine.agent, "_call_with_materials", discard_frozen)
    await command(engine, run, "resume")
    assert store.get(run, SLOT + "/spent")
    assert store.get(run, key) is None
    assert store.get(run, "infra/" + CHILD + "/codex") is None
    await command(engine, run, "resume")
    history(engine, run, old, 2)
