"""Disambiguate a repeated prototype strategy with observed, reviewed input cases."""
from __future__ import annotations

import re
from typing import NamedTuple

from .errors import AA2Error
from .faults import StateConflict
from .prototype_review import validate_review
from .ui_comparison import document_text, observed_reference
from .util import digest

_STAGE = "criterion/stage:prototype"
_IMAGE = re.compile(r"(?<![A-Za-z0-9_:])image:([0-9]+):([0-9]+)(?![A-Za-z0-9_:])")


class _ReviewedCases(NamedTuple):
    review: dict
    basis: dict
    actions: list
    scenarios: list


def _trigger(value):
    # Preserve line breaks in form data. Route names, selectors, action numbers,
    # screenshot IDs and proposal prose are not identities of user inputs.
    return digest([" ".join(line.split()) for line in value.strip().splitlines()])


def _verified_cases(engine, phase, proof):
    document = phase["document"]
    actions = document["browser_actions"]
    report = engine.artifacts.json(phase["report"])
    basis = proof["basis"]
    identity = digest([phase["fingerprint"], digest(actions)])
    if (phase.get("phase") != "sealed" or phase.get("integrated")
            or phase["review"] != proof["review"] or proof["review"]["approved"] is not False
            or phase["authority_sources"] != proof["source_identity"]
            or basis["candidate_hash"] != identity or basis["observations_hash"] != digest(report["results"])
            or report["results"] != phase["visuals"] or report["error"] or report.get("failure_kind")
            or phase["browser_started"]["candidate"] != phase["candidate"]
            or phase["browser_started"]["seal"] != phase["candidate"]["seal"]
            or report["candidate"] != phase["candidate"] or report["source_hash"] != phase["fingerprint"]
            or report["actions_hash"] != digest(actions) or report["version"] != phase["browser_version"]
            or report["execution_binding"] != digest(phase["browser_started"])):
        raise StateConflict("原型修法比较失去了原候选、浏览器报告或独立审查的绑定。")
    validate_review(proof["review"], basis, proof["source"])
    requirements = [r["id"].split(":", 2)[2] for r in basis["criteria"] if r["id"].startswith("requirement:")]
    reference = observed_reference(document_text(engine, document), actions, report["results"], requirements, identity)
    if reference != phase["ui_reference"]:
        raise StateConflict("原型修法比较的场景、动作或截图已变化。")
    return _ReviewedCases(proof["review"], basis, actions, reference["scenarios"])


def _image_refs(text, catalog):
    """Resolve explicit ranges of whole views, never infer a pair from unrelated endpoints."""
    matches = list(_IMAGE.finditer(text))
    ids = {match[0] for match in matches}
    if not ids or not ids <= catalog.keys():
        return set()
    for first, last in zip(matches, matches[1:]):
        if text[first.end():last.start()].strip().lower() not in {"至", "到", "–", "—", "-", "to", "through"}:
            continue
        start, end = int(first[1]), int(last[1])
        if first[2] != "0" or last[2] != "0" or not start < end < len(catalog):
            return set()
        ids.update(f"image:{i}:0" for i in range(start + 1, end))
    return ids if ids <= catalog.keys() else set()


def _cited_inputs(engine, cases, comparison):
    target, quote = comparison["target"], comparison.get("current_fact")
    basis = cases.basis
    cid = target.removeprefix("criterion/")
    criterion = next((c for c in basis["criteria"] if c["id"] == cid), {})
    clause = criterion.get("clause", {})
    stage = target == _STAGE and criterion.get("origin") == "controller_stage"
    if not stage and (clause.get("owner") != "prototype" or clause.get("evidence") != "interaction"
                      or clause.get("due") != "prototype"):
        return {}
    review_id = digest(cases.review)
    finding = next((f for i, f in enumerate(cases.review["findings"])
                    if digest([review_id, i]) == comparison.get("current_id")), None)
    if (not finding or finding["criterion_id"] != cid or finding["owner"] != "prototype"
            or finding["kind"] != "defect" or not {"candidate", "browser"}.issubset(finding["evidence_refs"])
            or not quote or quote not in finding["observation"]):
        return {}
    # An excerpt must not select only the new half of a mixed observation.
    catalog = basis["visual_evidence"]
    refs = _image_refs(quote, catalog)
    if not refs or refs != _image_refs(finding["observation"], catalog):
        return {}
    images = [catalog[key] for key in refs]
    actions = cases.actions
    inputs = {}
    for case in cases.scenarios:
        if not case["fixture_actions"] or (not stage and clause["requirement_id"] not in case["requirements"]):
            continue
        # Require the review to cite both actual views of the same interaction.
        if not all({"route": case["route"], "viewport": view["viewport"],
                    "artifact": view["image_artifact"]} in images for view in case["views"]):
            continue
        for view in case["views"]:
            ref = view["image_artifact"]
            raw = engine.artifacts.bytes(ref)
            if len(raw) != ref["bytes"] or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                raise StateConflict("用于比较修法的原型截图不完整。")
        # Bind the last exercised edit to a subsequent, explicitly declared
        # visible fixture assertion. Appending an assertion cannot renew a trial.
        index = max((i for i, a in enumerate(actions) if a["route"] == case["route"]
                     and a["action"] == "fill" and a["value"].strip()), default=-1)
        if 0 <= index < max(case["fixture_actions"]):
            inputs[case["route"]] = _trigger(actions[index]["value"])
    return inputs


def _other_scenario(engine, row, method, old, current, cited_inputs, reused):
    """An old fixture can be newly implicated in a different, independently reviewed defect."""
    if row.relationship != "distinct_cause" or row.target == _STAGE:
        return False
    reviewed = set()
    for previous in method["comparisons"]:
        if previous["target"] != row.target or previous["strategy"] != row.strategy:
            continue
        cited = _cited_inputs(engine, old, previous)
        if not cited:
            return False
        # A partial citation cannot prove a new case, but must still protect
        # every edit on that old route against being classified as unused.
        catalog = old.basis["visual_evidence"]
        reviewed.update(catalog[k]["route"] for k in _image_refs(previous["current_fact"], catalog))
    used = {_trigger(a["value"]) for a in old.actions if a["action"] == "fill" and a["route"] in reviewed}
    if not used or not reused.isdisjoint(used):
        return False

    # Prove that the same control case was already observed outside the old
    # finding. Changing an assertion or moving an input to another flow is insufficient.
    def sequence(case):
        return (tuple(sorted(case["requirements"])), tuple((a["action"], a["value"]) for a in case["actions"]))

    controls = {sequence(c) for c in old.scenarios if c["route"] not in reviewed and c["fixture_actions"]}
    return all(sequence(c) in controls for c in current.scenarios if cited_inputs.get(c["route"]) in reused)


def distinctions(engine, rid, failure, result, observed, prior, guards):
    try:
        return _distinctions(engine, rid, failure, result, observed, prior, guards)
    except StateConflict:
        raise
    except (AA2Error, KeyError, AttributeError, OSError, TypeError, ValueError) as exc:
        raise StateConflict("用于区分原型修法的审查、场景或浏览器证据缺失或已变化。") from exc


def _distinctions(engine, rid, failure, result, observed, prior, guards):
    """Refine only occupied, completed, source-bound interaction trials."""
    from .repair_history import trial_key

    pending = failure.evidence.get("pending") or {}
    if (result.action != "prototype" or failure.origin_id != "gates" or pending.get("stage") != "prototype"
            or not pending.get("controller_owned") or not pending.get("repair_review")):
        return {}

    def get(key):
        if key not in guards:
            guards[key] = engine.store.get(rid, key)
        return guards[key]

    topics = {fact["id"]: topic for topic in prior for fact in observed[topic]}
    current, historical, separate = None, {}, {}
    for row in result.comparisons:
        topic = topics.get(row.current_id)
        if not topic or not (row.target.startswith("criterion/clause:") or row.target == _STAGE):
            continue
        coarse = trial_key(topic, result.action, row)
        owner = get(coarse)
        if not owner:
            continue
        permit = get(owner) or {}
        trial = permit.get("method_trial") or {}
        method = get("repair/method/" + owner)
        previous = permit.get("authority_failure", {}).get("evidence", {}).get("pending", {})
        if (trial.get("version") != 2 or permit.get("phase") != "completed"
                or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
                or coarse not in trial.get("keys", []) or not method or trial.get("method") != digest(method)
                or not previous.get("repair_review") or not any(
                    item["permit"] == owner and item["target"] == row.target and item["strategy"] == row.strategy
                    and any(m["target"] == row.target and m["strategy"] == row.strategy
                            and m["next_method"] == item["method"] for m in method["comparisons"])
                    for item in prior[topic].get("methods_tried", []))):
            continue
        if current is None:
            phase = get("prototype/pending") or {}
            if not phase.get("ui_reference"):
                return {}
            if (digest(phase.get("review")) != pending["repair_review"]
                    or phase["authority_sources"] != engine.authority.identity(rid)
                    or phase["report"] != get("prototype_browser_report")):
                raise StateConflict("原型修法比较时当前审查、需求或浏览器记录已变化。")
            proof = get("authority/prototype-reviews/" + pending["repair_review"])
            cases = _verified_cases(engine, phase, proof)
            current = {r.current_id: _cited_inputs(engine, cases, r.model_dump())
                       for r in result.comparisons if r.current_id in topics}
            # Stage summaries must share the very same double-viewed case with
            # an interaction clause. They cannot unlock a trial independently.
            linked = {route for r in result.comparisons if r.target.startswith("criterion/clause:")
                      for route in current.get(r.current_id, {})}
        if owner not in historical:
            history = get("recovery/gate-history/" + str(previous["generation"])) or {}
            reset = history.get("pending", {})
            old = history.get("checkpoints", {}).get("prototype/pending", {})
            if (not old.get("ui_reference") or history.get("version") != 1 or reset.get("stage") != "prototype"
                    or reset.get("generation") != previous["generation"] or previous["generation"] >= pending["generation"]
                    or reset.get("permit") != owner or not reset.get("granted")
                    or reset.get("repair_review") != previous["repair_review"]
                    or digest(old.get("review")) != previous["repair_review"]
                    or old.get("authority_sources") != phase["authority_sources"]):
                return {}
            old_cases = _verified_cases(engine, old, get("authority/prototype-reviews/" + previous["repair_review"]))
            historical[owner] = old_cases, {_trigger(a["value"]) for a in old_cases.actions if a["action"] == "fill"}
        old_cases, all_inputs = historical[owner]
        cited = current[row.current_id]
        inputs = {value for route, value in cited.items() if row.target != _STAGE or route in linked}
        reused = inputs & all_inputs
        if inputs and (not reused or _other_scenario(engine, row, method, old_cases, cases, cited, reused)):
            separate[row.current_id] = {"repair/trial/" + digest(["prototype-input-v1", coarse, value])
                                        for value in inputs}
    return separate
