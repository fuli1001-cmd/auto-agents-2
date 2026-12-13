"""Frozen coverage sources, behavioral obligations and clarification lineage."""
import re

from pydantic import Field

from .contract_reentry import catalogue
from .faults import StateConflict
from .models import Record
from .util import digest

VERSION = "clarification-method-v4"


class Obligation(Record):
    target: str = Field(description="Select rN for a schedule row or aN for a missing allocation.")
    trigger: str = Field(description="Select uN for the submitted condition, never a reviewer paraphrase.")
    expected: str = Field(description="Select uN for the required outcome. May equal trigger.")
    gap: str = Field(description="What the existing or previously satisfied check misses.")
    counterexample: str = Field(description="Concrete failure that passes the existing check.")
    verification: str = Field(description="Observable assertion that distinguishes the counterexample.")


def parent_record(store, run, pending, guards):
    parent = pending.get("parent")
    if not parent:
        return None
    with store.connect() as db:
        matches = [(key, draft) for key, draft in store.checkpoint_rows_db(
            db, run, prefix="candidate/clarify-history/") if draft.get("candidate") == parent]
    if len(matches) != 1 or not matches[0][0].endswith("/" + digest(matches[0][1])):
        raise StateConflict("无法核对上版需求候选的唯一封存记录。")
    key, draft = matches[0]
    guards[key] = draft
    return draft


def previous_receipt(authority, run, pending, guards):
    previous = parent_record(authority.store, run, pending, guards)
    if not previous or not previous.get("review"):
        return None
    proof = authority.receipt(run, previous["review"])
    if (proof["basis"]["scope"] != "coverage_review" or proof["owned_candidate"] != previous["metadata"]
            or not any(doc["seal"] == pending["parent"]["seal"] for doc in previous["metadata"]["document_refs"])):
        raise StateConflict("上版审查与封存需求不符。")
    guards["authority/reviews/" + proof["review_hash"]] = proof
    return proof


def _sources(basis):
    return {name: source["text"] for name, source in sorted(basis["sources"].items())
            if source["kind"] in {"submitted_input", "submitted_answer"}}


def extend_basis(basis, draft, previous):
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
    if previous and _sources(previous["basis"]) == sources:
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
    body = {k: v for k, v in basis.items() if k != "hash"}
    if outstanding:
        body["criteria"] = [*basis["criteria"], *outstanding]
        body["response_contract"] = {**basis["response_contract"],
                                     "criterion_ids": [item["id"] for item in body["criteria"]]}
    body["intake_evidence"] = policy
    return {**body, "hash": digest(body)}


def check_links(basis, proof, fail):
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
