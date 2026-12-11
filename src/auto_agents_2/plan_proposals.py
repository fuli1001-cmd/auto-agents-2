"""Source-bound evidence deltas for new plan amendments, never gate approval."""
from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field

from .errors import AA2Error
from .models import EvidenceContract, EvidenceObligation, Record, parse_plan
from .plan_revision import (
    EvidencePatchReview,
    PlanAmendment,
    PlanAmendmentMetadata,
    PlanPatch,
    PlanPatchMetadata,
)
from .util import digest

PROTOCOL_KEY = "controller_plan_proposal"


def protocol(output_protocol=None, *, design_impact=False):
    body = {"version": 1, "author_schema": "EvidencePlanPatch",
        "materializer": "evidence-delta-v1",
        "base": "Exact accepted plan and evidence contract hashes, revision and current source/catalog",
        "preserve": "Copy the frozen nonlegacy contract; no obligation rows in the author response",
        "amend": "Explicit add/replace/remove by stable ID; replace/remove require exact previous row hash",
        "gates": "Full PlanPatch validation, source/obligation preservation, independent review and CAS remain required"}
    if output_protocol == "workspace-files-v1":
        body.update(version=2, author_schema="EvidencePlanMetadata", output_protocol=output_protocol,
            document="Edit docs/aa2/plan.md in the candidate; the controller binds its sealed file reference")
    elif output_protocol is not None:
        raise AA2Error("Unknown plan author protocol")
    if design_impact:
        if output_protocol != "workspace-files-v1":
            raise AA2Error("Design impact requires a directly edited metadata plan")
        body.update(version=3, author_schema="DesignPlanMetadata", materializer="design-impact-evidence-v1",
                    design_impact="Exactly cover the frozen old task/global catalog; this is a proposal, not acceptance")
    return {**body, "hash": digest(body)}


def current_protocol(value):
    if not isinstance(value, dict) or value.get("output_protocol") not in {None, "workspace-files-v1"}:
        return False
    if value.get("version") == 3 and value.get("output_protocol") != "workspace-files-v1":
        return False
    return value == protocol(value.get("output_protocol"), design_impact=value.get("version") == 3)


def decision_protocol(snapshot, *, already_bound):
    """Do not upgrade a frozen question/decision while publishing new capability."""
    if snapshot:
        evidence = snapshot["request"]["evidence"]
        return {PROTOCOL_KEY: evidence[PROTOCOL_KEY]} if PROTOCOL_KEY in evidence else {}
    # Older pending decisions may predate request snapshots. Keep their absence.
    return {} if already_bound else {PROTOCOL_KEY: protocol()}


class PreserveEvidence(Record):
    mode: Literal["preserve"]
    base_contract_hash: str = Field(min_length=1)


class AddObligation(Record):
    operation: Literal["add"]
    obligation: EvidenceObligation


class ReplaceObligation(Record):
    operation: Literal["replace"]
    obligation_id: str = Field(min_length=1)
    previous_hash: str = Field(min_length=1)
    replacement: EvidenceObligation


class RemoveObligation(Record):
    operation: Literal["remove"]
    obligation_id: str = Field(min_length=1)
    previous_hash: str = Field(min_length=1)


class AmendEvidence(Record):
    mode: Literal["amend"]
    base_contract_hash: str = Field(min_length=1)
    changes: list[AddObligation | ReplaceObligation | RemoveObligation]


class EvidencePlanPatch(PlanAmendment):
    proposal_version: Literal[1]
    base_plan_hash: str = Field(min_length=1)
    evidence_update: PreserveEvidence | AmendEvidence


class EvidencePlanMetadata(PlanAmendmentMetadata):
    proposal_version: Literal[1]
    base_plan_hash: str = Field(min_length=1)
    evidence_update: PreserveEvidence | AmendEvidence


class DesignImpactRow(Record):
    id: str = Field(min_length=1)
    before_hash: str = Field(min_length=1)
    disposition: Literal["retain", "recheck", "repair"]
    reason: str = Field(min_length=1)
    task_ids: list[str] = []


class DesignPlanImpact(Record):
    version: Literal[1] = 1
    input_hash: str = Field(min_length=1)
    tasks: list[DesignImpactRow]
    globals: list[DesignImpactRow]


class DesignPlanMetadata(EvidencePlanMetadata):
    design_impact: DesignPlanImpact


class DesignPlanReview(EvidencePatchReview):
    proposed_impact_hash: str = Field(min_length=1)
    design_impact: DesignPlanImpact


def metadata_schema(spec):
    contracts = spec.contracts if hasattr(spec, "contracts") else spec.get("contracts", {})
    return DesignPlanMetadata if contracts.get("delivery_plan_reentry") else EvidencePlanMetadata


def design_impact_catalog(plan):
    """All old tasks and structured global obligations, never model-selected IDs."""
    body = plan.model_dump()
    tasks = [{"id": task.id, "before_hash": digest(task.model_dump())} for task in plan.tasks]
    omitted = {"tasks", "document", "document_refs", "summary", "output_protocol", "verified_sources"}
    globals_ = [{"id": "global:" + name, "before_hash": digest(value)}
                for name, value in sorted(body.items()) if name not in omitted]
    if plan.evidence_contract:
        globals_.extend({"id": "evidence:" + row.id, "before_hash": digest(row.model_dump())}
                        for row in plan.evidence_contract.obligations)
    return {"tasks": tasks, "globals": globals_}


def validate_design_impact(proposal, context):
    transition = context.get("delivery_design_transition")
    if (not isinstance(transition, dict) or transition.get("version") != 1
            or transition.get("binding") != digest({k: v for k, v in transition.items() if k != "binding"})
            or context[PROTOCOL_KEY] != protocol("workspace-files-v1", design_impact=True)
            or proposal.design_impact.input_hash != transition["binding"]):
        raise AA2Error("Design impact lost its exact controller transition/catalog binding")
    for name in ("tasks", "globals"):
        rows = getattr(proposal.design_impact, name)
        expected = {row["id"]: row for row in transition[name]}
        if (len(expected) != len(transition[name]) or len(rows) != len(expected)
                or {row.id for row in rows} != set(expected)
                or any(row.before_hash != expected[row.id]["before_hash"] for row in rows)):
            raise AA2Error("Design impact must cover each exact old " + name + " contract once")


def design_impact_sets(previous, candidate, review, *, structural=(), reopen=(), production=(), changed_paths=()):
    """Conservative controller obligations; no permission or semantic approval."""
    from .plan_revision import descendants
    from .workspace import path_allowed
    if not review.approved:
        raise AA2Error("Rejected impact review cannot select accepted task continuity")
    old = {task.id: task for task in previous.tasks}
    new = {task.id: task for task in candidate.tasks}
    if {row.id for row in review.design_impact.tasks} != set(old):
        raise AA2Error("Reviewed impact omitted an old task")
    seeds, repair = set(structural) | set(production), set(reopen) | (set(new) - set(old))
    unresolved = []
    for row in review.design_impact.tasks:
        targets = {row.id, *row.task_ids}
        if not targets <= (set(old) | set(new)):
            raise AA2Error("Reviewed impact names an unknown task target")
        if row.disposition != "retain":
            seeds |= targets
        if row.disposition == "repair":
            repair |= targets & set(new)
    for row in review.design_impact.globals:
        targets = set(row.task_ids)
        if not targets <= set(new):
            raise AA2Error("Global impact cannot invent task responsibility")
        if row.disposition != "retain":
            seeds |= targets or set(new)
        if row.disposition == "repair":
            if targets:
                repair |= targets
            else:
                unresolved.append(row.id)  # A global claim cannot grant a broad writer.
    changed = set(changed_paths)
    for task_id, task in {**old, **new}.items():
        if not changed:
            continue
        commands = [*old[task_id].checks, *new[task_id].checks] if task_id in old and task_id in new else task.checks
        inputs = [path for command in commands for path in command.inputs]
        scopes = [*inputs, *task.allowed_paths]
        noncanonical = any(not path.rstrip("/") or "\\" in path or PurePosixPath(path).is_absolute()
            or PurePosixPath(path).as_posix() in {".", ""}
            or PurePosixPath(path).as_posix() != path.rstrip("/") or ".." in PurePosixPath(path).parts
            for path in scopes)
        # Missing input declarations prove neither isolation nor unaffectedness.
        if (noncanonical or any(not command.inputs for command in commands) or not commands
                or any(path_allowed(name, scopes) for name in changed)):
            seeds.add(task_id)
    seeds |= repair
    affected = (descendants(previous, seeds) | descendants(candidate, seeds)) & set(new)
    return {"affected": sorted(affected), "repair": sorted(repair & set(new)),
            "recheck": sorted(affected - repair), "retain": sorted((set(old) & set(new)) - affected),
            "unassigned_repair_obligations": sorted(unresolved)}


def materialize(proposal, previous, context):
    """Build a complete UNAPPROVED patch. Never repair an explicit wrong value."""
    from .evidence_admission import current_catalog, current_requirement_source
    if not current_protocol(context.get(PROTOCOL_KEY)):
        raise AA2Error("Missing or unsupported frozen plan proposal protocol")
    metadata = isinstance(proposal, EvidencePlanMetadata)
    if metadata != (context[PROTOCOL_KEY].get("output_protocol") == "workspace-files-v1"):
        raise AA2Error("Plan author schema differs from its frozen output protocol")
    if isinstance(proposal, DesignPlanMetadata):
        validate_design_impact(proposal, context)
    elif context[PROTOCOL_KEY].get("version") == 3:
        raise AA2Error("Design plan transition requires its complete structured impact proposal")
    catalog, source = (context.get(k) for k in
                      ("controller_evidence_capabilities", "evidence_requirement_source"))
    if not current_catalog(catalog) or not current_requirement_source(source):
        raise AA2Error("Plan evidence materialization needs current source/capability bindings")
    before = previous.evidence_contract
    update = proposal.evidence_update
    if (proposal.base_plan_hash != digest(previous.model_dump())
            or proposal.base_revision != context["base_revision"]
            or update.base_contract_hash != digest(before.model_dump() if before else None)):
        raise AA2Error("Stale plan/evidence materialization base")
    if isinstance(update, PreserveEvidence):
        if (before is None or before.catalog_hash != catalog["hash"]
                or before.source_binding != source["hash"]):
            raise AA2Error("Cannot preserve a legacy or stale evidence contract")
        contract = before.model_copy(deep=True)
    else:
        rows = {row.id: row.model_copy(deep=True) for row in before.obligations} if before else {}
        if before and len(rows) != len(before.obligations):
            raise AA2Error("Duplicate evidence identity in accepted base")
        seen = set()
        for change in update.changes:
            identity = change.obligation.id if isinstance(change, AddObligation) else change.obligation_id
            if identity in seen:
                raise AA2Error("Conflicting evidence delta operations")
            seen.add(identity)
            if isinstance(change, AddObligation):
                if identity in rows:
                    raise AA2Error("Evidence add names an existing obligation")
                rows[identity] = change.obligation.model_copy(deep=True)
            else:
                if identity not in rows or digest(rows[identity].model_dump()) != change.previous_hash:
                    raise AA2Error("Stale or missing evidence delta preimage")
                if isinstance(change, ReplaceObligation):
                    if change.replacement.id != identity:
                        raise AA2Error("Evidence replacement cannot rename its identity")
                    rows[identity] = change.replacement.model_copy(deep=True)
                else:
                    del rows[identity]
        contract = EvidenceContract(catalog_hash=catalog["hash"], source_binding=source["hash"],
                                    obligations=list(rows.values()))
    values = proposal.model_dump(exclude={"proposal_version", "base_plan_hash", "evidence_update", "design_impact"})
    if metadata:
        return PlanPatchMetadata(**{**values, "output_protocol": "workspace-files-v1"}, evidence_contract=contract)
    return PlanPatch(**values, evidence_contract=contract)


def record_materialization(artifacts, operation, source_hash, previous, proposal, patch, context, *,
                           candidate=None, authoring=None, invocation=None, generation=None):
    body = {"version": 1, "operation": operation, "source_hash": source_hash,
        "protocol": context[PROTOCOL_KEY], "base_revision": proposal.base_revision,
        "context": {k: context[k] for k in ("controller_evidence_capabilities", "evidence_requirement_source")},
        "previous": artifacts.put(previous.model_dump(), "plan_proposal_base"),
        "proposal": artifacts.put(proposal.model_dump(), "plan_proposal"),
        "patch": artifacts.put(patch.model_dump(), "materialized_plan_patch")}
    if isinstance(proposal, EvidencePlanMetadata):
        if not candidate or not authoring or not invocation or type(generation) is not int or generation < 1:
            raise AA2Error("Metadata materialization needs its exact sealed author receipt")
        body.update(version=2, candidate=candidate.model_dump(), authoring_hash=digest(authoring),
                    author_operation=operation + "/workspace/" + str(generation),
                    wire_proposal=invocation["artifact"])
        if isinstance(proposal, DesignPlanMetadata):
            validate_design_impact(proposal, context)
            result = artifacts.store.get(candidate.run, context["delivery_design_transition"]["reentry"] + "/plan-author-result")
            if not result:
                raise AA2Error("Design plan materialization needs its exact immutable native result")
            body.update(version=3, design_transition=context["delivery_design_transition"],
                        design_impact_hash=digest(proposal.design_impact.model_dump()), author_result=result)
    return {**body, "binding": digest(body)}


def validate_materialization(journal, get, root, identity):
    """Recompute on prepared/activated replay; legacy journals keep their encoding."""
    operation = "recovery/patch/" + identity
    frozen = get("recovery/patch-context/" + identity) or {}
    record = journal.get("proposal_materialization")
    invocation = get("invocation/" + (record.get("author_operation", operation) if record else operation)) or {}
    retained = get("recovery/patch-materialization/" + identity)
    required = (PROTOCOL_KEY in frozen or "evidence_update" in (invocation.get("result") or {})
                or retained is not None or "materialized_candidate" in journal)
    if record != retained:
        raise AA2Error("Materialization journal differs from its frozen proposal receipt")
    if record is None:
        if required:
            raise AA2Error("New plan proposal lost its materialization record")
        return
    from .safe_files import read_regular
    def read(ref):
        sha = ref.get("hash", "")
        if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise AA2Error("Invalid materialization artifact address")
        try:
            data = read_regular(root / "artifacts" / sha[:2] / sha, 32 * 1024 * 1024)
            if digest(data) != sha:
                raise ValueError("hash")
            return json.loads(data)
        except (OSError, ValueError) as exc:
            raise AA2Error("Missing or corrupt materialization artifact") from exc
    required_keys = {"version", "operation", "source_hash", "protocol", "base_revision",
                     "context", "previous", "proposal", "patch", "binding"}
    metadata = isinstance(record, dict) and record.get("version") in {2, 3}
    design = isinstance(record, dict) and record.get("version") == 3
    if metadata:
        required_keys |= {"candidate", "authoring_hash", "author_operation", "wire_proposal"}
    if design:
        required_keys |= {"design_transition", "design_impact_hash", "author_result"}
    if (not isinstance(record, dict) or set(record) != required_keys
            or not isinstance(record["context"], dict)
            or set(record["context"]) != {"controller_evidence_capabilities", "evidence_requirement_source"}
            or any(not isinstance(record[k], dict) for k in ("previous", "proposal", "patch"))):
        raise AA2Error("Malformed plan materialization record")
    body = {k: v for k, v in record.items() if k != "binding"}
    if (record.get("version") not in {1, 2, 3} or record.get("binding") != digest(body)
            or not current_protocol(record.get("protocol")) or frozen.get(PROTOCOL_KEY) != record["protocol"]
            or record.get("operation") != operation or record.get("source_hash") != journal.get("source_hash")
            or record.get("base_revision") != journal.get("base_revision")):
        raise AA2Error("Plan proposal materialization binding changed")
    previous_data, raw, patch_data = (read(record[k]) for k in ("previous", "proposal", "patch"))
    if previous_data != journal.get("previous_plan"):
        raise AA2Error("Materialization does not match its original invocation/base")
    if metadata:
        from .candidate_workspace import CandidateRef, CandidateWorkspace
        from .store import Store
        ref = CandidateRef.model_validate(record["candidate"])
        service = CandidateWorkspace(Store(root.parent), None)
        data = service.record(ref)
        spec = data["spec"]
        author = get("authoring/" + digest([operation, spec["generation"]])) or {}
        wire = invocation.get("result")
        if (journal.get("output_protocol") != "workspace-files-v1" or journal.get("candidate") != ref.model_dump()
                or spec["operation"] != operation or spec["stage"] != "plan" or spec["purpose"] != "plan_amendment"
                or record["author_operation"] != operation + "/workspace/" + str(spec["generation"])
                or author.get("status") != "sealed" or not author.get("candidate")
                or digest(author) != record["authoring_hash"] or author.get("metadata") != wire
                or not invocation.get("identity")
                or invocation.get("workspace_access") != digest(author.get("access"))
                or read(record["wire_proposal"]) != wire or invocation.get("artifact") != record["wire_proposal"]):
            raise AA2Error("Metadata materialization lost its exact author, candidate or invocation")
        original_ref = CandidateRef.model_validate(author["candidate"])
        if (service.derived_ref(original_ref) != ref
                or author.get("request") != digest([spec, data["baseline"]["commit"], author["context"], data.get("parent")])):
            raise AA2Error("Metadata materialization changed its author inputs or derivation chain")
        schema = metadata_schema(spec)
        if design != (schema is DesignPlanMetadata):
            raise AA2Error("Plan materialization changed its controller-selected metadata schema")
        if design:
            owner_key = spec["contracts"]["delivery_plan_reentry"]
            proof = read(record["author_result"])
            if (get(owner_key + "/plan-author-result") != record["author_result"]
                    or proof.get("version") != 1 or proof.get("author") != author
                    or proof.get("invocation") != invocation or proof.get("owner", {}).get("spec") != spec
                    or proof.get("input") != get(owner_key + "/plan-input")):
                raise AA2Error("Plan materialization lost its exact validated native request/provider/result")
        expected = schema.model_validate(wire).model_copy(update={
            "output_protocol": "workspace-files-v1",
            "document_refs": [service.document(ref, "docs/aa2/plan.md").model_dump()]})
        if expected.model_dump() != raw:
            raise AA2Error("Metadata plan proposal differs from its sealed author observation")
    elif raw != invocation.get("result"):
        raise AA2Error("Materialization does not match its original invocation/base")
    if not metadata and invocation.get("artifact", {}).get("hash") != record["proposal"]["hash"]:
        raise AA2Error("Materialization lost its original proposal artifact")
    if record["context"] != {k: frozen.get(k) for k in record["context"]}:
        raise AA2Error("Materialization source context changed")
    context = {**record["context"], PROTOCOL_KEY: record["protocol"], "base_revision": record["base_revision"]}
    if design:
        if (record["design_transition"] != frozen.get("delivery_design_transition")
                or record["design_impact_hash"] != digest(raw.get("design_impact"))):
            raise AA2Error("Plan materialization lost its frozen complete design impact")
        context["delivery_design_transition"] = record["design_transition"]
    schema = DesignPlanMetadata if design else EvidencePlanMetadata if metadata else EvidencePlanPatch
    rebuilt = materialize(schema.model_validate(raw), parse_plan(previous_data), context)
    if rebuilt.model_dump() != patch_data or patch_data != journal.get("patch"):
        raise AA2Error("Materialization differs from the reviewed complete patch")
    candidate_ref = journal.get("materialized_candidate")
    if not isinstance(candidate_ref, dict) or read(candidate_ref) != journal.get("plan"):
        raise AA2Error("Materialized candidate differs from the reviewed complete plan")


def instructions(context):
    if not current_protocol(context.get(PROTOCOL_KEY)) or context.get("plan_patch") is not True:
        return ""
    metadata = context[PROTOCOL_KEY].get("output_protocol") == "workspace-files-v1"
    schema = context[PROTOCOL_KEY]["author_schema"] if metadata else "EvidencePlanPatch"
    document = ("Edit the full resulting plan at docs/aa2/plan.md in the supplied candidate; return no file body."
                if metadata else "Keep all other normal PlanPatch fields, including complete changed TaskSpecs and the full resulting document.")
    base_rule = (" with the controller binding its frozen base. " if "controller_answer_positions" in context else
                 " with proposal_version=1, base_plan_hash=plan_proposal_base.plan_hash and evidence_update.base_contract_hash="
                 "plan_proposal_base.evidence_hash. ")
    preimage = ("select the supplied obligation to replace or remove. " if "controller_answer_positions" in context else
                "use the supplied row hashes for exact preimages. ")
    return ("\nSource-bound plan evidence proposal: return " + schema + base_rule + "Choose mode=preserve when no evidence obligation changes: "
        "do not repeat any old obligations and do not emit evidence_contract. Choose mode=amend "
        "only for explicit add/replace/remove operations; " + preimage +
        "New/changed rows still require complete declarations and existing formal correction rules. "
        "The controller materializes the complete patch for independent review; preserve is not approval. "
        + document + "\n")
