"""Per-obligation trials and bounded read-only clarification evidence completion."""
from collections import Counter
from typing import Literal

from . import completion_dispatch, review_completion
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .errors import RecoveryPathExhausted
from .faults import HumanIntervention, HumanRequirement, StateConflict
from .intake_evidence import VERSION, Obligation, check_links, extend_basis, previous_receipt
from .models import Record
from .review_completion import ReviewCompletionStopped
from .util import digest

LEDGER = "repair/clarification-obligations"
PREFIX = "repair/clarification-completion/"


class Correction(Record):
    slot: str
    classification: Literal["new_obligation", "earlier_omission", "regression", "repeated_failure"]
    obligations: list[Obligation]
    strategy: Literal["correct_interpretation", "change_verification", "change_source", "change_rule"]
    verification_path: Literal["source_comparison", "paired_cases", "event_trace", "interaction", "execution"]
    cause: str
    next_method: str
    difference: str


class Supplement(Record):
    prerequisite: Literal["in_scope", "user_choice", "more_permission", "missing_evidence", "external_state_unknown"]
    user_question: str
    corrections: list[Correction]


def state_key(pending):
    return PREFIX + digest([VERSION, pending["candidate"], pending["review"]])


def _identity(policy, link):
    # Source positions and row names are presentation. Changing either cannot renew a trial.
    target = policy["targets"][link.target]
    anchors = []
    for slot in (link.trigger, link.expected):
        unit = policy["units"][slot]
        anchors.append((unit["source"], unit["text"]))
    return digest([VERSION, target["requirement_id"], target["acceptance_index"], anchors])


def _method(text):
    return " ".join(text.split()).casefold()


def _trial(policy, link, strategy, path, method):
    target = policy["targets"][link.target]
    identity = _identity(policy, link)
    return {"obligation": identity, "trial": digest([identity, "clarify", strategy, path]),
            "trigger": policy["units"][link.trigger], "expected": policy["units"][link.expected],
            "target": {k: v for k, v in target.items() if k not in {"previous_reason", "state"}},
            "strategy": strategy, "path": path, "method": method,
            "gap": link.gap, "counterexample": link.counterexample, "verification": link.verification}


def _check_correction(correction, issue, basis, history):
    from .review_authority import IntakeFindingAuthority

    if not all(value.strip() for value in (correction.cause, correction.next_method, correction.difference)):
        return "缺少失败原因、新修法或预期差异"
    # Revalidate all targets together, including independently verified siblings.
    proof = IntakeFindingAuthority.model_validate({
        **issue["proof"], "obligations": [*issue.get("retained", []), *correction.obligations]})

    def reject(code):
        raise ValueError(code)

    try:
        check_links(basis, proof, reject)
    except ValueError as exc:
        return str(exc)
    policy = basis["intake_evidence"]
    if issue["fixed"]:
        expected = Counter((x["target"], x["trigger"], x["expected"]) for x in issue["fixed"])
        if Counter((x.target, x.trigger, x.expected) for x in correction.obligations) != expected:
            return "补证没有保留原审查的全部验收义务"
    if issue.get("required") and not set(issue["required"]) <= {link.target for link in correction.obligations}:
        return "补证遗漏了已核实的验收目标"
    trials = [_trial(policy, link, correction.strategy, correction.verification_path, correction.next_method)
              for link in correction.obligations]
    for trial in trials:
        previous = history.get(trial["obligation"], [])
        for old in issue.get("legacy", []):
            if (_method(old["method"]) == _method(correction.next_method)
                    or old["strategy"] == correction.strategy and old["path"] == correction.verification_path):
                return "旧版已尝试该修法，缺少可区分的新方法"
        if any(old["trial"] == trial["trial"] or _method(old["method"]) == _method(trial["method"])
               for old in previous):
            return "该义务已尝试相同方法，请提供有证据的不同验证路径"
        if previous and correction.classification == "new_obligation":
            return "历史已记录该义务，须核对失败条件及方法变化"
    return trials


def _legacy_trials(store, rid, policy, guards):
    """Carry existing reservation owners across the protocol boundary, including non-adjacent attempts."""
    from typing import get_args

    from .repair_history import METHOD_PROTOCOL, Strategy

    with store.connect() as db:
        keys = set(store.checkpoint_keys_db(db, rid, prefix="repair/trial/"))
    result = {}
    for slot, target in policy["targets"].items():
        if not target.get("key"):
            continue
        row = (target["requirement_id"], target["key"])
        for strategy in get_args(Strategy):
            key = "repair/trial/" + digest([METHOD_PROTOCOL, "acceptance_schedule", "clarify", strategy, row])
            if key not in keys:
                continue
            owner = guards[key] = store.get(rid, key)
            if owner:
                methods = {entry["method"] for name, record in guards.items()
                           if name.startswith("repair/intake/") and record
                           for entry in record.get("methods_tried", [])
                           if entry["permit"] == owner and entry["strategy"] == strategy}
                for method in sorted(methods or {""}):
                    result.setdefault(slot, []).append({"strategy": strategy, "path": target["evidence"],
                                                         "method": method})
    return result


async def complete_legacy(engine, rid, pending, failure, observed, prior, guards, changed, error):
    """Keep valid comparisons from a sealed v2/v3 diagnosis; request only unresolved bindings."""
    from . import repair_history as history

    comparison = {"current": observed, "previous": prior}
    for version in (history.INTAKE_METHOD_PROTOCOL, history.METHOD_PROTOCOL):
        operation = "repair/diagnosis/" + digest([version, digest(pending["candidate"]), comparison])
        saved = guards.get("invocation/" + operation)
        if saved:
            break
    else:
        raise ReviewCompletionStopped("旧诊断缺少可核验的调用回执，已保留原记录。" + str(error))
    if (saved.get("candidate_seal") != pending["candidate"]["seal"] or not saved.get("artifact")
            or engine.artifacts.json(saved["artifact"]) != saved.get("result")):
        raise StateConflict("需求诊断原始结果与封存候选不符。")
    result = history.MethodAssessment.model_validate(saved["result"])
    reviewed = history._intake_review_rows(engine, rid, pending, guards)
    targets = history.method_targets(engine, rid, observed, prior, failure, guards)
    previous_targets = history.previous_intake_targets(engine, rid, pending, prior, guards)
    updates, retained, missing = {}, [], {}
    topics = {fact["id"]: (topic, fact) for topic in prior for fact in observed[topic]}
    for row in result.comparisons:
        topic, fact = topics[row.current_id]
        rows = reviewed[row.current_id][1]
        single = result.model_copy(update={"comparisons": [row]})
        request = {"previous": {topic: prior[topic]}, "current": {topic: [fact]},
                   "comparison_hash": digest(comparison), "allowed_actions": ["clarify"],
                   "method_targets": targets, "previous_method_targets": previous_targets,
                   "current_schedule_keys": {row.current_id: {name for _, name in rows}}}
        try:
            history.validate(single, request, changed)
            updates.update(history.intake_trial_updates(engine, rid, pending, single, observed, prior, guards, changed))
        except RecoveryPathExhausted as exc:
            missing[row.current_id] = {"reason": str(exc), "comparison": row.model_dump(),
                                       "attempts": prior[topic].get("methods_tried", []), "rows": sorted(rows)}
        else:
            retained.append(row.model_dump())
    if not missing:
        raise ReviewCompletionStopped("无法将原诊断的阻塞原因定位到单项，已保存原诊断。")
    assessment, trials = await prepare(engine, rid, pending, guards, unresolved=missing)
    assessment["retained_comparisons"] = retained
    return assessment, {**updates, **trials}


async def _complete(engine, rid, pending, basis, gaps, guards, history):
    store = engine.store
    key = state_key(pending)
    ref = CandidateRef.model_validate(pending["candidate"])
    access = WorkspaceAccess(mode="read_only", purpose="diagnosis", candidate=ref, input_seal=ref.seal)
    candidates = engine.authoring.candidates
    data = candidates.record(ref)
    authority = engine.authority.identity(rid)
    if authority != pending["authority_sources"]:
        raise StateConflict("需求补证期间提交的答复或需求已变化。")
    selected = engine.config.resolve_ordinary("recovery_diagnosis")
    frozen = {name: digest(value) for name, value in guards.items()}
    binding = {"version": VERSION, "input": digest([ref.model_dump(), basis, gaps, frozen]),
               "selection": selected["fingerprint"]}
    session = review_completion.Session(engine, rid, key, access, binding, frozen, authority, "clarify", len(gaps))
    state = store.get(rid, key)
    if state is None:
        state = {**binding, "items": {}, "round": 1, "no_progress": 0, "observations": {}, "errors": {}}
        session.save(None, state)

    async def step(before):
        remaining = {slot: issue for slot, issue in gaps.items() if slot not in before["items"]}
        context = {"intake_supplement": VERSION, "pending": remaining, "feedback": before["errors"],
                   "intake_evidence": basis["intake_evidence"], "allowed_actions": ["clarify"],
                   "instruction": "Only complete pending evidence. Select every affected target and submitted "
                   "condition/outcome. Preserve fixed links. Explain the actual difference from earlier attempts. "
                   "Do not treat missing internal evidence as a product question."}
        child = completion_dispatch.Round(engine, rid, "recovery_diagnosis", key + "/round/" + str(before["round"]),
                                          access, context, Supplement, key, before, frozen, authority)
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            part, observations = await completion_dispatch.run_round(child)
        items, errors = dict(before["items"]), {}
        updated = {**before, "items": items, "errors": errors, "round": before["round"] + 1,
                   "observations": {**before["observations"], **observations}}
        if part and part.prerequisite in {"user_choice", "more_permission", "external_state_unknown"}:
            if part.user_question.strip():
                return {**updated, "result": {"prerequisite": part.prerequisite, "question": part.user_question}}
        replies = part.corrections if part and part.prerequisite == "in_scope" else []
        for slot, issue in remaining.items():
            matches = [reply for reply in replies if reply.slot == slot]
            if len(matches) != 1:
                errors[slot] = "缺少唯一的补证答复"
                continue
            checked = _check_correction(matches[0], issue, basis, history)
            if isinstance(checked, str):
                errors[slot] = checked
            else:
                items[slot] = {"trials": checked, "diagnosis": matches[0].model_dump()}
        updated.update(review_completion.advance_progress(before, items))
        if not errors:
            updated["result"] = {"complete": True}
        elif review_completion.stalled(updated):
            updated["stopped"] = "需求修订补证连续两轮没有进展，已保存停点。" + "、".join(sorted(set(errors.values())))
        return updated

    def publish(result):
        guards[key] = result
        for name, expected in result["observations"].items():
            value = store.get(rid, name)
            if digest(value) != expected:
                raise StateConflict("需求补证回执发生变化。")
            guards[name] = value
        if result["result"].get("prerequisite"):
            from .repair_history import PREREQUISITE_REASONS
            raise HumanIntervention(HumanRequirement(kind="external_input",
                reason=PREREQUISITE_REASONS[result["result"]["prerequisite"]],
                action=result["result"]["question"], resume_condition="所需条件有可核对的依据。",
                evidence_refs=[binding["input"]]), reason_code="repair_prerequisite")
        return result["items"]

    return await session.run_to_completion(state, step, publish)


async def prepare(engine, rid, pending, guards, *, unresolved=None):
    """Return only proposed updates. Publish with the author's handoff and question retirement."""
    review = pending["review"]
    proof = engine.authority.receipt(rid, review)
    if (proof["owned_candidate"] != pending["metadata"] or proof["basis"]["scope"] != "coverage_review"
            or pending.get("phase") != "review_rejected" or review["approved"]
            or engine.authority.identity(rid) != pending["authority_sources"]):
        raise StateConflict("需求修订失去了本轮独立覆盖审查依据。")
    guards["authority/reviews/" + proof["review_hash"]] = proof
    basis = proof["basis"]
    parent = previous_receipt(engine.authority, rid, pending, guards)
    if "intake_evidence" not in basis:
        if unresolved is None:
            raise StateConflict("本轮审查缺少已登记的验收义务目录。")
        basis = extend_basis(basis, pending["metadata"], parent)
    elif basis["intake_evidence"]["parent_review"] != (parent and parent["review_hash"]):
        raise StateConflict("本轮审查引用的上版复审记录已发生变化。")
    policy = basis["intake_evidence"]
    history = guards[LEDGER] = engine.store.get(rid, LEDGER)
    history = history or {}
    legacy = _legacy_trials(engine.store, rid, policy, guards)
    items, gaps = {}, {}
    for finding in review["authority"]["findings"]:
        index = finding["finding_index"]
        if finding["kind"] == "advisory":
            continue
        identity = digest([proof["review_hash"], index])
        if unresolved is not None and identity not in unresolved:
            continue
        slot = "f" + str(index + 1)
        detail = review["findings"][index]
        links = finding.get("obligations", [])
        trials, previous, fixed, retained = [], [], [], []
        for raw in links:
            link = Obligation.model_validate(raw)
            target = policy["targets"][link.target]
            strategy = "correct_interpretation" if target.get("missing") else "change_verification"
            path = target.get("evidence", "source_comparison")
            trial = _trial(policy, link, strategy, path, detail["resolution"])
            attempts = history.get(trial["obligation"], [])
            if attempts or link.target in legacy:
                fixed.append(raw)
                previous.extend(attempts)
            else:
                retained.append(raw)
                trials.append(trial)
        missing = unresolved[identity] if unresolved else {}
        required = [key for key, row in policy["targets"].items()
                    if (row["requirement_id"], row.get("key")) in missing.get("rows", [])]
        earlier = [attempt for name in sorted({x["target"] for x in fixed}.union(required))
                   for attempt in legacy.get(name, [])]
        if fixed or not links:
            gaps[slot] = {"proof": finding, "finding": detail, "fixed": fixed, "retained": retained,
                          "previous": previous,
                          "missing": missing, "legacy": earlier, "required": required}
        if trials:
            items[slot] = {"trials": trials}
    if gaps:
        if not engine.config.load().automation.enabled:
            raise ReviewCompletionStopped("自动补证已关闭，需求修订依据已保留。")
        completed = await _complete(engine, rid, pending, basis, gaps, guards, history)
        for slot, correction in completed.items():
            kept = items.get(slot, {}).get("trials", [])
            items[slot] = {**correction, "trials": kept + correction["trials"]}
    if not items or unresolved is not None and len(items) != len(unresolved):
        raise ReviewCompletionStopped("本轮没有可核对的需求修订依据，已保存停点。")
    updated = dict(history)
    for item in items.values():
        for trial in item["trials"]:
            identity = trial["obligation"]
            prior = updated.get(identity, [])
            if not any(old["trial"] == trial["trial"] for old in prior):
                updated[identity] = [*prior, {**trial, "review": proof["review_hash"]}]
    return {"version": VERSION, "action": "clarify", "items": items}, {LEDGER: updated}
