"""Prove the controller owner without starting a native provider or probe."""
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review, seed_original
from test_candidate_workspace import sealed
from test_skill_policy import freeze, source  # noqa: F401

from auto_agents_2.authoring import author_context, author_instructions
from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess, source_identity_scope
from auto_agents_2.engine import Replan, WorkflowEngine
from auto_agents_2.errors import ControllerContractError, PolicyViolation
from auto_agents_2.interaction import choice_spec
from auto_agents_2.models import DocumentMetadata, ImplementationMetadata, IntakeMetadata, ReviewResult, strict_schema
from auto_agents_2.ordinary_provider_ticket import coverage_source, prototype_review_operation
from auto_agents_2.research_acquisition import CONTEXT, CURRENT, PREFIX, ResearchRecoveryMetadata, claim_rows
from auto_agents_2.util import digest, write_json
from auto_agents_2.visual_design import BRIEF_FIELDS


class StopBeforeAnyTransport(Exception):
    pass


@pytest.fixture(params=["codex", "antigravity"])
def product(source, monkeypatch, request):
    engine = WorkflowEngine(source.project)
    cfg = engine.config.load().model_dump(mode="json")
    kind = request.param
    alias = kind + "-ordinary-fixture"
    cfg["providers"][alias] = cfg["providers"].pop(kind)
    cfg["active_provider"] = alias
    write_json(engine.config.path, cfg)
    source.bindings = {name: {"kind": row["kind"], "status": "unqualified"} for name, row in cfg["providers"].items()}
    policy_ref = freeze(source)
    seed_original(engine, source.run)

    def forbidden(*args, **kwargs):
        pytest.fail("a controller ownership ticket reached native input or transport execution")

    async def storage_boundary(*args, **kwargs):
        pass

    monkeypatch.setattr(engine.sandbox, "spawn", forbidden)
    monkeypatch.setattr(engine.sandbox, "spawn_provider", forbidden)
    monkeypatch.setattr(engine.agent, "_native_inputs", forbidden)
    monkeypatch.setattr(engine, "_storage_boundary", storage_boundary)
    return engine, source, alias, kind, policy_ref


def make_spec(source, *, implementation=False):
    values = ({"stage": "implement", "purpose": "implementation", "operation": "develop/task/T1",
               "task": "T1", "origin": "T1", "revision": "1"} if implementation else
              {"stage": "clarify", "purpose": "specification", "operation": "clarify"})
    return CandidateSpec.for_run(source.store, run=source.run, generation=1,
                                 allowed_paths=["README.md", "tests"], **values)


async def test_unregistered_metadata_correction_stops_before_authorization(product, monkeypatch):
    from auto_agents_2.proposal_recovery import ProposalRecovery

    engine, source, _, _, _ = product
    spec = make_spec(source)
    candidates = engine.authoring.candidates
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)

    async def forbidden(*args, **kwargs):
        pytest.fail("An unregistered metadata correction cannot request authority")

    monkeypatch.setattr(engine.recovery_policy, "authorize", forbidden)
    invalid = {"response": engine.artifacts.put({"summary": []}, "unaccepted_author_metadata")}
    with pytest.raises(ControllerContractError, match="候选元数据修正入口"):
        await ProposalRecovery(engine).correct_candidate(spec, {}, IntakeMetadata, ref, invalid)
    with engine.store.connect() as db:
        key, = engine.store.checkpoint_keys_db(db, source.run, prefix="proposal-recovery/candidate/")
    saved = engine.store.get(source.run, key)
    assert saved["phase"] == "rejected" and not saved.get("permit")
    assert saved["active"]["failure"]["evidence"]["response_contract"]["unaccepted_response"] == invalid


@pytest.mark.parametrize("action", ["phase", "implementation"])
async def test_actual_author_producer_binds_exact_lease_and_owner(product, monkeypatch, action):
    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    implementation = action == "implementation"
    spec = make_spec(source, implementation=implementation)
    context = {"task": {"id": "T1"}} if implementation else {"raw_requirements": "Preserve local behavior."}
    if implementation:
        owner_key = spec.operation
        owner = {"output_protocol": spec.protocol, "phase": "authoring", "generation": spec.generation,
                 "contracts": spec.contracts, "request": context}
        store.checkpoint(run, "task_state/T1", {"revision": 1, "implementation": "in_progress"})
    else:
        owner_key = "candidate/clarify"
        owner = {"spec": spec.model_dump(), "base": source.base, "request": context, "phase": "authoring"}
    store.checkpoint(run, owner_key, owner)
    observed = []

    async def inspect(stage, prepared, schema, workspace, rid, operation, fresh, *, access):
        args = (stage, prepared, schema, workspace, rid, operation, fresh, access)
        ticket = engine.agent.ordinary_ticket(*args)
        assert (ticket.provider, ticket.kind, ticket.role, ticket.purpose) == (alias, kind, "author", spec.purpose)
        assert ticket.access_hash == digest(access.model_dump()) and ticket.source_seal == digest(access.input_seal)
        assert ticket.schema_hash == digest(strict_schema(schema))
        assert ticket.logical_attempt == store.get(run, ticket.producer)["attempt"]
        ticket.require(engine.agent, *args)
        with pytest.raises(PolicyViolation):
            engine.agent.ordinary_ticket(stage, prepared, schema, workspace, rid, operation + "-wrong", fresh, access)
        with pytest.raises(PolicyViolation):
            engine.agent.ordinary_ticket(stage, prepared, schema, workspace, rid, operation, fresh,
                                         access.model_copy(update={"lease": "other-writer"}))
        observed.append((ticket, args))
        assert engine.agent._require_skill_dispatch(stage, rid, operation, access,
            request=(prepared, schema, workspace, fresh)) == ticket
        raise StopBeforeAnyTransport

    monkeypatch.setattr(engine.agent, "invoke", inspect)
    with pytest.raises(StopBeforeAnyTransport):
        await engine.authoring.generate(spec, source.base, context)
    ticket, args = observed[0]
    assert ticket.owns(lambda key: store.get(run, key))
    if implementation:
        store.checkpoint(run, "task_state/T1", {"revision": 2, "implementation": "in_progress"})
    else:
        store.checkpoint(run, owner_key, {**owner, "integrated": True})
    assert not ticket.owns(lambda key: store.get(run, key))
    with pytest.raises(PolicyViolation):
        ticket.require(engine.agent, *args)
    assert store.get(run, f"infra/{ticket.operation}/{alias}") is None
    assert store.get(run, "provider-result/" + ticket.operation) is None
    assert store.get(run, "rounds/T1") == {"round": 7}


def test_coverage_ticket_reconstructs_independent_basis(product):
    engine, source, alias, kind, _ = product
    candidates, run = engine.authoring.candidates, source.run
    spec = make_spec(source)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    meta = IntakeMetadata(summary="retained assessment").model_dump()
    engine.store.checkpoint(run, "candidate/clarify", {
        "spec": spec.model_dump(), "candidate": ref.model_dump(), "metadata": meta, "phase": "sealed",
    })
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    work, operation, stage = Path(ref.source), "coverage-review/0", "coverage_review"
    data = candidates.record(ref)
    with (source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]),
          coverage_source(engine.store, ref, operation)):
        context, schema = engine._prepare_invocation_context(stage,
            {"assessment": meta, "candidate_seal": ref.seal}, ReviewResult, work, run, operation, access)
        ticket = engine.agent.ordinary_ticket(stage, context, schema, work, run, operation, True, access)
        assert (ticket.role, ticket.provider, ticket.kind) == ("read_only", alias, kind)
        with engine.store.connect() as db:
            assert ticket.owns_db(engine.store, db)
        engine.store.checkpoint(run, "clarify_context", {"fixture": "changed authority basis"})
        with engine.store.connect() as db:
            assert not ticket.owns_db(engine.store, db)
        engine.store.checkpoint(run, "clarify_context", None)
        with pytest.raises(PolicyViolation, match="independent review inputs"):
            engine.agent.ordinary_ticket(stage, context, schema, work, run, "coverage-review/1", True, access)
        bad = {**context, "controller_review_basis": {**context["controller_review_basis"], "scope": "test_changes"}}
        with pytest.raises(PolicyViolation, match="review basis"):
            engine.agent.ordinary_ticket(stage, bad, schema, work, run, operation, True, access)
        engine.store.checkpoint(run, "provider-result/" + operation, {"fixture": "already observed"})
        with pytest.raises(PolicyViolation, match="occupied"):
            engine.agent.ordinary_ticket(stage, context, schema, work, run, operation, True, access)


def test_implementation_review_needs_current_checked_source_and_strict_basis(product):
    from auto_agents_2.review_evidence import ReviewEvidence
    from auto_agents_2.workspace import tree_hash

    engine, source, alias, kind, _ = product
    store, run = engine.store, source.run
    candidates, spec = engine.authoring.candidates, make_spec(source, implementation=True)
    ref = sealed(candidates, candidates.create(spec, source.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
    work, stage = Path(ref.source), "review"
    data = candidates.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        checked_source = tree_hash(work)
        checks = [{"exit_code": 0, "argv": ["controlled-fixture-check"]}]
        request = {"task": {"id": "T1"}}
        metadata = ImplementationMetadata(summary="retained source").model_dump()
        observation = ["implementation", "T1", 7]
        store.checkpoint(run, "task_state/T1", {"revision": 1, "implementation": "in_progress"})
        assert ReviewEvidence(store).retain(run, "develop/review-evidence/T1", checks, updates={spec.operation: {
            "output_protocol": spec.protocol, "phase": "tested", "generation": spec.generation,
            "contracts": spec.contracts, "request": request, "checks": checks, "candidate": ref.model_dump(),
            "source_hash": checked_source, "observation_id": observation, "implementation": metadata,
        }})
        operation = spec.operation + "/candidate-review/" + digest([ref.seal, observation, None])
        raw = {**request, "checks": checks, "review_kind": "implementation", "source_hash": checked_source,
               "candidate_seal": ref.seal, "implementation": metadata, "project": {"fixture": "original"},
               "verification_observation": {"checks_hash": digest(checks), "source_hash": checked_source}}
        with pytest.raises(PolicyViolation, match="review basis"):
            engine.agent.ordinary_ticket(stage, raw, ReviewResult, work, run, operation, True, access)
        context, schema = engine._prepare_invocation_context(stage, raw, ReviewResult, work, run, operation, access)
        ticket = engine.agent.ordinary_ticket(stage, context, schema, work, run, operation, True, access)
        assert (ticket.kind, ticket.provider, ticket.role) == (kind, alias, "read_only")
        assert ticket.producer == "develop/review-evidence/T1"
        wrong_checks = {**context, "checks": [{"exit_code": 1}]}
        with pytest.raises(PolicyViolation, match="exact independent verification"):
            engine.agent.ordinary_ticket(stage, wrong_checks, schema, work, run, operation, True, access)


async def test_protected_change_only_issues_from_exact_prechecked_producer(product, monkeypatch):
    engine, source, alias, kind, _ = product
    candidates, run = engine.authoring.candidates, source.run
    spec = make_spec(source, implementation=True)

    def edit(work):
        (work / "tests").mkdir()
        (work / "tests/test_change.py").write_text("def test_placeholder():\n    assert True\n")
    ref = sealed(candidates, candidates.create(spec, source.base), edit)
    precheck = candidates.precheck(ref)
    assert candidates.artifacts.json(precheck)["protected_paths"]
    observed = []

    async def inspect(stage, context, schema, work, rid, operation, fresh, *, access):
        args = (stage, context, schema, work, rid, operation, fresh, access)
        ticket = engine.agent.ordinary_ticket(*args)
        assert (ticket.role, ticket.purpose, ticket.provider, ticket.kind) == (
            "read_only", "protection_review", alias, kind)
        assert ticket.producer == "workspace-candidate/" + ref.id
        worse = {**context, "untrusted_extra_field": "must not widen the prepared request"}
        with pytest.raises(PolicyViolation, match="protection producer"):
            engine.agent.ordinary_ticket(stage, worse, schema, work, rid, operation, fresh, access)
        observed.append((ticket, args))
        raise StopBeforeAnyTransport

    monkeypatch.setattr(engine.agent, "invoke", inspect)
    with pytest.raises(StopBeforeAnyTransport):
        await engine.authoring.review_protection(ref, {"project": {"fixture": "original"},
                                                       "purpose": "preserve assertions"})
    ticket, args = observed[0]
    with pytest.raises(PolicyViolation, match="protection producer"):
        engine.agent.ordinary_ticket(*args)
    assert candidates.record(ref)["status"] == "PRECHECKED"
    assert candidates.record(ref).get("protection_observation") is None
    assert engine.store.get(run, "provider-result/" + ticket.operation) is None


async def test_answered_clarification_successor_keeps_writer_and_independent_review_owners(product, monkeypatch):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    context = {"raw_requirements": "Record meeting room reservations.", "submitted_answers": []}
    question = {"prompt": "Share reservations across devices?", "options": ["Yes", "No"]}
    writers = []
    reviews = []

    async def inspect(stage, prepared, schema, workspace, rid, operation, fresh, *, access):
        ticket = engine.agent.ordinary_ticket(stage, prepared, schema, workspace, rid, operation, fresh, access)
        if stage == "coverage_review":
            assert operation == "coverage-review/1"
            assert (ticket.role, ticket.producer) == ("read_only", "candidate/clarify")
            reviews.append(ticket)
            raise StopBeforeAnyTransport
        writers.append(ticket)
        owner = store.get(rid, ticket.producer)
        if operation == "clarify/workspace/2" and len(writers) == 2:
            raise StopBeforeAnyTransport
        doc = workspace / owner["context"]["workspace_authoring"]["allowed_paths"][0]
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("# Meeting room reservations\n")
        store.checkpoint(rid, "candidate-cleanup/" + owner["attempt"], {
            "version": 1, "status": "cleaned", "attempt": owner["attempt"],
            "supervisor": "fixture-supervisor", "lease": access.lease,
        })
        if operation == "clarify/workspace/1":
            return IntakeMetadata(summary="Needs a storage decision", questions=[question])
        assert prepared["submitted_answers"][0]["raw_answer"] == "1"
        return schema(summary="Shared reservations", acceptance_schedule=[{
            "key": "shared", "acceptance_index": 0, "requirement_id": "R1", "behavior": "Shared reservation",
            "source_ref": "specification", "quote": "Meeting room reservations", "owner": "develop",
            "due": "verify", "evidence": "execution"}], requirements=[{
            "id": "R1", "description": "Share reservations across devices.",
            "acceptance": ["A second device sees the reservation."],
        }], coverage=[{"requirement_id": "R1", "status": "changed", "rationale": "New feature"}])

    monkeypatch.setattr(engine.agent, "invoke", inspect)
    first = await engine._candidate_intake(run, work, context)
    assert len(first.questions) == 1
    row = store.request(run, "clarify/0/0", question["prompt"], digest(first.model_dump()),
                        choice_spec(question["options"]))
    store.answer(row["id"], "1")
    pending = store.get(run, "candidate/clarify")
    store.checkpoint(run, "candidate/clarify", {**pending, "phase": "answered"})
    context = {**context, "submitted_answers": store.submitted_answers(run)}

    with pytest.raises(StopBeforeAnyTransport):
        await engine._candidate_intake(run, work, context)
    second = await engine._candidate_intake(run, work, context)
    assert [ticket.operation for ticket in writers] == [
        "clarify/workspace/1", "clarify/workspace/2", "clarify/workspace/2",
    ]
    assert writers[1] == writers[2]
    assert store.get(run, "candidate/clarify")["parent"] == pending["candidate"]
    with pytest.raises(StopBeforeAnyTransport):
        await engine._candidate_intake_review(run, second, context, turn=0)
    review, = reviews
    assert review.owns(lambda key: store.get(run, key))
    history_key, = (key for key, _ in review.guards if key.startswith("candidate/clarify-history/"))
    store.checkpoint(run, history_key, None)
    assert not review.owns(lambda key: store.get(run, key))
    with pytest.raises(PolicyViolation, match="clarification parent"):
        await engine._candidate_intake_review(run, second, context, turn=0)


async def test_invalid_visual_brief_replans_from_retained_clarification(product, monkeypatch):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    work = engine.workspaces.allocate(run, "integration", source.base)
    context = {"raw_requirements": "Record meeting room reservations.", "submitted_answers": []}
    calls = []

    async def author(stage, prepared, schema, workspace, rid, operation, fresh, *, access):
        ticket = engine.agent.ordinary_ticket(stage, prepared, schema, workspace, rid, operation, fresh, access)
        calls.append(ticket)
        instructions = author_instructions(stage, access.purpose)
        for reference in ("user:original", "answer:<submitted ID>", "requirement:<current requirement ID>"):
            assert reference in instructions
        store.checkpoint(rid, "candidate-cleanup/" + ticket.logical_attempt, {
            "version": 1, "status": "cleaned", "attempt": ticket.logical_attempt,
            "supervisor": "fixture-supervisor", "lease": access.lease,
        })
        return IntakeMetadata(summary="Invalid source reference", frontend=True, visual_brief={
            **{field: {"text": "Meeting reservations", "source_refs": ["input:goals"]} for field in BRIEF_FIELDS},
            "design_update": "unchanged", "design_update_reason": "Retain the layout.",
        })

    monkeypatch.setattr(engine.agent, "invoke", author)
    reason = "visual_brief has unknown or duplicate source_refs: audience"
    with pytest.raises(Replan, match=reason) as error:
        await engine._candidate_intake(run, work, context)
    retained = store.get(run, "candidate/clarify")
    assert retained["phase"] == "authored"
    assert retained["metadata"]["visual_brief"]["audience"]["source_refs"] == ["input:goals"]
    assert store.get(run, "clarify") is None
    with pytest.raises(Replan, match=reason):
        await engine._candidate_intake(run, work, context)
    assert len(calls) == 1
    engine._controller_replan(run, error.value)
    pending = store.get(run, "replanning/pending")
    assert (pending["stage"], pending["reason"]) == ("clarify", reason)


async def test_research_writer_accepts_current_formal_answers_with_a_frozen_request(product, monkeypatch):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    integration = engine.workspaces.allocate(run, "integration", source.base)
    question = store.request(run, "clarify/0/0", "Share across devices?", "fixture",
                             choice_spec(["Share", "Keep local"]))
    store.answer(question["id"], "1")
    context = {"raw_requirements": "Record bookings.", "submitted_answers": []}
    observed = []

    async def inspect(stage, prepared, schema, work, rid, operation, fresh, *, access):
        args = (stage, prepared, schema, work, rid, operation, fresh, access)
        assert prepared["submitted_answers"] == store.submitted_answers(run)
        ticket = engine.agent.ordinary_ticket(*args)
        assert store.get(run, ticket.producer)["context"]["submitted_answers"] == []
        assert store.get(run, "candidate/provider_research")["request"] == context
        with pytest.raises(PolicyViolation, match="original dispatched request"):
            engine.agent.ordinary_ticket(stage, {**prepared, "submitted_answers": []}, *args[2:])
        observed.append(ticket)
        raise StopBeforeAnyTransport

    monkeypatch.setattr(engine.agent, "invoke", inspect)
    for _ in range(2):
        with pytest.raises(StopBeforeAnyTransport):
            await engine._candidate_research(run, integration, context)
    first, restarted = observed
    assert first == restarted
    with store.connect() as db:
        assert first.owns_db(store, db)
    store.supersede_questions(run, "clarify/0/0", include_answered=True)
    with store.connect() as db:
        assert not first.owns_db(store, db)


async def test_research_recovery_resumes_reserved_writer_and_requires_independent_review(product, monkeypatch):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    integration = engine.workspaces.allocate(run, "integration", source.base)
    original = DocumentMetadata(summary="Original research", sources=[
        {"url": "https://example.invalid/spec", "claim": "An optional integration detail"},
    ]).model_dump()
    episode_id = digest(original)
    episode_key = PREFIX + episode_id
    original_ref = engine.artifacts.put(original, "research-acquisition-candidate")
    episode = {"version": 2, "id": episode_id, "run_id": run, "collecting": False, "attempts": [],
               "binding": {name: digest(store.get(run, name)) for name in ("capture", "clarify")},
               "claims": claim_rows(original), "original_candidate": original_ref,
               "document_ledger_version": 1, "documents": {}}
    store.checkpoints(run, {CURRENT: {"id": episode_id, "key": episode_key}, episode_key: episode})
    context = {"raw_requirements": "Preserve the existing local project."}
    tickets = []

    async def inspect(stage, prepared, schema, work, rid, operation, fresh, *, access):
        args = (stage, prepared, schema, work, rid, operation, fresh, access)
        ticket = engine.agent.ordinary_ticket(*args)
        with store.connect() as db:
            assert ticket.owns_db(store, db)
        changed = {**prepared, CONTEXT: {**prepared[CONTEXT], "claims": []}}
        with pytest.raises(PolicyViolation, match="prepared acquisition evidence"):
            engine.agent.ordinary_ticket(stage, changed, *args[2:])
        tickets.append(ticket)
        if stage == "review":
            assert (ticket.role, ticket.purpose) == ("read_only", "research_review")
            assert store.get(run, "provider_research") is None
            assert prepared["controller_review_basis"]["observations"][CONTEXT] == digest(prepared[CONTEXT])
            return authority_review(prepared)
        assert schema is ResearchRecoveryMetadata
        assert (ticket.role, ticket.purpose) == ("author", "research_recovery")
        with pytest.raises(PolicyViolation, match="exact stage or schema"):
            engine.agent.ordinary_ticket(stage, prepared, DocumentMetadata, *args[3:])
        if len(tickets) == 1:
            raise StopBeforeAnyTransport
        report = work / "docs/aa2/provider_research.md"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("# Research\nThis optional integration is outside the local project.\n")
        store.checkpoint(run, "candidate-cleanup/" + ticket.logical_attempt, {
            "version": 1, "status": "cleaned", "attempt": ticket.logical_attempt,
            "supervisor": "fixture-supervisor", "lease": access.lease,
        })
        return schema(summary="Research recovery", sources=[], acquisition_resolution={
            "episode_id": episode_id, "status": "ready", "missing_information": [],
            "claims": [{"claim_id": episode["claims"][0]["id"], "disposition": "not_required",
                        "requirement_ids": [], "source_indexes": [], "reason": "The project remains local."}],
        })

    monkeypatch.setattr(engine.agent, "invoke", inspect)
    with pytest.raises(StopBeforeAnyTransport):
        await engine._candidate_research(run, integration, context)
    original_writer, = tickets
    store.checkpoint(run, episode_key, {**episode, "completed": True})
    with store.connect() as db:
        assert not original_writer.owns_db(store, db)
    store.checkpoint(run, episode_key, episode)
    result = await engine._candidate_research(run, integration, context)
    first, resumed, _ = tickets
    assert first == resumed
    assert store.get(run, episode_key)["completed"]["review_key"]
    assert engine.authority.accepted(run, "provider_research", result)


def test_prototype_successor_writer_binds_archived_candidate_and_completed_reset(product):
    engine, source, _, _, _ = product
    store, run = engine.store, source.run
    candidates = engine.authoring.candidates
    integration = engine.workspaces.allocate(run, "integration", source.base)
    from auto_agents_2.workspace import tree_hash

    def spec(generation):
        return CandidateSpec.for_run(store, run=run, generation=generation, stage="prototype", operation="prototype",
                                     purpose="prototype", allowed_paths=["design/prototypes", "DESIGN.md"])

    previous_spec = spec(1)
    parent = sealed(candidates, candidates.create(previous_spec, source.base), lambda work: None)
    ref = candidates.create(spec(2), source.base, parent=parent)
    access = candidates.begin_write(ref, attempt="fixture-prototype-successor")
    staged = {"raw_requirements": "Show shared reservations."}
    wire = author_context(spec(2), staged)
    author = "authoring/" + digest(["prototype", 2])
    history_key = "recovery/gate-history/0"
    permit_key = "recovery/permits/fixture"
    outcome = {"status": "gate_reset", "stage": "prototype"}
    correction = {"permit": permit_key}
    feedback = {"stage": "prototype", "reason": "Complete reference traceability", "correction_request": correction}
    reset = {**feedback, "generation": 0, "granted": True, "permit": permit_key,
             "correction_source": {"workspace": str(integration), "hash": tree_hash(integration)}}
    pending = {"spec": spec(2).model_dump(), "phase": "prepared", "base": source.base, "followup": 0,
               "integration": str(integration), "baseline_hash": tree_hash(integration), "request": staged,
               "parent": parent.model_dump()}
    store.update(run, replans=1)
    store.checkpoints(run, {"prototype/pending": pending, "replan_feedback": feedback, author: {
        "status": "dispatched", "attempt": "fixture-prototype-successor", "candidate": ref.model_dump(),
        "access": access.model_dump(), "context": wire,
    }, history_key: {"version": 1, "pending": reset, "checkpoints": {"prototype/pending": {
        "spec": previous_spec.model_dump(), "phase": "sealed", "base": source.base, "candidate": parent.model_dump(),
    }}}, permit_key: {"phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome),
                     "action": {"action": "prototype"}, "source_hash": tree_hash(integration)}})
    args = ("prototype", wire, DocumentMetadata, Path(ref.source), run, "prototype/workspace/2", True, access)
    ticket = engine.agent.ordinary_ticket(*args)
    assert ticket.role == "author"
    assert prototype_review_operation(ref, pending) == "prototype-review/candidate/" + ref.seal["hash"]
    assert prototype_review_operation(parent, {}) == "prototype-review"
    with store.connect() as db:
        assert ticket.owns_db(store, db)
    store.checkpoint(run, "replan_feedback", {**feedback, "reason": "Different correction"})
    with store.connect() as db:
        assert not ticket.owns_db(store, db)
    with pytest.raises(PolicyViolation, match="authorized rollback and parent"):
        engine.agent.ordinary_ticket(*args)


async def test_date_correction_uses_ordinary_owned_writer_and_review(product, monkeypatch):
    from test_candidate_research import Researcher, citation_responses
    from test_research_document_ledger import capture

    from auto_agents_2.research import ResearchService

    engine, source, _, _, _ = product
    rid = source.run
    work = engine.workspaces.allocate(rid, "integration", source.base)
    actor = Researcher()
    actor.engine = engine
    respond, calls = citation_responses(engine, actor.invoke)

    async def offline(service, url):
        return capture(service.artifacts, url, "Complete offline primary-source fixture")

    async def verified(stage, ctx, schema, path, run, op, fresh=False, *, access):
        ticket = engine.agent.ordinary_ticket(stage, ctx, schema, path, run, op, fresh, access)
        with engine.store.connect() as db:
            assert ticket.owns_db(engine.store, db)
        result = await respond(stage, ctx, schema, path, run, op, fresh, access=access)
        if stage == "review":
            engine.agent._validate_ordinary_review(run, op, result, ctx, engine.artifacts)
        return result

    monkeypatch.setattr(ResearchService, "capture", offline)
    monkeypatch.setattr(engine.agent, "invoke", verified)
    accepted = await engine._candidate_research(rid, work, {"specification": engine.store.get(rid, "clarify")})
    assert accepted["sources"][0]["version"] == "API v1" and len(calls) == 4
