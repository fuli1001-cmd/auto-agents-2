"""Disambiguate a repeated prototype strategy with observed, reviewed input cases."""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urlsplit

from .browser_checks import device_for, scope
from .candidate_workspace import SourceSeal
from .errors import AA2Error
from .faults import StateConflict
from .prototype_review import validate_review
from .ui_comparison import document_text, observed_reference
from .util import digest

_STAGE = "criterion/stage:prototype"
_IMAGE = re.compile(r"(?<![A-Za-z0-9_:])image:([0-9]+):([0-9]+)(?![A-Za-z0-9_:])")
_SPAN = r"[1-9][0-9]*(?:[-–—][1-9][0-9]*)?"
_LOCATION = re.compile(rf"(design/prototypes/[^:\s]+\.html?):({_SPAN}(?:[、,，]{_SPAN})*)(?![0-9–—-]|[、,，][0-9])")


class _ReviewedCases(NamedTuple):
    candidate: dict
    findings: dict
    coverage: dict
    basis: dict
    actions: list
    scenarios: list


class _ControlPath(NamedTuple):
    commands: tuple
    states: list


class _ReviewedControl(NamedTuple):
    case: dict
    path: _ControlPath
    cited: set


def _trigger(value):
    # Preserve line breaks in form data. Route names, selectors, action numbers,
    # screenshot IDs and proposal prose are not identities of user inputs.
    return digest([" ".join(line.split()) for line in value.strip().splitlines()])


def verified_cases(engine, phase, proof):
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
    review = proof["review"]
    review_id = digest(review)
    findings = {digest([review_id, i]): row for i, row in enumerate(review["findings"])}
    coverage = {row["criterion_id"]: row for row in review["coverage"]}
    return _ReviewedCases(phase["candidate"], findings, coverage, basis, actions, reference["scenarios"])


def _image_refs(text, catalog):
    """Resolve explicit ranges of whole views, never infer a pair from unrelated endpoints."""
    matches = list(_IMAGE.finditer(text))
    ids = {match[0] for match in matches}
    if not ids or text.count("image:") != len(matches) or not ids <= catalog.keys():
        return set()
    for first, last in zip(matches, matches[1:]):
        if text[first.end():last.start()].strip().lower() not in {"至", "到", "–", "—", "-", "to", "through"}:
            continue
        start, end = int(first[1]), int(last[1])
        if first[2] != "0" or last[2] != "0" or not start < end < len(catalog):
            return set()
        ids.update(f"image:{i}:0" for i in range(start + 1, end))
    return ids if ids <= catalog.keys() else set()


def finding_refs(finding, catalog):
    """Keep direct citations separate from the reviewer's proposed resolution."""
    refs = set()
    for field in ("observation", "evidence"):
        text = finding[field]
        if "image:" in text:
            part = _image_refs(text, catalog)
            if not part:
                return None
            refs.update(part)
    return refs


def cited_source(engine, cases, location, get, *, outside=None):
    """Resolve a review location against the sealed page, including material admission."""
    match = _LOCATION.match(location)
    if not match:
        return None
    path, spans = match.groups()
    candidate = cases.candidate
    owned = get("workspace-candidate/" + candidate["id"])
    if not owned or owned.get("ref") != candidate or owned.get("author_seal") != candidate["seal"]:
        raise StateConflict("原型审查引用的页面失去了封存候选绑定。")
    seal = SourceSeal.model_validate(engine.artifacts.json(candidate["seal"]))
    if (seal.origin != "author" or seal.candidate != candidate["id"] or seal.source != candidate["source"]
            or seal.cleanup != owned.get("cleanup")):
        raise StateConflict("原型审查引用的源码与候选不一致。")
    entry = seal.entries.get(path)
    if not entry or entry.get("kind") != "file":
        return None
    # Use only controller-admitted sealed bytes, never open a reviewer-supplied path.
    text = engine.authority.document_text({"path": path, "seal": candidate["seal"], "object": entry["object"]})
    lines = text.splitlines()
    cited = set()
    for span in re.split("[、,，]", spans):
        bounds = re.split("[-–—]", span)
        start, end = int(bounds[0]), int(bounds[-1])
        if not 1 <= start <= end <= len(lines):
            return None
        cited.update(range(start - 1, end))
    if outside is not None:
        # A later diagnosis can only distinguish code that already existed outside
        # this finding. Moving a line, renaming a route or adding new code cannot do so.
        if not outside.strip() or text.count(outside) != 1:
            return None
        start = text[:text.index(outside)].count("\n")
        if cited.intersection(range(start, start + outside.count("\n") + 1)):
            return None
    return path, "\n".join(lines[i] for i in sorted(cited))


def _source_routes(engine, cases, finding, comparison, eligible, get):
    """Match an observed, distinguishing UI message in the exact cited page lines."""
    location = _LOCATION.match(finding["location"])
    if not location or not any(m.groups() == location.groups()
                               for m in _LOCATION.finditer(comparison.get("location", ""))):
        return set()
    source = cited_source(engine, cases, finding["location"], get)
    if not source:
        return set()
    path, excerpt = source
    messages = {}
    for case, edit in eligible:
        if "design/prototypes" + urlsplit(case["route"]).path != path:
            continue
        for i in case["fixture_actions"]:
            value = cases.actions[i]["value"]
            if (i > edit and value.strip() and "\n" not in value
                    and any(q + value + q in excerpt for q in ('"', "'", "`"))):
                messages.setdefault(value, set()).add(case["route"])
    return {route for routes in messages.values() if len(routes) == 1 for route in routes}


def _cited_inputs(engine, cases, comparison, *, get=None, linked=None):
    if comparison.get("strategy") == "isolate_simulation":
        return {}
    target, quote = comparison["target"], comparison.get("current_fact")
    basis = cases.basis
    cid = target.removeprefix("criterion/")
    criterion = next((c for c in basis["criteria"] if c["id"] == cid), {})
    clause = criterion.get("clause", {})
    stage = target == _STAGE and criterion.get("origin") == "controller_stage"
    if not stage and (clause.get("owner") != "prototype" or clause.get("evidence") != "interaction"
                      or clause.get("due") != "prototype"):
        return {}
    finding = cases.findings.get(comparison.get("current_id"))
    if (not finding or finding["criterion_id"] != cid or finding["owner"] != "prototype"
            or finding["kind"] != "defect" or not {"candidate", "browser"}.issubset(finding["evidence_refs"])
            or not quote or quote not in finding["observation"]):
        return {}
    # An excerpt must not select only the new half of a mixed observation.
    catalog = basis["visual_evidence"]
    if _image_refs(quote, catalog) != _image_refs(finding["observation"], catalog):
        return {}
    refs = finding_refs(finding, catalog)
    if refs is None:
        return {}
    by_source = not refs
    if by_source:
        # Coverage is scoped to a criterion, not to an individual finding.
        # Require an additional source-to-assertion match before using it.
        if get is None or quote != finding["observation"]:
            return {}
        if not stage:
            coverage = cases.coverage[cid]
            if coverage["status"] != "violated" or "browser" not in coverage["evidence_refs"]:
                return {}
            refs = _image_refs(coverage["rationale"], catalog)
            if not refs:
                return {}
    images = [catalog[key] for key in refs]
    actions = cases.actions
    eligible = []
    for case in cases.scenarios:
        if not case["fixture_actions"] or (not stage and clause["requirement_id"] not in case["requirements"]):
            continue
        # A stage summary can only share a case already proven for an interaction clause.
        if stage and case["route"] not in (linked or ()):
            continue
        if images and not all({"route": case["route"], "viewport": view["viewport"],
                               "artifact": view["image_artifact"]} in images for view in case["views"]):
            continue
        # Bind the last edit to a subsequent declared visible fixture assertion.
        index = max((i for i, a in enumerate(actions) if a["route"] == case["route"]
                     and a["action"] == "fill" and a["value"].strip()), default=-1)
        if 0 <= index < max(case["fixture_actions"]):
            eligible.append((case, index))
    routes = _source_routes(engine, cases, finding, comparison, eligible, get) if by_source and eligible else None
    inputs = {}
    for case, index in eligible:
        if routes is not None and case["route"] not in routes:
            continue
        _verify_images(engine, case)
        # Appending an assertion cannot renew a trial.
        inputs[case["route"]] = _trigger(actions[index]["value"])
    return inputs


def _verify_images(engine, case):
    for view in case["views"]:
        ref = view["image_artifact"]
        raw = engine.artifacts.bytes(ref)
        if len(raw) != ref["bytes"] or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise StateConflict("用于比较修法的原型截图不完整。")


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
        finding = old.findings[previous["current_id"]]
        reviewed.update(catalog[k]["route"] for k in finding_refs(finding, catalog))
    used = {_trigger(a["value"]) for a in old.actions if a["action"] == "fill" and a["route"] in reviewed}
    if not used or not reused.isdisjoint(used):
        return False

    # Prove that the same control case was already observed outside the old
    # finding. Changing an assertion or moving an input to another flow is insufficient.
    def sequence(case):
        return (tuple(sorted(case["requirements"])), tuple((a["action"], a["value"]) for a in case["actions"]))

    controls = {sequence(c) for c in old.scenarios if c["route"] not in reviewed and c["fixture_actions"]}
    return all(sequence(c) in controls for c in current.scenarios if cited_inputs.get(c["route"]) in reused)


def _control_path(cases, case):
    """Per-device user actions and witnessed fixture text bracketing the last activation."""
    if any(a["action"] == "fill" for a in case["actions"]):
        return None
    fixture = set(case["fixture_actions"])
    steps = [(i, a) for i, a in enumerate(cases.actions) if a["route"] == case["route"]]
    commands, states = [], []
    for view in case["views"]:
        device = device_for(view["viewport"])
        events, before, after = [], set(), set()
        for index, action in steps:
            if scope(action) not in ("both", device):
                continue
            verb = action["action"]
            if verb in ("click", "tap", "press", "check", "mouse_down"):
                events.append(("activate" if verb in ("click", "tap") else verb,
                               action["value"] if verb == "press" else ""))
                before, after = after, set()
            elif index in fixture and action["value"].strip():
                after.add(_trigger(action["value"]))
        if not events or not after:
            return None
        commands.append(tuple(events))
        states.append((before, after))
    return _ControlPath(tuple(commands), states)


def _reviewed_control(engine, cases, comparison, get, *, outside=None):
    """Bind the selected non-form control and account for every other directly cited view."""
    boundary = comparison.get("boundary") or {}
    cid = comparison["target"].removeprefix("criterion/")
    finding = cases.findings.get(comparison["current_id"])
    quote = comparison.get("current_fact")
    criterion = next((c for c in cases.basis["criteria"] if c["id"] == cid), {})
    clause = criterion.get("clause", {})
    if (boundary.get("kind") != "required_interaction" or not finding
            or clause.get("owner") != "prototype" or clause.get("due") != "prototype"
            or clause.get("evidence") != "interaction" or finding["criterion_id"] != cid
            or finding["owner"] != "prototype" or finding["kind"] != "defect"
            or not {"browser", "candidate"} <= set(finding["evidence_refs"])
            or not quote or quote not in finding["observation"]
            or not boundary["prototype_quote"].strip() or boundary["prototype_quote"] not in criterion["statement"]):
        return None
    catalog = cases.basis["visual_evidence"]
    refs = finding_refs(finding, catalog)
    if not refs:
        return None
    images = [catalog[key] for key in _image_refs(quote, catalog)]
    cited = {catalog[key]["route"] for key in refs}
    paths, selected = {}, None
    for case in cases.scenarios:
        route = case["route"]
        if route not in cited:
            continue
        path = _control_path(cases, case)
        if not path:
            return None
        _verify_images(engine, case)
        paths[route] = path
        if case["id"] == boundary["scenario"]:
            # Only a pair in the exact quote can support the selected control.
            # Even one cited view elsewhere protects its full path against reuse.
            if not all(any(img["route"] == route and img["viewport"] == view["viewport"]
                           and img["artifact"] == view["image_artifact"] for img in images)
                       for view in case["views"]):
                return None
            selected = case
    if not selected or paths.keys() != cited or clause["requirement_id"] not in selected["requirements"]:
        return None
    source = cited_source(engine, cases, finding["location"], get, outside=outside)
    if (not source or "design/prototypes" + urlsplit(selected["route"]).path != source[0]
            or not boundary["source_quote"].strip() or boundary["source_quote"] not in source[1]):
        return None
    return _ReviewedControl(selected, paths[selected["route"]], {seq for p in paths.values() for seq in p.commands})


def _other_control(engine, row, owner, method, prior, old, current, get):
    """A different issue can have consumed the same clause/strategy before the last repair."""
    if (row.target == _STAGE or row.strategy == "isolate_simulation" or not getattr(row, "boundary", None)
            or not prior.get("permit") or prior["permit"] == owner
            or row.previous_strategy == row.strategy or row.previous_target != row.target):
        return None
    # Compare against the actual owner of the occupied strategy. The diagnosis
    # may instead be comparing to a more recent repair on a different lineage.
    latest = prior.get("method")
    permit = get(prior["permit"]) or {}
    if (not isinstance(latest, dict) or permit.get("phase") != "completed"
            or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
            or (permit.get("method_trial") or {}).get("version") != 2
            or (permit.get("method_trial") or {}).get("method") != digest(latest)
            or get("repair/method/" + prior["permit"]) != latest or not any(
                m["current_id"] == row.previous_id and m["strategy"] == row.previous_strategy
                and m["target"] == row.target for m in latest["comparisons"])):
        return None
    occupied = [m for m in method["comparisons"] if m["target"] == row.target and m["strategy"] == row.strategy]
    observations = {o["id"]: o for o in prior["observations"]}

    def lineage(key, identity):
        observation = get("repair/observations/" + digest([key, identity]))
        if observation and observation == observations.get(identity):
            return observation.get("lineage")

    previous_lineage = lineage(prior["permit"], row.previous_id)
    if not previous_lineage or any(lineage(owner, m["current_id"]) in (None, previous_lineage) for m in occupied):
        return None
    control = _reviewed_control(engine, current, row.model_dump(), get)
    if not control:
        return None
    selected = control.case
    for attempt in occupied:
        previous = _reviewed_control(engine, old, attempt, get, outside=row.boundary.source_quote)
        if (not previous or not previous.cited.isdisjoint(control.cited)
                or urlsplit(previous.case["route"]).path != urlsplit(selected["route"]).path):
            return None
    # Require a pre-existing, independently executed control outside the occupied finding.
    # A newly appended click, changed selector or extra assertion is insufficient.
    for case in old.scenarios:
        if (urlsplit(case["route"]).path != urlsplit(selected["route"]).path
                or set(case["requirements"]) != set(selected["requirements"])):
            continue
        record = _control_path(old, case)
        if (record and record.commands == control.path.commands and all(
                (left & before) - right - after and (right & after) - left - before
                for (left, right), (before, after) in zip(record.states, control.path.states, strict=True))):
            _verify_images(engine, case)
            return record.commands
    return None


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
            cases = verified_cases(engine, phase, proof)
            current = {r.current_id: _cited_inputs(engine, cases, r.model_dump(), get=get)
                       for r in result.comparisons if r.current_id in topics and r.target.startswith("criterion/clause:")}
            linked = {route for group in current.values() for route in group}
            for summary in result.comparisons:
                if summary.target == _STAGE and summary.current_id in topics:
                    current[summary.current_id] = _cited_inputs(engine, cases, summary.model_dump(),
                                                               get=get, linked=linked)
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
            old_cases = verified_cases(engine, old, get("authority/prototype-reviews/" + previous["repair_review"]))
            historical[owner] = old_cases, {_trigger(a["value"]) for a in old_cases.actions if a["action"] == "fill"}
        old_cases, all_inputs = historical[owner]
        cited = current[row.current_id]
        inputs = set(cited.values())
        reused = inputs & all_inputs
        if inputs and (not reused or _other_scenario(engine, row, method, old_cases, cases, cited, reused)):
            separate[row.current_id] = {"repair/trial/" + digest(["prototype-input-v1", coarse, value])
                                        for value in inputs}
        elif not inputs and (path := _other_control(engine, row, owner, method, prior[topic], old_cases, cases, get)):
            separate[row.current_id] = {"repair/trial/" + digest(["prototype-control-v1", coarse, path])}
    return separate
