"""Limit optional reaffirmation to unchanged, independently checked research facts."""
import re
from collections import defaultdict
from urllib.parse import urldefrag

from . import research_edits, research_gate, research_operations, research_report
from .faults import StateConflict
from .util import digest

OPERATION = "stage:research-operation-"
CLAIM = "stage:research-acquisition:"


def _sections(text, names):
    parts = defaultdict(list)
    current = None
    fence = None
    for line in research_report._body_without_appendix(text).splitlines(keepends=True):
        if fence:
            if line.strip().startswith(fence) and not line.strip().lstrip(fence[0]).strip():
                fence = None
        elif marker := re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            fence = marker[1]
        elif heading := re.match(r"^ {0,3}#{1,6}\s+([^\s:：]+)", line):
            current = heading[1] if heading[1] in names else None
            if current and current in parts:
                return None
        parts[current].append(line)
    if fence or not names <= parts.keys():
        return None
    return {key: "".join(lines) for key, lines in parts.items()}


def _citations(operation):
    return {citation["source"] - 1 for field in research_operations.DIMENSIONS
            for citation in operation[field]["citations"]}


def _claims(document):
    return {c["claim_id"]: c for c in document.get("acquisition_resolution", {}).get("claims", [])}


def finding_scope(proof, mapping):
    """An operation label alone cannot establish an independent repair target."""
    basis = proof["basis"]
    if (basis["scope"] != "research" or not basis.get(research_gate.KEY, {}).get("targeted")
            or mapping["kind"] not in {"defect", "evidence_gap"}
            or mapping["criterion_id"] not in basis[research_gate.KEY]["blocking_clauses"]):
        return None
    anchors = [k for k in mapping["observation_refs"] if k.startswith("operation:")]
    if len(anchors) != 1:
        return None
    _, name, field = anchors[0].split(":")
    doc = proof["owned_candidate"]
    if digest({"research": doc}) != basis["candidate_hash"]:
        return None
    ops = {op["id"]: op for op in doc["research_operations"]["operations"]}
    target = ops.get(name)
    if (not target or field not in research_operations.DIMENSIONS
            or mapping["criterion_id"] not in target["clause_ids"]
            or basis["observations"].get(anchors[0]) != digest([target["clause_ids"], target["name"], target[field]])
            or not target[field]["citations"]):
        return None
    documents = basis.get("citation_documents") or {}
    hashes = {d["url"]: d["text"]["hash"] for d in documents.values()}
    urls = [s["url"] for s in doc["sources"]]
    if not hashes or len(hashes) != len(documents) or not set(urls) <= hashes.keys():
        return None
    signature = {k: [op["name"], op["clause_ids"], sorted(_citations(op))] for k, op in ops.items()}
    return {"operation": name, "dimension": field,
            "catalogue": digest([basis["source_identity"]["clarify"], signature, urls, documents]),
            "documents": sorted({hashes[urls[i]] for i in _citations(target)})}


def independent_repairs(engine, rid, observed, prior, guards):
    """Retain the same attempt and trial ledgers even when scopes provably do not overlap."""
    def scope(item):
        if not item.get("research_scope") or not item.get("review"):
            return None
        key = "authority/reviews/" + item["review"]
        receipt = engine.store.get(rid, key)
        if not receipt or digest(receipt["review"]) != item["review"]:
            raise StateConflict("无法核实调研问题的原始审查记录。")
        guards[key] = receipt
        engine.authority.receipt(rid, receipt["review"])
        for mapping in receipt["review"]["authority"]["findings"]:
            if digest([item["review"], mapping["finding_index"]]) == item["id"]:
                checked = finding_scope(receipt, mapping)
                if checked == item["research_scope"]:
                    return checked
        return None

    for topic, previous in prior.items():
        older = previous["observations"]
        if not older or previous.get("methods_tried"):
            return False
        for current in observed[topic]:
            new = scope(current)
            if not new:
                return False
            for old in older:
                earlier = scope(old)
                if (not earlier or earlier["catalogue"] != new["catalogue"]
                        or earlier["operation"] == new["operation"] or earlier["dimension"] == new["dimension"]
                        or set(earlier["documents"]).intersection(new["documents"])):
                    return False
    return bool(prior)


def focus(prior, current, proof, read, correction):
    """Compare product content and document identity, never incidental dispatch timestamps."""
    old, new = prior["document"], current["document"]
    before = {op["id"]: op for op in old["research_operations"]["operations"]}
    after = {op["id"]: op for op in new["research_operations"]["operations"]}
    ids = set(after)
    full = {"changed": sorted(ids), "affected": [], "reusable": {}}
    basis = proof["basis"]
    if (not ids or before.keys() != after.keys() or basis.get("correction") != correction
            or prior["upstream_sources"] != current["upstream_sources"]
            or not basis.get(research_gate.KEY, {}).get("targeted")
            or old["research_operations"]["non_operation_clauses"] != new["research_operations"]["non_operation_clauses"]
            or old.get("research_followup") != new.get("research_followup")
            or len(old["document_refs"]) != 1 or len(new["document_refs"]) != 1):
        return full
    then, now = (_sections(read(doc["document_refs"][0]), ids) for doc in (old, new))
    if not then or not now or then.get(None) != now.get(None):
        return full
    left, right = _claims(old), _claims(new)
    if left.keys() != right.keys():
        return full
    changed = {k for k in ids if before[k] != after[k] or then[k] != now[k]}
    affected = set(changed)
    links, users, shared = defaultdict(set), defaultdict(set), defaultdict(set)
    references = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, sorted(ids))) + r")(?![\w-])")
    for entries, sections, draft in ((before, then, prior), (after, now, current)):
        for key, operation in entries.items():
            for index in _citations(operation):
                users[index].add(key)
                shared[urldefrag(draft["document"]["sources"][index]["url"])[0]].add(key)
                shared[draft["retrieved"][index]["retrieval"]["hash"]].add(key)
            for related in references.findall(sections[key] + "\n" + str(operation)):
                links[related].add(key)
                links[key].add(related)
    previous = proof["review"]["authority"]
    passed = {r["criterion_id"]: r["reason"] for r in previous["coverage"] if r["status"] == "satisfied"}
    for finding in previous["findings"]:
        passed.pop(finding["criterion_id"], None)
        operations = {ref.split(":")[1] for ref in finding["observation_refs"] if ref.startswith("operation:")}
        if (not operations or not operations <= ids or finding["kind"] == "source_dispute"
                or any(finding["criterion_id"] not in before[k]["clause_ids"] for k in operations)):
            return full
        affected.update(operations)
    affected.update(k for k in ids if OPERATION + k not in passed)
    for name in ids:
        for other in references.findall(passed.get(OPERATION + name, "")):
            links[other].add(name)

    def snapshots(draft):
        return [(row, capture["retrieval"]["hash"], capture["retrieval"]["final_url"])
                for row, capture in zip(draft["document"]["sources"], draft["retrieved"], strict=True)]
    a, b = snapshots(prior), snapshots(current)
    dirty = {i for i in range(max(len(a), len(b))) if i >= min(len(a), len(b)) or a[i] != b[i]}
    for key in left:
        if left[key] != right[key] or CLAIM + key not in passed:
            dirty.update(left[key]["source_indexes"] + right[key]["source_indexes"])
    for index in dirty:
        affected.update(users[index])
    for group in shared.values():
        first = next(iter(group))
        links[first].update(group)
        for name in group:
            links[name].add(first)
    queue = list(affected)
    while queue:
        for k in links[queue.pop()] - affected:
            queue.append(k)
            affected.add(k)
    reusable = {OPERATION + k: passed[OPERATION + k] for k in sorted(ids - affected)}
    for key, claim in right.items():
        if (left[key] == claim and CLAIM + key in passed and claim["disposition"] == "supported"
                and claim["source_indexes"] and all(i not in dirty and users[i] and not users[i] & affected
                                                    for i in claim["source_indexes"])):
            reusable[CLAIM + key] = passed[CLAIM + key]
    return {"changed": sorted(changed), "affected": sorted(affected - changed), "reusable": reusable}


def inspection(authority, run, pending):
    source = pending["request"].get(research_edits.BASE)
    if not source or not pending["request"].get("research_revision") or pending.get("citation_predecessor"):
        return None
    def get(name):
        return authority.store.get(run, name)
    generation = source["generation"]
    prior = research_edits.predecessor(get, generation, pending["upstream_sources"], pending["base"])
    if not prior or source != research_edits.catalogue(prior, generation):
        raise StateConflict("调研复审的历史候选与本次修订基线不匹配。")
    reset = get(f"recovery/gate-history/{generation - 1}")["pending"]
    permit = get(reset["permit"])
    review = permit["authority_failure"]["evidence"].get("review")
    if not review and reset.get("repair_review"):
        review = get("authority/reviews/" + reset["repair_review"])["review"]
    if not review:
        return None
    proof = authority.receipt(run, review)
    if (review["approved"] or proof["owned_candidate"] != prior["document"]
            or proof["basis"]["candidate_hash"] != digest({"research": prior["document"]})):
        raise StateConflict("调研复审无法核实上一稿的退回结论。")
    correction = get("authority/correction")
    return focus(prior, pending, proof, authority.document_text,
                 correction if correction and correction.get("owner") == "provider_research"
                 and not correction.get("completed") else None)
