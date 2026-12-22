"""Reconstruct rejected study judgments for the existing read-only repair diagnosis."""
from __future__ import annotations

import re

from . import interaction_design
from .candidate_workspace import CandidateRef, CandidateSpec
from .design_direction import CHOOSE, Decision
from .faults import StateConflict
from .prototype_contract import source_context
from .util import digest
from .visual_parameters import ParameterDecision
from .visual_study import SELECT, nomination_from

PROTOCOL = "visual-study-diagnosis-v1"
_LEGACY = {
    "Use a supplied interaction origin and quote its exact pattern constraint": "select",
    "Answer each interaction task once in order and request at most one trial": "direction",
}
_OPERATION = re.compile(r"ui_design/study/[0-9a-f]{64}(?:/[0-9a-f]{64}){0,2}/(select|direction)/correction")


def _operation(store, rid, pending, guards):
    if marker := pending.get("study_rejection"):
        return marker["operation"]
    # Older pending records lack an operation key. Match only a unique corrected
    # request from this generation's exact preceding gate reset, never by recency.
    phase = _LEGACY.get(pending["reason"])
    if not phase:
        return None
    generation = pending["generation"]
    previous = None
    if generation:
        key = f"recovery/gate-history/{generation - 1}"
        history = guards[key] = store.get(rid, key)
        previous = (history or {}).get("pending", {}).get("correction_request")
        if not previous:
            raise StateConflict("Legacy study lost its preceding correction request")
    with store.connect() as db:
        keys = store.checkpoint_keys_db(db, rid, prefix="ui_design/study/")
    matches = []
    for key in keys:
        if not key.endswith(f"/{phase}/correction/owner"):
            continue
        feedback = store.get(rid, key)["request"].get("feedback") or {}
        if feedback.get("correction_request") == previous:
            matches.append(key.removesuffix("/owner"))
    if len(matches) != 1:
        raise StateConflict("Cannot uniquely bind the rejected design study to this gate reset")
    return matches[0]


def _verified(engine, rid, pending, operation, guards):
    from .authoring import author_context

    def read(key):
        record = engine.store.get(rid, key)
        if not record:
            raise StateConflict("Missing frozen design study record")
        guards[key] = record
        return record

    match = _OPERATION.fullmatch(operation)
    if not match:
        raise StateConflict("Unknown study rejection operation")
    owner = read(operation + "/owner")
    spec = CandidateSpec.model_validate(owner["spec"])
    request = owner["request"]
    authority = engine.authority.identity(rid)
    if pending.get("granted"):
        # Completing the reset may advance the plan revision. Authenticate the
        # earlier proposal against that reset's own pre-reset authority.
        permit = read(pending["permit"])
        original = permit["authority_failure"]["evidence"]["pending"]
        if (permit.get("phase") != "completed"
                or permit.get("outcome") != {"status": "gate_reset", "stage": "prototype"}
                or any(original.get(k) != pending.get(k) for k in
                       ("generation", "evaluation", "stage", "reason", "study_rejection"))):
            raise StateConflict("Previous study rejection lost its completed recovery permit")
        authority = permit["authority_sources"]
    purpose = SELECT if match[1] == "select" else CHOOSE
    if ((spec.run, spec.operation, spec.generation, spec.stage, spec.purpose) !=
            (rid, operation, 1, "prototype", purpose)
            or owner["authority_sources"] != authority or spec.contracts["authority"] != digest(authority)
            or spec.contracts["visual_study"] != digest(request)
            or request["specification"] != read("clarify")):
        raise StateConflict("Rejected study lost its source or specification binding")
    writer = read("authoring/" + digest([operation, 1]))
    ref = CandidateRef.model_validate(writer["candidate"])
    candidate = read("workspace-candidate/" + ref.id)
    invocation = operation + "/workspace/1"
    receipt = read("invocation/" + invocation)
    proposal = receipt["result"]
    if (ref.run != rid or writer["status"] != "sealed" or writer["metadata"] != proposal
            or candidate["spec"] != owner["spec"] or candidate["ref"] != writer["candidate"]
            or writer["context"] != author_context(spec, request)
            or writer["request"] != digest([owner["spec"], candidate["baseline_commit"], writer["context"], None])
            or receipt["workspace_access"] != digest(writer["access"])
            or engine.artifacts.json(receipt["artifact"]) != proposal):
        raise StateConflict("Rejected study lost its sealed author response")
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    marker = {"operation": operation, "candidate": ref.id, "request": digest(request), "proposal": digest(proposal)}
    if pending.get("study_rejection", marker) != marker:
        raise StateConflict("Study response differs from the rejected proposal")
    evidence = {"operation": operation, "rejection": pending["reason"],
                "rejected_proposal": proposal, "correction": request["correction"]}
    if transport := receipt.get("provider_receipt"):
        presentation = read("presentation/" + invocation + "/" + transport["identity"])
        if transport["artifact"] != receipt["artifact"] or presentation["identity"] != transport["identity"]:
            raise StateConflict("Study presentation differs from its provider receipt")
        payload = engine.artifacts.json(presentation["artifact"])["payload"]
        for field in ("interaction_origins", "user_inputs", "interaction_tasks", "interaction_sources"):
            if request.get(field) != payload.get(field):
                raise StateConflict("Study source inputs differ from their original presentation")
        evidence["instruction_delivered"] = payload.get("instruction") == request["instruction"]
    return purpose, request, evidence


def _evidence(engine, rid, pending, guards):
    operation = _operation(engine.store, rid, pending, guards)
    if not operation:
        return None
    purpose, request, value = _verified(engine, rid, pending, operation, guards)
    proposal = value["rejected_proposal"]
    if purpose == SELECT:
        source = source_context(engine.store, engine.artifacts, rid)["prototype_requirement_source"]
        origins = interaction_design.origins(request["specification"], source, request.get("prototype_version") or {})
        user_inputs = [text for name, text in origins.items() if not name.startswith("requirement:") and text]
        if (list(origins) != request["interaction_origins"] or request.get("interaction_origin_texts", origins) != origins
                or request["user_inputs"] != user_inputs):
            raise StateConflict("Rejected study references no longer match its original inputs")
        tasks = nomination_from(proposal).interaction_tasks
        checks = interaction_design.origin_checks(tasks, origins)
        if (pending["reason"] in _LEGACY
                and not any(c["status"] in {"unknown_origin", "quote_mismatch"} for c in checks)):
            raise StateConflict("Archived source mismatch could not be reproduced")
        value.update(interaction_origin_texts=origins, origin_checks=checks,
                     guide_keys=list(request.get("interaction_catalog", {}).get("entries", {})))
    else:
        tasks = [interaction_design.task_from(t) for t in request["interaction_tasks"]]
        direct = request.get("design_mode") == "reference"
        if direct:
            from .reference_plan import plan_schema
            choices = [c.choice() for c in plan_schema(request).model_validate(proposal).direct_interactions]
        else:
            schema = ParameterDecision if request.get("parameter_brief") else Decision
            choices = schema.model_validate(proposal).interaction_decisions
        if (pending["reason"] in _LEGACY and len(tasks) == len(choices) and sum(c.trial for c in choices) <= 1):
            raise StateConflict("Archived interaction decision rejection could not be reproduced")
        documents = request["interaction_sources"]
        issues = interaction_design.choice_issues(engine.artifacts, tasks, choices, documents,
                                                  request.get("interaction_lookup"), direct=direct)
        value.update(interaction_tasks=request["interaction_tasks"], interaction_sources=documents,
                     interaction_gaps=request.get("interaction_gaps", []), choice_issues=issues,
                     reference_ids=list(request["references"]))
    return value


def diagnosis_evidence(engine, rid, pending, prior, guards):
    if (pending.get("stage") != "prototype" or not pending.get("controller_owned") or pending.get("granted")
            or pending.get("prototype_failure") or pending.get("repair_review")
            or not (pending.get("study_rejection") or pending.get("reason") in _LEGACY)):
        return None
    try:
        current = _evidence(engine, rid, pending, guards)
        result = {"current": current, "instruction": (
            "These are frozen rejected proposals and controller checks. Compare source/quote pairs against "
            "their own exact texts, and distinguish choice counts from trial limits. An origin is not an "
            "external document ID. For generic observations cite the supplied input reference in current_fact "
            "and previous_fact. Identify a concrete different, testable correction without changing product "
            "requirements. Only ask for missing external facts. No evidence here grants approval.")}
        if pending["generation"]:
            key = f"recovery/gate-history/{pending['generation'] - 1}"
            archive = guards[key] = engine.store.get(rid, key)
            previous = (archive or {}).get("pending", {})
            if (previous.get("stage") == "prototype" and previous.get("granted")
                    and any(p["permit"] == previous.get("permit") for p in prior.values())):
                if evidence := _evidence(engine, rid, previous, guards):
                    result["previous"] = evidence
        return result
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict("Cannot verify the archived prototype selection evidence") from exc
