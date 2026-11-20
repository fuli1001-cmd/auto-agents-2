"""Freeze an unaccepted final source separately from a plan author's baseline.

This reservation is not plan activation, task acceptance, a writer reservation or
permission to reuse a rejected joint owner. Later consumers must account for the
accepted plan's own Git handoff before deriving a task continuation.
"""
from pathlib import Path

from .candidate_workspace import CandidateRef, source_identity_scope
from .faults import StateConflict
from .plan_candidates import UPSTREAM
from .recovery import FailureRecord, RecoveryDecision
from .review_authority import source_identity
from .util import digest
from .workspace import git, tree_hash

PREFIX = "candidate/final-plan-transition/"


def _authority_at(store, db, rid):
    return source_identity(lambda name: store._submitted_answers(db, rid)
        if name == "authority/submitted-answers" else store.checkpoint_get_db(db, rid, name))


def _checked_source(store, rid, record):
    from .candidate_workspace import CandidateWorkspace
    from .store import Store
    ref = CandidateRef.model_validate(record["snapshot"]["candidate"])
    candidates = CandidateWorkspace(Store(store.root.parent, readonly=True), None)
    data = candidates.execution_state(ref)
    candidates.verify_seal(ref, ref.seal)
    if data != record["guards"]["workspace-candidate/" + ref.id] or data.get("acceptance"):
        raise StateConflict("Final plan transition child no longer matches its unaccepted input")


def validate_activation(store, rid, journal, get):
    binding = journal.get("final_source_input")
    if binding is None:
        return
    from .artifacts import ArtifactStore
    key = binding["owner"]
    record = get(key)
    prepared = get(key + "/plan")
    if (not record or not prepared or record.get("phase") != "input_frozen"
            or binding != {"owner": key, "input_hash": digest(record), "snapshot": record["snapshot"]}
            or prepared.get("input_hash") != digest(record)
            or journal.get("output_protocol") != "workspace-files-v1"):
        raise StateConflict("Plan activation lacks its frozen final-source preparation")
    original = {**journal, "phase": "prepared"}
    original.pop("handoff_completed", None)
    if digest(original) != prepared["journal_hash"]:
        raise StateConflict("Final plan journal changed after independent preparation")
    if journal["phase"] == "activated":
        activation = get(key + "/activation")
        handoff = get(key + "/handoff")
        expected = handoff["postimages"] if handoff else activation["postimages"] if activation else {}
        if (not activation or activation.get("input_hash") != digest(record)
                or activation.get("preparation") != prepared
                or handoff and handoff.get("activation_hash") != digest(activation)
                or any(get(name) != value for name, value in expected.items())
                or source_identity(get) != activation["authority_sources"]):
            raise StateConflict("Final plan activation lost its exact own postimages")
    elif (any(get(name) != value for name, value in record["guards"].items())
          or source_identity(get) != record["authority_sources"]):
        raise StateConflict("Final source or authority changed before plan activation")
    views = ArtifactStore(store.root, readonly=True).json(journal["final_source_review"])
    review = get("authority/reviews/" + digest(journal["review"])) or {}
    if (views.get("final_source", {}).get("state") != record["snapshot"]
            or review.get("basis", {}).get("observations", {}).get("retained_candidates") != digest(views)):
        raise StateConflict("Final plan activation lost its independent child-source review")
    _checked_source(store, rid, record)


def record_activation(store, db, rid, journal):
    binding = journal.get("final_source_input")
    if binding is None:
        return
    key = binding["owner"]
    def get(name):
        return (store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                else store.checkpoint_get_db(db, rid, name))
    record, prepared = get(key), get(key + "/plan")
    if get(key + "/activation") is not None:
        raise StateConflict("Final plan activation already has a consumer result")
    # These are only this transaction's actual activation postimages, not a
    # refresh of the original input. The failed source and old permit stay intact.
    value = {"version": 1, "phase": "activated", "input_hash": digest(record),
             "preparation": prepared, "postimages": {name: get(name) for name in record["guards"]},
             "authority_sources": source_identity(get)}
    store._put(db, rid, key + "/activation", value)


def activate(engine, rid, key):
    """Normal plan activation and journaled handoff; no task/final acceptance."""
    from .plan_candidates import finish_handoff, validate_integrated_source
    record = engine.store.get(rid, key)
    prepared = engine.store.get(rid, key + "/plan")
    if not prepared or prepared.get("input_hash") != digest(record):
        raise StateConflict("Final plan handoff has no fixed prepared journal")
    if engine.store.get(rid, key + "/activation") is None:
        require_input(engine, rid, key, record)
        engine.store.activate_plan_patch(rid, prepared["journal"].removeprefix("plan_revision/journal/"))
    journal = engine.store.get(rid, prepared["journal"])
    validate_activation(engine.store, rid, journal, lambda name: engine.store.authority_get(rid, name))
    finish_handoff(engine.store, rid, Path(record["integration"]))
    journal = engine.store.get(rid, prepared["journal"])
    validate_activation(engine.store, rid, journal, lambda name: engine.store.authority_get(rid, name))
    if not journal.get("handoff_completed"):
        raise StateConflict("Final plan continuation must await its exact completed Git handoff")
    validate_integrated_source(engine.store, rid, journal, Path(record["integration"]))
    return engine.store.get(rid, key + "/activation")


def complete_plan(engine, rid, key):
    activation = activate(engine, rid, key)
    saved = engine.store.get(rid, key + "/handoff")
    if saved is not None:
        return saved
    record = engine.store.get(rid, key)
    active = activation["postimages"]["recovery/active"]
    failure = FailureRecord.model_validate(active["failure"])
    next_active = {**active, "patch_permit": record["permit"]}
    transition = engine.authority.patch_transition(rid, next_active, failure)
    revision = engine.store.get(rid, "plan_revision/current")["revision"]
    updates = engine.recovery_policy.completion_updates(rid, record["permit"],
        {"status": "applied", "plan_revision": revision})
    updates["recovery/active"] = next_active
    pending = activation["preparation"]["replanning"]
    updates["replanning/pending"] = None
    postimages = {**activation["postimages"], **updates}
    handoff = {"version": 1, "phase": "completed", "activation_hash": digest(activation),
               "transition": transition, "commit": activation["preparation"]["commit"],
               "postimages": postimages, "authority_sources": activation["authority_sources"],
               "origin_state": engine.store.task_origin_state(rid),
               "baseline_hash": tree_hash(Path(record["integration"]))}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, key + "/handoff") is not None
                or engine.store.checkpoint_get_db(db, rid, key + "/activation") != activation
                or engine.store.checkpoint_get_db(db, rid, "replanning/pending") != pending
                or _authority_at(engine.store, db, rid) != activation["authority_sources"]
                or any(engine.store.checkpoint_get_db(db, rid, name) != expected
                       for name, expected in activation["postimages"].items())):
            raise StateConflict("Final plan completion changed after its owned handoff")
        _checked_source(engine.store, rid, record)
        from .plan_candidates import validate_integrated_source
        validate_integrated_source(engine.store, rid, engine.store.checkpoint_get_db(
            db, rid, activation["preparation"]["journal"]), Path(record["integration"]))
        if (git(Path(record["integration"]), "rev-parse", "HEAD") != handoff["commit"]
                or tree_hash(Path(record["integration"])) != handoff["baseline_hash"]):
            raise StateConflict("Final plan handoff postimage changed before completion")
        for name, value in {**updates, key + "/handoff": handoff}.items():
            engine.store._put(db, rid, name, value)
        if pending:
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=?",
                       (rid, f"replan-stalled/{pending['evaluation']}"))
    return handoff


def _require_followup_inputs(engine, rid, key, record, handoff, *, expected):
    if (engine.store.get(rid, key) != record or engine.store.get(rid, key + "/handoff") != handoff
            or any(engine.store.get(rid, name) != value for name, value in expected.items())
            or engine.authority.identity(rid) != handoff["authority_sources"]
            or engine.store.task_origin_state(rid) != handoff["origin_state"]
            or git(Path(record["integration"]), "rev-parse", "HEAD") != handoff["commit"]
            or tree_hash(Path(record["integration"])) != handoff["baseline_hash"]):
        raise StateConflict("Final plan follow-up source, authority, budget or integration changed")
    _checked_source(engine.store, rid, record)


async def reserve_followup(engine, rid, key):
    """Use the existing patch-followup policy, still without reserving a writer."""
    from .candidate_final_recovery import scope
    from .models import parse_plan
    record = engine.store.get(rid, key)
    saved = engine.store.get(rid, key + "/followup")
    if saved:
        handoff = engine.store.get(rid, key + "/handoff")
        _require_followup_inputs(engine, rid, key, record, handoff, expected=saved["postimages"])
        if saved["permit_record"]["action"]["action"] not in {"repair", "recheck"}:
            raise StateConflict("Unsupported final plan follow-up action")
        engine.recovery_policy.validate_consumption(rid, saved["permit"],
            expected={saved["permit_record"]["action"]["action"]})
        return saved
    intent = engine.store.get(rid, key + "/followup-intent")
    handoff = engine.store.get(rid, key + "/handoff") if intent else complete_plan(engine, rid, key)
    plan = parse_plan(engine.store.get(rid, "plan"))
    active = handoff["postimages"]["recovery/active"]
    failure = FailureRecord.model_validate(active["failure"])
    old_owner = record["guards"].get(record["joint_owner"], {})
    selected = old_owner.get("input", {}).get("tasks", [])
    if len(selected) != 1:
        raise StateConflict("Final plan follow-up currently requires one retained named writer")
    task = next((task for task in plan.tasks if task.id == selected[0]["id"]), None)
    if task is None or task.allowed_paths != selected[0]["allowed_paths"] or task.origin_id != selected[0]["origin_id"]:
        raise StateConflict("Final plan follow-up changed the retained named writer scope/origin")
    from .plan_revision import descendants
    journal = engine.store.get(rid, engine.store.get(rid, key + "/plan")["journal"])
    supported = descendants(plan, [task.id])
    if set(journal["affected"]) - supported or set(journal["reopen"]) - {task.id}:
        raise StateConflict("Final plan follow-up has unsupported affected/reopened task obligations; no additional writer was authorized")
    from .final_task_repair import require_retained_implementation
    for task_id in supported - {task.id}:
        dependent = next(row for row in plan.tasks if row.id == task_id)
        require_retained_implementation(engine, rid, dependent, record["guards"], handoff["postimages"])
    action = "repair" if task.id in journal["reopen"] else "recheck"
    decision = RecoveryDecision(failure_id=failure.id, action=action, task_ids=[task.id],
        budget_owner=failure.origin_id, budget_owners=[task.origin_id or task.id], evidence_refs=failure.evidence_refs,
        reason="Implement and independently verify the accepted local plan on the retained final source")
    cid = engine.recovery_policy.cycle_id(failure, active)
    permit_key = "recovery/permits/" + digest([cid, "patch-followup"])
    cycle_key = "recovery/cycles/" + cid
    expected_intent = {"version": 1, "handoff_hash": digest(handoff), "active": active,
                       "decision": decision.model_dump(), "permit": permit_key, "cycle": cycle_key}
    if intent is None:
        _require_followup_inputs(engine, rid, key, record, handoff, expected=handoff["postimages"])
        engine.store.checkpoint(rid, key + "/followup-intent", expected_intent)
        intent = expected_intent
    if intent != expected_intent:
        raise StateConflict("Final plan follow-up reservation differs from its original request")
    expected = dict(handoff["postimages"])
    prior = engine.store.get(rid, permit_key)
    next_cycle = {**expected[cycle_key], "phase": "reserved", "permits": [*expected[cycle_key]["permits"], permit_key]}
    if prior:
        expected[cycle_key] = next_cycle
    _require_followup_inputs(engine, rid, key, record, handoff, expected=expected)
    source = engine.artifacts.json(record["failure"])
    with scope(engine, source):
        choice, issued = await engine.recovery_policy.authorize(rid, failure, active,
            Path(record["snapshot"]["candidate"]["source"]), plan, decision,
            operation="patch-followup", established=True, candidates={action: decision})
    permit = engine.recovery_policy.validate_consumption(rid, issued, expected={action})
    if (issued != permit_key or choice != decision or not permit or permit.get("phase") != "reserved"
            or permit.get("outcome") or permit.get("source_hash") != record["snapshot"]["source_hash"]
            or permit.get("plan_hash") != digest(plan.model_dump())
            or permit.get("authority_transition") != handoff["transition"]):
        raise StateConflict("Final plan follow-up permit lost its failed-source/new-plan binding")
    expected[cycle_key] = next_cycle
    _require_followup_inputs(engine, rid, key, record, handoff, expected=expected)
    next_active = {**active, "permit": issued, "decision": choice.model_dump(), "actor": permit["actor"],
                   "final_plan_transition": key}
    result = {"version": 1, "phase": "reserved", "permit": issued, "permit_record": permit,
              "postimages": {**expected, issued: permit, "recovery/active": next_active}, "active": next_active}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, key + "/followup") is not None
                or engine.store.checkpoint_get_db(db, rid, key + "/followup-intent") != intent
                or engine.store.checkpoint_get_db(db, rid, issued) != permit
                or _authority_at(engine.store, db, rid) != handoff["authority_sources"]
                or any(engine.store.checkpoint_get_db(db, rid, name) != value for name, value in expected.items())):
            raise StateConflict("Final plan follow-up changed before consumer publication")
        _checked_source(engine.store, rid, record)
        engine.store._put(db, rid, "recovery/active", next_active)
        engine.store._put(db, rid, key + "/followup", result)
    return result


async def prepare_merge(engine, rid, key):
    """Derive M privately from the original unaccepted F and accepted plan tree."""
    from .candidate_workspace import CandidateSpec
    record = engine.store.get(rid, key)
    followup = await reserve_followup(engine, rid, key)
    handoff = engine.store.get(rid, key + "/handoff")
    _require_followup_inputs(engine, rid, key, record, handoff, expected=followup["postimages"])
    ref = CandidateRef.model_validate(record["snapshot"]["candidate"])
    candidates = engine.authoring.candidates
    snapshot_key = "candidate-recovery-snapshot/" + ref.id + "/" + ref.seal["hash"]
    saved = engine.store.get(rid, key + "/merge")
    snapshot = (engine.store.get(rid, snapshot_key) if saved
                else engine.workspaces.snapshot_candidate(candidates, ref))
    if not snapshot or snapshot.get("phase") != "completed" or snapshot.get("candidate") != ref.model_dump():
        raise StateConflict("Final plan merge lacks its completed unaccepted source snapshot")
    intent = {"version": 1, "phase": "started", "candidate": ref.model_dump(),
              "incoming": handoff["commit"], "snapshot": snapshot, "permit": followup["permit"],
              "followup_hash": digest(followup)}
    if saved is None:
        engine.store.checkpoint(rid, key + "/merge", intent)
        # Never use common_ancestor=True: F has not been accepted or integrated.
        merged = engine.workspaces.merge_candidate_trees(candidates, ref, snapshot, handoff["commit"])
    else:
        if {**{name: value for name, value in saved.items() if name != "initialization"}, "phase": "started"} != intent:
            raise StateConflict("Final plan merge inputs changed after reservation")
        if saved["phase"] == "completed":
            merged = saved["initialization"]
        elif saved["phase"] == "started":
            with engine.store.connect() as db:
                matches = [row for name in engine.store.checkpoint_keys_db(db, rid, prefix="candidate-baseline-merge/")
                           if (row := engine.store.checkpoint_get_db(db, rid, name)).get("candidate") == ref.model_dump()
                           and row.get("incoming") == handoff["commit"] and row.get("snapshot") == snapshot["commit"]]
            if len(matches) != 1:
                raise StateConflict("Final plan merge completion is unknown or ambiguous; do not repeat it")
            receipt = matches[0]["receipt"]
            merged = {**engine.artifacts.json(receipt), "receipt": receipt}
        else:
            raise StateConflict("Unknown final plan merge phase")
    if merged.get("ancestry") is not None or merged.get("conflicts"):
        raise StateConflict("Final plan merge needs its explicit conflict continuation; preserve the result")
    candidates.require_initialization(CandidateSpec.model_validate(candidates.record(ref)["spec"]),
        handoff["commit"], ref, merged)
    _require_followup_inputs(engine, rid, key, record, handoff, expected=followup["postimages"])
    completed = {**intent, "phase": "completed", "initialization": merged}
    if saved != completed:
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (engine.store.checkpoint_get_db(db, rid, key + "/merge") != intent
                    or any(engine.store.checkpoint_get_db(db, rid, name) != value
                           for name, value in followup["postimages"].items())
                    or _authority_at(engine.store, db, rid) != handoff["authority_sources"]):
                raise StateConflict("Final plan merge consumer changed before publication")
            _checked_source(engine.store, rid, record)
            engine.store._put(db, rid, key + "/merge", completed)
    return completed


async def reserve_joint(engine, rid, key):
    from .final_task_repair import owner
    from .models import parse_plan
    active = engine.store.get(rid, "recovery/active") or {}
    joint_key = owner(active)
    existing = engine.store.get(rid, joint_key) if joint_key else None
    if existing and existing.get("input", existing).get("plan_advance", {}).get("owner") == key:
        return joint_key, existing
    merged = await prepare_merge(engine, rid, key)
    record = engine.store.get(rid, key)
    handoff = engine.store.get(rid, key + "/handoff")
    followup = engine.store.get(rid, key + "/followup")
    active = followup["active"]
    joint_key = owner(active)
    plan = parse_plan(engine.store.get(rid, "plan"))
    selected = active["decision"]["task_ids"]
    advance = {"owner": key, "input_hash": digest(record), "handoff_hash": digest(handoff),
               "followup_hash": digest(followup), "merge_hash": digest(merged)}
    guards = {**followup["postimages"], **{name: engine.store.get(rid, name) for name in (
        key, key + "/plan", key + "/activation", key + "/handoff", key + "/followup", key + "/merge")}}
    frozen = {"version": 1, "phase": "input_frozen", "failure": record["failure"],
        "candidate": record["snapshot"]["candidate"], "source_hash": record["snapshot"]["source_hash"],
        "permit": followup["permit"], "tasks": [task.model_dump() for task in plan.tasks if task.id in selected],
        "guards": guards, "authority_sources": handoff["authority_sources"], "origin_state": handoff["origin_state"],
        "integration": record["integration"], "base": handoff["commit"], "baseline_hash": handoff["baseline_hash"],
        "documentation_input": record["guards"]["candidate/readme"], "plan_advance": advance,
        "inspection": followup["permit_record"]["action"]["action"] == "recheck",
        "initialization": merged["initialization"]}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, joint_key) is not None
                or any(engine.store.checkpoint_get_db(db, rid, name) != value for name, value in guards.items())
                or _authority_at(engine.store, db, rid) != handoff["authority_sources"]):
            raise StateConflict("Final plan successor input changed before joint reservation")
        _checked_source(engine.store, rid, record)
        engine.store._put(db, rid, joint_key, frozen)
    return joint_key, frozen


async def resume(engine, rid, key):
    from . import final_task_repair
    from .models import parse_plan
    await reserve_joint(engine, rid, key)
    return await final_task_repair.resume(engine, rid, engine.store.get(rid, "recovery/active"),
                                         parse_plan(engine.store.get(rid, "plan")))


def plan_input(engine, rid, key):
    record = engine.store.get(rid, key)
    ref = require_input(engine, rid, key, record or {})
    binding = {"owner": key, "input_hash": digest(record), "snapshot": record["snapshot"]}
    return binding, {"state": record["snapshot"], "project": engine.contexts.build(Path(ref.source)),
                     "meaning": "Unaccepted final candidate, including retained repair and documentation. "
                                "This is a read-only input; it is not an accepted task or plan-author write scope."}


async def prepare(engine, rid, active, plan, key, record):
    """Prepare and independently review the plan, without activating a consumer."""
    from .candidate_final_recovery import author_scope
    require_input(engine, rid, key, record)
    failure = FailureRecord.model_validate(active["failure"])
    with author_scope():
        ready = await engine.recovery._patch(rid, active, failure, plan, Path(record["integration"]),
            final_transition=key, defer_activation=True)
    if not ready:
        return None  # The scoped rejection consumer already preserved F and transferred ownership.
    require_input(engine, rid, key, record)
    journal_key = f"plan_revision/journal/{failure.id}/{active['attempt']}"
    journal = engine.store.get(rid, journal_key)
    binding, _ = plan_input(engine, rid, key)
    if (not journal or journal.get("phase") != "prepared" or journal.get("final_source_input") != binding
            or journal.get("output_protocol") != "workspace-files-v1"):
        raise StateConflict("Final plan preparation lost its independently reviewed input binding")
    from .review_authority import validate_journal_authority
    validate_journal_authority(journal, lambda name: engine.store.authority_get(rid, name))
    views = engine.artifacts.json(journal["final_source_review"])
    _, expected_view = plan_input(engine, rid, key)
    review = engine.authority.receipt(rid, journal["review"])
    if (views.get("final_source") != expected_view
            or review["basis"]["observations"].get("retained_candidates") != digest(views)):
        raise StateConflict("Final plan review did not bind its exact unaccepted child view")
    prepared = {"version": 1, "phase": "prepared", "input": key, "input_hash": digest(record),
                "journal": journal_key, "journal_hash": digest(journal), "candidate": journal["candidate"],
                "commit": journal["candidate_commit"], "replanning": engine.store.get(rid, "replanning/pending")}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return engine.store.checkpoint_get_db(db, rid, name)
        if (get(key) != record or get(journal_key) != journal
                or get(key + "/plan") not in (None, prepared)
                or any(get(name) != value for name, value in record["guards"].items())
                or source_identity(lambda name: engine.store._submitted_answers(db, rid)
                    if name == "authority/submitted-answers" else get(name)) != record["authority_sources"]):
            raise StateConflict("Final plan preparation publication lost its original inputs")
        engine.authoring.candidates.verify_seal(
            CandidateRef.model_validate(record["snapshot"]["candidate"]), record["snapshot"]["candidate"]["seal"])
        if (git(Path(record["integration"]), "rev-parse", "HEAD") != record["base"]
                or tree_hash(Path(record["integration"])) != record["baseline_hash"]):
            raise StateConflict("Final plan preparation baseline changed before publication")
        engine.store._put(db, rid, key + "/plan", prepared)
    return prepared


def _rejection_review(engine, rid, evidence, *, db=None):
    """Retain the existing independent receipt and actual response, no replay."""
    raw = evidence.get("patch_review")
    if raw is None:
        return None, None
    try:
        receipt = engine.authority.receipt(rid, raw)
        operation = receipt["operation"]
        get = (lambda name: engine.store.checkpoint_get_db(db, rid, name)) if db is not None else (
            lambda name: engine.store.get(rid, name))
        invocation = get("invocation/" + operation)
        if (get("authority/reviews/" + digest(raw)) != receipt or not invocation
                or invocation.get("result") != raw
                or engine.artifacts.json(invocation["artifact"]) != raw):
            raise ValueError("Independent rejection response differs")
        return receipt, invocation
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict("Final plan rejection lost its original review invocation/response; do not reissue it") from exc


def reject(engine, rid, active, failure, identity, evidence):
    """Record a real plan rejection as a new observation of the same failed F."""
    key = PREFIX + digest([failure.evidence["candidate_final_source"], active["permit"]])
    record = engine.store.get(rid, key)
    completed = engine.store.get(rid, key + "/rejection")
    if completed:
        if completed.get("input_hash") != digest(record) or completed.get("evidence") != evidence:
            raise StateConflict("Completed final plan rejection changed; preserve its original outcome")
        rejected_source(engine, engine.artifacts.json(completed["source"]), completed["source"])
        return FailureRecord.model_validate(completed["active"]["failure"])
    require_input(engine, rid, key, record or {})
    store = engine.store
    rejection_key = "recovery/patch-rejection/" + identity
    if store.get(rid, rejection_key) not in (None, evidence):
        raise StateConflict("Final plan rejection already has different completed evidence")
    counter_key = "recovery/count/" + failure.id
    count = store.get(rid, counter_key, 0)
    if count != active["attempt"]:
        raise StateConflict("Final plan rejection lost its cumulative observation count")
    number = count + 1
    replanning = store.get(rid, "replanning/pending")
    raw_review = evidence.get("patch_review")
    review_receipt, review_invocation = _rejection_review(engine, rid, evidence)
    observed = failure.model_copy(update={
        "evidence": {**{name: value for name, value in failure.evidence.items() if name != "candidate_final_source"},
                     **evidence, "previous_final_source": record["failure"], "plan_rejection_owner": key},
        "evidence_refs": list(dict.fromkeys([*failure.evidence_refs, rejection_key])),
        "observation_id": digest([rid, failure.id, number])})
    pending = {**record["guards"]["candidate/readme"],
               "plan_rejection": {"owner": key, "input_hash": digest(record),
                   "replanning_hash": digest(replanning), "review_hash": digest(review_receipt),
                   "review_invocation_hash": digest(review_invocation),
                   "review_artifact": review_invocation["artifact"] if review_invocation else None,
                   "observation": observed.model_dump()}}
    ref = CandidateRef.model_validate(record["snapshot"]["candidate"])
    value = {"version": 1, "run": rid, "consumer": "candidate/readme", "pending": pending,
             "candidate": ref.model_dump(), "failure": observed.model_dump(),
             "environment": record["guards"]["candidate-environment/" + ref.id]}
    receipt = engine.artifacts.put(value, "candidate_final_failure")
    observed = observed.model_copy(update={"evidence": {**observed.evidence, "candidate_final_source": receipt}})
    next_active = {"version": 2, "failure": observed.model_dump(), "attempt": number}
    outcome = {"status": "rejected", "evidence": rejection_key, "candidate_final_source": receipt}
    updates = engine.recovery_policy.completion_updates(rid, record["permit"], outcome)
    guards = {**record["guards"], counter_key: count, "replanning/pending": replanning,
              rejection_key: store.get(rid, rejection_key), key + "/rejection": None}
    if raw_review is not None:
        guards["authority/reviews/" + digest(raw_review)] = review_receipt
        guards["invocation/" + review_receipt["operation"]] = review_invocation
    basis = store.get(rid, "recovery/patch-progress-basis/" + identity)
    progress_event = None
    if basis:
        from .recovery_progress import NO_PROGRESS_LIMIT
        progress_key = "recovery/no-progress/plan_patch/" + basis
        previous = store.get(rid, progress_key)
        ledger = previous or {"action": "plan_patch", "basis": basis, "operations": {}}
        operation = "recovery/patch/" + identity
        progress_outcome = {"status": "rejected", "evidence_ref": rejection_key}
        if ledger["operations"].get(operation) not in (None, progress_outcome):
            raise StateConflict("Final plan rejection progress differs from its completed observation")
        ledger = {**ledger, "operations": {**ledger["operations"], operation: progress_outcome}}
        guards[progress_key] = previous
        updates.update({progress_key: ledger, "recovery/no-progress/owner/" + failure.origin_id: True})
        progress_event = {"owner": failure.origin_id, "action": "plan_patch", "evidence": progress_key,
                          "attempts_with_same_evidence": len(ledger["operations"]),
                          "excluded": len(ledger["operations"]) >= NO_PROGRESS_LIMIT}
    result = {"version": 1, "phase": "rejected", "input_hash": digest(record), "evidence": evidence,
              "active": next_active, "source": receipt, "replanning": replanning}
    updates.update({rejection_key: evidence, key + "/rejection": result, "candidate/readme": pending,
        "candidate/final-failure/" + receipt["hash"]: receipt,
        "candidate/final-failure-current/" + ref.id: receipt,
        counter_key: number, f"recovery/failures/{failure.id}/{number}": observed.model_dump(),
        "recovery/active": next_active, "replanning/pending": None,
        f"recovery/completed/{failure.id}/{active['attempt']}": {
            **active, "phase": "completed", "outcome": outcome, "final_plan_transition": key}})
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (any(store.checkpoint_get_db(db, rid, name) != expected for name, expected in guards.items())
                or _authority_at(store, db, rid) != record["authority_sources"]
                or _rejection_review(engine, rid, evidence, db=db) != (review_receipt, review_invocation)):
            raise StateConflict("Final plan rejection lost its exact source/authority consumer")
        _checked_source(store, rid, record)
        if (git(Path(record["integration"]), "rev-parse", "HEAD") != record["base"]
                or tree_hash(Path(record["integration"])) != record["baseline_hash"]):
            raise StateConflict("Final plan rejection integration changed before publication")
        for name, updated in updates.items():
            store._put(db, rid, name, updated)
        if replanning:
            db.execute("UPDATE questions SET superseded=1 WHERE run_id=? AND key=?",
                       (rid, f"replan-stalled/{replanning['evaluation']}"))
        if progress_event:
            store._event(db, rid, "recovery.no_progress", progress_event)
        store._event(db, rid, "recovery.requested", {"failure": observed.id, "owner": "final",
            "component": observed.component, "kind": observed.kind, "source": receipt})
    return observed


def rejected_source(engine, value, receipt):
    """Consume one completed same-F rejection, preserving its earlier owner."""
    marker = value.get("pending", {}).get("plan_rejection")
    key = value.get("failure", {}).get("evidence", {}).get("plan_rejection_owner")
    if marker is None and key is None:
        return None
    try:
        if not isinstance(key, str) or not key.startswith(PREFIX) or not isinstance(marker, dict):
            raise ValueError("Missing rejection owner")
        store = engine.store
        record, result = store.get(value["run"], key), store.get(value["run"], key + "/rejection")
        rid = value["run"]
        if (not record or not result or marker.get("input_hash") != digest(record)
                or key != PREFIX + digest([record["failure"], record["permit"]])):
            raise ValueError("Missing immutable rejection input binding")
        previous_receipt = record["failure"]
        previous = engine.artifacts.json(previous_receipt)
        active = record["guards"]["recovery/active"]
        failure = FailureRecord.model_validate(active["failure"])
        number = active["attempt"] + 1
        identity = f"{failure.id}/{active['attempt']}"
        rejection_key = "recovery/patch-rejection/" + identity
        evidence = result["evidence"]
        observed = failure.model_copy(update={
            "evidence": {**{name: item for name, item in failure.evidence.items() if name != "candidate_final_source"},
                **evidence, "previous_final_source": previous_receipt, "plan_rejection_owner": key},
            "evidence_refs": list(dict.fromkeys([*failure.evidence_refs, rejection_key])),
            "observation_id": digest([rid, failure.id, number])})
        raw_review = evidence.get("patch_review")
        review_receipt, review_invocation = _rejection_review(engine, rid, evidence)
        expected_marker = {"owner": key, "input_hash": digest(record),
            "replanning_hash": digest(result["replanning"]), "review_hash": digest(review_receipt),
            "review_invocation_hash": digest(review_invocation),
            "review_artifact": review_invocation["artifact"] if review_invocation else None,
            "observation": observed.model_dump()}
        pending = {**previous["pending"], "plan_rejection": expected_marker}
        expected_value = {"version": 1, "run": rid, "consumer": "candidate/readme", "pending": pending,
            "candidate": previous["candidate"], "failure": observed.model_dump(), "environment": previous["environment"]}
        observed = observed.model_copy(update={"evidence": {**observed.evidence, "candidate_final_source": receipt}})
        next_active = {"version": 2, "failure": observed.model_dump(), "attempt": number}
        outcome = {"status": "rejected", "evidence": rejection_key, "candidate_final_source": receipt}
        expected_result = {"version": 1, "phase": "rejected", "input_hash": digest(record),
            "evidence": evidence, "active": next_active, "source": receipt, "replanning": result["replanning"]}
        permit_key = record["permit"]
        before_permit = record["guards"][permit_key]
        cycle_key = "recovery/cycles/" + before_permit["cycle_id"]
        before_cycle = record["guards"][cycle_key]
        expected_permit = {**before_permit, "phase": "completed", "outcome": outcome, "outcome_hash": digest(outcome)}
        expected_cycle = {**before_cycle, "phase": "completed", "outcomes": outcome}
        if (value != expected_value or marker != expected_marker or result != expected_result
                or engine.artifacts.json(receipt) != value
                or engine.artifacts.reference(value, "candidate_final_failure") != receipt
                or record["guards"]["candidate/readme"] != previous["pending"]
                or record["snapshot"]["candidate"] != previous["candidate"]
                or record["snapshot"]["failure"] != previous_receipt
                or failure.evidence.get("candidate_final_source") != previous_receipt
                or record["authority_sources"] != previous["pending"]["authority_sources"]
                or record["origin_state"] != previous["pending"]["origin_state"]
                or before_permit.get("phase") not in {"reserved", "started"} or before_permit.get("outcome")
                or before_permit.get("owner") != "final" or before_permit["action"]["action"] != "plan_patch"
                or before_permit["action"] != active["decision"]
                or before_permit.get("source_hash") != record["snapshot"]["source_hash"]
                or before_permit.get("plan_hash") != digest(record["plan"])
                or before_permit.get("authority_sources") != record["authority_sources"]):
            raise ValueError("Rejection changed its original source or permission")
        completed_key = f"recovery/completed/{failure.id}/{active['attempt']}"
        observation_key = f"recovery/failures/{failure.id}/{number}"
        guards = {key: record, key + "/rejection": expected_result, rejection_key: evidence,
            permit_key: expected_permit, cycle_key: expected_cycle,
            "candidate/final-failure/" + previous_receipt["hash"]: previous_receipt,
            "candidate/final-failure/" + receipt["hash"]: receipt,
            completed_key: {**active, "phase": "completed", "outcome": outcome, "final_plan_transition": key},
            observation_key: observed.model_dump()}
        if raw_review is not None:
            guards["authority/reviews/" + digest(raw_review)] = review_receipt
            guards["invocation/" + review_receipt["operation"]] = review_invocation
        for name in (record.get("joint_owner"), record.get("old_permit")):
            if name:
                guards[name] = record["guards"][name]
        if record.get("old_permit"):
            old_cycle = "recovery/cycles/" + record["guards"][record["old_permit"]]["cycle_id"]
            guards[old_cycle] = record["guards"][old_cycle]
        if any(store.get(rid, name) != expected for name, expected in guards.items()):
            raise ValueError("Completed rejection lost its exact control postimages")
        _checked_source(store, rid, record)
        return previous, previous_receipt, guards
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict("Final plan rejection lost its exact source/input/terminal proof; preserve without replay") from exc


def require_input(engine, rid, key, record):
    if (record.get("version") != 1 or record.get("phase") != "input_frozen"
            or engine.store.get(rid, key) != record):
        raise StateConflict("Final plan transition lost its frozen input reservation")
    if (any(engine.store.get(rid, name) != value for name, value in record["guards"].items())
            or engine.authority.identity(rid) != record["authority_sources"]
            or engine.store.task_origin_state(rid) != record["origin_state"]):
        raise StateConflict("Final plan transition source, permit, authority or cumulative budget changed")
    ref = CandidateRef.model_validate(record["snapshot"]["candidate"])
    data = engine.authoring.candidates.execution_state(ref)
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    if (data != record["guards"]["workspace-candidate/" + ref.id]
            or data.get("acceptance") or data.get("pending_derivation") or data.get("pending_runtime")):
        raise StateConflict("Final plan transition requires its complete unaccepted source")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        if tree_hash(Path(ref.source)) != record["snapshot"]["source_hash"]:
            raise StateConflict("Final plan transition failed source changed")
    integration = Path(record["integration"])
    if (git(integration, "rev-parse", "HEAD") != record["base"]
            or tree_hash(integration) != record["baseline_hash"]):
        raise StateConflict("Final plan transition accepted integration preimage changed")
    return ref


def reserve(engine, rid, active, plan):
    from .candidate_final_recovery import require, terminal_owner_guards
    failure = FailureRecord.model_validate(active["failure"])
    receipt = failure.evidence.get("candidate_final_source")
    permit_key = active.get("permit")
    if receipt is None or not permit_key:
        raise StateConflict("Final plan transition lacks its exact failure/permit owner")
    key = PREFIX + digest([receipt, permit_key])
    existing = engine.store.get(rid, key)
    if existing is not None:
        require_input(engine, rid, key, existing)
        if existing["guards"]["recovery/active"] != active or existing["plan"] != plan.model_dump():
            raise StateConflict("Final plan transition request changed after reservation")
        return key, existing
    value = require(engine, rid, failure)
    decision = RecoveryDecision.model_validate(active["decision"])
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={"plan_patch"})
    if (value is None or decision.action != "plan_patch" or not permit
            or permit.get("phase") not in {"reserved", "started"} or permit.get("outcome")
            or permit.get("owner") != "final" or permit.get("action") != decision.model_dump()
            or permit.get("plan_hash") != digest(plan.model_dump())
            or permit.get("authority_failure", {}).get("evidence", {}).get("candidate_final_source") != receipt):
        raise StateConflict("Final plan transition lacks its exact unused plan amendment permit")
    ref = CandidateRef.model_validate(value["candidate"])
    candidates, store = engine.authoring.candidates, engine.store
    data = candidates.execution_state(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        source = tree_hash(Path(ref.source))
    if source != permit.get("source_hash"):
        raise StateConflict("Final plan transition permit belongs to another failed source")
    joint_key = value["pending"].get("joint_owner")
    joint = store.get(rid, joint_key) if joint_key else None
    old_permit = joint.get("input", {}).get("permit") if joint else None
    if joint_key and (not joint or joint.get("phase") != "rejected" or not old_permit
                      or joint.get("consumer") not in failure.evidence_refs
                      or store.get(rid, old_permit, {}).get("phase") != "completed"):
        raise StateConflict("Final plan transition lost its terminal rejected joint owner")
    integration = store.root / "worktrees" / rid / "integration"
    guards = {"recovery/active": active, permit_key: permit, "candidate/readme": value["pending"],
              "candidate-environment/" + ref.id: value["environment"], "workspace-candidate/" + ref.id: data,
              "candidate/final-failure/" + receipt["hash"]: receipt,
              "candidate/final-failure-current/" + ref.id: receipt,
              **{name: store.get(rid, name) for name in (*UPSTREAM, "plan", "plan_revision/current",
                  "task_origins", "develop/done", "recovery/cycles/" + permit["cycle_id"])},
              **{name: store.get(rid, name) for task in plan.tasks for name in (
                  "develop/task/" + task.id, "task_state/" + task.id, "rounds/" + (task.origin_id or task.id))}}
    if joint_key:
        guards.update({joint_key: joint, old_permit: store.get(rid, old_permit)})
    terminal = terminal_owner_guards(engine, value, receipt)
    if any(name in guards and guards[name] != expected for name, expected in terminal.items()):
        raise StateConflict("Final plan transition previous terminal controls changed before reservation")
    guards.update(terminal)
    record = {"version": 1, "phase": "input_frozen", "failure": receipt, "permit": permit_key,
              "joint_owner": joint_key, "old_permit": old_permit, "plan": plan.model_dump(),
              "snapshot": {"kind": "unaccepted_final_source", "candidate": ref.model_dump(),
                           "source_hash": source, "failure": receipt, "accepted": False},
              "integration": str(integration), "base": value["pending"]["base"],
              "baseline_hash": value["pending"]["baseline_hash"], "guards": guards,
              "authority_sources": engine.authority.identity(rid), "origin_state": store.task_origin_state(rid)}
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return (store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                    else store.checkpoint_get_db(db, rid, name))
        if (get(key) is not None or any(get(name) != expected for name, expected in guards.items())
                or source_identity(get) != record["authority_sources"]):
            raise StateConflict("Final plan transition inputs raced before reservation")
        candidates.verify_seal(ref, ref.seal)
        if (git(integration, "rev-parse", "HEAD") != record["base"]
                or tree_hash(integration) != record["baseline_hash"]):
            raise StateConflict("Final plan transition integration changed before reservation")
        store._put(db, rid, key, record)
    return key, record
