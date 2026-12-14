"""Choose the next product edit from independent decisions on the same submitted scope."""

from collections import defaultdict

from .faults import StateConflict
from .util import digest


def _content(draft):
    # A fresh seal, summary, repair account or list order is not a product change.
    structure = {k: v for k, v in draft.items() if k not in {"summary", "document_refs", "repair_account"}}
    for field in ("requirements", "coverage", "acceptance_schedule"):
        rows = draft.get(field) or []
        if field == "coverage":
            rows = [{k: v for k, v in r.items() if k != "rationale"} for r in rows]
        structure[field] = sorted(digest(row) for row in rows)
    documents = sorted(
        (ref.get("path", ""), ref.get("object", {}).get("hash", "")) for ref in draft.get("document_refs", [])
    )
    return digest([structure, documents])


def _blockers(proof):
    """Use criterion identities and controller-bound findings, never a model's summary or score."""
    from .intake_contract import concern

    result = defaultdict(set)
    for item in proof["review"]["authority"]["findings"]:
        if item["kind"] == "advisory":
            continue
        finding = proof["review"]["findings"][item["finding_index"]]
        record = concern(proof["review_hash"], finding, [item], proof["basis"])
        result[item["criterion_id"]].add(record["identity"])
    if not result:
        raise StateConflict("需求退回缺少已核实的阻断意见。")
    return dict(result)


def _chain(engine, rid, proof, guards):
    """Reconstruct from immutable review receipts, including pre-upgrade rejections."""
    scope = proof["basis"]["intake_contract"]["inputs"]
    history = []
    while True:
        if digest({"assessment": proof.get("owned_candidate")}) != proof["basis"]["candidate_hash"]:
            raise StateConflict("需求修订的历史草稿与独立审查不一致。")
        contract = proof["basis"]["intake_contract"]
        history.append(proof)
        if not contract["attempt"]:
            break
        parent = contract["parent"]
        key = "authority/reviews/" + str(parent)
        if key in guards:
            raise StateConflict("需求复审记录存在循环。")
        saved = engine.store.get(rid, key)
        if not saved or digest(saved.get("review")) != parent:
            raise StateConflict("无法核对需求修订的上次审查。")
        proof = engine.authority.receipt(rid, saved["review"])
        prior = proof["basis"].get("intake_contract") or {}
        if (
            proof["review"]["approved"]
            or prior.get("inputs") != scope
            or prior.get("attempt") != contract["attempt"] - 1
            or proof["basis"]["scope"] != "coverage_review"
        ):
            raise StateConflict("需求修订与已审查的输入、版本或退回记录不一致。")
        guards[key] = digest(proof)
    return reversed(history)


def _comparison(prior, current, passed, dispositions):
    """A smaller list alone cannot close an objection, particularly on a broad input row."""
    closed = unknown = 0
    for position, ids in prior.items():
        if position in passed:
            closed += len(ids)
        else:
            fewer = max(0, len(ids) - len(current.get(position, ())))
            supported = min(fewer, len(ids & dispositions))
            closed += supported
            unknown += fewer - supported
    return closed, unknown


def evaluate(engine, rid, proof, guards):
    """Only a verified new low can replenish automatic recovery strategies."""
    previous = best = None
    best_passed, best_rows = set(), {}
    best_count = fewest = None
    drafts, tried, seen_positions = set(), set(), set()
    initial_scope = set()
    for current in _chain(engine, rid, proof, guards):
        open_rows = _blockers(current)
        remaining = sum(map(len, open_rows.values()))
        content = _content(current["owned_candidate"])
        passed = {
            item["criterion_id"]
            for item in current["review"]["authority"]["coverage"]
            if item["status"] == "satisfied"
        }
        repeat = content in drafts
        drafts.add(content)
        closed = unknown = 0
        regression = []
        reference = best
        new_positions = sorted(open_rows.keys() - seen_positions)
        if previous is None:
            mode = "revise"
            initial_scope = passed | open_rows.keys()
        else:
            concerns = current["basis"]["intake_contract"]["concerns"]
            dispositions = {
                concerns[name]["identity"]
                for choice in current["review"]["authority"].get("resolutions", [])
                for name in choice["concerns"]
            }
            closed, unknown = _comparison(previous, open_rows, passed, dispositions)
            regression = sorted(open_rows.keys() & best_passed)
            # Compare with the best known draft too. Alternating, splitting or
            # renaming problems cannot buy unlimited productive revisions.
            gained, lost = _comparison(best_rows, open_rows, passed, dispositions)
            retained_scope = best_rows.keys() <= passed | open_rows.keys()
            # Repeated objections get a fresh receipt on each review. A valid
            # resolution of the immediate predecessor also counts when it
            # accounts for the whole reduction below the best known level.
            accounted = (gained and not lost) or (
                not unknown and closed >= best_count - remaining and retained_scope
            )
            if remaining < best_count and accounted and not repeat:
                mode = "advance"
                tried.clear()
            elif remaining < fewest and not repeat and retained_scope:
                # A reviewer can merge findings on a broad criterion. Follow
                # a strictly shrinking list without treating omissions as fixes.
                mode = "check"
            elif (
                remaining == best_count
                and not repeat
                and not unknown
                and previous.keys() & passed
                and initial_scope.intersection(new_positions)
                and not (open_rows.keys() - previous.keys()) & seen_positions
            ):
                # A verified fix and a first discovery at a different existing
                # position can offset one another. Reopening A after A→B earns
                # no credit. New candidate IDs cannot expand this finite set.
                mode = "retarget"
            elif (regression or remaining > best_count) and "restore" not in tried:
                mode = "restore"
            elif "focus" not in tried and not repeat and not unknown:
                mode = "focus"
            elif "reconcile" not in tried:
                mode = "reconcile"
            else:
                mode = "stalled"
        if mode in {"revise", "advance"}:
            best, best_count, best_passed, best_rows = current, remaining, passed, open_rows
        elif mode not in {"check", "retarget"}:
            tried.add(mode)
        seen_positions.update(open_rows)
        fewest = min(remaining, fewest) if fewest is not None else remaining
        previous = open_rows
    return {
        "mode": mode,
        "remaining": remaining,
        "best": best_count,
        "closed": closed,
        "unconfirmed": unknown,
        "repeated_draft": repeat,
        "regressed": regression,
        "new_positions": new_positions,
        "positions": sorted(open_rows),
        "best_review": best["review_hash"],
        "tried": sorted(tried - {"stalled"}),
    }, reference or best


_METHODS = {
    "revise": "Resolve all distinct product gaps together in the sealed draft.",
    "advance": "The independent review confirmed progress. Preserve the verified outcomes and edit only the remaining gaps and direct dependencies.",
    "check": "Fewer findings were reported but some earlier gaps lack evidence. Preserve the improvements and explicitly address the outstanding behaviors from both reviews. Do not treat omissions as fixes.",
    "retarget": "Previously disputed behavior passed independent review, but different criteria now have blockers. Preserve the confirmed fix and address the newly identified scope without repeating earlier edits.",
    "focus": "A broad edit did not reduce outstanding gaps. Compare each failed behavior with its actual observable outcome. Make a local correction using a materially different method. Keep other clauses stable.",
    "restore": "The latest edit introduced or reopened gaps. Compare the supplied previously satisfied criteria to the current draft. Restore lost outcomes while keeping valid new changes. Do not roll back the document.",
    "reconcile": "Repeated or incomplete evidence. Reconcile the disputed criteria with the original input and later answers, identify contradictions or alternate readings, then make a single consistent correction. Distinguish a test example from a missing product rule. Do not repeat the earlier method.",
}


def guidance(progress, best, proof):
    mode = progress["mode"]
    if mode == "stalled":
        return {}
    guide = {
        "instruction": _METHODS[mode]
        + " Ask a specific question only if a product decision genuinely cannot be inferred."
    }
    if mode in {"restore", "focus", "reconcile", "check", "retarget"} or progress["regressed"]:
        repair = proof["owned_candidate"].get("repair_account") or {}
        guide["last_change"] = repair.get("change", "")
        guide["last_observation"] = repair.get("expected_observation", "")
        guide["prior_blockers"] = [
            item["description"] for item in best["review"]["findings"] if item["severity"] != "minor"
        ]
        guide["restore"] = {
            r["id"]: r
            for r in best["owned_candidate"]["requirements"]
            if "product:" + r["id"] in progress["regressed"]
        }
        guide["previously_satisfied"] = {
            item["criterion_id"]: item["reason"]
            for item in best["review"]["authority"]["coverage"]
            if item["criterion_id"] in progress["regressed"]
        }
    return guide


async def clarify_stall(engine, rid, pending, context):
    """Resume a specific unresolved decision, never grant another identical edit on restart."""
    from .interaction import user_text

    feedback = context.get("repair_assessment") or {}
    progress = feedback.get("progress") or {}
    if progress.get("mode") != "stalled":
        return
    review = pending["review"]
    proof = engine.authority.receipt(rid, review)
    if (
        feedback.get("review") != proof["review_hash"]
        or context.get("review_feedback") != review
        or proof.get("owned_candidate") != pending["metadata"]
    ):
        raise StateConflict("待澄清的意见与当前草稿不一致。")
    # Reuse the answer if interrupted between submission and the next reservation.
    key = "clarify/contract-" + proof["review_hash"] + "/0"
    binding = digest([pending["candidate"], proof["review_hash"], progress])
    issues = list(
        dict.fromkeys(
            user_text(f["description"]) for f in review["findings"] if f["severity"] in {"blocking", "major"}
        )
    )
    examples = "\n".join("- " + text[:240] for text in issues[:3])
    prompt = (
        "已尝试不同修法，独立复审仍未确认以下问题得到解决。\n"
        + examples
        + "\n请补充预期行为或指出应以哪条原要求为准。答复会作为正式需求参与下一轮复审。"
    )
    await engine._ask(rid, key, prompt, binding)
    if engine.store.get(rid, "candidate/clarify") != pending or not any(
        a["key"] == key and a["artifact_hash"] == binding and a["answer"].strip()
        for a in engine.store.submitted_answers(rid)
    ):
        raise StateConflict("未找到与当前审查绑定的有效答复。")
