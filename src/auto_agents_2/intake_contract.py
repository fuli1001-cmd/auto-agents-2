"""One independent product decision per draft. Detailed verification stays with scheduled gates."""

from collections import Counter, defaultdict

from .faults import StateConflict
from .review_completion import require_sources
from .util import digest

VERSION = "intake-contract-v1"

AUTHOR = (
    "Write a concise product contract. Preserve all submitted goals, explicit constraints, exceptions, "
    "human decisions, observable outcomes and timing. Cover every acceptance item in the structured schedule "
    "with its source, owner, due gate and evidence type. Split only independently due behavior. "
    "Do not enumerate test matrices, scripts, samples or counterexamples unless the user explicitly requires "
    "them. Leave test design to planning and the evidence-producing gate. Keep stable keys and unrelated work. "
    "Write the product specification once. The controller appends the structured acceptance catalogue. "
    "Do not copy input, the schedule, the change log or the review transcript into the document. "
    "Ask only for a missing product choice that changes observable behavior. Group related questions."
)

REVIEW = (
    "Decide in one pass whether the sealed product contract preserves the complete submitted input and "
    "answers, including prohibitions, exceptions, user confirmations and explicit timing. Read the actual "
    "document and schedule. Check each requirement as a whole. Check for omitted requirements under the "
    "original input or relevant answer. Review all changes against the accepted baseline. Block missing or "
    "contradictory behavior, non-observable outcomes, wrong stage allocation, weakened proof and unsupported "
    "claims of existing implementation. Give one actionable finding per distinct product gap with exact "
    "evidence. For defects in the current draft use defect or evidence_gap on a product or submitted position. "
    "Reserve source_dispute for an actual dispute over the governing source. Report all independent gaps "
    "together. A new possible test of an already explicit outcome is "
    "not a product gap. Keep it at the scheduled gate. Do not demand test scripts, exhaustive examples, "
    "future implementation evidence or runtime evidence at clarification. Never defer an actual requirement, "
    "current evidence or a required user choice. Never infer consent. Use only the supplied answer positions."
)


def _location(row):
    return (row["field"], row["entity"], row["index"])


def comparisons(revision):
    """Propose unambiguous same-slot pairs. Only an explicit preservation judgment can select one."""
    if not revision:
        return {}
    old = revision["old"]
    new = revision["new"]
    by_slot = {_location(new[k]): k for k in revision["added"]}
    groups = defaultdict(list)
    for k in revision["changed"]:
        before = old[k]
        successor = by_slot.get(_location(before))
        if not successor or before["field"] not in ("requirement", "acceptance", "acceptance_clause"):
            continue
        if before["field"] == "acceptance_clause" and any(
            before["value"][name] != new[successor]["value"][name]
            for name in ("requirement_id", "acceptance_index", "owner", "due", "evidence")
        ):
            continue
        groups[before["requirements"][0]].append((k, successor))
    # Multiple accepted baselines can share a locator. Never propose one successor twice.
    pairs = [pair for group in groups.values() for pair in group]
    counts = Counter(k for _, k in pairs)
    return {
        rid: [[a, b] for a, b in group if counts[b] == 1]
        for rid, group in sorted(groups.items())
        if any(counts[b] == 1 for _, b in group)
    }


def concerns_from_review(previous):
    if not previous or previous["review"]["approved"]:
        return []
    basis = previous["basis"]
    inherited = list(basis.get("intake_contract", {}).get("concerns", {}).values())
    for proof in previous["review"]["authority"]["findings"]:
        if proof["kind"] == "advisory":
            continue
        finding = previous["review"]["findings"][proof["finding_index"]]
        inherited.append(concern(previous["review_hash"], finding, [proof], basis))
    return inherited


def concern(origin, finding, proofs, basis):
    targets = basis.get("intake_evidence", {}).get("targets", {})
    obligations = [link for proof in proofs for link in proof.get("obligations", [])]
    anchors = sorted(
        {
            (
                targets[k]["requirement_id"],
                targets[k]["acceptance_index"],
                targets[k].get("due", ""),
                targets[k].get("owner", ""),
                targets[k].get("evidence", ""),
            )
            for link in obligations
            if (k := link["target"]) in targets
        }
    )
    return {
        "origin": origin,
        "identity": digest([origin, finding, proofs]),
        "description": finding["description"],
        "resolution": finding["resolution"],
        "anchors": [list(row) for row in anchors],
        "finding": finding,
        "proofs": proofs,
    }


def extend(basis, draft, previous, pending, transition=None):
    from . import intake_matrix, intake_scope
    from .intake_revision import TRACKING
    from .review_authority import response_contract

    # The original revision catalogue and its mandatory separate mapping validation stay intact.
    criteria = [dict(c) for c in basis["criteria"] if not c["id"].startswith("revision:")]
    for c in criteria:
        if c["id"] == "stage:acceptance-schedule":
            c["statement"] = (
                "Verify all outcomes, source coverage, ownership and explicit timing. "
                "Reject omitted behaviors and unallocated evidence. Test construction is due later."
            )
    for req in draft["requirements"]:
        criteria.append(
            {
                "id": "product:" + req["id"],
                "kind": "proposal",
                "owner": "clarify",
                "source": "candidate",
                "statement": "\n".join([req["description"], *req["acceptance"]]),
            }
        )
    prior = (previous or {}).get("basis", {}).get("intake_contract", {})
    inputs = digest(
        [
            pending["base"],
            pending["baseline_hash"],
            basis["source_identity"].get("capture"),
            basis["source_identity"].get("authority/submitted-answers"),
            (basis.get("revision") or {}).get("binding"),
        ]
    )
    attempt = prior["attempt"] + 1 if prior.get("inputs") == inputs else 0
    records = concerns_from_review(previous)
    if transition:
        records.extend(transition["concerns"])
    unique = {row["identity"]: row for row in records}
    contract = {
        "version": VERSION,
        "inputs": inputs,
        "attempt": attempt,
        "parent": previous["review_hash"] if previous else None,
        "transition": digest(transition) if transition else None,
        "concerns": {f"h{i}": row for i, row in enumerate(unique.values(), 1)},
        "schedule": {f"r{i}": row for i, row in enumerate(draft["acceptance_schedule"], 1)},
        "pairs": comparisons(basis.get("revision")),
    }
    settings = pending.get("spec", {}).get("contracts", {})
    if settings.get(intake_scope.FOCUS) == intake_scope.VERSION:
        contract[intake_scope.FOCUS] = intake_scope.VERSION
        contract["cross_check"] = intake_scope.SWEEP
        contract["source_sections"] = intake_scope.source_sections(
            basis["sources"]["input"]["text"], (previous or {}).get("review"))
    if intake_matrix.KEY in settings:
        rows = intake_matrix.bind(pending["request"], settings)
        if rows and pending["request"]["raw_requirements"] != basis["sources"]["input"]["text"]:
            raise StateConflict("验收表与审查原文不一致。")
        contract[intake_matrix.KEY] = settings[intake_matrix.KEY]
        contract["inherited_count"] = len(rows)
        contract["inspection"] = intake_scope.inspection(basis, draft, previous, contract)
        for criterion in criteria:
            if criterion["id"] == "stage:acceptance-schedule":
                criterion["statement"] += " " + intake_scope.CHECK
            if criterion["id"].startswith("product:"):
                criterion["scheduled_rows"] = contract["inspection"]["groups"][criterion["id"][8:]]
    repair = pending.get("request", {}).get("repair_assessment") or {}
    progress = repair.get("progress") or {}
    if attempt and progress.get("tracking") == TRACKING:
        start = prior.get("tracking_from", prior["attempt"])
        if repair.get("review") != contract["parent"] or progress.get("tracking_from") != start:
            raise StateConflict("需求修订的进度与上次审查不一致。")
        contract["tracking_from"] = start
    body = {k: v for k, v in basis.items() if k != "hash"}
    body.update(
        criteria=criteria,
        intake_contract=contract,
        response_contract={
            **basis["response_contract"],
            **response_contract(criteria, basis["sources"], basis["observations"], basis["unsupported"]),
        },
    )
    return {**body, "hash": digest(body)}


def validate(basis, assessment, approved, fail):
    contract = basis["intake_contract"]
    if contract["version"] != VERSION or basis["scope"] != "coverage_review":
        fail("invalid_product_decision")
    seen = set()
    concerns, schedule = contract["concerns"], contract["schedule"]
    for row in getattr(assessment, "resolutions", []):
        ids, targets = set(row.concerns), set(row.targets)
        if (
            not row.reason.strip()
            or ids & seen
            or len(ids) != len(row.concerns)
            or not ids <= concerns.keys()
            or len(targets) != len(row.targets)
        ):
            fail("invalid_or_duplicate_concern")
        seen |= ids
        if row.action == "verification":
            if (
                row.source
                or row.quote
                or not targets
                or not targets <= schedule.keys()
                or any(schedule[k]["due"] == "clarify" for k in targets)
            ):
                fail("invalid_verification_handoff")
            for cid in ids:
                for req, index, due, owner, evidence in concerns[cid]["anchors"]:
                    if not any(
                        schedule[k]["requirement_id"] == req
                        and schedule[k]["acceptance_index"] == index
                        and (not due or schedule[k]["due"] == due)
                        and (not owner or schedule[k]["owner"] == owner)
                        and (not evidence or schedule[k]["evidence"] == evidence)
                        for k in targets
                    ):
                        fail("wrong_verification_handoff")
        else:
            source = basis["sources"].get(row.source, {})
            if (
                targets
                or not row.quote.strip()
                or row.quote not in source.get("text", "")
                or (row.action == "covered" and row.source != "candidate")
                or (row.action == "superseded" and source.get("kind") != "submitted_answer")
            ):
                fail("unbound_concern_resolution")
    if approved and seen != concerns.keys():
        fail("unresolved_product_concerns")


def feedback(engine, rid, pending, review, context, proof, *, previous_context=None, retire=None):
    """Publish one decision and the corresponding author instructions atomically."""
    from . import intake_revision

    contract = proof["basis"]["intake_contract"]
    if (
        pending.get("phase") != "review_rejected"
        or pending.get("review") != review
        or proof["review"] != review
        or proof["owned_candidate"] != pending["metadata"]
        or review["approved"]
        or proof["basis"]["source_identity"] != pending["authority_sources"]
    ):
        raise StateConflict("需求修订缺少当前草稿的独立退回意见。")
    guards = {"authority/reviews/" + proof["review_hash"]: digest(proof)}
    progress, best = intake_revision.evaluate(engine, rid, proof, guards)
    feedback = {
        "version": VERSION,
        "review": proof["review_hash"],
        "attempt": contract["attempt"],
        "action": "clarify",
        "instruction": AUTHOR,
        "progress": progress,
        "revision": intake_revision.guidance(progress, best, proof),
    }
    updated = {**context, "review_feedback": review, "repair_assessment": feedback}

    expected = pending["authority_sources"]
    if previous_context is not None:
        # Only the previous handoff itself may have advanced since the review.
        expected = {**expected, "clarify_context": digest(previous_context)}

    def guard(db, _):
        store = engine.store
        require_sources(store, db, rid, expected)
        if (
            store.checkpoint_get_db(db, rid, "candidate/clarify") != pending
            or any(digest(store.checkpoint_get_db(db, rid, k)) != sha for k, sha in guards.items())
            or store.checkpoint_get_db(db, rid, "control/cancel")
        ):
            raise StateConflict("保存需求修订时输入或审查记录已变化。")
        if retire is not None:
            store.retire_unanswered_db(db, rid, retire)
        return {}

    engine.store.checkpoints(
        rid,
        {"clarify_context": updated},
        publication=guard,
        event=(
            "clarify.contract_rejected" if previous_context is None else "clarify.contract_resumed",
            {"attempt": contract["attempt"], "count": progress["remaining"],
             "mode": progress["mode"], "previously_blocked_passed": progress["closed"],
             "unconfirmed": progress["unconfirmed"], "regressed": len(progress["regressed"]),
             "new_clauses": progress["new_clauses"], "recurring_clauses": progress["recurring_clauses"],
             "reopened_clauses": progress["reopened_clauses"],
             "best": progress["best"], "stopped": progress["mode"] == "stalled"},
        ),
    )
    context.update(updated)


def revision_view(basis):
    """One comparison table. New clause values are already in the single current schedule."""
    rev = basis.get("revision")
    if not rev:
        return None
    contract = basis["intake_contract"]
    schedule = {digest(value): key for key, value in contract["schedule"].items()}
    old = {key: f"o{i}" for i, key in enumerate(rev["changed"], 1)}
    new = {key: f"n{i}" for i, key in enumerate(rev["added"], 1)}

    def present(row, current=False):
        if row["field"] == "acceptance_clause":
            return schedule[digest(row["value"])] if current else row["value"]
        return {k: row[k] for k in ("field", "entity", "index", "value")}

    return {
        "changed": {short: present(rev["old"][key]) for key, short in old.items()},
        "added": {short: present(rev["new"][key], True) for key, short in new.items()},
        "pairs": {rid: [[old[a], new[b]] for a, b in pairs] for rid, pairs in contract["pairs"].items()},
        "sources": {
            k: {
                "text": s["text"],
                "retire": s["retire"],
                "allowed": "all changed"
                if set(s["allowed_old_ids"]) == set(old)
                else [old[x] for x in s["allowed_old_ids"] if x in old],
            }
            for k, s in rev["sources"].items()
        },
    }


def reading(payload, basis, material):
    """A lossless lookup catalogue plus a single mandatory reading of each decision input."""
    contract = basis["intake_contract"]

    def lookup(value, path):
        return material(
            value, path, "Exact original record. Consult relevant full entries for evidence and exceptions."
        )

    def required(value, path):
        return material(
            value, path, "Read the full decision input before assessing the product contract.", required=True
        )

    view = {k: v for k, v in basis.items() if k not in ("revision", "intake_contract", "sources", "criteria")}
    view["sources"] = lookup(basis["sources"], "controller_review_basis.sources")
    view["response_contract"] = {
        **view["response_contract"],
        "source_ids": [k for k in basis["sources"] if not k.startswith(("revision:", "reentry_previous:"))],
    }
    view["criteria"] = (
        basis["criteria"]
        if len(basis["sources"]["input"]["text"]) < 2000 and len(basis["criteria"]) < 10
        else required(basis["criteria"], "controller_review_basis.criteria")
    )
    # Input and answer statements occur in full in the criteria. The hash is
    # always the identity of the original unprojected controller basis.
    view["intake_contract"] = {
        "version": VERSION,
        "attempt": contract["attempt"],
        "records": lookup(contract, "controller_review_basis.intake_contract"),
    }
    if "inspection" in contract:
        view["intake_contract"]["inspection"] = contract["inspection"]
    if "source_sections" in contract:
        sections = contract["source_sections"]
        view["intake_contract"]["source_sections"] = (sections if len(sections) <= 64 else
                                                       required(sections, "source_sections"))
        view["intake_contract"]["cross_check"] = contract["cross_check"]
        if contract["concerns"]:
            view["intake_contract"]["resolution_sources"] = {
                key: lookup("\n".join(f"{i}\t{line}" for i, line in enumerate(source["text"].split("\n"), 1)),
                            "resolution_sources." + key)
                for key, source in basis["sources"].items()
                if key == "candidate" or source["kind"] == "submitted_answer"
            }
    if contract["concerns"]:
        short = {
            k: {field: v[field] for field in ("description", "resolution", "anchors")}
            for k, v in contract["concerns"].items()
        }
        view["intake_contract"]["concerns"] = required(short, "review_concerns")
    if basis.get("revision"):
        view["revision"] = required(revision_view(basis), "revision_comparison")
        view["original_revision"] = lookup(basis["revision"], "controller_review_basis.revision")
    payload["controller_review_basis"] = view
    draft = {**payload["assessment"], "acceptance_schedule": contract["schedule"]}
    inspection = contract.get("inspection", {})
    extra = ""
    if (inspection.get("reusable") or inspection.get("global_recheck")) and not payload.get("authority_completion"):
        from .intake_scope import split
        draft, unchanged = split(draft, inspection)
        if inspection.get("global_recheck"):
            payload["unchanged_assessment"] = required(unchanged, "unchanged_assessment")
            extra = (
                " Inspect the local changes and dependencies in assessment first. For each remaining group "
                "in unchanged_assessment read its unchanged local content and give a fresh, concise judgment "
                "on the impact of global_changes and any other omissions. No prior approval carries over.")
        else:
            payload["unchanged_assessment"] = material(
                unchanged, "unchanged_assessment",
                "Previously satisfied unchanged groups. Consult for dependencies and quotations. "
                "Read in full before approval.", required=False)
            extra = (
                " Assessment contains global fields and the changed and affected groups. "
                "The unchanged_assessment material contains the remaining groups, with the original rN keys. "
                "Review the affected groups first. Independently read and check both parts before approval.")
    payload["assessment"] = required(draft, "assessment")
    for k in (
        "history",
        "review_feedback",
        "controller_contract_reentry",
        "controller_reentry",
        "feedback",
        "repair_assessment",
        "raw_requirements",
        "submitted_answers",
    ):
        if payload.get(k):
            payload[k] = lookup(payload[k], k)
    if task := payload.get("authority_completion"):
        payload["authority_completion"] = required(task, "authority_completion")
    payload["controller_review_reading"] = {
        **payload["controller_review_reading"],
        "instruction": REVIEW
        + extra
        + " Full original input and answers appear as the criterion statements. The rN keys name the exact "
        "current allocation. Hashes bind the full immutable basis. Prior concerns are objections, "
        "not additional requirements. Inspect original records for disputed details.",
    }


def verification_cases(get, stage, task=None):
    """Recover only examples assigned by the accepted decision, under their exact existing clause."""
    from .acceptance_clauses import REVIEW_GATE
    from .review_authority import validate_review

    gate = REVIEW_GATE.get(stage, stage)
    if gate in {"clarify", "doctor"}:
        return {}
    accepted = get("authority/accepted/clarify") or {}
    if not accepted.get("review_key"):
        return {}
    receipt = get(accepted["review_key"]) or {}
    basis = receipt.get("basis", {})
    contract = basis.get("intake_contract")
    if not contract:
        return {}
    spec = get("clarify")
    review = receipt["review"]
    if (
        not review.get("approved")
        or accepted["artifact_hash"] != digest(spec)
        or accepted["review_hash"] != digest(review)
        or receipt["owned_candidate"] != spec
        or accepted["review_key"] != "authority/reviews/" + digest(review)
        or contract["schedule"] != {f"r{i}": v for i, v in enumerate(spec["acceptance_schedule"], 1)}
    ):
        raise StateConflict("验收用例与已接受的需求或排期不一致。")
    assessment = validate_review(review, basis)
    cases = {}
    for resolution in getattr(assessment, "resolutions", []):
        if resolution.action != "verification":
            continue
        for target in resolution.targets:
            clause = contract["schedule"][target]
            applicable = gate in {clause["due"], clause["owner"], "verify"}
            if gate in {"plan", "implement", "develop"} and clause["due"] in {"develop", "verify"}:
                applicable = True
            if not applicable or task and clause["requirement_id"] not in task.get("requirement_ids", []):
                continue
            key = "clause:" + digest([clause["requirement_id"], clause["key"]])
            group = cases.setdefault(
                key,
                {
                    "review": receipt["review_hash"],
                    "requirement": clause["requirement_id"],
                    "key": clause["key"],
                    "owner": clause["owner"],
                    "due": clause["due"],
                    "cases": {},
                },
            )
            for cid in resolution.concerns:
                item = contract["concerns"][cid]
                group["cases"][cid] = {
                    "risk": item["description"],
                    "test": item["resolution"],
                    "reason": resolution.reason,
                }
    return cases


def attach_cases(criteria, cases):
    if not cases:
        return
    seen = set()
    for row in criteria:
        key = row["id"]
        if key not in cases:
            continue
        seen.add(key)
        row["verification_cases"] = cases[key]
        row["statement"] += (
            "\nCheck the attached verification_cases at the scheduled gate. "
            "Inspect the actual evidence for each applicable regression risk. Keep future evidence pending."
        )
    if seen != cases.keys():
        raise StateConflict("需求核验用例失去了对应的验收行。")
