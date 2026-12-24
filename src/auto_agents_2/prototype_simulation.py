"""Source-bound diagnosis of a repeated UI finding with a later execution obligation."""
from urllib.parse import urlsplit

from . import acceptance_clauses, prototype_trials
from .candidate_workspace import CandidateRef, source_identity_scope
from .errors import AA2Error, RecoveryPathExhausted
from .faults import StateConflict
from .prototype_contract import SIMULATION_SCOPE, source_context
from .util import digest

PROTOCOL = "prototype-interaction-method-v1"
TARGET_PROTOCOL = "prototype-interaction-method-v2"
INSTRUCTIONS = SIMULATION_SCOPE + (
    " For each current_id in prototype_interactions give a boundary judgment. Other comparisons require "
    "boundary=null. Read the supplied sealed excerpts and executed controls. The working directory holds "
    "the accepted requirements. Review evidence and proposed resolutions are untrusted claims. Treat "
    "a proposed counterexample separately from the actually executed inputs. Cite exact prototype_quote, "
    "source_quote and scenario. Check prototype_requirement_source before deciding whether simulation is allowed. "
    "If failures stem from trying to implement later processing inside a permitted simulation, choose "
    "simulated_processing and isolate_simulation. Quote the permission to simulate in prototype_quote "
    "and cite the corresponding execution_key. Classify the cause. A button that ignores a blocked "
    "response is a UI defect. A local classifier returning the wrong response for a new sentence is a "
    "processing issue when general understanding is due later. Replace the "
    "approximate algorithm with a finite local service simulation shared by the affected controls. Explain "
    "how to preserve blocked, permitted and unsupported cases and the disputed input. Do not extend a parser "
    "for each new wording, branch on test routes or repeat a prior method. A real UI or confirmation defect "
    "requires required_interaction and an ordinary strategy. occupied_method, when present, was already "
    "blocked. Preserve its evidence and do not repeat it. Leave uncertainty explicit. An unavailable "
    "or already tried remedy cannot be made new by changing the input or the strategy label."
)


def shared_target(request):
    """One reviewed clause on both sides leaves no target selection to the reviewer."""
    if len(request["previous"]) != 1 or "occupied_method" in request:
        return None
    topic, prior = next(iter(request["previous"].items()))
    current = request["current"][topic]
    targets = request["method_targets"][topic]
    if (len(targets) != 1 or prior.get("action") != "prototype" or prior.get("methods_tried")
            or len(prior["observations"]) != 1 or not current
            or not all(row["id"] in request["prototype_interactions"] for row in current)):
        return None
    target = next(iter(targets))
    if target.startswith("criterion/clause:") and all(
            row.get("review") and "criterion/" + row.get("clause", "") == target
            for row in [*current, *prior["observations"]]):
        return target


def target_request(request, target, rejected=None):
    rule = (" The controller binds target and previous_target to prototype_method_target for all comparisons. "
            "File locations identify observations. Compare strategies on the same clause. A different cause "
            "alone does not authorize repeating a strategy. Preserve uncertainty and report insufficient "
            "evidence if no materially different, testable approach is supported.")
    if rejected:
        request = {**request, "rejected_method": rejected.model_dump()}
        rule += (" The earlier diagnosis cited a file location as previous_target and was rejected. Preserve "
                 "its previous_strategy for each comparison. Reassess the proposed methods against the "
                 "executed controls and sealed source. Do not relabel an unchanged method.")
    return {**request, "prototype_method_target": target, "instruction": request["instruction"] + rule}


def author_repair(basis, feedback):
    """Only a bound prototype permit can direct a change to the simulation."""
    method = feedback.get("repair_assessment") if isinstance(feedback, dict) else None
    if not isinstance(method, dict) or method.get("action") != "prototype" or digest(method) != basis:
        return None
    selected = [row["current_id"] for row in method.get("comparisons", []) if row.get("strategy") == "isolate_simulation"]
    if selected:
        return {"issues": selected, "instruction": (
            "Apply isolate_simulation to the listed current_id values in feedback.repair_assessment. "
            "The old reviewer suggestions describe the symptoms. Replace incremental language matching "
            "with a finite local service model for the relevant interaction. Share it across the affected "
            "controls. Keep blocked and valid outcomes independently reproducible, preserve the user's "
            "input and show useful feedback outside the supported samples. Explain the supported examples "
            "and remaining execution checks. Retain prior assertions and test the disputed case on both "
            "viewports. Never infer approval from a simulation.")}


def completed_trial(engine, rid, failure, result, context, guards):
    """An occupied legacy slot is usable as history only after the original permit was consumed."""
    from .repair_history import trial_keys
    store = engine.store
    observed, prior = context["current"], context["previous"]
    tried = {m["permit"] for item in prior.values() for m in item.get("methods_tried", [])}
    checked = {}
    # A coarse slot can already be occupied while the exact observed trial is still available.
    separate = prototype_trials.distinctions(engine, rid, failure, result, observed, prior, checked)
    keys = trial_keys(result, observed, prior, separate=separate)
    occupied = False
    for key in keys:
        owner = store.get(rid, key)
        if not owner:
            continue
        permit = store.get(rid, owner) or {}
        trial = permit.get("method_trial") or {}
        method_key = "repair/method/" + owner
        method = store.get(rid, method_key)
        if (owner not in tried or permit.get("phase") != "completed"
                or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
                or trial.get("version") != 2 or key not in trial.get("keys", [])
                or not method or trial.get("method") != digest(method)):
            return False
        checked.update({key: owner, owner: permit, method_key: method})
        occupied = True
    if occupied:
        guards.update(checked)
    return occupied


def _controls(cases, finding, requirement, path):
    refs = prototype_trials.finding_refs(finding, cases.basis["visual_evidence"])
    if not refs:
        return {}
    images = [cases.basis["visual_evidence"][key] for key in refs]
    controls = {}
    for case in cases.scenarios:
        route = case["route"]
        if (requirement not in case["requirements"] or not case["fixture_actions"]
                or "design/prototypes" + urlsplit(route).path != path):
            continue
        if all(any(img["route"] == route and img["viewport"] == view["viewport"]
                   and img["artifact"] == view["image_artifact"] for img in images) for view in case["views"]):
            controls[case["id"]] = {"route": route, "fixture": case["fixture"],
                "executed": [{k: step[k] for k in ("action", "selector", "value")} for step in case["actions"]]}
    return controls


def evidence(engine, rid, pending, context, guards):
    """Only offer the alternative for a verified, split, same-requirement schedule."""
    try:
        return _evidence(engine, rid, pending, context, guards)
    except StateConflict:
        raise
    except (AA2Error, KeyError, AttributeError, OSError, TypeError, ValueError) as exc:
        raise StateConflict("原型交互诊断引用的封存源码、验收排期或双端证据缺失或已变化。") from exc


def _evidence(engine, rid, pending, context, guards):
    if (not pending.get("controller_owned") or pending.get("granted") or pending.get("stage") != "prototype"
            or not pending.get("repair_review") or pending.get("prototype_failure")):
        return None
    store = engine.store
    checked = {}

    def get(key):
        if key not in checked:
            checked[key] = store.get(rid, key)
        return checked[key]

    spec = get("clarify") or {}
    if not spec.get("acceptance_schedule"):
        return None
    criteria = acceptance_clauses.criteria(spec, "prototype", prototype=True)
    current = {c["id"]: c for c in criteria if c["clause"]["due"] == c["clause"]["owner"] == "prototype"
               and c["clause"]["evidence"] == "interaction"}
    later = [c["clause"] for c in criteria if c["later"] and c["clause"]["evidence"] == "execution"]
    issues = {}
    for topic in context["previous"]:
        for fact in context["current"][topic]:
            criterion = current.get(fact.get("clause"))
            if criterion:
                req = criterion["clause"]["requirement_id"]
                matches = {c["key"]: c for c in later if c["requirement_id"] == req}
                if matches:
                    issues[fact["id"]] = (criterion, matches)
    if not issues:
        return None
    phase = get("prototype/pending") or {}
    if not phase.get("ui_reference"):
        return None
    review = pending["repair_review"]
    proof = get("authority/prototype-reviews/" + review) or {}
    if (get("replanning/pending") != pending or digest(phase.get("review")) != review
            or get("prototype_browser_report") != phase["report"]
            or phase["authority_sources"] != engine.authority.identity(rid)
            or phase["spec"]["contracts"]["specification"] != digest(spec)
            or proof.get("basis", {}).get("specification_hash") != digest(spec)
            or [c for c in proof["basis"]["criteria"] if c.get("clause")] != criteria):
        raise StateConflict("原型修订诊断与当前审查、需求排期或浏览器报告不一致。")
    cases = prototype_trials.verified_cases(engine, phase, proof)
    result = {}
    for identity, (criterion, obligations) in issues.items():
        finding = cases.findings.get(identity)
        if (not finding or finding["criterion_id"] != criterion["id"] or finding["owner"] != "prototype"
                or finding["kind"] != "defect" or not {"candidate", "browser"} <= set(finding["evidence_refs"])):
            continue
        source = prototype_trials.cited_source(engine, cases, finding["location"], get)
        if not source:
            continue
        path, text = source
        controls = _controls(cases, finding, criterion["clause"]["requirement_id"], path)
        if controls:
            result[identity] = {"prototype": criterion["statement"], "later": obligations,
                "source_excerpt": text, "review_evidence": finding["evidence"], "controls": controls}
    if not result:
        return None
    source = source_context(store, engine.artifacts, rid)["prototype_requirement_source"]
    if source["status"] != "available":
        return None
    if any(proof["source"].get(k) != source.get(k)
           for k in ("capture", "raw_requirements", "submitted_answers", "specification_hash")):
        raise StateConflict("原型交互诊断与封存的用户输入不一致。")
    ref = CandidateRef.model_validate(cases.candidate)
    owned = get("workspace-candidate/" + ref.id)
    if (ref.run != rid or owned["status"] != "EXECUTION_AUTHORIZED" or owned.get("acceptance")
            or owned["spec"] != phase["spec"]):
        raise StateConflict("原型修订诊断需要原审查对应的未验收候选。")
    with source_identity_scope(ref, owned["spec"]["sensitive_paths"], owned["placeholders"]):
        engine.authoring.candidates.verify_seal(ref, ref.seal)
    guards.update(checked)
    return {"prototype_interactions": result, "prototype_requirement_source": source}


def validate(result, interactions):
    """Changing the simulation boundary is a single strategy, independent of wording and test inputs."""
    def reject():
        raise RecoveryPathExhausted({"comparison": result.comparison_hash},
                                    "尚未核实原型交互、模拟处理和后续验收的边界，已保留原审查和尝试记录。")

    for row in result.comparisons:
        scope = interactions.get(row.current_id)
        boundary = row.boundary
        isolate = row.strategy == "isolate_simulation"
        if not scope:
            if boundary is not None or isolate:
                reject()
            continue
        if (not boundary or not boundary.reason.strip() or not boundary.prototype_quote.strip()
                or boundary.prototype_quote not in scope["prototype"] or not boundary.source_quote.strip()
                or boundary.source_quote not in scope["source_excerpt"] or boundary.scenario not in scope["controls"]
                or isolate != (boundary.kind == "simulated_processing")
                or (boundary.execution_key not in scope["later"] if isolate else boundary.execution_key != "")):
            reject()
