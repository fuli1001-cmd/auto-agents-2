"""Review a verifiable ordinary research, architecture or initial plan candidate after a completed return."""
from pathlib import Path

from .acceptance_clauses import VERSION
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .review_authority import validate_review
from .util import digest
from .workspace import git, tree_hash

ROLES = {"provider_research": ("research", "research_review", "document"),
         "design": ("design", "design_review", "metadata"), "plan": ("plan", "plan_review", "metadata")}


def operation(original, pending):
    if pending.get("scope_reassessment"):
        return original + "/reassess/" + digest(pending["scope_reassessment"])
    return original


def bind(get, rows, pending, ref, generation):
    key = pending["scope_reassessment"]
    receipt = get(key) or {}
    stage = pending["spec"]["stage"]
    history_key = f"recovery/gate-history/{generation - 1}"
    history = get(history_key) or {}
    old = history.get("checkpoints", {}).get("candidate/" + stage) or {}
    reset = history.get("pending") or {}
    permit_key = reset.get("permit") or ""
    permit = get(permit_key) or {}
    feedback = get("replan_feedback") or {}
    if (stage not in ROLES or receipt.get("version") != VERSION
            or key != "acceptance/reassessment/" + digest([VERSION, ref.run, history_key, ref.model_dump()])
            or receipt.get("candidate") != ref.model_dump() or receipt.get("history") != history_key
            or receipt.get("history_hash") != digest(history) or old.get("candidate") != ref.model_dump()
            or old.get("spec") != pending["spec"] or old.get("base") != pending.get("base")
            or old.get(ROLES[stage][2]) != pending.get(ROLES[stage][2])
            or old.get("retrieved") != pending.get("retrieved")
            or reset.get("stage") != stage or not reset.get("granted") or not reset.get("correction_request")
            or feedback.get("correction_request") != reset["correction_request"] or not permit_key
            or permit.get("phase") != "completed" or permit.get("outcome") != {"status": "gate_reset", "stage": stage}):
        raise StateConflict("Document re-review lost its authorized return or sealed candidate")
    rows.update({key: receipt, history_key: history, permit_key: permit, "replan_feedback": feedback})


def restore(engine, run, stage, work, context):
    if stage not in ROLES:
        return
    store = engine.store
    current = "candidate/" + stage
    feedback = store.get(run, "replan_feedback") or {}
    if (feedback.get("stage") != stage or store.get(run, current) or store.get(run, stage)
            or store.get(run, "recovery/active") or store.get(run, "delivery/journal") or store.pending(run)):
        return
    generation = store.run(run)["data"].get("replans", 0) - 1
    history_key = f"recovery/gate-history/{generation}"
    history = store.get(run, history_key) or {}
    archived = history.get("checkpoints", {})
    old = archived.get(current) or {}
    spec = old.get("spec") or {}
    kind, purpose, field = ROLES[stage]
    if (old.get("output_protocol") != "workspace-files-v1" or not old.get(field) or not old.get("candidate")
            or old.get("parent") or old.get("integrated") or old.get("scope_reassessment")
            or old.get("native_rejection") or old.get("review_correction") or old.get("followup")
            or spec.get("operation") != stage or spec.get("purpose") not in {"research", "architecture", "initial_plan"}
            or any(k.startswith(("corrected_design", "delivery_")) for k in spec.get("contracts", {}))
            or stage == "provider_research" and "retrieved" not in old
            or stage == "plan" and old["request"].get("evidence_requirement_source") != context.get("evidence_requirement_source")):
        return
    from .prototype_reentry import PrototypeReentry
    if not PrototypeReentry(engine)._transition(run, work, history, generation, feedback, allowed_stages=ROLES):
        raise StateConflict("Archived stage return no longer matches its original authorization")
    ref = CandidateRef.model_validate(old["candidate"])
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    if (data.get("status") != "EXECUTION_AUTHORIZED" or data.get("acceptance") or data.get("parent")
            or data.get("spec") != spec or old.get("authority_sources") != engine.authority.identity(run)):
        return
    key = "acceptance/reassessment/" + digest([VERSION, run, history_key, ref.model_dump()])
    if store.get(run, key):
        return
    reset = history["pending"]
    if (reset["correction_source"] != {"workspace": str(work), "hash": tree_hash(work)}
            or old["base"] != git(work, "rev-parse", "HEAD") or old["base"] != data["baseline_commit"]):
        raise StateConflict("Document re-review baseline changed")
    ops = {"design": ["design/review/" + ref.seal["hash"]], "plan": ["plan-review"],
           "provider_research": ["research-review", "research-review/candidate/" + ref.seal["hash"]]}[stage]
    reviews = []
    for op in ops:
        invocation = archived.get("invocation/" + op) or store.get(run, "invocation/" + op) or {}
        if invocation.get("candidate_seal") == ref.seal:
            reviews.append((op, invocation))
    if len(reviews) != 1:
        return
    op, invocation = reviews[0]
    review = invocation.get("result") or {}
    if review.get("approved") is not False or not review.get("authority"):
        return
    proof = engine.authority.receipt(run, review)
    basis = proof["basis"]
    if (proof.get("owned_candidate") != old[field] or proof.get("operation") != op or basis["scope"] != kind
            or any(c.get("clause") for c in basis["criteria"])
            or not review["summary"] or review["summary"] not in reset["reason"]
            or not any(f["kind"] == "defect" for f in review["authority"]["findings"])
            or any(f["owner"] != stage or f["kind"] != "defect" for f in review["authority"]["findings"]
                   if f["kind"] != "advisory")):
        return
    access = WorkspaceAccess(mode="read_only", purpose=purpose, candidate=ref, input_seal=ref.seal)
    writer = data.get("writer") or {}
    cleanup_key = "candidate-cleanup/" + writer.get("attempt", "")
    cleanup = store.get(run, cleanup_key) or {}
    if (basis["source_identity"] != engine.authority.identity(run) or cleanup.get("status") != "cleaned"
            or cleanup.get("lease") != writer.get("lease") or invocation.get("workspace_access") != digest(access.model_dump())
            or engine.artifacts.json(invocation["artifact"]) != review):
        raise StateConflict("Document re-review lost its original reviewer or writer cleanup")
    candidates.verify_seal(ref, ref.seal)
    with source_identity_scope(ref, spec["sensitive_paths"], data["placeholders"]):
        if tree_hash(Path(ref.source)) != basis["source_hash"]:
            raise StateConflict("Document review no longer matches the sealed source")
    validate_review(review, basis)
    receipt = {"version": VERSION, "candidate": ref.model_dump(), "history": history_key,
               "history_hash": digest(history), "old_review": "authority/reviews/" + digest(review)}
    restored = {k: v for k, v in old.items() if k not in {"review", "review_artifact"}}
    restored["scope_reassessment"] = key
    permit_key = reset["permit"]
    guards = {current: None, key: None, stage: None, history_key: history, cleanup_key: cleanup, "replan_feedback": feedback,
              permit_key: store.get(run, permit_key), "recovery/active": None, "replanning/pending": None,
              "delivery/journal": None,
              "workspace-candidate/" + ref.id: data, receipt["old_review"]: proof}
    if stage == "provider_research":
        guards["author-sequence/provider_research"] = spec["generation"]

    def guard(db, values):
        if (store.checkpoint_get_db(db, run, "control/cancel")
                or db.execute("SELECT json_extract(data,'$.replans') FROM runs WHERE id=?", (run,)).fetchone()[0] != generation + 1
                or any(store.checkpoint_get_db(db, run, k) != v for k, v in guards.items())
                or db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0",
                              (run,)).fetchone()):
            raise StateConflict("Document re-review changed before reservation")
        return {}
    store.checkpoints(run, {current: restored, key: receipt}, publication=guard,
                      event=("stage.scope_reassessment", {"stage": stage, "generation": generation}))
