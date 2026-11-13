"""A named task repairs the retained final source; acceptance waits for both owners."""
from copy import deepcopy
from pathlib import Path

from . import candidate_exports
from .candidate_workspace import CandidateRef, CandidateSpec, SourceSeal, delta, source_identity_scope
from .faults import StateConflict
from .models import CheckResult, ReviewResult, parse_intake
from .review_authority import source_identity
from .util import digest
from .workspace import git, tree_hash

CONTRACT = "final_task_repair"
PURPOSE = "final_task_repair"


def owner(active):
    failure = active.get("failure", {}).get("evidence", {}).get("candidate_final_source")
    permit = active.get("permit")
    return "candidate/final-task-repair/" + digest([failure, permit]) if failure and permit else None


def retained_handoff(engine, rid, key, record):
    pending = engine.store.get(rid, key + "/candidate", {})
    if not pending.get("candidate"):
        return None
    ref = CandidateRef.model_validate(pending["candidate"])
    data = engine.authoring.candidates.record(ref)
    intent = data.get("handoff_intent")
    if intent is None:
        return None
    frozen = record["input"]
    if (pending.get("joint_owner") != key or not pending.get("final")
            or data["spec"] != record["author"]["spec"] or data.get("parent") != frozen["candidate"]
            or intent.get("before") != frozen["base"] or intent.get("target") != frozen["integration"]
            or intent.get("seal") != ref.seal or intent.get("acceptance") != data.get("acceptance")
            or intent.get("commit") != data.get("commit")):
        raise StateConflict("Joint final repair handoff does not belong to its fixed accepted successor")
    return ref  # handoff_candidate reconciles only the exact journaled before/after.


def require_inputs(engine, rid, key, record, *, handoff=None):
    """Own reservations have an explicit postimage; original guards are immutable."""
    if engine.store.get(rid, key) != record or record.get("version") != 1:
        raise StateConflict("Final task repair lost its fixed owner record")
    frozen = record.get("input", record)
    author = record.get("author")
    guards = {**frozen["guards"], **(author["postimages"] if author else {})}
    if (any(engine.store.get(rid, name) != value for name, value in guards.items())
            or engine.authority.identity(rid) != frozen["authority_sources"]
            or engine.store.task_origin_state(rid) != (author["origin_state"] if author else frozen["origin_state"])):
        raise StateConflict("Final task repair authority, answers, scope, permit or cumulative budget changed")
    parent = CandidateRef.model_validate(frozen["candidate"])
    data = engine.authoring.candidates.execution_state(parent)
    engine.authoring.candidates.verify_seal(parent, parent.seal)
    if (data != frozen["guards"]["workspace-candidate/" + parent.id]
            or data.get("acceptance") or data.get("pending_derivation") or data.get("pending_runtime")):
        raise StateConflict("Final task repair parent is no longer the complete unaccepted failure source")
    integration = Path(frozen["integration"])
    if handoff is not None:
        engine.workspaces.handoff_candidate(engine.authoring.candidates, handoff, integration)
    elif (git(integration, "rev-parse", "HEAD") != frozen["base"]
            or tree_hash(integration) != frozen["baseline_hash"]):
        raise StateConflict("Final task repair accepted integration preimage changed")
    return frozen, parent


def reserve_author(engine, rid, active, plan):
    from .candidate_final_recovery import reserve_task_repair
    key = owner(active)
    record = engine.store.get(rid, key) if key else None
    if record is None or not record.get("author"):
        key, record = reserve_task_repair(engine, rid, active, plan)
    frozen, parent = require_inputs(engine, rid, key, record,
        handoff=retained_handoff(engine, rid, key, record) if record.get("author") else None)
    if record.get("author"):
        return key, record
    if len(frozen["tasks"]) != 1:
        raise StateConflict("Multiple selected final repair writers need explicit serial ownership; retain the named permits")
    task = next(task for task in plan.tasks if task.id == frozen["tasks"][0]["id"])
    round_key = "rounds/" + (task.origin_id or task.id)
    prior = frozen["guards"][round_key] or {"round": 0, "stalled": 0, "failure": ""}
    reserved = {**prior, "round": prior["round"] + 1}
    permit_key = frozen["permit"]
    permit = frozen["guards"][permit_key]
    from .plan_revision import descendants
    affected = sorted(descendants(plan, [task.id]))
    permit_after = {**permit, "phase": "started", "outcome": {"expected_tasks": affected, "tasks": {}}}
    states = {}
    for task_id in affected:
        state_key = "task_state/" + task_id
        state = frozen["guards"][state_key] or {"version": 1, "revision": 1}
        states[state_key] = {**state, "revision": state.get("revision", 1) + 1,
                            "implementation": "needs_repair" if task_id == task.id else "accepted", "evidence": "stale"}
    spec = CandidateSpec.for_run(engine.store, run=rid, operation=key + "/author/" + task.id,
        stage="implement", purpose=PURPOSE, generation=reserved["round"], task=task.id,
        origin=task.origin_id or task.id, revision=str(states["task_state/" + task.id]["revision"]),
        allowed_paths=task.allowed_paths, permits=[permit_key], generated_paths=["AGENTS.md", "README.md"],
        sensitive_paths=engine.config.load().sensitive_paths,
        contracts={CONTRACT: key, "task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
                   "authority": digest(frozen["authority_sources"]), candidate_exports.GENERATOR: candidate_exports.CONTRACT})
    postimages = {round_key: reserved, permit_key: permit_after, **states,
                  "develop/done": sorted(set(frozen["guards"]["develop/done"] or []) - set(affected))}
    origins = deepcopy(frozen["origin_state"])
    origins["budgets"][task.origin_id or task.id] = reserved
    author = {"spec": spec.model_dump(), "parent": parent.model_dump(), "affected": affected,
              "postimages": postimages, "origin_state": origins}
    updated = {"version": 1, "phase": "author_reserved", "input": frozen, "author": author}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return (engine.store._submitted_answers(db, rid) if name == "authority/submitted-answers"
                    else engine.store.checkpoint_get_db(db, rid, name))
        if (get(key) != record or any(get(name) != value for name, value in frozen["guards"].items())
                or source_identity(get) != frozen["authority_sources"]):
            raise StateConflict("Final task repair reservation lost its original inputs")
        engine.authoring.candidates.verify_seal(parent, parent.seal)
        for name, value in {**postimages, key: updated}.items():
            engine.store._put(db, rid, name, value)
    return key, updated


def require_author(candidates, spec, commit, parent):
    key = spec.contracts.get(CONTRACT)
    record = candidates.store.get(spec.run, key, {}) if key else {}
    author, frozen = record.get("author", {}), record.get("input", {})
    if (record.get("phase") != "author_reserved" or author.get("spec") != spec.model_dump()
            or parent is None or parent.model_dump() != author.get("parent")
            or frozen.get("base") != commit or frozen.get("candidate") != parent.model_dump()):
        raise StateConflict("Final task author has no exact reserved successor source")
    guards = {**frozen["guards"], **author["postimages"]}
    if (any(candidates.store.get(spec.run, name) != value for name, value in guards.items())
            or source_identity(lambda name: candidates.store.authority_get(spec.run, name)) != frozen["authority_sources"]
            or candidates.store.task_origin_state(spec.run) != author["origin_state"]):
        raise StateConflict("Final task author inputs changed after its one round reservation")
    candidates.verify_seal(parent, parent.seal)


def inherited_paths(candidates, ref, data, spec):
    """Unchanged unaccepted inheritance is not accepted input or writer scope."""
    if spec.purpose != PURPOSE:
        return set()
    key = spec.contracts.get(CONTRACT)
    record = candidates.store.get(ref.run, key, {}) if key else {}
    author, frozen = record.get("author", {}), record.get("input", {})
    if (spec.stage != "implement" or author.get("spec") != spec.model_dump()
            or data.get("parent") != author.get("parent") or frozen.get("candidate") != data.get("parent")
            or frozen.get("base") != data["baseline"]["commit"] or record.get("phase") != "author_reserved"):
        raise StateConflict("Final task repair lacks its exact parent and narrow named-task contract")
    parent = CandidateRef.model_validate(data["parent"])
    previous = candidates.execution_state(parent)
    parent_seal = candidates.verify_seal(parent, parent.seal)
    if (previous != frozen["guards"].get("workspace-candidate/" + parent.id)
            or data["baseline"] != candidates.artifacts.json(ref.baseline)
            or previous["baseline"] != candidates.artifacts.json(parent.baseline)
            or data["baseline"]["accepted_entries"] != previous["baseline"]["accepted_entries"]
            or previous.get("acceptance") or previous.get("pending_derivation") or previous.get("pending_runtime")):
        raise StateConflict("Final task repair inherited a changed or unfinished final parent")
    candidates._require_generated_scope(parent, previous, parent_seal)
    initial = SourceSeal.model_validate(candidates.artifacts.json(data["input_seal"]))
    current = candidates.verify_seal(ref, ref.seal)
    accepted = previous["baseline"]["accepted_entries"]
    if (initial.predecessor != parent.seal or initial.entries != parent_seal.entries
            or initial.delta != delta(accepted, initial.entries) or current.delta != delta(accepted, current.entries)):
        raise StateConflict("Final task repair initial files differ from its complete failed final seal")
    # The outer precheck still checks every author delta, type and mode. Only
    # exact unchanged parent deltas may cross the task's scope boundary here.
    return {row["path"] for row in parent_seal.delta
            if current.entries.get(row["path"]) == parent_seal.entries.get(row["path"])}


def require_acceptance(candidates, ref, data):
    spec = CandidateSpec.model_validate(data["spec"])
    key = spec.contracts.get(CONTRACT)
    record = candidates.store.get(ref.run, key, {}) if key else {}
    pending = candidates.store.get(ref.run, key + "/candidate", {}) if key else {}
    tasks = record.get("author", {}).get("affected", [])
    observations = pending.get("task_observations", {})
    if (not tasks or set(observations) != set(tasks) or pending.get("candidate") != ref.model_dump()
            or pending.get("spec") != spec.model_dump() or not pending.get("final")):
        raise StateConflict("Joint acceptance is missing a named task or final consumer")
    require_author(candidates, spec, data["baseline"]["commit"], CandidateRef.model_validate(data["parent"]))
    inherited_paths(candidates, ref, data, spec)
    for gate, field in (("formal_checks", "checks_ref"), ("implementation_review", "review_ref")):
        proof = candidates.artifacts.json(data.get("gates", {}).get(gate, {}))
        if proof.get("evidence") != [observations[task].get(field) for task in tasks]:
            raise StateConflict("Joint acceptance task gate does not cover every affected task")
    for task, observation in observations.items():
        checks = candidates.artifacts.json(observation.get("checks_ref", {}))
        review = candidates.artifacts.json(observation.get("review_ref", {}))
        if (observation.get("phase") != "completed" or observation.get("candidate") != ref.model_dump()
                or checks.get("task") != task or checks.get("binding", {}).get("candidate") != ref.model_dump()
                or checks.get("checks") != observation.get("checks")
                or review.get("result") != observation.get("review") or observation.get("review", {}).get("approved") is not True):
            raise StateConflict("Joint task acceptance differs from its independently reviewed source observation")


def accepted_task(engine, rid, task, saved, base, plan):
    """Consume an exact published joint result without treating it as a plan rename."""
    key = saved.get("final_task_repair")
    if not key or saved.get("phase") != "accepted" or base not in {saved.get("base"), saved.get("commit")}:
        return None
    record = engine.store.get(rid, key, {})
    pending = engine.store.get(rid, record.get("consumer", ""), {})
    ref = CandidateRef.model_validate(saved["candidate"])
    data = engine.authoring.candidates.execution_state(ref)
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    expected = {"task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
                "authority": digest(engine.authority.identity(rid))}
    policy = engine.store.get(rid, "skills/policy")
    if policy:
        expected["task_skill_policy"] = policy["hash"]
    observation = pending.get("task_observations", {}).get(task.id, {})
    state = engine.store.get(rid, "task_state/" + task.id, {})
    permit = engine.recovery_policy.validate_consumption(rid, saved.get("recovery_permit"), expected={"repair"})
    outcome = (permit or {}).get("outcome", {}).get("tasks", {}).get(task.id, {})
    if (record.get("phase") != "published" or pending.get("phase") != "published"
            or task.id not in record.get("author", {}).get("affected", [])
            or pending.get("candidate") != ref.model_dump() or data["spec"] != record["author"]["spec"]
            or saved.get("contracts") != expected or not data.get("acceptance")
            or data.get("commit") != saved.get("commit") or pending.get("commit") != saved["commit"]
            or saved.get("authority_sources") != engine.authority.identity(rid)
            or engine.store.get(rid, "develop/task/" + task.id) != saved
            or state.get("implementation") != "accepted" or state.get("evidence") != "valid"
            or observation.get("phase") != "completed" or observation.get("checks") != saved.get("checks")
            or observation.get("review") != saved.get("review") or not saved.get("review", {}).get("approved")
            or not permit or permit.get("phase") != "completed" or outcome.get("status") != "verified"
            or outcome.get("commit") != saved["commit"] or outcome.get("source_hash") != saved.get("source_hash")):
        raise StateConflict("Published joint task result lost its exact task, authority or completed permit")
    engine.recovery_policy.completed_outcome(rid, saved["recovery_permit"])
    return saved["commit"]


def completed_checks(engine, ref, binding, environment, observation):
    """Recover only a completed owned batch; never dispatch from a missing row."""
    from .evidence import reusable
    from .models import Command
    from .review_evidence import consumer_key
    key = "candidate-verification/" + digest([binding.model_dump(), observation["operation"]])
    saved = engine.store.get(ref.run, key)
    if not saved or saved.get("binding") != binding.model_dump() or observation.get("binding") != binding.model_dump():
        raise StateConflict("Joint task checks have no exact durable candidate verification reservation")
    batch_key = "verification/batches/" + key
    batch = engine.store.get(ref.run, batch_key)
    if saved.get("status") == "completed":
        rows = saved["checks"]
    elif (saved.get("status") == "started" and batch and batch.get("phase") == "completed"
            and batch.get("commands") == binding.commands and batch.get("environment_hash") == environment.fingerprint
            and batch.get("source_hash") == tree_hash(Path(ref.source))):
        rows = batch["checks"]
    else:
        raise StateConflict("Joint task check completion is unknown or interrupted; do not repeat commands")
    checks = [CheckResult.model_validate(row) for row in rows]
    commands = [Command.model_validate(row) for row in binding.commands]
    if not reusable(commands, checks, Path(ref.source), environment, engine.artifacts).allowed:
        raise StateConflict("Completed joint check evidence is no longer valid")
    candidates = engine.authoring.candidates
    candidates.verify_seal(ref, ref.seal)
    if candidates.execution_inputs(ref, binding.mounts) != binding.input_identities:
        raise StateConflict("Joint task check execution inputs changed before completion reconciliation")
    task = type("TaskConsumer", (), {"id": observation["task"]})()
    expected_consumer = {"phase": "pending", "observation": digest(rows), "checks": rows}
    if engine.store.get(ref.run, consumer_key(task)) != expected_consumer:
        raise StateConflict("Joint task check consumer was replaced or lost")
    if saved["status"] != "completed":
        current = candidates.record(ref)
        with engine.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            guards = {key: saved, batch_key: batch, "workspace-candidate/" + ref.id: current,
                      consumer_key(task): expected_consumer}
            if any(engine.store.checkpoint_get_db(db, ref.run, name) != value for name, value in guards.items()):
                raise StateConflict("Joint task completed batch changed during reconciliation")
            candidates.verify_seal(ref, ref.seal)
            engine.store._put(db, ref.run, key, {**saved, "status": "completed", "checks": rows,
                "reconciled_batch": {"key": batch_key, "identity": digest(batch)}})
    return checks


async def resume(engine, rid, active, plan):
    """Continue the one reserved successor, retaining all stages before acceptance."""
    key, record = reserve_author(engine, rid, active, plan)
    frozen, parent = require_inputs(engine, rid, key, record, handoff=retained_handoff(engine, rid, key, record))
    author = record["author"]
    consumer = key + "/candidate"
    pending = engine.store.get(rid, consumer)
    if pending is None:
        original = frozen["guards"]["candidate/readme"]
        task = next(task for task in plan.tasks if task.id == author["spec"]["task"])
        feedback = {"failure": active["failure"], "controller_recovery": active["decision"]}
        task_records = {}
        parent_data = engine.authoring.candidates.record(parent)
        with source_identity_scope(parent, parent_data["spec"]["sensitive_paths"], parent_data["placeholders"]):
            for task_id in author["affected"]:
                selected = next(row for row in plan.tasks if row.id == task_id)
                previous = frozen["guards"]["develop/task/" + task_id] or {}
                state = author["postimages"]["task_state/" + task_id]
                current = {**previous, "previous_evidence": previous, "recovery_permit": frozen["permit"],
                    "feedback": feedback, "revision": state["revision"], "base": frozen["base"],
                    "phase": "authoring" if task_id == task.id else "reverify", "output_protocol": "workspace-files-v1",
                    "source_hash": tree_hash(Path(parent.source)), "authority_sources": frozen["authority_sources"],
                    "contracts": {"task": digest(selected.model_dump()), "plan": digest(plan.model_dump()),
                                  "authority": digest(frozen["authority_sources"])}}
                policy = engine.store.get(rid, "skills/policy")
                if policy:
                    current["contracts"]["task_skill_policy"] = policy["hash"]
                current.pop("commit", None)
                current["request"] = engine._candidate_task_request(rid, selected, Path(parent.source), plan,
                    deepcopy(original["request"]), state, feedback, current)
                if task_id == task.id:
                    from .task_feedback import author_input
                    current.update(generation=author["spec"]["generation"],
                        observation_id=["implementation", selected.origin_id or selected.id, author["spec"]["generation"]])
                    current["author_input"] = author_input(engine, rid, selected, current, feedback, capture="author_invocation")
                else:
                    current["observation_id"] = ["recheck", active["failure"]["id"], active["attempt"], task_id]
                task_records[task_id] = current
        request = task_records[task.id]["request"]
        pending = {"version": 1, "output_protocol": "workspace-files-v1", "phase": "reserved",
            "spec": author["spec"], "parent": parent.model_dump(), "base": frozen["base"],
            "baseline_hash": frozen["baseline_hash"], "request": request,
            "authority_sources": frozen["authority_sources"], "origin_state": author["origin_state"],
            "research": original["research"], "previous_verification_binding": original["previous_verification_binding"],
            "documentation_base": original.get("documentation_base", original["metadata"]),
            "review_operation": key + "/final-review", "joint_owner": key, "task_records": task_records}
        engine.store.checkpoint(rid, consumer, pending)
    from .candidate_final import CandidateFinal
    from .candidate_workspace import WorkspaceAccess, execution_scope
    from .verification import passed

    class JointFinal(CandidateFinal):
        checks_gate = "final_checks"

        def require_inputs(self, run, integration, value):
            child = CandidateRef.model_validate(value["candidate"]) if value.get("candidate") else None
            handoff = child if child and self.candidates.record(child).get("handoff_receipt", {}).get("status") == "completed" else None
            require_inputs(engine, run, key, record, handoff=handoff)
            super().require_inputs(run, integration, value)

        def failure_observation(self, run, value, ref, failure):
            from .recovery import FailureRecord
            from .review_evidence import ReviewEvidence, consumer_key
            if failure.evidence.get("execution_interrupted") or failure.step == "execution_interrupted":
                raise StateConflict("Joint repair execution has no durable completion; retain its original reservation")
            self.require_inputs(run, Path(frozen["integration"]), value)
            data = self.candidates.execution_state(ref)
            if data.get("acceptance"):
                raise StateConflict("An accepted joint candidate cannot be reclassified by a failed consumer")
            evidence = {**failure.evidence, "joint_failure": failure.model_dump(), "joint_owner": key}
            child = FailureRecord.create(kind=failure.kind, component="joint_final_task",
                origin_id="final", step="joint_task_" + failure.step if failure.task_id else failure.step,
                obligations=failure.obligations, reason_code=failure.reason_code, evidence=evidence,
                evidence_refs=list(dict.fromkeys([self.key, *failure.evidence_refs])))
            history_key = "recovery/count/" + child.id
            history = self.store.get(run, history_key, 0)
            child = child.model_copy(update={"version": 2, "observation_id": digest([run, child.id, history + 1])})
            retained = {**deepcopy(value), "phase": "rejected", "joint_rejection": child.model_dump()}
            source = {"version": 1, "run": run, "consumer": "candidate/readme", "pending": retained,
                "candidate": ref.model_dump(), "failure": child.model_dump(),
                "environment": self.store.get(run, "candidate-environment/" + ref.id)}
            receipt = self.artifacts.put(source, "candidate_final_failure")
            child = child.model_copy(update={"evidence": {**child.evidence, "candidate_final_source": receipt}})
            outcome = {"status": "rejected", "expected_tasks": author["affected"],
                "tasks": {task_id: {"status": "not_accepted", "evidence": self.key} for task_id in author["affected"]},
                "successor_failure": child.id, "candidate_final_source": receipt}
            updates = engine.recovery_policy.completion_updates(run, frozen["permit"], outcome)
            updates.update({self.key: retained, "candidate/readme": retained,
                key: {**record, "phase": "rejected", "consumer": self.key, "failure": child.model_dump()},
                "candidate/final-failure/" + receipt["hash"]: receipt,
                "candidate/final-failure-current/" + ref.id: receipt,
                history_key: history + 1,
                "recovery/active": {"version": 2, "failure": child.model_dump(), "attempt": history + 1},
                f"recovery/failures/{child.id}/{history + 1}": child.model_dump(),
                f"recovery/completed/{active['failure']['id']}/{active['attempt']}": {
                    **active, "phase": "completed", "outcomes": outcome}})
            expected = {**frozen["guards"], **author["postimages"], key: record, self.key: value,
                "workspace-candidate/" + ref.id: data, "candidate-environment/" + ref.id: source["environment"],
                history_key: self.store.get(run, history_key)}
            task = next((task for task in plan.tasks if task.id == failure.task_id), None)
            checks = failure.evidence.get("checks", [])
            ReviewEvidence(self.store).complete(run, consumer_key(task), checks, updates=updates, guards=expected,
                authority_sources=frozen["authority_sources"], origin_state=author["origin_state"],
                source_candidate=ref.model_dump())
            return child

        async def implementation_gates(self, run, value, ref, current_plan, context, environment):
            work = Path(ref.source)
            observations = value.setdefault("task_observations", {})
            for task_id in author["affected"]:
                task = next(task for task in current_plan.tasks if task.id == task_id)
                commands = engine._task_commands(run, task, work, current_plan)
                binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
                old = frozen["guards"]["develop/task/" + task_id] or {}
                own = observations.get(task_id)
                if own is not None:
                    if own.get("phase") not in {"checking", "checks_completed", "reviewing", "completed"} or own.get("candidate") != ref.model_dump():
                        raise StateConflict("Joint task observation is rejected, unfinished or belongs to another source")
                    if own["phase"] == "completed":
                        checks = [CheckResult.model_validate(row) for row in own["checks"]]
                        if engine._verification_problem(run, commands, checks, work, environment,
                                phase="task", task=task, expected_source=value["source_hash"]):
                            raise StateConflict("Joint task observation lost its original source/environment evidence")
                        continue
                operation = key + "/task-checks/" + task_id
                if own is None:
                    observations[task_id] = {"phase": "checking", "candidate": ref.model_dump(), "task": task_id,
                        "operation": engine._verification_operation(run, commands, work, environment, task, operation=operation),
                        "binding": binding.model_dump()}
                    self.store.checkpoint(run, self.key, value)
                with execution_scope(binding, self.candidates):
                    source_hash = tree_hash(work)
                    checks = (await engine._checks(run, commands, work, environment, task, operation=operation) if own is None
                              else completed_checks(engine, ref, binding, environment, own) if own["phase"] == "checking"
                              else [CheckResult.model_validate(row) for row in own["checks"]])
                    observation = {**observations[task_id], "phase": "checks_completed", "candidate": ref.model_dump(),
                                   "checks": [row.model_dump() for row in checks]}
                    observations[task_id] = observation
                    value["source_hash"] = source_hash
                    self.store.checkpoint(run, self.key, value)
                    engine._replan_checks(run, "task/" + (task.origin_id or task.id), commands, checks, work, environment,
                                          defer_task_states=True)
                    production = {}
                    from .recovery import RecoveryNeeded, check_failure
                    problem = (check_failure(commands, checks, task=task, evidence_ref=self.key) if not passed(checks)
                               else engine._verification_problem(run, commands, checks, work, environment,
                                   phase="task", task=task, expected_source=source_hash, production_out=production))
                    if problem is not None:
                        observation["phase"] = "rejected"
                        self.store.checkpoint(run, self.key, value)
                        raise RecoveryNeeded(problem)
                    assessment = engine._verification_observation(commands, checks, environment, production)
                    task_record = {**value["task_records"][task_id], "checks": observation["checks"], "source_hash": source_hash}
                    proposal = value["metadata"] if task_id == author["spec"]["task"] else old.get("implementation", {})
                    review_context = engine._implementation_review_context(run, task, task_record, current_plan, context,
                        proposal, ref, assessment, environment, record_outcome=False)
                    review_context["reverification"] = task_id != author["spec"]["task"]
                    observation["verification_observation"] = assessment
                    operation = key + "/implementation-review/" + task_id
                    if observation.get("review_context") is not None and observation["review_context"] != review_context:
                        raise StateConflict("Retained independent task review inputs changed; do not issue a replacement review")
                    observation.update(phase="reviewing", review_context=review_context, review_operation=operation)
                    self.store.checkpoint(run, self.key, value)
                    self.require_inputs(run, Path(frozen["integration"]), value)
                    review = await engine._invoke("review", observation["review_context"], ReviewResult, work, run, operation,
                        fresh=True, interactive_retry=False,
                        workspace_access=WorkspaceAccess(mode="read_only", purpose="implementation_review",
                                                        candidate=ref, input_seal=ref.seal))
                    self.candidates.verify_seal(ref, ref.seal)
                    self.require_inputs(run, Path(frozen["integration"]), value)
                    observation.update(phase="completed" if review.approved else "rejected", review=review.model_dump(),
                        checks_ref=self.artifacts.put({"task": task_id, "binding": binding.model_dump(), "checks": observation["checks"]},
                                                      "candidate_formal_checks"),
                        review_ref=self.artifacts.put(self.store.get(run, "invocation/" + operation), "candidate_implementation_review"))
                    self.store.checkpoint(run, self.key, value)
                    if not review.approved:
                        from .recovery import RecoveryNeeded
                        raise RecoveryNeeded(engine._task_failure(run, task,
                            {"checks": observation["checks"], "review": review.model_dump()},
                            kind="review", step="review", record_outcome=False))
            self.candidates.retain_gate(ref, "formal_checks", [observations[t]["checks_ref"] for t in author["affected"]], passed=True)
            self.candidates.retain_gate(ref, "implementation_review", [observations[t]["review_ref"] for t in author["affected"]], passed=True)

        def revalidate_implementation(self, run, value, ref, current_plan, environment):
            work = Path(ref.source)
            for task_id, observation in value["task_observations"].items():
                task = next(task for task in current_plan.tasks if task.id == task_id)
                commands = engine._task_commands(run, task, work, current_plan)
                checks = [CheckResult.model_validate(row) for row in observation["checks"]]
                production = {}
                binding = self.candidates.execution_binding(ref, commands, environment=environment.execution_binding())
                with execution_scope(binding, self.candidates):
                    if (engine._verification_problem(run, commands, checks, work, environment, phase="task", task=task,
                            expected_source=value["source_hash"], production_out=production)
                            or engine._verification_observation(commands, checks, environment, production)
                                != observation.get("verification_observation")):
                        raise StateConflict("Joint task's reviewed evidence changed before final acceptance; do not refresh its verdict")

        def consumer_guards(self, run, value):
            from .review_evidence import consumer_key
            return {consumer_key(next(task for task in plan.tasks if task.id == task_id)): {
                "phase": "pending", "observation": digest(observation["checks"]), "checks": observation["checks"]}
                for task_id, observation in value["task_observations"].items()}

        def consumer_updates(self, run, value, ref, commit, binding):
            self.require_inputs(run, Path(frozen["integration"]), value)
            self.revalidate_implementation(run, value, ref, plan, self.environment(run, value))
            updates, outcomes = {}, {}
            for task_id in author["affected"]:
                previous = frozen["guards"]["develop/task/" + task_id]
                observation = value["task_observations"][task_id]
                task_key = "develop/task/" + task_id
                updates[task_key] = {**value["task_records"][task_id], "phase": "accepted",
                    "candidate": ref.model_dump(), "commit": commit, "workspace": ref.source, "base": frozen["base"],
                    "implementation": value["metadata"] if task_id == author["spec"]["task"] else previous.get("implementation"),
                    "checks": observation["checks"], "review": observation["review"], "source_hash": binding["source_hash"],
                    "previous_evidence": previous, "recovery_permit": frozen["permit"], "final_task_repair": key}
                state_key = "task_state/" + task_id
                updates[state_key] = {**author["postimages"][state_key], "implementation": "accepted", "evidence": "valid"}
                outcomes[task_id] = {"status": "verified", "commit": commit,
                                     "source_hash": binding["source_hash"], "evidence": task_key}
            result = {"expected_tasks": author["affected"], "tasks": outcomes}
            updates.update(engine.recovery_policy.completion_updates(run, frozen["permit"], result))
            for name, observed in self.consumer_guards(run, value).items():
                updates[name] = {"phase": "consumed", "observation": observed["observation"]}
            published = {**value, "phase": "published", "commit": commit, "publication_binding": binding}
            updates.update({"candidate/readme": published, "develop/done": frozen["guards"]["develop/done"],
                "recovery/active": None, key: {**record, "phase": "published", "consumer": self.key, "commit": commit},
                f"recovery/completed/{active['failure']['id']}/{active['attempt']}": {
                    **active, "phase": "completed", "joint_candidate": ref.model_dump(), "consumer": self.key}})
            return updates

    guards = {**frozen["guards"], **author["postimages"], key: record}
    from .candidate_final_recovery import author_scope
    with author_scope():
        return await JointFinal(engine, key=consumer).execute(rid, Path(frozen["integration"]), plan,
            deepcopy(frozen["guards"]["candidate/readme"]["request"]), parse_intake(engine.store.get(rid, "clarify")),
            engine.store.get(rid, "clarify"), plan.mode == "verification_only", deliver=False,
            publication_guards=guards)
