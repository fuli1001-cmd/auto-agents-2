"""Source-bound intake behavior inventory and review scopes. No call or approval authority."""

import re
from collections import defaultdict

from .faults import StateConflict
from .util import digest

LEGACY_PROTOCOL = "intake-sections-v1"
PROTOCOL = "intake-sections-v2"
SUPPORTED = {LEGACY_PROTOCOL, PROTOCOL}
# Bound both the number of judgments and the nested answers on the wire.
MAX_ROWS = 72
MAX_ANSWERS = 180


def _parts(text):
    """Keep the entire clause alongside each list alternative. Labels are not requirements."""
    pieces = [s.strip() for s in re.split(r"、|或者|或|\bor\b", text) if s.strip()]
    return pieces or [text]


def source_rows(policy):
    lines = defaultdict(dict)
    for key, unit in policy["units"].items():
        lines[unit["source"], unit["line"]][key] = unit["text"]
    for (source, line), units in lines.items():
        slots = {}
        for position, (unit, text) in enumerate(units.items()):
            for n, focus in enumerate(_parts(text), 1):
                slots[f"{unit}_{n}"] = {
                    "unit": unit,
                    "focus": focus,
                    # A new answer format does not change the identity of the submitted behavior.
                    "id": digest([LEGACY_PROTOCOL, source, line, position, text, n, focus]),
                }
        keys = list(slots)
        for offset in range(0, len(keys), MAX_ANSWERS):
            subset = {k: slots[k] for k in keys[offset : offset + MAX_ANSWERS]}
            yield {
                "id": "stage:intake-source:" + digest([source, line, list(units.values()), offset]),
                "kind": "controller_rule",
                "owner": "clarify",
                "source": "controller",
                "statement": "Account for all submitted behaviors with their actual triggers and outcomes. "
                "Read each focus with its full original line, surrounding context and submitted amendments. "
                "Distinguish context from requirements. For an omission mark this line unverified, "
                "raise a source_dispute against the precise candidate method and link the submitted "
                "trigger and expected outcome to the affected schedule or missing allocation.",
                "source_line": {"source": source, "line": line, "units": units, "cases": subset},
            }


def _identity(target):
    return {k: v for k, v in target.items() if k not in {"state", "previous_reason"}}


def extend(basis, draft, previous, pending):
    version = pending.get("spec", {}).get("contracts", {}).get("intake_plan", PROTOCOL)
    policy = basis["intake_evidence"]
    criteria = [*basis["criteria"], *source_rows(policy)]
    progress = (pending["request"].get("repair_assessment") or {}).get("progress", {})
    review = policy["parent_review"]
    sweep = progress.get("mode") in {"sweep", "pause"} and progress.get("review") == review
    # The candidate file itself changes on every edit. Bind reuse to the
    # integration tree, accepted revision, exact submitted sources and non-row facts.
    inputs = digest(
        [
            LEGACY_PROTOCOL,
            pending["baseline_hash"],
            pending["base"],
            {k: v for k, v in basis["source_identity"].items() if k != "clarify_context"},
            (basis.get("revision") or {}).get("binding"),
            basis.get("correction"),
            {
                k: v
                for k, v in draft.items()
                if k
                not in {
                    "document_refs",
                    "summary",
                    "repair_account",
                    "visual_brief",
                    "requirements",
                    "acceptance_schedule",
                    "coverage",
                }
            },
            policy["units"],
        ]
    )
    plan = {
        "version": version,
        "inputs": inputs,
        "requirements": dependency_scope(draft),
        "sweep": sweep,
        "parent": review,
    }
    body = {k: v for k, v in basis.items() if k != "hash"}
    body.update(
        criteria=criteria,
        intake_plan=plan,
        response_contract={**basis["response_contract"], "criterion_ids": [c["id"] for c in criteria]},
    )
    plan["sections"] = sections(body)
    plan["batched"] = (
        len(criteria) > MAX_ROWS
        or sum(
            len(c.get("source_line", {}).get("cases", {})) + len(c.get("crosscheck", {}).get("rows", []))
            for c in criteria
        )
        > MAX_ANSWERS
    )
    if (
        plan["batched"]
        and previous
        and previous["review_hash"] == review
        and previous["basis"].get("intake_evidence", {}).get("units") == policy["units"]
    ):
        plan["prior_required"] = {
            check["case_id"]: check["expectation"]
            for item in previous["review"]["authority"]["coverage"]
            for check in item.get("checks", [])
            if check["kind"] == "required"
        }
    plan["reuse"] = sorted(reusable(body, previous))
    return {**body, "hash": digest(body)}


def sections(basis):
    """Put dependent old/new rows and the same acceptance item's stages together."""
    policy = basis["intake_evidence"]
    revision = basis.get("revision") or {}
    rows = defaultdict(list)
    final = []
    for criterion in basis["criteria"]:
        cid = criterion["id"]
        if source := criterion.get("source_line"):
            rows[("source", source["source"])].append((cid, len(source["cases"])))
        elif group := criterion.get("crosscheck"):
            target = policy["targets"][group["acceptance"]]
            rows[("module", target["requirement_id"])].append((cid, len(group["rows"])))
        elif cid.startswith("revision:"):
            _, side, ident = cid.split(":")
            entry = revision[side][ident]
            rows[("module", (entry["requirements"] or ["verification"])[0])].append((cid, 1))
        elif "schedule_row" in criterion:
            rows[("module", criterion["schedule_row"]["requirement_id"])].append((cid, 1))
        else:
            final.append(cid)
    # Reserve the general criteria (including input:goals) for the joint
    # verdict. A large backlog of previous objections has its own sections.
    if len(final) > MAX_ROWS:
        rows[("module", "prior review and cross-cutting criteria")].extend(
            (cid, 1) for cid in final[MAX_ROWS:]
        )
        final = final[:MAX_ROWS]
    plan = []
    for category in ("source", "module"):
        group = []
        size = 0

        def flush():
            if group:
                plan.append(
                    {
                        "scope": category,
                        "topics": list(dict.fromkeys(k for k, c in group)),
                        "ids": [c for k, c in group],
                    }
                )

        for (kind, label), entries in rows.items():
            if kind != category:
                continue
            if group and (
                len(group) + len(entries) > MAX_ROWS or size + sum(w for _, w in entries) > MAX_ANSWERS
            ):
                flush()
                group, size = [], 0
            for cid, weight in entries:
                if len(group) >= MAX_ROWS or group and size + weight > MAX_ANSWERS:
                    flush()
                    group, size = [], 0
                group.append((label, cid))
                size += weight
        flush()
    plan.append({"scope": "integration", "topics": [], "ids": final})
    return plan


def dependency_scope(draft):
    """Fingerprint all members of a functional area, not just its positive coverage row."""
    by_requirement = defaultdict(list)
    for req in draft["requirements"]:
        by_requirement[req["id"]].append(req)
    for row in draft["acceptance_schedule"]:
        by_requirement[row["requirement_id"]].append(row)
    for row in draft.get("coverage", []):
        by_requirement[row["requirement_id"]].append({k: v for k, v in row.items() if k != "rationale"})
    # The global reviewer checks the complete document and rationales each time.
    if draft.get("visual_brief"):
        for row in draft["acceptance_schedule"]:
            if row["due"] == "prototype":
                by_requirement[row["requirement_id"]].append(digest(draft["visual_brief"]))
    return {k: digest(v) for k, v in by_requirement.items()}


def reusable(basis, previous):
    """Carry only complete, unchanged, positive local judgments. Always review the aggregate."""
    plan = basis["intake_plan"]
    if not previous or plan["sweep"] or not plan["batched"]:
        return {}
    old = previous["basis"]
    before = old.get("intake_plan") or {}
    if (
        before.get("version") not in SUPPORTED
        or plan["inputs"] != before.get("inputs")
        or previous["review_hash"] != basis["intake_evidence"]["parent_review"]
    ):
        return {}
    blocked = {f["criterion_id"] for f in previous["review"]["authority"]["findings"]}
    old_targets = old["intake_evidence"]["targets"]
    targets = basis["intake_evidence"]["targets"]
    affected = set()
    for proof in previous["review"]["authority"]["findings"]:
        for link in proof.get("obligations", []):
            affected.add(old_targets[link["target"]]["requirement_id"])
    unchanged = {
        key for key, value in before["requirements"].items() if plan["requirements"].get(key) == value
    } - affected
    # A single submitted behavior may depend on several functional areas.
    # Revisit the entire directly linked scope when any of those areas changes.
    impacted = set()
    for row in previous["review"]["authority"]["coverage"]:
        for check in row.get("checks", []):
            deps = {old_targets[t]["requirement_id"] for t in check["targets"]}
            if not deps <= unchanged or row["status"] != "satisfied":
                impacted.update(deps)
    unchanged -= impacted
    previous_items = {row["criterion_id"]: row for row in previous["review"]["authority"]["coverage"]}
    prior = {c["id"]: c for c in old["criteria"]}
    revision = basis.get("revision") or {}
    retained = {}
    for c in basis["criteria"]:
        cid = c["id"]
        item = previous_items.get(cid)
        if not item or item["status"] != "satisfied" or cid in blocked or c != prior.get(cid):
            continue
        deps = set()
        if cid.startswith("revision:"):
            _, side, ident = cid.split(":")
            deps.update(revision[side][ident]["requirements"])
        elif "schedule_row" in c:
            deps.add(c["schedule_row"]["requirement_id"])
        elif "crosscheck" in c:
            deps.add(targets[c["crosscheck"]["acceptance"]]["requirement_id"])
        elif "source_line" in c:
            if plan["version"] == PROTOCOL and any(
                check["kind"] == "superseded" and not check.get("superseded_by") for check in item["checks"]
            ):
                continue
            for check in item["checks"]:
                deps.update(old_targets[k]["requirement_id"] for k in check["targets"])
        else:
            continue
        cited = {k for check in item.get("checks", []) for k in check["targets"]}
        cited.update(probe["target"] for probe in item.get("probes", []))
        if any(k not in targets or _identity(targets[k]) != _identity(old_targets[k]) for k in cited):
            continue
        if (deps and deps <= unchanged) or ("source_line" in c and not deps):
            retained[cid] = {"coverage": item, "findings": [], "proofs": []}
    return retained


def next_section(plan, pending):
    for section in plan["sections"]:
        ids = [cid for cid in section["ids"] if cid in pending]
        if ids or section["scope"] == "integration":
            return {**section, "ids": ids}
    raise ValueError("Incomplete intake review plan")


def verify_sections(plan, key, state, retained=None):
    """A lost section must not turn into a new call or a shorter successful replay."""
    completed = set(plan["reuse"])
    all_ids = {cid for group in plan["sections"] for cid in group["ids"]}
    sections = state.get("sections", [])
    receipts = set()
    selections = state.get("round_selections", {})
    if (
        state.get("plan") != digest(plan)
        or state.get("round") != len(sections) + 1
        or len(selections) != len(sections)
        or not completed <= all_ids
        or retained is not None
        and any(state["items"].get(k) != v for k, v in retained.items())
    ):
        raise StateConflict("需求分批审查计划与复用依据不一致。")
    for n, entry in enumerate(sections, 1):
        child = key + "/round/" + str(n)
        expected = next_section(plan, all_ids - completed)
        selected = selections.get(child, {})
        received = set(entry["received"])
        names = set(entry["receipts"])
        if (
            entry["round"] != n
            or any(entry[k] != v for k, v in expected.items())
            or not received <= set(expected["ids"])
            or not selected.get("selection")
            or "infra/" + child + "/" + selected["provider"] not in names
            or "invocation/" + child not in names
            or "provider-result/" + child not in names
            or not any(k.startswith("provider-cleanup/") for k in names)
        ):
            raise StateConflict("需求分批审查缺少对应批次的受管回执。")
        completed.update(received)
        receipts.update(names)
    if (
        receipts != state["observations"].keys()
        or completed != state["items"].keys()
        or state.get("result")
        and (
            completed != all_ids
            or not sections
            or sections[-1]["scope"] != "integration"
            or state["disputed"].keys() != state["dispositions"].keys()
        )
    ):
        raise StateConflict("需求分批审查未核实所有条目或异议。")


def source_feedback(basis, line, item, code):
    """Tell the reviewer exactly which source comparison failed, without choosing its answer."""
    from .intake_evidence import later_answers

    hints = {
        "unbound_behavior_classification": "Omit targets for context and superseded. For superseded, "
        "select superseded_by from the later answer's uN units instead.",
        "unrelated_intake_source": "Each objection must cite this line's trigger or outcome, or a uN "
        "explicitly selected as a replacement here. Keep other objections for their own lines or "
        "joint review. Do not invent an association.",
        "invalid_replacement_source": "Only uN from a later submitted answer may replace this focus.",
        "missing_or_duplicate_replacement_units": "Select distinct later answer uN units for each superseded focus.",
        "unallocated_required_behavior": "Allocate actual rN targets for every satisfied requirement or block the line.",
        "incomplete_source_inventory": "Answer every listed focus once. Leave unresolved evidence explicit.",
    }
    checks = {c["case_id"]: c for c in item.get("coverage", {}).get("checks", [])}
    links = [p.get("obligations", []) for p in item.get("proofs", [])]
    local = {case["unit"] for case in line["cases"].values()}
    cited = {link[k] for group in links for link in group for k in ("trigger", "expected")}
    later = later_answers(basis, line)
    units = basis["intake_evidence"]["units"]
    candidates = {u for u in cited if units.get(u, {}).get("source") in later}
    return {
        "source": line["source"],
        "line": line["line"],
        "focuses": {name: case["unit"] for name, case in line["cases"].items()},
        "previous_checks": {
            name: checks[case["id"]] for name, case in line["cases"].items() if case["id"] in checks
        },
        "previous_links": links,
        "later_answer_units_to_check": sorted(candidates),
        "cannot_anchor_this_line": sorted(cited - local - candidates),
        "instruction": hints.get(
            code, "Correct this validation error against the exact source and retain objections."
        ),
    }


def validate_inventory(basis, criteria, coverage, fail):
    if basis["scope"] != "coverage_review" or basis["intake_plan"].get("version") not in SUPPORTED:
        fail("invalid_intake_plan")
    targets = basis["intake_evidence"]["targets"]
    replacements = {}
    for cid, row in coverage.items():
        cases = criteria[cid].get("source_line", {}).get("cases", {})
        if sorted(c.case_id for c in row.checks) != sorted(c["id"] for c in cases.values()):
            fail("incomplete_source_inventory")
        for check in row.checks:
            if (
                not check.expectation.strip()
                or len(set(check.targets)) != len(check.targets)
                or any(k not in targets for k in check.targets)
            ):
                fail("invalid_behavior_evidence")
            if (
                check.kind == "required"
                and row.status == "satisfied"
                and (not check.targets or any(targets[k].get("missing") for k in check.targets))
            ):
                fail("unallocated_required_behavior")
            if check.kind != "required" and check.targets:
                fail("unbound_behavior_classification")
        if cases:
            from .intake_evidence import replacement_units

            replacements[cid] = replacement_units(
                basis,
                criteria[cid]["source_line"],
                row.checks,
                fail,
                legacy=basis["intake_plan"]["version"] == LEGACY_PROTOCOL,
            )
    return replacements


def prepare(engine, rid, stage, operation, request, schema, work, access, rejection_key):
    """Prove the normal parent owner before scheduling any section."""
    from .intake_evidence import previous_receipt
    from .ordinary_provider_ticket import OrdinaryTicket

    basis = request["controller_review_basis"]
    plan = basis["intake_plan"]
    ticket = engine.agent.ordinary_ticket(stage, request, schema, work, rid, operation, True, access)
    if (
        type(ticket) is not OrdinaryTicket
        or ticket.producer != "candidate/clarify"
        or ticket.role != "read_only"
        or ticket.purpose != "coverage_review"
        or stage != "coverage_review"
        or plan["version"] not in SUPPORTED
        or dict(ticket.review_sources) != basis["source_identity"]
    ):
        raise StateConflict("需求分批审查缺少对应的封存候选或原始请求。")
    guards = dict(ticket.guards)
    rows = {}
    pending = engine.store.get(rid, ticket.producer)
    previous = previous_receipt(engine.authority, rid, pending, rows)
    if digest(pending) != guards[ticket.producer] or (previous and previous["review_hash"]) != plan["parent"]:
        raise StateConflict("需求分批审查的上版依据已变化。")
    retained = reusable(basis, previous)
    if sorted(retained) != plan["reuse"]:
        raise StateConflict("需求增量复审缺少原始依据。")
    guards.update({name: digest(value) for name, value in rows.items()})
    guards[rejection_key] = digest(None)
    return {"ticket": ticket.public_record(), "response": None, "retained": retained}, guards


def scope_request(context, section, state, plan):
    task = context["authority_completion"]
    task["section"] = {"scope": section["scope"], "topics": section["topics"], "sweep": plan["sweep"]}
    if plan["version"] == PROTOCOL or state.get("source_retry_round"):
        task["corrections"] = {
            cid: info for cid, info in task.get("corrections", {}).items() if cid in section["ids"]
        }
        if section["scope"] == "source":
            # An objection filed on the wrong line must still reach the reviewer
            # of its cited inputs. Only the joint review may dispose of it.
            pending = set(section["ids"])
            units = {
                case["unit"]
                for c in context["controller_review_basis"]["criteria"]
                if c["id"] in pending
                for case in c["source_line"]["cases"].values()
            }
            related = {
                k: issue
                for k, issue in state.get("disputed", {}).items()
                if k not in state.get("dispositions", {})
                and any(
                    link["trigger"] in units or link["expected"] in units
                    for proof in issue.get("proofs", [])
                    if proof["criterion_id"] not in pending
                    for link in proof.get("obligations", [])
                )
            }
            if related:
                task["related_objections"] = related
    if section["scope"] == "integration":
        task["instruction"] = (
            "Independently check the complete original sources, candidate document, revision dispositions, "
            "prior concerns and retained assessments together. Use the required behavior index and all "
            "open findings. Inspect full criteria and evidence for dependencies and disputed checks. "
            "Check for missed conditions, mislabeled "
            "context, unexamined dependencies, and inconsistent stages. Only answer pending IDs. "
            "Do not repeat accepted local work. Reopen any mistaken positive with a grounded finding under "
            "a global criterion, citing the actual trigger, blind spot, counterexample and distinguishing check. "
            "No unresolved blocker can be waived. Complete the whole revision and preservation verdict."
        )
        task["reused"] = plan["reuse"]
    else:
        task["retained_items"] = {k: v for k, v in state["items"].items() if v["findings"]}
        if section["scope"] == "module":
            targets = context["controller_review_basis"]["intake_evidence"]["targets"]
            task["linked_behaviors"] = [
                check
                for item in state["items"].values()
                for check in item["coverage"].get("checks", [])
                if any(targets[t]["requirement_id"] in section["topics"] for t in check["targets"])
            ]
        task["instruction"] = (
            "Assess the selected source or functional section against the frozen candidate. Answer each "
            "pending position, preserve objections, and record every evidenced omission together. "
            "Limit summary and preservation judgments to this scope. Whole-document checks and revision "
            "dispositions belong to the subsequent independent integration review."
        )
    if plan["sweep"]:
        task["instruction"] += (
            " Repeated late discoveries triggered a comprehensive sweep. Check all sibling conditions, "
            "negative and boundary cases, prior omissions and their consequences across stages together."
        )
    if task.get("related_objections"):
        task["instruction"] += (
            " Independently verify related_objections against the cited submitted inputs. "
            "They are unresolved observations, not new requirements or prior approvals."
        )


def joint_reading(basis, task, material):
    """Keep all unresolved evidence and every source judgment visible in the final reading.

    Omit repeated digests and duplicate quotations from the mandatory reading
    only. Exact positive reasons, probes and coverage remain mounted for lookup.
    """
    retained = task["retained_items"]
    positions = {
        case["id"]: name
        for c in basis["criteria"]
        for name, case in c.get("source_line", {}).get("cases", {}).items()
    }
    inventory = {
        positions[check["case_id"]]: [
            check["kind"],
            check.get("superseded_by", check["targets"]),
            check["expectation"],
        ]
        for item in retained.values()
        for check in item["coverage"].get("checks", [])
    }
    return {
        **task,
        "retained_items": {
            k: v for k, v in retained.items() if v["findings"] or v["coverage"]["status"] != "satisfied"
        },
        "behavior_index": inventory,
        "index_key": "uN_position maps to [classification, schedule targets or superseding answer units, "
        "expectation or reason]. Independently check each claimed replacement against the original "
        "behavior and the cited later answer. Earlier assessments without links require inspection.",
        "all_assessments": material(
            retained,
            "authority_completion.retained_items",
            "Exact local assessments, reasons, checks, counterexamples and observations for every retained ID",
        ),
    }


def retain_concerns(review, items, disputed, plan, *, joint=False):
    """A missing or invalid item cannot erase objections when its position is retried."""
    for index, finding in enumerate(review.findings):
        proofs = [p for p in review.authority.findings if p.finding_index == index]
        if finding.severity == "minor" or (len(proofs) == 1 and proofs[0].criterion_id in items):
            continue
        issue = {"finding": finding.model_dump(), "proofs": [p.model_dump() for p in proofs]}
        disputed[digest(issue)] = issue
    for row in review.authority.coverage:
        if row.status in {"violated", "unverified"} and row.criterion_id not in items:
            issue = {"criterion_id": row.criterion_id, "unresolved": row.reason}
            disputed[digest(issue)] = issue
        for check in row.checks:
            prior = plan.get("prior_required", {}).get(check.case_id)
            if prior and check.kind != "required":
                issue = {
                    "criterion_id": row.criterion_id,
                    "previous_requirement": prior,
                    "proposed_reclassification": check.model_dump(),
                }
                disputed[digest(issue)] = issue
    # A scoped negative verdict with a retained blocker is already carried
    # verbatim. A separate concern or an unexplained veto still needs an answer.
    scope = items.keys() if joint else {row.criterion_id for row in review.authority.coverage}
    grounded = any(
        items[cid]["coverage"]["status"] in {"violated", "unverified"} for cid in scope & items.keys()
    )
    if review.open_concern.strip() or (
        not grounded
        and (not review.authority.choices_complete or not review.authority.requirements_preserved)
    ):
        issue = {
            "concern": review.open_concern,
            "summary": review.summary,
            "reason": review.authority.explanation,
        }
        disputed[digest(issue)] = issue
