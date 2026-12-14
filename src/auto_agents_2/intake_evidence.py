"""Frozen coverage sources, behavioral obligations and clarification lineage."""
import re

from pydantic import Field

from .contract_reentry import catalogue
from .errors import PolicyViolation
from .faults import StateConflict
from .models import Record
from .util import digest

VERSION = "clarification-method-v4"
CROSSCHECK = "acceptance-crosscheck-v1"


class Obligation(Record):
    target: str = Field(description="Select rN for a schedule row or aN for a missing allocation.")
    trigger: str = Field(description="Select uN for the submitted condition, never a reviewer paraphrase.")
    expected: str = Field(description="Select uN for the required outcome. May equal trigger.")
    gap: str = Field(description="What the existing or previously satisfied check misses.")
    counterexample: str = Field(description="Concrete failure that passes the existing check.")
    verification: str = Field(description="Observable assertion that distinguishes the counterexample.")


def reset_history(store, run, pending):
    """Pin the immediately preceding rejected generation, never its workspace as a writer parent."""
    if pending.get("parent") or not pending["request"].get("review_feedback"):
        return None
    generation = store.run(run)["data"].get("replans", 0) - 1
    if generation < 0:
        return None
    key = f"recovery/gate-history/{generation}"
    history = store.get(run, key)
    if not history or not _same_reset(history, pending, generation):
        return None
    return {"generation": generation, "hash": digest(history)}


def _same_reset(history, pending, generation):
    old = history.get("checkpoints", {}).get("candidate/clarify") or {}
    reset = history.get("pending", {})
    spec = old.get("spec", {})
    return (history.get("version") == 1 and reset.get("stage") == "clarify" and reset.get("granted") is True
            and reset.get("generation") == generation and old.get("phase") == "authored"
            and spec.get("generation") == pending["spec"]["generation"] - 1
            and all(spec.get(k) == pending["spec"][k] for k in ("run", "operation"))
            and all(old.get(k) == pending[k] for k in ("base", "baseline_hash"))
            and all(old.get("request", {}).get(k) == pending["request"].get(k)
                    for k in ("raw_requirements", "submitted_answers", "review_feedback")))


def _review_parent(store, run, pending, guards):
    cursor = pending
    while cursor.get("review_reset"):
        link = cursor["review_reset"]
        generation = link["generation"]
        key = f"recovery/gate-history/{generation}"
        history = guards[key] = store.get(run, key)
        if (cursor.get("parent") or not history or digest(history) != link["hash"]
                or not _same_reset(history, cursor, generation)):
            raise StateConflict("重新生成的需求失去了原审查历史。")
        cursor = history["checkpoints"]["candidate/clarify"]
    return cursor.get("parent")


def parent_record(store, run, pending, guards):
    parent = _review_parent(store, run, pending, guards)
    if not parent:
        return None
    with store.connect() as db:
        matches = [(key, draft) for key, draft in store.checkpoint_rows_db(
            db, run, prefix="candidate/clarify-history/") if isinstance(draft, dict) and draft.get("candidate") == parent]
    if not matches:
        raise PolicyViolation("Ordinary provider request lost its archived clarification parent")
    if len(matches) != 1 or not matches[0][0].endswith("/" + digest(matches[0][1])):
        raise StateConflict("无法核对上版需求候选的唯一封存记录。")
    key, draft = matches[0]
    if pending.get("review_reset") and (draft.get("phase") != "review_rejected"
            or draft.get("review") != pending["request"]["review_feedback"]):
        raise StateConflict("重新生成前的审查结论与修订依据不符。")
    guards[key] = draft
    return draft


def previous_receipt(authority, run, pending, guards):
    previous = parent_record(authority.store, run, pending, guards)
    if not previous or not previous.get("review"):
        return None
    proof = authority.receipt(run, previous["review"])
    if (proof["basis"]["scope"] != "coverage_review" or proof["owned_candidate"] != previous["metadata"]
            or not any(doc["seal"] == previous["candidate"]["seal"] for doc in previous["metadata"]["document_refs"])):
        raise StateConflict("上版审查与封存需求不符。")
    guards["authority/reviews/" + proof["review_hash"]] = proof
    return proof


def _sources(basis):
    return {name: source["text"] for name, source in sorted(basis["sources"].items())
            if source["kind"] in {"submitted_input", "submitted_answer"}}


def related_rows(targets, target, units):
    """Candidates for comparison only. A shared source does not establish a defect."""
    for slot, row in targets.items():
        if row.get("missing"):
            continue
        if ((row["requirement_id"], row["acceptance_index"]) == (target["requirement_id"], target["acceptance_index"])
                or any(unit["source"] == row["source_ref"] and unit["text"] in row["quote"] for unit in units)):
            yield slot


def _crosschecks(targets, previous):
    """Compare every allocation for an acceptance item, including other producers and gates."""
    groups = {}
    for slot, row in targets.items():
        key = (row["requirement_id"], row["acceptance_index"])
        group = groups.setdefault(key, {"rows": [], "prior_cases": []})
        if row.get("missing"):
            group["acceptance"] = slot
        else:
            group["rows"].append(slot)
    if previous:
        past = previous["basis"].get("intake_evidence", {})
        for proof in previous["review"]["authority"]["findings"]:
            if proof["kind"] == "advisory":
                continue
            for link in proof.get("obligations", []):
                old = past["targets"][link["target"]]
                trigger, expected = (past["units"][link[k]] for k in ("trigger", "expected"))
                affected = set(related_rows(targets, old, (trigger, expected)))
                for group in groups.values():
                    if not affected.intersection(group["rows"]):
                        continue
                    group["prior_cases"].append({"finding_index": proof["finding_index"],
                        "trigger": trigger, "expected": expected,
                        "counterexample": link["counterexample"]})
    for key, group in groups.items():
        if not group["rows"] or "acceptance" not in group:
            raise StateConflict("需求验收项与完整排期无法一一核对。")
        yield {"id": "stage:intake-crosscheck:" + digest(key), "kind": "controller_rule",
               "source": "controller", "owner": "clarify", "crosscheck": group,
               "statement": "Compare the submitted acceptance item against ALL its scheduled rows together. "
               "Try a concrete counterexample per row, including applicable zero, boundary, negative, recovery, "
               "alternate state and device cases. Test each prior or newly found failure against its siblings. "
               "Separate prototype observations from runtime evidence. Identify omitted behaviors too. "
               "Give the distinguishing observation or explain the gap, even on unchanged rows. "
               "When overturning a satisfied row, use its previous_reason to explain exactly what it missed. "
               "If any gap remains, report unverified with a source dispute and affected acceptance links."}


def extend_basis(basis, draft, previous, *, crosscheck=False):
    """Freeze only controller-derived choices. Slots are presentation, never trial keys."""
    sources = _sources(basis)
    units = {}
    for name in sorted(sources, key=lambda key: (key != "input", key)):
        for line, text in enumerate(sources[name].splitlines(), 1):
            for part in re.split(r"[。；;|]", text):
                part = part.strip()
                if part and not re.fullmatch(r"[-: ]+|(?:AC|FR)-[0-9]+", part):
                    units[f"u{len(units)+1}"] = {"source": name, "line": line, "text": part}
    prior, old = {}, {}
    outstanding = []
    comparable = previous and _sources(previous["basis"]) == sources
    if comparable:
        old = catalogue("clarify", previous["owned_candidate"])
        prior = {c["criterion_id"]: c for c in previous["review"]["authority"]["coverage"]}
        for index, detail in enumerate(previous["review"].get("findings", [])):
            if detail["severity"] not in {"blocking", "major"}:
                continue
            outstanding.append({"id": "stage:intake-recheck:" + digest([previous["review_hash"], index]),
                "kind": "controller_rule", "owner": "clarify", "source": "controller",
                "statement": "Explain how the current draft resolves this previous concern. If open, "
                             "dispute the current method and cite its submitted obligation. Historical "
                             "feedback is not a new requirement.",
                "previous_finding": detail})
    old_slots = {item["entity"] for item in old.values() if item["field"] == "acceptance_clause"}
    targets = {}
    row_number = acceptance_number = 0
    for ident, entry in catalogue("clarify", draft).items():
        if entry["field"] == "acceptance":
            acceptance_number += 1
            slot = f"a{acceptance_number}"
            targets[slot] = {"requirement_id": entry["entity"], "acceptance_index": entry["index"],
                             "missing": True, "acceptance": entry["value"]}
        elif entry["field"] == "acceptance_clause":
            row = entry["value"]
            key = "revision:new:" + ident
            previous_result = prior.get(key) or prior.get("stage:intake-row:" + ident, {})
            if not basis.get("revision"):
                # First intake has no contract-reentry catalogue, but its rows also need a verdict.
                key = "stage:intake-row:" + ident
                outstanding.append({"id": key, "kind": "controller_rule", "owner": "clarify",
                    "source": "controller", "statement": "Verify this scheduled behavior against its submitted "
                    "source, timing and evidence. Cite the candidate method if disputed.", "schedule_row": row})
            state = "changed" if entry["entity"] in old_slots else "new"
            if ident in old:
                state = previous_result.get("status", "unverified")
            row_number += 1
            targets[f"r{row_number}"] = dict(row, criterion=key, state=state,
                                             previous_reason=previous_result.get("reason", ""))
    policy = {"version": VERSION, "parent_review": previous["review_hash"] if previous else None,
              "targets": targets, "units": units,
              "instruction": "Review the full draft independently. For every blocking finding link each affected "
              "row to submitted trigger and outcome slots. Use a missing allocation only when no row exists. "
              "Revisit unresolved findings and related positive, invalid, boundary and recovery cases together. "
              "For a previously satisfied row explain the previous blind spot, a counterexample and new check. "
              "Earlier assessments do not approve this candidate."}
    if crosscheck:
        policy["crosscheck"] = CROSSCHECK
        outstanding.extend(_crosschecks(targets, previous if comparable else None))
    body = {k: v for k, v in basis.items() if k != "hash"}
    if outstanding:
        body["criteria"] = [*basis["criteria"], *outstanding]
        body["response_contract"] = {**basis["response_contract"],
                                     "criterion_ids": [item["id"] for item in body["criteria"]]}
    body["intake_evidence"] = policy
    return {**body, "hash": digest(body)}


def answer_order(basis):
    # make_basis appends answers in submission order. The unit catalogue is
    # ordered by source key, which has no chronological meaning.
    return [c["id"] for c in basis["criteria"] if c["id"].startswith("answer:")
            and basis["sources"].get(c["id"], {}).get("kind") == "submitted_answer"]


def later_answers(basis, line):
    order = ["input", *answer_order(basis)]
    if line["source"] not in order:
        return set()
    return set(order[order.index(line["source"]) + 1:])


def replacement_units(basis, line, checks, fail, *, legacy):
    """Bind each selection to a later submitted answer. Its meaning still needs independent review."""
    later = later_answers(basis, line)
    replacements = set()
    for check in checks:
        chosen = check.superseded_by
        if check.kind != "superseded":
            if chosen is not None:
                fail("unexpected_replacement_units")
            continue
        if chosen is None and legacy:
            continue  # Previously accepted explanations grant no extra citation scope.
        if not chosen or len(chosen) != len(set(chosen)):
            fail("missing_or_duplicate_replacement_units")
        for name in chosen:
            unit = basis["intake_evidence"]["units"].get(name)
            if not unit or unit["source"] not in later:
                fail("invalid_replacement_source")
            replacements.add(name)
    return replacements


def check_links(basis, proof, fail, *, replacements=()):
    policy = basis["intake_evidence"]
    if policy.get("version") != VERSION or basis.get("scope") != "coverage_review":
        fail("invalid_intake_evidence_contract")
    if not proof.obligations:
        fail("missing_intake_obligations")
    required = {name for name, row in policy["targets"].items()
                if row.get("criterion") in (proof.criterion_id, proof.method_source)}
    seen = set()
    for link in proof.obligations:
        target = policy["targets"].get(link.target)
        condition = policy["units"].get(link.trigger)
        outcome = policy["units"].get(link.expected)
        if not target or not condition or not outcome:
            fail("unbound_intake_obligation")
        if proof.criterion_id == "input:goals" or proof.criterion_id.startswith("answer:"):
            source = "input" if proof.criterion_id == "input:goals" else proof.criterion_id
            if outcome["source"] != source or not (
                    outcome["text"] in proof.source_quote or proof.source_quote.strip() in outcome["text"]):
                fail("unrelated_intake_source")
        identity = (link.target, link.trigger, link.expected)
        if identity in seen:
            fail("duplicate_intake_obligation")
        seen.add(identity)
        required.discard(link.target)
        if not all(v.strip() for v in (link.gap, link.counterexample, link.verification)):
            fail("missing_reversal_evidence" if target.get("state") == "satisfied" else "missing_intake_evidence")
    if required:
        fail("wrong_intake_obligation_target")
    if policy.get("crosscheck"):
        criterion = next(c for c in basis["criteria"] if c["id"] == proof.criterion_id)
        if line := criterion.get("source_line"):
            units = {case["unit"] for case in line["cases"].values()}
            direct = any(link.trigger in units or link.expected in units for link in proof.obligations)
            if not direct and not all(link.trigger in replacements or link.expected in replacements
                                      for link in proof.obligations):
                fail("unrelated_intake_source")
        group = criterion.get("crosscheck")
        if group and not any(link.target in group["rows"] or link.target == group["acceptance"]
                             for link in proof.obligations):
            fail("unrelated_intake_crosscheck")
