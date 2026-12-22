from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema

from . import browser_checks
from .acceptance_clauses import AcceptanceClause


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Command(Record):
    argv: list[str] = Field(min_length=1)
    cwd: str = "."
    timeout: int = Field(default=300, ge=1, le=1800)
    expected_tests: int = Field(default=0, ge=0)
    inputs: list[str] = []
    outputs: list[str] = Field(default=[], description=(
        "Workspace-root-relative generated directories produced by this command, e.g. frontend/dist or frontend/.next. "
        "Only the command cwd's dist and .next directories are writable; declarations cannot grant source writes. "
        "Consumers must list required generated paths in inputs. Use [] for commands that do not build artifacts."))


class Change(Record):
    path: str
    operation: Literal["write", "replace", "delete"] = "write"
    content: str = ""
    old_text: str = ""


class Requirement(Record):
    id: str
    description: str
    acceptance: list[str] = Field(min_length=1)


class Coverage(Record):
    requirement_id: str
    status: Literal["satisfied", "changed", "regressed", "unknown"]
    existing_ids: list[str] = []
    evidence_paths: list[str] = []
    rationale: str


class UserQuestion(Record):
    prompt: str
    options: list[str] = []
    purpose: Literal["clarification", "prototype_approval"] = "clarification"


class VisualIntent(Record):
    text: str = Field(min_length=1, max_length=600)
    source_refs: list[str] = Field(min_length=1, max_length=12)


class VisualBrief(Record):
    audience: VisualIntent
    primary_task: VisualIntent
    hierarchy: VisualIntent
    density: VisualIntent
    language: VisualIntent
    components: VisualIntent
    design_update: Literal["required", "unchanged"]
    design_update_reason: str = Field(min_length=1, max_length=600)


class DesignSelection(Record):
    url: str
    rationale: str = Field(min_length=1, max_length=1000)
    adaptations: list[str] = Field(min_length=1, max_length=12)


class IntakeResult(Record):
    summary: str
    document: str
    questions: list[str | UserQuestion] = []
    requirements: list[Requirement] = []
    coverage: list[Coverage] = []
    verification: list[Command] = []
    frontend: bool = False
    ui_changes: bool = True
    prototype_paths: list[str] = []
    visual_brief: VisualBrief | None = Field(default=None, description=(
        "Required for new UI-change clarification; null preserves legacy/backend/unchanged-UI records. "
        "Interpret the captured requirements and latest submitted feedback with exact source_refs."))

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, handler):
        data = handler(self)
        if self.visual_brief is None:
            data.pop("visual_brief", None)
        return data


class SourceEvidence(Record):
    url: str
    claim: str
    version: str = ""
    validation: str = ""


class BrowserAction(Record):
    route: str = "/"
    action: browser_checks.Action = Field(
        description="mouse_down hovers the selector then holds the real left mouse button through screenshot capture. "
        "It must be the last interaction on that route; only expect_visible/expect_text may follow. "
        "Use an explicit selector:active assertion when active-state evidence is required; down alone is not proof.")
    selector: str = Field(min_length=1)
    value: str = ""
    device: Literal["both", "mouse", "touch"] = Field(default="both",
        description="Apply to both profiles or only the mouse or touch viewport. Hover and leave are mouse-only, tap is touch-only.")

    @model_serializer(mode="wrap")
    def preserve_shared_step(self, handler):
        record = handler(self)
        if self.device == "both":
            record.pop("device", None)
        return record


def validate_browser_actions(actions, *, recheck=False):
    held_routes = set()
    measured = set()
    for step in actions:
        browser_checks.validate(step)
        scope = browser_checks.scope(step)
        devices = ("mouse", "touch") if scope == "both" else (scope,)
        for device in devices:
            key = step.route, device
            if key in held_routes and step.action not in {"expect_visible", "expect_text"}:
                raise ValueError(f"Invalid {step.action} after mouse_down on route {step.route}: "
                                 "only expect_visible/expect_text may follow the final interaction")
            if step.action == "mouse_down":
                held_routes.add(key)
            if step.action == "measure_layout":
                measured.add((key, step.selector))
            if step.action == "expect_stable" and not recheck and (key, step.selector) not in measured:
                raise ValueError("expect_stable requires an earlier measure_layout with the same route, device and selector")


class DocumentResult(Record):
    summary: str
    document: str
    questions: list[str | UserQuestion] = []
    sources: list[SourceEvidence] = []
    files: list[Change] = []
    browser_actions: list[BrowserAction] = []
    design_selection: list[DesignSelection] = []

    @model_validator(mode="after")
    def browser_action_sequence(self):
        validate_browser_actions(self.browser_actions)
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, handler):
        data = handler(self)
        if not self.design_selection:
            data.pop("design_selection", None)
        return data


class TaskSpec(Record):
    id: str
    origin_id: str = ""
    title: str
    description: str
    requirement_ids: list[str] = Field(min_length=1)
    depends_on: list[str] = []
    allowed_paths: list[str] = Field(min_length=1)
    acceptance: list[str] = Field(min_length=1)
    checks: list[Command] = Field(min_length=1)


class PreviewSpec(Record):
    command: Command
    routes: list[str] = ["/"]
    actions: list[BrowserAction] = []

    @model_validator(mode="after")
    def action_coverage(self):
        if not self.routes or len(self.routes) != len(set(self.routes)):
            raise ValueError("Preview routes must be nonempty and unique")
        if any(action.route not in self.routes for action in self.actions):
            raise ValueError("Every preview action must name a declared route")
        validate_browser_actions(self.actions)
        return self


EvidenceStage = Literal["plan", "implementation", "environment", "verification", "final_review"]


class EvidenceObligation(Record):
    id: str = Field(min_length=1)
    target: Literal["acceptance", "checks", "final_checks", "runtime_prepare", "runtime_probes"]
    task_id: str = ""
    index: int = Field(ge=0)
    value: str | Command
    origin: Literal["user", "model_derived", "unknown"]
    requirement_ids: list[str] = Field(min_length=1)
    capability: str = Field(min_length=1)
    capability_version: int = Field(ge=1)
    producer: str = Field(min_length=1)
    production_stage: EvidenceStage
    required_stage: EvidenceStage


class EvidenceContract(Record):
    version: Literal[1] = 1
    catalog_hash: str = Field(min_length=1)
    source_binding: str = Field(min_length=1)
    obligations: list[EvidenceObligation]


class PlanResult(Record):
    summary: str
    document: str
    mode: Literal["implementation", "verification_only"] = "implementation"
    tasks: list[TaskSpec]
    final_checks: list[Command] = Field(min_length=1)
    environment_file: str = Field(default="", description=(
        "Workspace-root-relative PATH to a Conda YAML file, e.g. environment.yml, or empty for discovery. "
        "Never put YAML contents here. The implementing task must create the declared file before environment preparation."))
    requirements_file: str = Field(default="", description=(
        "Workspace-root-relative PATH to a pip requirements file, e.g. requirements.txt, or empty for discovery. "
        "Never put package lists or file contents here. The implementing task must create the declared file."))
    preview: PreviewSpec | None = None
    runtime_prepare: list[Command] = []
    runtime_probes: list[Command] = []
    evidence_contract: EvidenceContract | None = Field(default=None, description=(
        "Required for new proposals, including an explicit empty obligations list when appropriate. "
        "None is retained only for reading previously approved legacy plans."))

    @model_serializer(mode="wrap")
    def preserve_legacy_shape(self, handler):
        data = handler(self)
        if self.evidence_contract is None:
            data.pop("evidence_contract", None)
        return data

    @model_validator(mode="after")
    def task_mode(self):
        if self.mode == "implementation" and not self.tasks:
            raise ValueError("Implementation plans require tasks")
        if self.mode == "verification_only" and self.tasks:
            raise ValueError("Verification-only plans cannot contain implementation tasks")
        return self


class RecoveryRequest(Record):
    reason: str
    suggested_action: Literal["diagnose", "recheck", "prototype_recheck", "preview_recheck", "repair", "plan_patch", "clarify", "provider_research", "prototype", "design", "readme"] = "diagnose"
    evidence_refs: list[str] = []


class ImplementationResult(Record):
    summary: str
    changes: list[Change] = []
    replan_stage: Literal["", "clarify", "provider_research", "prototype", "design", "plan"] = ""
    replan_reason: str = ""
    recovery_request: RecoveryRequest | None = None


# Author wire contracts. Legacy *Result classes above remain byte-compatible
# readers for persisted json-changes-v1 operations, never file-transfer adapters.
class RepairAccount(Record):
    basis_hash: str = Field(min_length=1)
    trigger: str = Field(min_length=1)
    cause_and_evidence: str = Field(min_length=1)
    affected_scope: str = Field(min_length=1)
    change: str = Field(min_length=1)
    original_case: str = Field(min_length=1)
    related_case: str = Field(min_length=1)
    counterexample: str = Field(min_length=1)
    expected_observation: str = Field(min_length=1)


@lru_cache(maxsize=None)
def repair_metadata(schema):
    return create_model("Repair" + schema.__name__, __base__=schema, repair_account=(RepairAccount, ...))


class WorkspaceMetadata(Record):
    repair_account: SkipJsonSchema[RepairAccount | None] = None
    output_protocol: SkipJsonSchema[Literal["workspace-files-v1"] | None] = None
    document_refs: SkipJsonSchema[list[dict]] = []
    verified_sources: SkipJsonSchema[list[dict] | None] = None

    @model_serializer(mode="wrap")
    def controller_references(self, handler):
        data = handler(self)
        if self.repair_account is None:
            data.pop("repair_account", None)
        if self.output_protocol is None:
            data.pop("output_protocol")
        if not self.document_refs:
            data.pop("document_refs")
        if data.get("acceptance_schedule") is None:
            data.pop("acceptance_schedule", None)
        if self.verified_sources is None:
            data.pop("verified_sources")
        return data


class IntakeMetadata(WorkspaceMetadata):
    acceptance_schedule: SkipJsonSchema[list[AcceptanceClause] | None] = None
    summary: str
    questions: list[str | UserQuestion] = []
    requirements: list[Requirement] = []
    coverage: list[Coverage] = []
    verification: list[Command] = []
    frontend: bool = False
    ui_changes: bool = True
    prototype_paths: list[str] = []
    visual_brief: VisualBrief | None = None


class ScopedIntakeMetadata(IntakeMetadata):
    acceptance_schedule: list[AcceptanceClause] = Field(default_factory=list, description=(
        "Map each complete acceptance item to one or more observable, sourced clauses with stable IDs. "
        "For a question-only proposal supply an empty list."))


class DocumentMetadata(WorkspaceMetadata):
    summary: str
    questions: list[str | UserQuestion] = []
    sources: list[SourceEvidence] = []
    browser_actions: list[BrowserAction] = []
    design_selection: list[DesignSelection] = []

    @model_validator(mode="after")
    def browser_action_sequence(self):
        validate_browser_actions(self.browser_actions)
        return self


class PlanMetadata(WorkspaceMetadata):
    summary: str
    mode: Literal["implementation", "verification_only"] = "implementation"
    tasks: list[TaskSpec]
    final_checks: list[Command] = Field(min_length=1)
    environment_file: str = ""
    requirements_file: str = ""
    preview: PreviewSpec | None = None
    runtime_prepare: list[Command] = []
    runtime_probes: list[Command] = []
    evidence_contract: EvidenceContract

    @model_validator(mode="after")
    def task_mode(self):
        if bool(self.tasks) != (self.mode == "implementation"):
            raise ValueError("Task membership must match the plan mode")
        return self


class ImplementationMetadata(WorkspaceMetadata):
    summary: str
    recovery_request: RecoveryRequest | None = None


def stage_result(value, legacy):
    """Explicit new persisted records or unchanged legacy records; no file adapter.

    This is a consumer parser, not permission to create a legacy author call.
    Document bodies are never reconstructed into a second authoritative record.
    """
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if isinstance(value, dict) and "output_protocol" in value:
        if value["output_protocol"] != "workspace-files-v1":
            raise ValueError("Unknown persisted author output protocol")
        schema = {IntakeResult: IntakeMetadata, DocumentResult: DocumentMetadata,
                  PlanResult: PlanMetadata, ImplementationResult: ImplementationMetadata}.get(legacy)
        if schema is None:
            raise ValueError("Unsupported persisted author record")
        return schema.model_validate(value)
    if isinstance(value, dict) and "document_refs" in value:
        raise ValueError("Document references lack their explicit author protocol")
    return legacy.model_validate(value)


def parse_plan(value):
    """Read an explicit metadata plan or preserve a historical Result's wire shape."""
    return stage_result(value, PlanResult)


def parse_intake(value):
    """Read accepted intake metadata without reconstructing a document body."""
    return stage_result(value, IntakeResult)


def parse_document(value):
    """Consume explicit metadata or an unchanged persisted historical document."""
    if isinstance(value, dict):
        if "output_protocol" not in value and "document_refs" not in value:
            return DocumentResult.model_validate({k: v for k, v in value.items() if k in DocumentResult.model_fields})
        value = {k: v for k, v in value.items() if k != "verified_sources"}
    return stage_result(value, DocumentResult)


class Finding(Record):
    severity: Literal["blocking", "major", "minor"]
    location: str
    description: str
    evidence: str
    resolution: str


class ReviewResult(Record):
    approved: bool
    summary: str
    findings: list[Finding] = []
    authority: SkipJsonSchema[dict | None] = Field(default=None, description=(
        "Versioned controller-bound review authority. Required by new workflow invocations; "
        "None is retained only to read unmodified historical records."))

    @model_serializer(mode="wrap")
    def preserve_legacy_review(self, handler):
        data = handler(self)
        if self.authority is None:
            data.pop("authority", None)
        return data

    @model_validator(mode="after")
    def consistent_verdict(self):
        if self.approved and any(f.severity in {"blocking", "major"} for f in self.findings):
            raise ValueError("An approved review cannot contain blocking or major findings")
        return self


class CheckProducer(Record):
    index: int = Field(ge=0)
    command: Command


class CheckProductionBinding(Record):
    target: Literal["acceptance", "final_checks"]
    task_id: str = ""
    index: int = Field(ge=0)
    value: str | Command
    kind: Literal["build", "typecheck", "tests", "attachments", "command", "review"]
    producers: list[CheckProducer] = []
    attachment_formats: list[Literal["png", "json"]] = []
    reason: str = Field(min_length=1)


class CheckProductionAssessment(Record):
    version: Literal[1] = 1
    bindings: list[CheckProductionBinding]


class EvidenceAssessment(Record):
    candidate_hash: str
    catalog_hash: str
    source_binding: str
    mapping_complete: bool
    origins_accurate: bool
    capabilities_sufficient: bool
    requirements_preserved: bool
    unsupported_user_obligations: list[str] = []
    explanation: str = Field(min_length=1)
    check_production: CheckProductionAssessment | None = None

    @model_serializer(mode="wrap")
    def historical_assessment(self, handler):
        result = handler(self)
        if self.check_production is None:
            result.pop("check_production", None)
        return result


class EvidencePlanReview(ReviewResult):
    evidence_assessment: EvidenceAssessment


class CheckResult(Record):
    argv: list[str]
    cwd: str
    exit_code: int
    process_exit_code: int | None = None
    failure_reasons: list[str] = []
    test_runner: str = ""
    report_status: str = ""
    attachments: list[dict] = []
    capture_policy_hash: str = ""
    attachment_capture: dict = {}
    output: str
    duration: float
    source_hash: str
    environment_hash: str
    environment_resolution: dict = {}
    command_hash: str = ""
    effective_argv: list[str] = []
    checker_version: str = ""
    input_hash: str = ""
    runtime_config_hash: str = ""
    generated_outputs: dict[str, str] = {}
    logs: list[dict] = []
    tests: int = 0
    skipped: int = 0
    timed_out: bool = False
    test_ids: list[str] = []
    passed_test_ids: list[str] = []
    report: dict = {}


class Usage(Record):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    complete: bool = True


def strict_schema(model: type[BaseModel]) -> dict:
    schema = model.model_json_schema()
    # Native strict schemas require every declared key. Preserve the four-field
    # shape of shared steps and expose the device scope only in the other shape.
    definitions = schema.get("$defs", {})
    if "BrowserAction" in definitions:
        action = definitions["BrowserAction"]
        shared = {k: v for k, v in action["properties"].items() if k != "device"}
        definitions["SharedBrowserAction"] = {**action, "properties": shared}

    def visit(item):
        if isinstance(item, dict):
            if item.get("items") == {"$ref": "#/$defs/BrowserAction"}:
                item["items"] = {"anyOf": [{"$ref": "#/$defs/SharedBrowserAction"}, item["items"]]}
            if item.get("type") == "object":
                if item.get("additionalProperties") not in (None, False):
                    from .errors import ConfigurationError
                    raise ConfigurationError("Strict provider schemas do not support arbitrary property maps")
                item["additionalProperties"] = False
                item["required"] = list(item.get("properties", {}))
            item.pop("default", None)
            for value in item.values():
                visit(value)
        elif isinstance(item, list):
            for value in item:
                visit(value)

    visit(schema)
    return schema
