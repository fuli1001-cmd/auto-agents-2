"""Bind final-stage recovery to its actual failed candidate, never a checkout copy."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .util import digest
from .workspace import tree_hash

_current = ContextVar("final_recovery_source", default=None)


def _terminal_source(engine, value, receipt):
    """Follow only completed source-bound PlanPatch rejection observations."""
    if receipt is None and value.get("pending", {}).get("plan_rejection") is not None:
        receipt = engine.store.get(value["run"], "candidate/final-failure-current/" + value["candidate"]["id"])
    guards, seen = {}, set()
    while (value.get("pending", {}).get("plan_rejection") is not None
           or value.get("failure", {}).get("evidence", {}).get("plan_rejection_owner") is not None):
        identity = digest(receipt)
        if identity in seen:
            raise StateConflict("Final rejection source chain repeats an earlier receipt")
        seen.add(identity)
        from .final_plan_transition import rejected_source
        previous, previous_receipt, proof = rejected_source(engine, value, receipt)
        if any(name in guards and guards[name] != expected for name, expected in proof.items()):
            raise StateConflict("Final rejection observations have conflicting terminal owners")
        guards.update(proof)
        value, receipt = previous, previous_receipt
    return value, receipt, guards


def terminal_owner_guards(engine, value, receipt):
    """The previous failure's terminal action remains immutable input evidence."""
    value, receipt, linked = _terminal_source(engine, value, receipt)
    owner_key = value.get("pending", {}).get("joint_owner")
    if not owner_key:
        return linked
    run = value["run"]
    owner = engine.store.get(run, owner_key, {})
    permit_key = owner.get("input", {}).get("permit")
    permit = engine.store.get(run, permit_key, {}) if permit_key else {}
    cycle_key = "recovery/cycles/" + permit.get("cycle_id", "")
    cycle = engine.store.get(run, cycle_key, {})
    expected = {"status": "rejected", "expected_tasks": owner.get("author", {}).get("affected", []),
        "tasks": {task: {"status": "not_accepted", "evidence": owner.get("consumer")}
                  for task in owner.get("author", {}).get("affected", [])},
        "successor_failure": owner.get("failure", {}).get("id"), "candidate_final_source": receipt}
    original = owner.get("author", {}).get("postimages", {}).get(permit_key, {})
    original_cycle = owner.get("input", {}).get("guards", {}).get(cycle_key)
    result_fields = {"phase", "outcome", "outcome_hash"}
    if (owner.get("phase") != "rejected" or not expected["expected_tasks"]
            or owner.get("failure", {}).get("evidence", {}).get("candidate_final_source") != receipt
            or permit.get("phase") != "completed" or permit.get("outcome") != expected
            or permit.get("outcome_hash") != digest(expected)
            or {k: v for k, v in permit.items() if k not in result_fields} != {k: v for k, v in original.items() if k not in result_fields}
            or not original_cycle or original_cycle.get("id") != permit.get("cycle_id")
            or cycle != {**original_cycle, "phase": "completed", "outcomes": expected}):
        raise StateConflict("Final source lost its exact previous terminal permit and cycle outcome")
    return {**linked, owner_key: owner, permit_key: permit, cycle_key: cycle}


def inspection_kind(engine, value, receipt=None):
    original, original_receipt, linked = _terminal_source(engine, value, receipt)
    if linked:
        terminal_owner_guards(engine, value, receipt)
        return inspection_kind(engine, original, original_receipt)
    if value.get("kind") == "sealed_author_request":
        receipt = receipt or engine.store.get(value["run"], "candidate/final-failure-current/" + value["candidate"]["id"])
        terminal_owner_guards(engine, value, receipt)
        return "sealed_author_request"
    ref = CandidateRef.model_validate(value["candidate"])
    data = engine.authoring.candidates.record(ref)
    if not data.get("inspection_owner"):
        if value.get("kind") == "same_source_inspection_failure":
            raise StateConflict("Inspection failure lost its completed episode owner")
        return None
    owner = engine.store.get(ref.run, data["inspection_owner"], {})
    if owner.get("phase") != "rejected" or value["pending"].get("joint_owner") != data["inspection_owner"]:
        raise StateConflict("Inspection failure does not belong to its terminal episode")
    from .final_task_repair import same_source_state
    same_source_state(engine.authoring.candidates, ref, data, terminal=True)
    receipt = receipt or engine.store.get(ref.run, "candidate/final-failure-current/" + ref.id)
    permit = engine.store.get(ref.run, owner["input"]["permit"], {})
    if (engine.artifacts.json(receipt) != value
            or owner.get("failure", {}).get("evidence", {}).get("candidate_final_source") != receipt
            or permit.get("phase") != "completed" or permit.get("outcome", {}).get("status") != "rejected"
            or permit["outcome"].get("candidate_final_source") != receipt):
        raise StateConflict("Inspection failure lost its exact source and completed old permit")
    terminal_owner_guards(engine, value, receipt)
    return "same_source_inspection_failure"


def require_author_request(candidates, ref, pending, failure):
    """A sealed author request is diagnostic input, not formal execution evidence."""
    from .models import ImplementationMetadata
    data = candidates.record(ref)
    candidates.verify_seal(ref, ref.seal)
    proposal = ImplementationMetadata.model_validate(pending["metadata"])
    spec = data["spec"]
    author = candidates.store.get(ref.run, "authoring/" + digest([spec["operation"], spec["generation"]]), {})
    if (spec["purpose"] != "final_task_repair" or spec != pending["spec"]
            or not proposal.recovery_request or failure.evidence.get("proposal") != proposal.model_dump()
            or failure.evidence.get("author_request") != proposal.recovery_request.model_dump()
            or data["status"] != "PRECHECKED" or data.get("acceptance") or data.get("execution_gate")
            or data.get("pending_derivation") or data.get("pending_runtime") or data.get("derivations")
            or data.get("author_seal") != ref.seal or data.get("cleanup", {}).get("status") != "cleaned"
            or data.get("writer", {}).get("status") != "cleaned"
            or author.get("status") != "sealed" or author.get("candidate") != ref.model_dump()
            or author.get("metadata") != pending["metadata"]
            or candidates.store.get(ref.run, "candidate-environment/" + ref.id) is not None):
        raise StateConflict("Final author request lost its exact cleaned source and original metadata")
    precheck = candidates.artifacts.json(data["precheck"])
    if precheck.get("seal") != ref.seal or precheck.get("spec") != digest(spec):
        raise StateConflict("Final author request lacks its complete source precheck")
    return data


def retain(engine, rid, key, pending, ref, failure):
    if key != "candidate/readme" or failure.origin_id != "final" or failure.task_id:
        return failure  # Delivery repair has a separate operation/permit owner.
    candidates = engine.authoring.candidates
    candidates.execution_state(ref)
    candidates.verify_seal(ref, ref.seal)
    from .models import parse_plan
    plan = engine.store.get(rid, "plan")
    recheck = start_recheck(engine, rid, ref, parse_plan(plan) if plan else None)
    value = {"version": 1, "run": rid, "consumer": key, "pending": pending,
             "candidate": ref.model_dump(), "failure": failure.model_dump(),
             "environment": engine.store.get(rid, "candidate-environment/" + ref.id)}
    receipt = engine.artifacts.put(value, "candidate_final_failure")
    outcome = {"status": "unpassed", "observation": ["final", engine.store.get(rid, "automation/final-round", 0)],
               "evidence": "verify/checks"}
    guards, updates = completion(engine, rid, recheck, outcome, failure_receipt=receipt)
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, key) != pending
                or engine.store.checkpoint_get_db(db, rid, "candidate-environment/" + ref.id) != value["environment"]
                or any(engine.store.checkpoint_get_db(db, rid, name) != expected for name, expected in guards.items())):
            raise StateConflict("Final failure owner changed before source binding")
        engine.store._put(db, rid, "candidate/final-failure/" + receipt["hash"], receipt)
        engine.store._put(db, rid, "candidate/final-failure-current/" + ref.id, receipt)
        for name, updated in updates.items():
            engine.store._put(db, rid, name, updated)
    return failure.model_copy(update={"evidence": {**failure.evidence, "candidate_final_source": receipt}})


def require(engine, rid, failure):
    receipt = failure.evidence.get("candidate_final_source")
    if receipt is None:
        return None
    value = engine.artifacts.json(receipt)
    original = {**failure.model_dump(), "evidence": {k: v for k, v in failure.evidence.items() if k != "candidate_final_source"}}
    # Recovery submit adds its observation identity; the original failure remains
    # an immutable observation, not a different candidate owner.
    original["observation_id"] = value["failure"]["observation_id"]
    original["evidence_refs"] = value["failure"]["evidence_refs"]
    if (value.get("version") != 1 or value.get("run") != rid or value.get("consumer") != "candidate/readme"
            or failure.origin_id != "final" or failure.task_id or original != value["failure"]
            or engine.store.get(rid, "candidate/final-failure/" + receipt["hash"]) != receipt
            or engine.store.get(rid, value["consumer"]) != value["pending"]):
        raise StateConflict("Final recovery lost its exact failure and consumer source binding")
    ref = CandidateRef.model_validate(value["candidate"])
    terminal_owner_guards(engine, value, receipt)
    author_request = value.get("kind") == "sealed_author_request"
    if value.get("kind") not in {None, "sealed_author_request", "same_source_inspection_failure"}:
        raise StateConflict("Unknown final failure source contract")
    if not author_request and value.get("pending", {}).get("joint_owner"):
        inspection_kind(engine, value, receipt)
    data = (require_author_request(engine.authoring.candidates, ref, value["pending"], failure)
            if author_request else engine.authoring.candidates.execution_state(ref))
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    allowed_refs = set(value["failure"]["evidence_refs"]) | set(engine.contexts.build(Path(ref.source)).get("inventory", []))
    if not set(value["failure"]["evidence_refs"]).issubset(failure.evidence_refs) or not set(failure.evidence_refs) <= allowed_refs:
        raise StateConflict("Final recovery evidence aliases changed outside its source catalog")
    if (data.get("acceptance") or value["pending"]["candidate"] != ref.model_dump()
            or engine.authority.identity(rid) != value["pending"]["authority_sources"]
            or engine.store.task_origin_state(rid) != value["pending"]["origin_state"]
            or engine.store.get(rid, "candidate-environment/" + ref.id) != value["environment"]):
        raise StateConflict("Final recovery authority, budget, environment or source changed")
    from .candidate_final import CandidateFinal
    if not author_request:
        CandidateFinal(engine).environment(rid, value["pending"])
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        source_hash = tree_hash(Path(ref.source))
    if any(row.get("source_hash") != source_hash for row in failure.evidence.get("checks", [])):
        raise StateConflict("Final failure checks belong to another source")
    return value


def recheck_permit(engine, rid, ref, plan):
    data = engine.authoring.candidates.record(ref)
    if data.get("inspection_owner"):
        from .final_task_repair import require_inputs, same_source_state
        key, record = same_source_state(engine.authoring.candidates, ref, data)
        require_inputs(engine, rid, key, record)
        permit = engine.recovery_policy.validate_consumption(rid, record["input"]["permit"], expected={"recheck"})
        if permit.get("phase") != "started" or engine.store.get(rid, "recovery/final-action"):
            raise StateConflict("Same-source joint inspection lost its separate unused recheck permit")
        return None  # The explicit joint episode owns its task/final completion.
    receipt = engine.store.get(rid, "candidate/final-failure-current/" + ref.id)
    if receipt is None:
        if engine.store.get(rid, "recovery/final-action"):
            raise StateConflict("Final action has no matching candidate failure source binding")
        return None
    value = engine.artifacts.json(receipt)
    key = engine.store.get(rid, "recovery/final-action")
    permit = engine.recovery_policy.validate_consumption(rid, key, expected={"recheck"})
    if (engine.store.get(rid, "candidate/final-failure/" + receipt["hash"]) != receipt
            or value.get("candidate") != ref.model_dump() or value.get("run") != rid
            or not permit or permit.get("phase") != "started" or permit.get("owner") != "final"
            or permit.get("action", {}).get("failure_id") != value["failure"]["id"]
            or permit.get("source_hash") != tree_hash(Path(ref.source))
            or permit.get("plan_hash") != digest(plan.model_dump() if plan else None)
            or permit.get("authority_failure", {}).get("evidence", {}).get("candidate_final_source") != receipt):
        raise StateConflict("Final recheck lacks its exact unused source/plan/failure permit")
    return {"key": key, "permit": permit, "failure": receipt}


def reserve_task_repair(engine, rid, active, plan, *, inspection=False):
    """Freeze an existing scoped repair's input; this does not dispatch a writer."""
    from .recovery import FailureRecord, RecoveryDecision
    from .workspace import git
    failure = FailureRecord.model_validate(active["failure"])
    value = require(engine, rid, failure)
    decision = RecoveryDecision.model_validate(active["decision"])
    key = active.get("permit")
    action = "recheck" if inspection else "repair"
    permit = engine.recovery_policy.validate_consumption(rid, key, expected={action})
    tasks = {task.id: task for task in plan.tasks}
    selected = decision.task_ids
    kind = inspection_kind(engine, value, failure.evidence["candidate_final_source"]) if value else None
    if inspection and not selected and kind in {"sealed_author_request", "same_source_inspection_failure"}:
        # A final-owner readonly permit can cover the whole final contract. Its
        # original action stays unchanged; the retained owner identifies the
        # unaccepted task and all previously reserved readonly obligations.
        selected = [value["pending"]["spec"]["task"]]
    if (value is None or decision.action != action or not selected or len(set(selected)) != len(selected)
            or any(task not in tasks for task in selected) or not permit
            or permit.get("phase") not in {"reserved", "started"} or permit.get("outcome")
            or permit.get("owner") != "final" or permit.get("action") != decision.model_dump()
            or permit.get("plan_hash") != digest(plan.model_dump())
            # Final-owner authorization observes the whole plan. Its decision's
            # named tasks, not this inventory, determine which writers may run.
            or permit.get("task_scopes") != {task: value.allowed_paths for task, value in tasks.items()}
            or permit.get("authority_failure", {}).get("evidence", {}).get("candidate_final_source")
                != failure.evidence["candidate_final_source"]):
        raise StateConflict("Final task repair has no exact unused named-task permit")
    if inspection and (kind not in {"sealed_author_request", "same_source_inspection_failure"}
            or selected != [value["pending"]["spec"]["task"]]):
        raise StateConflict("Requested final inspection must retain its exact named author source")
    ref = CandidateRef.model_validate(value["candidate"])
    data = engine.authoring.candidates.record(ref)
    research = engine.store.get(rid, "provider_research")
    if digest(research) != value["pending"]["research"] or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths:
        raise StateConflict("Final task continuation research or source privacy inputs changed")
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        source = tree_hash(Path(ref.source))
    if permit.get("source_hash") != source:
        raise StateConflict("Final task repair permit belongs to another failed source")
    integration = engine.store.root / "worktrees" / rid / "integration"
    if (git(integration, "rev-parse", "HEAD") != value["pending"]["base"]
            or tree_hash(integration) != value["pending"]["baseline_hash"]):
        raise StateConflict("Final task repair integration baseline changed")
    guards = {"recovery/active": active, key: permit, "candidate/readme": value["pending"], "provider_research": research,
              "recovery/cycles/" + permit["cycle_id"]: engine.store.get(rid, "recovery/cycles/" + permit["cycle_id"]),
              "plan": plan.model_dump(), "workspace-candidate/" + ref.id: data,
              "candidate-environment/" + ref.id: value["environment"],
              "develop/done": engine.store.get(rid, "develop/done"),
              "task_origins": engine.store.get(rid, "task_origins"),
              **{name: engine.store.get(rid, name) for task in plan.tasks for name in (
                  "develop/task/" + task.id, "task_state/" + task.id,
                  "rounds/" + (task.origin_id or task.id))}}
    guards.update(terminal_owner_guards(engine, value, failure.evidence["candidate_final_source"]))
    record = {"version": 1, "phase": "input_frozen", "failure": failure.evidence["candidate_final_source"],
              **({"source_kind": kind} if kind else {}),
              **({"inspection": True, "documentation_input": value["pending"]} if inspection else {}),
              "candidate": ref.model_dump(), "source_hash": source, "permit": key,
              "tasks": [tasks[task].model_dump() for task in selected], "guards": guards,
              "authority_sources": engine.authority.identity(rid), "origin_state": engine.store.task_origin_state(rid),
              "integration": str(integration), "base": value["pending"]["base"],
              "baseline_hash": value["pending"]["baseline_hash"]}
    owner = "candidate/final-task-repair/" + digest([record["failure"], key])
    existing = engine.store.get(rid, owner)
    if existing is not None and existing != record:
        raise StateConflict("Final task repair frozen input changed; preserve its original reservation")
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        from .review_authority import source_identity
        def get(name):
            return (engine.store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                    else engine.store.checkpoint_get_db(db, rid, name))
        if (engine.store.checkpoint_get_db(db, rid, owner) not in (None, record)
                or any(engine.store.checkpoint_get_db(db, rid, name) != expected for name, expected in guards.items())
                or source_identity(get) != record["authority_sources"]):
            raise StateConflict("Final task repair lost input ownership before reservation")
        engine.authoring.candidates.verify_seal(ref, ref.seal)
        if (git(integration, "rev-parse", "HEAD") != record["base"]
                or tree_hash(integration) != record["baseline_hash"]):
            raise StateConflict("Final task repair baseline changed before reservation")
        engine.store._put(db, rid, owner, record)
    return owner, record


def start_recheck(engine, rid, ref, plan):
    recheck = recheck_permit(engine, rid, ref, plan)
    if recheck is None:
        return None
    key = "candidate/final-recheck/" + digest(recheck["key"])
    value = {"version": 1, "phase": "checking", "candidate": ref.model_dump(), **recheck}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, key) not in (None, value)
                or engine.store.checkpoint_get_db(db, rid, recheck["key"]) != recheck["permit"]
                or engine.store.checkpoint_get_db(db, rid, "recovery/final-action") != recheck["key"]):
            raise StateConflict("Final recheck reservation changed or already completed")
        engine.store._put(db, rid, key, value)
    return {**recheck, "reservation": key, "record": value}


def completion(engine, rid, recheck, outcome, *, failure_receipt=None):
    if recheck is None:
        return {}, {}
    key, record = recheck["key"], recheck["record"]
    candidate = record["candidate"]
    marker = "candidate/final-failure-current/" + candidate["id"]
    cycle_key = "recovery/cycles/" + recheck["permit"]["cycle_id"]
    current = engine.store.get(rid, recheck["reservation"])
    completed = {**record, "phase": "completed", "outcome": outcome,
                 **({"failure_receipt": failure_receipt} if failure_receipt else {})}
    if current == completed:
        if engine.recovery_policy.completed_outcome(rid, key) != outcome:
            raise StateConflict("Completed final recheck lost its matching permit result")
        return {recheck["reservation"]: current, key: engine.store.get(rid, key)}, {}
    guards = {recheck["reservation"]: record, key: recheck["permit"], marker: recheck["failure"],
              "recovery/final-action": key, cycle_key: engine.store.get(rid, cycle_key)}
    if current != record or engine.store.get(rid, key) != recheck["permit"]:
        raise StateConflict("Final recheck completion no longer owns its reservation and permit")
    updates = {**engine.recovery_policy.completion_updates(rid, key, outcome),
               recheck["reservation"]: completed, "recovery/final-action": None}
    return guards, updates


@contextmanager
def author_scope():
    """The reserved successor uses its own candidate capability, not diagnosis's view."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def scope(engine, value):
    ref = CandidateRef.model_validate(value["candidate"])
    data = engine.authoring.candidates.record(ref)
    token = _current.set(value)
    try:
        with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
            yield
    finally:
        _current.reset(token)


def access_for(stage, work, rid):
    value = _current.get()
    if value is None:
        return None
    ref = CandidateRef.model_validate(value["candidate"])
    if stage not in {"decision", "recovery_diagnosis"} or rid != ref.run or Path(work) != Path(ref.source):
        raise StateConflict("Final recovery source cannot authorize another provider role or workspace")
    return WorkspaceAccess(mode="read_only", purpose="decision" if stage == "decision" else "diagnosis",
                           candidate=ref, input_seal=ref.seal)
