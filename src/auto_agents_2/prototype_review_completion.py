"""Targeted, read-only completion of an ordinary sealed prototype review."""
from collections import defaultdict
from dataclasses import replace

from . import completion_dispatch
from . import ordinary_coverage_recovery as ordinary
from . import review_completion as completion
from .faults import StateConflict
from .model_selection import progress_binding
from .models import Record
from .prototype_review import (
    DIMENSIONS,
    InvalidPrototypeReview,
    PrototypeCoverage,
    PrototypeFinding,
    VisualAssessment,
    validate_review,
    validate_visual_row,
)
from .prototype_review_slots import deferred_coverage, scheduled_deferrals
from .util import digest
from .workspace import tree_hash


class PrototypePart(Record):
    basis_hash: str
    candidate_hash: str
    coverage: list[PrototypeCoverage]
    findings: list[PrototypeFinding]
    dispositions: list[completion.Disposition]
    visual_assessment: list[VisualAssessment]
    approved: bool
    summary: str


def applies(engine, stage, op, access, state):
    if state.get("phase") != "rejected":
        return False
    if not ordinary.prototype_review(engine, stage, op, access, {**state, "authority_rejections": 1}):
        return False
    # An existing one-shot decision/permit retains its original meaning.
    if state["authority_rejections"] == 1:
        failure = state["active"]["failure"]
        cycle = digest([failure["origin_id"], failure["id"], state["active"]["attempt"]])
        suffix = digest([cycle, "proposal-response"])
        return not state.get("permit") and not engine.store.get(access.candidate.run, "recovery/request-snapshots/" + suffix)
    return state["authority_rejections"] == 2 and bool(state.get("permit"))


def original(source, db, get, rows):
    candidate_key = "workspace-candidate/" + source.access.candidate.id
    data = rows[candidate_key] = get(candidate_key)
    attempt, authority = ordinary._prototype_parent(source, source.engine.agent, db, get, rows, data)
    count = source.state["authority_rejections"]
    _, work_hash = ordinary._failure(source, get, rejections=count)
    ordinary._rejected_transport(source, source.engine.agent, db, get, rows, attempt, work_hash)
    validations = [source.state["authority_validation"]]
    if count == 2:
        active = source.state["permit_active"]
        first = active["failure"]["evidence"]["response_contract"]["authority_validation"]
        prior = replace(source, state={**source.state, "active": active, "phase": "authorized",
                                       "authority_validation": first, "authority_rejections": 1})
        permit = ordinary._permit(prior, db, get, rows, active["failure"], work_hash, replay=True, prototype_sources=authority)
        if permit["outcome"] != {"status": "invalid_structured_response"}:
            raise StateConflict("Prototype completion requires the finished rejected correction")
        op = source.operation + "/response-retry/" + str(active["attempt"])
        wire = ordinary.response_retry(source.engine, source.stage, source.operation, source.request,
                                      source.schema, source.access, prior.state, active["attempt"])
        ordinary._rejected_transport(replace(prior, operation=op, request=wire), source.engine.agent, db, get, rows,
                                     digest([op, source.access.input_seal, active["failure"]["id"]]), work_hash)
        counter = "proposal-recovery/count/" + active["failure"]["origin_id"]
        rows[counter] = get(counter)
        validations.insert(0, first)
    rows[source.key] = source.state
    return validations, authority


def collect(body, request, pending):
    body = {k: v for k, v in body.items() if k != "dispositions"}
    basis = request["prototype_review_basis"]
    if body.get("basis_hash") != basis["hash"] or body.get("candidate_hash") != basis["candidate_hash"]:
        return {}, {}
    grouped = defaultdict(list)
    findings = defaultdict(list)
    for row in body.get("coverage", []):
        grouped[row["criterion_id"]].append(row)
    for f in body.get("findings", []):
        findings[f["criterion_id"]].append(f)
    items, issues = {}, {}
    for cid in pending:
        entries = grouped[cid]
        if len(entries) != 1:
            continue
        row = entries[0]
        unit = {"coverage": [row], "findings": findings[cid]}
        try:
            validate_review({**body, **unit, "approved": row["status"] not in {"violated", "unverified"}},
                            basis, request["prototype_requirement_source"], criterion_id=cid)
        except InvalidPrototypeReview as exc:
            issues[cid] = exc.details["code"]
        else:
            items[cid] = {"coverage": row, "findings": findings[cid]}
    return items, issues


def seed(request, responses):
    basis = request["prototype_review_basis"]
    ids = [c["id"] for c in basis["criteria"]]
    items, issues, disputed = {}, {}, {}
    for body in responses:
        if (body.get("basis_hash"), body.get("candidate_hash")) != (basis["hash"], basis["candidate_hash"]):
            continue
        verified, errors = collect(body, request, ids)
        for cid, item in verified.items():
            if cid in items and (items[cid]["coverage"]["status"], items[cid]["findings"]) != (
                    item["coverage"]["status"], item["findings"]):
                issues[cid] = "conflicting_reviews"
                for prior in items[cid]["findings"]:
                    if prior["kind"] != "advisory":
                        disputed[digest(prior)] = prior
            else:
                items.setdefault(cid, item)
        for finding in body.get("findings", []):
            cid = finding["criterion_id"]
            if finding["kind"] != "advisory" and (cid not in verified or issues.get(cid) == "conflicting_reviews"):
                disputed[digest(finding)] = finding
        for cid, error in errors.items():
            if cid not in items:
                issues[cid] = error
    for cid in list(issues):
        if cid in items and issues[cid] != "conflicting_reviews":
            del issues[cid]
    for finding in disputed.values():
        cid = finding["criterion_id"]
        issues[cid] = "reassess_finding_scope"
        if cid.startswith("requirement:"):
            req = cid.split(":", 2)[-1]
            for c in basis["criteria"]:
                if not c.get("later") and (c.get("clause") or {}).get("requirement_id") == req:
                    issues[c["id"]] = "reassess_related_clause"
    for cid in issues:
        items.pop(cid, None)
    return items, issues, disputed


def disposition_scope(finding, basis):
    old_id = finding["criterion_id"]
    targets = {old_id}
    related = []
    if old_id.startswith("requirement:"):
        requirement = old_id.split(":", 2)[-1]
        related = [c for c in basis["criteria"] if (c.get("clause") or {}).get("requirement_id") == requirement]
        targets.update(c["id"] for c in related if not c.get("later"))
    return targets, bool(related) and all(c.get("later") for c in related)


def resolve_dispositions(replies, asked, findings, basis, *, feedback=None):
    resolved = {}
    by_hash = defaultdict(list)
    for reply in replies:
        by_hash[reply.finding_hash].append(reply)
    blocking = {f["criterion_id"] for f in findings if f["kind"] != "advisory"}
    for key_hash, finding in asked.items():
        rows = by_hash[key_hash]
        if len(rows) != 1:
            if feedback is not None:
                feedback[key_hash] = {"code": "duplicate_disposition" if rows else "missing_disposition"}
            continue
        disposition = rows[0]
        refs = set(disposition.evidence_refs)
        targets, deferred = disposition_scope(finding, basis)
        target = disposition.criterion_id
        if target and target not in targets:
            code = "ineligible_disposition_target"
        elif target and target not in blocking:
            code = "disposition_target_missing_blocking_finding"
        elif not disposition.reason.strip():
            code = "missing_disposition_reason"
        elif (not refs <= basis["evidence_refs"].keys() or ("browser" in refs and not basis["browser_available"])
                or not (refs.intersection({"browser", "candidate"}) or deferred and not target and "requirements" in refs)):
            code = "invalid_disposition_evidence"
        else:
            resolved[key_hash] = disposition.model_dump()
            continue
        if feedback is not None:
            feedback[key_hash] = {"code": code, "criterion_id": target}
    return resolved


def visual_rows(rows, basis, pending, approved, findings, *, feedback=None):
    criteria = {row["id"]: row for row in basis["criteria"]}
    observed = defaultdict(list)
    for row in rows:
        observed[row.dimension].append(row)

    def fail(code):
        raise InvalidPrototypeReview(code, {})

    verified = {}
    for dimension in pending:
        if len(observed[dimension]) != 1:
            if feedback is not None:
                feedback[dimension] = {"code": "duplicate_visual_assessment" if observed[dimension]
                                       else "missing_visual_assessment"}
            continue
        row, = observed[dimension]
        try:
            validate_visual_row(row, basis, criteria, approved, findings, fail)
        except InvalidPrototypeReview as exc:
            if feedback is not None:
                code = exc.details["code"]
                feedback[dimension] = {"code": code}
                if code == "visual_defect_requires_grounded_finding":
                    defects = {f.criterion_id for f in findings if f.kind == "defect"}
                    feedback[dimension]["unmatched_criterion_ids"] = sorted(set(row.criterion_ids) - defects)
            continue
        verified[dimension] = row.model_dump()
    return verified


def _request(source, state):
    basis = source.request["prototype_review_basis"]
    task = {"pending_criterion_ids": [c["id"] for c in basis["criteria"] if c["id"] not in state["items"]],
            "retained_items": state["items"], "review_errors": state["errors"],
            "prior_findings": {k: v for k, v in state["disputed"].items() if k not in state.get("dispositions", {})},
            "instruction": "Return only pending coverage rows and their findings. Cite actual candidate/browser observations "
            "for current criteria. Resolve each prior finding by its hash: identify the exact eligible criterion or explain "
            "its withdrawal/deferral with evidence (empty criterion_id). Preserve later obligations. "}
    if "visuals" in state:
        task.update(pending_dimensions=[dim for dim in DIMENSIONS if dim not in state["visuals"]],
                    retained_visuals=state["visuals"])
        if task["pending_dimensions"] and "visual_feedback" in state:
            task["visual_feedback"] = state["visual_feedback"]
        task["instruction"] += ("If every mapped acceptance clause is due later, the requirements reference can "
                                "support an explicit deferral. Return the pending visual dimensions and the overall "
                                "verdict consistent with retained and new items.")
    else:
        task["instruction"] += "Return all four visual assessments and the overall verdict consistent with retained and new items."
    if "disposition_feedback" in state and task["prior_findings"]:
        task["disposition_targets"] = {}
        for key, finding in task["prior_findings"].items():
            targets, _ = disposition_scope(finding, basis)
            task["disposition_targets"][key] = sorted(targets)
        task["disposition_feedback"] = state["disposition_feedback"]
        task["instruction"] += (
            " For each finding_hash, a nonempty criterion_id must be in disposition_targets for that hash and "
            "have a retained or newly verified blocking finding at that exact criterion. For a supported withdrawal "
            "of the old attribution, use an empty criterion_id and explain the evidence, including any existing "
            "blocking finding that still records the observation. Preserve all retained blocking findings.")
    return {**source.request, "prototype_review_completion": task}

def _child(key, state):
    return key + "/round/" + str(state["round"])


def _round(source, key, state, guards, authority):
    child = _child(key, state)
    return completion_dispatch.Round(source.engine, source.run, "review", child, source.access, _request(source, state),
        PrototypePart, key, state, guards, authority, logical_attempt=digest([child, source.access.input_seal]))


def rejected_responses(engine, request, validations):
    basis = request["prototype_review_basis"]
    responses = []
    for validation in validations:
        if ref := validation.get("response_ref"):
            saved = engine.artifacts.json(ref)
            if saved["basis"] != basis or saved["validation"] != {k: v for k, v in validation.items() if k != "response_ref"}:
                raise StateConflict("Prototype completion lost its rejected response")
            try:
                validate_review(saved["response"], basis, request["prototype_requirement_source"])
            except InvalidPrototypeReview as exc:
                if exc.details != saved["validation"]:
                    raise StateConflict("Prototype rejection differs from its recorded validation") from exc
            else:
                raise StateConflict("Prototype response no longer reproduces its rejection")
            responses.append(saved["response"])
    return responses


def initial_state(engine, request, binding, validations, *, with_visual_feedback=False):
    return _initial_state(request, binding, rejected_responses(engine, request, validations),
                          with_visual_feedback=with_visual_feedback)


def _initial_state(request, binding, responses, *, with_visual_feedback=False):
    basis = request["prototype_review_basis"]
    items, errors, disputed = seed(request, responses)
    visuals, conflicts = {}, set()
    feedback = {} if with_visual_feedback else None
    findings = [PrototypeFinding.model_validate(f) for item in items.values() for f in item["findings"]]
    for body in responses:
        if (body.get("basis_hash"), body.get("candidate_hash")) != (basis["hash"], basis["candidate_hash"]):
            continue
        rows = [VisualAssessment.model_validate(r) for r in (body.get("visual_assessment") or [])]
        for dim, row in visual_rows(rows, basis, DIMENSIONS, body["approved"], findings, feedback=feedback).items():
            old = visuals.get(dim)
            if old and (old["judgment"], old["criterion_ids"]) != (row["judgment"], row["criterion_ids"]):
                conflicts.add(dim)
            else:
                visuals.setdefault(dim, row)
    state = {**binding, "round": 1, "items": items,
             "visuals": {dim: row for dim, row in visuals.items() if dim not in conflicts}, "errors": errors, "disputed": disputed,
             "observations": {}, "no_progress": 0}
    state["resolved_conflicts"] = sorted(state["visuals"])
    if feedback is not None:
        state["visual_feedback"] = {dim: error for dim, error in feedback.items() if dim not in state["visuals"]}
    return state


def evaluate(request, current, context, part, seen, *, visual_feedback=None):
    basis = request["prototype_review_basis"]
    ids = [row["id"] for row in basis["criteria"]]
    observations = {**current["observations"], **seen}
    pending = context["prototype_review_completion"]["pending_criterion_ids"]
    if part and (part.basis_hash != basis["hash"] or part.candidate_hash != basis["candidate_hash"]
                 or any(f.criterion_id not in pending for f in part.findings)
                 or any(c.criterion_id not in pending for c in part.coverage)
                 or not {f.criterion_id for f in part.findings} <= {c.criterion_id for c in part.coverage}):
        part = None
    added, errors = collect(part.model_dump(), request, pending) if part else ({}, {})
    items = {**current["items"], **added}
    dispositions = dict(current.get("dispositions", {}))
    disposition_feedback = dict(current.get("disposition_feedback", {}))
    findings = [f for cid in ids if cid in items for f in items[cid]["findings"]]
    if part:
        asked = context["prototype_review_completion"]["prior_findings"]
        disposition_feedback = {}
        dispositions.update(resolve_dispositions(part.dispositions, asked, findings, basis, feedback=disposition_feedback))
    visuals = dict(current.get("visuals", {}))
    if visual_feedback is None and "visual_feedback" in current:
        visual_feedback = dict(current["visual_feedback"])
    if part:
        pending_dims = context["prototype_review_completion"].get("pending_dimensions", DIMENSIONS)
        if all(row.dimension in pending_dims for row in part.visual_assessment):
            visuals.update(visual_rows(part.visual_assessment, basis, pending_dims, part.approved,
                [PrototypeFinding.model_validate(f) for f in findings], feedback=visual_feedback))
        else:
            part = None
    if part and set(items) == set(ids):
        visuals = visual_rows([VisualAssessment.model_validate(v) for v in visuals.values()], basis, DIMENSIONS,
                              part.approved, [PrototypeFinding.model_validate(f) for f in findings])
    progress = completion.advance_progress(current, items, closed=set(dispositions) | set(visuals))
    updated = {**current, **progress, "round": current["round"] + 1,
               "items": items, "visuals": visuals, "observations": observations, "dispositions": dispositions,
               "errors": {**current["errors"], **errors}}
    if "disposition_feedback" in current:
        updated["disposition_feedback"] = disposition_feedback
    if "visual_feedback" in current:
        updated["visual_feedback"] = {dim: error for dim, error in visual_feedback.items() if dim not in visuals}
    if part and set(items) == set(ids) and set(visuals) == set(DIMENSIONS):
        if dispositions.keys() == current["disputed"].keys():
            full = {**part.model_dump(exclude={"dispositions"}), "findings": findings,
                    "coverage": [items[cid]["coverage"] for cid in ids],
                    "visual_assessment": [visuals[dim] for dim in DIMENSIONS]}
            try:
                result = validate_review(full, basis, request["prototype_requirement_source"])
            except InvalidPrototypeReview as exc:
                updated["errors"]["overall"] = exc.details["code"]
            else:
                updated["result"] = result.model_dump()
        else:
            updated["errors"]["overall"] = "resolve_each_prior_finding_with_evidence"
    if not updated.get("result"):
        if current.get("visual_retry_round") == current["round"]:
            updated["stopped"] = "原型补审未能完成视觉判断的核验，进度已保存。"
        elif current.get("disposition_retry_round") == current["round"]:
            updated["stopped"] = "原型补审未能完成待处置意见的核验，进度已保存。"
        elif completion.stalled(updated):
            updated["stopped"] = "原型补审连续两轮无进展，进度已保存。"
    return updated


def normalize_observations(part, request):
    """Translate controller field names to the exact evidence classes they denote."""
    basis = request["prototype_review_basis"]
    aliases = {"specification": "requirements"}
    if request.get("controller_acceptance_schedule") is not None:
        aliases["controller_acceptance_schedule"] = "requirements"
    if "raw_requirements" in request["prototype_requirement_source"]:
        aliases["prototype_requirement_source.raw_requirements"] = "requirements"
    if basis["browser_available"]:
        aliases["browser_evidence"] = "browser"

    def normalize(row):
        refs = row.evidence_refs
        if len(refs) != len(set(refs)):
            return row
        canonical = [aliases.get(ref, ref) for ref in refs]
        # Image IDs name details in the supplied browser report. They cannot
        # by themselves attest that a browser interaction was observed.
        if "browser" in canonical:
            canonical = [ref for ref in canonical if ref not in basis["visual_evidence"]]
        return row.model_copy(update={"evidence_refs": list(dict.fromkeys(canonical))})

    return part.model_copy(update={
        name: [normalize(row) for row in getattr(part, name)] for name in ("coverage", "findings", "dispositions")
    })


def replay_first_round(source, key, current, binding, validations):
    """Revalidate the first receipt when its legacy evidence labels stalled the next call."""
    if current["round"] != 2 or current["no_progress"] != 1 or current.get("result"):
        return None
    engine, store, rid = source.engine, source.engine.store, source.run
    request, access = source.request, source.access
    initial = initial_state(engine, request, binding, validations, with_visual_feedback="visual_feedback" in current)
    if "disposition_feedback" in current:
        initial["disposition_feedback"] = {}
    first, second = _child(key, initial), _child(key, current)
    provider = engine.config.load().active_provider
    source_hash = tree_hash(source.work)
    wire = _request(source, initial)
    invocation = "invocation/" + first
    with store.connect() as db:
        db.execute("BEGIN")
        def get(name):
            return store.checkpoint_get_db(db, rid, name)
        saved = get(invocation) or {}
        if not saved or get("invocation/" + second):
            return None
        completed = engine._retained_ordinary_completion("review", wire, PrototypePart, source.work, rid, first,
            access, source_hash, saved, require_retired_cleanup=True, db=db)
        receipt = saved.get("provider_receipt") or {}
        if (completed is None or completed[4] or receipt.get("ordinary_transport", {}).get("logical_attempt")
                != digest([first, access.input_seal])):
            raise StateConflict("原型补审失去首轮回执。")
        seen = {name: digest(get(name)) for name in
                (invocation, "infra/" + first + "/" + provider, "provider-result/" + first,
                 "provider-cleanup/" + receipt["attempt"])}
        part = completed[3]
        if evaluate(request, initial, wire, part, seen) != current:
            return None
        corrected = normalize_observations(part, request)
        if corrected == part:
            return None
        updated = evaluate(request, initial, wire, corrected, seen)
        if not updated.get("result"):
            return None
        if get("infra/" + second + "/" + provider):
            # The failed successor is preserved. Prove it is no longer
            # running and has no committed result or native refusal.
            failed = {}
            with completion_dispatch.receipt_boundary(store, rid, second, provider):
                ordinary._rejected_transport(
                    replace(source, operation=second, request=_request(source, current), schema=PrototypePart),
                    engine.agent, db, get, failed, digest([second, access.input_seal]), source_hash,
                    rejection_phases=("terminal_validation",))
            updated["observations"].update({name: digest(value) for name, value in failed.items()})
        else:
            for name in ("infra/" + second + "/" + provider, "invocation/" + second, "provider-result/" + second):
                if get(name) is not None:
                    raise StateConflict("待派发的原型补审回执发生变化。")
                updated["observations"][name] = digest(None)
    updated["replayed_round"] = 1
    return updated


def _retained_round(source, child, wire, source_hash, db, get):
    engine, access = source.engine, source.access
    invocation = "invocation/" + child
    saved = get(invocation)
    if not saved:
        return None
    completed = engine._retained_ordinary_completion(
        "review", wire, PrototypePart, source.work, source.run, child, access, source_hash,
        saved, require_retired_cleanup=True, db=db)
    receipt = saved.get("provider_receipt") or {}
    transport = receipt.get("ordinary_transport", {})
    if (completed is None or completed[4]
            or transport.get("logical_attempt") != digest([child, access.input_seal])):
        raise StateConflict("原型补审失去可核验的历史回执。")
    provider = engine.config.load().active_provider
    seen = {name: digest(get(name)) for name in (
        invocation, "infra/" + child + "/" + provider, "provider-result/" + child,
        "provider-cleanup/" + receipt["attempt"])}
    return normalize_observations(completed[3], source.request), seen


def _replay_stopped(source, key, current, binding, validations):
    """Reproduce the saved stop using each round's original request and verified receipt."""
    request = source.request
    engine, store, rid = source.engine, source.engine.store, source.run
    source_hash = tree_hash(source.work)
    replay = initial_state(engine, request, binding, validations, with_visual_feedback="visual_feedback" in current)
    if "disposition_feedback" in current:
        replay["disposition_feedback"] = {}
    with store.connect() as db:
        db.execute("BEGIN")

        def get(name):
            return store.checkpoint_get_db(db, rid, name)

        while replay["round"] < current["round"] and not replay.get("stopped") and not replay.get("result"):
            wire = _request(source, replay)
            retained = _retained_round(source, _child(key, replay), wire, source_hash, db, get)
            if retained is None:
                return None
            part, seen = retained
            feedback = {}
            replay = evaluate(request, replay, wire, part, seen, visual_feedback=feedback)
        if replay != current:
            return None
        if db.execute("SELECT 1 FROM events WHERE run_id=? AND kind='agent.started' "
                      "AND json_extract(data,'$.operation')=? LIMIT 1", (rid, _child(key, current))).fetchone():
            raise StateConflict("原型补审后续轮次已有调用记录。")
    return part, feedback


def retry_legacy_dispositions(source, key, current, binding, validations):
    """Reopen a settled legacy stop once, with the exact disposition rejection as feedback."""
    basis = source.request["prototype_review_basis"]
    if (not current.get("stopped") or current.get("result") or "disposition_feedback" in current
            or current["errors"].get("overall") != "resolve_each_prior_finding_with_evidence"
            or set(current["visuals"]) != set(DIMENSIONS)
            or set(current["items"]) != {row["id"] for row in basis["criteria"]}):
        return None
    replay = _replay_stopped(source, key, current, binding, validations)
    if replay is None:
        return None
    part, _ = replay
    pending = _request(source, current)["prototype_review_completion"]["prior_findings"]
    findings = [f for item in current["items"].values() for f in item["findings"]]
    feedback = {}
    resolve_dispositions(part.dispositions, pending, findings, basis, feedback=feedback)
    if not any(row["code"] == "ineligible_disposition_target" for row in feedback.values()):
        return None
    updated = {**current, "disposition_feedback": feedback, "disposition_retry_round": current["round"]}
    del updated["stopped"]
    return updated


def retry_legacy_visuals(source, key, current, binding, validations):
    """Allow one informed supplement for a rejected mix of grounded and unsupported defect citations."""
    if (not current.get("stopped") or current.get("result") or "visual_feedback" in current
            or current["no_progress"] != 2 or current.get("disposition_retry_round")
            or current["disputed"].keys() != current.get("dispositions", {}).keys()
            or set(current["items"]) != {row["id"] for row in source.request["prototype_review_basis"]["criteria"]}):
        return None
    missing = set(DIMENSIONS) - current.get("visuals", {}).keys()
    if not missing:
        return None
    replay = _replay_stopped(source, key, current, binding, validations)
    if replay is None:
        return None
    part, feedback = replay
    if (part.approved or part.coverage or part.findings or part.dispositions or feedback.keys() != missing
            or {row.dimension for row in part.visual_assessment} != missing):
        return None
    for row in part.visual_assessment:
        error = feedback[row.dimension]
        if (error["code"] != "visual_defect_requires_grounded_finding"
                or not set(row.criterion_ids).difference(error["unmatched_criterion_ids"])):
            return None
    updated = {**current, "visual_feedback": feedback, "visual_retry_round": current["round"]}
    del updated["stopped"]
    return updated


def _scheduled_review(request, current, bodies, missing):
    """Fill only scheduled rows. Preserve the independent judgments and their verdict."""
    basis = request["prototype_review_basis"]
    ids = [row["id"] for row in basis["criteria"]]
    deferred = scheduled_deferrals(basis)
    items = dict(current["items"])
    findings = [f for cid in ids if cid in items for f in items[cid]["findings"]]
    accounted = {digest(f) for f in findings} | current.get("dispositions", {}).keys()
    if not bodies:
        return None
    last = bodies[-1]
    for body in bodies:
        if (body["basis_hash"], body["candidate_hash"]) != (basis["hash"], basis["candidate_hash"]):
            return None
        reported = [r["criterion_id"] for r in body["coverage"]]
        unknown = set(reported) - set(ids)
        if len(reported) != len(set(reported)) or len(unknown) > len(deferred.keys() - set(reported)):
            return None
        blockers = {f["criterion_id"] for f in body["findings"] if f["kind"] != "advisory"}
        if last["approved"] and not body["approved"]:
            # A later approval must account for every prior rejection with a verified disposition.
            if not blockers or any(digest(f) not in current.get("dispositions", {}) for f in body["findings"]
                                   if f["kind"] != "advisory"):
                return None
        for r in body["coverage"]:
            if r["status"] in {"unverified", "violated"} and r["criterion_id"] not in blockers:
                return None
            if r["criterion_id"] in unknown | missing and (
                    r["status"] != "later_stage" or r["evidence_refs"] != ["requirements"]):
                return None
        if any(f["criterion_id"] not in ids or digest(f) not in accounted for f in body["findings"]):
            return None
        for row in body.get("visual_assessment") or []:
            if not set(row["criterion_ids"]) <= set(ids):
                return None
            if row["judgment"] in {"requirement_defect", "not_observable"}:
                kept = current["visuals"][row["dimension"]]
                if (kept["judgment"], kept["criterion_ids"]) != (row["judgment"], row["criterion_ids"]):
                    return None
    for cid in missing:
        items[cid] = {"coverage": deferred_coverage(cid, deferred[cid]), "findings": []}
    full = {"basis_hash": basis["hash"], "candidate_hash": basis["candidate_hash"],
            "approved": last["approved"], "summary": last["summary"], "findings": findings,
            "coverage": [items[cid]["coverage"] for cid in ids],
            "visual_assessment": [current["visuals"][dim] for dim in DIMENSIONS]}
    try:
        review = validate_review(full, basis, request["prototype_requirement_source"])
    except InvalidPrototypeReview:
        return None
    return items, review


def _scheduled_receipts(source, key, current, provider, work_hash, db, get, parent_guards):
    engine, rid = source.engine, source.run
    child = _child(key, current)
    guards = {"invocation/" + child: get("invocation/" + child),
              "provider-result/" + child: get("provider-result/" + child)}
    if any(v is not None for v in guards.values()):
        return None  # The normal intake must consume an already committed contribution.
    prefix = "infra/" + child + "/"
    registered = set(engine.store.checkpoint_keys_db(db, rid, prefix=prefix))
    if registered - {prefix + provider}:
        raise StateConflict("原型补审存在其他调用记录。")
    for name in engine.config.load().providers:
        claim_key = "infra/" + child + "/" + name
        guards[claim_key] = get(claim_key)
    if not registered and db.execute(
            "SELECT 1 FROM events WHERE run_id=? AND kind='agent.started' AND json_extract(data,'$.operation')=? LIMIT 1",
            (rid, child)).fetchone():
        raise StateConflict("原型补审派发记录缺失。")
    if guards["infra/" + child + "/" + provider] is not None:
        # Account for the settled attempt without consuming its rejected output or retrying it.
        with completion_dispatch.receipt_boundary(engine.store, rid, child, provider):
            _, attempt = ordinary._rejected_transport(
                replace(source, operation=child, request=_request(source, current), schema=PrototypePart),
                engine.agent, db, get, guards, digest([child, source.access.input_seal]), work_hash,
                rejection_phases=("terminal_validation", "structured_response", "response_schema_validation"))
            fact = engine.artifacts.json(guards["provider-failure/" + attempt])
            if fact.get("decoder_error_present") is not False or fact.get("tool_errors_truncated"):
                raise StateConflict("原型补审失败记录不完整。")
    observations = {**current["observations"], **{name: digest(v) for name, v in guards.items()}}
    attempts = {name.split("/", 1)[1] for name in parent_guards.keys() | observations.keys()
                if name.startswith(("provider-cleanup/", "provider-failure/"))}
    for attempt in attempts:
        if db.execute(
                "SELECT 1 FROM events WHERE run_id=? AND kind='review.materials_invalid' "
                "AND json_extract(data,'$.attempt')=? LIMIT 1", (rid, attempt)).fetchone():
            raise StateConflict("原型审查材料的完整性校验未通过。")

    return observations


def complete_scheduled(source, key, current, binding, validations, parent_guards):
    request = source.request
    basis = request["prototype_review_basis"]
    missing = {r["id"] for r in basis["criteria"]} - current["items"].keys()
    if (current.get("result") or not missing or not missing <= scheduled_deferrals(basis).keys()
            or missing.intersection(current["errors"]) or set(current.get("visuals", {})) != set(DIMENSIONS)
            or current["disputed"].keys() != current.get("dispositions", {}).keys()):
        return None
    engine, rid = source.engine, source.run
    bodies = rejected_responses(engine, request, validations)
    if not bodies or len(bodies) != len(validations):
        return None
    replay = _initial_state(request, binding, bodies, with_visual_feedback="visual_feedback" in current)
    if "disposition_feedback" in current:
        replay["disposition_feedback"] = {}
    provider = engine.config.load().active_provider
    work_hash = tree_hash(source.work)
    with engine.store.connect() as db:
        db.execute("BEGIN")

        def get(name):
            return engine.store.checkpoint_get_db(db, rid, name)

        while replay["round"] < current["round"] and not replay.get("result") and not replay.get("stopped"):
            previous = _round(source, key, replay, parent_guards, engine.authority.identity(rid))
            wire = previous.context
            retained = _retained_round(source, previous.operation, wire, work_hash, db, get)
            if retained is None:
                seen = completion_dispatch.rejected_round(previous, db, get, provider, work_hash)
                part = None
                seen = {name: digest(v) for name, v in seen.items()}
            else:
                part, seen = retained
                pending = wire["prototype_review_completion"]
                if (any(r.criterion_id not in pending["pending_criterion_ids"] for r in [*part.coverage, *part.findings])
                        or not {f.criterion_id for f in part.findings} <= {r.criterion_id for r in part.coverage}
                        or any(r.dimension not in pending.get("pending_dimensions", DIMENSIONS) for r in part.visual_assessment)):
                    return None
                bodies.append(part.model_dump())
            replay = evaluate(request, replay, wire, part, seen)
        if replay != current:
            return None
        candidate = _scheduled_review(request, current, bodies, missing)
        if candidate is None:
            return None

        observations = _scheduled_receipts(source, key, current, provider, work_hash, db, get, parent_guards)
        if observations is None:
            return None

    items, review = candidate
    progress = completion.advance_progress(current, items)
    return {**current, **progress, "items": items, "observations": observations, "stopped": None,
            "scheduled_deferrals": sorted(missing), "result": review.model_dump()}


async def resume(engine, rid, operation, request, schema, work, access, rejection_key, rejection):
    store = engine.store
    source = ordinary._Source(engine, rid, operation, request, schema, work, access, rejection_key,
                              rejection, "completion", stage="review")
    basis = request["prototype_review_basis"]
    ids = [row["id"] for row in basis["criteria"]]
    key = "prototype-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    state = store.get(rid, key)
    binding = {"version": 1, "basis": basis["hash"], "rejection": digest(rejection),
               **progress_binding(engine, rid, "review", state)}
    def evidence():
        rows = {}
        with store.connect() as db:
            db.execute("BEGIN")
            def get(name):
                return store.checkpoint_get_db(db, rid, name)
            validations, authority = original(source, db, get, rows)
            if authority != engine.authority.identity(rid):
                raise StateConflict("Prototype review sources changed")
        return validations, {name: digest(value) for name, value in rows.items()}

    authority = engine.authority.identity(rid)
    validations, parent_guards = evidence()
    if state is None:
        if not engine.config.load().automation.enabled:
            raise completion.ReviewCompletionStopped("原型需补审，当前已关闭自动补审。")
        state = initial_state(engine, request, binding, validations, with_visual_feedback=True)
        state["disposition_feedback"] = {}
        completion.save(store, rid, key, None, state, stage="prototype", total=len(ids), guards=parent_guards, authority=authority)

    def prepare(current):
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if evidence()[1] != parent_guards:
            raise StateConflict("Prototype review receipts changed")
        if (store.get(rid, key) != current or store.get(rid, 'control/cancel') or any(current.get(k) != v for k, v in binding.items())
                or any(digest(store.get(rid, k)) != v for k, v in current["observations"].items())):
            raise StateConflict("Prototype completion lost its frozen evidence or automation setting")
        if not current.get("result") and not engine.config.load().automation.enabled:
            raise completion.ReviewCompletionStopped("原型补审进度已保存，当前已关闭自动补审。")
        if completed := complete_scheduled(source, key, current, binding, validations, parent_guards):
            completed["result"] = engine.artifacts.put(completed["result"], "completed_prototype_review")
            checkpoint(current, completed)
            return completed
        if repaired := replay_first_round(source, key, current, binding, validations):
            repaired["result"] = engine.artifacts.put(repaired["result"], "completed_prototype_review")
            checkpoint(current, repaired)
            return repaired
        for retry in (retry_legacy_dispositions, retry_legacy_visuals):
            if updated := retry(source, key, current, binding, validations):
                checkpoint(current, updated, unused_operation=_child(key, current))
                return updated
        return current

    def publish(current):
        result = validate_review(engine.artifacts.json(current["result"]), basis, request["prototype_requirement_source"])
        from .issues import IssueLedger
        from .plan_review_recovery import PlanReviewRecovery
        engine.authority.record(rid, result, request, operation)
        IssueLedger(store, engine.artifacts).record(rid, PlanReviewRecovery(engine).issue_scope(rid, operation),
                                                   result, request, replaying=True)
        return result

    async def step(current):
        round_ = _round(source, key, current, parent_guards, authority)
        part, seen = await completion_dispatch.run_round(round_)
        if part is not None:
            part = normalize_observations(part, request)
        updated = evaluate(request, current, round_.context, part, seen)
        if updated.get("result"):
            updated["result"] = engine.artifacts.put(updated["result"], "completed_prototype_review")
        return updated

    def checkpoint(previous, updated, *, unused_operation=None):
        completion.save(store, rid, key, previous, updated, stage="prototype", total=len(ids),
                        guards={**parent_guards, **updated["observations"]}, authority=authority,
                        unused_operation=unused_operation)

    return await completion.drive(state, prepare=prepare, step=step, publish=publish, checkpoint=checkpoint,
                                  stopped=lambda s: completion.ReviewCompletionStopped(s["stopped"]))
