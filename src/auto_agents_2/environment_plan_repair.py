"""Repair the accepted check inputs for finite, controller-owned generators."""
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import AA2Error
from .faults import StateConflict
from .recovery import FailureRecord, RecoveryNeeded
from .util import digest


STEP = "environment_generator_inputs"
REASON = "为当前任务的既有检查补齐环境生成文件的输入路径，保留命令、作者权限及验收要求"


def plan_gap(task, ref, plan, outputs):
    owner = "develop/task/" + task.id
    return RecoveryNeeded(FailureRecord.create(kind="contract", component="plan", step=STEP,
        origin_id=task.origin_id or task.id, task_id=task.id, obligations=task.requirement_ids,
        evidence_refs=[owner, "plan"], evidence={"task": task.model_dump(), "candidate": ref.model_dump(),
            "plan_hash": digest(plan.model_dump()), "generator_outputs": outputs}))


def is_gap(failure):
    return (failure.kind, failure.component, failure.step) == ("contract", "plan", STEP)


def require_source(engine, run, failure, plan):
    from pathlib import Path

    from .candidate_workspace import CandidateRef
    from .environment_generation import missing_outputs, required_outputs
    from .profiles import ProjectProfile

    gap = failure.evidence
    ref = CandidateRef.model_validate(gap["candidate"])
    task = next((task for task in plan.tasks if task.id == failure.task_id), None)
    owner = engine.store.get(run, "develop/task/" + failure.task_id, {})
    if (task is None or ref.run != run or gap["task"] != task.model_dump()
            or gap["plan_hash"] != digest(plan.model_dump()) or owner.get("candidate") != ref.model_dump()
            or owner.get("phase") != "sealed"):
        raise StateConflict("Generator plan amendment no longer matches its accepted plan and task candidate")
    candidates = engine.authoring.candidates
    candidates.verify_seal(ref, ref.seal)
    data = candidates.execution_state(ref)
    work = Path(ref.source)
    profile = ProjectProfile.detect(work, engine.config.load().project_profile)
    inputs = {name for command in [*plan.runtime_prepare, *task.checks] for name in command.inputs}
    missing = {name: generator for name, generator in missing_outputs(data, required_outputs(work, profile)).items()
               if name not in inputs}
    if missing != gap["generator_outputs"] or not missing:
        raise StateConflict("Generator plan input omission no longer matches the sealed source")


_review_request = ContextVar("generator_input_plan_review", default=None)


@contextmanager
def review_source(store, ref, operation, context):
    if (context.get("failure") or {}).get("step") != STEP:
        yield
        return
    token = _review_request.set((store.root, ref, operation, digest(context), None))
    try:
        yield
    finally:
        _review_request.reset(token)


def bind_review_wire(store, ref, operation, raw, prepared, schema):
    from .models import strict_schema
    request = _review_request.get()
    if request is None:
        return
    if request != (store.root, ref, operation, digest(raw), None):
        raise StateConflict("Generator plan review lost its original request")
    _review_request.set((*request[:4], digest([prepared, strict_schema(schema)])))


def amendment_owner(store, get, rows, stage, context, schema, operation, access, data):
    """Connect only this controller-owned PlanPatch to ordinary native dispatch."""
    from .authoring import author_context
    from .candidate_workspace import CandidateSpec
    from .models import strict_schema
    from .plan_proposals import EvidencePlanMetadata

    spec = CandidateSpec.model_validate(data["spec"])
    if spec.purpose != "plan_amendment" or spec.contracts.get("delivery_plan_reentry"):
        return None
    active = get("recovery/active") or {}
    failure = active.get("failure") or {}
    if (failure.get("kind"), failure.get("component"), failure.get("step")) != ("contract", "plan", STEP):
        return None
    expected = f"recovery/patch/{failure['id']}/{active['attempt']}"
    key = "candidate/plan-amendment/" + expected.removeprefix("recovery/patch/")
    pending = get(key) or {}
    permit_key = active.get("permit")
    permit = get(permit_key or "") or {}
    ref = access.candidate
    if (spec.operation != expected or pending.get("spec") != data["spec"] or spec.permits != [permit_key]
            or permit.get("phase") != "started" or permit.get("action", {}).get("action") != "plan_patch"
            or permit.get("authority_failure") != failure
            or permit.get("authority_sources") != pending.get("authority_sources")
            or permit.get("plan_hash") != digest(get("plan")) or spec.contracts.get("base_plan") != permit["plan_hash"]
            or data.get("parent") or data.get("initialization")
            or pending.get("base_commit") != data.get("baseline_commit")
            or pending.get("context", {}).get("generator_input_gap") != failure["evidence"]):
        raise StateConflict("Generator input amendment lost its started permit or sealed plan owner")
    rows.update({"recovery/active": active, key: pending, permit_key: permit})
    if stage == "plan" and access.mode == "candidate_write":
        author_key = "authoring/" + digest([spec.operation, spec.generation])
        writer = get(author_key) or {}
        expected_context = author_context(spec, pending["context"])
        if (schema is not EvidencePlanMetadata or pending.get("phase") != "reserved"
                or operation != expected + "/workspace/1" or writer.get("status") != "dispatched"
                or writer.get("candidate") != ref.model_dump() or writer.get("access") != access.model_dump()
                or writer.get("context") != expected_context
                or any(context.get(name) != value for name, value in expected_context.items())):
            raise StateConflict("Generator plan author lost its reserved writer")
        rows[author_key] = writer
        return author_key, writer["attempt"], pending["authority_sources"]
    if stage == "review" and access.purpose == "plan_review":
        binding = pending.get("review_binding") or {}
        if (operation != expected.replace("recovery/patch/", "recovery/patch-review/", 1)
                or pending.get("phase") != "sealed" or data["status"] != "EXECUTION_AUTHORIZED"
                or pending.get("candidate") != ref.model_dump() or context.get("review_kind") != "plan_patch"
                or binding.get("operation") != operation or context.get("failure") != failure
                or _review_request.get() != (store.root, ref, operation, binding.get("context_hash"),
                                             digest([context, strict_schema(schema)]))):
            raise StateConflict("Generator plan review lost its independent sealed request")
        return key, digest([operation, ref.seal]), pending["authority_sources"]
    return None


def task_review_owner(get, rows, ref, data):
    """A reviewed plan correction can inspect the initialized source without a writer."""
    spec = data["spec"]
    task_key, record_key = "develop/task/" + spec["task"], spec["operation"]
    saved, record = get(task_key) or {}, get(record_key) or {}
    journal_key = record.get("journal_key")
    journal = get(journal_key or "") or {}
    gap = journal.get("generator_input_gap") or {}
    permit_key = saved.get("recovery_permit")
    permit = get(permit_key or "") or {}
    original = record.get("candidate") or {}
    if (not gap or gap["task"]["id"] != spec["task"] or gap["candidate"] != data.get("parent")
            or data.get("writer") or not data.get("initialization_observation")
            or saved.get("plan_recheck") != record_key
            or not original or {**original, "seal": ref.seal} != ref.model_dump()
            or original["seal"] not in data["seals"] or record.get("spec") != spec
            or record.get("journal") != journal or journal.get("phase") != "activated" or not journal.get("handoff_completed")
            or journal["plan"] != get("plan") or record.get("permit") != permit_key or spec["permits"] != [permit_key]
            or permit.get("phase") != "started" or permit.get("action", {}).get("action") != "repair"
            or permit.get("authority_transition", {}).get("journal") != journal_key
            or permit.get("authority_failure", {}).get("evidence") != gap
            or spec["task"] not in permit.get("outcome", {}).get("expected_tasks", [])
            or spec["task"] in permit.get("outcome", {}).get("tasks", {})
            or permit.get("authority_sources") != record.get("authority_sources")):
        raise StateConflict("Generator plan task review lost its initialized source or reviewed continuation")
    rows.update({task_key: saved, record_key: record, journal_key: journal, permit_key: permit})


def require_activation(journal, get):
    gap = journal.get("generator_input_gap")
    if gap is None or journal["phase"] == "activated":
        return
    active = get("recovery/active") or {}
    failure = active.get("failure") or {}
    permit = get(active.get("permit") or "") or {}
    task_id = gap["task"]["id"]
    snapshot = journal["snapshots"].get(task_id) or {}
    if ((failure.get("kind"), failure.get("component"), failure.get("step")) != ("contract", "plan", STEP)
            or failure.get("evidence") != gap or permit.get("authority_failure") != failure
            or permit.get("phase") != "started" or permit.get("action", {}).get("action") != "plan_patch"
            or snapshot.get("candidate") != gap["candidate"] or task_id not in journal["affected"]
            or task_id in journal["reopen"]):
        raise StateConflict("Generator plan activation lost its exact repair evidence and reviewed task")


def validate_plan_change(previous, candidate, patch, gap):
    """Accept only added exact inputs and the corresponding evidence value updates."""
    owner = gap["task"]["id"]
    outputs = set(gap["generator_outputs"])
    old = next(task for task in previous.tasks if task.id == owner)
    new = next((task for task in candidate.tasks if task.id == owner), None)
    globals_changed = any(getattr(patch, field) is not None for field in
                          ("final_checks", "runtime_prepare", "runtime_probes", "preview", "environment_file", "requirements_file"))
    if (not outputs or gap["task"] != old.model_dump() or gap["plan_hash"] != digest(previous.model_dump())
            or new is None or new.model_dump(exclude={"checks"}) != old.model_dump(exclude={"checks"})
            or len(new.checks) != len(old.checks) or [task.id for task in patch.upsert_tasks] != [owner]
            or patch.remove_tasks or globals_changed
            or patch.timing_corrections or patch.contract_corrections
            or candidate.model_dump(exclude={"tasks", "document", "document_refs", "output_protocol", "evidence_contract"})
            != previous.model_dump(exclude={"tasks", "document", "document_refs", "output_protocol", "evidence_contract"})
            or [task for task in candidate.tasks if task.id != owner] != [task for task in previous.tasks if task.id != owner]):
        raise AA2Error("Generator input amendment must preserve the accepted plan outside the affected check inputs")
    added = set()
    for before, after in zip(old.checks, new.checks, strict=True):
        extra = set(after.inputs) - set(before.inputs)
        if (after.model_dump(exclude={"inputs"}) != before.model_dump(exclude={"inputs"})
                or [path for path in after.inputs if path not in extra] != before.inputs
                or len(after.inputs) != len(before.inputs) + len(extra) or not extra <= outputs):
            raise AA2Error("Generator input amendment may only append the missing paths to existing checks")
        added.update(extra)
    if added != outputs:
        raise AA2Error("Generator input amendment must declare each missing generated path")
    if previous.evidence_contract is None:
        if candidate.evidence_contract.obligations:
            raise AA2Error("Generator input amendment cannot add evidence obligations")
        return
    obligations = [row.model_copy(update={"value": new.checks[row.index]})
                   if row.target == "checks" and row.task_id == owner else row
                   for row in previous.evidence_contract.obligations]
    if candidate.evidence_contract != previous.evidence_contract.model_copy(update={"obligations": obligations}):
        raise AA2Error("Generator input amendment must retain every evidence obligation and synchronize its check value")
