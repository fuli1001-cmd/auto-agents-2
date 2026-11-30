import asyncio
from pathlib import Path

import httpx
import pytest
from test_ordinary_dispatch import fixture_runtime

from auto_agents_2 import provider_cleanup
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import Replan, WorkflowEngine
from auto_agents_2.faults import StateConflict
from auto_agents_2.util import digest
from auto_agents_2.workspace import WorkspaceManager, git


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    project = tmp_path / "architecture"
    project.mkdir()
    (project / "README.md").write_text("Offline baseline.")
    ConfigStore(project).initialize()
    git(project, "init", "-b", "main")
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Offline fixture")
    engine = WorkflowEngine(project)
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case="design-replan")

    async def preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def no_storage_change(*args, **kwargs):
        pass

    async def stop_at_plan(*args, **kwargs):
        raise asyncio.CancelledError("Architecture accepted")

    async def prerequisite(run, error):
        driver = tmp_path / "inert-driver-error"
        pytest.fail(f"Unexpected prerequisite: {error}\n{driver.read_text() if driver.exists() else ''}")

    async def forbidden(*args, **kwargs):
        pytest.fail("Offline architecture fixture attempted a question or external request")

    def legacy(*args, **kwargs):
        pytest.fail("Offline architecture fixture entered legacy native dispatch")

    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(engine, "_wait_prerequisite", prerequisite)
    monkeypatch.setattr(engine, "_ask", forbidden)
    monkeypatch.setattr(engine, "_candidate_plan", stop_at_plan)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    for name in ("_legacy_effective", "_session_overlay", "_ensure_material_read"):
        monkeypatch.setattr(engine.agent, name, legacy)
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", legacy)
    return engine


def start(workflow):
    return workflow.start(requirements_text="Preserve the committed README.", provider="codex")


def rows(workflow, prefix):
    run = workflow.store.current()["id"]
    with workflow.store.connect() as db:
        return dict(workflow.store.checkpoint_rows_db(db, run, prefix=prefix))


def decision_starts(workflow):
    run = workflow.store.current()["id"]
    return [row["data"] for row in workflow.store.events(run)
            if row["kind"] == "agent.started" and row["data"].get("stage") == "decision"]


@pytest.mark.parametrize("interrupt", [None, "managed", "decision", "missing-cleanup", "missing-rule"],
                         ids=["normal", "raw-result", "settled-result", "lost-managed-cleanup", "lost-rule-receipt"])
async def test_native_architecture_return_from_new_rejection(workflow, monkeypatch, interrupt):
    store = workflow.store
    commit, apply = store.checkpoints, store.apply_decision

    def stop_after_managed_result(run, values, **kwargs):
        commit(run, values, **kwargs)
        if any(key.startswith("provider-result/decisions/requests/") for key in values):
            raise asyncio.CancelledError("Managed architecture decision saved")

    def stop_before_apply(run, receipt, request, result, actor, *args, **kwargs):
        if actor == "agent":
            raise asyncio.CancelledError("Managed architecture decision saved")
        return apply(run, receipt, request, result, actor, *args, **kwargs)

    if interrupt:
        with monkeypatch.context() as pause:
            if interrupt in {"managed", "missing-cleanup", "missing-rule"}:
                pause.setattr(store, "checkpoints", stop_after_managed_result)
            else:
                pause.setattr(store, "apply_decision", stop_before_apply)
            with pytest.raises(asyncio.CancelledError, match="Managed architecture decision saved"):
                await start(workflow)
        paused = store.current()
        assert paused["data"]["replans"] == 1 and len(decision_starts(workflow)) == 1
        assert [value["actor"] for value in rows(workflow, "recovery/permits/").values()] == ["rule"]
        if interrupt in {"missing-cleanup", "missing-rule"}:
            if interrupt == "missing-cleanup":
                attempt = decision_starts(workflow)[0]["attempt"]
                key, diagnostic = "provider-cleanup/" + attempt, "cleanup_unproven"
            else:
                key, = rows(workflow, "recovery/rules/")
                diagnostic = "Pinned architecture decision routing changed"
            store.invalidate(paused["id"], [key])

            async def missing_evidence(run, error):
                assert isinstance(error, StateConflict) and diagnostic in str(error)
                raise asyncio.CancelledError("Missing managed evidence")

            monkeypatch.setattr(workflow, "_wait_prerequisite", missing_evidence)
            with pytest.raises(asyncio.CancelledError, match="Missing managed evidence"):
                await workflow.start(run_id=paused["id"], provider="codex")
            assert len(decision_starts(workflow)) == 1 and store.current()["data"]["replans"] == 1
            assert [value["actor"] for value in rows(workflow, "recovery/permits/").values()] == ["rule"]
            assert store.get(paused["id"], "design") is None
            return
        revision = workflow.config.load().config_revision
        if interrupt == "decision":
            pending = store.get(paused["id"], "replanning/pending")
            path = Path(pending["design_rejection"]["integration"]["path"]) / "README.md"
            original = path.read_bytes()

            def drift_at_apply(run, receipt, request, result, actor, *args, **kwargs):
                assert actor == "agent"
                path.write_bytes(original + b"Retained user edit.")
                try:
                    with pytest.raises(StateConflict, match="integration source changed"):
                        apply(run, receipt, request, result, actor, *args, **kwargs)
                finally:
                    path.write_bytes(original)
                assert not store.get(run, receipt) and store.run(run)["data"]["replans"] == 1
                return apply(run, receipt, request, result, actor, *args, **kwargs)

            monkeypatch.setattr(store, "apply_decision", drift_at_apply)
        with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
            await workflow.start(run_id=paused["id"], provider="codex")
        assert workflow.config.load().config_revision == revision + 1
    else:
        with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
            await start(workflow)

    run = store.current()
    rid = run["id"]
    assert run["data"]["replans"] == 2 and store.get(rid, "replanning/pending") is None
    assert (workflow.project.parent / "inert-design-reviews").read_text().splitlines() == [
        "Architecture 1", "Architecture 2", "Architecture 3"]
    assert store.get(rid, "candidate/design")["review"]["approved"] is True
    assert store.get(rid, "authority/accepted/design") and store.get(rid, "design")
    history = store.get(rid, "recovery/gate-history/1")
    pending = history["pending"]
    rejected = history["checkpoints"]["candidate/design"]
    assert pending["design_rejection"]["phase"] == digest(rejected)
    assert rejected["review"]["approved"] is False
    assert store.get(rid, pending["permit"])["actor"] == "agent"
    assert store.get(rid, pending["permit"])["outcome"] == {"status": "gate_reset", "stage": "design"}
    (key, decision), = rows(workflow, "decisions/requests/").items()
    assert key.endswith(digest(decision["request"])) and decision["attempts"] == 1
    operation = key + "/1"
    invocation = store.get(rid, "invocation/" + operation)
    result = store.get(rid, "provider-result/" + operation)
    claim = store.get(rid, "infra/" + operation + "/codex")
    cleanup = store.get(rid, "provider-cleanup/" + claim["attempt"])
    issued = claim["issuance"]
    assert claim["role"] == "read_only" and claim["status"] == "completed"
    assert issued["selection"] == workflow.config.resolve_ordinary("decision")["fingerprint"]
    assert issued["engine_identity"] == invocation["identity"] != issued["transport_identity"]
    assert issued["transport_identity"] == cleanup["input_identity"] == invocation["provider_receipt"]["identity"]
    assert invocation["candidate_seal"] == rejected["candidate"]["seal"]
    assert claim["attempt"] == result["attempt"] == cleanup["attempt"]
    assert cleanup["outcome"] == "success" and not Path(cleanup["supervisor"]).exists()
    assert workflow.artifacts.json(result["artifact"]) == decision["result"]
    assert [event["attempt"] for event in decision_starts(workflow)] == [claim["attempt"]]
    if interrupt:
        assert issued["revision"] == revision


@pytest.mark.parametrize("mode", ["terminal-error", "unverified-pending", "before-fallback"])
async def test_native_architecture_decision_error_keeps_reserved_attempt(workflow, monkeypatch, mode):
    store = workflow.store
    (workflow.project.parent / "inert-design-decision-error").touch()
    verified = mode != "unverified-pending"
    before_fallback = mode == "before-fallback"
    checkpoint = store.checkpoint
    retain = provider_cleanup.retain
    questions, interrupted_fallbacks = [], []

    def stop_before_fallback(run, key, value):
        if key.startswith("decisions/requests/") and value.get("fallback"):
            interrupted_fallbacks.append(value)
            raise asyncio.CancelledError("Before fallback checkpoint")
        return checkpoint(run, key, value)

    def retain_other_cleanup(store, run, attempt, **inputs):
        if inputs["stage"] != "decision":
            return retain(store, run, attempt, **inputs)

    async def blocked(run, error):
        assert isinstance(error, StateConflict)
        assert any(reason in str(error) for reason in ("cleanup_unproven", "occupied without a verified result"))
        raise asyncio.CancelledError("Unverified decision attempt")

    async def pause(question):
        assert question["key"].startswith("recovery-cycle/") and "ProviderError" in question["prompt"]
        questions.append(question)
        raise asyncio.CancelledError("Original human recovery")

    if verified:
        monkeypatch.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
        monkeypatch.setattr(workflow, "question_handler", pause)
    else:
        monkeypatch.setattr(provider_cleanup, "retain", retain_other_cleanup)
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)

    boundary = "Original human recovery" if verified else "Unverified decision attempt"
    with monkeypatch.context() as interruption:
        if before_fallback:
            interruption.setattr(store, "checkpoint", stop_before_fallback)
        with pytest.raises(asyncio.CancelledError, match="Before fallback checkpoint" if before_fallback else boundary):
            await start(workflow)
    run = store.current()
    rid = run["id"]
    pending = store.get(rid, "replanning/pending")
    history = rows(workflow, "recovery/gate-history/")
    permits = rows(workflow, "recovery/permits/")
    assert run["data"]["replans"] == 1 and not pending["granted"]
    assert [permit["actor"] for permit in permits.values()] == ["rule"]
    (key, decision), = rows(workflow, "decisions/requests/").items()
    assert decision["attempts"] == 1 and decision["pending"] is True
    operation = key + "/1"
    claims = rows(workflow, "infra/" + key + "/")
    (claim_key, claim), = claims.items()
    assert claim_key == "infra/" + operation + "/codex"
    assert claim["status"] == "reserved" and claim["pending"] is True
    assert not rows(workflow, "invocation/" + key) and not rows(workflow, "provider-result/" + key)
    assert [event["attempt"] for event in decision_starts(workflow)] == [claim["attempt"]]
    cleanup = store.get(rid, "provider-cleanup/" + claim["attempt"])
    assert not Path(claim["process_record"]).exists()
    if verified:
        assert cleanup["outcome"] == "error" and cleanup["supervisor"] == claim["process_record"]
        assert cleanup["input_identity"] == claim["issuance"]["transport_identity"]
    else:
        assert cleanup is None
    if before_fallback or not verified:
        assert not any(field in decision for field in ("fallback", "failed", "result"))
        assert not questions and not store.pending(rid)

    if before_fallback:
        failure_key = "provider-failure/" + claim["attempt"]
        failure = store.get(rid, failure_key)
        assert failure
        store.invalidate(rid, [failure_key])
        try:
            with monkeypatch.context() as missing_evidence:
                missing_evidence.setattr(workflow, "_wait_prerequisite", blocked)
                with pytest.raises(asyncio.CancelledError, match="Unverified decision attempt"):
                    await workflow.start(run_id=rid)
            assert not questions and not store.pending(rid)
            assert rows(workflow, "decisions/requests/") == {key: decision}
            assert rows(workflow, "recovery/permits/") == permits
        finally:
            checkpoint(rid, failure_key, failure)
        with pytest.raises(asyncio.CancelledError, match=boundary):
            await workflow.start(run_id=rid)
        decision, = interrupted_fallbacks
        assert rows(workflow, "decisions/requests/") == {key: decision}

    if verified:
        assert decision["fallback"] and decision["failed"] and decision["result"]["action"] == "ask_user"

    with pytest.raises(asyncio.CancelledError, match=boundary):
        await workflow.start(run_id=rid)
    assert rows(workflow, "decisions/requests/") == {key: decision}
    assert rows(workflow, "recovery/gate-history/") == history
    assert rows(workflow, "recovery/permits/") == permits
    assert store.get(rid, "replanning/pending") == pending
    if verified:
        first, resumed = questions
        assert first == resumed and resumed["answer"] is None
        store.answer(resumed["id"], "y", resumed["artifact_hash"])
        with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
            await workflow.start(run_id=rid)
        reset = store.get(rid, "recovery/gate-history/1")["pending"]
        permit = store.get(rid, reset["permit"])
        assert permit["actor"] == "human" and permit["action"]["action"] == "design"
        assert permit["outcome"] == {"status": "gate_reset", "stage": "design"}
        assert rows(workflow, "recovery/gate-history/").items() >= history.items()
        assert rows(workflow, "recovery/permits/").items() >= permits.items()
        assert store.get(rid, "candidate/design")["review"]["approved"] is True
        assert store.run(rid)["data"]["replans"] == 2
    else:
        assert not store.pending(rid)
    assert rows(workflow, "infra/" + key + "/") == claims
    assert [event["attempt"] for event in decision_starts(workflow)] == [claim["attempt"]]


@pytest.mark.parametrize("missing", ["reference", "review-cleanup"])
async def test_new_architecture_return_refuses_incomplete_evidence(workflow, monkeypatch, missing):
    store = workflow.store
    grant = workflow._grant_replan

    async def remove_evidence(run, pending):
        if pending["generation"] == 1:
            if missing == "reference":
                pending = {key: value for key, value in pending.items() if key != "design_rejection"}
                store.checkpoint(run, "replanning/pending", pending)
            else:
                phase = store.get(run, "candidate/design")
                key, = [key for key in phase["native_rejection"]["rows"] if key.startswith("provider-cleanup/")]
                store.invalidate(run, [key])
        return await grant(run, pending)

    async def stop(run, error):
        assert isinstance(error, StateConflict) and "Architecture rejection lost its" in str(error)
        raise asyncio.CancelledError("Incomplete architecture evidence")

    monkeypatch.setattr(workflow, "_grant_replan", remove_evidence)
    monkeypatch.setattr(workflow, "_wait_prerequisite", stop)
    with pytest.raises(asyncio.CancelledError, match="Incomplete architecture evidence"):
        await start(workflow)
    run = store.current()
    assert run["data"]["replans"] == 1 and not decision_starts(workflow)
    assert not rows(workflow, "decisions/requests/") and not rows(workflow, "recovery/design-decision/")
    assert [permit["actor"] for permit in rows(workflow, "recovery/permits/").values()] == ["rule"]
    assert store.get(run["id"], "replanning/pending")["granted"] is False
    assert store.get(run["id"], "design") is None


@pytest.mark.parametrize("controller_owned", [True, False], ids=["owned", "before-owner-checkpoint"])
async def test_old_pending_architecture_keeps_integration_decision_route(workflow, monkeypatch, controller_owned):
    store = workflow.store
    invoked = []
    questions = []
    controller = workflow._controller_replan
    original_propose = workflow.decisions.propose

    async def execute(run):
        workflow.workspaces.allocate(run, "integration", git(workflow.project, "rev-parse", "HEAD"))
        if store.run(run)["data"]["replans"] < 2:
            raise Replan("design", "Old architecture rejection")
        return store.run(run)

    def legacy_pending(run, error):
        if not controller_owned and store.run(run)["data"]["replans"] == 1:
            store.prepare_replan(run, error.stage, error.reason)
        else:
            controller(run, error)
        assert "design_rejection" not in store.get(run, "replanning/pending")

    async def propose(run, request, work, **kwargs):
        assert work == store.root / "worktrees" / run / "integration"
        assert kwargs == {}
        invoked.append(request)
        return await original_propose(run, request, work)

    async def question(run, key, prompt, artifact, *args, **kwargs):
        assert key.startswith("recovery-cycle/") and "自动决策未返回有效结论" in prompt
        questions.append((key, prompt, artifact))
        raise asyncio.CancelledError("Original human route")

    monkeypatch.setattr(workflow, "_execute", execute)
    monkeypatch.setattr(workflow, "_controller_replan", legacy_pending)
    monkeypatch.setattr(workflow.decisions, "propose", propose)
    monkeypatch.setattr(workflow, "_ask", question)
    with pytest.raises(asyncio.CancelledError, match="Original human route"):
        await start(workflow)
    run = store.current()
    pending = store.get(run["id"], "replanning/pending")
    assert bool(pending.get("controller_owned")) is controller_owned
    assert invoked[0].evidence["failure"]["evidence"]["pending"] == pending
    assert len(invoked) == run["data"]["replans"] == 1
    assert pending["granted"] is False and not rows(workflow, "recovery/design-decision/")
    original = rows(workflow, "decisions/requests/")
    fallback, = original.values()
    assert fallback["fallback"] and fallback["pending"] and fallback["attempts"] == 1
    with pytest.raises(asyncio.CancelledError, match="Original human route"):
        await workflow.start(run_id=run["id"])
    assert rows(workflow, "decisions/requests/") == original
    assert len(questions) == 2 and questions[0] == questions[1]
    assert store.get(run["id"], "replanning/pending") == pending and not decision_starts(workflow)
