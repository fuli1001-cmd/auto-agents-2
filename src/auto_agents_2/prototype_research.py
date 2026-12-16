"""Carry independently accepted documentary research through static prototype review."""
from . import research_dates, research_gate, research_operations
from .faults import StateConflict
from .review_authority import InvalidAuthorityReview, validate_review
from .util import digest

KEY = "accepted_research"
ACCEPTED = "authority/accepted/provider_research"
CHANGED = "原型审查无法核对已验收的供应商研究报告、独立审查回执或采集正文。"


def _document_clause(clause):
    return (clause.get("owner") == clause.get("due") == "provider_research"
            and clause.get("evidence") == "external")


def review_source(get, artifacts, source, schedule):
    """Derive prior decisions from controller records only. Keep other requests byte-identical."""
    if source.get("status") != "available" or not any(_document_clause(c) for c in schedule or ()):
        return source
    accepted = get(ACCEPTED)
    if not accepted:
        return source
    try:
        receipt = _receipt(get, artifacts, source, schedule, accepted)
    except (InvalidAuthorityReview, KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        raise StateConflict(CHANGED, phase="prototype") from exc
    return {**source, KEY: receipt} if receipt else source


def _receipt(get, artifacts, source, schedule, accepted):
    published = get("provider_research")
    key = "authority/reviews/" + accepted["review_hash"]
    record = get(key)
    review, basis = record["review"], record["basis"]
    document = {k: v for k, v in published.items() if k != "verified_sources"}
    if (accepted != {"version": 1, "artifact_hash": digest(published),
                     "review_hash": digest(review), "review_key": key}
            or record["review_hash"] != accepted["review_hash"] or record["owned_candidate"] != document
            or basis["scope"] != "research" or review["approved"] is not True
            or basis["candidate_hash"] != digest({"research": document})):
        raise StateConflict(CHANGED, phase="prototype")
    # Later stages can add a design, plan and human approval. Only the original
    # research inputs and the exact scheduled clause determine this handoff.
    inputs = basis["source_identity"]
    if (inputs["capture"] != digest(get("capture")) or inputs["clarify"] != source["specification_hash"]
            or inputs["authority/submitted-answers"] != digest(source.get("submitted_answers", []))):
        return None
    assessment = validate_review(review, basis)
    satisfied = {r.criterion_id: r.reason for r in assessment.coverage if r.status == "satisfied"}
    clauses = {digest(c) for c in schedule if _document_clause(c)}
    # v1 kept empty witness slots on disk. v2 already has the controller's
    # selection in its frozen basis. Recompute the same documentary binding.
    witnesses = research_gate.document_witnesses(basis)
    rows = {}
    for row in basis["criteria"]:
        cid = row["id"]
        if cid not in witnesses or digest(row["clause"]) not in clauses:
            continue
        if f"[observation:{witnesses[cid]}]" in satisfied.get(cid, ""):
            rows[cid] = {"clause_hash": digest(row["clause"]), "witness": witnesses[cid]}
    if not rows:
        return None
    checklist = {"scope": research_operations.research_scope({}, schedule), **document["research_operations"]}
    if (basis["observations"][research_operations.REVIEW] != digest(checklist)
            or research_dates.document_refs(published["verified_sources"]) != basis["citation_documents"]):
        raise StateConflict(CHANGED, phase="prototype")
    for doc in basis["citation_documents"].values():
        artifacts.bytes(doc["text"])
    for ref in document.get("document_refs", []):
        if len(artifacts.bytes(ref["object"])) != ref["object"]["bytes"]:
            raise StateConflict(CHANGED, phase="prototype")
    return {"review_hash": accepted["review_hash"], "artifact_hash": accepted["artifact_hash"],
            "record_hash": digest(record), "clauses": rows}


def require_binding(get, source, guards=None):
    """Keep the receipt and its independent proof fixed through dispatch and publication."""
    receipt = source.get(KEY)
    if not receipt:
        return
    key = "authority/reviews/" + receipt["review_hash"]
    accepted, record = get(ACCEPTED), get(key)
    if (accepted != {"version": 1, "artifact_hash": receipt["artifact_hash"],
                     "review_hash": receipt["review_hash"], "review_key": key}
            or digest(record) != receipt["record_hash"] or digest(get("provider_research")) != receipt["artifact_hash"]):
        raise StateConflict(CHANGED, phase="prototype")
    if guards is not None:
        guards.update({ACCEPTED: accepted, key: record})


def coverage(row, source):
    receipt = source.get(KEY)
    cid = row["id"]
    if not receipt or cid not in receipt["clauses"]:
        return None
    proof = receipt["clauses"][cid]
    if (not _document_clause(row.get("clause", {})) or row.get("gate") != "prototype" or row.get("later")
            or proof["clause_hash"] != digest(row["clause"])):
        raise StateConflict(CHANGED, phase="prototype")
    return {"criterion_id": cid, "status": "satisfied",
            "rationale": "The accepted provider_research review verified the documented capability. "
                         "Account access, contracts and live execution retain their own checks.",
            "evidence_refs": ["provider_research:" + receipt["review_hash"], "observation:" + proof["witness"]]}


def prior_rejection(engine, rid, pending, basis, source):
    """Only the addition of verified research can explain this old negative review."""
    from .prototype_review import review_valid

    receipt = source[KEY]
    old_source = {k: v for k, v in source.items() if k != KEY}
    body = {**basis, "source_hash": digest(old_source)}
    del body["hash"]
    old_basis = {**body, "hash": digest(body)}
    marker = pending.get("research_reassessment")
    if marker and ("review" in pending or marker["basis"] != basis["hash"]):
        raise StateConflict(CHANGED, phase="prototype")
    prior = marker["review"] if marker else digest(pending["review"])
    record = engine.store.get(rid, "authority/prototype-reviews/" + prior) or {}
    review = record.get("review", {})
    if (pending.get("integrated") or pending.get("phase") != "sealed"
            or record.get("source_identity") != pending["authority_sources"]
            or record.get("source") != old_source or record.get("basis") != old_basis
            or prior != digest(review) or review.get("approved") is not False
            or not review_valid(review, old_basis, old_source)):
        raise StateConflict("原型审查与保留的候选、观察或原始审查依据不一致。")
    gaps = {f["criterion_id"] for f in review["findings"]
            if f["kind"] == "evidence_gap" and f["owner"] == "controller"
            and f["criterion_id"] in receipt["clauses"]}
    return record, gaps


def resume(engine, rid, pending, basis, source):
    """Keep the refusal. Route remaining defects or obtain a fresh independent verdict."""
    from .prototype_recovery import PENDING

    if pending.get("research_reassessment") and not source.get(KEY):
        raise StateConflict(CHANGED, phase="prototype")
    if not source.get(KEY) or ("review" in pending and pending["review"].get("basis_hash") == basis["hash"]):
        return pending, None
    if "review" not in pending and not pending.get("research_reassessment"):
        return pending, None
    record, gaps = prior_rejection(engine, rid, pending, basis, source)
    review = record["review"]
    remaining = [f for f in review["findings"] if f["kind"] != "advisory"
                 and not (f["owner"] == "controller" and f["criterion_id"] in gaps)]
    if remaining:
        # No approval or new model call is needed to return a rejected candidate
        # to its author. The original review stays bound to the repair history.
        engine._prototype_rejection(review, research_gaps=gaps)
    if pending.get("research_reassessment"):
        return pending, review

    updated = {**pending, "research_reassessment": {"review": digest(review), "basis": basis["hash"]}}
    del updated["review"]
    store = engine.store

    def guard(db, _):
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        require_binding(get, source)
        if (get(PENDING) != pending or get("control/cancel") or get("prototype_browser_report") != pending["report"]
                or get("authority/prototype-reviews/" + digest(review)) != record
                or db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,)).fetchone()):
            raise StateConflict("原型复审前原始记录或待答问题已变化。")
        return {}

    store.checkpoints(rid, {PENDING: updated}, publication=guard,
                      event=("prototype.research_reassessment", {"review": digest(review)}))
    return updated, review
