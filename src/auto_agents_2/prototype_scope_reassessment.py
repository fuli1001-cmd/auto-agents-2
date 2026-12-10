"""Reassess the last sealed, rejected prototype at an unused stage-return boundary."""
import re
from pathlib import Path

from .acceptance_clauses import VERSION
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .models import DocumentMetadata
from .prototype_review import validate_review
from .util import digest


def restore(candidate, rid, integration, generation, history, inherited, previous, assessment):
    from .candidate_prototype import KEY
    engine, store = candidate.engine, candidate.store
    review = previous.get("review") or {}
    if (previous.get("scope_reassessment") or previous.get("integrated") or previous.get("phase") != "sealed"
            or previous.get("followup") or previous.get("refreshed_question_hash") or review.get("approved") is not False
            or history["pending"]["stage"] != "prototype" or len(assessment.get("document_refs", [])) != 1
            or not review.get("findings") or not all(
                f["owner"] == "prototype" and f["criterion_id"] != "stage:prototype"
                for f in review["findings"] if f["kind"] != "advisory")
            or not any(row["criterion_id"] == "stage:prototype" and row["status"] == "satisfied"
                       for row in review["coverage"])):
        return None
    sequence = previous["spec"]["generation"]
    history_key = f"recovery/gate-history/{generation}"
    marker = "acceptance/reassessment/" + digest([VERSION, rid, history_key, inherited["candidate"]])
    if store.get(rid, marker) is not None or store.pending(rid):
        return None
    proof_key = "authority/prototype-reviews/" + digest(review)
    proof = store.get(rid, proof_key) or {}
    if not proof or any(row.get("clause") for row in proof["basis"]["criteria"]):
        return None
    ref = CandidateRef.model_validate(inherited["candidate"])
    record = candidate.candidates.record(ref)
    guards = {history_key: history, marker: None, KEY: None, "author-sequence/prototype": sequence,
              proof_key: proof, "clarify": assessment, "prototype_browser_report": previous.get("report"),
              "prototype": None, "plan": None, "recovery/active": None, "replanning/pending": None,
              "delivery/journal": None, "workspace-candidate/" + ref.id: record}
    permit_key = history["pending"]["permit"]
    guards.update({permit_key: store.get(rid, permit_key), "replan_feedback": store.get(rid, "replan_feedback")})
    if any(store.get(rid, k) != v for k, v in guards.items()):
        return None
    if (record.get("status") != "EXECUTION_AUTHORIZED" or record.get("acceptance")
            or record.get("spec") != previous["spec"] or assessment.get("acceptance_schedule") is not None
            or not previous.get("report") or proof.get("review") != review
            or previous["spec"]["contracts"]["specification"] != digest(assessment)):
        return None
    writer = record.get("writer") or {}
    cleanup_key = "candidate-cleanup/" + writer.get("attempt", "")
    cleanup = store.get(rid, cleanup_key) or {}
    if not writer or cleanup.get("status") != "cleaned" or cleanup.get("lease") != writer.get("lease"):
        raise StateConflict("Prototype re-review lost the original writer cleanup")
    guards[cleanup_key] = cleanup
    candidate.require_inputs(rid, integration, previous)
    document = DocumentMetadata.model_validate(previous["document"])
    work = Path(ref.source)
    report = engine.artifacts.json(previous["report"])
    actions = document.model_dump()["browser_actions"]
    from .approvals import prototype_identity
    binding = prototype_identity(work, actions)
    basis, source = engine.approvals.review_inputs(rid, work, actions, report["results"], prototype_pending=previous)
    if (proof["basis"] != basis or proof["source"] != source or proof["source_identity"] != previous["authority_sources"]
            or not candidate.browser_report_matches(report, previous, ref, document)
            or previous["visuals"] != report["results"] or report["error"]
            or not engine.approvals.browser_report_current(report, binding, actions, engine.browser_check_version(),
                                                           expected_routes=engine.approvals.routes(work, actions))):
        raise StateConflict("旧候选、审查依据或浏览器报告已变化，请核对保留的记录。")
    validate_review(review, basis, source)
    receipt = {"version": VERSION, "history": history_key, "history_hash": digest(history),
               "candidate": ref.model_dump(), "old_review": proof_key, "report": previous["report"]}
    restored = {**previous, "scope_reassessment": marker}
    del restored["review"]

    def guard(db, values):
        if (store.checkpoint_get_db(db, rid, "control/cancel")
                or db.execute("SELECT json_extract(data,'$.replans') FROM runs WHERE id=?", (rid,)).fetchone()[0] != generation + 1
                or any(store.checkpoint_get_db(db, rid, k) != v for k, v in guards.items())
                or db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                              (rid,)).fetchone()):
            raise StateConflict("Prototype re-review inputs changed before reservation")
        return {}
    store.checkpoints(rid, {marker: receipt, KEY: restored}, publication=guard,
                      event=("prototype.scope_reassessment", {"generation": generation}))
    return restored


def archived_author_invocation(store, ref, history_key, pending, invocation_key):
    """The reset archived the invocation before this exact candidate was restored."""
    marker = pending["scope_reassessment"]
    receipt = store.get(ref.run, marker) or {}
    origin_key = receipt.get("history")
    pattern = r"recovery/gate-history/(0|[1-9][0-9]*)"
    origin = re.fullmatch(pattern, origin_key) if isinstance(origin_key, str) else None
    current = re.fullmatch(pattern, history_key)
    candidate = ref.model_dump()
    if (not origin or not current or int(origin[1]) >= int(current[1])
            or receipt.get("version") != VERSION or receipt.get("candidate") != candidate
            or marker != "acceptance/reassessment/" + digest([VERSION, ref.run, origin_key, candidate])):
        raise StateConflict("Retained prototype scope re-review lost its original archive binding")

    history = store.get(ref.run, origin_key) or {}
    records = history.get("checkpoints", {})
    old = records.get("prototype/pending", {})
    reset = history.get("pending", {})
    if (history.get("version") != 1 or digest(history) != receipt.get("history_hash")
            or reset.get("generation") != int(origin[1]) or reset.get("stage") != "prototype"
            or old.get("candidate") != candidate or old.get("scope_reassessment")
            or not old.get("report") or receipt.get("report") != old["report"]
            or old.get("review", {}).get("approved") is not False
            or receipt.get("old_review") != "authority/prototype-reviews/" + digest(old.get("review"))
            or any(old.get(k) != pending.get(k) for k in (
                "output_protocol", "spec", "document", "authority_sources", "base", "baseline_hash", "report"))):
        raise StateConflict("Retained prototype scope re-review lost its original archive binding")
    return records.get(invocation_key, {})


def bind(get, rows, pending, ref, generation):
    marker = pending.get("scope_reassessment")
    receipt = get(marker) or {}
    history_key = receipt.get("history", "")
    history = get(history_key) or {}
    old = history.get("checkpoints", {}).get("prototype/pending") or {}
    reset = history.get("pending") or {}
    permit_key = reset.get("permit", "")
    permit = get(permit_key) or {}
    feedback = get("replan_feedback") or {}
    if (receipt.get("version") != VERSION or receipt.get("candidate") != ref.model_dump()
            or marker != "acceptance/reassessment/" + digest([VERSION, ref.run, history_key, ref.model_dump()])
            or history_key != f"recovery/gate-history/{generation - 1}" or digest(history) != receipt.get("history_hash") or old.get("candidate") != ref.model_dump()
            or receipt.get("report") != pending.get("report") or old.get("report") != pending.get("report")
            or receipt.get("old_review") != "authority/prototype-reviews/" + digest(old.get("review"))
            or old.get("review", {}).get("approved") is not False
            or any(old.get(k) != pending.get(k) for k in ("spec", "document", "authority_sources", "base", "baseline_hash"))
            or reset.get("stage") != "prototype" or feedback.get("correction_request") != reset.get("correction_request")
            or not permit_key or permit.get("phase") != "completed"
            or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
            or get("author-sequence/prototype") != old["spec"]["generation"]):
        raise StateConflict("Prototype scope re-review lost its archived candidate or completed stage return")
    rows.update({marker: receipt, history_key: history, permit_key: permit, "replan_feedback": feedback,
                 "author-sequence/prototype": old["spec"]["generation"]})
