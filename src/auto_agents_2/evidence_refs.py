"""References to supplied controller data; reference existence is not acceptance."""
import re
from dataclasses import dataclass, field

from .evidence_admission import current_catalog
from .execution_stages import current_stage_contract
from .prototype_contract import current_prototype_contract
from .prototype_review import context_basis_current
from .stage_responsibilities import current_correction_contract
from .util import digest


@dataclass(frozen=True)
class EvidenceReference:
    id: str
    path: str
    origin: str
    observation_id: str
    status: str


@dataclass
class ReferenceCatalog:
    controller: set[str] = field(default_factory=set)
    proposals: set[str] = field(default_factory=set)
    protocol: set[str] = field(default_factory=set)
    entries: dict[str, EvidenceReference] = field(default_factory=dict)
    observation_id: str = ""
    provenance: dict[str, str] = field(default_factory=dict)

    def add(self, alias, path, origin, *, status="recorded"):
        reference = EvidenceReference(digest([self.observation_id, path]), path, origin,
                                      self.observation_id, "unverified" if origin == "proposal" else status)
        # A proposal cannot shadow an already indexed controller record.
        if alias in self.controller and origin == "proposal":
            return
        self.entries[alias] = reference
        if origin == "controller_protocol":
            self.protocol.add(alias)
        (self.proposals if origin == "proposal" else self.controller).add(alias)
        if origin != "proposal":
            self.proposals.discard(alias)

    @property
    def factual(self):
        return self.controller - self.protocol

    def resolve(self, reference):
        if reference in self.entries:
            return reference
        prefix = "decision_request.evidence."
        if reference.startswith(prefix) and reference[len(prefix):] in self.entries:
            return reference[len(prefix):]
        return None

    def contract(self, roots):
        return {"version": 5, "roots": sorted(roots), "observation_id": self.observation_id,
                "protocol_roots": sorted({self.entries[ref].path.split(".")[0] for ref in self.protocol}),
                "provenance": self.provenance,
                "syntax": "Cite an existing dot path with [index], a supplied artifact hash or a controller-indexed alias. "
                          "Root paths are valid. Proposal paths describe unverified suggestions only; "
                          "include a factual controller record when proposing an action. Controller protocols support workflow "
                          "timing, stage ownership and declared capabilities only, not project facts or acceptance. Citations never establish acceptance."}


def reference_catalog(value, *, prefixes=("",), provenance=None, observation_id=""):
    """Index actual paths with provenance; proposal contents never mint artifact IDs."""
    refs = ReferenceCatalog(observation_id=observation_id, provenance=dict(provenance or {}))

    def visit(item, path, proposal=False):
        # Explicit producer annotations take precedence over legacy field adapters.
        if path in refs.provenance:
            proposal = refs.provenance[path] == "proposal"
        if path:
            for prefix in prefixes:
                refs.add(prefix + path, path, "proposal" if proposal else "controller")
        if isinstance(item, dict):
            if item.get('failure_kind') == 'initial_resolution':
                # Capturing a controller snapshot proves which responses were
                # present; it does not turn the authored metadata into facts.
                root = path + '.' if path else ''
                refs.provenance.setdefault(root + 'initial_consumer.implementation', 'proposal')
                captured = item.get('capture_record') or {}
                outer = captured.get('input') or {} if isinstance(captured, dict) else {}
                original = outer.get('input') or {} if isinstance(outer, dict) else {}
                controls = original.get('controls') or {} if isinstance(original, dict) else {}
                if isinstance(controls, dict):
                    prefix = root + 'capture_record.input.input.controls.'
                    for key in controls:
                        if not isinstance(key, str):
                            continue
                        if key.startswith('develop/task/'):
                            refs.provenance.setdefault(prefix + key + '.implementation', 'proposal')
                        elif key.startswith(('invocation/', 'provider-result/')):
                            refs.provenance.setdefault(prefix + key + '.result', 'proposal')
            if not proposal and isinstance(item.get("hash"), str) and re.fullmatch(r"[a-f0-9]{64}", item["hash"]):
                refs.add(item["hash"], path, "controller")
            for key, child in item.items():
                visit(child, f"{path}.{key}" if path else key,
                      proposal or key in {"proposal", "recovery_request", "author_request", "original_proposal"})
        elif isinstance(item, list):
            for index, child in enumerate(item):
                visit(child, f"{path}[{index}]", proposal)

    visit(value, "")
    return refs


def controller_context_catalog(context, *, aliases=(), provenance=None):
    """Register controller context slots; producers must annotate new model-owned slots via provenance."""
    # The reserved slot must contain the exact currently supplied protocol, not
    # model-authored text, a fabricated digest or an obsolete controller version.
    context = dict(context)
    context.pop("evidence_reference_contract", None)  # Citation syntax is not project evidence.
    protocol = context.get("controller_stage_contract")
    if "controller_stage_contract" in context and not current_stage_contract(protocol):
        context.pop("controller_stage_contract")
    correction = context.get("controller_correction_contract")
    if "controller_correction_contract" in context and not current_correction_contract(correction):
        context.pop("controller_correction_contract")
    capabilities = context.get("controller_evidence_capabilities")
    if "controller_evidence_capabilities" in context and not current_catalog(capabilities):
        context.pop("controller_evidence_capabilities")
    prototype_protocols = {}
    from .plan_proposals import PROTOCOL_KEY as PLAN_PROPOSAL_KEY
    from .plan_proposals import current_protocol as current_plan_proposal
    if PLAN_PROPOSAL_KEY in context:
        if current_plan_proposal(context[PLAN_PROPOSAL_KEY]):
            prototype_protocols[PLAN_PROPOSAL_KEY] = context[PLAN_PROPOSAL_KEY]
        else:
            context.pop(PLAN_PROPOSAL_KEY)
    from .check_production import PROTOCOL_KEY, current_protocol
    if PROTOCOL_KEY in context:
        if current_protocol(context[PROTOCOL_KEY]):
            prototype_protocols[PROTOCOL_KEY] = context[PROTOCOL_KEY]
        else:
            context.pop(PROTOCOL_KEY)
    from .review_authority import valid_basis
    authority_basis = context.get("controller_review_basis")
    if "controller_review_basis" in context:
        if valid_basis(authority_basis):
            prototype_protocols["controller_review_basis"] = authority_basis
        else:
            context.pop("controller_review_basis")
    if "controller_review_reading" in context:
        from .review_reading import reading_contract
        if valid_basis(authority_basis) and context["controller_review_reading"] == reading_contract(authority_basis):
            prototype_protocols["controller_review_reading"] = context["controller_review_reading"]
        else:
            context.pop("controller_review_reading")
    for name, check in (("controller_prototype_contract", current_prototype_contract), ("prototype_review_basis", lambda value: context_basis_current(value, context))):
        value = context.get(name)
        if name in context and not check(value):
            context.pop(name)
        elif name in context:
            prototype_protocols[name] = value
    from .prototype_reading import KEY as prototype_reading_key
    from .prototype_reading import reading_contract as prototype_reading_contract
    if prototype_reading_key in context:
        if (context_basis_current(context.get("prototype_review_basis"), context)
                and context[prototype_reading_key] == prototype_reading_contract(context)):
            prototype_protocols[prototype_reading_key] = context[prototype_reading_key]
        else:
            context.pop(prototype_reading_key)
    origins = {}
    failure = context.get("failure") or {}
    if isinstance(failure, dict):
        origins["failure.proposal"] = "proposal"
        # The record proves which input was supplied, not the truth of its advice.
        origins["failure.evidence.author_input.feedback"] = "proposal"
        origins["failure.evidence.author_request"] = "proposal"
        origins["failure.evidence.joint_failure.evidence.author_request"] = "proposal"
    history = context.get("history") or {}
    if isinstance(history, dict):
        for index, row in enumerate(history.get("recent", [])):
            origins[f"history.recent[{index}].action.reason"] = "proposal"
            for target in range(len((row.get("action") or {}).get("repair_targets", []))):
                origins[f"history.recent[{index}].action.repair_targets[{target}].reason"] = "proposal"
            origins[f"history.recent[{index}].outcome.diagnosis"] = "proposal"
            origins[f"history.recent[{index}].outcome.feedback.diagnosis"] = "proposal"
    for action, exclusion in (context.get("excluded_actions") or {}).items():
        for operation in exclusion.get("operations", {}):
            origins[f"excluded_actions.{action}.operations.{operation}.diagnosis"] = "proposal"
    origins["diagnosis_request.proposal"] = "proposal"
    origins["diagnosis_feedback.diagnosis"] = "proposal"
    for name in ("diagnosis", "author_request", "original_proposal", "raw_response", "plan_patch_proposal", "plan_patch_materialization", "plan_materialized_candidate"):
        if name in context:
            origins[name] = "proposal"
    origins.update(provenance or {})
    refs = reference_catalog(context, provenance=origins,
                             observation_id=failure.get("observation_id", "") if isinstance(failure, dict) else "")
    if current_stage_contract(protocol) and origins.get("controller_stage_contract") != "proposal":
        for alias, entry in list(refs.entries.items()):
            if entry.path == "controller_stage_contract" or entry.path.startswith("controller_stage_contract."):
                refs.add(alias, entry.path, "controller_protocol", status="protocol")
    if current_correction_contract(correction) and origins.get("controller_correction_contract") != "proposal":
        for alias, entry in list(refs.entries.items()):
            if entry.path == "controller_correction_contract" or entry.path.startswith("controller_correction_contract."):
                refs.add(alias, entry.path, "controller_protocol", status="protocol")
    if current_catalog(capabilities) and origins.get("controller_evidence_capabilities") != "proposal":
        for alias, entry in list(refs.entries.items()):
            if entry.path == "controller_evidence_capabilities" or entry.path.startswith("controller_evidence_capabilities."):
                refs.add(alias, entry.path, "controller_protocol", status="protocol")
    for name in prototype_protocols:
        if origins.get(name) != "proposal":
            for alias, entry in list(refs.entries.items()):
                if entry.path == name or entry.path.startswith(name + "."):
                    refs.add(alias, entry.path, "controller_protocol", status="protocol")
    from .contract_reentry import CONTEXT
    if isinstance(context.get(CONTEXT), dict):
        # This instruction describes the controller protocol, while its separately
        # indexed accepted source values remain identity evidence, not execution.
        for alias, entry in list(refs.entries.items()):
            if entry.path == CONTEXT + ".instruction":
                refs.add(alias, entry.path, "controller_protocol", status="protocol")
    registered = list(aliases)
    if isinstance(failure, dict):
        registered.extend(failure.get("evidence_refs", []))
    for alias in registered:
        if isinstance(alias, str) and alias not in refs.proposals:
            refs.add(alias, alias, "controller")
    return refs


def supplied_references(value, *, prefixes=("",), provenance=None):
    return reference_catalog(value, prefixes=prefixes, provenance=provenance).controller
