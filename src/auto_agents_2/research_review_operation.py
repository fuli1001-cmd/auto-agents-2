"""Select the operation of an ordinary sealed research review."""
from .candidate_workspace import CandidateRef, WorkspaceAccess
from .util import digest

LEGACY = "research-review"
SUCCESSOR = LEGACY + "/candidate/"
PENDING = "candidate/provider_research"


def scope(operation):
    return LEGACY if operation.startswith(SUCCESSOR) else operation


def candidate_operation(get, ref, replans):
    pending = get(PENDING) or {}
    predecessor = pending.get("citation_predecessor")
    if predecessor and pending.get("candidate") == ref.model_dump():
        from . import research_dates
        research_dates.predecessor(get, pending)
        return SUCCESSOR + ref.seal["hash"]
    # Keep the original slot for its own candidate, including raw completions
    # and claims awaiting recovery. A request mismatch cannot open a new slot.
    receipt = get("invocation/" + LEGACY) or get("research-review-completed/" + LEGACY)
    if not isinstance(receipt, dict) or receipt.get("candidate_seal") in (None, ref.seal):
        return LEGACY
    if pending.get("candidate") != ref.model_dump() or pending.get("integrated"):
        return LEGACY

    review = receipt.get("result")
    if not isinstance(review, dict) or type(review.get("approved")) is not bool:
        return LEGACY
    review_hash = digest(review)
    proof = get("authority/reviews/" + review_hash) or {}
    basis = proof.get("basis", {})
    if (proof.get("operation") != LEGACY or proof.get("review_hash") != review_hash
            or proof.get("review") != review or basis.get("scope") != "research"):
        return LEGACY

    # Stage reset archives the rejected/invalidated producer, but intentionally
    # retains research-review itself. Bind that receipt to the archived producer
    # before giving a later author generation its own sealed operation.
    for generation in range(replans - 1, -1, -1):
        history = get(f"recovery/gate-history/{generation}") or {}
        reset = history.get("pending", {})
        previous = history.get("checkpoints", {}).get(PENDING) or {}
        previous_generation = previous.get("spec", {}).get("generation")
        if (history.get("version") != 1 or reset.get("generation") != generation or not reset.get("granted")
                or not isinstance(previous_generation, int)
                or previous_generation >= pending.get("spec", {}).get("generation", 0)
                or not previous.get("candidate") or previous.get("document") != proof.get("owned_candidate")
                or basis.get("observations", {}).get("retrieved_sources") != digest(previous.get("retrieved"))):
            continue
        predecessor = CandidateRef.model_validate(previous["candidate"])
        access = WorkspaceAccess(mode="read_only", purpose="research_review",
                                 candidate=predecessor, input_seal=predecessor.seal)
        if (predecessor.run == ref.run and predecessor.id != ref.id
                and receipt["candidate_seal"] == predecessor.seal
                and receipt.get("workspace_access") == digest(access.model_dump())):
            return SUCCESSOR + ref.seal["hash"]
    return LEGACY
