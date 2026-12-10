"""Read-only allocation of historical requirements against their accepted source."""
from pathlib import Path

from pydantic import Field

from .acceptance_clauses import INSTRUCTIONS, ORDER, REVIEW_GATE, VERSION, AcceptanceClause, validate_schedule
from .artifacts import ArtifactStore
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .errors import InvalidStructuredResponse
from .faults import StateConflict
from .models import Record
from .review_authority import source_identity
from .util import digest


class ScheduleProposal(Record):
    clauses: list[AcceptanceClause]


class ScheduleAssessment(Record):
    proposal_hash: str
    reviewed_requirements: list[str]
    complete: bool
    explicit_timing_preserved: bool
    evidence_sufficient: bool
    reason: str = Field(min_length=1)


def slot(specification):
    return "acceptance/legacy/" + digest([VERSION, specification])


def issued_operation(get, original):
    correction = get(original + "/correction") or {}
    return original + "/correct-response" if correction else original


def response_operation(get, original):
    logical = original + "/completed-response"
    receipt = get("invocation/" + logical)
    if receipt is None:
        return issued_operation(get, original)
    key = original + "/completion"
    state = get(key) or {}
    if (not isinstance(receipt, dict) or receipt.get("completion") != key or not state.get("observations")
            or state.get("result") != receipt.get("artifact")
            or receipt.get("artifact") != ArtifactStore.reference(receipt.get("result"), "coverage_review")
            or any(digest(get(name)) != v for name, v in state["observations"].items())):
        raise StateConflict("历史验收安排补审的回执发生变化。")
    return logical


def response_failure(store, run, get, original, provider, owner, *, legacy_fault=None):
    """Prove a cleanly finished, rejected response before one new read-only call."""
    claim_key = "infra/" + original + "/" + provider
    claim = get(claim_key) or {}
    attempt = claim.get("attempt")
    if (claim.get("kind") != "ordinary_shared_provider" or claim.get("pending") is not True or not attempt or
            (claim.get("run"), claim.get("stage"), claim.get("operation"), claim.get("provider"),
             claim.get("role"), claim.get("status"), claim.get("logical_attempt")) !=
            (run, "coverage_review", original, provider, "read_only", "reserved", digest([original, owner]))):
        return None
    artifact_key, cleanup_key = "provider-failure/" + attempt, "provider-cleanup/" + attempt
    ref, cleanup = get(artifact_key), get(cleanup_key) or {}
    if (not ref or ref.get("kind") != "provider_failure"
            or (cleanup.get("run"), cleanup.get("attempt"), cleanup.get("stage"), cleanup.get("operation"),
                cleanup.get("provider"), cleanup.get("status"), cleanup.get("outcome"), cleanup.get("supervisor"))
            != (run, attempt, "coverage_review", original, provider, "cleaned", "error", claim.get("process_record"))
            or not cleanup.get("input_identity") or not cleanup.get("process_start")
            or any(type(cleanup.get(k)) is not int or cleanup[k] <= 0 for k in ("command_pid", "supervisor_pid"))
            or get("invocation/" + original) or get("provider-result/" + original)):
        return None
    try:
        fact = ArtifactStore(store.root, store=store).json(ref)
    except (OSError, ValueError) as exc:
        raise StateConflict("The retained acceptance response observation is missing or changed") from exc
    phase = fact.get("phase")
    fault_key = None
    if phase == "structured_response":
        fault = get(legacy_fault or "recovery/current-fault") or {}
        if (fault.get("reason_code") != InvalidStructuredResponse.code or fault.get("phase") != "coverage_review"
                or ref not in fault.get("human_requirement", {}).get("evidence", {}).get("provider_failures", [])):
            return None
        fault_key = "recovery/faults/" + digest(fault)
        if get(fault_key) != fault:
            return None
    elif phase != "response_schema_validation":
        return None
    if (any(fact.get(k) != v for k, v in {
            "run_id": run, "attempt": attempt, "stage": "coverage_review", "operation": original,
            "provider": provider, "input_identity": cleanup["input_identity"], "category": "controller_rejected",
            "version": 1, "authority": "provider_failure_observation", "returncode": 0, "decoder_finished": True,
            "decoder_error_present": False, "projection_complete": True, "result_seen": True,
            "terminal_failure_count": 0, "error_count": 0, "tool_error_count": 0}.items())
            or fact.get("error_sources") != ["controller." + phase]):
        return None
    guards = {claim_key: claim, artifact_key: ref, cleanup_key: cleanup, "invocation/" + original: None,
              "provider-result/" + original: None}
    if fault_key:
        guards[fault_key] = fault
    return {"failure": ref, "provider": provider, "legacy_fault": fault_key}, guards


def reserve_response_correction(engine, rid, operation, owner):
    from .providers import ProviderRouter
    if not isinstance(engine.agent, ProviderRouter):
        return
    store = engine.store
    provider = engine.config.load().active_provider
    key = operation + "/correction"
    if store.get(rid, key) is not None:
        return
    match = response_failure(store, rid, lambda k: store.get(rid, k), operation, provider, owner)
    if match is None:
        return
    value, guards = match

    def guard(db, _):
        def get(k):
            return store.checkpoint_get_db(db, rid, k)
        if (get("control/cancel") or get(key) not in (None, value)
                or any(get(k) != v for k, v in guards.items())):
            raise StateConflict("The retained acceptance reply changed before correction")
        return {}
    store.checkpoints(rid, {key: value}, publication=guard, event=("acceptance.response_correction", {}))


def require_available_correction(engine, rid, original, owner, request):
    store = engine.store
    def get(k):
        return store.get(rid, k)
    operation = issued_operation(get, original)
    if operation != original:
        correction = get(original + "/correction")
        if correction["provider"] != engine.config.load().active_provider:
            raise StateConflict("Acceptance response correction requires its original provider selection")
        failure = response_failure(store, rid, get, operation, correction["provider"], owner)
        if failure:
            raise InvalidStructuredResponse("The one acceptance response correction also failed validation",
                                            evidence={"provider_failures": [failure[0]["failure"]]})
        request["response_correction"] = correction["failure"]["hash"]
    return operation


def schedule(store, rid, specification, stage=None):
    return schedule_from(lambda k: store.authority_get(rid, k), specification, stage)


def schedule_from(get, specification, stage):
    """Only the accepted requirements/answer generation may consume this allocation."""
    embedded = specification.get("acceptance_schedule")
    if embedded is not None:
        return embedded
    if specification.get("output_protocol") != "workspace-files-v1":
        return None
    key = slot(specification)
    accepted = get(key)
    if accepted is None:
        return None
    owner = get(key + "/owner") or {}
    assessment = get("invocation/" + response_operation(get, key + "/check")) or {}
    proposal = get("invocation/" + response_operation(get, key + "/propose")) or {}
    answers = get("authority/submitted-answers") or []
    original_answers = [a for a in answers if a["id"] in owner.get("answer_ids", [])]
    if (not isinstance(proposal.get("result"), dict) or not isinstance(assessment.get("result"), dict)
            or any(rec.get("artifact") != ArtifactStore.reference(rec["result"], "coverage_review")
                   or rec.get("candidate_seal") != owner.get("candidate", {}).get("seal") for rec in (proposal, assessment))
            or owner.get("first_stage") not in ORDER or owner.get("version") != VERSION
            or accepted.get("version") != VERSION or accepted.get("owner") != digest(owner)
            or owner.get("specification") != digest(specification)
            or owner.get("capture") != digest(get("capture"))
            or owner.get("answers") != digest(original_answers)
            or accepted.get("assessment") != assessment.get("artifact")
            or accepted.get("proposal") != proposal.get("artifact")
            or proposal.get("result", {}).get("clauses") != accepted.get("clauses")
            or not valid_assessment(assessment.get("result", {}), proposal["result"], specification)):
        raise StateConflict("Accepted clause allocation lost its source or independent review")
    gate = REVIEW_GATE.get(stage, stage)
    if gate in ORDER and ORDER.index(gate) < ORDER.index(owner["first_stage"]):
        return None  # A valid earlier acceptance keeps the review basis on which it was issued.
    return accepted["clauses"]


def valid_assessment(raw, proposal, spec):
    try:
        result = ScheduleAssessment.model_validate(raw)
    except ValueError:
        return False
    ids = [r["id"] for r in spec["requirements"]]
    return (result.complete and result.explicit_timing_preserved and result.evidence_sufficient
            and sorted(result.reviewed_requirements) == sorted(ids) and result.proposal_hash == digest(proposal))


def require_review_schedule(get, stage, basis):
    if stage in {"clarify", "coverage_review", "doctor"}:
        return  # Capability probes and intake coverage do not attest individual product clauses.
    expected = schedule_from(get, get("clarify") or {}, stage) or []
    actual = [row["clause"] for row in basis["criteria"] if "clause" in row]
    if expected != actual:
        raise StateConflict("验收范围在审查后发生了变化，需要按当前要求重新核对。")


async def ensure(engine, rid, specification, *, first_stage="prototype"):
    store = engine.store
    if schedule(store, rid, specification) is not None:
        return
    pending = store.get(rid, "candidate/clarify") or {}
    if (not engine.authority.accepted(rid, "clarify", specification) or pending.get("metadata") != specification
            or pending.get("phase") != "accepted" or not pending.get("integrated")):
        raise StateConflict("Historical clause allocation requires the accepted specification candidate")
    ref = CandidateRef.model_validate(pending["candidate"])
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    capture = store.get(rid, "capture")
    answers = store.submitted_answers(rid)
    key = slot(specification)
    sources = {"input": engine.artifacts.read(capture["artifact"]),
               "specification": engine.authority.document_text(specification["document_refs"][0]),
               **{"answer:" + a["id"]: a["answer"] for a in answers}}
    owner = {"version": VERSION, "first_stage": first_stage, "candidate": ref.model_dump(), "specification": digest(specification),
             "capture": digest(capture), "answers": digest(answers), "answer_ids": [a["id"] for a in answers],
             "sources": digest(sources),
             "authority_sources": engine.authority.identity(rid)}
    saved = store.get(rid, key + "/owner")
    if saved is None:
        store.checkpoint(rid, key + "/owner", owner)
    elif saved != owner:
        raise StateConflict("Historical allocation source changed before its independent decision")
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    proposal = None
    operations = {}
    for part, schema in (("propose", ScheduleProposal), ("check", ScheduleAssessment)):
        original = key + "/" + part
        reserve_response_correction(engine, rid, original, owner)
        request = {"scope_allocation": part, "sources": sources, "requirements": specification["requirements"],
                   "instruction": INSTRUCTIONS, "source_binding": digest(owner)}
        if proposal is not None:
            request.update(proposal=proposal, proposal_hash=digest(proposal))
        data = engine.authoring.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            async def invoke(operation):
                return await engine._invoke("coverage_review", request, schema, Path(ref.source), rid, operation,
                                            fresh=True, interactive_retry=False, workspace_access=access)
            from . import allocation_completion
            from .providers import ProviderRouter

            def physical():
                return issued_operation(lambda name: store.get(rid, name), original)

            async def supplement(response=None):
                corrected = store.get(rid, original + "/correction")
                if corrected:
                    request["response_correction"] = corrected["failure"]["hash"]
                return await allocation_completion.resume(engine, rid, original, physical(), request, schema,
                                                          ref, access, owner, response)

            if store.get(rid, original + "/completion"):
                result, operation = await supplement()
            else:
                try:
                    operation = require_available_correction(engine, rid, original, owner, request)
                    try:
                        result = await invoke(operation)
                    except InvalidStructuredResponse:
                        if operation != original:
                            raise
                        reserve_response_correction(engine, rid, original, owner)
                        operation = require_available_correction(engine, rid, original, owner, request)
                        if operation == original:
                            raise
                        result = await invoke(operation)
                except InvalidStructuredResponse:
                    if physical() == original or not isinstance(engine.agent, ProviderRouter):
                        raise
                    result, operation = await supplement()
                else:
                    if isinstance(engine.agent, ProviderRouter) and allocation_completion.needs(result, request):
                        result, operation = await supplement(result)
        operations[part] = operation
        if engine.authority.identity(rid) != owner["authority_sources"]:
            raise StateConflict("Requirements changed during independent acceptance allocation")
        if part == "propose":
            proposal = result.model_dump()
            try:
                validate_schedule(proposal["clauses"], specification["requirements"], sources)
            except ValueError as exc:
                from .engine import Replan
                raise Replan("clarify", str(exc)) from exc
        elif not valid_assessment(result.model_dump(), proposal, specification):
            from .engine import Replan
            raise Replan("clarify", result.reason)
    decision = result.model_dump()
    publication = {"version": VERSION, "owner": digest(owner), "clauses": proposal["clauses"],
                   **{label: store.get(rid, "invocation/" + operations[part])["artifact"]
                      for label, part in (("proposal", "propose"), ("assessment", "check"))}}

    def guard(db, values):
        def get(k):
            return store.checkpoint_get_db(db, rid, k)
        if (get(key) not in (None, publication) or get(key + "/owner") != owner or get("clarify") != specification
                or any(response_operation(get, key + "/" + part) != operations[part]
                       or (get("invocation/" + operations[part]) or {}).get("result") != result
                       for part, result in (("propose", proposal), ("check", decision)))
                or store._submitted_answers(db, rid) != answers or get("capture") != capture
                or get("candidate/clarify") != pending):
            raise StateConflict("Acceptance allocation changed before publication")
        return {}
    store.checkpoints(rid, {key: publication}, publication=guard)


def ticket(store, db, get, rows, stage, context, schema, run, operation, access, data, *, provider=None):
    if schema not in (ScheduleProposal, ScheduleAssessment):
        return None
    spec = get("clarify") or {}
    key = slot(spec)
    owner_key = key + "/owner"
    owner = get(owner_key) or {}
    pending = get("candidate/clarify") or {}
    part = "propose" if schema is ScheduleProposal else "check"
    original = key + "/" + part
    accepted = get("authority/accepted/clarify") or {}
    answers = store._submitted_answers(db, run)
    identity = source_identity(lambda k: answers if k == "authority/submitted-answers" else get(k))
    if (operation != issued_operation(get, original) or (stage, access.purpose, access.mode) != ("coverage_review", "coverage_review", "read_only")
            or owner.get("version") != VERSION or owner.get("authority_sources") != identity
            or owner.get("specification") != digest(spec) or owner.get("candidate") != access.candidate.model_dump()
            or owner.get("capture") != digest(get("capture")) or owner.get("answers") != digest(answers)
            or pending.get("candidate") != owner["candidate"] or pending.get("metadata") != spec
            or not pending.get("integrated") or pending.get("phase") != "accepted"
            or data.get("status") not in {"COMMITTED", "INTEGRATED"} or accepted.get("artifact_hash") != digest(spec)
            or get(key) is not None or context.get("requirements") != spec["requirements"]
            or context.get("source_binding") != digest(owner) or digest(context.get("sources")) != owner["sources"]
            or context.get("instruction") != INSTRUCTIONS or context.get("scope_allocation") != part):
        raise StateConflict("Historical clause allocation does not own this read-only call")
    fields = {"scope_allocation", "sources", "requirements", "instruction", "source_binding"}
    correction_key = original + "/correction"
    correction = get(correction_key)
    rows[correction_key] = correction
    if correction:
        match = response_failure(store, run, get, original, correction["provider"], owner,
                                 legacy_fault=correction["legacy_fault"])
        if (correction["provider"] != provider or match is None or correction != match[0]
                or context.get("response_correction") != correction["failure"]["hash"]):
            raise StateConflict("Acceptance response correction lost its exact completed failure")
        rows.update(match[1])
        fields.add("response_correction")
    if part == "check":
        proposal_operation = key + "/propose"
        proposal_key = "invocation/" + response_operation(get, proposal_operation)
        receipt = get(proposal_key) or {}
        if context.get("proposal") != receipt.get("result") or context.get("proposal_hash") != digest(receipt.get("result")):
            raise StateConflict("Clause review lost its proposed allocation")
        fields.update(("proposal", "proposal_hash"))
        rows[proposal_key] = receipt
        rows[proposal_operation + "/correction"] = get(proposal_operation + "/correction")
    if set(context) != fields:
        raise StateConflict("Unknown historical allocation input")
    rows.update({owner_key: owner, key: None, "candidate/clarify": pending, "authority/accepted/clarify": accepted})
    return owner_key, digest([operation, owner]), identity


async def ensure_at_boundary(engine, rid, spec, stage, *, archive_checked=False):
    """Bootstrap only at a fresh stage frontier; frozen invocations keep their request."""
    if spec.get("acceptance_schedule") is not None or spec.get("output_protocol") != "workspace-files-v1":
        return False
    store = engine.store
    if store.get(rid, slot(spec)):
        return stage == "plan"  # Refresh a plan context built before an earlier gate published the map.
    if (store.get(rid, stage) or store.get(rid, "prototype/pending" if stage == "prototype" else "candidate/" + stage)
            or store.get(rid, "invocation/" + stage) or store.get(rid, "recovery/active")
            or store.get(rid, "delivery/journal") or store.pending(rid)):
        return False
    accepted = store.get(rid, "candidate/clarify") or {}
    if accepted.get("metadata") != spec or not accepted.get("integrated"):
        return False
    if stage == "prototype" and not archive_checked and (store.get(rid, "replan_feedback") or {}).get("stage") == stage:
        # Inspect an archived refusal against its original basis before allocating new evidence.
        return False
    await ensure(engine, rid, spec, first_stage=stage)
    return True
