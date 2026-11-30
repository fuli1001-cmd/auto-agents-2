import asyncio
import json
from pathlib import Path

import httpx
import pytest
from test_coverage_rereview import PARENT as COVERAGE_PARENT
from test_coverage_rereview import SLOT as COVERAGE_SLOT
from test_coverage_rereview import authorize as authorize_coverage
from test_ordinary_dispatch import fixture_runtime

from auto_agents_2 import design_rejection, provider_cleanup
from auto_agents_2.candidate_workspace import CandidateRef
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import Replan, WorkflowEngine
from auto_agents_2.errors import AA2Error, RecoveryPathExhausted
from auto_agents_2.faults import StateConflict
from auto_agents_2.state_codec import delete_query_db
from auto_agents_2.store import Store
from auto_agents_2.transports import native_input_bytes
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import WorkspaceManager, git


@pytest.fixture
def workflow(tmp_path, monkeypatch, request):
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
    case = getattr(request, "param", "design-replan")
    fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case=case)
    if case.startswith("design-format-reentry-"):
        settings = engine.config.load().model_dump(mode="json")
        settings["sandbox_binary"] = engine.sandbox.binary
        write_json(engine.config.path, settings)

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

    def fixture_native_input(path, *, optional=False):
        assert case == "design-format-reentry-coverage-approved"
        assert optional and path == tmp_path / "synthetic-linux-home/.codex/config.toml"
        return native_input_bytes(path, optional=optional)

    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    monkeypatch.setattr(engine, "_wait_prerequisite", prerequisite)
    monkeypatch.setattr(engine, "_ask", forbidden)
    monkeypatch.setattr(engine, "_candidate_plan", stop_at_plan)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    for name in ("_legacy_effective", "_session_overlay", "_ensure_material_read"):
        monkeypatch.setattr(engine.agent, name, legacy)
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", fixture_native_input)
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


def design_review_attempts(workflow):
    return [json.loads(line) for line in (workflow.project.parent / "inert-design-reviews").read_text().splitlines()]


def design_review_operation(workflow, rid):
    ref = CandidateRef.model_validate(workflow.store.get(rid, "candidate/design")["candidate"])
    return ref, "design/review/" + ref.seal["hash"]


@pytest.mark.parametrize("workflow", ["design-format"], indirect=True)
async def test_native_architecture_format_correction(workflow, monkeypatch):
    store = workflow.store

    async def approve(question):
        assert question["key"].startswith("recovery-cycle/")
        assert "recheck" in question["prompt"]
        return "y"

    async def stop_at_prerequisite(run, error):
        assert isinstance(error, StateConflict)
        raise asyncio.CancelledError("Architecture correction blocked")

    monkeypatch.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
    monkeypatch.setattr(workflow, "question_handler", approve)
    monkeypatch.setattr(workflow, "_wait_prerequisite", stop_at_prerequisite)
    with pytest.raises(asyncio.CancelledError) as stopped:
        await start(workflow)

    rid = store.current()["id"]
    pending = store.get(rid, "candidate/design")
    ref = CandidateRef.model_validate(pending["candidate"])
    workflow.authoring.candidates.verify_seal(ref, ref.seal)
    operation = "design/review/" + ref.seal["hash"]
    claim = store.get(rid, "infra/" + operation + "/codex")
    assert claim["kind"] == "ordinary_shared_provider" and claim["role"] == "read_only"
    assert claim["logical_attempt"] == digest([operation, ref.seal])
    attempt = claim["attempt"]
    assert any(event["kind"] == "agent.spawned" and event["data"]["attempt"] == attempt
               for event in store.events(rid))
    failure = workflow.artifacts.json(store.get(rid, "provider-failure/" + attempt))
    assert (failure["category"], failure["returncode"], failure["result_seen"]) == ("controller_rejected", 0, True)
    assert store.get(rid, "provider-result/" + operation) is None

    (decision_key, decision), = rows(workflow, "decisions/requests/").items()
    scope = decision["request"]["scope"]
    assert scope["one_action"] and set(scope["candidates"]) == {"recheck"}
    assert decision["attempts"] == 1 and decision["fallback"] and decision["error"] == "PolicyViolation"
    assert not decision_starts(workflow) and not rows(workflow, "infra/" + decision_key + "/")
    permit, = rows(workflow, "recovery/permits/").values()
    assert permit["actor"] == "human" and permit["action"]["action"] == "recheck"
    assert permit["phase"] in {"started", "completed"}
    assert permit["authority_failure"] == decision["request"]["evidence"]["failure"]
    contract = permit["authority_failure"]["evidence"]["response_contract"]
    assert permit["source_hash"] == contract["source_hash"] == pending["source_hash"]
    assert contract["authority_validation"]["code"] == "invalid_technical_adoption"

    launches = design_review_attempts(workflow)
    assert launches[0] == ["original", ref.source, ref.seal["hash"]]
    assert launches[1:] == [["correction", ref.source, ref.seal["hash"]]], str(stopped.value.__context__ or stopped.value)
    assert str(stopped.value) == "Architecture accepted"
    assert permit["phase"] == "completed" and permit["outcome"]["status"] == "response_validated"
    assert store.get(rid, "authority/accepted/design") and store.get(rid, "design")


@pytest.mark.parametrize("workflow", ["design-format-structural"], indirect=True)
@pytest.mark.parametrize("damage", [None, "missing-cleanup", "changed-permit", "changed-seal", "changed-alias",
                                    "reselect-before-dispatch", "reselect-after-result", "reserved-child",
                                    "changed-provider", "changed-profile", "changed-config",
                                    "cached-unchanged", "cached-reselect", "cached-changed-profile",
                                    "cached-missing-alias", "cached-missing-child-cleanup", "cached-missing-state",
                                    "cached-exhaustive-loss", "cached-old-exhaustive-loss", "cached-issued-gate",
                                    "cached-issued-gate-corrupt", "cached-issued-gate-duplicate",
                                    "cached-issued-gate-mismatched-history",
                                    "cached-issued-gate-missing-review", "cached-issued-gate-missing-review-duplicate",
                                    "cached-issued-gate-missing-review-conflict", "cached-issued-gate-missing-pointer",
                                    "stripped-issuance", "null-issuance", "legacy-config-drift",
                                    "legacy-guard-drift", "legacy-replay", "legacy-alias-drift"])
async def test_native_architecture_format_correction_restart(workflow, monkeypatch, damage):
    store = workflow.store
    questions, approvals = [], []
    cached = bool(damage and damage.startswith("cached-"))
    after_gate = bool(damage and damage.startswith("cached-issued-gate"))
    preissuance = damage in {"legacy-config-drift", "legacy-guard-drift", "legacy-replay", "legacy-alias-drift"}
    if damage in {"changed-profile", "cached-changed-profile"}:
        profile = workflow.project / ".aa2" / "fixture-review-profile.json"
        write_json(profile, {"effort": "medium"})
        config = workflow.config.load().model_dump(mode="json")
        config["providers"]["codex"]["profile_map"]["balanced"] = {"file": profile.name}
        write_json(workflow.config.path, config)

    async def wait_for_consent(question):
        assert question["key"].startswith("recovery-cycle/") and "recheck" in question["prompt"]
        questions.append(question)
        raise asyncio.CancelledError("Awaiting original consent")

    async def approve(question):
        assert question == questions[0]
        approvals.append(question)
        return "y"

    async def blocked(run, error):
        assert isinstance(error, StateConflict) and diagnostic in str(error)
        raise asyncio.CancelledError("Correction lineage blocked")

    monkeypatch.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
    monkeypatch.setattr(workflow, "question_handler", wait_for_consent)
    with monkeypatch.context() as seed:
        if preissuance:
            # The pre-issuance reservation hashes the ticket without an issuance field.
            seed.setattr("auto_agents_2.design_rejection.issue_identities", lambda *args: None)
        with pytest.raises(asyncio.CancelledError, match="Awaiting original consent"):
            await start(workflow)
    rid = store.current()["id"]
    ref, operation = design_review_operation(workflow, rid)
    child = operation + "/response-retry/1"
    parent_key = "infra/" + operation + "/codex"
    first_claim = store.get(rid, parent_key)
    assert ("issuance" not in first_claim) == preissuance
    cleanup_key = "provider-cleanup/" + first_claim["attempt"]
    failure_key = "provider-failure/" + first_claim["attempt"]
    cleanup, failure = store.get(rid, cleanup_key), store.get(rid, failure_key)
    (question,) = store.decision_questions(rid, [questions[0]["key"]])
    assert question["answer"] is None and not rows(workflow, "recovery/permits/")
    original = ["original", ref.source, ref.seal["hash"]]
    assert design_review_attempts(workflow) == [original]

    monkeypatch.setattr(workflow, "question_handler", approve)
    if damage in {"missing-cleanup", "stripped-issuance", "null-issuance", "legacy-config-drift", "legacy-guard-drift"}:
        revision = workflow.config.load().config_revision
        if damage == "missing-cleanup":
            diagnostic = "cleanup_unproven"
            store.invalidate(rid, [cleanup_key])
        elif damage == "legacy-config-drift":
            diagnostic = "lost its actual managed cleanup"
        elif damage == "legacy-guard-drift":
            diagnostic = "lost its exact pre-issuance review owner"
            assert store.get(rid, "control/cancel") is None
            store.checkpoint(rid, "control/cancel", False)
        else:
            changed = dict(first_claim)
            if damage == "stripped-issuance":
                diagnostic = "lost its exact pre-issuance review owner"
                del changed["issuance"]
            else:
                diagnostic = "lost its original issued identities"
                changed["issuance"] = None
            store.checkpoint(rid, parent_key, changed)
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        with pytest.raises(asyncio.CancelledError, match="Correction lineage blocked"):
            await workflow.start(run_id=rid, provider="codex" if damage == "legacy-config-drift" else None)
        assert approvals == questions
        assert workflow.config.load().config_revision == revision + int(damage == "legacy-config-drift")
        assert design_review_attempts(workflow) == [original]
        assert not rows(workflow, "infra/" + child + "/")
        assert store.get(rid, "invocation/" + child) is None and store.get(rid, "provider-result/" + child) is None
        assert store.get(rid, "design") is None
        return

    commit, checkpoint = store.checkpoints, store.checkpoint

    def interrupt_raw(run, values, **kwargs):
        if damage == "reserved-child" and "provider-result/" + child in values:
            raise asyncio.CancelledError("Reserved physical correction")
        commit(run, values, **kwargs)
        if "provider-result/" + child in values:
            raise asyncio.CancelledError("Committed physical correction")

    def interrupt_handoff(run, key, value):
        if not after_gate and key == "candidate/design" and value.get("review"):
            if cached:
                checkpoint(run, key, value)
            raise asyncio.CancelledError("Before architecture review handoff")
        return checkpoint(run, key, value)

    retain_gate = workflow.authoring.candidates.retain_gate

    def interrupt_gate(ref, name, evidence, **kwargs):
        receipt = retain_gate(ref, name, evidence, **kwargs)
        if name == "design_review":
            raise asyncio.CancelledError("Before architecture review handoff")
        return receipt

    reselect_before = damage == "reselect-before-dispatch"
    revision = workflow.config.load().config_revision
    expected_interrupt = "Reserved physical correction" if damage == "reserved-child" else "Committed physical correction"
    with monkeypatch.context() as pause:
        pause.setattr(store, "checkpoints", interrupt_raw)
        with pytest.raises(asyncio.CancelledError, match=expected_interrupt):
            await workflow.start(run_id=rid, provider="codex" if reselect_before else None)
    assert workflow.config.load().config_revision == revision + int(reselect_before)
    parent_issued = first_claim.get("issuance")
    if parent_issued is not None:
        assert parent_issued["revision"] == revision
    physical = store.get(rid, "provider-result/" + child)
    assert store.get(rid, "invocation/" + operation) is None
    (permit_key, permit), = rows(workflow, "recovery/permits/").items()
    assert permit["phase"] == "started"
    claim_key = "infra/" + child + "/codex"
    claim = store.get(rid, claim_key)
    if damage == "reserved-child":
        assert claim["status"] == "reserved" and physical is None
        assert store.get(rid, "invocation/" + child) is None
        diagnostic = "no exact committed child; no redispatch"
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        with pytest.raises(asyncio.CancelledError, match="Correction lineage blocked"):
            await workflow.start(run_id=rid, provider="codex")
        assert store.get(rid, claim_key) == claim
        assert store.get(rid, "provider-result/" + child) is None and store.get(rid, "design") is None
        assert design_review_attempts(workflow) == [original, ["correction", ref.source, ref.seal["hash"]]]
        return
    issued = claim["issuance"]
    assert issued["revision"] == revision + int(reselect_before)
    assert issued["selection"] == cleanup["config_hash"]
    if parent_issued is not None:
        assert issued["selection"] == parent_issued["selection"]
    assert physical["ordinary_transport"]["version"] == 2
    assert physical["ordinary_transport"]["engine_identity"] == issued["engine_identity"]
    assert store.get(rid, "invocation/" + child)["identity"] == issued["transport_identity"]
    if damage in {"changed-permit", "changed-seal", "changed-provider", "changed-profile", "changed-config"}:
        provider = None
        if damage == "changed-permit":
            diagnostic = "same-source recheck permit"
            store.checkpoint(rid, permit_key, {**permit, "phase": "reserved"})
        elif damage == "changed-seal":
            diagnostic = "drifted from the sealed source"
            (Path(ref.source) / "docs/aa2/design.md").write_text("Drifted fixture candidate.")
        elif damage == "changed-provider":
            diagnostic = "no exact committed child; no redispatch"
            provider = "antigravity"
        elif damage == "changed-profile":
            diagnostic = "changed its issued provider selection"
            write_json(profile, {"effort": "high"})
            provider = "codex"
        else:
            diagnostic = "differs from the exact request, source, or artifact"
            workflow.config.select_target("other-target")
            provider = "codex"
        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        with pytest.raises(asyncio.CancelledError, match="Correction lineage blocked"):
            await workflow.start(run_id=rid, provider=provider)
        assert store.get(rid, "invocation/" + operation) is None
        assert store.get(rid, "design") is None
        if damage == "changed-permit":
            assert store.get(rid, permit_key)["phase"] == "reserved"
    else:
        reselect_after = reselect_before or damage in {"reselect-after-result", "cached-reselect"}
        with monkeypatch.context() as pause:
            pause.setattr(store, "checkpoint", interrupt_handoff)
            if after_gate:
                pause.setattr(workflow.authoring.candidates, "retain_gate", interrupt_gate)
            with pytest.raises(asyncio.CancelledError, match="Before architecture review handoff"):
                await workflow.start(run_id=rid, provider="codex" if reselect_after else None)
        corrected = store.get(rid, "invocation/" + child)
        alias = store.get(rid, "invocation/" + operation)
        assert alias["recovered_from"] == child and alias["provider_receipt"] == corrected["provider_receipt"]
        assert corrected["identity"] == issued["engine_identity"]
        if parent_issued is not None:
            assert (alias["identity"] == parent_issued["engine_identity"]) == (not reselect_before)
        assert store.get(rid, permit_key)["outcome"] == {
            "status": "response_validated", "response_hash": digest(corrected["result"])}
        spawn_count = sum(event["kind"] == "agent.spawned" for event in store.events(rid))
        if cached:
            pending = store.get(rid, "candidate/design")
            provenance = pending.get("review_correction")
            candidate = workflow.authoring.candidates.record(ref)
            assert pending["review"] == corrected["result"] and not pending.get("integrated")
            assert ("design_review" in candidate.get("gates", {})) == after_gate
            assert not candidate.get("acceptance")
            assert store.get(rid, "design") is None and store.get(rid, "authority/accepted/design") is None
        if after_gate:
            async def no_relaunch(*args, **kwargs):
                pytest.fail("Retained correction attempted a provider call")

            monkeypatch.setattr(workflow.agent, "_call", no_relaunch)
            if "missing-review" in damage:
                del pending["review"]
                store.checkpoint(rid, "candidate/design", pending)
            elif damage == "cached-issued-gate-missing-pointer":
                del candidate["gates"]["design_review"]
                workflow.authoring.candidates._save(ref, candidate)
        if damage in {"cached-changed-profile", "cached-missing-alias", "cached-missing-child-cleanup",
                      "cached-missing-state", "cached-exhaustive-loss", "cached-old-exhaustive-loss",
                      "cached-issued-gate-corrupt", "cached-issued-gate-duplicate",
                      "cached-issued-gate-mismatched-history", "cached-issued-gate-missing-review-duplicate",
                      "cached-issued-gate-missing-review-conflict"}:
            provider = None
            if damage in {"cached-missing-alias", "cached-missing-state"}:
                with store.connect() as db:
                    delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?",
                                    (rid, "invocation/" + operation))
                assert store.get(rid, "invocation/" + operation) is None
                assert store.get(rid, "invocation/" + child) == corrected
            if damage == "cached-changed-profile":
                diagnostic = "changed its issued provider selection"
                write_json(profile, {"effort": "high"})
                provider = "codex"
            elif damage == "cached-missing-alias":
                diagnostic = "exact logical link"
            elif damage == "cached-missing-child-cleanup":
                diagnostic = "cleanup_unproven"
                store.invalidate(rid, ["provider-cleanup/" + claim["attempt"]])
            elif damage == "cached-missing-state":
                diagnostic = "completed proposal"
                state_key = permit["authority_failure"]["evidence_refs"][0]
                store.invalidate(rid, [state_key])
            elif after_gate:
                diagnostic = "exact retained design gate"
                gate = candidate["gates"]["design_review"]
                if damage == "cached-issued-gate-corrupt":
                    candidate["gates"]["design_review"] = pending["review_artifact"]
                elif damage in {"cached-issued-gate-mismatched-history", "cached-issued-gate-missing-review-conflict"}:
                    different_review = workflow.artifacts.put(
                        {**corrected["result"], "summary": "Another retained design verdict"}, "review")
                    different_gate = {**workflow.artifacts.json(gate), "evidence": [different_review]}
                    candidate["gate_history"][-1] = workflow.artifacts.put(different_gate, "candidate_gate")
                    if damage == "cached-issued-gate-mismatched-history":
                        del candidate["gates"]["design_review"]
                else:
                    candidate["gate_history"].append(gate)
                workflow.authoring.candidates._save(ref, candidate)
            else:
                diagnostic = "original validation failure"
                completed = store.get(rid, permit_key)
                failure_record = completed["authority_failure"]
                count_key = "proposal-recovery/count/" + failure_record["origin_id"]
                lost = ["invocation/" + operation, "invocation/" + child, "provider-result/" + child,
                        claim_key, count_key]
                store.invalidate(rid, lost)
                assert all(store.get(rid, key) is None for key in lost)
                assert store.get(rid, failure_record["evidence_refs"][0])["phase"] == "completed"
                assert store.get(rid, permit_key) == completed and completed["phase"] == "completed"
                assert workflow.authority.receipt(rid, pending["review"])["operation"] == operation
                if damage == "cached-old-exhaustive-loss":
                    pending.pop("review_correction", None)
                    store.checkpoint(rid, "candidate/design", pending)
                physical = claim = None
            monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
            with pytest.raises(asyncio.CancelledError, match="Correction lineage blocked"):
                await workflow.start(run_id=rid, provider=provider)
            assert store.get(rid, "candidate/design") == pending
            assert workflow.authoring.candidates.record(ref) == candidate
            assert store.get(rid, "design") is None and store.get(rid, "authority/accepted/design") is None
        elif damage in {"changed-alias", "legacy-alias-drift"}:
            diagnostic = "exact logical link"
            store.checkpoint(rid, "invocation/" + operation, {**alias, "recovered_from": operation})
            monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
            with pytest.raises(asyncio.CancelledError, match="Correction lineage blocked"):
                await workflow.start(run_id=rid)
            assert store.get(rid, "design") is None
        else:
            with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
                await workflow.start(run_id=rid, provider="codex" if reselect_after else None)
            assert workflow.config.load().config_revision == revision + int(reselect_before) + 2 * int(reselect_after)
            assert store.get(rid, "invocation/" + operation) == alias
            assert store.get(rid, "authority/accepted/design") and store.get(rid, "design")
            if cached:
                accepted = workflow.authoring.candidates.record(ref)
                gate = accepted["gates"]["design_review"]
                assert workflow.artifacts.json(gate)["evidence"] == [pending["review_artifact"]]
                if after_gate:
                    assert accepted["gates"] == {**candidate["gates"], "design_review": gate}
                    assert accepted["gate_history"] == candidate["gate_history"]
                else:
                    assert accepted["gate_history"] == [*candidate.get("gate_history", []), gate]
            if damage == "cached-unchanged":
                integrated = store.get(rid, "candidate/design")
                assert integrated["integrated"]
                store.invalidate(rid, ["provider-cleanup/" + claim["attempt"]])
                with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
                    await workflow.start(run_id=rid)
                assert store.get(rid, "candidate/design") == integrated
        assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count
        if cached:
            assert provenance == child
    assert approvals == questions and not decision_starts(workflow)
    assert design_review_attempts(workflow) == [original, ["correction", ref.source, ref.seal["hash"]]]
    assert store.get(rid, "provider-result/" + child) == physical
    assert store.get(rid, claim_key) == claim
    assert store.get(rid, parent_key) == first_claim
    assert store.get(rid, cleanup_key) == cleanup and store.get(rid, failure_key) == failure


@pytest.mark.parametrize("workflow", ["design-format-valid"], indirect=True)
@pytest.mark.parametrize("variant", [
    "v1", "v1-reselect", "v1-reselect-admission", "v1-config-drift", "v1-profile-drift", "v1-provider-drift",
    "v1-interrupted-reselect", "v1-interrupted-reselect-drift",
    "v2", "missing-result", "changed-body",
])
async def test_cached_native_design_requires_original_managed_success(workflow, monkeypatch, variant):
    store = workflow.store
    checkpoint = store.checkpoint
    legacy = variant.startswith("v1")
    if variant == "v1-reselect-admission":
        workflow.config.select_target("main")
    if variant == "v1-profile-drift":
        profile = workflow.config.path.parent / "fixture-review-profile.json"
        write_json(profile, {"effort": "medium"})
        config = workflow.config.load().model_dump(mode="json")
        config["providers"]["codex"]["profile_map"]["balanced"] = {"file": profile.name}
        write_json(workflow.config.path, config)

    def stop_after_cache(run, key, value):
        checkpoint(run, key, value)
        if key == "candidate/design" and value.get("review"):
            raise asyncio.CancelledError("Cached original architecture review")

    with monkeypatch.context() as pause:
        pause.setattr(store, "checkpoint", stop_after_cache)
        if legacy:
            pause.setattr("auto_agents_2.design_rejection.issue_identities", lambda *args: None)
        with pytest.raises(asyncio.CancelledError, match="Cached original architecture review"):
            await start(workflow)

    rid = store.current()["id"]
    ref, operation = design_review_operation(workflow, rid)
    pending = store.get(rid, "candidate/design")
    published = store.get(rid, "provider-result/" + operation)
    assert published["ordinary_transport"]["version"] == (1 if legacy else 2)
    assert workflow.artifacts.json(published["artifact"]) == pending["review"]
    assert "review_correction" not in pending
    claim = store.get(rid, "infra/" + operation + "/codex")
    assert ("issuance" not in claim) == legacy
    cleanup_key = "provider-cleanup/" + claim["attempt"]
    cleanup = store.get(rid, cleanup_key)
    assert cleanup["outcome"] == "success"
    invocation = store.get(rid, "invocation/" + operation)
    revision = workflow.config.load().config_revision
    if variant == "v1-reselect-admission":
        assert store.run(rid)["data"]["config"]["config_revision"] == revision
        # Exercise the admission revision after another same-provider bump.
        workflow.config.activate("codex")
    spawn_count = sum(event["kind"] == "agent.spawned" for event in store.events(rid))
    interrupted = variant.startswith("v1-interrupted-reselect")
    if interrupted:
        assert store.run(rid)["data"]["config"]["config_revision"] < revision

        async def interrupt_preflight():
            assert workflow.config.load().config_revision == revision + 1
            raise asyncio.CancelledError("Interrupted during preflight")

        with monkeypatch.context() as pause:
            pause.setattr(workflow.toolchain, "check", interrupt_preflight)
            with pytest.raises(asyncio.CancelledError, match="Interrupted during preflight"):
                await workflow.start(run_id=rid, provider="codex")
    accepted = variant in {"v1", "v1-reselect", "v1-reselect-admission", "v1-interrupted-reselect", "v2"}
    expected = "Architecture accepted"
    if not accepted:
        expected = "Cached original review blocked"
        diagnostic = {
            "missing-result": "completion is incomplete",
            "changed-body": "exact original managed review",
            "v1-config-drift": "differs from the exact request, source, or artifact",
            "v1-interrupted-reselect-drift": "differs from the exact request, source, or artifact",
            "v1-profile-drift": "changed its provider selection",
            "v1-provider-drift": "completion is incomplete",
        }[variant]

        async def blocked(run, error):
            assert isinstance(error, StateConflict) and diagnostic in str(error)
            raise asyncio.CancelledError(expected)

        monkeypatch.setattr(workflow, "_wait_prerequisite", blocked)
        if variant == "missing-result":
            store.invalidate(rid, ["provider-result/" + operation])
        elif variant == "changed-body":
            pending["review"] = {**pending["review"], "summary": "Different cached review"}
            pending["review_artifact"] = workflow.artifacts.put(pending["review"], "review")
            # Retain a matching authority receipt so it cannot substitute for the managed result.
            receipt = workflow.authority.receipt(rid, workflow.artifacts.json(published["artifact"]))
            review_hash = digest(pending["review"])
            store.checkpoint(rid, "authority/reviews/" + review_hash,
                             {**receipt, "review": pending["review"], "review_hash": review_hash})
            store.checkpoint(rid, "candidate/design", pending)
        elif variant == "v1-config-drift":
            workflow.config.select_target("other-target")
            assert workflow.config.resolve_ordinary("review")["fingerprint"] == published["ordinary_transport"]["selection"]
        elif variant == "v1-interrupted-reselect-drift":
            # Simulate editing a setting between resumes without a revision bump.
            config = workflow.config.load().model_dump(mode="json")
            config["delivery"]["target_branch"] = "other-target"
            write_json(workflow.config.path, config)
            assert workflow.config.resolve_ordinary("review")["fingerprint"] == published["ordinary_transport"]["selection"]
        elif variant == "v1-profile-drift":
            write_json(profile, {"effort": "high"})

    provider = {
        "v1-reselect": "codex", "v1-reselect-admission": "codex", "v1-config-drift": "codex",
        "v1-profile-drift": "codex", "v1-provider-drift": "antigravity",
    }.get(variant, "codex" if interrupted else None)
    with pytest.raises(asyncio.CancelledError, match=expected):
        await workflow.start(run_id=rid, provider=provider)
    assert workflow.config.load().config_revision == (
        revision + int(provider is not None) + int(interrupted)
        + int(variant in {"v1-config-drift", "v1-reselect-admission"})
    )
    assert design_review_attempts(workflow) == [["original", ref.source, ref.seal["hash"]]]
    assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count
    assert store.get(rid, "invocation/" + operation) == invocation
    assert store.get(rid, "infra/" + operation + "/codex") == claim
    assert store.get(rid, cleanup_key) == cleanup
    assert bool(store.get(rid, "authority/accepted/design")) == accepted
    assert bool(workflow.authoring.candidates.record(ref).get("acceptance")) == accepted


@pytest.mark.parametrize("workflow", ["design-format-negative"], indirect=True)
@pytest.mark.parametrize(("parent_version", "interrupt"), [
    (1, None), (1, "physical"), (1, "authority"), (1, "ledger"), (1, "normalized"), (1, "permit"),
    (1, "cycle"), (1, "completed"), (1, "cached"), (2, None), (2, "cached"), (2, "lost-child"), (2, "lost-verdict"),
    (2, "lost-before-normalization"), (2, "lost-before-authority"),
])
async def test_native_corrected_negative_is_retained_and_blocks_design(workflow, monkeypatch, parent_version, interrupt):
    store = workflow.store
    answers = []
    retained_reviews = []
    checkpoint_interrupted = False
    issue = design_rejection.issue_identities
    checkpoints, checkpoint = store.checkpoints, store.checkpoint

    def issue_with_original_version(stage, context, *args):
        if (parent_version == 1 and stage == "review" and context.get("review_kind") == "design"
                and "validation_feedback" not in context):
            return None
        return issue(stage, context, *args)

    async def approve(question):
        assert question["key"].startswith("recovery-cycle/") and "recheck" in question["prompt"]
        answers.append(question["key"])
        return "y"

    def interrupt_result(run, values, **kwargs):
        checkpoints(run, values, **kwargs)
        if interrupt in {"physical", "lost-before-authority"} and any(key.startswith("provider-result/design/review/")
                and key.endswith("/response-retry/1") for key in values):
            raise asyncio.CancelledError("Interrupted corrected review")
        if interrupt in {"normalized", "lost-child"} and any(key.startswith("invocation/design/review/")
                and value.get("recovered_from") == key.removeprefix("invocation/") + "/response-retry/1"
                for key, value in values.items()):
            raise asyncio.CancelledError("Interrupted corrected review")
        if interrupt in {"permit", "lost-verdict"} and any(key.startswith("recovery/permits/")
                and value.get("outcome", {}).get("status") == "response_validated" for key, value in values.items()):
            raise asyncio.CancelledError("Interrupted corrected review")

    def track_review(run, key, value):
        nonlocal checkpoint_interrupted
        checkpoint(run, key, value)
        if not checkpoint_interrupted and (
                interrupt in {"authority", "lost-before-normalization"} and key.startswith("authority/reviews/")
                and value.get("operation", "").startswith("design/review/")
                or interrupt == "ledger" and key == "issues"
                and any(issue["scope"].startswith("design/review/") for issue in value.values())
                or interrupt == "cycle" and key.startswith("recovery/cycles/")
                and value.get("outcomes", {}).get("status") == "response_validated"
                or interrupt == "completed" and key.startswith("proposal-recovery/requests/")
                and value.get("phase") == "completed"):
            checkpoint_interrupted = True
            raise asyncio.CancelledError("Interrupted corrected review")
        if key == "candidate/design" and value.get("review"):
            retained_reviews.append(value["review"])
            if interrupt == "cached" and len(retained_reviews) == 1:
                raise asyncio.CancelledError("Interrupted corrected review")

    monkeypatch.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
    monkeypatch.setattr(workflow, "question_handler", approve)
    monkeypatch.setattr(design_rejection, "issue_identities", issue_with_original_version)
    monkeypatch.setattr(store, "checkpoint", track_review)
    if interrupt:
        with monkeypatch.context() as pause:
            pause.setattr(store, "checkpoints", interrupt_result)
            with pytest.raises(asyncio.CancelledError, match="Interrupted corrected review"):
                await start(workflow)
        rid = store.current()["id"]
        _, operation = design_review_operation(workflow, rid)
        child = operation + "/response-retry/1"
        assert store.get(rid, "provider-result/" + child)["ordinary_transport"]["version"] == 2
        alias = store.get(rid, "invocation/" + operation)
        early_loss = interrupt in {"lost-before-normalization", "lost-before-authority"}
        assert (alias is None) == (early_loss or interrupt in {"physical", "authority", "ledger"})
        assert bool(store.get(rid, "candidate/design").get("review")) == (interrupt == "cached")
        (permit,) = rows(workflow, "recovery/permits/").values()
        assert permit["phase"] == ("completed" if interrupt in {"permit", "cycle", "completed", "cached", "lost-verdict"} else "started")
        spawn_count = sum(event["kind"] == "agent.spawned" for event in store.events(rid))
        snapshot = store.get(rid, "candidate/design")
        assert store.get(rid, "recovery/path-exhausted") is None

        async def forbidden_before_exhaustion(*args, **kwargs):
            pytest.fail("Durable corrected rejection entered ordinary execution before exhaustion")

        monkeypatch.setattr(workflow, "_execute", forbidden_before_exhaustion)
        if early_loss or interrupt in {"lost-child", "lost-verdict"}:
            keys = ["invocation/" + child, "provider-result/" + child]
            if interrupt == "lost-verdict":
                keys.append("invocation/" + operation)
                alias = None
            store.invalidate(rid, keys)
        if early_loss:
            from auto_agents_2.ordinary_coverage_recovery import reconcile_design_rejection

            claim = store.get(rid, "infra/" + child + "/codex")
            assert claim["status"] == "completed"
            negative = [row for row in rows(workflow, "authority/reviews/").values()
                        if row["operation"] == operation and row["review"]["approved"] is False]
            assert len(negative) == (1 if interrupt == "lost-before-normalization" else 0)
            with pytest.raises(StateConflict, match="lost its exact managed child checkpoints"):
                reconcile_design_rejection(workflow, rid, snapshot)
        run = await workflow.start(run_id=rid)
        assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count
        if early_loss or interrupt in {"lost-child", "lost-verdict"}:
            assert run["status"] == "PAUSED"
            assert run["data"]["pause_reason"] == "corrected_negative_reconciliation_blocked"
            assert store.get(rid, "candidate/design") == snapshot
            assert store.get(rid, "recovery/path-exhausted") is None
            assert store.get(rid, "invocation/" + operation) == alias
            assert store.get(rid, "invocation/" + child) is None
            assert store.get(rid, "provider-result/" + child) is None
            if interrupt == "lost-before-normalization":
                assert store.get(rid, "infra/" + child + "/codex") == claim
                store.invalidate(rid, ["infra/" + child + "/codex"])
            assert await workflow.start(run_id=rid) == run
            return
    else:
        run = await start(workflow)

    rid = run["id"]
    ref, operation = design_review_operation(workflow, rid)
    child = operation + "/response-retry/1"
    parent = store.get(rid, "infra/" + operation + "/codex")
    assert ("issuance" in parent) == (parent_version == 2)
    assert parent["role"] == "read_only" and parent["status"] == "reserved"
    assert store.get(rid, "provider-result/" + operation) is None
    physical = store.get(rid, "provider-result/" + child)
    corrected = store.get(rid, "invocation/" + child)
    alias = store.get(rid, "invocation/" + operation)
    assert physical["ordinary_transport"]["version"] == 2
    assert alias["recovered_from"] == child and alias["provider_receipt"] == corrected["provider_receipt"]
    assert corrected["candidate_seal"] == ref.seal
    review = corrected["result"]
    assert review["approved"] is False and review["findings"]
    assert review["authority"]["findings"][0]["kind"] == "source_dispute"
    assert workflow.authority.receipt(rid, review)["operation"] == operation
    assert workflow.artifacts.json(physical["artifact"]) == review
    pending = store.get(rid, "candidate/design")
    assert pending["review"] == review and pending["review_correction"] == child
    assert workflow.artifacts.json(pending["review_artifact"]) == review
    assert "native_rejection" not in pending and not pending.get("integrated")
    (permit_key, permit), = rows(workflow, "recovery/permits/").items()
    assert permit["phase"] == "completed" and permit["action"]["action"] == "recheck"
    assert permit["outcome"] == {"status": "response_validated", "response_hash": digest(review)}

    def assert_blocked(run):
        assert run["status"] == "PAUSED"
        assert run["data"]["last_error"] == RecoveryPathExhausted.code
        assert review["summary"] in run["data"]["pause_reason"]
        assert review["findings"][0]["description"] in run["data"]["pause_reason"]
        assert store.get(rid, "design") is None and store.get(rid, "authority/accepted/design") is None
        assert store.get(rid, "replanning/pending") is None and store.get(rid, "authority/correction") is None
        assert not run["data"].get("replans")
        candidate = workflow.authoring.candidates.record(ref)
        assert not candidate.get("acceptance") and "design_review" not in candidate.get("gates", {})

    assert_blocked(run)
    spawn_count = sum(event["kind"] == "agent.spawned" for event in store.events(rid))

    async def forbidden(*args, **kwargs):
        pytest.fail("Unconsented corrected rejection entered ordinary execution")

    monkeypatch.setattr(workflow, "_execute", forbidden)
    assert await workflow.start(run_id=rid) == run
    assert store.get(rid, "candidate/design") == pending
    assert retained_reviews == ([review] if interrupt in {None, "cached"} else [])
    assert [issue["count"] for issue in store.get(rid, "issues", {}).values() if issue["scope"] == operation] == [1]
    assert rows(workflow, "recovery/permits/") == {permit_key: permit}
    assert store.get(rid, "invocation/" + child) == corrected and store.get(rid, "invocation/" + operation) == alias
    assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count
    assert len(answers) == 1 and not decision_starts(workflow)
    assert design_review_attempts(workflow) == [
        ["original", ref.source, ref.seal["hash"]], ["correction", ref.source, ref.seal["hash"]]]

    if interrupt == "cached":
        if parent_version == 1:
            store.invalidate(rid, ["provider-cleanup/" + physical["attempt"]])
            diagnostic = "cleanup_unproven"
        else:
            store.checkpoint(rid, "invocation/" + operation, {**alias, "recovered_from": operation})
            diagnostic = "exact logical link"

        from auto_agents_2.candidate_workspace import source_identity_scope
        from auto_agents_2.models import DocumentMetadata
        from auto_agents_2.ordinary_coverage_recovery import verify_cached_design

        data = workflow.authoring.candidates.record(ref)
        with (source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]),
              pytest.raises(StateConflict, match=diagnostic)):
            verify_cached_design(workflow, rid, ref, DocumentMetadata.model_validate(pending["metadata"]), pending)
        assert await workflow.start(run_id=rid) == run
        assert store.get(rid, "candidate/design") == pending and retained_reviews == [review]
        assert rows(workflow, "recovery/permits/") == {permit_key: permit}
        assert store.get(rid, "replanning/pending") is None
        assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count


async def retained_design_defect(workflow, monkeypatch, *, parent_version=2, run_id=None):
    issue = design_rejection.issue_identities

    def issued(stage, context, *args):
        if (parent_version == 1 and stage == "review" and context.get("review_kind") == "design"
                and "validation_feedback" not in context):
            return None
        return issue(stage, context, *args)

    async def approve_recheck(question):
        assert question["key"].startswith("recovery-cycle/") and "recheck" in question["prompt"]
        return "y"

    with monkeypatch.context() as setup:
        setup.setattr(design_rejection, "issue_identities", issued)
        setup.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
        setup.setattr(workflow, "question_handler", approve_recheck)
        run = await start(workflow) if run_id is None else await workflow.start(run_id=run_id)
    assert run["status"] == "PAUSED" and run["stage"] == "review"
    assert run["data"]["last_error"] == RecoveryPathExhausted.code
    assert workflow.store.get(run["id"], "replanning/pending") is None
    return run["id"]


@pytest.fixture
async def corrected_coverage_history(workflow, monkeypatch):
    paused = await start(workflow)
    rid = paused["id"]
    assert paused["data"]["last_error"] == RecoveryPathExhausted.code
    await authorize_coverage(workflow, rid)
    await workflow.start(run_id=rid)
    assert workflow.store.get(rid, COVERAGE_SLOT + "/finished")["disposition"] == "approved"
    assert await retained_design_defect(workflow, monkeypatch, run_id=rid) == rid
    return rid


@pytest.mark.parametrize("workflow", ["design-format-reentry-coverage-approved"], indirect=True)
async def test_corrected_design_reentry_preserves_retired_coverage_reservations(workflow, corrected_coverage_history):
    store, rid = workflow.store, corrected_coverage_history
    claims = rows(workflow, "infra/" + COVERAGE_PARENT + "/")
    retired = [claims["infra/" + COVERAGE_PARENT + suffix + "/codex"]
               for suffix in ("", "/response-retry/1")]
    assert all((row["pending"], row["status"], row["role"]) == (True, "reserved", "read_only") for row in retired)
    evidence = {**claims, **rows(workflow, COVERAGE_SLOT),
                **rows(workflow, "invocation/" + COVERAGE_PARENT),
                **rows(workflow, "provider-result/" + COVERAGE_PARENT),
                **rows(workflow, "provider-failure/"), **rows(workflow, "provider-cleanup/")}
    quote = design_rejection.design_reentry_quote(workflow.project, rid)
    for claim in claims.values():
        key = "provider-cleanup/" + claim["attempt"]
        assert quote["quote"]["managed_cleanup"][key] == digest(evidence[key])
    design_rejection.design_reentry_quote(workflow.project, rid, expected=quote["sha256"])

    before = [ev for ev in store.events(rid) if ev["kind"] == "agent.started"]
    result = await workflow.start(run_id=rid)
    assert result["data"]["pause_reason"] == "corrected_design_reentry_approved"
    assert result["data"]["replans"] == 1
    assert await workflow.start(run_id=rid) == result
    starts = [ev["data"]["stage"] for ev in store.events(rid) if ev["kind"] == "agent.started"]
    assert starts[len(before):] == ["design", "review"]
    assert {key: store.get(rid, key) for key in evidence} == evidence
    assert not any(store.get(rid, key) for key in ("design", "plan", "authority/accepted/design"))


@pytest.mark.parametrize("workflow", ["design-format-reentry-coverage-approved"], indirect=True)
async def test_corrected_design_reentry_requires_current_coverage_proof(workflow, corrected_coverage_history, monkeypatch):
    from test_coverage_rereview import CHILD as coverage_child

    store, rid = workflow.store, corrected_coverage_history
    claim_key = f"infra/{COVERAGE_PARENT}/response-retry/1/codex"
    claim = store.get(rid, claim_key)
    finish_key = COVERAGE_SLOT + "/finished"
    finished = store.get(rid, finish_key)
    cleanup_key = "provider-cleanup/" + claim["attempt"]
    cleanup = store.get(rid, cleanup_key)
    unresolved = "An unrelated managed provider call remains unresolved"
    read_checkpoint, read_rows = Store.checkpoint_get_db, Store.checkpoint_rows_db

    def check_guards(check, *, missing_cleanup, changed_cleanup):
        faults = (
            ({finish_key: None}, {}, "Another operator review owns this run"),
            ({finish_key: {**finished, "review_hash": digest("stale review")}}, {}, unresolved),
            ({"provider-result/" + coverage_child: None}, {}, unresolved),
            ({cleanup_key: None}, {}, missing_cleanup),
            ({cleanup_key: {**cleanup, "command_pid": cleanup["command_pid"] + 1}}, {}, changed_cleanup),
            ({}, {claim_key: {**claim, "attempt": "different-fixture-attempt"}}, unresolved),
            ({}, {claim_key: {**claim, "status": "running"}}, unresolved),
            ({}, {"infra/unknown": {"pending": True}}, unresolved),
            ({}, {"infra/coverage-review/1/codex": {**claim, "operation": "coverage-review/1"}}, unresolved),
        )
        for checkpoints, claims, diagnostic in faults:
            def checkpoint(db, run, key, *args, **kwargs):
                if run == rid and key in checkpoints:
                    return checkpoints[key]
                return read_checkpoint(db, run, key, *args, **kwargs)

            def infra(db, run, **kwargs):
                values = read_rows(db, run, **kwargs)
                if run == rid and kwargs.get("prefix") == "infra/":
                    return list((dict(values) | claims).items())
                return values

            with monkeypatch.context() as fault, pytest.raises(StateConflict, match=diagnostic):
                fault.setattr(Store, "checkpoint_get_db", staticmethod(checkpoint))
                fault.setattr(Store, "checkpoint_rows_db", staticmethod(infra))
                check()

    def quote():
        return design_rejection.design_reentry_quote(workflow.project, rid)

    check_guards(quote, missing_cleanup="skill_origin_managed_launch_cleanup_unproven", changed_cleanup=unresolved)
    receipt = design_rejection.design_reentry_quote(workflow.project, rid, expected=quote()["sha256"])
    complete = store.complete_replan

    def pause_after_reset(*args, **kwargs):
        complete(*args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as fault:
        fault.setattr(store, "complete_replan", pause_after_reset)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)

    key = design_rejection.CORRECTED + receipt["quote"]["rejection"]["parent"] + "/authorized"
    owner = design_rejection.CorrectedDesignRejection(workflow, rid, key, receipt)

    def successor():
        with store.connect() as db:
            db.execute("BEGIN")
            return owner.successor(db)

    assert successor()["review"]["approved"] is False
    lost_binding = "Design successor lost its original rejection, reset or upstream inputs"
    check_guards(successor, missing_cleanup=lost_binding, changed_cleanup=lost_binding)
    assert store.get(rid, "candidate/design") is None


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize("proof_missing", [False, True])
async def test_unconsented_corrected_rejection_restores_only_proven_hold(workflow, monkeypatch, proof_missing):
    store = workflow.store
    checkpoint = store.checkpoint

    def after_verdict(run, key, value):
        checkpoint(run, key, value)
        if key == "candidate/design" and value.get("review_correction"):
            raise asyncio.CancelledError("Offline interruption after corrected verdict")

    with monkeypatch.context() as fault:
        fault.setattr(store, "checkpoint", after_verdict)
        with pytest.raises(asyncio.CancelledError, match="after corrected verdict"):
            await retained_design_defect(workflow, fault)
    rid = store.current()["id"]
    phase = store.get(rid, "candidate/design")
    assert phase["review"]["approved"] is False
    assert store.get(rid, "recovery/path-exhausted") is None
    starts = [event for event in store.events(rid) if event["kind"] == "agent.started"]
    if proof_missing:
        physical = store.get(rid, "provider-result/" + phase["review_correction"])
        store.invalidate(rid, ["provider-cleanup/" + physical["attempt"]])

    async def forbidden(*args, **kwargs):
        pytest.fail("Unconsented crash recovery entered ordinary execution")

    monkeypatch.setattr(workflow, "_execute", forbidden)
    stopped = await workflow.start(run_id=rid)
    assert stopped["status"] == "PAUSED" and stopped["data"]["replans"] == 0
    assert await workflow.start(run_id=rid) == stopped
    if proof_missing:
        assert stopped["data"]["pause_reason"] == "corrected_design_reentry_blocked"
        assert store.get(rid, "recovery/path-exhausted") is None
    else:
        planned = design_rejection.design_reentry_quote(workflow.project, rid)
        assert planned["quote"]["rejection"]["verdict"] == digest(phase["review"])
    assert store.get(rid, "candidate/design") == phase
    assert [event for event in store.events(rid) if event["kind"] == "agent.started"] == starts


@pytest.mark.parametrize(("workflow", "parent_version", "interrupt", "outcome"), [
    ("design-format-reentry-approved", 1, None, "approved"),
    ("design-format-reentry-rejected", 2, None, "rejected"),
    ("design-format-reentry-malformed", 2, None, "malformed"),
    ("design-format-reentry-approved", 2, "reset", "approved"),
    ("design-format-reentry-approved", 2, "writer", "blocked"),
    ("design-format-reentry-approved", 2, "physical", "approved"),
], indirect=["workflow"])
async def test_operator_corrected_design_reentry(workflow, monkeypatch, parent_version, interrupt, outcome):
    store = workflow.store
    rid = await retained_design_defect(workflow, monkeypatch, parent_version=parent_version)
    original = store.get(rid, "candidate/design")
    ref, operation = design_review_operation(workflow, rid)
    child = operation + "/response-retry/1"
    (old_permit, _), = rows(workflow, "recovery/permits/").items()
    preserved = {key: store.get(rid, key) for key in ("invocation/" + operation, "invocation/" + child,
        "provider-result/" + child, old_permit, "recovery/path-exhausted", "infra/" + operation + "/codex")}
    original_starts = [ev for ev in store.events(rid) if ev["kind"] == "agent.started"]
    correction_counts = rows(workflow, "proposal-recovery/count/")
    assert (await workflow.start(run_id=rid))["data"]["replans"] == 0
    assert [ev for ev in store.events(rid) if ev["kind"] == "agent.started"] == original_starts

    direction = "Keep the original requirement.\nPrefer the smallest change."
    quote = design_rejection.design_reentry_quote
    before = (store.run(rid), store.events(rid), rows(workflow, ""))
    names = {path.name for path in store.root.iterdir()}
    planned = quote(workflow.project, rid, direction)
    assert {path.name for path in store.root.iterdir()} == names
    assert (store.run(rid), store.events(rid), rows(workflow, "")) == before
    assert planned["quote"]["rejection"]["child"] == child
    assert planned["quote"]["seal"] == ref.seal and planned["quote"]["direction"] == direction
    assert planned["quote"]["scope"]["candidate_generation"] == 2
    if parent_version == 1:
        from typer.testing import CliRunner

        from auto_agents_2.cli import app

        cli_args = ["--project", str(workflow.project), "--run", rid, "--direction", direction]
        result = CliRunner().invoke(app, ["plan-design-reentry", *cli_args])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == planned
        with pytest.raises(AA2Error, match="Unknown run"):
            quote(workflow.project, "run_unrelated", direction, expected=planned["sha256"])
    with pytest.raises(StateConflict, match="quote is stale"):
        quote(workflow.project, rid, direction + "!", expected=planned["sha256"])
    if parent_version == 1:
        result = CliRunner().invoke(app, ["authorize-design-reentry", *cli_args, "--expected-sha256", planned["sha256"]])
        assert result.exit_code == 0, result.output
        receipt = json.loads(result.output)
    else:
        receipt = quote(workflow.project, rid, direction, expected=planned["sha256"])
    assert receipt["actor"] == "human"
    assert quote(workflow.project, rid, direction, expected=planned["sha256"]) == receipt
    assert store.get(rid, "candidate/design") == original
    assert (await workflow.start(run_id=rid, allow_resume=False))["data"]["replans"] == 0

    complete_replan, begin_write, checkpoints = store.complete_replan, workflow.authoring.candidates.begin_write, store.checkpoints

    def after_reset(*args, **kwargs):
        complete_replan(*args, **kwargs)
        raise asyncio.CancelledError("design re-entry fault injection")

    def after_writer(*args, **kwargs):
        begin_write(*args, **kwargs)
        raise asyncio.CancelledError("design re-entry fault injection")

    def after_physical(run, values, **kwargs):
        checkpoints(run, values, **kwargs)
        if any(key.startswith("provider-result/design/review/") for key in values):
            raise asyncio.CancelledError("design re-entry fault injection")

    if interrupt:
        with monkeypatch.context() as injected:
            if interrupt == "reset":
                injected.setattr(store, "complete_replan", after_reset)
            elif interrupt == "writer":
                injected.setattr(workflow.authoring.candidates, "begin_write", after_writer)
            else:
                injected.setattr(store, "checkpoints", after_physical)
            with pytest.raises(asyncio.CancelledError, match="fault injection"):
                await workflow.start(run_id=rid)
        assert store.run(rid)["data"]["replans"] == 1
        assert store.run(rid)["status"] == "PAUSED"
    run = await workflow.start(run_id=rid)
    assert run["status"] == "PAUSED" and run["data"]["replans"] == 1
    assert run["data"]["pause_reason"] == "corrected_design_reentry_" + outcome
    assert (await workflow.start(run_id=rid)) == run
    stopped = quote(workflow.project, rid, direction, expected=planned["sha256"])["stop"]
    assert stopped["status"] == outcome and stopped["generation"] == 1
    assert rows(workflow, "proposal-recovery/count/") == correction_counts
    assert store.get(rid, "replanning/pending") is None
    history = store.get(rid, "recovery/gate-history/0")
    assert history["checkpoints"]["candidate/design"] == original
    assert {key: store.get(rid, key) for key in preserved} == preserved
    for key in ("invocation/" + operation, "invocation/" + child, "provider-result/" + child):
        assert history["checkpoints"][key] == preserved[key]
    new_permit = store.get(rid, history["pending"]["permit"])
    assert (new_permit["actor"], new_permit["phase"], new_permit["action"]["action"]) == ("human", "completed", "design")
    assert new_permit["authority_failure"]["evidence"]["review"] == original["review"]
    assert not any(store.get(rid, key) for key in ("design", "plan", "authority/accepted/design", "authority/correction"))
    starts = [ev["data"] for ev in store.events(rid) if ev["kind"] == "agent.started"][len(original_starts):]
    assert [ev["stage"] for ev in starts] == ([] if interrupt == "writer" else ["design", "review"])
    attempts = design_review_attempts(workflow)
    assert [row[0] for row in attempts] == ["original", "correction"] + ([] if interrupt == "writer" else ["successor"])
    successor = store.get(rid, "candidate/design")
    assert successor["spec"]["generation"] == 2
    if interrupt != "writer":
        authored = (workflow.project.parent / "inert-design-authors").read_text().splitlines()
        _, feedback, specification = json.loads(authored[-1])
        assert len(authored) == 2 and feedback["operator_direction"] == direction
        assert successor["request"]["controller_feedback"]["rejected_documents"] == original["metadata"]["document_refs"]
        assert successor["request"]["specification"] == store.get(rid, "clarify")
        assert specification["requirements"] == store.get(rid, "clarify")["requirements"]
        assert [ref["object"]["hash"] for ref in feedback["rejected_documents"]] == [
            ref["object"]["hash"] for ref in original["metadata"]["document_refs"]]
        assert attempts[-1][1:] == [successor["candidate"]["source"], successor["candidate"]["seal"]["hash"]]
        assert attempts[-1][2] != ref.seal["hash"]
    if outcome in {"approved", "rejected"}:
        assert successor["review"]["approved"] is (outcome == "approved")
    else:
        assert "review" not in successor


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize("drift", ["sandbox", "invocation", "cycle", "permit", "writer_cleanup",
                                  "executable", "authorization", "authorization_and_reset"])
async def test_operator_reentry_checks_completed_reset_before_author(workflow, monkeypatch, drift):
    rid = await retained_design_defect(workflow, monkeypatch)
    store = workflow.store
    ref, _ = design_review_operation(workflow, rid)
    candidate = workflow.authoring.candidates.record(ref)
    before = [evt for evt in store.events(rid) if evt["kind"] == "agent.spawned"]
    quote = design_rejection.design_reentry_quote(workflow.project, rid)
    design_rejection.design_reentry_quote(workflow.project, rid, expected=quote["sha256"])
    complete = store.complete_replan

    def interrupt(*args, **kwargs):
        complete(*args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as paused:
        paused.setattr(store, "complete_replan", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await workflow.start(run_id=rid)
    permit_key = store.get(rid, "recovery/gate-history/0")["pending"]["permit"]
    permit = store.get(rid, permit_key)
    if drift == "cycle":
        store.invalidate(rid, ["recovery/cycles/" + permit["cycle_id"]])
    elif drift == "permit":
        store.checkpoint(rid, permit_key, {**permit, "reason": "Offline changed permit"})
    elif drift == "writer_cleanup":
        store.invalidate(rid, ["candidate-cleanup/" + candidate["writer"]["attempt"]])
    elif drift == "executable":
        selection = workflow.config.resolve_ordinary("design")
        Path(selection["binary"]).resolve().write_bytes(Path("/usr/bin/false").read_bytes())
        assert workflow.config.resolve_ordinary("design")["fingerprint"] == selection["fingerprint"]
    elif drift.startswith("authorization"):
        retained = rows(workflow, design_rejection.CORRECTED)
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for key in retained:
                if key.endswith("/authorized") or drift == "authorization_and_reset" and key.endswith("/reset"):
                    delete_query_db(db, "SELECT slot_order FROM checkpoint_records WHERE run_id=? AND key=?", (rid, key))
        store.update(rid, status="RUNNING")  # The terminated controller left the committed reset status.
    else:
        cfg = workflow.config.load().model_dump(mode="json")
        if drift == "invocation":
            cfg["cleanup"]["interval_seconds"] += 1
        else:
            alternate = workflow.project.parent / "alternate-inert-sandbox"
            alternate.write_bytes(Path(workflow.sandbox.binary).read_bytes())
            alternate.chmod(0o700)
            cfg["sandbox_binary"] = str(alternate)
        write_json(workflow.config.path, cfg)
    restarted = WorkflowEngine(workflow.project)

    async def forbidden(*args, **kwargs):
        pytest.fail("Incomplete operator re-entry fell through to ordinary execution")

    monkeypatch.setattr(restarted, "_execute", forbidden)
    result = await restarted.start(run_id=rid)
    assert result["data"]["replans"] == 1
    assert result["data"]["pause_reason"] == "corrected_design_reentry_blocked"
    assert store.get(rid, "candidate/design") is None
    assert [evt for evt in store.events(rid) if evt["kind"] == "agent.spawned"] == before


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize(("stage", "boundary"), [
    ("design", "rejected"), ("review", "rejected"), ("design", "successor"), ("review", "executable"),
])
async def test_operator_reentry_rechecks_source_in_managed_claim(workflow, monkeypatch, stage, boundary):
    from auto_agents_2 import ordinary_managed_launch

    rid = await retained_design_defect(workflow, monkeypatch)
    store = workflow.store
    ref, parent = design_review_operation(workflow, rid)
    quote = design_rejection.design_reentry_quote(workflow.project, rid)
    design_rejection.design_reentry_quote(workflow.project, rid, expected=quote["sha256"])
    reserve = ordinary_managed_launch.reserve_owned_attempt
    attempted = []
    before = sum(evt["kind"] == "agent.spawned" for evt in store.events(rid))

    def change_before_claim(store, run, operation, provider, claim, **kwargs):
        if claim["stage"] == stage:
            attempted.append(operation)
            if boundary == "successor":
                writer = store.get(run, "authoring/" + digest(["design", 2]))
                (Path(writer["candidate"]["source"]) / "README.md").write_text("Changed offline writer input.")
            elif boundary == "executable":
                binary = workflow.config.resolve_ordinary("review")["binary"]
                Path(binary).resolve().write_bytes(Path("/usr/bin/false").read_bytes())
            else:
                (Path(ref.source) / "docs/aa2/design.md").write_text("Changed offline source boundary.")
        return reserve(store, run, operation, provider, claim, **kwargs)

    monkeypatch.setattr(ordinary_managed_launch, "reserve_owned_attempt", change_before_claim)
    result = await workflow.start(run_id=rid)
    assert result["data"]["pause_reason"] == "corrected_design_reentry_blocked"
    operation, = attempted
    assert store.get(rid, f"infra/{operation}/codex") is None
    assert store.get(rid, "provider-result/" + operation) is None
    assert store.get(rid, "invocation/" + parent)["recovered_from"] == parent + "/response-retry/1"
    assert sum(evt["kind"] == "agent.spawned" for evt in store.events(rid)) == before + (stage == "review")
    assert await workflow.start(run_id=rid) == result


@pytest.mark.parametrize(("workflow", "damage"), [
    ("design-format-negative", "dispute"), ("design-format-reentry-approved", "alias"),
    ("design-format-reentry-approved", "cleanup"), ("design-format-reentry-approved", "authority"),
    ("design-format-reentry-approved", "artifact"), ("design-format-reentry-approved", "after_authorization"),
    ("design-format-reentry-approved", "prototype"), ("design-format-reentry-approved", "git_filter"),
    ("design-format-reentry-approved", "worktree_filter"), ("design-format-reentry-approved", "migration_lock"),
    ("design-format-reentry-approved", "gitlink"),
], indirect=["workflow"])
async def test_operator_design_reentry_requires_exact_pure_defect_evidence(workflow, monkeypatch, damage):
    rid = await retained_design_defect(workflow, monkeypatch)
    store = workflow.store
    _, parent = design_review_operation(workflow, rid)
    phase = store.get(rid, "candidate/design")
    quote = design_rejection.design_reentry_quote
    if damage == "alias":
        key = "invocation/" + parent
        store.checkpoint(rid, key, {**store.get(rid, key), "recovered_from": parent})
    elif damage == "cleanup":
        physical = store.get(rid, "provider-result/" + phase["review_correction"])
        store.invalidate(rid, ["provider-cleanup/" + physical["attempt"]])
    elif damage == "authority":
        store.invalidate(rid, ["authority/reviews/" + digest(phase["review"])])
    elif damage == "artifact":
        store.checkpoint(rid, "candidate/design", {**phase, "review_artifact": {**phase["review_artifact"], "hash": "0" * 64}})
    elif damage in {"git_filter", "worktree_filter"}:
        planned = quote(workflow.project, rid)
        if damage == "worktree_filter":
            git(workflow.project, "config", "--local", "extensions.worktreeConfig", "true")
            integration = store.root / "worktrees" / rid / "integration"
            git(integration, "config", "--worktree", "filter.aa2-fixture.clean", "/usr/bin/true")
        else:
            git(workflow.project, "config", "--local", "filter.aa2-fixture.clean", "/usr/bin/true")
        with pytest.raises(StateConflict, match="git_filter_observation_unsupported"):
            quote(workflow.project, rid, expected=planned["sha256"])
    elif damage == "migration_lock":
        lock = store.root / "migration.lock"
        lock.unlink()
        names = {path.name for path in store.root.iterdir()}
        with pytest.raises(StateConflict):
            quote(workflow.project, rid)
        assert not lock.exists() and {path.name for path in store.root.iterdir()} == names
    elif damage == "gitlink":
        from auto_agents_2 import skill_origin

        planned = quote(workflow.project, rid)
        integration = store.root / "worktrees" / rid / "integration"
        head = git(integration, "rev-parse", "HEAD")
        git(integration, "update-index", "--add", "--cacheinfo", f"160000,{head},offline-submodule")
        observe = skill_origin.observe_git

        def without_status(work, *args, **kwargs):
            assert args[0] != "status", "Status reached a checkout with an index gitlink"
            return observe(work, *args, **kwargs)

        monkeypatch.setattr(skill_origin, "observe_git", without_status)
        with pytest.raises(StateConflict, match="integration checkout with gitlinks"):
            quote(workflow.project, rid, expected=planned["sha256"])
    elif damage == "prototype":
        from auto_agents_2 import prototype_admission
        from auto_agents_2.ordinary_managed_launch import controller_lock

        planned = quote(workflow.project, rid)
        with controller_lock(store.root), store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            store._put(db, rid, prototype_admission.SELECTION, {"phase": "pending"}, prototype_admission=True)
        with pytest.raises(prototype_admission.Blocked, match="admission is pending"):
            quote(workflow.project, rid, expected=planned["sha256"])
        assert not rows(workflow, design_rejection.CORRECTED)
    elif damage == "after_authorization":
        planned = quote(workflow.project, rid)
        quote(workflow.project, rid, expected=planned["sha256"])
        (Path(phase["candidate"]["source"]) / "docs/aa2/design.md").write_text("Stale architecture.")
        assert (await workflow.start(run_id=rid))["data"]["replans"] == 0
    if damage not in {"after_authorization", "prototype", "git_filter", "worktree_filter", "migration_lock", "gitlink"}:
        with pytest.raises(StateConflict):
            quote(workflow.project, rid)
        assert not rows(workflow, design_rejection.CORRECTED)
    assert [attempt[0] for attempt in design_review_attempts(workflow)] == ["original", "correction"]
    assert store.get(rid, "replanning/pending") is None


@pytest.mark.parametrize("workflow", ["design-format-twice"], indirect=True)
async def test_native_architecture_exhausted_format_correction_does_not_advance_gate(workflow, monkeypatch):
    store = workflow.store
    answers = []

    async def approve(question):
        assert question["key"].startswith("recovery-cycle/") and "recheck" in question["prompt"]
        answers.append(question["key"])
        return "y"

    monkeypatch.setattr(workflow, "_ask", WorkflowEngine._ask.__get__(workflow))
    monkeypatch.setattr(workflow, "question_handler", approve)
    run = await start(workflow)
    assert run["status"] == "PAUSED" and run["data"]["last_error"] == RecoveryPathExhausted.code

    rid = store.current()["id"]
    ref, operation = design_review_operation(workflow, rid)
    child = operation + "/response-retry/1"
    assert store.get(rid, "design") is None and store.get(rid, "authority/accepted/design") is None
    assert store.get(rid, "replanning/pending") is None and store.get(rid, "authority/correction") is None
    assert not store.get(rid, "candidate/design").get("review")
    (permit,) = rows(workflow, "recovery/permits/").values()
    assert permit["phase"] == "completed"
    assert permit["outcome"] == {"status": "invalid_structured_response"}
    assert store.get(rid, "provider-result/" + child) is None and store.get(rid, "invocation/" + operation) is None
    claim = store.get(rid, "infra/" + child + "/codex")
    failure = workflow.artifacts.json(store.get(rid, "provider-failure/" + claim["attempt"]))
    assert failure["category"] == "controller_rejected" and failure["returncode"] == 0
    assert store.get(rid, "proposal-recovery/count/proposal/" + digest(["review", operation])) == 2
    run = await workflow.start(run_id=rid)
    assert run["status"] == "PAUSED" and run["data"]["last_error"] == RecoveryPathExhausted.code
    assert len(answers) == 1 and not decision_starts(workflow)
    assert design_review_attempts(workflow) == [
        ["original", ref.source, ref.seal["hash"]], ["correction", ref.source, ref.seal["hash"]]]


@pytest.mark.parametrize("interrupt", [None, "managed", "decision", "missing-cleanup", "missing-rule", "cached-initial"],
                         ids=["normal", "raw-result", "settled-result", "lost-managed-cleanup", "lost-rule-receipt",
                              "cached-initial-review"])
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

    if interrupt == "cached-initial":
        checkpoint = store.checkpoint

        def stop_after_initial_review(run, key, value):
            checkpoint(run, key, value)
            if key == "candidate/design" and value.get("review", {}).get("approved"):
                raise asyncio.CancelledError("Cached initial review")

        with monkeypatch.context() as pause:
            pause.setattr(store, "checkpoint", stop_after_initial_review)
            with pytest.raises(asyncio.CancelledError, match="Cached initial review"):
                await start(workflow)
        rid = store.current()["id"]
        assert store.get(rid, "design") is None
        _, operation = design_review_operation(workflow, rid)
        assert store.get(rid, "provider-result/" + operation)
        assert store.get(rid, "invocation/" + operation + "/response-retry/1") is None
        spawn_count = sum(event["kind"] == "agent.spawned" for event in store.events(rid))
        with pytest.raises(asyncio.CancelledError, match="Architecture accepted"):
            await workflow.start(run_id=rid, provider="codex")
        assert sum(event["kind"] == "agent.spawned" for event in store.events(rid)) == spawn_count
    elif interrupt:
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
    if interrupt in {"managed", "decision"}:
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
