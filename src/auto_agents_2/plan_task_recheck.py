"""Read-only task continuation of an accepted, handed-off plan amendment."""
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateSpec, source_identity_scope
from .faults import StateConflict
from .models import ImplementationMetadata, parse_plan
from .plan_candidates import validate_candidate_journal, validate_integrated_source, validate_snapshot
from .plan_revision import implementation_changed
from .review_authority import source_identity
from .util import digest
from .workspace import tree_hash


def failure_context(task, saved, record, observation):
    context = (observation or {}).get("context")
    if context is None:
        return None
    from .models import CheckResult
    from .recovery import FailureRecord, check_kind
    from .verification import passed
    consumer = context.get("consumer", {})
    failure = FailureRecord.model_validate(context.get("failure"))
    ignored = {"phase", "plan_recheck_failure"}
    if (observation.get("approved") is not False or observation.get("phase") != "checks"
            or observation.get("token") != record.get("observation_id")
            or consumer.get("phase") != "rejected" or consumer.get("commit")
            or consumer.get("plan_recheck_failure") != failure.model_dump()
            or {k: v for k, v in consumer.items() if k not in ignored} != {k: v for k, v in saved.items() if k not in ignored}
            or saved.get("phase") not in {"tested", "rejected"}
            or failure.task_id != task.id or failure.origin_id != (task.origin_id or task.id)
            or failure.evidence.get("task") != task.model_dump() or failure.evidence.get("checks") != consumer.get("checks")
            or failure.kind not in {"checks", "build", "evidence", "review"}
            or failure.kind == "review" and consumer.get("review", {}).get("approved") is not False
            or failure.kind != "review" and (failure.kind != check_kind(consumer.get("checks", []))
                or passed([CheckResult.model_validate(row) for row in consumer.get("checks", [])]))):
        raise StateConflict("Plan inspection failure observation lost its exact rejected consumer")
    return context


def permit_identity(value):
    return {k: v for k, v in value.items() if k not in {"phase", "outcome", "outcome_hash"}}


def inputs(engine, rid, task, base, plan, previous, contracts):
    permit_key = previous.get("recovery_permit")
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
    transition = (permit or {}).get("authority_transition", {})
    journal_key = transition.get("journal")
    journal = engine.store.get(rid, journal_key, {}) if journal_key else {}
    old = previous.get("previous_evidence", {})
    state = engine.store.get(rid, "task_state/" + task.id, {})
    gap = journal.get("generator_input_gap")
    pre_execution = bool(gap and gap["task"]["id"] == task.id and gap["candidate"] == old.get("candidate")
                         and old.get("phase") == "sealed" and not old.get("commit"))
    if (previous.get("phase") != "reverify" or (not pre_execution and not old.get("commit"))
            or journal.get("output_protocol") != "workspace-files-v1" or journal.get("phase") != "activated"
            or not journal.get("handoff_completed") or journal.get("candidate_commit") != base
            or journal.get("plan") != plan.model_dump() or task.id not in journal.get("affected", [])
            or task.id in journal.get("reopen", [])
            or state.get("implementation") != ("pending" if pre_execution else "accepted")
            or not permit or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths
            or permit.get("plan_hash") != digest(plan.model_dump())
            or transition.get("after") != engine.authority.identity(rid)):
        raise StateConflict("Plan task inspection needs an activated non-reopening amendment and unused followup permit")
    old_plan = parse_plan(journal["previous_plan"])
    old_task = next((row for row in old_plan.tasks if row.id == task.id), None)
    original_sources = transition.get("before")
    if journal.get("delivery_design_reentry"):
        from .delivery_design_reentry import DeliveryDesignReentry
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pointer, mapping = DeliveryDesignReentry(engine).require_task_transition_db(
                db, rid, journal["delivery_design_reentry"])
            mapped = mapping["tasks"].get(task.id, {})
            if (pointer != transition.get("design_transition") or mapping["journal"] != journal_key
                    or mapping["journal_hash"] != digest(journal)
                    or mapping["sources"]["design"] != transition.get("before")
                    or mapping["sources"]["after"] != transition.get("after")
                    or mapped.get("disposition") != "recheck" or not mapped.get("method_contract_unchanged")
                    or old_task is None or mapped.get("before") != old_task.model_dump()
                    or mapped.get("after") != task.model_dump() or mapped.get("previous_record_hash") != digest(old)):
                raise StateConflict("Plan task inspection lost its exact original-design implementation bridge")
            original_sources = mapping["sources"]["before"]
    history = engine.store.get(rid, f"plan_revision/history/{journal['base_revision']}", {})
    snapshot = journal.get("snapshots", {}).get(task.id, {})
    parent = CandidateRef.model_validate(previous["candidate"])
    data = engine.authoring.candidates.execution_state(parent)
    reservation = engine.store.get(rid, journal["candidate_reservation"], {})
    if (reservation.get("upstream_receipts", {}).get("provider_research") != digest(engine.store.get(rid, "provider_research"))
            or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths):
        raise StateConflict("Plan task inspection research or source privacy inputs changed")
    if (old_task is None or implementation_changed(old_task, task)
            or old != history.get("tasks", {}).get("develop/task/" + task.id)
            or snapshot.get("state_hash") != digest(old) or snapshot.get("candidate") != parent.model_dump()
            or old.get("candidate") != parent.model_dump()
            or (data.get("acceptance") or data.get("derivations") or data.get("pending_derivation")
                or data.get("status") != "EXECUTION_AUTHORIZED" if pre_execution else
                data.get("commit") != old["commit"] or not data.get("acceptance") or old.get("review", {}).get("approved") is not True)
            or old.get("contracts") != previous.get("contracts") or data["spec"]["contracts"] != old["contracts"]
            or data["spec"]["task"] != task.id or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["allowed_paths"] != task.allowed_paths
            or old["contracts"].get("task") != digest(old_task.model_dump())
            or old["contracts"].get("plan") != digest(old_plan.model_dump())
            or old.get("authority_sources") != original_sources
            or previous.get("source_hash") != snapshot.get("source_hash")
            or contracts.get("task_skill_policy") != old["contracts"].get("task_skill_policy")):
        raise StateConflict("Plan task inspection lost its genuine retained implementation or unchanged scope")
    validate_snapshot(engine.store, rid, snapshot)
    validate_candidate_journal(engine.store, rid, journal, lambda key: engine.store.get(rid, key))
    validate_integrated_source(engine.store, rid, journal, Path(journal["integration"]))
    if permit.get("source_hash") != tree_hash(Path(journal["integration"])):
        raise StateConflict("Plan task inspection permit does not bind the handed-off plan source")
    if pre_execution:
        from .environment_plan_repair import validate_plan_change
        from .plan_revision import parse_plan_patch
        validate_plan_change(old_plan, plan, parse_plan_patch(journal["patch"]), gap)
        return parent, permit, journal_key, journal
    gate = engine.artifacts.json(data["gates"]["formal_checks"])
    checked = engine.artifacts.json(gate["evidence"][0])
    review_gate = engine.artifacts.json(data["gates"]["implementation_review"])
    reviewed = engine.artifacts.json(review_gate["evidence"][0])
    if (gate.get("seal") != parent.seal or checked.get("checks") != old.get("checks")
            or review_gate.get("seal") != parent.seal or reviewed.get("result") != old.get("review")):
        raise StateConflict("Plan task inspection lost the original checks or independent implementation review")
    return parent, permit, journal_key, journal


def require(engine, rid, task, base, plan, saved, *, db=None):
    key = saved["plan_recheck"]
    record = engine.store.get(rid, key, {})
    permit = engine.recovery_policy.validate_consumption(rid, saved.get("recovery_permit"), expected={"repair"},
        **({"db": db} if db is not None else {}))
    current = engine.authority.identity(rid)
    origins = deepcopy(record.get("origin_state", {}))
    observation = engine.store.get(rid, "automation/observations/" + (task.origin_id or task.id)
                                   + "/" + digest(record.get("observation_id")))
    failed = failure_context(task, saved, record, observation) if observation and not saved.get("commit") else None
    if (saved.get("commit") or failed) and observation:
        owner = task.origin_id or task.id
        before = origins.get("budgets", {}).get(owner)
        after = observation.get("budget_after", {})
        if (not isinstance(before, dict) or observation.get("token") != record.get("observation_id") or observation.get("budget_before") != before
                or after != {**before, "stalled": observation.get("state", {}).get("stalled", 0)}
                or engine.store.get(rid, "automation/progress/" + owner) != observation.get("state")):
            raise StateConflict("Completed plan task progress lost its exact budget postimage")
        origins["budgets"][owner] = after
    if record.get("journal", {}).get("delivery_design_reentry"):
        from .delivery_design_reentry import sibling_progress_origins
        origins = sibling_progress_origins(engine, rid, task, record, origins, db=db)
    if (not record or record.get("contracts") != saved["contracts"] or record.get("plan") != plan.model_dump()
            or record.get("task") != task.model_dump() or record.get("base") != base
            or record.get("authority_sources") != current
            or record.get("research") != engine.store.get(rid, "provider_research")
            or record.get("permit_identity") != permit_identity(permit or {})
            or saved.get("observation_id") != record.get("observation_id") or not record.get("observation_id")
            or engine.store.get(rid, record["journal_key"]) != record["journal"]
            or engine.store.task_origin_state(rid) != origins):
        raise StateConflict("Plan task inspection authority, activation, scope or cumulative budget changed")
    state = engine.store.get(rid, "task_state/" + task.id, {})
    expected_state = record["task_state"]
    gap = record["journal"].get("generator_input_gap") or {}
    if saved.get("commit") and gap and gap["candidate"] == record["parent"]:
        expected_state = {**expected_state, "implementation": "accepted"}
    if {k: v for k, v in state.items() if k != "evidence"} != {k: v for k, v in expected_state.items() if k != "evidence"}:
        raise StateConflict("Plan task inspection implementation state or revision changed")
    validate_snapshot(engine.store, rid, record["journal"]["snapshots"][task.id])
    if not saved.get("commit"):
        result = permit.get("outcome", {}).get("tasks", {}).get(task.id)
        if failed and result:
            failure = failed["failure"]
            if result != {"status": "failed", "kind": failure["kind"], "evidence": "develop/task/" + task.id,
                          "observation": digest(failure["evidence"])}:
                raise StateConflict("Plan inspection failure differs from its retained permit outcome")
        elif permit.get("phase") != "started" or result:
            raise StateConflict("Plan task inspection permit is already consumed")
        validate_integrated_source(engine.store, rid, record["journal"], Path(record["journal"]["integration"]))
    if record.get("candidate"):
        ref = engine.authoring.candidates.derived_ref(CandidateRef.model_validate(record["candidate"]))
        data = engine.authoring.candidates.record(ref)
        if (saved.get("candidate") != ref.model_dump() or data["spec"] != record["spec"] or data.get("writer")
                or data["spec"]["sensitive_paths"] != engine.config.load().sensitive_paths):
            raise StateConflict("Plan task inspection source or readonly purpose changed")
        engine.authoring.candidates.verify_seal(ref, ref.seal)
        engine.authoring.candidates.require_initialization_observation(ref, data)
        transition = saved.get("plan_recheck_environment")
        if transition:
            completion = engine.store.get(rid, "candidate-environment/" + ref.id, {})
            if (transition.get("input") != record["candidate"] or transition.get("output") != ref.model_dump()
                    or transition.get("completion_hash") != digest(completion)
                    or completion.get("status") != "completed" or completion.get("final_seal") != ref.seal):
                raise StateConflict("Plan task environment completion changed after its consumer reconciliation")
            engine.artifacts.bytes(transition["previous_wire"])
        if saved.get("commit"):
            require_completed(engine, task, saved, ref, data, permit)
    return record, permit


def finish_failure(engine, rid, task, base, plan, saved):
    from .recovery import FailureRecord
    from .review_evidence import ReviewEvidence, consumer_key
    record = engine.store.get(rid, saved["plan_recheck"], {})
    observation = engine.store.get(rid, "automation/observations/" + (task.origin_id or task.id)
                                   + "/" + digest(record.get("observation_id")))
    failed = failure_context(task, saved, record, observation) if observation else None
    if failed is None:
        return None
    failure = FailureRecord.model_validate(failed["failure"])
    record, permit = require(engine, rid, task, base, plan, saved)
    consumer = failed["consumer"]
    if permit.get("outcome", {}).get("tasks", {}).get(task.id):
        if saved != consumer:
            raise StateConflict("Completed failed inspection lost its consumer publication")
        return failure
    ref = CandidateRef.model_validate(saved["candidate"])
    if engine.authoring.candidates.record(ref).get("acceptance"):
        raise StateConflict("A failed inspection cannot replace accepted candidate evidence")
    guards, sources, origins = publication_guards(engine, rid, task, base, plan, saved)
    state_key = "task_state/" + task.id
    cycle_key = "recovery/cycles/" + permit["cycle_id"]
    cycle = engine.store.get(rid, cycle_key)
    guards[cycle_key] = cycle
    outcome = {"status": "failed", "kind": failure.kind, "evidence": "develop/task/" + task.id,
               "observation": digest(failure.evidence)}
    updates = {"develop/task/" + task.id: consumer,
        state_key: {**engine.store.get(rid, state_key), "evidence": "failed"},
        **engine.recovery_policy.task_outcome_updates(rid, saved, task.id, outcome, cycle_snapshot=(cycle_key, cycle))}
    ReviewEvidence(engine.store).complete(rid, consumer_key(task), saved["checks"], updates=updates,
        guards=guards, authority_sources=sources, origin_state=origins, source_candidate=ref.model_dump())
    return failure


def require_completed(engine, task, saved, ref, data, permit):
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    engine.authoring.candidates.require_initialization_observation(ref, data)
    data = engine.authoring.candidates.execution_state(ref)
    checks_gate = engine.artifacts.json(data["gates"]["formal_checks"])
    review_gate = engine.artifacts.json(data["gates"]["implementation_review"])
    checks = engine.artifacts.json(checks_gate["evidence"][0])
    review = engine.artifacts.json(review_gate["evidence"][0])
    outcome = permit.get("outcome", {}).get("tasks", {}).get(task.id, {})
    if (saved.get("phase") != "accepted" or data.get("commit") != saved["commit"]
            or not data.get("acceptance") or checks_gate.get("seal") != ref.seal
            or review_gate.get("seal") != ref.seal or checks.get("binding", {}).get("candidate") != ref.model_dump()
            or checks.get("checks") != saved.get("checks") or review.get("result") != saved.get("review")
            or saved.get("review", {}).get("approved") is not True
            or outcome.get("status") != "verified" or outcome.get("commit") != saved["commit"]
            or outcome.get("source_hash") != saved["source_hash"] or outcome.get("evidence") != "develop/task/" + task.id):
        raise StateConflict("Completed plan task inspection lost its exact source, evidence or verified permit result")


def reconcile_environment(engine, rid, task, base, plan, saved):
    """Only a completed owned generator/environment can advance the consumer seal."""
    candidates, store = engine.authoring.candidates, engine.store
    original = CandidateRef.model_validate(saved["candidate"])
    ref = candidates.derived_ref(original)
    if ref == original:
        return saved
    record = store.get(rid, saved["plan_recheck"], {})
    data = candidates.record(ref)
    env_key = "candidate-environment/" + ref.id
    completion = store.get(rid, env_key, {})
    if (saved.get("phase") != "sealed" or any(saved.get(k) for k in ("checks", "review", "commit"))
            or record.get("candidate") != original.model_dump() or data.get("pending_derivation")
            or data.get("pending_runtime") or completion.get("status") != "completed"
            or completion.get("plan_hash") != digest(plan.model_dump()) or completion.get("final_seal") != ref.seal):
        raise StateConflict("Plan task environment derivation is unfinished or lacks its exact completed receipt")
    consumer = "develop/task/" + task.id
    with store.connect() as db:
        wire = store.checkpoint_wire_bytes_db(db, rid, consumer)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        source = tree_hash(Path(ref.source))
    updated = {**saved, "candidate": ref.model_dump(), "source_hash": source,
        "plan_recheck_environment": {"input": original.model_dump(), "output": ref.model_dump(),
            "completion_hash": digest(completion), "previous_wire": engine.artifacts.put(wire, "plan_task_consumer_history")}}
    require(engine, rid, task, base, plan, updated)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (store.checkpoint_get_db(db, rid, consumer) != saved
                or store.checkpoint_wire_bytes_db(db, rid, consumer) != wire
                or store.checkpoint_get_db(db, rid, saved["plan_recheck"]) != record
                or store.checkpoint_get_db(db, rid, env_key) != completion
                or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != data):
            raise StateConflict("Plan task environment consumer changed before reconciliation")
        require(engine, rid, task, base, plan, updated, db=db)
        store._put(db, rid, consumer, updated)
    return updated


def prepare(engine, rid, task, base, plan, saved, contracts, context):
    parent, permit, journal_key, journal = inputs(engine, rid, task, base, plan, saved, contracts)
    key = "candidate-plan-recheck/" + digest([parent.model_dump(), base, saved["recovery_permit"]])
    store, candidates = engine.store, engine.authoring.candidates
    record = store.get(rid, key)
    fresh = record is None
    if fresh:
        record = {"version": 1, "phase": "reserved", "previous": saved, "parent": parent.model_dump(),
            "base": base, "task": task.model_dump(), "plan": plan.model_dump(), "contracts": contracts,
            "journal_key": journal_key, "journal": journal, "permit": saved["recovery_permit"],
            "observation_id": ["plan_task_recheck", key, saved["recovery_permit"]],
            "permit_identity": permit_identity(permit), "authority_sources": engine.authority.identity(rid),
            "research": store.get(rid, "provider_research"),
            "task_state": store.get(rid, "task_state/" + task.id),
            "origin_state": store.task_origin_state(rid)}
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            def get(name):
                return store._submitted_answers(db, rid) if name == "authority/submitted-answers" else store.checkpoint_get_db(db, rid, name)
            if (get("develop/task/" + task.id) != saved or get(journal_key) != journal
                    or get(saved["recovery_permit"]) != permit or source_identity(get) != record["authority_sources"]
                    or get("provider_research") != record["research"]
                    or get("task_state/" + task.id) != record["task_state"]
                    or store.task_origin_state(rid) != record["origin_state"] or get(key) is not None):
                raise StateConflict("Plan task inspection changed before reservation")
            validate_integrated_source(store, rid, journal, Path(journal["integration"]))
            store._put(db, rid, key, record)
    if record.get("previous") != saved or record.get("contracts") != contracts:
        raise StateConflict("Plan task inspection reservation changed")
    if not record.get("merge"):
        start_merge = record["phase"] == "reserved"
        if start_merge:
            snapshot = engine.workspaces.snapshot_candidate(candidates, parent)
            record.update(phase="merging", snapshot=snapshot)
            store.checkpoint(rid, key, record)
        else:
            snapshot = record["snapshot"]
        if start_merge:
            merged = engine.workspaces.merge_candidate_trees(candidates, parent, snapshot, base)
        else:
            with store.connect() as db:
                rows = store.checkpoint_rows_db(db, rid, prefix="candidate-baseline-merge/")
            matches = [row for _, row in rows if row.get("candidate") == parent.model_dump()
                       and row.get("incoming") == base and row.get("snapshot") == snapshot["commit"]]
            if len(matches) != 1:
                raise StateConflict("Plan task inspection merge outcome unknown; no repeated merge or author")
            merged = {**engine.artifacts.json(matches[0]["receipt"]), "receipt": matches[0]["receipt"]}
        record.update(merge=merged, phase="merged")
        store.checkpoint(rid, key, record)
    if record["merge"]["conflicts"]:
        raise StateConflict("Plan task inspection merge conflicts require a separately scoped repair")
    new_source = "spec" not in record
    if new_source:
        generated = candidates.record(parent)["spec"]["generated_paths"]
        gap = journal.get("generator_input_gap") or {}
        if gap and gap["candidate"] == parent.model_dump():
            from .environment_generation import required_outputs
            from .profiles import ProjectProfile
            original = Path(parent.source)
            profile = ProjectProfile.detect(original, engine.config.load().project_profile)
            registered_inputs = {path for command in [*plan.runtime_prepare, *task.checks] for path in command.inputs}
            generated = sorted(set(generated) | (required_outputs(original, profile).keys() & registered_inputs))
        spec = CandidateSpec.for_run(store, run=rid, operation=key, stage="implement", purpose="task_plan_recheck",
            generation=saved["generation"], task=task.id, origin=task.origin_id or task.id,
            revision=str(saved["revision"]), allowed_paths=task.allowed_paths,
            generated_paths=generated,
            sensitive_paths=engine.config.load().sensitive_paths, permits=[saved["recovery_permit"]], contracts=contracts)
        record.update(spec=spec.model_dump(), phase="creating")
        store.checkpoint(rid, key, record)
    if not record.get("candidate"):
        if new_source:
            ref = candidates.create(CandidateSpec.model_validate(record["spec"]), base, parent=parent, initialization=record["merge"])
        else:
            with store.connect() as db:
                rows = store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
            matches = [row for _, row in rows if row.get("spec") == record["spec"] and row.get("parent") == parent.model_dump()
                       and row.get("initialization") == record["merge"]["receipt"]]
            if len(matches) != 1 or matches[0].get("status") == "INITIALIZING":
                raise StateConflict("Plan task inspection creation outcome unknown; no replacement candidate")
            ref = CandidateRef.model_validate(matches[0]["ref"])
        if candidates.record(ref)["status"] == "PREPARED":
            candidates.initialize_recheck(ref)
        candidates.require_initialization_observation(ref, candidates.record(ref))
        record.update(candidate=ref.model_dump(), phase="initialized")
        store.checkpoint(rid, key, record)
    ref = CandidateRef.model_validate(record["candidate"])
    data = candidates.record(ref)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        request = engine._candidate_task_request(rid, task, Path(ref.source), plan, context,
            store.get(rid, "task_state/" + task.id), saved.get("feedback", {}), saved)
        source = tree_hash(Path(ref.source))
    updated = {"output_protocol": "workspace-files-v1", "phase": "sealed", "candidate": ref.model_dump(),
        "workspace": ref.source, "source_hash": source, "base": base, "contracts": contracts,
        "authority_sources": record["authority_sources"], "generation": saved["generation"], "request": request,
        "previous_evidence": saved, "author_input": saved.get("author_input"),
        "recovery_permit": saved["recovery_permit"], "plan_recheck": key,
        "observation_id": record["observation_id"],
        "implementation": ImplementationMetadata(summary="Controller inspection after accepted plan amendment").model_dump()}
    require(engine, rid, task, base, plan, updated)
    guards, sources, _ = publication_guards(engine, rid, task, base, plan, updated, consumer=saved)
    # Reservation publication carries no verification or acceptance claim.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return store._submitted_answers(db, rid) if name == "authority/submitted-answers" else store.checkpoint_get_db(db, rid, name)
        if any(get(name) != value for name, value in guards.items()) or source_identity(get) != sources:
            raise StateConflict("Plan task inspection inputs changed before consumer publication")
        require(engine, rid, task, base, plan, updated, db=db)
        from .delivery_design_reentry import record_task_preparation
        record_task_preparation(engine, db, rid, task, record, saved, updated)
        store._put(db, rid, "develop/task/" + task.id, updated)
    return updated


def publication_guards(engine, rid, task, base, plan, saved, *, consumer=None):
    record, permit = require(engine, rid, task, base, plan, saved)
    guards = {saved["plan_recheck"]: record, record["journal_key"]: record["journal"],
        saved["recovery_permit"]: permit, "develop/task/" + task.id: deepcopy(saved if consumer is None else consumer),
        "provider_research": record["research"],
        "plan": plan.model_dump(), "task_state/" + task.id: engine.store.get(rid, "task_state/" + task.id)}
    guards.update({"rounds/" + owner: value for owner, value in record["origin_state"]["budgets"].items()})
    origins = deepcopy(record["origin_state"])
    owner = task.origin_id or task.id
    progress_key = "automation/observations/" + owner + "/" + digest(record["observation_id"])
    observation = engine.store.get(rid, progress_key)
    if observation and (saved.get("commit") or failure_context(task, saved, record, observation)):
        origins["budgets"][owner] = observation["budget_after"]
        guards.update({progress_key: observation, "automation/progress/" + owner: observation["state"],
                       "rounds/" + owner: observation["budget_after"]})
    return guards, record["authority_sources"], origins
