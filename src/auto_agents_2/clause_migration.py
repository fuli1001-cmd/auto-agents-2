"""Read-only allocation of historical requirements against their accepted source."""
from pathlib import Path

from pydantic import Field

from .acceptance_clauses import INSTRUCTIONS, ORDER, REVIEW_GATE, VERSION, AcceptanceClause, validate_schedule
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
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
    assessment = get("invocation/" + key + "/check") or {}
    proposal = get("invocation/" + key + "/propose") or {}
    answers = get("authority/submitted-answers") or []
    original_answers = [a for a in answers if a["id"] in owner.get("answer_ids", [])]
    from .artifacts import ArtifactStore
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
    for part, schema in (("propose", ScheduleProposal), ("check", ScheduleAssessment)):
        operation = key + "/" + part
        request = {"scope_allocation": part, "sources": sources, "requirements": specification["requirements"],
                   "instruction": INSTRUCTIONS, "source_binding": digest(owner)}
        if proposal is not None:
            request.update(proposal=proposal, proposal_hash=digest(proposal))
        data = engine.authoring.candidates.record(ref)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            result = await engine._invoke("coverage_review", request, schema, Path(ref.source), rid, operation,
                                          fresh=True, interactive_retry=False, workspace_access=access)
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
                   **{label: store.get(rid, "invocation/" + key + "/" + part)["artifact"]
                      for label, part in (("proposal", "propose"), ("assessment", "check"))}}

    def guard(db, values):
        def get(k):
            return store.checkpoint_get_db(db, rid, k)
        if (get(key) not in (None, publication) or get(key + "/owner") != owner or get("clarify") != specification
                or any((get("invocation/" + key + "/" + part) or {}).get("result") != result
                       for part, result in (("propose", proposal), ("check", decision)))
                or store._submitted_answers(db, rid) != answers or get("capture") != capture
                or get("candidate/clarify") != pending):
            raise StateConflict("Acceptance allocation changed before publication")
        return {}
    store.checkpoints(rid, {key: publication}, publication=guard)


def ticket(store, db, get, rows, stage, context, schema, run, operation, access, data):
    if schema not in (ScheduleProposal, ScheduleAssessment):
        return None
    spec = get("clarify") or {}
    key = slot(spec)
    owner_key = key + "/owner"
    owner = get(owner_key) or {}
    pending = get("candidate/clarify") or {}
    part = "propose" if schema is ScheduleProposal else "check"
    accepted = get("authority/accepted/clarify") or {}
    answers = store._submitted_answers(db, run)
    identity = source_identity(lambda k: answers if k == "authority/submitted-answers" else get(k))
    if (operation != key + "/" + part or (stage, access.purpose, access.mode) != ("coverage_review", "coverage_review", "read_only")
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
    if part == "check":
        proposal_key = "invocation/" + key + "/propose"
        receipt = get(proposal_key) or {}
        if context.get("proposal") != receipt.get("result") or context.get("proposal_hash") != digest(receipt.get("result")):
            raise StateConflict("Clause review lost its proposed allocation")
        fields.update(("proposal", "proposal_hash"))
        rows[proposal_key] = receipt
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
