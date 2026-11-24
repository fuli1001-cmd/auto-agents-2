"""Exercise the actual managed pre-spawn boundary without starting a process."""
import json
from pathlib import Path

import pytest
from test_candidate_workspace import sealed
from test_ordinary_provider_ticket import make_spec, product, source  # noqa: F401

from auto_agents_2 import ordinary_managed_launch as launch
from auto_agents_2.authoring import author_context
from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.models import IntakeMetadata, ReviewResult
from auto_agents_2.ordinary_provider_ticket import coverage_source
from auto_agents_2.provider_admission import SharedProviderUnqualified
from auto_agents_2.store import Store
from auto_agents_2.util import digest


class RefusedSupervisorCreation(OSError):
    pass


@pytest.fixture
def writer(product):
    engine, source, alias, _, _ = product
    store, run = engine.store, source.run
    spec = make_spec(source)
    candidates = engine.authoring.candidates
    ref = candidates.create(spec, source.base)
    access = candidates.begin_write(ref, attempt="fixture-logical-author")
    raw = {"raw_requirements": "Preserve local behavior."}
    context = author_context(spec, raw)
    store.checkpoints(run, {
        "candidate/clarify": {"spec": spec.model_dump(), "base": source.base, "request": raw, "phase": "authoring"},
        "authoring/" + digest([spec.operation, spec.generation]): {
            "candidate": ref.model_dump(), "access": access.model_dump(), "context": context,
            "status": "dispatched", "attempt": "fixture-logical-author",
        },
    })
    work = Path(ref.source)
    request = {"stage": "clarify", "context": context, "schema": IntakeMetadata, "workspace": work,
               "run": run, "operation": "clarify/workspace/1", "fresh": True, "access": access}
    return engine, request, alias


def prepared(engine, request):
    work = request["workspace"]
    command = ["/fixture-supervisor-command", "bound synthetic argv"]
    # This sentinel must not be included in claim, receipts, or repr.
    env = {"PATH": "/fixture-runtime", "SYNTHETIC_CHILD_INPUT": "TEST_ENVIRONMENT_NOT_FOR_RECORD"}
    ticket = engine.agent.ordinary_ticket(
        request["stage"], request["context"], request["schema"], work, request["run"],
        request["operation"], request["fresh"], request["access"])
    quote = launch.prepare(engine.agent, ticket, **request, transport_attempt="fixture-physical-attempt",
                           command=command, env=env, paths=[work])
    values = command, work, env, engine.store.root, [work]
    return quote, values


def forbid_spawn(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A blocked owned claim reached subprocess creation")
    monkeypatch.setattr("auto_agents_2.managed_process.asyncio.create_subprocess_exec", unexpected)


def slot(request, alias):
    return "infra/" + request["operation"] + "/" + alias


async def test_product_gate_remains_closed_even_with_valid_owned_quote(writer, monkeypatch):
    engine, request, alias = writer
    forbid_spawn(monkeypatch)
    with launch.controller_lock(engine.store.root):
        quote, values = prepared(engine, request)
        with pytest.raises(SharedProviderUnqualified):
            await spawn_managed(*values, _ordinary_launch=quote)
    assert engine.store.get(request["run"], slot(request, alias)) is None
    assert list((engine.store.root / "processes").glob("*.json")) == []


async def test_durable_unique_claim_precedes_actual_subprocess_boundary(writer, monkeypatch):
    engine, request, alias = writer
    key, run = slot(request, alias), request["run"]
    seen = []
    monkeypatch.setattr(launch, "require_shared_runtime", lambda *a, **kwargs: None)
    monkeypatch.setattr(launch, "_require_projection", lambda *a: None)  # isolated transaction fixture

    async def creation_refused(*argv, **kwargs):
        claim = Store(engine.project, readonly=True).get(run, key)
        assert claim["status"] == "reserved" and claim["pending"] is True
        assert claim["process_record"] == argv[4]
        record = json.loads(Path(argv[4]).read_text())
        assert record["status"] == "starting"
        assert claim["attempt"] == "fixture-physical-attempt" and claim["logical_attempt"] == "fixture-logical-author"
        assert "TEST_ENVIRONMENT_NOT_FOR_RECORD" not in json.dumps(claim)
        assert not Store(engine.project, readonly=True).get(run, "provider-result/" + request["operation"])
        seen.append(claim)
        raise RefusedSupervisorCreation("synthetic process creation refused before starting any process")

    monkeypatch.setattr("auto_agents_2.managed_process.asyncio.create_subprocess_exec", creation_refused)
    # A separately owned descendant operation is not an alternate provider
    # reservation for its parent.
    engine.store.checkpoint(run, "infra/" + request["operation"] + "/child/other", {
        "kind": "ordinary_shared_provider", "operation": request["operation"] + "/child", "pending": True,
    })
    with launch.controller_lock(engine.store.root):
        quote, values = prepared(engine, request)
        assert "TEST_ENVIRONMENT_NOT_FOR_RECORD" not in repr(quote)
        assert engine.store.get(run, key) is None
        with pytest.raises(RefusedSupervisorCreation):
            await spawn_managed(*values, _ordinary_launch=quote)
        with pytest.raises(PolicyViolation, match="occupied"):
            await spawn_managed(*values, _ordinary_launch=quote)
    claim, = seen
    assert engine.store.get(run, key) == claim
    assert engine.store.get(run, "invocation/" + request["operation"]) is None
    assert engine.store.get(run, "provider-result/" + request["operation"]) is None
    assert engine.store.get(run, "candidate-cleanup/fixture-logical-author") is None
    assert list((engine.store.root / "processes").glob("*.json")) == []


async def test_qualification_without_compiled_native_binding_does_not_authorize_spawn(writer, monkeypatch):
    engine, request, alias = writer
    forbid_spawn(monkeypatch)
    monkeypatch.setattr(launch, "require_shared_runtime", lambda *a, **kwargs: None)
    with launch.controller_lock(engine.store.root):
        quote, values = prepared(engine, request)
        with pytest.raises(PolicyViolation, match="trusted built-in native projection"):
            await spawn_managed(*values, _ordinary_launch=quote)
    assert engine.store.get(request["run"], slot(request, alias)) is None


async def test_changed_inputs_writer_reservation_and_reacquired_lock_refuse_before_spawn(writer, monkeypatch):
    engine, request, alias = writer
    forbid_spawn(monkeypatch)
    monkeypatch.setattr(launch, "require_shared_runtime", lambda *a, **kwargs: None)
    monkeypatch.setattr(launch, "_require_projection", lambda *a: None)  # isolated transaction fixture
    with launch.controller_lock(engine.store.root):
        quote, values = prepared(engine, request)
        changed = list(values)
        changed[2] = values[2] | {"SYNTHETIC_CHILD_INPUT": "different already-prepared env"}
        with pytest.raises(PolicyViolation, match="inputs or controller changed"):
            await spawn_managed(*changed, _ordinary_launch=quote)
        launch_key = "candidate-dispatch/" + request["access"].lease
        engine.store.checkpoint(request["run"], launch_key, {"status": "reserved"})
        with pytest.raises(PolicyViolation, match="occupied"):
            await spawn_managed(*values, _ordinary_launch=quote)
        engine.store.checkpoint(request["run"], launch_key, None)
    # The very same PID now owns the lock again, but not the same acquisition.
    with launch.controller_lock(engine.store.root):
        with pytest.raises(PolicyViolation, match="lock acquisition"):
            await spawn_managed(*values, _ordinary_launch=quote)
    assert engine.store.get(request["run"], slot(request, alias)) is None


@pytest.mark.parametrize("mutation", ["cancel", "paused", "invocation", "result", "other-provider", "writer-slot"])
async def test_atomic_claim_checks_ownership_after_revalidation(writer, monkeypatch, mutation):
    engine, request, alias = writer
    forbid_spawn(monkeypatch)
    monkeypatch.setattr(launch, "require_shared_runtime", lambda *a, **kwargs: None)
    monkeypatch.setattr(launch, "_require_projection", lambda *a: None)  # isolated transaction fixture
    reserve = launch.reserve_owned_attempt

    def mutate_then_reserve(store, run, operation, *args, **kwargs):
        if mutation == "cancel":
            store.checkpoint(run, "control/cancel", True)
        elif mutation == "paused":
            store.update(run, status="PAUSED")
        elif mutation == "other-provider":
            store.checkpoint(run, "infra/" + operation + "/older/team-provider", {
                "kind": "ordinary_shared_provider", "operation": operation, "pending": True,
            })
        elif mutation == "writer-slot":
            store.checkpoint(run, "candidate-dispatch/" + request["access"].lease, {"status": "reserved"})
        else:
            prefix = "invocation/" if mutation == "invocation" else "provider-result/"
            store.checkpoint(run, prefix + operation, {"fixture": "pre-existing receipt"})
        return reserve(store, run, operation, *args, **kwargs)

    monkeypatch.setattr(launch, "reserve_owned_attempt", mutate_then_reserve)
    with launch.controller_lock(engine.store.root):
        quote, values = prepared(engine, request)
        with pytest.raises(PolicyViolation, match="ownership changed or its launch is occupied"):
            await spawn_managed(*values, _ordinary_launch=quote)
    assert engine.store.get(request["run"], slot(request, alias)) is None


async def test_atomic_claim_refuses_review_after_basis_changes(product, monkeypatch):
    engine, source, alias, _, _ = product
    forbid_spawn(monkeypatch)
    monkeypatch.setattr(launch, "require_shared_runtime", lambda *a, **kwargs: None)
    monkeypatch.setattr(launch, "_require_projection", lambda *a: None)  # isolated transaction fixture
    candidates, store, run = engine.authoring.candidates, engine.store, source.run
    spec = make_spec(source)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda _: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    assessment = IntakeMetadata(summary="current assessment").model_dump()
    store.checkpoint(run, "candidate/clarify", {"spec": spec.model_dump(), "candidate": ref.model_dump(),
                                                "metadata": assessment, "phase": "sealed"})
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    work, stage, operation = Path(ref.source), "coverage_review", "coverage-review/0"
    actual_reserve = launch.reserve_owned_attempt

    def change_basis(store, run, *args, **kwargs):
        store.checkpoint(run, "clarify_context", {"fixture": "new governing context"})
        return actual_reserve(store, run, *args, **kwargs)

    monkeypatch.setattr(launch, "reserve_owned_attempt", change_basis)
    data = candidates.record(ref)
    with (launch.controller_lock(store.root), coverage_source(store, ref, operation),
          source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"])):
        context, schema = engine._prepare_invocation_context(stage,
            {"assessment": assessment, "candidate_seal": ref.seal}, ReviewResult, work, run, operation, access)
        request = {"stage": stage, "context": context, "schema": schema, "workspace": work,
                   "run": run, "operation": operation, "fresh": True, "access": access}
        quote, values = prepared(engine, request)
        assert quote.ticket.role == "read_only"
        with pytest.raises(PolicyViolation, match="ownership changed or its launch is occupied"):
            await spawn_managed(*values, _ordinary_launch=quote)
    assert store.get(run, slot(request, alias)) is None
