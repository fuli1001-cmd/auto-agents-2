"""Freeze the scope of an ordinary independent research decision before dispatch."""
from .faults import StateConflict
from .research_operations import checked_scope
from .util import digest

KEY = "research_decisions"
VERSION = "research-decisions-v1"
NOTES = "research_review_notes"

AUTHOR_RULE = (
    "The research gate establishes that the required routes have a usable and evidence-backed basis for the next "
    "stage. Prioritize the accepted clauses due in research, including documented capability, compatible versions, "
    "required inputs and results, and limitations or unknowns that change route choice, safe handling or cost "
    "feasibility. Group related rules for each such decision in one pass. Record details needed later next to "
    "their source and intended design or verification check. Carry forward still-supported details from the last "
    "report. Never downgrade an explicitly due research deliverable or assert a live outcome from documentation."
)
REVIEW_RULE = (
    "Use controller_review_basis.research_decisions.blocking_clauses as the finite list of research gates. For "
    "each proposed defect or evidence gap give the exact due clause and explain in rationale which required "
    "research delivery, route choice, safety boundary or cost decision cannot yet be made and why. Examples "
    "include an unsupported required capability, an unresolved service limit that governs route viability, or "
    "a misleading claim that could cause an unauthorized submission. An omitted supplier field, literal SDK "
    "shape, optional tuning value, price breakdown or UI mapping is a later-stage note unless an explicit "
    "research clause needs it or its absence has a material consequence for that decision now. Put such notes "
    "in minor advisory findings with concrete evidence and the next check. Keep the operation and preservation "
    "rows as supporting checks and put any genuine blocker on the due clause. Retain applicable earlier "
    "research_revision.notes for handoff. Group related omissions against the same decision in one pass. "
    "When the basis has an open correction, verify the corrected text even if "
    "it is now in the generated source appendix. On approval, map each original correction quote to the exact "
    "replacement text and preserve the required IDs. Runtime proof comes from the assigned checks."
)
HANDOFF_RULE = (
    "Use research_review_notes in design and planning with the accepted requirements. Map relevant source-based "
    "follow-ups to the already required design or verification work and keep any remaining uncertainty explicit. "
    "Execution evidence comes from the checks at their assigned stage."
)


def review_key(operation):
    return "research/decision-review/" + operation


def _binding(pending, operation, scope):
    return {"version": VERSION, "operation": operation, "scope": digest(scope),
            "candidate": digest(pending["candidate"]), "document": digest(pending["document"]),
            "retrieved": digest(pending["retrieved"])}


def reserve(store, run, operation, candidate, document, retrieved):
    """Use the new scope only for the exact ordinary review that has yet to start."""
    from .research_review_operation import LEGACY, PENDING, SUCCESSOR

    pending = store.get(run, PENDING) or {}
    if (candidate is None or pending.get("spec", {}).get("purpose") != "research"
            or pending.get("phase") != "sealed" or pending.get("integrated")
            or not pending.get("capture_appendix") or pending.get("candidate") != candidate.model_dump()
            or pending.get("document") != document or pending.get("retrieved") != retrieved
            or operation not in {LEGACY, SUCCESSOR + candidate.seal["hash"]}):
        return
    scope = checked_scope(pending)
    if not scope:
        return
    key = review_key(operation)
    binding = _binding(pending, operation, scope)
    if saved := store.get(run, key):
        if saved != binding:
            raise StateConflict("研究审查的报告或验收范围已经变化。")
        return

    def publish(db, _):
        def get(name):
            return store.checkpoint_get_db(db, run, name)

        if get(PENDING) != pending or get("control/cancel"):
            raise StateConflict("研究审查开始前的报告或运行状态已经变化。")
        if get(key) not in (None, binding):
            raise StateConflict("研究审查已有另一份范围记录。")
        if (any(get(prefix + operation) is not None for prefix in (
                "invocation/", "provider-result/", "research-review-completed/"))
                or store.checkpoint_keys_db(db, run, prefix="infra/" + operation + "/")):
            return {}  # Preserve the original policy of a dispatched review, including refusals.
        return {key: binding}

    store.checkpoints(run, {}, publication=publish)


def policy(store, run, operation, pending, scope):
    marker = store.get(run, review_key(operation))
    if marker is None:
        return None
    if not scope or marker != _binding(pending, operation, scope):
        raise StateConflict("研究审查缺少相符的报告、资料或验收范围。")
    return {"version": VERSION, "blocking_clauses": sorted(scope)}


def review_notes(review):
    return [{**review["findings"][proof["finding_index"]], "criterion_id": proof["criterion_id"],
             "owner": proof["owner"], "source_refs": proof["observation_refs"]}
            for proof in review["authority"]["findings"] if proof["kind"] == "advisory"]


def notes(engine, run, published):
    if not published:
        return []
    pending = engine.store.get(run, "candidate/provider_research") or {}
    review = pending.get("review")
    if (not pending.get("integrated") or not review or review.get("approved") is not True
            or {k: v for k, v in published.items() if k != "verified_sources"} != pending.get("document")):
        return []
    saved = engine.store.get(run, "authority/reviews/" + digest(review)) or {}
    if not saved.get("basis", {}).get(KEY):
        return []
    receipt = engine.authority.receipt(run, review)
    if receipt.get("owned_candidate") != pending["document"]:
        raise StateConflict("研究交接意见没有对应当前已通过的报告。")
    return review_notes(review)
