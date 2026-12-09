"""Progress and repair scope for independent reviews of unaccepted plans."""
from .contract_reentry import catalogue
from .errors import AA2Error, PlanRepairStopped, RecoveryPathExhausted
from .faults import StateConflict
from .plan_review_completion import INVOCATION
from .review_authority import validate_review
from .util import digest

CONTEXT = "controller_plan_repair"
ROOT = "recovery/initial-plan-repair/"
_NO_PROGRESS = 2
_GLOBAL = {"final_checks", "runtime_prepare", "runtime_probes", "preview", "environment_file", "requirements_file"}


def _generation(engine, run):
    return engine.store.run(run)["data"].get("replans", 0)


def _receipt(engine, run, invocation):
    """Read a complete independent result, never a partial completion row."""
    key = invocation.get("plan_review_completion")
    raw = invocation.get("result") or {}
    if not key or not raw:
        return None
    state = engine.store.get(run, key) or {}
    proof = engine.authority.receipt(run, raw)
    if (key != "plan-review-completion/" + str(invocation.get("identity"))
            or state.get("generation") != invocation.get("generation")
            or state.get("result") != invocation.get("artifact") or proof["operation"] != "plan-review"
            or proof["basis"]["scope"] != "plan" or not invocation.get("candidate_seal")):
        raise StateConflict("Plan repair lost its exact completed review")
    return proof


def current_review(engine, run, raw=None):
    store = engine.store
    if store.get(run, "plan") or store.get(run, "delivery/journal"):
        return None
    invocation = store.get(run, INVOCATION) or {}
    if (not invocation.get("plan_review_completion") or invocation.get("generation") != _generation(engine, run)
            or raw is not None and raw != invocation.get("result")):
        return None
    proof = _receipt(engine, run, invocation)
    if proof is None:
        return None
    candidate = store.get(run, "candidate/plan") or {}
    if (candidate.get("integrated") or candidate.get("delivery_design_reentry")
            or candidate.get("metadata") != proof.get("owned_candidate")
            or (candidate.get("candidate") or {}).get("seal") != invocation["candidate_seal"]
            or proof["basis"]["source_identity"] != engine.authority.identity(run)):
        raise StateConflict("Plan repair candidate or upstream authority changed")
    return proof


def _slot(field, task="", index=0):
    return f"slot:{field}:{task}:{index}"


def _row_slot(row):
    target = row.get("contract_target")
    if target:
        return _slot(target["target"], target["task_id"], target["index"])
    return _slot(row["field"], row["entity"], row["index"])


def _criteria(proof):
    basis, candidate = proof["basis"], proof["owned_candidate"]
    # A replacement value keeps the obligation's locator, while raw review
    # IDs and the plan's full content hash still bind each physical review.
    revision = basis.get("revision") or {}
    current = catalogue("plan", candidate)
    entries = {}
    for row in basis["criteria"]:
        ident = row["id"]
        entry = (revision.get("new") or {}).get(ident.removeprefix("revision:new:"))
        if entry is None:
            entry = (revision.get("old") or {}).get(ident.removeprefix("revision:old:"))
            if entry and entry["id"] not in current:
                # An absent old slot cannot be closed by the old clause alone.
                continue
        entries[ident] = _row_slot(entry) if entry else ident
    return entries


def _content(candidate):
    return digest([{k: v for k, v in candidate.items() if k not in {"document_refs", "summary"}},
                   [(row["path"], row["object"]) for row in candidate.get("document_refs", [])]])


def assess(proof):
    raw, basis, candidate = (proof[k] for k in ("review", "basis", "owned_candidate"))
    validation = validate_review(raw, basis)
    blocking = [row for row in validation.findings if row.kind != "advisory"]
    if raw["approved"] or not blocking or basis["unsupported"] or any(row.owner != "plan" for row in blocking):
        return None
    criteria = _criteria(proof)
    checked, failed = set(), set()
    for row in validation.coverage:
        identity = criteria.get(row.criterion_id)
        if identity:
            (checked if row.status == "satisfied" else failed).add(identity)

    targets, tasks, globals_, requirements = set(), set(), set(), set()
    for row in blocking:
        source = basis["sources"].get(row.method_source, {})
        target = source.get("contract_target")
        identity = (_slot(target["target"], target["task_id"], target["index"]) if target
                    else criteria.get(row.criterion_id, row.criterion_id))
        targets.add(identity)
        if identity.startswith("slot:"):
            _, field, task, _ = identity.split(":", 3)
            if task:
                tasks.add(task)
            elif field in _GLOBAL:
                globals_.add(field)
        if row.criterion_id.startswith("requirement:"):
            requirements.add(row.criterion_id.split(":", 1)[1])
        if target and target["target"] == "runtime_prepare":
            # Preparation is shared by the declared consumers. Moving its
            # producer may change those tasks' owned paths or prerequisites.
            tasks.update(t["id"] for t in candidate["tasks"])
    explicit_tasks = set(tasks)
    for requirement in requirements:
        related = {t["id"] for t in candidate["tasks"] if requirement in t["requirement_ids"]}
        tasks.update(related & explicit_tasks or related)
    tasks &= {task["id"] for task in candidate["tasks"]}
    return {"verified": sorted(checked - failed - targets), "blocked": sorted(targets),
            "content": _content(candidate), "tasks": sorted(tasks), "global_fields": sorted(globals_),
            "findings": [raw["findings"][row.finding_index] for row in blocking]}


def _basis(proof):
    basis = proof["basis"]
    return digest([basis["source_identity"], basis.get("capability_hash"), basis.get("correction_facts")])


def _prior_review(engine, run, generation):
    prefix = INVOCATION + "/history/"
    with engine.store.connect() as db:
        keys = engine.store.checkpoint_keys_db(db, run, prefix=prefix)
    for key in keys:
        invocation = engine.store.get(run, key) or {}
        if invocation.get("generation") == generation:
            if key != prefix + digest(invocation):
                raise StateConflict("Plan repair history does not match its review receipt")
            return _receipt(engine, run, invocation)


def _advance(previous, observation):
    verified = set(observation["verified"])
    best = set(previous["verified"]) | set(previous.get("best", []))
    closed = set(previous["blocked"]) & verified - best
    regression = best - verified
    improved = bool(closed and not regression and observation["content"] != previous["content"])
    return {**observation, "closed": sorted(closed), "regression": sorted(regression),
            "best": sorted(best | verified), "no_progress": 0 if improved else previous.get("no_progress", 0) + 1}


def _key(generation):
    return ROOT + str(generation)


def record_admission_rejection(engine, run, review, reason):
    if current_review(engine, run, review.model_dump()) is not None:
        engine.store.checkpoint(run, _key(_generation(engine, run)) + "/admission",
                                {"review": digest(review.model_dump()), "reason": reason})


def rejected_candidate(engine, run, pending, reason):
    from .engine import Replan

    if scope := pending["request"].get(CONTEXT):
        engine.store.checkpoint(run, _key(_generation(engine, run)) + "/authoring",
                                {"scope": digest(scope), "candidate": pending["candidate"], "reason": reason})
    return Replan("plan", reason)


def _author_rejection(engine, run, generation, reason):
    store = engine.store
    rejected = store.get(run, _key(generation) + "/authoring")
    if not rejected or rejected["reason"] != reason:
        return None
    pending = store.get(run, "candidate/plan") or {}
    scope = pending.get("request", {}).get(CONTEXT)
    predecessor = store.get(run, _key(generation - 1))
    if (not scope or not predecessor or rejected["scope"] != digest(scope)
            or rejected["candidate"] != pending.get("candidate") or scope["review"] != predecessor["review"]):
        raise StateConflict("Rejected plan repair lost its exact source or scope")
    return {**predecessor, "generation": generation, "reason": reason, "closed": [],
            "regression": [], "no_progress": predecessor["no_progress"] + 1}


def evaluate(engine, run, pending, correction):
    """Authorize only a controller-bound plan repair with independently reviewed targets."""
    if pending["stage"] != "plan" or not engine.config.load().automation.enabled:
        return None
    store, generation = engine.store, pending["generation"]
    if generation != _generation(engine, run):
        raise StateConflict("Plan repair generation changed")
    key = _key(generation)
    author_rejection = _author_rejection(engine, run, generation, pending["reason"])
    if author_rejection:
        identity = {k: author_rejection[k] for k in ("generation", "binding", "review", "reason")}
    else:
        proof = current_review(engine, run)
        if proof is None:
            return None
        review_hash = digest(proof["review"])
        review_key = "authority/reviews/" + review_hash
        if not (correction.get("review_key") == review_key and correction.get("reason") == pending["reason"]
                or store.get(run, key + "/admission") == {"review": review_hash, "reason": pending["reason"]}):
            return None
        observation = assess(proof)
        if observation is None:
            return None
        identity = {"generation": generation, "binding": _basis(proof), "review": review_key, "reason": pending["reason"]}
    record = store.get(run, key)
    if record is not None:
        if any(record.get(k) != v for k, v in identity.items()):
            raise StateConflict("Plan repair already recorded a different observation for this generation")
    elif author_rejection:
        record = author_rejection
        store.checkpoint(run, key, record)
    else:
        binding = identity["binding"]
        previous = store.get(run, _key(generation - 1))
        if previous is not None and previous.get("binding") != binding:
            previous = None
        if previous is None:
            historical = _prior_review(engine, run, generation - 1)
            if historical and _basis(historical) == binding:
                previous = assess(historical)
        measured = (_advance(previous, observation) if previous is not None else
                    {**observation, "best": observation["verified"], "closed": [], "regression": [], "no_progress": 0})
        record = {**identity, **measured}
        store.checkpoint(run, key, record)
    if record["no_progress"] >= _NO_PROGRESS:
        raise PlanRepairStopped({"plan": {"evidence": key}})
    if not (record["tasks"] or record["global_fields"]):
        raise RecoveryPathExhausted({"plan": {"evidence": key}}, "规划审查未给出可定位的修订范围，已保存审查记录。")
    return record


def author_context(engine, run):
    store, generation = engine.store, _generation(engine, run)
    record = store.get(run, _key(generation - 1))
    feedback = store.get(run, "replan_feedback") or {}
    if not record or feedback.get("stage") != "plan" or feedback.get("reason") != record["reason"]:
        return {}
    previous_gate = (store.get(run, f"recovery/gate-history/{generation - 1}") or {}).get("pending") or {}
    if (previous_gate.get("stage") != "plan" or previous_gate.get("generation") != record["generation"]
            or previous_gate.get("reason") != record["reason"] or previous_gate.get("granted") is not True):
        raise StateConflict("Plan repair lost its authorized stage return")
    proof = store.get(run, record["review"]) or {}
    candidate = proof.get("owned_candidate")
    if (not candidate or _basis(proof) != record["binding"]
            or record["review"] != "authority/reviews/" + digest(proof.get("review"))):
        raise StateConflict("Plan repair lost the reviewed source candidate")
    validate_review(proof["review"], proof["basis"])
    return {CONTEXT: {"previous_plan": candidate, "findings": record["findings"],
                      "tasks": record["tasks"], "global_fields": record["global_fields"],
                      "review": record["review"]}}


def validate_scope(scope, candidate):
    if not scope:
        return
    previous = scope["previous_plan"]
    tasks = set(scope["tasks"])
    mutable = {"summary", "repair_account", "document_refs", "tasks", "evidence_contract", *scope["global_fields"]}
    if any(candidate.get(key) != value for key, value in previous.items() if key not in mutable):
        raise AA2Error("规划修订修改了范围外的全局条款")
    if [task["id"] for task in candidate["tasks"]] != [task["id"] for task in previous["tasks"]]:
        raise AA2Error("局部规划修订必须保留任务和顺序")
    for before, after in zip(previous["tasks"], candidate["tasks"], strict=True):
        if before["id"] not in tasks and before != after:
            raise AA2Error("规划修订修改了范围外的任务")
        if any(before[key] != after[key] for key in ("origin_id", "requirement_ids")):
            raise AA2Error("规划修订改变了既有任务血缘或需求")

    def protected(plan):
        evidence = plan.get("evidence_contract") or {}
        return {**evidence, "obligations": [row for row in evidence.get("obligations", [])
                                           if row["task_id"] not in tasks and row["target"] not in mutable - {"tasks"}]}

    if protected(previous) != protected(candidate):
        raise AA2Error("规划修订改变了范围外的证据义务")
