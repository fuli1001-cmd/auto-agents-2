"""Isolated evidence-record/dispatch contracts; no native qualification."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_review_evidence import history_fixture
from test_workflow import CodingAgent, engine

from auto_agents_2.delivery_design_reentry import (
    DeliveryDesignReentry,
    _final_review_dispatch,
    require_task_inspection_dispatch,
)
from auto_agents_2.evidence import invocation_identity
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.source_history import SourceHistory
from auto_agents_2.workspace import git

candidate = candidate_fixture


@pytest.mark.parametrize("damage", [None, "cache", "proposal"])
def test_final_history_freezes_real_old_change_proposals_then_consumes_readonly(candidate, monkeypatch, damage):
    service, ref, project = candidate
    workflow, rid = engine(project, CodingAgent()), ref.run
    workflow.store.checkpoint(rid, "baseline", git(project, "rev-parse", "HEAD"))
    key = "delivery/design-reentry/history-fixture"
    owner = DeliveryDesignReentry(workflow)
    workflow.store.checkpoint(rid, "recovery/task-baselines/T1/history-fixture", {
        "previous_task": {"phase": "rejected", "implementation": {"summary": "Explicit synthetic unaccepted old proposal",
            "changes": [{"path": "app.py", "operation": "write", "content": "old proposal\n"}]}}})
    plan = SimpleNamespace(tasks=[SimpleNamespace(allowed_paths=["app.py"])])
    checked = {"candidate": ref.model_dump(), "fixture": "history-input-only, no verified checks or acceptance"}
    workflow.store.checkpoints(rid, {"plan": {"tasks": [{"allowed_paths": ["app.py"]}]},
                                    key + "/final-checks": checked})
    # Only isolate history production here. The production-path test separately
    # proves the full candidate/check/owner admission before this component.
    monkeypatch.setattr(owner, "require_final_checks", lambda *args: (None, None, ref, None, plan, None, None, None, checked))
    record = owner.prepare_final_review_history(rid, key)
    from auto_agents_2.candidate_workspace import source_identity_scope
    from auto_agents_2.workspace import tree_hash
    data = service.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        assert record["source_hash"] == tree_hash(Path(ref.source))
    assert record["source_hash"] != tree_hash(Path(ref.source))
    proof = workflow.artifacts.json(workflow.store.get(rid, key + "/final-review/history"))
    assert proof["record"] == record and proof["manifest"]["proposals"]
    proposal = proof["manifest"]["proposals"][0]["content"]
    assert workflow.artifacts.json(proposal)["changes"][0]["content"] == "old proposal\n"
    if damage == "cache":
        workflow.store.checkpoint(rid, proof["key"], None)
    elif damage == "proposal":
        (workflow.artifacts.root / proposal["hash"][:2] / proposal["hash"]).unlink()
    def no_production(*args, **kwargs):
        pytest.fail("An existing history producer cannot collect or put again")
    monkeypatch.setattr(workflow.artifacts, "put", no_production)
    monkeypatch.setattr(SourceHistory, "collect_plan", no_production)
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if damage:
            with pytest.raises(StateConflict):
                owner.require_final_review_history(db, rid, key)
        else:
            assert owner.require_final_review_history(db, rid, key) == record
    if damage:
        with pytest.raises(StateConflict):
            owner.prepare_final_review_history(rid, key)
    else:
        assert owner.prepare_final_review_history(rid, key) == record


@pytest.mark.parametrize("damage", [None, "result", "artifact", "cleanup", "identity"])
def test_nested_transport_completion_consumes_original_result_artifact_and_cleanup(tmp_path, monkeypatch, damage):
    workflow, rid, _, _ = history_fixture(tmp_path)
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox)
    monkeypatch.setattr(router, "effective", lambda *args: {"provider": workflow.config.load().active_provider,
        "fingerprint": "explicit-synthetic-provider-input"})
    workflow.agent = router
    owner = DeliveryDesignReentry(workflow)
    raw = ReviewResult(approved=True, summary="Synthetic receipt linkage only").model_dump()
    artifact = workflow.artifacts.put(raw, "verify")
    operation = "delivery/design-reentry/transport-fixture/final-review"
    request = {"fixture": "explicit synthetic transport semantic request"}
    identity = invocation_identity("verify", request, ReviewResult, tmp_path, workflow.config.load(),
        execution=router.execution_identity("verify"))
    receipt = {"version": 1, "attempt": "explicit-synthetic-attempt", "identity": identity,
        "artifact": artifact, "cleanup_record": str(workflow.store.root / "processes" / "synthetic-already-cleaned.json")}
    response = {"attempt": receipt["attempt"], "artifact": artifact, "usage": {}}
    workflow.store.checkpoint(rid, "provider-result/" + operation, response)
    invocation = {"artifact": artifact, "result": raw, "provider_receipt": receipt}
    if damage == "result":
        workflow.store.checkpoint(rid, "provider-result/" + operation, None)
    elif damage == "artifact":
        (workflow.artifacts.root / artifact["hash"][:2] / artifact["hash"]).unlink()
    elif damage == "cleanup":
        receipt["cleanup_record"] = ""
    elif damage == "identity":
        receipt["identity"] = "Preserve arbitrary nonempty transport identity"
    kwargs = {"stage": "verify", "request": request, "schema": ReviewResult, "workspace": tmp_path}
    if damage:
        with pytest.raises(StateConflict):
            owner.invocation_transport(rid, operation, invocation, **kwargs)
    else:
        assert owner.invocation_transport(rid, operation, invocation, **kwargs) == {
            "mode": "native_transport", "receipt": receipt, "provider_result": response}


@pytest.mark.parametrize("changed", ["context", "schema"])
async def test_engine_final_review_last_storage_boundary_checks_actual_outgoing_materials(tmp_path, monkeypatch, changed):
    workflow, rid, _, _ = history_fixture(tmp_path)
    request = {"fixture": "original outgoing context"}
    def guard():
        return None  # Full owner guards are covered by the production fixture.
    guard.request = (dict(request), ReviewResult.model_json_schema())
    ref = SimpleNamespace(source=str(tmp_path))
    operation = "delivery/design-reentry/dispatch-fixture/final-review"
    async def boundary(*args, **kwargs):
        if changed == "context":
            request["fixture"] = "Preserve changed outgoing context"
        else:
            monkeypatch.setattr(ReviewResult, "model_json_schema", classmethod(lambda cls, **kwargs: {"fixture": "changed actual schema"}))
    async def no_call(*args, **kwargs):
        pytest.fail("Changed actual outgoing materials must prevent the agent call")
    monkeypatch.setattr(workflow, "_storage_boundary", boundary)
    monkeypatch.setattr(workflow.agent, "invoke", no_call)
    token = _final_review_dispatch.set((guard, rid, ref, None, operation))
    try:
        # No candidate access is needed for this isolated hook test; the exact
        # expected access below is None, matching this actual Engine call.
        with pytest.raises(StateConflict, match="actual outgoing request/schema"):
            await workflow._invoke_once("verify", request, ReviewResult, tmp_path, rid, operation, True,
                                        interactive_retry=False)
    finally:
        _final_review_dispatch.reset(token)


def test_final_review_native_hook_compares_semantic_context_and_keeps_material_probe_contract(tmp_path):
    calls = []
    def guard():
        calls.append(True)
    guard.request = ({"fixture": "original semantic context"}, ReviewResult.model_json_schema())
    ref, access = SimpleNamespace(source=str(tmp_path)), object()
    token = _final_review_dispatch.set((guard, "run", ref, access, "review-operation"))
    try:
        with pytest.raises(StateConflict, match="actual outgoing request/schema"):
            require_task_inspection_dispatch("verify", tmp_path, "run", "review-operation", access,
                context={"fixture": "changed native semantic context"}, schema=ReviewResult)
        require_task_inspection_dispatch("material_probe", tmp_path / "isolated-probe", "run", "probe", None)
        assert len(calls) == 2
    finally:
        _final_review_dispatch.reset(token)


@pytest.mark.parametrize("changed", ["context", "schema"])
async def test_actual_router_last_preparation_rejects_changed_final_review_materials_before_spawn(tmp_path, monkeypatch, changed):
    from auto_agents_2.candidate_workspace import WorkspaceAccess
    from auto_agents_2.transports import CodexTransport
    from auto_agents_2.util import digest
    workflow, rid, _, _ = history_fixture(tmp_path)
    assert workflow.store.get(rid, "skills/policy") is None  # Genuine historical fixture admission; never stripped.
    native = workflow.store.root / "synthetic-no-launch-native"
    native.mkdir()
    transport = CodexTransport()
    monkeypatch.setattr(transport, "native_home", lambda _: native)
    router = ProviderRouter(workflow.config, workflow.store, workflow.sandbox, transports={"codex": transport})
    effective = {"kind": "codex", "provider": "codex", "binary": "/usr/bin/false", "model": "EXAMPLE_MODEL",
        "effort": "high", "native_profile": "", "level": "fixture", "prompt_profile": "", "args": [],
        "environment": {"CODEX_HOME": str(native)}, "fingerprint": digest("no-launch-final-review-boundary")}
    monkeypatch.setattr(router, "effective", lambda *args: effective)
    monkeypatch.setattr(router, "_prepare_context", lambda *args: SimpleNamespace(
        payload={"fixture": "inlined synthetic final review"}, version="fixture-inline", purpose="review",
        selections=[], reference_map={}))
    context = {"fixture": "original semantic final review"}
    access = WorkspaceAccess(mode="read_only", purpose="final_review")
    ref, operation = SimpleNamespace(source=str(tmp_path)), "delivery/design-reentry/router-fixture/final-review"
    def guard():
        return None
    guard.request = (dict(context), ReviewResult.model_json_schema())
    argv, reached = transport.argv, []
    def replace(*args, **kwargs):
        result = argv(*args, **kwargs)
        reached.append(True)
        if changed == "context":
            context["fixture"] = "Preserve changed semantic request after transport preparation"
        else:
            monkeypatch.setattr(ReviewResult, "model_json_schema", classmethod(lambda cls, **kwargs: {"fixture": "changed actual schema"}))
        return result
    async def no_spawn(*args, **kwargs):
        pytest.fail("Actual Router final guard must reject before any provider spawn")
    monkeypatch.setattr(transport, "argv", replace)
    monkeypatch.setattr(router.sandbox, "spawn", no_spawn)
    token = _final_review_dispatch.set((guard, rid, ref, access, operation))
    try:
        with pytest.raises(StateConflict, match="actual outgoing request/schema"):
            await router.invoke("verify", context, ReviewResult, tmp_path, rid, operation, True, access=access)
        assert reached == [True]
        assert workflow.store.get(rid, "provider-result/" + operation) is None
    finally:
        _final_review_dispatch.reset(token)


def test_final_design_context_reuses_actual_consumer_transaction(tmp_path, monkeypatch):
    from auto_agents_2.design_documents import DesignDocuments
    from auto_agents_2.util import digest
    workflow, rid, _, _ = history_fixture(tmp_path)
    document = {"summary": "Synthetic transaction wiring only"}
    pending = {"output_protocol": "workspace-files-v1", "integrated": True, "metadata": document,
               "delivery_design_reentry": "delivery/design-reentry/context-fixture"}
    workflow.store.checkpoints(rid, {"design": document, "candidate/design": pending})
    record = {"origin": "candidate/design", "specification_hash": digest(workflow.store.get(rid, "clarify")),
              "independent_review": {"approved": True}}
    monkeypatch.setattr(DesignDocuments, "evidence", lambda *args: {"records": [record]})
    monkeypatch.setattr(workflow.authority, "accepted", lambda *args: True)
    seen = []
    def same_transaction(owner, db, run, key):
        assert db.in_transaction and run == rid and key == pending["delivery_design_reentry"]
        seen.append(db)
    def no_writer(*args):
        pytest.fail("Design context inside final publication cannot open a nested writer")
    monkeypatch.setattr(DeliveryDesignReentry, "require_current_db", same_transaction)
    monkeypatch.setattr(DeliveryDesignReentry, "require_current", no_writer)
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        assert workflow._task_design_context(rid, tmp_path, db=db)["design_review"]["status"] == "approved"
        assert seen == [db]


def test_retained_task_command_preparation_fault_cannot_write_under_reader_transaction(tmp_path, monkeypatch):
    from auto_agents_2.models import Command
    from auto_agents_2.task_plan_continuity import retained_commands
    workflow, rid, _, _ = history_fixture(tmp_path)
    task = SimpleNamespace(checks=[Command(argv=["producer-one"], inputs=["frontend/src"], outputs=["dist"]),
                                  Command(argv=["producer-two"], inputs=["frontend/src"], outputs=["dist"])])
    plan = SimpleNamespace(runtime_prepare=[])
    def no_publication(*args, **kwargs):
        pytest.fail("A readonly retained proof must not publish preparation recovery")
    monkeypatch.setattr(workflow.store, "checkpoint", no_publication)
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        before = workflow.store.checkpoint_rows_db(db, rid, iterate_all=True)
        with pytest.raises(StateConflict, match="command preparation changed"):
            retained_commands(task, tmp_path, plan)
        assert workflow.store.checkpoint_rows_db(db, rid, iterate_all=True) == before


@pytest.mark.parametrize("declared", [False, True])
def test_final_review_preserves_normal_frontend_clarification_and_browser_gate(tmp_path, monkeypatch, declared):
    import json

    from auto_agents_2.engine import Replan
    from auto_agents_2.profiles import ProjectProfile
    workflow, rid, _, _ = history_fixture(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"react": "EXAMPLE_VERSION"}}))
    assert ProjectProfile.detect(tmp_path, workflow.config.load().project_profile).has_frontend
    owner, key = DeliveryDesignReentry(workflow), "delivery/design-reentry/frontend-classification-fixture"
    pending = {"request": {"specification": {"frontend": declared}}}
    ref = SimpleNamespace(source=str(tmp_path))
    monkeypatch.setattr(owner, "require_final_checks", lambda *args: (None, pending, ref, None, None, None, None, None, {"passed": True}))
    with workflow.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if declared:
            with pytest.raises(StateConflict, match="browser observation"):
                owner.final_review_materials(db, rid, key)
        else:
            with pytest.raises(Replan) as caught:
                owner.final_review_materials(db, rid, key)
            assert caught.value.stage == "clarify"
        assert workflow.store.checkpoint_get_db(db, rid, key + "/final-review/input") is None
        assert workflow.store.checkpoint_get_db(db, rid, key + "/final-acceptance/input") is None



@pytest.mark.parametrize("case", ["corrected", "stale_again", "unknown_dispatch"])
async def test_exact_owned_final_review_correction_uses_current_authority_and_no_more_than_one_retry(
        candidate, monkeypatch, case):
    import asyncio

    from authority_review_fixtures import authority_review, seed_original
    from test_decisions import ApprovingAgent

    from auto_agents_2.candidate_workspace import source_identity_scope
    from auto_agents_2.delivery_review_correction import project_controls
    from auto_agents_2.errors import RecoveryPathExhausted

    service, ref, project = candidate
    agent = ApprovingAgent()
    workflow, rid = engine(project, agent), ref.run
    seed_original(workflow, rid)
    data = service.record(ref)
    work = Path(ref.source)
    access = workflow._final_review_access(ref)
    operation = "delivery/design-reentry/owned-correction-fixture/final-review"
    raw = {"project": workflow.contexts.build(work)}
    calls = []
    original = agent.invoke

    async def invoke(stage, request, schema, path, run, key, fresh=False, *, access=None):
        assert path == work and run == rid and fresh
        calls.append((stage, key))
        if stage == "decision":
            assert access.purpose == "decision" and access.candidate == ref
            return await original(stage, request, schema, path, run, key, fresh=fresh, access=access)
        if key != operation and case == "unknown_dispatch":
            raise asyncio.CancelledError("fixture interrupted an actual guarded correction")
        verdict = authority_review(request)
        if key == operation or case == "stale_again":
            response = verdict.model_dump()
            response["authority"]["basis_hash"] = "0" * 64
            return schema.model_validate(response)
        assert access.purpose == "final_review" and access.candidate == ref
        assert request["validation_feedback"]["attempt"] == 1
        return schema.model_validate(verdict.model_dump())

    monkeypatch.setattr(agent, "invoke", invoke)
    owner = DeliveryDesignReentry(workflow)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        request, schema = workflow._prepare_invocation_context("verify", raw, ReviewResult, work, rid, operation, access)

        inputs = workflow.artifacts.put({"version": 1, "candidate": ref.model_dump(),
            "operation": operation, "request": request}, "delivery_final_review_input")
        workflow.store.checkpoint(rid, operation + "/input", inputs)
        design_owner = operation.removesuffix("/final-review")
        with workflow.store.connect() as db:
            db.execute("BEGIN")
            baseline_guards = owner._guards(db, rid, ())

        def guard(db=None):
            service.verify_seal(ref, ref.seal)
            if db is None:
                with workflow.store.connect() as connection:
                    connection.execute("BEGIN")
                    return guard(connection)
            expected, extra = {}, []
            project_controls(workflow, db, rid, design_owner, expected, extra)
            assert owner._final_input_guards(db, rid, design_owner) == baseline_guards
            actual = {item: value for prefix in ("recovery/permits/", "recovery/cycles/")
                      for item, value in workflow.store.checkpoint_rows_db(db, rid, prefix=prefix)}
            assert actual == expected and set(extra) == expected.keys()

        guard.request = request, schema.model_json_schema()
        token = _final_review_dispatch.set((guard, rid, ref, access, operation))
        try:
            if case == "unknown_dispatch":
                with pytest.raises(asyncio.CancelledError):
                    await workflow._invoke("verify", raw, ReviewResult, work, rid, operation, True,
                        interactive_retry=False, workspace_access=access)
                assert workflow.store.get(rid, operation + "/correction/launch")
                with pytest.raises(StateConflict, match="without exact completed response; do not replay"):
                    await workflow._invoke("verify", raw, ReviewResult, work, rid, operation, True,
                        interactive_retry=False, workspace_access=access)
                assert workflow.store.get(rid, "invocation/" + operation) is None
            elif case == "stale_again":
                with pytest.raises(RecoveryPathExhausted):
                    await workflow._invoke("verify", raw, ReviewResult, work, rid, operation, True,
                        interactive_retry=False, workspace_access=access)
                assert workflow.store.get(rid, "invocation/" + operation) is None
            else:
                result = await workflow._invoke("verify", raw, ReviewResult, work, rid, operation, True,
                    interactive_retry=False, workspace_access=access)
                saved = owner.invocation_receipt(rid, "verify", operation, ref, access, request, schema)
                assert result.approved and saved["recovered_from"] == operation + "/response-retry/1"
                assert saved["result"] == result.model_dump()
        finally:
            _final_review_dispatch.reset(token)

    assert [stage for stage, _ in calls] == ["verify", "decision", "verify"]
    assert calls[-1][1] == operation + "/response-retry/1"
    assert not workflow.store.pending(rid)
    guard()
    finished = workflow.store.get(rid, operation + "/correction/finish")
    # A genuine foreign budget produces a different snapshot; only the two
    # exact correction rows are projected, never arbitrary control changes.
    workflow.store.checkpoint(rid, "rounds/unrelated-fixture", {"round": 9})
    with workflow.store.connect() as db:
        db.execute("BEGIN")
        assert owner._final_input_guards(db, rid, design_owner) == {
            **baseline_guards, "rounds/unrelated-fixture": {"round": 9}}
    if case == "unknown_dispatch":
        assert finished is None
    else:
        assert finished["outcome"]["status"] == ("invalid_structured_response" if case == "stale_again" else "response_validated")
