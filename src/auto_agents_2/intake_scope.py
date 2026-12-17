"""Bind product rechecks to unchanged evidence in the immediately preceding review."""
import re
from collections import defaultdict

from .intake_evidence import _sources
from .util import digest

FOCUS = "intake_focus"
VERSION = "source-sections-v1"
SWEEP = (
    "Use source_sections as a checklist of inclusive, 1-based lines of the original input. "
    "Walk every section back to the specification and schedule, including text outside numbered AC rows. "
    "Check each table row across all columns with its surrounding rules, exceptions and evidence. "
    "Keep optional actions optional and preserve every condition that applies if selected. "
    "For a gap inspect the whole section, sibling rows and related requirements for the same omission "
    "in this pass. Start with prior findings where marked. Check all submitted answers separately. "
    "This index is navigation only. Read the complete sources."
)


def source_sections(text, review=None):
    """Index every line once, including preambles, prose between tables and fenced examples."""
    lines = text.split("\n")
    sections = []
    fence = None
    end = 0
    for i, line in enumerate(lines, 1):
        raw = line.strip()
        if fence:
            if raw.startswith(fence) and not raw.lstrip(fence[0]).strip():
                fence = None
            continue
        heading = re.match(r"^ {0,3}#{1,6}\s+(.+)", line)
        if i == 1 or heading:
            if sections:
                sections[-1]["last"] = i - 1
            sections.append({"first": i, "last": len(lines), "heading": heading[1][:96] if heading else ""})
        if marker := re.match(r"^(?:`{3,}|~{3,})", raw):
            fence = marker[0]
        elif i > max(1, end) and "|" in raw and "|" in lines[i - 2]:
            cells = raw.strip("|").split("|")
            if len(cells) > 1 and all(re.fullmatch(r"\s*:?-{3,}:?\s*", cell) for cell in cells):
                end = i
                while end < len(lines) and "|" in lines[end] and not lines[end].lstrip().startswith("#"):
                    end += 1
                sections[-1].setdefault("tables", []).append([i - 1, end])
    # Only unambiguous original quotations can direct attention. An unlocated
    # objection still travels in full in review_feedback and the review receipt.
    for i, finding in enumerate((review or {}).get("findings", []), 1):
        for quote in re.findall(r"「([^」]+)」", finding["evidence"]):
            pos = text.find(quote)
            if pos < 0 or pos != text.rfind(quote):
                continue
            pos = text.count("\n", 0, pos) + 1
            section = next(s for s in sections if s["first"] <= pos <= s["last"])
            section.setdefault("findings", {})[f"f{i}"] = pos
    return sections


CHECK = (
    "Check each requirement together with all its scheduled rows. Read every applicable original "
    "acceptance row across all columns, including minimum evidence. Check the source in reverse too: "
    "find omitted requirements, prohibitions, defaults, state transitions, recovery, cross-device and "
    "cross-stage obligations. Check prototype and working application evidence separately. A submitted "
    "row in the schedule is binding without repetition in the prose. Do not require restating it. "
    "Report all distinct gaps in one pass. Before approval independently verify the complete contract, "
    "including all unchanged work, submitted answers, timing and prior objections."
)
RECHECK = (
    "Start with changed and affected groups and the preceding objections. Check related obligations "
    "together. For an eligible unchanged group you may explicitly confirm its previous assessment "
    "after checking it still applies. Reopen any newly discovered gap, even on an unchanged row. "
    "Always give fresh judgments on the entire input and schedule. Approval requires a full final check."
)


def _sections(basis, draft, ids):
    """Only a hash-matched, unambiguously partitioned document supports local reuse."""
    refs = draft.get("document_refs", [])
    if len(refs) != 1:
        return None
    text = basis["sources"]["candidate"]["text"]
    # The document is the final component of the quotation view. Metadata
    # and the controller-generated appendix are compared separately.
    from .review_authority import source_text

    prefix = source_text(draft) + "\n"
    body = text[len(prefix):]
    if not text.startswith(prefix) or digest(body) != refs[0].get("object", {}).get("hash"):
        return None
    body = body.partition("<!-- aa2:acceptance:start -->")[0]
    parts = defaultdict(list)
    current = None
    for line in body.splitlines(keepends=True):
        heading = re.match(r"^#{1,6}\s+([^\s:：]+)", line)
        if heading:
            current = heading[1] if heading[1] in ids else None
            if current and current in parts:
                return None
        parts[current].append(line)
    if not ids <= parts.keys():
        return None
    return {k: "".join(v) for k, v in parts.items()}


def _groups(draft):
    groups = {r["id"]: {"requirement": r, "coverage": [], "schedule": []} for r in draft["requirements"]}
    if len(groups) != len(draft["requirements"]) or any(not key.strip() for key in groups):
        return {}
    for field, key in (("coverage", "coverage"), ("acceptance_schedule", "schedule")):
        for index, row in enumerate(draft.get(field, [])):
            if row["requirement_id"] not in groups:
                return {}
            groups[row["requirement_id"]][key].append((index, row))
    return groups


def _globals(draft):
    local = {"requirements", "coverage", "acceptance_schedule", "summary", "document_refs", "repair_account"}
    return {k: v for k, v in draft.items() if k not in local}


def _citations(text, schedule):
    """Resolve explicit row references against the review that supplied the reason."""
    for match in re.finditer(r"(?<![A-Za-z0-9_])r([1-9][0-9]*)(?![A-Za-z0-9_])"
                             r"(?:\s*(?:至|到|[-–—~])\s*r([1-9][0-9]*)(?![A-Za-z0-9_]))?", text):
        left, right = match.groups()
        if "r" + left not in schedule or right and "r" + right not in schedule:
            continue
        start, end = sorted((int(left), int(right or left)))
        for index in range(start, end + 1):
            yield schedule[f"r{index}"]["requirement_id"]


def inspection(basis, draft, previous, contract):
    groups = _groups(draft)
    rows = {item["id"]: [] for item in draft["requirements"]}
    for name, clause in contract["schedule"].items():
        rows.setdefault(clause["requirement_id"], []).append(name)
    full = {"groups": rows, "changed": sorted(rows), "affected": [], "reusable": {}}
    if (not previous or not contract["attempt"] or not groups or basis.get("revision")
            or previous["review"]["approved"]):
        return full
    prior = previous["basis"]
    old = previous["owned_candidate"]
    correction = basis.get("correction")
    if (prior.get("correction") != correction or prior.get("revision") or _sources(prior) != _sources(basis)
            or digest({"assessment": old}) != prior["candidate_hash"]):
        return full
    if correction:
        from .intake_matrix import KEY
        if (correction.get("owner") != "clarify" or correction.get("previous_kind") != "proposal"
                or not contract.get("inherited_count") or prior["intake_contract"].get(KEY) != contract[KEY]):
            return full
    earlier = _groups(old)
    if groups.keys() != earlier.keys():
        return full
    ids = set(groups)
    now, then = _sections(basis, draft, ids), _sections(prior, old, ids)
    if not now or not then:
        return full
    before, after = _globals(old), _globals(draft)
    global_changes = {key for key in before.keys() | after.keys()
                      if key not in before or key not in after or before[key] != after[key]}
    if now.get(None) != then.get(None):
        global_changes.add("document")
    if global_changes and contract.get(FOCUS) != VERSION:
        return full
    changed = {k for k in ids if now[k] != then[k] or groups[k] != earlier[k]}
    authority = previous["review"]["authority"]
    eligible = {v["criterion_id"]: v["reason"] for v in authority["coverage"] if v["status"] == "satisfied"}
    for issue in authority["findings"]:
        eligible.pop(issue["criterion_id"], None)
    affected = changed | {k for k in ids if "product:" + k not in eligible}
    # Include both ends of cross-references, including removed links, and
    # groups that depend on the same submitted evidence.
    links, shared = defaultdict(set), defaultdict(set)
    references = re.compile(r"(?<![A-Za-z0-9_-])(?:" + "|".join(map(re.escape, sorted(ids))) + r")(?![A-Za-z0-9_-])")
    if "document" in global_changes:
        for parts in (now, then):
            affected.update(references.findall(parts.get(None, "")))
    if "visual_brief" in global_changes:
        left, right = before.get("visual_brief") or {}, after.get("visual_brief") or {}
        for field in left.keys() | right.keys():
            if left.get(field) != right.get(field):
                affected.update(references.findall(str([left.get(field), right.get(field)])))
    # A finding on the whole input can cite several local groups. References
    # only expand the recheck, never prove that an issue was resolved.
    old_schedule = prior["intake_contract"]["schedule"]
    if correction:
        # The whole-input and amendment decisions are always fresh. Also
        # recheck local groups named in the disputed method or kept IDs.
        for detail in correction["clauses"] + correction["preserve_ids"]:
            affected.update(references.findall(detail))
            affected.update(_citations(detail, old_schedule))
            affected.update(k for k in ids if detail in now[k] or detail in then[k])
    for finding in previous["review"]["findings"]:
        detail = "\n".join(finding.values())
        affected.update(references.findall(detail))
        affected.update(_citations(detail, old_schedule))
    for key in ids:
        reason = eligible.get("product:" + key, "")
        for dependency in (*references.findall(reason), *_citations(reason, old_schedule)):
            links[dependency].add(key)
    for entries, sections in ((earlier, then), (groups, now)):
        for key, entry in entries.items():
            for other in references.findall(sections[key] + "\n" + str(entry)):
                links[key].add(other)
                links[other].add(key)
            for _, row in entry["schedule"]:
                if row["source_ref"] == "specification" and changed:
                    affected.add(key)
                shared[(row["source_ref"], row["quote"])].add(key)
    for common in shared.values():
        if len(common) > 1:
            first = next(iter(common))
            for key in common:
                links[key].add(first)
                links[first].add(key)
    queue = list(affected)
    while queue:
        for key in links[queue.pop()] - affected:
            affected.add(key)
            queue.append(key)
    result = {"groups": rows, "changed": sorted(changed), "affected": sorted(affected - changed)}
    if global_changes:
        # Separate local edits from the whole-document impact. Every group
        # still needs a fresh assessment, even if its own bytes did not change.
        return {**result, "global_changes": sorted(global_changes),
                "global_recheck": sorted(ids - affected), "reusable": {}}
    return {**result, "reusable": {"product:" + k: eligible["product:" + k] for k in sorted(ids - affected)}}


def split(draft, inspection):
    """Present changed and dependent work first. Keep a lossless, disjoint remainder."""
    focus = set(inspection["changed"] + inspection["affected"])
    primary = {k: v for k, v in draft.items() if k not in {"requirements", "coverage", "acceptance_schedule"}}
    retained = {}
    for field, key in (("requirements", "id"), ("coverage", "requirement_id")):
        primary[field] = [item for item in draft[field] if item[key] in focus]
        retained[field] = [item for item in draft[field] if item[key] not in focus]
    primary["acceptance_schedule"], retained["acceptance_schedule"] = {}, {}
    for name, row in draft["acceptance_schedule"].items():
        side = primary if row["requirement_id"] in focus else retained
        side["acceptance_schedule"][name] = row
    return primary, retained
