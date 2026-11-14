"""Reassess a task verdict without dropping the accepted candidate identity."""
from pathlib import Path

from .candidate_workspace import CandidateRef, WorkspaceAccess, execution_scope, source_identity_scope
from .environment import Environment
from .faults import StateConflict
from .models import CheckResult, ReviewResult, parse_plan
from .preview_evidence import PreviewEvidence
from .recovery import RecoveryNeeded
from .review_authority import source_identity
from .review_evidence import ReviewEvidence, consumer_key
from .source_history import SourceHistory
from .util import digest
from .workspace import git, path_allowed, tree_hash


def _contracts(engine, rid, task, plan):
    result = {"task": digest(task.model_dump()), "plan": digest(plan.model_dump()),
              "authority": digest(engine.authority.identity(rid))}
    policy = engine.store.get(rid, "skills/policy")
    if policy is not None:
        result["task_skill_policy"] = policy["hash"]
    return result


def reserve(engine, rid, task, saved, integration):
    store, candidates = engine.store, engine.authoring.candidates
    plan = parse_plan(store.get(rid, "plan"))
    sources = engine.authority.identity(rid)
    contracts = _contracts(engine, rid, task, plan)
    ref = CandidateRef.model_validate(saved["candidate"])
    data = candidates.execution_state(ref)
    if saved.get("candidate_reaudit_receipt"):
        require_completed(engine, rid, task, saved)
    state_key = "task_state/" + task.id
    state = store.get(rid, state_key, {})
    if (saved.get("contracts") != contracts or data["spec"]["contracts"] != contracts
            or data["spec"]["task"] != task.id or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["allowed_paths"] != task.allowed_paths
            or data.get("commit") != saved.get("commit") or not data.get("acceptance")
            or state.get("implementation") != "accepted" or state.get("evidence") != "valid"
            or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict("Candidate authority transition needs its own source/contract reconciliation; identity retained")
    candidates.verify_seal(ref, ref.seal)
    with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
        if tree_hash(Path(ref.source)) != saved["source_hash"]:
            raise StateConflict("Candidate verdict reassessment source changed")
    if integration is None or not engine.workspaces.is_ancestor(saved["commit"], git(integration, "rev-parse", "HEAD")):
        raise StateConflict("Candidate verdict reassessment lost its accepted integration ancestry")
    base = git(integration, "rev-parse", "HEAD")
    if (git(integration, "status", "--porcelain", "--untracked-files=all") or any(
            path_allowed(path, task.allowed_paths) for path in git(integration, "diff", "--name-only", saved["commit"], base).splitlines())):
        raise StateConflict("Accepted task scope changed in integration; fresh validation needs its own permit")
    gate = engine.artifacts.json(data["gates"]["formal_checks"])
    evidence = engine.artifacts.json(gate["evidence"][0])
    if (gate.get("seal") != ref.seal or evidence.get("binding", {}).get("candidate") != ref.model_dump()
            or evidence.get("checks") != saved.get("checks")):
        raise StateConflict("Task consumer checks differ from immutable candidate acceptance")
    environment = store.get(rid, "candidate-environment/" + ref.id)
    if not environment or environment.get("status") != "completed" or environment.get("final_seal") != ref.seal:
        raise StateConflict("Candidate verdict reassessment lacks its completed same-source environment")
    key = "candidate-task-reaudit/" + digest([ref.model_dump(), saved, sources])
    task_key = "develop/task/" + task.id
    updated = {**saved, "phase": "reaudit", "candidate_reaudit": key}
    stale = {**state, "evidence": "stale"}
    record = {"version": 1, "phase": "reserved", "previous": saved, "consumer": updated,
        "candidate_record": data, "authority_sources": sources, "contracts": contracts,
        "integration": str(integration), "base": base, "state": stale,
        "integration_source": {"path": str(integration), "head": base, "source_hash": tree_hash(integration)},
        "rounds": store.get(rid, "rounds/" + (task.origin_id or task.id)),
        "environment": environment}
    done = store.get(rid, "develop/done", [])
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        def get(name):
            return store._submitted_answers(db, rid) if name == "authority/submitted-answers" else store.checkpoint_get_db(db, rid, name)
        guards = {task_key: saved, "plan": plan.model_dump(), state_key: state, "develop/done": done,
            "rounds/" + (task.origin_id or task.id): record["rounds"],
            "workspace-candidate/" + ref.id: data, "candidate-environment/" + ref.id: record["environment"]}
        if any(get(name) != value for name, value in guards.items()) or source_identity(get) != sources:
            raise StateConflict("Task changed before verdict reassessment reservation")
        candidates.verify_seal(ref, ref.seal)
        if (git(integration, "rev-parse", "HEAD") != base
                or tree_hash(integration) != record["integration_source"]["source_hash"]
                or git(integration, "status", "--porcelain", "--untracked-files=all")):
            raise StateConflict("Integration changed before verdict reassessment reservation")
        store._put(db, rid, "authority/task-history/" + task.id + "/" + digest(saved), saved)
        store._put(db, rid, key, record)
        store._put(db, rid, task_key, updated)
        store._put(db, rid, state_key, stale)
        store._put(db, rid, "develop/done", [value for value in done if value != task.id])
    return updated


async def complete(engine, rid, task, saved, base, plan, context):
    store, candidates = engine.store, engine.authoring.candidates
    key = saved["candidate_reaudit"]
    record = store.get(rid, key, {})
    ref = CandidateRef.model_validate(saved["candidate"])
    data = candidates.execution_state(ref)
    environment_record = store.get(rid, "candidate-environment/" + ref.id)
    if (record.get("version") != 1 or record.get("consumer") != saved or record.get("base") != base
            or record.get("candidate_record") != data or record.get("authority_sources") != engine.authority.identity(rid)
            or record.get("contracts") != _contracts(engine, rid, task, plan)
            or record.get("state") != store.get(rid, "task_state/" + task.id)
            or record.get("rounds") != store.get(rid, "rounds/" + (task.origin_id or task.id))
            or record.get("environment") != environment_record or not environment_record
            or environment_record.get("status") != "completed" or environment_record.get("final_seal") != ref.seal):
        raise StateConflict("Candidate verdict reassessment input changed; preserve its original reservation")
    integration = Path(record["integration"])
    if git(integration, "rev-parse", "HEAD") != base or git(integration, "status", "--porcelain", "--untracked-files=all"):
        raise StateConflict("Candidate verdict reassessment integration changed")
    raw = environment_record["environment"]
    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    if not engine.environments.valid(environment.prefix, environment.fingerprint):
        raise StateConflict("Candidate verdict reassessment cannot reinstall a changed environment")
    work = Path(ref.source)
    commands = engine._task_commands(rid, task, work, plan)
    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
    with execution_scope(binding, candidates):
        checks = [CheckResult.model_validate(row) for row in saved["checks"]]
        observation = engine._require_task_evidence(rid, task, saved, commands, checks, work, environment)
        if not ReviewEvidence(store).retain(rid, consumer_key(task), saved["checks"]):
            raise StateConflict("Candidate verdict reassessment requires retained formal evidence")
        request = {**saved["request"], **engine._task_approval_context(rid, work, context),
            **engine._task_design_context(rid, work), "review_kind": "implementation",
            "implementation": saved["implementation"], "candidate_seal": ref.seal,
            "actual_source": candidates.verify_seal(ref, ref.seal).model_dump(),
            "project": engine.contexts.build(work, scopes=task.allowed_paths),
            "source_history": SourceHistory(engine).collect_task(rid, work, task),
            "checks": saved["checks"], "source_hash": saved["source_hash"], "verification_observation": observation}
        preview = PreviewEvidence(engine).context(rid, work, plan, environment, task_id=task.id)
        if saved.get("preview_permit") and not preview:
            raise StateConflict("Candidate verdict reassessment lost its required preview evidence")
        request.update(preview)
        review = await engine._invoke("review", request, ReviewResult, work, rid, key + "/review", fresh=True,
            interactive_retry=False, workspace_access=WorkspaceAccess(mode="read_only", purpose="implementation_review",
                candidate=ref, input_seal=ref.seal))
        engine._require_task_evidence(rid, task, saved, commands, checks, work, environment)
        engine._task_approval_context(rid, work, context)
        engine._task_design_context(rid, work)
        updated = {**record["previous"], "review": review.model_dump(), "candidate_reaudit_receipt": key}
        if not review.approved:
            updated.update(phase="rejected", previous_evidence=record["previous"])
            updated.pop("commit", None)
            updated.pop("candidate_reaudit_receipt", None)
        guards = {key: record, "develop/task/" + task.id: saved, "workspace-candidate/" + ref.id: data,
                  "candidate-environment/" + ref.id: environment_record, "task_state/" + task.id: record["state"],
                  "rounds/" + (task.origin_id or task.id): record["rounds"]}
        ReviewEvidence(store).complete(rid, consumer_key(task), saved["checks"], guards=guards,
            authority_sources=record["authority_sources"], source_candidate=ref.model_dump(),
            integration_source=record["integration_source"], updates={
                key: {**record, "phase": "completed" if review.approved else "rejected",
                      "review": review.model_dump(), "commit": saved["commit"]},
                "develop/task/" + task.id: updated,
                "task_state/" + task.id: {**record["state"], "evidence": "valid" if review.approved else "failed"}})
        if not review.approved:
            raise RecoveryNeeded(engine._task_failure(rid, task, updated, kind="review", step="authority_reaudit",
                                                     record_outcome=False))
    return saved["commit"]


def require_completed(engine, rid, task, saved, *, base=None):
    record = engine.store.get(rid, saved["candidate_reaudit_receipt"], {})
    if (record.get("phase") != "completed" or record.get("review") != saved.get("review")
            or record.get("commit") != saved.get("commit")
            or record.get("previous", {}).get("candidate") != saved.get("candidate")
            or record.get("previous", {}).get("checks") != saved.get("checks")
            or record.get("contracts") != saved.get("contracts")
            or record.get("contracts") != _contracts(engine, rid, task, parse_plan(engine.store.get(rid, "plan")))
            or base is not None and base != record.get("base")
            or not engine.authority.reusable(rid, saved.get("review", {}))):
        raise StateConflict("Completed candidate verdict reassessment lost its exact current evidence")
    ref = CandidateRef.model_validate(saved["candidate"])
    if engine.authoring.candidates.execution_state(ref) != record.get("candidate_record"):
        raise StateConflict("Completed candidate verdict reassessment lost its original acceptance")
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    integration = Path(record["integration"])
    if (git(integration, "rev-parse", "HEAD") != record["base"]
            or tree_hash(integration) != record["integration_source"]["source_hash"]
            or git(integration, "status", "--porcelain", "--untracked-files=all")):
        raise StateConflict("Completed candidate verdict reassessment integration changed")
