"""Compare evidenced failures across completed attempts before repeating a repair."""
import re
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import Field

from .acceptance_clauses import REPAIR_INSTRUCTIONS, VERSION
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .errors import RecoveryPathExhausted
from .faults import StateConflict
from .models import Record
from .recovery import check_rows
from .review_authority import source_identity, source_text
from .util import digest

METHOD_PROTOCOL = "repair-method-v2"
INTAKE_METHOD_PROTOCOL = "clarification-method-v3"


class UnboundPreviousTarget(RecoveryPathExhausted):
    """A completed diagnosis cited an unavailable historical target."""


class CauseComparison(Record):
    current_id: str
    previous_id: str
    relationship: Literal["shared_cause", "distinct_cause", "insufficient_evidence"]
    cause: str = Field(min_length=1)
    location: str = Field(min_length=1)
    previous_method: str = Field(min_length=1)
    next_method: str = Field(min_length=1)
    original_case: str = Field(min_length=1)
    sibling_case: str = Field(min_length=1)
    counterexample: str = Field(min_length=1)
    expected: str = Field(min_length=1)


class RepairAssessment(Record):
    comparison_hash: str
    action: str
    comparisons: list[CauseComparison] = Field(min_length=1)


Strategy = Literal["change_source", "correct_interpretation", "change_rule", "change_data_flow",
                   "repair_environment", "change_verification", "complete_response"]


class MethodComparison(CauseComparison):
    strategy: Strategy
    previous_strategy: Strategy | Literal["repeat_existing", "use_unverified_claim"]
    current_fact: str = Field(min_length=1, description="Exact excerpt of the current observation, subject or failure reason.")
    previous_fact: str = Field(min_length=1, description="Exact excerpt of the previous observation, subject or failure reason.")
    target: str = Field(min_length=1, description="One exact controller-supplied method_targets key for this topic.")
    previous_target: str = Field(min_length=1, description="Key identifying the earlier method's input, source or criterion.")
    change_supported: bool = Field(description="True only for a materially different, verifiable method supported by these facts.")


class MethodAssessment(RepairAssessment):
    prerequisite: Literal["in_scope", "user_choice", "more_permission", "missing_evidence", "external_state_unknown"]
    user_question: str = Field(default="", max_length=180, description=(
        "Empty when in scope. Otherwise state the concrete missing fact or decision in one short plain Chinese "
        "sentence, without raw logs, identifiers or secret values."))
    comparisons: list[MethodComparison] = Field(min_length=1)


class InteractionBoundary(Record):
    kind: Literal["required_interaction", "simulated_processing"]
    prototype_quote: str = Field(min_length=1, description="Exact excerpt of the supplied current interaction obligation.")
    execution_key: str = Field(description="Related later execution key for simulated processing, otherwise empty.")
    source_quote: str = Field(min_length=1, description="Exact excerpt from the sealed source excerpt for this issue.")
    scenario: str = Field(min_length=1, description="One exact supplied scenario ID for an executed control.")
    reason: str = Field(min_length=1, description="What must work now, what is simulated, and what remains mandatory later.")


class InteractionComparison(MethodComparison):
    strategy: Literal[Strategy, "isolate_simulation"]
    previous_strategy: Literal[Strategy, "isolate_simulation", "repeat_existing", "use_unverified_claim"]
    boundary: InteractionBoundary | None


class InteractionAssessment(MethodAssessment):
    comparisons: list[InteractionComparison] = Field(min_length=1)


PREREQUISITE_REASONS = {
    "user_choice": "下一步需要你决定产品要求。",
    "more_permission": "下一步超出了本轮已授权的范围。",
    "missing_evidence": "现有检查记录无法支持另一种可验证的修法。",
    "external_state_unknown": "尚未确认上次外部提交的结果，需要先核实实际状态。",
}


def _quotes_fact(quote, observation):
    if observation.get("prototype_failure"):
        values = [observation["prototype_failure"]["detail"]]
    elif observation.get("check") or "subject" in observation:
        values = [observation.get("subject"), observation.get("check"), *(observation.get("reasons") or [])]
    elif observation.get("review"):
        values = [observation["observation"]]
    else:
        values = observation.get("inputs", [])
    return bool(quote.strip()) and any(isinstance(v, str) and quote in v for v in values)


def trial_key(topic, action, row):
    return "repair/trial/" + digest([METHOD_PROTOCOL, topic, action, row.strategy, row.target])


def trial_keys(result, observed, prior, *, separate=None):
    """Stable across changes to review wording, attempt IDs and proposal text."""
    topics = {fact["id"]: topic for topic in prior for fact in observed[topic]}
    keys = set()
    for row in result.comparisons:
        coarse = trial_key(topics[row.current_id], result.action, row)
        keys.update((separate or {}).get(row.current_id) or {coarse})
    return sorted(keys)


def _revision_schedule_rows(basis, schedule, findings):
    """Resolve proposal citations against the controller's catalogue of this draft."""
    from .contract_reentry import catalogue

    revision = basis.get("revision") or {}
    if revision.get("owner") != "clarify":
        return {}
    entries = catalogue("clarify", {"acceptance_schedule": schedule})
    result = {}
    for finding in findings:
        name = finding.get("method_source", "")
        if (finding["kind"] != "source_dispute" or finding["owner"] != "clarify"
                or not name.startswith("revision:new:")):
            continue
        ident = name.removeprefix("revision:new:")
        entry = entries.get(ident)
        if not entry:
            if (finding["criterion_id"] == "stage:acceptance-schedule"
                    or revision.get("new", {}).get(ident, {}).get("field") == "acceptance_clause"):
                result[finding["finding_index"]] = None
            continue
        source = basis["sources"].get(name, {})
        value = entry["value"]
        index = finding["finding_index"]
        if (revision.get("new", {}).get(ident) != entry or source.get("revision_item_id") != ident
                or source.get("kind") != "proposal" or source.get("owner") != "clarify"
                or source.get("value") != value or source.get("text") != source_text(value)
                or not finding["method_quote"] or finding["method_quote"] not in source["text"]):
            result[index] = None
        else:
            result[index] = (value["requirement_id"], value["key"])
    return result


_DOCUMENT_LINES = re.compile(r"候选(?:文档|规格)第([0-9、，,–— \t-]+)行")


def _document_schedule_rows(authority, draft, seal, detail, verified):
    """Corroborate an input finding's line references with independently disputed rows."""
    citations = _DOCUMENT_LINES.findall(detail["evidence"])
    refs = [ref for ref in draft.get("document_refs", []) if ref["seal"] == seal]
    if len(citations) != 1 or len(refs) != 1:
        return set()
    lines = authority.document_text(refs[0]).splitlines()
    slots = {part.strip() for part in re.split(r"[,，、;；]", detail["location"])}
    table = {}
    for clause in draft["acceptance_schedule"]:
        row = (clause["requirement_id"], clause["key"])
        slot = f"{row[0]}[{clause['acceptance_index']}]"
        if row in verified and slot in slots:
            table[f"`{row[1]}`", slot] = (row, clause["behavior"])
    rows = set()
    for part in re.split(r"[,，、]", citations[0]):
        span = re.fullmatch(r"([1-9][0-9]{0,8})(?:\s*[-–—]\s*([1-9][0-9]{0,8}))?", part.strip())
        if not span:
            return set()
        start, end = int(span[1]), int(span[2] or span[1])
        if not 1 <= start <= end <= len(lines):
            return set()
        for line in lines[start - 1:end]:
            if not line.lstrip().startswith("|") and start == end:
                continue  # A separate prose citation carries no schedule identity.
            cells = [cell.strip() for cell in line.strip().split("|")]
            match = table.get(tuple(cells[1:3]))
            if not line.lstrip().startswith("|") or not match or match[1] not in cells[3:]:
                return set()
            rows.add(match[0])
    return rows


def _corroborated_goal_rows(basis, review, finding, structured):
    """Older reviews can independently cite the same unique input clause on a revision row."""
    text = basis["sources"].get("input", {}).get("text", "")
    units = {value.strip() for value in _INPUT_BOUNDARIES.split(text) if value.strip()}
    detail = review["findings"][finding["finding_index"]]
    clauses = _cited_input_clauses(units, finding["source_quote"], detail["evidence"])
    if len(clauses) != 1:
        return set()
    (_, clause), = clauses
    if text.count(clause) != 1:
        return set()
    return {row for index, row in structured.items() if row and clause in review["findings"][index]["evidence"]}


def _review_schedule_rows(authority, draft, seal, review, basis):
    schedule = draft.get("acceptance_schedule") or []
    findings = review["authority"]["findings"]
    structured = _revision_schedule_rows(basis, schedule, findings)
    verified = set(structured.values()) - {None}
    result = {}
    for finding in findings:
        index = finding["finding_index"]
        detail = review["findings"][index]
        keys = _cited_schedule_keys(authority, draft, seal, detail["location"], detail["evidence"])
        rows = [(row["requirement_id"], row["key"]) for row in schedule if row["key"] in keys]
        if index in structured:
            bound = structured[index]
            if not bound or keys and bound[1] not in keys:
                result[index] = frozenset()
                continue
            rows = [row for row in rows if row[1] != bound[1]] + [bound]
            keys.add(bound[1])
        elif not keys and verified and finding["criterion_id"] == "input:goals":
            linked = _document_schedule_rows(authority, draft, seal, detail, verified)
            if not linked and "source_quote" in finding and not _DOCUMENT_LINES.search(detail["evidence"]):
                linked = _corroborated_goal_rows(basis, review, finding, structured)
            result[index] = frozenset(linked)
            continue
        # A key is unique only within a requirement. Never infer one owner or
        # discard an unresolved citation from a multi-row finding.
        if len(rows) != len(keys) or {key for _, key in rows} != keys:
            rows = []
        result[index] = frozenset(rows)
    return result


def _intake_review_rows(engine, rid, pending, guards):
    review = pending.get("review")
    if not review or review["approved"] or not review.get("authority"):
        return {}
    proof = engine.authority.receipt(rid, review)
    draft = proof["owned_candidate"]
    seal = pending["candidate"].get("seal")
    if (proof["basis"]["scope"] != "coverage_review" or draft != pending["metadata"]
            or not seal or not any(ref["seal"] == seal for ref in draft.get("document_refs", []))):
        raise StateConflict("Clarification repair lost its reviewed schedule")
    guards["authority/reviews/" + proof["review_hash"]] = proof
    reviewed = _review_schedule_rows(engine.authority, draft, seal, review, proof["basis"])
    result = {}
    for finding in review["authority"]["findings"]:
        index = finding["finding_index"]
        topic = _review_topic("clarify", finding, proof["basis"])
        result[digest([proof["review_hash"], index])] = (topic, reviewed[index])
    return result


class _ObligationChange(NamedTuple):
    row: tuple[str, str]
    previous: str
    current: str


def _answer_obligations(engine, rid, draft, guards):
    """Only complete, distinct submitted answer lines corroborated by their own schedule."""
    reviewed = _intake_review_rows(engine, rid, draft, guards)
    if not reviewed:
        return {}
    review = draft["review"]
    review_id = digest(review)
    basis = guards["authority/reviews/" + review_id]["basis"]
    schedule = {(r["requirement_id"], r["key"]): r for r in draft["metadata"]["acceptance_schedule"]}
    satisfied = {r["criterion_id"] for r in review["authority"].get("coverage", []) if r["status"] == "satisfied"}
    sources = basis.get("sources", {})
    accepted = [s["value"] for name, s in sources.items()
                if name in satisfied and name.startswith("revision:new:") and isinstance(s.get("value"), dict)
                and s["value"].get("key")]
    result = {}
    for proof in review["authority"]["findings"]:
        name = proof["criterion_id"]
        if not name.startswith("answer:") or proof["kind"] == "advisory":
            continue
        source = sources.get(name, {})
        text, quote = source.get("text", ""), proof["source_quote"]
        identity = digest([review_id, proof["finding_index"]])
        _, rows = reviewed[identity]
        if source.get("kind") != "submitted_answer" or quote not in text.splitlines() or text.count(quote) != 1:
            continue
        slots = {(c["requirement_id"], c["acceptance_index"]) for c in schedule.values()
                 if c["source_ref"] == name and c["quote"].strip() and c["quote"] in quote}
        for row in rows:
            if (row[0], schedule[row]["acceptance_index"]) not in slots:
                continue
            key = (name, row)
            if key in result:
                result[key] = None
            else:
                result[key] = (identity, digest(source), quote, schedule[row], schedule[row] in accepted)
    return {key: value for key, value in result.items() if value}


_INPUT_BOUNDARIES = re.compile(r"[。；;|\n]")


def _cited_input_clauses(units, quote, evidence):
    # Match whole units within the review's source span. A table header elsewhere
    # in the input may also occur as a word inside the quoted requirement.
    clauses = set()
    for part in _INPUT_BOUNDARIES.split(quote):
        unit = part.strip()
        if unit not in units:
            continue
        if unit in evidence:
            clauses.add((unit, unit))
            continue
        # A verbatim, delimited final clause can identify the obligation. Keep
        # the full unit as its trial identity so expanding the quote cannot retry it.
        _, comma, tail = unit.rpartition("，")
        tail = tail.strip()
        if comma and tail and f"「{tail}」" in evidence:
            clauses.add((unit, tail))
    return clauses


def _schedule_obligations(engine, rid, draft, guards):
    """Pair a verified input citation with the dispute about that exact scheduled behavior."""
    reviewed = _intake_review_rows(engine, rid, draft, guards)
    if not reviewed:
        return {}
    review = draft["review"]
    review_id = digest(review)
    basis = guards["authority/reviews/" + review_id]["basis"]
    source = basis.get("sources", {}).get("input", {})
    if source.get("kind") != "submitted_input":
        return {}
    text = source["text"]
    units = {unit.strip() for unit in _INPUT_BOUNDARIES.split(text)}
    units = {unit for unit in units if unit and not re.fullmatch(r"(?:AC|FR)-[0-9]+", unit)}
    schedule = {(r["requirement_id"], r["key"]): r for r in draft["metadata"].get("acceptance_schedule") or []}
    citations, disputes = {}, {}
    for proof in review["authority"]["findings"]:
        index = proof["finding_index"]
        identity = digest([review_id, index])
        _, rows = reviewed[identity]
        if proof["owner"] != "clarify" or proof["kind"] == "advisory":
            continue
        if proof["criterion_id"] == "input:goals":
            # Count only complete source clauses quoted in the finding. Neither the
            # broad table row nor a reviewer paraphrase identifies a new obligation.
            quote = proof["source_quote"]
            evidence = review["findings"][index]["evidence"]
            clauses = _cited_input_clauses(units, quote, evidence)
            for row in rows:
                citations.setdefault(row, []).append((identity, clauses))
        elif proof["criterion_id"] == "stage:acceptance-schedule" and proof["kind"] == "source_dispute":
            for row in rows:
                if proof["method_quote"] in (schedule[row]["behavior"], source_text(schedule[row])):
                    disputes.setdefault(row, []).append(identity)
    result = {}
    for row in citations.keys() & disputes.keys():
        if (len(citations[row]) != 1 or len(disputes[row]) != 1 or schedule[row]["source_ref"] != "input"
                or not schedule[row]["quote"].strip() or schedule[row]["quote"] not in text):
            continue
        goal, clauses = citations[row][0]
        if len(clauses) != 1:
            continue
        (unit, clause), = clauses
        if text.count(clause) == 1:
            result[row] = (goal, disputes[row][0], digest(text), unit, clause, schedule[row])
    return result


def _changed_obligations(engine, rid, pending, guards):
    """Derive local validation facts without changing the frozen provider request."""
    current = _schedule_obligations(engine, rid, pending, guards)
    answers = _answer_obligations(engine, rid, pending, guards)
    if not (current or answers) or not pending.get("parent"):
        return {}
    with engine.store.connect() as db:
        parents = [(key, draft) for key, draft in engine.store.checkpoint_rows_db(
            db, rid, prefix="candidate/clarify-history/") if isinstance(draft, dict) and draft.get("candidate") == pending["parent"]
            and key.endswith("/" + digest(draft))]
    if len(parents) != 1:
        return {}
    key, parent = parents[0]
    guards[key] = parent
    previous = _schedule_obligations(engine, rid, parent, guards)
    changed = {}
    if answers:
        earlier = _answer_obligations(engine, rid, parent, guards)
        for key in answers.keys() & earlier.keys():
            _, row = key
            new, source, quote, after, checked = answers[key]
            old, old_source, old_quote, before, _ = earlier[key]
            if checked and source == old_source and quote != old_quote and before["behavior"] != after["behavior"]:
                changed[new, old, row[1]] = _ObligationChange(row, digest([source, old_quote]), digest([source, quote]))
    for row in current.keys() & previous.keys():
        goal, dispute, source, unit, _, after = current[row]
        old_goal, old_dispute, old_source, old_unit, old_clause, before = previous[row]
        if (source != old_source or unit == old_unit or before["behavior"] == after["behavior"]
                or old_clause in before["quote"] or old_clause not in after["quote"]):
            continue
        for new, old in ((goal, old_goal), (dispute, old_dispute)):
            changed[new, old, row[1]] = _ObligationChange(row, digest([source, old_unit]), digest([source, unit]))
    return changed


def _obligation_change(comparison, changed):
    if (changed and comparison.strategy == comparison.previous_strategy
            and (comparison.strategy == "change_verification"
                 or comparison.strategy == "correct_interpretation" and comparison.target == "criterion/input:goals")):
        return changed.get((comparison.current_id, comparison.previous_id, comparison.previous_target))


def intake_trial_updates(engine, rid, pending, result, observed, prior, guards, changed=None):
    """Check each verified schedule row, retaining the coarse guard for unbound findings."""
    store = engine.store
    permit = digest(pending["candidate"])
    parent = digest(pending.get("parent"))
    current = {fact["id"]: (topic, fact.get("clause")) for topic in prior for fact in observed[topic]}
    reviewed = _intake_review_rows(engine, rid, pending, guards)
    archived = {}
    updates = {}
    for comparison in result.comparisons:
        topic, clause = current[comparison.current_id]
        distinct = _obligation_change(comparison, changed)
        overlap = set()
        rows = ()
        if clause and comparison.target == "criterion/" + clause:
            reviewed_topic, reviewed_rows = reviewed.get(comparison.current_id, (None, ()))
            if reviewed_topic == topic:
                rows = reviewed_rows
        coarse = "repair/trial/" + digest([METHOD_PROTOCOL, topic, result.action,
                                          comparison.strategy, comparison.target])
        owner = guards[coarse] = store.get(rid, coarse)
        for row in sorted(rows):
            key = "repair/trial/" + digest([METHOD_PROTOCOL, "acceptance_schedule", result.action,
                                           comparison.strategy, row])
            guards[key] = store.get(rid, key)
            if guards[key] not in (None, permit):
                if not distinct or distinct.row != row:
                    raise RecoveryPathExhausted({"trial": key}, "需求修订已经试过这套办法。")
                # Preserve the original owner. Each later step needs the previous
                # clause's trial and cannot reuse any clause already attempted.
                prior_key = "repair/trial/" + digest([key, distinct.previous])
                prior_owner = guards[prior_key] = store.get(rid, prior_key)
                if prior_owner != parent and not (prior_owner is None and guards[key] == parent):
                    raise RecoveryPathExhausted({"trial": prior_key}, "需求修订已经试过这套办法。")
                updates[prior_key] = parent
                if owner in (parent, guards[key]):
                    overlap.add(row)
                key = "repair/trial/" + digest([key, distinct.current])
                guards[key] = store.get(rid, key)
                if guards[key] not in (None, permit):
                    raise RecoveryPathExhausted({"trial": key}, "需求修订已经试过这套办法。")
            updates[key] = permit
        if owner in (None, permit):
            updates[coarse] = permit
            continue
        if not rows:
            raise RecoveryPathExhausted({"trial": coarse},
                                        "无法把本轮审查意见对应到具体的验收排期。请指出涉及的需求、验收条目及预期行为。")
        if owner not in archived:
            with store.connect() as db:
                candidates = store.checkpoint_rows_db(db, rid, prefix="candidate/clarify-history/")
                archived[owner] = {}
                for key, draft in candidates:
                    if isinstance(draft, dict) and digest(draft.get("candidate")) == owner and key.endswith("/" + digest(draft)):
                        guards[key] = draft
                        archived[owner].update(_intake_review_rows(engine, rid, draft, guards))
        previous = [items for old_topic, items in archived[owner].values() if old_topic == topic]
        if not previous or not all(previous):
            raise RecoveryPathExhausted({"trial": coarse}, "无法从上次封存的审查意见中核实曾经修订的验收条目。")
        if all(items.intersection(rows) <= overlap for items in previous):
            continue
        raise RecoveryPathExhausted({"trial": coarse}, "需求修订已经试过这套办法。")
    return updates


def _review_topic(origin, finding, basis):
    return digest([origin, finding.get("owner"), basis.get("scope", "prototype"), finding["criterion_id"]])


def observations(engine, rid, failure, suggested):
    raw = failure.evidence.get("review") or {}
    pending = failure.evidence.get("pending") or {}
    prototype = pending.get("prototype_failure")
    if prototype and pending.get("stage") == suggested.action == "prototype":
        topic = digest(["prototype", prototype["kind"], prototype["code"], prototype["specification"]])
        return {topic: [{"id": digest([topic, pending["generation"], prototype]),
                         "prototype_failure": prototype, "generation": pending["generation"]}]}
    review_id = pending.get("repair_review") or (digest(raw) if isinstance(raw, dict) and raw.get("findings") else None)
    found = {}
    if review_id:
        record = engine.store.get(rid, "authority/prototype-reviews/" + review_id) or engine.store.get(
            rid, "authority/reviews/" + review_id) or {}
        review = record.get("review") or {}
        basis = record.get("basis") or {}
        if digest(review) == review_id and review.get("approved") is False:
            candidate = record.get("owned_candidate") or {}
            if "source" in record and basis.get("authority") == "prototype_review_only":
                from .prototype_review import validate_review
                validate_review(review, basis, record["source"])
                producer = engine.store.get(rid, "prototype/pending") or {}
                if producer.get("review") == review:
                    candidate = producer.get("document") or {}
            else:
                engine.authority.receipt(rid, review)
            account = candidate.get("repair_account") if isinstance(candidate, dict) else None
            authority = {p["finding_index"]: p for p in (review.get("authority") or {}).get("findings", [])}
            for i, f in enumerate(review.get("findings", [])):
                p = authority.get(i, f)
                clause = p.get("criterion_id")
                if not clause or p.get("kind") == "advisory":
                    continue
                # A mixed refusal keeps the complete original receipt. A UI
                # revision cannot spend a repair attempt on controller evidence.
                if (pending.get("stage") == suggested.action == "prototype"
                        and basis.get("authority") == "prototype_review_only" and p.get("owner") == "controller"):
                    continue
                topic = _review_topic(failure.origin_id, p, basis)
                scope = None
                if basis.get("scope") == "research" and suggested.action == "provider_research":
                    from .research_inspection import finding_scope
                    scope = finding_scope(record, p)
                found.setdefault(topic, []).append({"id": digest([review_id, i]), "review": review_id, "clause": clause,
                    "location": f["location"], "observation": f.get("observation") or f["evidence"],
                    "proposed_method": f["resolution"], "candidate": basis.get("candidate_hash"),
                    **({"research_scope": scope} if scope else {}),
                    **({"author_reported_repair": account} if account else {})})
    task = engine.store.get(rid, "develop/task/" + failure.task_id) if failure.task_id else None
    for row in check_rows(failure.evidence):
        if not row.get("command_hash") or not row.get("exit_code") and not row.get("failure_reasons"):
            continue
        failures = (set(row.get("test_ids", [])) - set(row.get("passed_test_ids", []))
                    if row.get("report_status") == "valid" and not row.get("skipped") else set())
        for subject in sorted(failures) or [row["command_hash"]]:
            topic = digest([failure.origin_id, failure.component, failure.step, subject])
            found.setdefault(topic, []).append({"id": digest([topic, row]), "check": row["command_hash"], "subject": subject,
                "source": row.get("source_hash"), "result": row.get("exit_code"), "reasons": row.get("failure_reasons"),
                **({"author_reported_repair": task["implementation"]["repair_account"]}
                   if task and task.get("source_hash") == row.get("source_hash")
                   and (task.get("implementation") or {}).get("repair_account") else {})})
    if not found and failure.evidence_refs:
        topic = digest([failure.origin_id, failure.component, failure.step, suggested.action,
                        failure.reason_code, sorted(failure.obligations)])
        found[topic] = [{"id": digest([topic, failure.model_dump()]), "failure": failure.id, "observation": failure.observation_id,
                         "inputs": failure.evidence_refs, "reason": suggested.reason}]
    return found


def previous_attempts(store, rid, observed, permit_key):
    guards, prior = {}, {}
    for topic in observed:
        key = "repair/attempts/" + topic
        latest = store.get(rid, key)
        guards[key] = latest
        if not latest or latest.get("permit") == permit_key:
            continue
        permit = store.get(rid, latest["permit"]) or {}
        if permit.get("phase") == "completed":
            prior[topic] = latest
            guards[latest["permit"]] = permit
        elif permit.get("method_trial") or latest.get("methods_tried") and not permit:
            raise StateConflict("上一次修复还在执行或等待验证，已保留原进度。")
    return guards, prior


def validate(result, request, changed=None, *, separate=()):
    current = {obs["id"]: topic for topic in request["previous"] for obs in request["current"][topic]}
    assessments = {r.current_id: r for r in result.comparisons}
    if (result.comparison_hash != request["comparison_hash"] or result.action not in request["allowed_actions"]
            or len(assessments) != len(result.comparisons) or set(current) != set(assessments)):
        raise StateConflict("重复修复的诊断未覆盖实际问题或超出了允许动作。")
    if isinstance(result, MethodAssessment) and result.prerequisite != "in_scope":
        from .faults import HumanIntervention, HumanRequirement
        if result.action == "clarify" and result.prerequisite == "missing_evidence" and "current_schedule_keys" in request:
            raise RecoveryPathExhausted({"comparison": result.comparison_hash}, "诊断缺少可核验的需求依据。")
        reason = PREREQUISITE_REASONS[result.prerequisite]
        raise HumanIntervention(HumanRequirement(kind="external_input", reason=reason,
            action=result.user_question.strip() or "处理上述条件后再核对。", resume_condition="所需条件有可核对的依据。",
            evidence_refs=[result.comparison_hash]), reason_code="repair_prerequisite")
    for identity, topic in current.items():
        row = assessments[identity]
        previous = {obs["id"] for obs in request["previous"][topic]["observations"]}
        if (row.previous_id not in previous or row.relationship == "insufficient_evidence"
                or row.relationship == "shared_cause" and row.next_method.strip() == row.previous_method.strip()
                or any(isinstance(v, str) and not v.strip() for v in row.model_dump().values())):
            raise RecoveryPathExhausted({"comparison": result.comparison_hash}, "上次修复仍有问题，尚未确认新的修法或可执行的验证步骤。")
        if isinstance(row, MethodComparison):
            last = request["previous"][topic].get("method")
            if (row.relationship == "shared_cause" and isinstance(last, dict)
                    and any(item["current_id"] == row.previous_id and item.get("strategy") == "isolate_simulation"
                            for item in last.get("comparisons", []))):
                raise RecoveryPathExhausted({"comparison": result.comparison_hash},
                    "同一原因已尝试隔离模拟处理。需要核实新的交互缺陷，不能仅凭新增输入变体继续修订。",
                    proposal=result)
            current_fact = next(r for r in request["current"][topic] if r["id"] == identity)
            previous_fact = next(r for r in request["previous"][topic]["observations"] if r["id"] == row.previous_id)
            previous_prototype = previous_fact.get("prototype_failure")
            previous_targets = ({previous_prototype["target"]} if previous_prototype else
                                set(request["method_targets"][topic]) |
                                {item["target"] for item in request["previous"][topic].get("methods_tried", [])})
            archived_targets = request.get("previous_method_targets", {}).get(row.previous_id, {})
            previous_targets.update(archived_targets)
            same_target = row.previous_target == row.target or (
                row.previous_target in archived_targets and row.target == "criterion/" + current_fact.get("clause", "")
                and (row.previous_target in _location_words(current_fact.get("location", ""))
                     or row.previous_target in request.get("current_schedule_keys", {}).get(identity, ())))
            quotes_match = _quotes_fact(row.current_fact, current_fact) and _quotes_fact(row.previous_fact, previous_fact)
            repeated = (row.previous_strategy == row.strategy and same_target
                        and identity not in separate and not _obligation_change(row, changed))
            if (row.previous_id == identity or not row.change_supported or not quotes_match or repeated
                    or row.target not in request["method_targets"][topic]
                    or any(attempt["method"].strip().casefold() == row.next_method.strip().casefold()
                           for attempt in request["previous"][topic].get("methods_tried", []))
                    or row.previous_method.strip().casefold() == row.next_method.strip().casefold()):
                reason = "现有检查记录无法支持另一种可验证的修法。"
                if result.action == "clarify" and not quotes_match:
                    reason = "诊断引用与本轮或上一轮检查记录不符，缺少可逐字核对的前后依据。"
                elif repeated and archived_targets and current_fact.get("clause") in {
                        "input:goals", "stage:acceptance-schedule"}:
                    reason = ("两轮修订针对同一验收条目，尚未核实本轮新增的验收要求。"
                              "需要能对应到该条目的需求原文，以及上一轮已补齐的检查和本轮仍缺的检查。")
                raise RecoveryPathExhausted({"comparison": result.comparison_hash}, reason,
                                            proposal=result if quotes_match and repeated else None)
            if row.previous_target not in previous_targets:
                reason = ("上一轮检查记录无法核实诊断引用的修订目标，请明确先前改过的条目。"
                          if result.action == "clarify" else "现有检查记录无法支持另一种可验证的修法。")
                raise UnboundPreviousTarget({"comparison": result.comparison_hash}, reason)


def _prototype_history(engine, rid, observation, guards):
    from .prototype_recovery import PENDING, require_observation

    archive_key = f"recovery/gate-history/{observation['generation']}"
    archive = engine.store.get(rid, archive_key) or {}
    pending = archive.get("pending", {})
    checkpoints = archive.get("checkpoints", {})
    permit_key = pending.get("permit")
    permit = engine.store.get(rid, permit_key) if permit_key else None
    if (archive.get("version") != 1 or pending.get("generation") != observation["generation"]
            or pending.get("prototype_failure") != observation["prototype_failure"] or not permit
            or permit.get("phase") != "completed" or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
            or permit.get("authority_failure", {}).get("evidence", {}).get("pending", {}).get("prototype_failure")
               != observation["prototype_failure"]):
        raise StateConflict("Previous prototype repair lost its exact archived observation")
    require_observation(engine, rid, pending, checkpoints.get(PENDING, {}), engine.store.get(rid, "clarify", {}))
    guards.update({archive_key: archive, permit_key: permit})


def method_targets(engine, rid, observed, prior, failure, guards):
    store = engine.store
    targets = {}
    research = store.get(rid, "candidate/provider_research") or {}
    for topic in prior:
        targets[topic] = {}
        for fact in prior[topic].get("observations", []):
            if fact.get("prototype_failure"):
                _prototype_history(engine, rid, fact, guards)
        for fact in observed[topic]:
            if fact.get("prototype_failure"):
                proof = fact["prototype_failure"]
                targets[topic][proof["target"]] = proof["detail"]
                continue
            if fact.get("check"):
                targets[topic]["check/" + fact["check"]] = fact.get("subject")
            if fact.get("review"):
                targets[topic]["criterion/" + fact["clause"]] = fact["location"]
                key = "authority/reviews/" + fact["review"]
                proof = store.get(rid, key)
                if proof is None:
                    key = "authority/prototype-reviews/" + fact["review"]
                    proof = store.get(rid, key)
                if not proof or digest(proof.get("review")) != fact["review"]:
                    raise StateConflict("本次诊断依赖的审查记录已变化。")
                guards[key] = proof
                basis = proof.get("basis") or {}
                if (basis.get("scope") == "research" and proof.get("owned_candidate") == research.get("document")
                        and basis["observations"].get("retrieved_sources") == digest(research.get("retrieved"))):
                    guards["candidate/provider_research"] = research
                    from .research_dates import document_refs
                    for name, doc in document_refs(research["retrieved"]).items():
                        targets[topic]["source/" + name.split(":", 1)[1]] = doc["url"]
            if not fact.get("check") and not fact.get("review"):
                for name in fact.get("inputs", []):
                    value = store.get(rid, name)
                    if value is not None:
                        guards[name] = value
                        targets[topic]["input/" + name] = failure.step
                    else:
                        value = failure.evidence
                        for field in name.removeprefix("failure.evidence.").split("."):
                            value = value.get(field) if isinstance(value, dict) else None
                        if value is not None:
                            targets[topic]["input/" + name] = failure.step
    return targets


def _location_words(location):
    # File names, line numbers and substrings of another clause key do not identify a clause.
    label = re.sub(r"^.*?\.md:\d+(?:-\d+)?", "", location)
    return set(re.findall(r"[A-Za-z0-9_-]+", label))


def _cited_schedule_keys(authority, draft, seal, location, evidence):
    """Resolve named rows in a finding location or a corroborated sealed document line."""
    explicit = re.findall(r"(?<![A-Za-z0-9_.-])(?:assessment\.)?acceptance_schedule\.([A-Za-z0-9_-]+)"
                          r"(?![A-Za-z0-9_.-])", location)
    # Bare names are whole location labels, never words from prose, paths or evidence.
    labels = (part.strip().strip("`") for part in re.split(r"[,，、;；]", _DOCUMENT_LINES.sub("", location)))
    schedule = {row["key"] for row in draft.get("acceptance_schedule") or []}
    named = {label for label in labels if re.fullmatch(r"[A-Za-z0-9_-]+", label)
             and (label in schedule or not re.fullmatch(r"(?:AC|FR)-[0-9]+", label))}
    if explicit or named:
        return set(explicit) | named
    match = re.fullmatch(r"([^\n]+\.md):([1-9][0-9]{0,8})", location)
    if not match:
        return set()
    refs = [ref for ref in draft.get("document_refs", [])
            if ref["seal"] == seal and ref.get("path") == match[1]]
    if len(refs) != 1:
        return set()
    lines = authority.document_text(refs[0]).splitlines()
    index = int(match[2]) - 1
    if index >= len(lines):
        return set()
    cell = re.match(r"^\s*\|\s*`([A-Za-z0-9_-]+)`\s*\|", lines[index])
    if cell and cell[1] in re.findall(r"[A-Za-z0-9_-]+", evidence):
        return {cell[1]}
    return set()


def previous_intake_targets(engine, rid, intake, prior, guards, *, resolve_citations=True, structured=True):
    """Bind acceptance keys cited by each previous finding to the reviewed parent draft."""
    parent = intake.get("parent") or {}
    result = {}
    resolved = {}
    for attempt in prior.values():
        if not parent.get("seal") or attempt.get("candidate") != parent:
            continue
        for fact in attempt["observations"]:
            key = "authority/reviews/" + fact.get("review", "")
            proof = engine.store.get(rid, key)
            if not proof or proof.get("basis", {}).get("scope") != "coverage_review":
                continue
            draft = proof["owned_candidate"]
            if not any(ref["seal"] == parent["seal"] for ref in draft.get("document_refs", [])):
                continue  # Older observations may belong to a different generation.
            review = proof["review"]
            if (proof["review_hash"] != fact["review"] or digest(review) != fact["review"]
                    or review["approved"] or digest({"assessment": draft}) != fact["candidate"]):
                raise StateConflict("Prior clarification observation lost its reviewed draft")
            if key not in guards and engine.authority.receipt(rid, review) != proof:
                raise StateConflict("Prior clarification review receipt changed")
            for index, finding in enumerate(review["findings"]):
                if digest([fact["review"], index]) != fact["id"]:
                    continue
                location = finding["location"]
                if location != fact["location"]:
                    raise StateConflict("Prior clarification finding location changed")
                if structured and review.get("authority"):
                    if key not in resolved:
                        resolved[key] = _review_schedule_rows(engine.authority, draft, parent["seal"],
                                                              review, proof["basis"])
                    bound = resolved[key].get(index, ())
                    if bound:
                        result[fact["id"]] = {name: owner for owner, name in bound}
                        guards[key] = proof
                        continue
                    # A conflicting structured citation must not fall back to words in its location.
                    if any(item["finding_index"] == index and item.get("method_source", "").startswith("revision:new:")
                           for item in review["authority"]["findings"]):
                        continue
                words = _location_words(location)
                if resolve_citations:
                    words.update(_cited_schedule_keys(engine.authority, draft, parent["seal"], location,
                                                      finding.get("evidence", "")))
                rows = [row for row in draft.get("acceptance_schedule") or [] if row["key"] in words]
                targets = {row["key"]: row["requirement_id"] for row in rows}
                if targets and len(targets) == len(rows):
                    result[fact["id"]] = targets
                    guards[key] = proof
    return result


async def diagnose(engine, rid, failure, observed, prior, permit_key, choices, guards, changed=None, *,
                   separate=None):
    store = engine.store
    intake = store.get(rid, "candidate/clarify") or {}
    spec = store.get(rid, "clarify") or {}
    reviewing_intake = (failure.origin_id == "clarify" and failure.step == "coverage_review"
                        and intake.get("phase") == "review_rejected"
                        and intake.get("review") == failure.evidence.get("review"))
    if not reviewing_intake and (intake.get("metadata") != spec or not intake.get("integrated")
                                 or not engine.authority.accepted(rid, "clarify", spec)):
        raise StateConflict("重复修复需要可核验的只读诊断材料。")
    ref = CandidateRef.model_validate(intake["candidate"])
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    comparison = {"previous": prior, "current": observed}
    key = "repair/diagnosis/" + digest([METHOD_PROTOCOL, permit_key, comparison])
    context = {**comparison, "comparison_hash": digest(comparison), "allowed_actions": sorted(choices),
               "failure": failure.model_dump(), "instruction": REPAIR_INSTRUCTIONS}
    old_key = "repair/diagnosis/" + digest([VERSION, permit_key, comparison])
    old = store.get(rid, old_key)
    if old:
        original = store.get(rid, "invocation/" + old_key) or {}
        if (old.get("candidate") != ref.model_dump() or old.get("request") != digest(context)
                or old.get("authority_sources") != engine.authority.identity(rid)
                or old.get("permit") != permit_key or original.get("candidate_seal") != ref.seal
                or any(digest(store.get(rid, k)) != v for k, v in old.get("guards", {}).items())
                or not original.get("artifact") or engine.artifacts.json(original["artifact"]) != original.get("result")):
            raise StateConflict("上次诊断尚未完成或依据已变化，需要核对保存的记录。")
        retained = RepairAssessment.model_validate(original["result"])
        validate(retained, context)
        context["previous_diagnosis"] = retained.model_dump()
        guards.update({old_key: old, "invocation/" + old_key: original})
    targets = method_targets(engine, rid, observed, prior, failure, guards)
    context.update(method_protocol=METHOD_PROTOCOL, method_targets=targets)
    history_guards = {}
    historical = previous_intake_targets(engine, rid, intake, prior, history_guards) if reviewing_intake else {}
    enriched = {**context, "previous_method_targets": historical}
    intake_key = "repair/diagnosis/" + digest([INTAKE_METHOD_PROTOCOL, permit_key, comparison])
    retained_intake = store.get(rid, intake_key) if reviewing_intake else None
    if retained_intake and not historical:
        raise RecoveryPathExhausted({"comparison": context["comparison_hash"]},
                                    "已保存的诊断引用了上一版验收条目，当前审查记录无法核实这些条目的归属。")
    validation_guards = history_guards
    current_keys = {}
    if historical:
        reviewed = _intake_review_rows(engine, rid, intake, validation_guards)
        for topic in prior:
            for fact in observed[topic]:
                _, rows = reviewed.get(fact["id"], (None, ()))
                current_keys[fact["id"]] = {name for _, name in rows}
    validation = {**enriched, "current_schedule_keys": current_keys}
    if retained_intake and retained_intake["request"] != digest(enriched):
        # Reconstruct the original prompt and guards when resuming an older reservation.
        for resolve_citations in (True, False):
            history_guards = {}
            named = previous_intake_targets(engine, rid, intake, prior, history_guards,
                                            resolve_citations=resolve_citations, structured=False)
            enriched = {**context, "previous_method_targets": named}
            if digest(enriched) == retained_intake["request"]:
                break
    if not historical or store.get(rid, key) is not None:
        pending = failure.evidence.get("pending") or {}
        study = (not reviewing_intake and failure.origin_id == "gates" and failure.step == "upstream"
                 and pending.get("stage") == "prototype" and "prototype" in choices)
        result = None
        if not study or store.get(rid, key) is not None:
            result = await _method_diagnosis(engine, rid, ref, intake, reviewing_intake, permit_key,
                                             key, METHOD_PROTOCOL, context, guards)
        if study and pending.get("repair_review"):
            from . import prototype_simulation as simulation
            operation = "repair/diagnosis/" + digest([simulation.PROTOCOL, permit_key, comparison])
            bound = "repair/diagnosis/" + digest([simulation.TARGET_PROTOCOL, permit_key, comparison])
            retained = store.get(rid, operation)
            # Older controllers diagnosed from the intake workspace alone. Never replace a
            # successful unspent method, an unfinished call or an unresolved prerequisite.
            occupied = (result is not None and result.prerequisite == "in_scope" and result.action == "prototype"
                        and simulation.completed_trial(engine, rid, failure, result, context, guards))
            if result is None or occupied:
                inputs = simulation.evidence(engine, rid, pending, context, guards)
                if inputs:
                    request = {**context, **inputs,
                               "instruction": context["instruction"] + simulation.INSTRUCTIONS}
                    if occupied:
                        request["occupied_method"] = result.model_dump()
                    result = await _interaction_diagnosis(engine, rid, ref, intake, permit_key, operation, bound,
                                                          retained, request, guards)
            if (retained or store.get(rid, bound)) and not isinstance(result, InteractionAssessment):
                raise StateConflict("原型交互诊断失去了原有的审查和场景绑定。")
        # A completed legacy missing-evidence diagnosis keeps its original receipt.
        # The same repair attempt can use a new read-only request with verified study material.
        if study and (result is None or result.prerequisite == "missing_evidence"):
            from . import visual_study_recovery as study_recovery
            evidence = study_recovery.diagnosis_evidence(engine, rid, pending, prior, guards)
            if evidence:
                version = study_recovery.PROTOCOL
                operation = "repair/diagnosis/" + digest([version, permit_key, comparison])
                request = {**context, "visual_study_evidence": evidence}
                result = await _method_diagnosis(engine, rid, ref, intake, False, permit_key,
                                                 operation, version, request, guards)
        if result is None:
            result = await _method_diagnosis(engine, rid, ref, intake, reviewing_intake, permit_key,
                                             key, METHOD_PROTOCOL, context, guards)
        guards.update(history_guards)
        if separate is not None and result.action == "prototype" and result.prerequisite == "in_scope":
            from .prototype_trials import distinctions
            separate.update(distinctions(engine, rid, failure, result, observed, prior, guards))
        try:
            validate(result, validation, changed, separate=separate or ())
        except UnboundPreviousTarget:
            if not historical:
                raise
        else:
            if not retained_intake:
                return result
    # A new input catalogue gets its own frozen operation. Trial budgets keep their original identities.
    guards.update(history_guards)
    result = await _method_diagnosis(engine, rid, ref, intake, reviewing_intake, permit_key,
                                     intake_key, INTAKE_METHOD_PROTOCOL, enriched, guards)
    validate(result, validation, changed)
    guards.update(validation_guards)
    return result


async def _interaction_diagnosis(engine, rid, ref, intake, permit, operation, bound, retained, request, guards):
    from . import prototype_simulation as simulation

    async def assess(key, version, context):
        result = await _method_diagnosis(engine, rid, ref, intake, False, permit, key, version, context, guards,
                                        schema=InteractionAssessment)
        if result.prerequisite == "in_scope":
            simulation.validate(result, context["prototype_interactions"])
        return result

    target = simulation.shared_target(request)
    if not target and engine.store.get(rid, bound) is not None:
        raise StateConflict("原型交互诊断失去了已绑定的修订目标。")
    rejected = None
    if retained is not None or not target:
        original = await assess(operation, simulation.PROTOCOL, request)
        if target and original.action == "prototype" and original.prerequisite == "in_scope":
            # Only an exact source location from the sole previous observation can explain this old stop.
            (topic, prior), = request["previous"].items()
            fact, = prior["observations"]
            facts = {item["id"]: item for item in request["current"][topic]}
            try:
                validate(original, request)
            except UnboundPreviousTarget:
                if all(row.previous_id == fact["id"] and row.target == target and row.change_supported
                       and row.relationship != "insufficient_evidence"
                       and row.previous_target in {target, fact["location"]}
                       and _quotes_fact(row.current_fact, facts[row.current_id]) and _quotes_fact(row.previous_fact, fact)
                       for row in original.comparisons):
                    rejected = original
            except RecoveryPathExhausted:
                pass  # The normal validator below owns all other decisions, including occupied trials.
        if rejected is None:
            if engine.store.get(rid, bound) is not None:
                raise StateConflict("原型交互诊断无法复核先前的目标引用错误。")
            return original
    else:
        # A missing registration never frees an already used legacy operation.
        from .design_rejection import _claims
        store = engine.store
        with store.connect() as db:
            db.execute("BEGIN")
            if (_claims(store, db, rid, operation)
                    or any(store.checkpoint_get_db(db, rid, key) is not None
                           for key in ("invocation/" + operation, "provider-result/" + operation))
                    or db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='agent.started' "
                                  "AND json_extract(data,'$.operation')=? LIMIT 1", (rid, operation)).fetchone()):
                raise StateConflict("原型交互诊断失去了原派发记录。")
        guards[operation] = None
    result = await assess(bound, simulation.TARGET_PROTOCOL, simulation.target_request(request, target, rejected))
    if result.prerequisite == "in_scope" and rejected:
        old = {row.current_id: row for row in rejected.comparisons}
        for row in result.comparisons:
            prior = old.get(row.current_id)
            if (not prior or row.previous_strategy != prior.previous_strategy
                    or row.strategy != prior.strategy and row.next_method.strip() == prior.next_method.strip()):
                raise RecoveryPathExhausted({"comparison": result.comparison_hash},
                                            "原型交互诊断改变了历史策略或只改写了修法分类。")
    return result


async def _method_diagnosis(engine, rid, ref, intake, reviewing_intake, permit_key, key, version, context, guards,
                            *, schema=MethodAssessment):
    store = engine.store
    owner = {"version": version, "candidate": ref.model_dump(), "request": digest(context),
             "authority_sources": engine.authority.identity(rid), "permit": permit_key, "intake_review": digest(intake["review"]) if reviewing_intake else None,
             "guards": {k: digest(v) for k, v in guards.items()}}
    previous = store.get(rid, key)
    if previous is None:
        def reserve(db, _):
            get = store.checkpoint_get_db
            if (get(db, rid, key) not in (None, owner) or get(db, rid, "control/cancel")
                    or any(get(db, rid, field) != value for field, value in guards.items())):
                raise StateConflict("诊断材料在开始前已变化，请重新核对。")
            return {}
        store.checkpoints(rid, {key: owner}, publication=reserve, event=("repair.diagnosis", {}))
    elif previous != owner:
        raise StateConflict("重复修复的诊断依据发生变化，请核对原记录。")
    data = engine.authoring.candidates.record(ref)
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        result = await engine._invoke("recovery_diagnosis", context, schema, Path(ref.source), rid, key,
                                      fresh=True, interactive_retry=False, workspace_access=access)
    if engine.authority.identity(rid) != owner["authority_sources"] or store.get(rid, key) != owner:
        raise StateConflict("Repair diagnosis sources changed before use")
    guards[key] = owner
    guards["invocation/" + key] = store.get(rid, "invocation/" + key)
    return result


def ticket(store, db, get, rows, stage, context, schema, run, operation, access, data):
    if schema not in (RepairAssessment, MethodAssessment, InteractionAssessment):
        return None
    record = get(operation) or {}
    intake = get("candidate/clarify") or {}
    identity = source_identity(lambda k: store._submitted_answers(db, run) if k == "authority/submitted-answers" else get(k))
    rejected = record.get("intake_review")
    if rejected:
        original = get("authority/reviews/" + rejected) or {}
        if (intake.get("phase") != "review_rejected" or original.get("review") != intake.get("review")
                or not original or original["review"].get("approved") is not False
                or digest(original["review"]) != rejected or data.get("status") != "EXECUTION_AUTHORIZED"):
            raise StateConflict("Requirements diagnosis lost its exact rejected coverage review")
        rows["authority/reviews/" + rejected] = original
    elif data.get("status") not in {"COMMITTED", "INTEGRATED"} or not intake.get("integrated"):
        raise StateConflict("Repair diagnosis lost its accepted source")
    version = METHOD_PROTOCOL if schema is MethodAssessment else VERSION
    if schema is InteractionAssessment or "prototype_interactions" in context:
        from .prototype_simulation import PROTOCOL, TARGET_PROTOCOL, shared_target
        if (schema is not InteractionAssessment or rejected or not context.get("prototype_interactions")
                or not {"prototype/pending", "prototype_browser_report", "replanning/pending", "clarify"}
                <= record.get("guards", {}).keys()):
            raise StateConflict("原型交互诊断缺少封存的审查依据。")
        version = PROTOCOL
        if "prototype_method_target" in context:
            if not context["prototype_method_target"] or shared_target(context) != context["prototype_method_target"]:
                raise StateConflict("原型交互诊断的条款归属已变化。")
            version = TARGET_PROTOCOL
    elif rejected and schema is MethodAssessment and context.get("previous_method_targets"):
        version = INTAKE_METHOD_PROTOCOL
    elif not rejected and schema is MethodAssessment and context.get("visual_study_evidence"):
        from .visual_study_recovery import PROTOCOL
        version = PROTOCOL
    if (operation != "repair/diagnosis/" + digest([version, record.get("permit"),
            {"previous": context.get("previous"), "current": context.get("current")}]) or record.get("version") != version
            or (stage, access.purpose, access.mode) != ("recovery_diagnosis", "diagnosis", "read_only")
            or record.get("candidate") != access.candidate.model_dump() or record["candidate"] != intake.get("candidate")
            or record.get("authority_sources") != identity or record.get("request") != digest(context)
            or not record.get("guards")):
        raise StateConflict("Read-only repair diagnosis lost its exact observation or candidate")
    for k, expected in record["guards"].items():
        value = get(k)
        if digest(value) != expected:
            raise StateConflict("Repair evidence changed before diagnosis")
        rows[k] = value
    rows.update({operation: record, "candidate/clarify": intake})
    return operation, digest([operation, record]), identity


def record_attempts(observed, previous_attempts, assessment, permit_key, action, reason):
    updates = {}
    comparisons = {c.current_id: c for c in assessment.comparisons} if assessment else {}
    for topic, facts in observed.items():
        old = previous_attempts.get(topic, {}).get("observations", [])
        prior = {r["id"]: r for r in old}
        lineages = {r["lineage"]: r for r in old}
        for fact in facts:
            current_id = fact["id"]
            relation = comparisons.get(current_id)
            lineage = (prior[relation.previous_id]["lineage"]
                       if relation and relation.relationship == "shared_cause" else current_id)
            row = {**fact, "lineage": lineage}
            updates["repair/observations/" + digest([permit_key, current_id])] = row
            lineages[lineage] = row
        updates["repair/attempts/" + topic] = {"permit": permit_key, "action": action,
            "observations": list(lineages.values()), "method": assessment.model_dump() if assessment else reason}
        history = list(previous_attempts.get(topic, {}).get("methods_tried", []))
        for fact in facts:
            row = comparisons.get(fact["id"])
            if isinstance(row, MethodComparison):
                history.append({"strategy": row.strategy, "target": row.target, "method": row.next_method,
                                "expected": row.expected, "permit": permit_key})
        if history:
            updates["repair/attempts/" + topic]["methods_tried"] = history
    return updates


def intake_question_key(pending, review):
    return "clarify/repair-" + digest([pending["candidate"], review]) + "/0"


async def resume_intake_feedback(engine, rid, context):
    from . import intake_contract, intake_evidence, intake_repair

    pending = engine.store.get(rid, "candidate/clarify") or {}
    review = pending.get("review")
    if pending.get("phase") != "review_rejected" or not review:
        return
    if review == context.get("review_feedback"):
        from . import intake_revision
        prior = context.get("repair_assessment") or {}
        if prior.get("version") == intake_contract.VERSION and prior.get("review") == digest(review):
            saved = engine.store.get(rid, "clarify_context") or {}
            if saved.get("repair_assessment") != prior or saved.get("review_feedback") != review:
                raise StateConflict("需求修订交接与已保存的审查不一致。")
            proof = engine.authority.receipt(rid, review)
            if "progress" not in prior:
                intake_contract.feedback(engine, rid, pending, review, context, proof, previous_context=saved)
            else:
                progress = prior["progress"]
                legacy = "tracking" not in progress
                if (proof.get("owned_candidate") != pending.get("metadata")
                        or prior.get("attempt") != proof["basis"]["intake_contract"]["attempt"]
                        or intake_revision.evaluate(engine, rid, proof, {}, legacy=legacy)[0] != progress):
                    raise StateConflict("需求进度与历次独立审查不一致。")
                if legacy and progress["mode"] == "stalled":
                    question = intake_revision.previous_question(pending, progress)
                    records = engine.store.decision_questions(rid, [question["key"]])
                    if any(row["answer"] is not None for row in records):
                        # A committed answer belongs to the next submitted scope.
                        if (len(records) != 1 or records[0]["artifact_hash"] != question["artifact_hash"]
                                or not records[0]["answer"].strip()):
                            raise StateConflict("需求答复与已保存的停点不符。")
                        return
                    intake_contract.feedback(engine, rid, pending, review, context, proof,
                                             previous_context=saved, retire=question)
            intake_revision.check_stall(context)
        return
    questions = engine.store.decision_questions(rid, [intake_question_key(pending, review)])
    if (questions or pending.get("spec", {}).get("contracts", {}).get("intake_evidence") in
            (intake_evidence.VERSION, intake_contract.VERSION)
            or engine.store.get(rid, intake_repair.state_key(pending))):
        context["review_feedback"] = review
        await intake_feedback(engine, rid, pending, review, context, questions=questions)


async def intake_feedback(engine, rid, pending, review, context, *, questions=()):
    """The pre-acceptance clarification loop has an author parent instead of a stage permit."""
    from . import intake_evidence, intake_progress, intake_repair
    from .recovery import FailureRecord, RecoveryDecision

    store = engine.store
    receipt = store.get(rid, "authority/reviews/" + digest(review))
    if receipt and receipt.get("basis", {}).get("intake_contract"):
        from .intake_contract import feedback
        from .intake_revision import check_stall
        feedback(engine, rid, pending, review, context, engine.authority.receipt(rid, review))
        check_stall(context)
        return
    if pending.get("spec", {}).get("contracts", {}).get("acceptance_schedule") != VERSION:
        store.checkpoint(rid, "clarify_context", context)
        return
    failure = FailureRecord.create(kind="review", component="clarify", origin_id="clarify", step="coverage_review",
        obligations=[row["id"] for row in pending["metadata"]["requirements"]], evidence_refs=["candidate/clarify"],
        evidence={"review": review})
    suggested = RecoveryDecision(failure_id=failure.id, action="clarify", reason=review["summary"],
                                 budget_owner="gates", evidence_refs=failure.evidence_refs)
    observed = observations(engine, rid, failure, suggested)
    previous, guards = {}, {"candidate/clarify": pending}
    for topic in observed:
        key = "repair/intake/" + topic
        saved = store.get(rid, key)
        guards[key] = saved
        if saved and pending.get("parent") == saved.get("candidate"):
            previous[topic] = saved
    question_key = intake_question_key(pending, review)
    binding = digest([question_key, observed, previous])
    if questions and (len(questions) != 1 or questions[0]["artifact_hash"] != binding):
        raise StateConflict("Requirements repair question lost its original observations")
    method = None
    assessment = None
    trials = {}
    if questions and questions[0]["answer"] is not None:
        context["additional_evidence"] = questions[0]["answer"]
    elif pending["spec"]["contracts"].get("intake_evidence") == intake_evidence.VERSION:
        assessment, trials = await intake_repair.prepare(engine, rid, pending, guards)
    elif previous:
        if not engine.config.load().automation.enabled:
            raise RecoveryPathExhausted({"issues": list(previous)}, "需求修订后仍有同类问题，需要重新诊断。")
        try:
            citation_guards = {}
            changed = _changed_obligations(engine, rid, pending, citation_guards)
            method = await diagnose(engine, rid, failure, observed, previous, digest(pending["candidate"]),
                                    ["clarify"], guards, changed)
            guards.update(citation_guards)
            trials = intake_trial_updates(engine, rid, pending, method, observed, previous, guards, changed)
        except RecoveryPathExhausted as exc:
            guards.update(citation_guards)
            assessment, trials = await intake_repair.complete_legacy(
                engine, rid, pending, failure, observed, previous, guards, changed, exc)
            method = None
    progress = None
    if assessment and pending["spec"]["contracts"].get("intake_crosscheck") == intake_evidence.CROSSCHECK:
        progress = intake_progress.record(engine, rid, review)
        if progress:
            guards[intake_progress.PREFIX + digest(review)] = progress
            assessment["progress"] = {k:v for k,v in progress.items() if k not in ("open","seen")}
    context["repair_assessment"] = assessment or (method.model_dump() if method else {
        "observations": observed, "instruction": REPAIR_INSTRUCTIONS})
    updates = {"clarify_context": context, **trials}
    attempts = record_attempts(observed, previous, method, digest(pending["candidate"]), "clarify", suggested.reason)
    for topic in observed:
        row = attempts.pop("repair/attempts/" + topic)
        updates["repair/intake/" + topic] = {**row, "candidate": pending["candidate"]}

    def guard(db, values):
        if assessment:
            from .review_completion import require_sources
            require_sources(store, db, rid, pending["authority_sources"])
        if any(store.checkpoint_get_db(db, rid, k) != v for k, v in guards.items()):
            raise StateConflict("Requirements repair observation changed before handoff")
        if questions and questions[0]["answer"] is not None:
            if store._decision_questions(db, rid, [question_key]) != questions:
                raise StateConflict("Requirements repair answer changed before handoff")
        if method or assessment:
            # Retire only this recovered, unanswered pause in the same transaction as its handoff.
            current = store._decision_questions(db, rid, [question_key])
            if current != list(questions):
                raise StateConflict("Requirements repair question changed before handoff")
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=? AND artifact_hash=? "
                       "AND superseded=0 AND answer IS NULL",
                       (rid, question_key, binding))
        return {}
    store.checkpoints(rid, {**updates, **attempts}, publication=guard,
                      event=("clarify.coverage_rejected", {"new_method": bool(method or assessment)}))
    intake_progress.after_handoff(progress)
