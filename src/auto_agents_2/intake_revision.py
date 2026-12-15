"""Choose the next product edit from independent decisions on the same submitted scope."""

import re
from collections import Counter, defaultdict

from .faults import StateConflict
from .util import digest

TRACKING = "submitted-clauses-v1"
_QUOTES = re.compile(r'「([^」]+)」|“([^”]+)”|"([^"\n]+)"')
_BOUNDARY = re.compile(r"[。！？；;|\n]|[.!?](?=\s|$)")


def _anchor(sources, item, finding):
    """Only immutable submitted text can give a broad criterion finer granularity.

    Normalize expanding or shortening a citation to the same source clause.
    Candidate prose, reviewer wording and row numbers are not stable identities.
    """
    if item["kind"] not in {"defect", "evidence_gap"}:
        return None
    quotes = [match[match.lastindex] for match in _QUOTES.finditer(finding["evidence"])]
    if item["criterion_id"] == "input:goals" or item["criterion_id"].startswith("answer:"):
        quotes.append(item["source_quote"])
    for quote in quotes:
        quote = quote.strip()
        if not quote or not any(c.isalnum() for c in quote):
            continue
        hits = [(name, text) for name, text in sources.items() if quote in text]
        if len(hits) != 1:
            continue
        name, text = hits[0]
        start = text.index(quote)
        if start == text.rfind(quote):
            return name, sum(1 for _ in _BOUNDARY.finditer(text, 0, start))
    return None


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


def _blockers(proof, topics=None):
    """Use criterion identities and controller-bound findings, never a model's summary or score."""
    from .intake_contract import concern
    from .intake_evidence import _sources

    result = defaultdict(set)
    sources = _sources(proof["basis"])
    for item in proof["review"]["authority"]["findings"]:
        if item["kind"] == "advisory":
            continue
        finding = proof["review"]["findings"][item["finding_index"]]
        record = concern(proof["review_hash"], finding, [item], proof["basis"])
        result[item["criterion_id"]].add(record["identity"])
        if topics is not None:
            topics[record["identity"]] = _anchor(sources, item, finding)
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


def _outcomes(previous, current, old_topics, topics, passed, dispositions):
    """Match surviving objections before crediting independently verified closures."""
    # If either side is ambiguous, compare the whole position conservatively.
    # Otherwise an issue that moves to a different row still counts as open.
    broad = {pos for rows, links in ((previous, old_topics), (current, topics))
             for pos, ids in rows.items() if any(links[k] is None for k in ids)}
    old, new, verified = Counter(), Counter(), Counter()
    for pos, ids in previous.items():
        for k in ids:
            key = pos if pos in broad else old_topics[k]
            old[key] += 1
            if pos in passed or k in dispositions:
                verified[key] += 1
    for pos, ids in current.items():
        new.update(pos if pos in broad else topics[k] for k in ids)
    gone = old - new
    closed = sum((gone & verified).values())
    return closed, sum(gone.values()) - closed


def evaluate(engine, rid, proof, guards, *, legacy=False):
    """Reconstruct each verified edit. A new low alone can reset exhausted methods."""
    previous = best = None
    best_passed, best_rows = set(), {}
    best_count = fewest = None
    drafts, tried, seen_positions = set(), set(), set()
    initial_scope = set()
    contract = proof["basis"]["intake_contract"]
    # Reconstruct methods already spent under the earlier policy exactly. The
    # first upgraded handoff, including a paused one, takes effect at its review.
    since = contract.get("tracking_from", contract["attempt"])
    seen_topics, prior_topics, resolved = set(), {}, set()
    for current in _chain(engine, rid, proof, guards):
        tracking = not legacy and current["basis"]["intake_contract"]["attempt"] >= since
        topics = {}
        open_rows = _blockers(current, None if legacy else topics)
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
        known_now = set(topics.values()) - {None}
        fresh = known_now - seen_topics
        continuing = known_now & set(prior_topics.values())
        reopened = known_now - fresh - continuing
        first_closures = set()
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
            if tracking:
                closed, unknown = _outcomes(previous, open_rows, prior_topics, topics, passed, dispositions)
            else:
                closed, unknown = _comparison(previous, open_rows, passed, dispositions)
            # A clause may be mentioned at a different review position or by
            # multiple findings. Credit it once, only when all are accounted for.
            absent = set(prior_topics.values()) - known_now - {None}
            unresolved = {prior_topics[k] for pos, ids in previous.items() if pos not in passed
                          for k in ids - dispositions if k in prior_topics}
            first_closures = absent - unresolved - resolved
            resolved.update(first_closures)
            regression = sorted(open_rows.keys() & best_passed)
            if tracking:
                # A previously satisfied row may now carry a different gap,
                # or a surviving objection that moved from a neighbouring row.
                regression = [pos for pos in regression
                              if any(topics[k] is None or topics[k] in reopened for k in open_rows[pos])]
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
            elif (tracking and not repeat and closed and not unknown and not reopened
                  and (fresh or (new_positions and not continuing)) and open_rows.keys() <= initial_scope):
                # Each submitted clause is eligible only on first discovery.
                # The historic minimum and spent strategies remain intact.
                mode = "retarget"
            elif (tracking and not repeat and closed and not unknown and first_closures
                  and not reopened and remaining < sum(map(len, previous.values()))):
                # Keep working through a shrinking batch of newly discovered
                # omissions, even if another draft once had fewer objections.
                mode = "continue"
            elif (
                not tracking
                and remaining == best_count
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
        elif mode in {"restore", "focus", "reconcile"}:
            tried.add(mode)
        seen_positions.update(open_rows)
        seen_topics.update(known_now)
        prior_topics = topics
        fewest = min(remaining, fewest) if fewest is not None else remaining
        previous = open_rows
    progress = {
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
        "tried": sorted(tried),
    }
    if not legacy:
        progress.update(tracking=TRACKING, tracking_from=since, new_clauses=len(fresh),
                        recurring_clauses=len(continuing), reopened_clauses=len(reopened),
                        first_closures=len(first_closures))
    return progress, reference or best


_METHODS = {
    "revise": "Resolve all distinct product gaps together in the sealed draft.",
    "advance": "The independent review confirmed progress. Preserve the verified outcomes and edit only the remaining gaps and direct dependencies.",
    "continue": "The review confirmed more submitted behaviors. Keep those fixes and edit only the remaining gaps and direct dependencies.",
    "check": "Fewer findings were reported but some earlier gaps lack evidence. Preserve the improvements and explicitly address the outstanding behaviors from both reviews. Do not treat omissions as fixes.",
    "retarget": "The independent review confirmed earlier fixes and identified other gaps. Preserve the fixes. Apply the submitted requirements directly to the missing behaviors and their scheduled evidence, even within the same requirement.",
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


def _examples(review):
    from .interaction import user_text

    issues = list(
        dict.fromkeys(
            user_text(f["description"]) for f in review["findings"] if f["severity"] in {"blocking", "major"}
        )
    )
    return "\n".join("- " + text[:240] for text in issues[:3])


def previous_question(pending, progress):
    """Reconstruct the exact pre-upgrade text request without ever submitting an answer."""
    from .interaction import question_text

    review = pending["review"]
    review_hash = digest(review)
    prompt = (
        "已尝试不同修法，独立复审仍未确认以下问题得到解决。\n"
        + _examples(review)
        + "\n请补充预期行为或指出应以哪条原要求为准。答复会作为正式需求参与下一轮复审。"
    )
    return {"key": "clarify/contract-" + review_hash + "/0", "prompt": question_text(prompt),
            "artifact_hash": digest([pending["candidate"], review_hash, progress]), "interaction": {"kind": "text"}}


def check_stall(context):
    """An exhausted edit is not a product decision. Author questions have their own gate."""
    from .review_completion import ReviewCompletionStopped

    if context["repair_assessment"]["progress"]["mode"] == "stalled":
        raise ReviewCompletionStopped(
            "需求修订未能核实新的进展，已保留草稿和审查记录。请维护人员检查重复出现或缺少依据的意见。\n"
            + _examples(context["review_feedback"])
        )
