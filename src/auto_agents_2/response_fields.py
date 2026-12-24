"""Project controller-owned response fields from frozen inputs at the provider boundary."""
from copy import deepcopy

from jsonschema import Draft202012Validator

from .faults import StateConflict
from .models import strict_schema
from .util import digest

VERSION = 3
INTAKE_REVIEW_VERSION = 5
SOURCE_REVIEW_VERSION = 6


def frozen_fields(schema, context, version):
    basis = context.get("controller_review_basis") or {}
    allowed = {0, 1, 2, VERSION}
    if context.get("intake_supplement"):
        allowed.add(4)
    if basis.get("scope") == "coverage_review" and "intake_evidence" in basis:
        allowed.update((4, INTAKE_REVIEW_VERSION))
        if "intake_plan" in basis:
            allowed.add(SOURCE_REVIEW_VERSION)
    if type(version) is not int or version not in allowed:
        raise StateConflict("Unsupported frozen response presentation")
    return ResponseFields(schema, context, version=version) if version else None


def delivered_schema(schema, context, presentation):
    fields = frozen_fields(schema, context, presentation.get("response_fields_version", 0))
    return fields.schema if fields is not None else strict_schema(schema)


def remove(node, *fields):
    for field in fields:
        del node["properties"][field]
        node["required"].remove(field)


def put(node, field, schema):
    node["properties"][field] = schema
    if field not in node["required"]:
        node["required"].append(field)


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def span_schema():
    number = {"type": "integer", "minimum": 1}
    lines = {"first": number, "last": number}
    return [{"type": "null"}, object_schema(lines),
            object_schema({**lines, "first_column": number, "last_column": number})]


def observation_slots(basis):
    return {f"e{i}": key for i, key in enumerate(sorted(basis["observations"]), 1)}


class InvalidSourceSelection(ValueError):
    def __init__(self, response, selections):
        super().__init__("Citation outside the selected source")
        self.response = response
        self.selections = selections


def selected_text(text, span):
    """Read a 1-based inclusive selection from the bound source."""
    if span is None:
        return ""
    lines = text.split("\n")
    first, last = span["first"], span["last"]
    if not 1 <= first <= last <= len(lines):
        return None
    selected = lines[first - 1:last]
    if "first_column" in span:
        start, end = span["first_column"], span["last_column"]
        if (not 1 <= start <= len(selected[0]) or not 1 <= end <= len(selected[-1])
                or first == last and start > end):
            return None
        selected[-1] = selected[-1][:end]
        selected[0] = selected[0][start - 1:]
    return "\n".join(selected)


class ResponseFields:
    """A decoder paired with the exact schema and named positions sent to the provider."""

    def __init__(self, schema, context, *, version=VERSION):
        self.version = version
        self.invalid_selections = {}
        self.schema = strict_schema(schema)
        self.context = context
        self.transforms = {}
        self.tables = set()
        self.crosschecks = set()
        self.probe = None
        self.source_behavior = None
        self.contract_owner = None
        self.intake_proof = None
        self.guide = {}
        self.defs = self.schema.get("$defs", {})
        if "assignments" in self.schema["properties"] and context.get("controller_acceptance_rows"):
            assignment = deepcopy(self.defs["Assignment"])
            remove(assignment, "row")
            lines = context["controller_acceptance_rows"]
            self.positions(self.schema, "assignments", assignment, sorted(lines, key=lines.get),
                           prefix="a", name="submitted_rows", identity=lambda key, row: {**row, "row": key})
        self._review()
        self._plan()
        self._recovery()
        self._transition()
        self.active = bool(self.transforms)
        if self.active and self.defs:
            needed = set()
            def visit(item):
                if isinstance(item, list):
                    for child in item:
                        visit(child)
                elif isinstance(item, dict):
                    if "$ref" in item:
                        name = item["$ref"].split("/")[-1]
                        if name not in needed:
                            needed.add(name)
                            visit(self.defs[name])
                    else:
                        for child in item.values():
                            visit(child)
            visit(self.schema["properties"])
            for name in self.defs.keys() - needed:
                del self.defs[name]

    def then(self, node, transform):
        self.transforms.setdefault(id(node), []).append(transform)

    def fixed(self, node, **values):
        values = {k: v for k, v in values.items() if k in node.get("properties", {}) and v is not None}
        if values:
            remove(node, *values)
            self.then(node, lambda row: {**row, **values})

    def selections(self, node, field, choices, *, multiple=False):
        if not choices or field not in node.get("properties", {}):
            return
        options = {"type": "string", "enum": list(choices)}
        original = node["properties"][field]
        put(node, field, {**original, "items": options} if multiple else {**original, **options})
        def resolve(row):
            selected = row[field]
            row[field] = [choices[k] for k in selected] if multiple else choices[selected]
            return row
        self.then(node, resolve)

    def positions(self, parent, field, item, entries, *, prefix, name, identity):
        # Attach the identity after validating each answer against its wire schema.
        slots = {f"{prefix}{i}": entry for i, entry in enumerate(entries, 1)}
        self.guide[name] = slots
        definition = "Answer_" + name
        self.schema.setdefault("$defs", self.defs)
        self.defs[definition] = item
        nullable = {"anyOf": [{"$ref": "#/$defs/" + definition}, {"type": "null"}]}
        table = object_schema({slot: nullable for slot in slots})
        put(parent, field, table)
        self.tables.add(id(table))
        self.then(table, lambda rows: [identity(entry, rows[key]) for key, entry in slots.items() if rows[key] is not None])

    def _source_behavior(self, basis, check):
        from .intake_evidence import answer_order

        # The answer selects either schedule targets or replacement units.
        # A nonrequirement has no schedule targets by construction.
        def variant(kind, **fields):
            return object_schema({"kind": {"type": "string", "const": kind},
                                  "expectation": check["properties"]["expectation"], **fields})

        required = variant("required", targets=check["properties"]["targets"])
        context = variant("context")
        replacement = variant("superseded", superseded_by={
            "type": "array", "items": {"type": "string"},
            "description": "Nonempty distinct uN selections from later submitted answers replacing this focus."})
        for branch in (context, replacement):
            self.then(branch, lambda row: {**row, "targets": []})
        self.source_behavior = self.defs["SourceBehavior"] = {"anyOf": [required, context, replacement]}
        self.guide["submitted_source_order"] = ["input", *answer_order(basis)]
        self.guide["source_inventory"] = (
            "For every named focus read its full line and the submitted amendments. Use required with all "
            "applicable rN targets and the observable expectation. A missing allocation must block, use "
            "aN for the gap. For context give only the reason. For superseded select superseded_by from "
            "intake_evidence.units (uN, never rN), citing exactly which later submitted answer clauses "
            "replace this focus and why. Omit targets for both context and superseded. Neither an answer "
            "nor a replacement grants approval. Use null for unknowns. Each blocking finding on a source "
            "line must cite a trigger or outcome on that line. If relying on supersession instead, each link "
            "needs a trigger or outcome in the selected replacement units. Use the latest correction code "
            "and instruction. Earlier errors in history are for comparison. Preserve "
            "unrelated objections for their own line or joint review in open_concern. Never invent a link.")

    def _intake_contract(self, basis, owner):
        from . import intake_scope

        self.contract_owner = owner
        contract = basis["intake_contract"]
        self.guide["product_scope"] = (
            "One assessment per position. Check the full input and all submitted answers, the actual document "
            "and each requirement's scheduled outcomes. Never use later_stage here. Report all concrete product "
            "gaps together. Test cases for a stated outcome belong to the scheduled gate. "
            "For a missing submitted behavior, quote the exact governing clause from the original input "
            "or applicable answer inside 「」 in the finding's evidence. Distinguish it from candidate text. "
            "Describe the correction directly when the expectation is already stated.")
        if contract["concerns"]:
            evidence = "covered requires an exact candidate quote. superseded requires the exact answer:<id> and quote. "
            if contract.get(intake_scope.FOCUS) == intake_scope.VERSION and "resolutions" in owner["properties"]:
                resolution = self.defs["ConcernResolution"]
                remove(resolution, "quote")
                put(resolution, "quote_lines", {"anyOf": span_schema(), "description":
                    "Select inclusive 1-based lines and optional Unicode columns in resolution_sources[source]. "
                    "Ignore the line-number prefix and tab. Use null only for verification."})
                evidence = ("For covered choose source=candidate. For superseded choose the replacing answer:<id>. "
                            "Use quote_lines from the numbered resolution_sources material for that exact source. "
                            "For verification set quote_lines to null. ")

                def bind_resolution(row):
                    span = row.pop("quote_lines")
                    text = basis["sources"].get(row["source"], {}).get("text", "")
                    quote = selected_text(text, span)
                    if span is not None and (not quote or not quote.strip() or row["action"] == "verification"):
                        self.invalid_selections.setdefault(basis["criteria"][0]["id"], []).append({
                            "field": "resolution", "concerns": row["concerns"], "source": row["source"],
                            "line_count": len(text.split("\n")) if text else 0, "selection": span})
                    return {**row, "quote": quote or ""}

                self.then(resolution, bind_resolution)
            self.guide["prior_concern_rules"] = (
                "For approval include every hN exactly once in resolutions. Group only concerns supported by "
                "the same evidence. " + evidence + "For verification-only examples use source and quote empty, specify "
                "existing rN targets matching each [requirement, acceptance index, due, owner, evidence] anchor. Never postpone "
                "a product gap. On rejection identify which previous blockers were demonstrably resolved in "
                "resolutions, even when another gap remains at the same position. Leave unproven claims open. "
                "State every remaining blocker under its actual criterion. Distinguish recurring defects from "
                "new regressions and explain what observable behavior still needs to change.")
            if contract["attempt"]:
                self.guide["previous_blockers"] = {
                    name: item["proofs"][0]["criterion_id"] for name,item in contract["concerns"].items()
                    if item["origin"] == contract["parent"] and item.get("proofs")}
        if "revision_dispositions" not in owner["properties"]:
            return
        rev = basis["revision"]
        item = self.defs["RevisionDisposition"]
        for attr, prefix, keys in (("old_ids","o",rev["changed"]), ("new_ids","n",rev["added"])):
            self.selections(item, attr, {prefix + str(i): k for i,k in enumerate(keys,1)}, multiple=True)
        groups = contract["pairs"]
        self.guide["mapping_rule"] = (
            "Use oN and nN in revision_dispositions, including for withdrawals and changed meaning. "
            "An nN pointing to rN names that exact current schedule entry. Only approval needs full mappings.")
        if not groups:
            return
        self.guide["mapping_rule"] += (
            " In preserved_groups explicitly select a requirement only if ALL listed old/new pairs for that "
            "group preserve meaning and evidence under owner_reentry. Explain the comparison. For any exception "
            "use individual dispositions for the entire group. Never repeat automatically paired IDs.")
        put(owner,"preserved_groups",{"type":"array","items":object_schema({
            "requirement":{"type":"string","enum":list(groups)}, "reason":{"type":"string","minLength":1}})})
        def expand(row):
            selected = row.pop("preserved_groups")
            for choice in selected:
                for old, new in groups[choice["requirement"]]:
                    row["revision_dispositions"].append({
                        "operation":"replace","old_ids":[old],"new_ids":[new],
                        "authority":[{"source":"owner_reentry","quote":rev["sources"]["owner_reentry"]["text"]}],
                        "reason":choice["reason"]})
            return row
        self.then(owner,expand)

    def _review(self):
        ctx = self.context
        basis = ctx.get("controller_review_basis")
        if not basis:
            return
        nodes = [self.schema, *self.defs.values()]
        authority = next((n for n in nodes if {"basis_hash", "candidate_hash", "coverage", "choices_complete"}
                          <= n.get("properties", {}).keys()), None)
        plan = self.schema.get("title") == "PlanReviewPart"
        if not authority and not plan:
            return
        owner = self.schema if plan else authority
        supplement = (ctx.get("authority_completion") or ctx.get("research_review_completion")
                      or ctx.get("plan_review_completion") or {})
        pending = set(supplement.get("pending_criterion_ids", [r["id"] for r in basis["criteria"]]))
        catalogue = basis["criteria"]
        if supplement.get("research_document_evidence"):
            from .research_gate import acquisition_choices, document_witnesses, witness_criteria
            options = document_witnesses(basis) or acquisition_choices(basis, ctx)
            if options != supplement["research_document_evidence"]:
                raise StateConflict("研究补审可选文档与原始依据不一致。")
            catalogue = witness_criteria(basis, options)
        rows = [r for r in catalogue if r["id"] in pending]
        deferred = [r for r in rows if r.get("clause") and r.get("later")]
        current = [r for r in rows if not (r.get("clause") and r.get("later"))]
        self.fixed(owner, basis_hash=basis["hash"], candidate_hash=basis["candidate_hash"])
        if "intake_contract" in basis:
            self._intake_contract(basis, owner)
        field = "criteria" if plan else "coverage"
        item_name = "PlanCriterion" if plan else "CriterionAssessment"
        if not plan and "IndexedCriterion" in self.defs:
            item_name = "IndexedCriterion"
        elif not plan and "CheckedCriterion" in self.defs:
            item_name = "CheckedCriterion"
        item = deepcopy(self.defs[item_name])
        remove(item, "criterion_id")
        if "checks" in item["properties"] and item_name == "IndexedCriterion":
            remove(item, "checks")
            check = deepcopy(self.defs["BehaviorCheck"])
            remove(check, "case_id")
            self.defs["SourceBehavior"] = check
            self.guide["source_inventory"] = (
                "Account for each named source focus in its full line and context. Identify each required "
                "trigger and observable outcome with all applicable rN targets, including prototype and runtime. "
                "Use context for nonrequirements and explain supersession with the actual newer source. "
                "A missing or inadequate allocation must block the line with a finding. Use null for unknowns.")
            if self.version == SOURCE_REVIEW_VERSION:
                self._source_behavior(basis, check)
        if "probes" in item["properties"]:
            remove(item, "probes")
            probe = deepcopy(self.defs["AcceptanceProbe"])
            remove(probe, "target")
            self.probe = self.defs["ScheduledProbe"] = probe
            self.guide["crosscheck_instruction"] = (
                "For each crosscheck compare all rows of that acceptance item and all prior counterexamples "
                "against the submitted sources. Probe the same failure in each applicable prototype and runtime "
                "path, including boundary values and alternate triggers. Report every remaining gap as a finding. "
                "Give a specific incorrect behavior and distinguishing observation at each rN. "
                "Use null for a missing answer, never infer approval from another row.")
        if not plan:
            proof = deepcopy(self.defs["IntakeFindingAuthority" if "intake_evidence" in basis else "FindingAuthority"])
            if "intake_evidence" in basis:
                self.intake_proof = proof
                if self.version >= INTAKE_REVIEW_VERSION:
                    links = proof["properties"]["obligations"]
                    remove(proof, "obligations")
                    self.guide["intake_link_contract"] = (
                        "Every major or blocking finding needs nonempty proof.acceptance_links. Read "
                        "controller_review_basis.intake_evidence and select the affected targets and submitted "
                        "trigger/expected units. The empty unsupported list applies only to authority.obligations. "
                        "Use null for advisory or missing links. Missing evidence stays unresolved.")
                    put(proof, "acceptance_links", {
                        "anyOf": [{"type": "array", "items": links["items"], "minItems": 1}, {"type": "null"}],
                        "description": self.guide["intake_link_contract"]})
            remove(proof, "finding_index", "criterion_id")
            select_lines = self.version >= 2 and basis["scope"] == "coverage_review"
            if select_lines:
                self.guide["quotation_fields"] = (
                    "Select source_lines and method_lines as specified in the schema. "
                    "The controller reconstructs the exact quotations from the original texts.")
                feedback = supplement.get("revision_feedback") or {}
                if ("intake_contract" not in basis and "previous_dispositions" in feedback
                        and "revision_dispositions" in owner["properties"]):
                    original = owner["properties"]["revision_dispositions"]
                    put(owner, "revision_dispositions", {"anyOf": [
                        original, {"type": "string", "enum": ["retain_previous_dispositions"]}],
                        "description": "Supply updated mappings, or explicitly select the original mappings "
                                       "from revision_feedback after checking them against this full revision."})
                    def restore_dispositions(row):
                        if row["revision_dispositions"] == "retain_previous_dispositions":
                            row["revision_dispositions"] = deepcopy(feedback["previous_dispositions"])
                        return row
                    self.then(owner, restore_dispositions)
                span_types = span_schema()
                for quote_type, owner_text in (("source", "this criterion's statement"),
                                              ("method", "the selected method_source text")):
                    remove(proof, quote_type + "_quote")
                    put(proof, quote_type + "_lines", {"anyOf": span_types,
                        "description": f"Select inclusive 1-based lines of {owner_text}, split on newline. "
                                       "For a partial line select inclusive Unicode character columns. "
                                       "Use null when no quotation applies."})
                statements = {r["id"]: r["statement"] for r in current}
            finding = deepcopy(self.defs["Finding"])
            put(finding, "proof", proof)
            if item_name in {"CheckedCriterion", "IndexedCriterion"}:
                # Do not inline the full finding schema once per acceptance group.
                self.defs["CheckedFinding"] = finding
                finding = {"$ref": "#/$defs/CheckedFinding"}
            put(item, "findings", {"type": "array", "items": finding})
            remove(authority, "findings")
        witnesses = {f"w{i}": ref for i, ref in enumerate(sorted({
            w for r in current for w in r.get("witnesses", [])}), 1)}
        self.guide["execution_witnesses"] = witnesses
        if witnesses and basis["scope"] == "research" and basis.get("research_decisions"):
            self.guide["research_document_evidence"] = (
                "Each external research witness binds the clause to controller_research_operations and "
                "retrieved_sources. Inspect the relevant captures and select the offered key for satisfaction. "
                "Identify the supporting operations and sources in reason. These keys establish documented "
                "behavior only. Keep account access and live results unknown unless independently observed. "
                "Report missing required evidence as unverified with a grounded finding.")
        elif witnesses and basis["scope"] == "research" and ctx.get("controller_research_acquisition"):
            self.guide["research_document_evidence"] = (
                "The offered witness binds the current report, original claims and controller captures. "
                "For the due external research clause inspect all applicable supported claims for that "
                "requirement, their zero-based source_indexes and corresponding retrieved_sources. "
                "Select the witness only if those documents substantiate the research decision. "
                "Identify supporting operations, sources and unknowns in reason. Reject insufficient "
                "evidence. Documentation cannot verify account permissions or live execution.")
        inspection = basis.get("intake_contract", {}).get("inspection")
        if basis["scope"] == "research":
            inspection = (basis.get("research_decisions") or {}).get("inspection")
        reusable = inspection["reusable"] if inspection and not supplement else {}

        def bind(cid, row):
            if row == "confirmed" and cid in reusable:
                # An explicit independent confirmation can reuse the earlier
                # rationale. A missing or null decision still has no answer.
                return {"criterion_id": cid, "status": "satisfied", "reason": reusable[cid], "findings": []}
            row = dict(row)
            refs = row.pop("witnesses", [])
            if any(f"[observation:{ref}]" in row["reason"] and key not in refs for key, ref in witnesses.items()):
                raise ValueError("An observation marker requires its selected witness")
            if refs:
                row["reason"] += " " + " ".join(f"[observation:{witnesses[w]}]" for w in refs)
            return {**row, "criterion_id": cid}

        self.positions(owner, field, item, [r["id"] for r in current], prefix="c", name="criteria", identity=bind)
        if reusable:
            if basis["scope"] != "research":
                owner["properties"]["requirements_preserved"]["description"] = (
                    "True only after checking the whole current contract, both assessment parts and "
                    "all prior concerns against the full submitted input and answers.")
            self.guide["confirmed_rule"] = (
                "Only for eligible unchanged criteria, select 'confirmed' to reaffirm the previous "
                "judgment and reason after checking all dependencies. Otherwise supply a fresh assessment "
                "with any findings. Null means unknown. Recheck the entire contract before approval.")
            self.guide["confirmable"] = {}
            table = owner["properties"][field]["properties"]
            for slot, cid in self.guide["criteria"].items():
                if cid in reusable:
                    self.guide["confirmable"][slot] = cid
                    table[slot] = {"anyOf": [*table[slot]["anyOf"], {"type": "string", "enum": ["confirmed"]}]}
        available = {ref: key for key, ref in witnesses.items()}
        variants = {}
        for slot, criterion in zip(self.guide["criteria"], current, strict=True):
            if line := criterion.get("source_line"):
                variant = {**item, "properties": dict(item["properties"]), "required": list(item["required"])}
                cases = line["cases"]
                checks = object_schema({key: {"anyOf": [{"$ref": "#/$defs/SourceBehavior"}, {"type": "null"}]}
                                        for key in cases})
                self.tables.add(id(checks))
                self.crosschecks.add(id(variant))
                self.then(checks, lambda values, cases=cases: [
                    {"case_id": cases[key]["id"], **entry} for key, entry in values.items() if entry is not None])
                put(variant, "checks", checks)
                owner["properties"][field]["properties"][slot] = {"anyOf": [variant, {"type": "null"}]}
                continue
            if group := criterion.get("crosscheck"):
                # Each position belongs to an exact row in this group, including on partial replay.
                variant = {**item, "properties": dict(item["properties"]), "required": list(item["required"])}
                probes = object_schema({key: {"anyOf": [{"$ref": "#/$defs/ScheduledProbe"}, {"type": "null"}]}
                                        for key in group["rows"]})
                self.tables.add(id(probes))
                self.crosschecks.add(id(variant))
                self.then(probes, lambda values: [{"target": key, **entry} for key, entry in values.items()
                                                 if entry is not None])
                put(variant, "probes", probes)
                owner["properties"][field]["properties"][slot] = {"anyOf": [variant, {"type": "null"}]}
                continue
            options = tuple(available[ref] for ref in criterion.get("witnesses", []))
            if options:
                if options not in variants:
                    name = variants[options] = "WitnessAnswer" + str(len(variants) + 1)
                    variant = {**item, "properties": dict(item["properties"]), "required": list(item["required"])}
                    put(variant, "witnesses", {"type": "array", "items": {"type": "string", "enum": list(options)}})
                    self.defs[name] = variant
                owner["properties"][field]["properties"][slot] = {
                    "anyOf": [{"$ref": "#/$defs/" + variants[options]}, {"type": "null"}]}
        observations = observation_slots(basis)
        references = basis["criteria"]
        if (basis.get("intake_plan") and not basis["correction"] and not basis["unsupported"]
                and "dispositions" not in self.schema["properties"]):
            # No amendment needs preservation IDs. Only submitted/accepted goals
            # can be referenced here, never the hundreds of local check IDs.
            from .review_authority import GOAL_KINDS
            references = [c for c in references if c["kind"] in GOAL_KINDS]
        goals = {f"g{i}": c["id"] for i, c in enumerate(references, 1)}
        self.guide.update(observations=observations, criterion_references=goals)
        proof_node = self.defs["PlanFindingEvidence"] if plan else proof
        if basis["scope"] == "research":
            from .research_gate import review_positions
            review_positions(self, basis, owner, item, observations)
        self.selections(proof_node, "observation_refs", observations, multiple=True)
        for name in ("TechnicalChoice", "ObligationSource", "AmendmentAssessment"):
            if name in self.defs:
                for reference in ("goal_ids", "preserve_ids"):
                    self.selections(self.defs[name], reference, goals, multiple=True)
        def join(row):
            criteria = row[field]
            criteria.extend({"criterion_id": r["id"], "status": "later_stage", "reason":
                             "Deferred by the accepted schedule or task scope.", "findings": []} for r in deferred)
            order = {r["id"]: i for i, r in enumerate(rows)}
            criteria.sort(key=lambda r: order[r["criterion_id"]])
            if plan:
                return row
            findings, proofs = [], []
            for criterion in criteria:
                for entry in criterion.pop("findings"):
                    proof = entry.pop("proof")
                    if self.version >= INTAKE_REVIEW_VERSION:
                        proof["obligations"] = proof.pop("acceptance_links") or []
                    if select_lines:
                        cid = criterion["criterion_id"]
                        method = basis["sources"].get(proof["method_source"], {})
                        for quote_type, text in (("source", statements[cid]), ("method", method.get("text", ""))):
                            selection = proof.pop(quote_type + "_lines")
                            quote = selected_text(text, selection)
                            if quote is None or selection is not None and not quote.strip():
                                self.invalid_selections.setdefault(cid, []).append({
                                    "field": quote_type, "source": cid if quote_type == "source" else proof["method_source"],
                                    "line_count": len(text.split("\n")) if text else 0,
                                    "selection": selection})
                            proof[quote_type + "_quote"] = quote or ""
                    proofs.append({**proof, "criterion_id": criterion["criterion_id"], "finding_index": len(findings)})
                    findings.append(entry)
            return {**row, "findings": proofs, "_finding_bodies": findings}

        self.then(owner, join)
        retained = [x["coverage"] for x in supplement.get("retained_items", {}).values()]
        retained += supplement.get("retained_coverage", []) + supplement.get("retained_criteria", [])
        probe_counts = {r["id"]: len(r["crosscheck"]["rows"]) for r in rows if r.get("crosscheck")}
        case_counts = {r["id"]: len(r["source_line"]["cases"]) for r in rows if r.get("source_line")}
        def verdict(row, criteria, assessment, findings):
            concern = row.pop("open_concern")
            row["approved"] = (len(criteria) == len(rows) and not concern.strip()
                               and (self.version != SOURCE_REVIEW_VERSION or all(
                                   c["kind"] != "superseded" or c.get("superseded_by")
                                   for item in criteria for c in item.get("checks", [])))
                               and (not case_counts or all(len(c.get("checks", [])) == case_counts.get(c["criterion_id"], 0)
                                                           for c in criteria))
                               and assessment["choices_complete"] and assessment["requirements_preserved"]
                               and (not probe_counts or all(
                                   len(c.get("probes", [])) == probe_counts.get(c["criterion_id"], 0)
                                   and all(p["counterexample"].strip() and p["observation"].strip()
                                           for p in c.get("probes", [])) for c in criteria))
                               and not any(f["severity"] in {"major", "blocking"} for f in findings)
                               and all(c["status"] in {"satisfied", "later_stage"} for c in [*criteria, *retained]))
            if concern.strip():
                row["summary"] += "\n" + concern
        if plan:
            node = self.defs["PlanVerdict"]
            remove(node, "approved")
            put(node, "open_concern", {"type": "string"})
            def finish_plan(row):
                if row["verdict"] is not None:
                    verdict(row["verdict"], row[field], row["verdict"], [f for c in row[field] for f in c["findings"]])
                return row
            self.then(owner, finish_plan)
        else:
            for node in nodes:
                if {"approved", "findings", "authority"} <= node.get("properties", {}).keys():
                    keep = "open_concern" in node["properties"]
                    remove(node, "findings", "approved")
                    put(node, "open_concern", {"type": "string"})
                    def finish(row, keep_concern=keep):
                        a = row["authority"]
                        row["findings"] = a.pop("_finding_bodies")
                        concern = row["open_concern"]
                        verdict(row, a["coverage"], a, row["findings"])
                        if keep_concern:
                            row["open_concern"] = concern
                        return row
                    self.then(node, finish)

        if "Disposition" in self.defs and "dispositions" in self.schema["properties"]:
            earlier = supplement.get("prior_findings", {})
            item = deepcopy(self.defs["Disposition"])
            remove(item, "finding_hash")
            self.selections(item, "criterion_id", {"": "", **goals})
            if self.version >= 3:
                self.selections(item, "evidence_refs", observations, multiple=True)
            self.positions(self.schema, "dispositions", item, sorted(earlier), prefix="f", name="prior_findings",
                           identity=lambda key, row: {**row, "finding_hash": key})
        contracts = ctx.get("preview_contracts")
        if contracts and "ActionMapping" in self.defs:
            from .preview_review_completion import actions
            pairs = supplement.get("pending_actions", sorted(actions(contracts)))
            for node in nodes:
                if "mappings" in node.get("properties", {}):
                    item = deepcopy(self.defs["ActionMapping"])
                    remove(item, "previous_index", "source_preview_hash")
                    self.positions(node, "mappings", item, pairs, prefix="a", name="preview_actions",
                                   identity=lambda pair, row: {**row, "source_preview_hash": pair[0], "previous_index": pair[1]})

    def _plan(self):
        ctx = self.context
        catalog = ctx.get("controller_evidence_capabilities") or {}
        source = ctx.get("evidence_requirement_source") or {}
        plan = ctx.get("plan") or {}
        base = ctx.get("plan_proposal_base") or {}
        for node in [self.schema, *self.defs.values()]:
            props = node.get("properties", {})
            if {"catalog_hash", "source_binding"} <= props.keys():
                self.fixed(node, catalog_hash=catalog.get("hash"), source_binding=source.get("hash"),
                           candidate_hash=ctx.get("evidence_candidate_hash") or (digest(plan) if plan else None))
            self.fixed(node, base_revision=ctx.get("base_revision"), base_plan_hash=base.get("plan_hash"),
                       base_contract_hash=base.get("evidence_hash"))
            if "previous_hash" in props and "obligation_id" in props and base:
                hashes = {r["id"]: digest(r) for r in (plan.get("evidence_contract") or {}).get("obligations", [])}
                remove(node, "previous_hash")
                self.then(node, lambda row: {**row, "previous_hash": hashes[row["obligation_id"]]})
        if "CheckProductionAssessment" in self.defs and plan:
            from .check_production import _targets
            from .models import parse_plan
            expected = _targets(parse_plan(plan))
            commands = {t["id"]: t.get("checks", []) for t in plan["tasks"]}
            item = deepcopy(self.defs["CheckProductionBinding"])
            remove(item, "target", "task_id", "index", "value")
            put(item, "producers", {"type": "array", "items": {"type": "integer", "minimum": 0},
                "description": "Choose task check indexes for a task acceptance. For final_checks return an empty list; the controller binds its own command."})
            def bind(entry, row):
                target, task, index = entry
                checks = commands[task] if task else plan["final_checks"]
                indexes = row["producers"] if task else [index]
                return {**row, "target": target, "task_id": task, "index": index, "value": expected[tuple(entry)],
                        "producers": [{"index": i, "command": checks[i]} for i in indexes]}
            self.positions(self.defs["CheckProductionAssessment"], "bindings", item, [list(key) for key in expected], prefix="b",
                           name="check_bindings", identity=bind)
            final_item = deepcopy(item)
            remove(final_item, "producers")
            self.defs["FinalCheckAnswer"] = final_item
            properties = self.defs["CheckProductionAssessment"]["properties"]["bindings"]["properties"]
            for slot, target in self.guide["check_bindings"].items():
                if target[0] == "final_checks":
                    properties[slot] = {"anyOf": [{"$ref": "#/$defs/FinalCheckAnswer"}, {"type": "null"}]}
        obligation = self.defs.get("EvidenceObligation")
        root_fields = self.schema.get("properties", {})
        retained = (ctx.get("workspace_metadata_correction") or {}).get("retained_fields", {})
        if obligation and catalog and ("evidence_contract" in root_fields or "evidence_update" in root_fields):
            remove(obligation, "value")
            capability_fields = ("capability_version", "producer", "production_stage")
            proposed = object_schema({k: obligation["properties"][k] for k in capability_fields})
            remove(obligation, *capability_fields)
            put(obligation, "unregistered_capability", {"anyOf": [proposed, {"type": "null"}],
                "description": "Null for any capability in the supplied catalog. Describe requested unregistered capabilities explicitly."})
            capabilities = {r["id"]: r for r in catalog["capabilities"]}
            def bind_capability(row):
                declaration = row.pop("unregistered_capability")
                cap = capabilities.get(row["capability"])
                if cap is None and declaration is not None:
                    return {**row, **declaration}
                if cap is None or declaration is not None:
                    raise ValueError("Capability declaration differs from its frozen catalog")
                return {**row, "capability_version": cap["version"], "producer": cap["producer"], "production_stage": cap["stage"]}
            self.then(obligation, bind_capability)
            def bind_values(row):
                proposal = {**retained, **row}
                original = plan if ctx.get("plan_patch") else {}
                tasks = {t["id"]: t for t in proposal.get("tasks", original.get("tasks", []))}
                for task in proposal.get("upsert_tasks", []):
                    tasks[task["id"]] = task
                for name in proposal.get("remove_tasks", []):
                    tasks.pop(name, None)
                obligations = list((row.get("evidence_contract") or {}).get("obligations", []))
                for change in (row.get("evidence_update") or {}).get("changes", []):
                    if change["operation"] in {"add", "replace"}:
                        obligations.append(change.get("obligation") or change["replacement"])
                for ob in obligations:
                    owner = (tasks[ob["task_id"]] if ob["target"] in {"checks", "acceptance"} else
                             proposal if proposal.get(ob["target"]) is not None else original)
                    ob["value"] = owner[ob["target"]][ob["index"]]
                return row
            self.then(self.schema, bind_values)

    def _recovery(self):
        ctx = self.context
        retained_claims = {}
        if "controller_research_base" in ctx:
            from .research_edits import presentation
            retained_claims = presentation(self)
        elif (ctx.get("workspace_authoring", {}).get("contracts", {}).get("research_workflow")
              and not ctx.get("workspace_metadata_correction") and not ctx.get("controller_research_acquisition")
              and "sources" in self.schema["properties"]):
            from .research_edits import split_sources
            split_sources(self)
        if self.version == 4 and ctx.get("intake_supplement") and "Correction" in self.defs:
            item = deepcopy(self.defs["Correction"])
            remove(item, "slot")
            self.positions(self.schema, "corrections", item, sorted(ctx["pending"]), prefix="d",
                           name="unresolved_findings", identity=lambda slot, row: {**row, "slot": slot})
        repair = (ctx.get("workspace_authoring") or {}).get("repair_basis")
        research = ctx.get("controller_research_acquisition") or {}
        correction = ctx.get("workspace_metadata_correction") or {}
        if correction.get("research_gaps") and "GapChoice" in self.defs:
            item = deepcopy(self.defs["GapChoice"])
            remove(item, "slot")
            self.selections(item, "schedule_rows", {key: key for key in correction["schedule"]}, multiple=True)
            self.positions(self.schema, "decisions", item, correction["research_gaps"],
                           prefix="m", name="research_gaps", identity=lambda slot, row: {**row, "slot": slot})
        for node in [self.schema, *self.defs.values()]:
            props = node.get("properties", {})
            if "trigger" in props and "basis_hash" in props:
                self.fixed(node, basis_hash=repair)
            if "comparisons" in props:
                self.fixed(node, comparison_hash=ctx.get("comparison_hash"))
            if "clauses" in props and ctx.get("scope_allocation") == "propose" and "AcceptanceClause" in self.defs:
                ids = (ctx.get("allocation_completion") or {}).get("pending_requirement_ids", [r["id"] for r in ctx["requirements"]])
                item = deepcopy(self.defs["AcceptanceClause"])
                remove(item, "requirement_id")
                self.positions(node, "clauses", {"type": "array", "items": item}, ids, prefix="r",
                               name="requirements", identity=lambda cid, rows: [{**r, "requirement_id": cid} for r in rows])
                self.then(node, lambda row: {**row, "clauses": [r for group in row["clauses"] for r in group]})
            if "reviewed_requirements" in props and ctx.get("scope_allocation") == "check":
                self.fixed(node, proposal_hash=ctx["proposal_hash"])
                ids = (ctx.get("allocation_completion") or {}).get("pending_requirement_ids", [r["id"] for r in ctx["requirements"]])
                self.positions(node, "reviewed_requirements", {"type": "boolean"}, ids, prefix="r", name="requirements",
                               identity=lambda cid, checked: cid if checked else None)
                self.then(node, lambda row: {**row, "reviewed_requirements": [i for i in row["reviewed_requirements"] if i is not None]})
            if "episode_id" in props and "claims" in props and research:
                from .research_acquisition import resolution_status

                self.fixed(node, episode_id=research["episode_id"])
                item = deepcopy(self.defs["ClaimDisposition"])
                remove(item, "claim_id")
                def claim(cid, row):
                    if row == "retain":
                        return {**retained_claims[cid], "_retain": True}
                    return {**row, "claim_id": cid}
                self.positions(node, "claims", item, [r["id"] for r in research["claims"]], prefix="q", name="claims",
                               identity=claim)
                for slot, cid in self.guide["claims"].items():
                    if cid in retained_claims:
                        table = node["properties"]["claims"]["properties"]
                        table[slot] = {"anyOf": [*table[slot]["anyOf"], {"type": "string", "enum": ["retain"]}]}
                remove(node, "status")
                self.then(node, lambda row: {**row, "status": resolution_status(
                    row["claims"], row["missing_information"], len(research["claims"]))})
            if "comparisons" in props and ctx.get("comparison_hash"):
                identifiers = [r["id"] for topic in sorted(ctx["previous"]) for r in ctx["current"][topic]]
                ref = props["comparisons"]["items"]["$ref"].split("/")[-1]
                item = deepcopy(self.defs[ref])
                remove(item, "current_id")
                if ref == "InteractionComparison" and (target := ctx.get("prototype_method_target")):
                    self.fixed(item, target=target, previous_target=target)
                previous = {f"p{i}": identity for i, identity in enumerate(sorted({
                    r["id"] for topic in ctx["previous"].values() for r in topic["observations"]}), 1)}
                self.guide["previous_observations"] = previous
                self.selections(item, "previous_id", previous)
                self.positions(node, "comparisons", item, identifiers, prefix="o", name="current_observations",
                               identity=lambda cid, row: {**row, "current_id": cid})

    def _transition(self):
        ctx = self.context
        transition = ctx.get("delivery_design_transition") or {}
        for node in [self.schema, *self.defs.values()]:
            props = node.get("properties", {})
            if "binding_hash" in props and node.get("title") == "RecordingAssessment":
                self.fixed(node, binding_hash=ctx.get("recording_review_binding"))
            if node.get("title") == "DesignSubmission":
                self.fixed(node, input_hash=ctx.get("input_hash"))
            if node.get("title") == "DesignTransitionAssessment" and transition:
                self.fixed(node, input_hash=transition["input_hash"])
                previous = (transition.get("previous_review") or {}).get("review", {}).get("authority", {}) or {}
                for name, rows, field in (("changes", transition["changes"], "change_id"),
                                          ("previous_choices", previous.get("technical_choices", []), "choice_id")):
                    item = deepcopy(self.defs[props[name]["items"]["$ref"].split("/")[-1]])
                    remove(item, field)
                    self.positions(node, name, item, [r["id"] for r in rows], prefix="d", name=name,
                                   identity=lambda cid, row, f=field: {**row, f: cid})
            if node.get("title") == "DesignPlanImpact" and transition.get("binding"):
                self.fixed(node, input_hash=transition["binding"])
                for name in ("tasks", "globals"):
                    item = deepcopy(self.defs["DesignImpactRow"])
                    remove(item, "before_hash", "id")
                    self.positions(node, name, item, transition[name], prefix="d", name="impact_" + name,
                                   identity=lambda old, row: {**row, "id": old["id"], "before_hash": old["before_hash"]})
            if "proposed_impact_hash" in props and ctx.get("plan_patch_proposal", {}).get("design_impact"):
                self.fixed(node, proposed_impact_hash=digest(ctx["plan_patch_proposal"]["design_impact"]))

    def _walk(self, value, node, *, restore):
        if "$ref" in node:
            return self._walk(value, self.defs[node["$ref"].split("/")[-1]], restore=restore)
        if "anyOf" in node and value is not None:
            if (not restore and node is self.source_behavior and isinstance(value, dict)
                    and value.get("kind") == "superseded" and value.get("superseded_by") is None):
                # Keep the rest of the batch, but let item validation reject a missing selection.
                value = {**value, "superseded_by": []}
            choices = [s for s in node["anyOf"] if s.get("type") != "null"]
            if len(choices) == 1:
                return self._walk(value, choices[0], restore=restore)
            for branch in choices:
                if Draft202012Validator({**branch, "$defs": self.defs}).is_valid(value):
                    return self._walk(value, branch, restore=restore)
        if isinstance(value, list) and "items" in node:
            return [self._walk(row, node["items"], restore=restore) for row in value]
        if isinstance(value, dict) and "properties" in node:
            props = node["properties"]
            if not restore and node is self.contract_owner:
                # Keep partial findings for correction. Empty selections cannot
                # satisfy the approval-time completeness checks.
                value = {**{k: [] for k in ("preserved_groups", "resolutions") if k in props}, **value}
            if id(node) in self.crosschecks and not restore:
                name = "checks" if "checks" in props else "probes"
                if value.get(name) is None:
                    value = {**value, name: {}}
            if node is self.probe and not restore:
                # Retain incomplete probes and any associated concerns for the group supplement.
                value = {**dict.fromkeys(props, ""), **value}
            if node is self.intake_proof and not restore:
                # Preserve the objection for targeted correction when its links are missing.
                if self.version >= INTAKE_REVIEW_VERSION:
                    if value.get("acceptance_links") in (None, []):
                        value = {**value, "acceptance_links": None}
                else:
                    value = {"obligations": [], **value}
            if id(node) in self.tables and not restore:
                value = dict.fromkeys(props) | value
            value = {k: self._walk(v, props[k], restore=restore) if k in props else v for k, v in value.items()}
            if restore:
                for transform in self.transforms.get(id(node), ()):
                    value = transform(value)
        return value

    def complete_missing(self, value):
        return self._walk(value, self.schema, restore=False)

    def restore(self, value):
        try:
            self.invalid_selections = {}
            result = self._walk(value, self.schema, restore=True)
            if self.invalid_selections:
                raise InvalidSourceSelection(result, self.invalid_selections)
            return result
        except (IndexError, KeyError, TypeError) as exc:
            raise ValueError("Response selected a value outside the frozen request") from exc

    def metadata_fields(self, value):
        """Recover valid independent author fields from an incomplete native answer."""
        from jsonschema.exceptions import ValidationError
        if not isinstance(value, dict):
            return {}
        partial = {}
        for key, field in self.schema["properties"].items():
            if key not in value:
                continue
            answer = self._walk(value[key], field, restore=False)
            if not Draft202012Validator({**field, "$defs": self.defs}).is_valid(answer):
                continue
            try:
                partial[key] = self._walk(answer, field, restore=True)
            except (ValueError, KeyError, IndexError, TypeError, ValidationError):
                continue
        for transform in self.transforms.get(id(self.schema), ()):
            try:
                partial = transform(deepcopy(partial))
            except (KeyError, ValueError, IndexError, TypeError):
                # An evidence value may depend on an unanswered task or command.
                partial.pop("evidence_contract", None)
                partial.pop("evidence_update", None)
        return partial
