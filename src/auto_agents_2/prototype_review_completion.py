"""Targeted, read-only completion of an ordinary sealed prototype review."""
from collections import defaultdict
from contextvars import ContextVar
from dataclasses import replace

from pydantic import Field

from . import ordinary_coverage_recovery as ordinary
from . import review_completion as completion
from .faults import StateConflict
from .errors import InvalidStructuredResponse
from .models import Record
from .prototype_review import (InvalidPrototypeReview, PrototypeCoverage, PrototypeFinding,
                               PrototypeReview, VisualAssessment, validate_review)
from .util import digest

_CURRENT = ContextVar("prototype_review_completion", default=None)


class Disposition(Record):
    finding_hash: str
    criterion_id: str
    reason: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)


class PrototypePart(Record):
    basis_hash: str
    candidate_hash: str
    coverage: list[PrototypeCoverage]
    findings: list[PrototypeFinding]
    dispositions: list[Disposition]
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
    data = get("workspace-candidate/" + source.access.candidate.id)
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


def _request(source, state):
    basis = source.request["prototype_review_basis"]
    return {**source.request, "prototype_review_completion": {
        "pending_criterion_ids": [c["id"] for c in basis["criteria"] if c["id"] not in state["items"]],
        "retained_items": state["items"], "review_errors": state["errors"],
        "prior_findings": {k: v for k, v in state["disputed"].items() if k not in state.get("dispositions", {})},
        "instruction": "Return only pending coverage rows and their findings. Cite actual candidate/browser observations "
        "for current criteria. Resolve each prior finding by its hash: identify the exact eligible criterion or explain "
        "its withdrawal/deferral with evidence (empty criterion_id). Preserve later obligations. Return all four visual "
        "assessments and the overall verdict consistent with retained and new items."}}


def _child(key, state):
    return key + "/round/" + str(state["round"])


def owner(router, db, get, rows, stage, context, schema, work, run, operation, access, data):
    registration = _CURRENT.get()
    if registration is None:
        return None
    source, key, state = registration
    if (source.engine.agent is not router or (stage, work, run, operation, access, schema) !=
            ("review", source.work, source.run, _child(key, state), source.access, PrototypePart)
            or get(key) != state or state.get("stopped") or not router.config.load().automation.enabled
            or context != _request(source, state)
            or state["selection"] != router.config.resolve_ordinary("review")["fingerprint"]
            or any(digest(get(k)) != v for k, v in state["observations"].items())):
        raise StateConflict("Prototype supplement lost its exact read-only inputs")
    _, authority = original(source, db, get, rows)
    rows.update({key: state, **{k: get(k) for k in state["observations"]}})
    return key, digest([operation, access.input_seal]), authority


async def resume(engine, rid, operation, request, schema, work, access, rejection_key, rejection):
    from .workspace import tree_hash
    store = engine.store
    source = ordinary._Source(engine, rid, operation, request, schema, work, access, rejection_key,
                              rejection, "completion", stage="review")
    basis = request["prototype_review_basis"]
    ids = [row["id"] for row in basis["criteria"]]
    key = "prototype-review-completion/" + rejection_key.rsplit("/", 1)[-1]
    binding = {"version": 1, "basis": basis["hash"], "rejection": digest(rejection),
               "selection": engine.config.resolve_ordinary("review")["fingerprint"]}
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

    validations, parent_guards = evidence()
    state = store.get(rid, key)
    if state is None:
        if not engine.config.load().automation.enabled:
            raise completion.ReviewCompletionStopped("原型需补审，当前已关闭自动补审。")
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
        items, errors, disputed = seed(request, responses)
        state = {**binding, "round": 1, "items": items, "errors": errors, "disputed": disputed,
                 "observations": {}, "no_progress": 0}
        completion.save(store, rid, key, None, state, stage="prototype", total=len(ids), guards=parent_guards)

    def prepare(current):
        engine.authoring.candidates.verify_seal(access.candidate, access.input_seal)
        if evidence()[1] != parent_guards:
            raise StateConflict("Prototype review receipts changed")
        if (store.get(rid, key) != current or store.get(rid, 'control/cancel') or any(current.get(k) != v for k, v in binding.items())
                or any(digest(store.get(rid, k)) != v for k, v in current["observations"].items())):
            raise StateConflict("Prototype completion lost its frozen evidence or automation setting")
        if not current.get("result") and not engine.config.load().automation.enabled:
            raise completion.ReviewCompletionStopped("原型补审进度已保存，当前已关闭自动补审。")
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
        context = _request(source, current)
        child = _child(key, current)
        claim = "infra/" + child + "/" + engine.config.load().active_provider
        invocation = "invocation/" + child
        part = None
        token = _CURRENT.set((source, key, current))
        try:
            if not store.get(rid, claim) or store.get(rid, invocation):
                try:
                    part = await engine._invoke_once("review", context, PrototypePart, work, rid, child, True,
                        workspace_access=access, interactive_retry=False)
                except InvalidStructuredResponse:
                    pass
        finally:
            _CURRENT.reset(token)
        observations = dict(current["observations"])
        if part is None:
            rows = {}
            with store.connect() as db:
                db.execute("BEGIN")
                ordinary._rejected_transport(replace(source, operation=child, request=context, schema=PrototypePart),
                    engine.agent, db, lambda k: store.checkpoint_get_db(db, rid, k), rows,
                    digest([child, access.input_seal]), tree_hash(work))
            observations.update({k: digest(v) for k, v in rows.items()})
        else:
            receipt = store.get(rid, invocation)
            managed = receipt.get("provider_receipt", {})
            if (receipt.get("result") != part.model_dump() or managed.get("ordinary_transport", {}).get("logical_attempt")
                    != digest([child, access.input_seal])):
                raise StateConflict("Prototype supplement lost its managed completion")
            for slot in (claim, invocation, "provider-result/" + child, "provider-cleanup/" + managed["attempt"]):
                observations[slot] = digest(store.get(rid, slot))
        pending = context["prototype_review_completion"]["pending_criterion_ids"]
        if part and (part.basis_hash != basis["hash"] or part.candidate_hash != basis["candidate_hash"]
                     or any(f.criterion_id not in pending for f in part.findings)
                     or any(c.criterion_id not in pending for c in part.coverage)
                     or not {f.criterion_id for f in part.findings} <= {c.criterion_id for c in part.coverage}):
            part = None
        added, errors = collect(part.model_dump(), request, pending) if part else ({}, {})
        items = {**current["items"], **added}
        dispositions = dict(current.get("dispositions", {}))
        findings = [f for cid in ids if cid in items for f in items[cid]["findings"]]
        if part:
            asked = context["prototype_review_completion"]["prior_findings"]
            hashes = [d.finding_hash for d in part.dispositions]
            for disposition in part.dispositions:
                key_hash = disposition.finding_hash
                if key_hash not in asked or hashes.count(key_hash) != 1:
                    continue
                refs = set(disposition.evidence_refs)
                old_id = asked[key_hash]["criterion_id"]
                targets = {old_id}
                if old_id.startswith("requirement:"):
                    requirement = old_id.split(":", 2)[-1]
                    targets.update(c["id"] for c in basis["criteria"] if not c.get("later")
                                   and (c.get("clause") or {}).get("requirement_id") == requirement)
                target = disposition.criterion_id
                if (disposition.reason.strip() and refs <= basis["evidence_refs"].keys()
                        and refs.intersection({"browser", "candidate"})
                        and ("browser" not in refs or basis["browser_available"])
                        and (not target or target in targets and any(
                            f["criterion_id"] == target and f["kind"] != "advisory" for f in findings))):
                    dispositions[key_hash] = disposition.model_dump()
        progress = completion.advance_progress(current, items, closed=dispositions)
        updated = {**current, **progress, "round": current["round"] + 1,
                   "items": items, "observations": observations, "dispositions": dispositions,
                   "errors": {**current["errors"], **errors}}
        if part and set(items) == set(ids):
            if dispositions.keys() == current["disputed"].keys():
                full = {**part.model_dump(exclude={"dispositions"}), "findings": findings,
                        "coverage": [items[cid]["coverage"] for cid in ids]}
                try:
                    result = validate_review(full, basis, request["prototype_requirement_source"])
                except InvalidPrototypeReview as exc:
                    updated["errors"]["overall"] = exc.details["code"]
                else:
                    updated["result"] = engine.artifacts.put(result.model_dump(), "completed_prototype_review")
            else:
                updated["errors"]["overall"] = "resolve_each_prior_finding_with_evidence"
        if not updated.get("result") and completion.stalled(updated):
            updated["stopped"] = "原型补审连续两轮无进展，进度已保存。"
        return updated

    def checkpoint(previous, updated):
        completion.save(store, rid, key, previous, updated, stage="prototype", total=len(ids), guards={**parent_guards, **updated["observations"]})

    return await completion.drive(state, prepare=prepare, step=step, publish=publish, checkpoint=checkpoint,
                                  stopped=lambda s: completion.ReviewCompletionStopped(s["stopped"]))
