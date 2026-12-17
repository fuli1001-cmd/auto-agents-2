"""Freeze the scope of an ordinary independent research decision before dispatch."""
from .faults import StateConflict
from .research_operations import checked_scope
from .util import digest

KEY = "research_decisions"
LEGACY_VERSION = "research-decisions-v1"
VERSION = "research-decisions-v2"
NOTES = "research_review_notes"
ACQUISITION = "research_acquisition_evidence"
ACQUISITION_VERSION = "acquisition-evidence-v1"

AUTHOR_RULE = (
    "The research gate establishes that the required routes have a usable and evidence-backed basis for the next "
    "stage. Prioritize the accepted clauses due in research, including documented capability, compatible versions, "
    "required inputs and results, and limitations or unknowns that change route choice, safe handling or cost "
    "feasibility. Group related rules for each such decision in one pass. Record details needed later next to "
    "their source and intended design or verification check. Carry forward still-supported details from the last "
    "report. Never downgrade an explicitly due research deliverable or assert a live outcome from documentation."
)
REVIEW_RULE = (
    "Use controller_review_basis.research_decisions.blocking_clauses as the finite list of research gates. For "
    "each proposed defect or evidence gap give the exact due clause and explain in rationale which required "
    "research delivery, route choice, safety boundary or cost decision cannot yet be made and why. Examples "
    "include an unsupported required capability, an unresolved service limit that governs route viability, or "
    "a misleading claim that could cause an unauthorized submission. An omitted supplier field, literal SDK "
    "shape, optional tuning value, price breakdown or UI mapping is a later-stage note unless an explicit "
    "research clause needs it or its absence has a material consequence for that decision now. Put such notes "
    "in minor advisory findings with concrete evidence and the next check. Keep the operation and preservation "
    "rows as supporting checks and put any genuine blocker on the due clause. Retain applicable earlier "
    "research_revision.notes for handoff. Group related omissions against the same decision in one pass. "
    "When the basis has an open correction, verify the corrected text even if "
    "it is now in the generated source appendix. On approval, map each original correction quote to the exact "
    "replacement text and preserve the required IDs. Runtime proof comes from the assigned checks."
)
HANDOFF_RULE = (
    "Use research_review_notes in design and planning with the accepted requirements. Map relevant source-based "
    "follow-ups to the already required design or verification work and keep any remaining uncertainty explicit. "
    "Execution evidence comes from the checks at their assigned stage."
)


def review_key(operation):
    return "research/decision-review/" + operation


def _binding(pending, operation, scope, version=VERSION):
    return {"version": version, "operation": operation, "scope": digest(scope),
            "candidate": digest(pending["candidate"]), "document": digest(pending["document"]),
            "retrieved": digest(pending["retrieved"])}


def reserve(store, run, operation, candidate, document, retrieved):
    """Use the new scope only for the exact ordinary review that has yet to start."""
    from .research_review_operation import LEGACY, PENDING, SUCCESSOR

    pending = store.get(run, PENDING) or {}
    if (candidate is None or pending.get("spec", {}).get("purpose") not in {"research", "research_recovery"}
            or pending.get("phase") != "sealed" or pending.get("integrated")
            or not pending.get("capture_appendix") or pending.get("candidate") != candidate.model_dump()
            or pending.get("document") != document or pending.get("retrieved") != retrieved
            or operation not in {LEGACY, SUCCESSOR + candidate.seal["hash"]}):
        return
    scope = checked_scope(pending)
    if not scope:
        return
    key = review_key(operation)
    binding = _binding(pending, operation, scope)
    if saved := store.get(run, key):
        if saved not in (binding, _binding(pending, operation, scope, LEGACY_VERSION)):
            raise StateConflict("研究审查的报告或验收范围已经变化。")
        return

    def publish(db, _):
        def get(name):
            return store.checkpoint_get_db(db, run, name)

        if get(PENDING) != pending or get("control/cancel"):
            raise StateConflict("研究审查开始前的报告或运行状态已经变化。")
        if get(key) not in (None, binding):
            raise StateConflict("研究审查已有另一份范围记录。")
        if (any(get(prefix + operation) is not None for prefix in (
                "invocation/", "provider-result/", "research-review-completed/"))
                or store.checkpoint_keys_db(db, run, prefix="infra/" + operation + "/")):
            return {}  # Preserve the original policy of a dispatched review, including refusals.
        return {key: binding}

    store.checkpoints(run, {}, publication=publish)


def policy(store, run, operation, pending, scope, *, schedule=None):
    marker = store.get(run, review_key(operation))
    if marker is None:
        return None
    version = marker.get("version") if isinstance(marker, dict) else None
    if not scope or version not in (LEGACY_VERSION, VERSION) or marker != _binding(pending, operation, scope, version):
        raise StateConflict("研究审查缺少相符的报告、资料或验收范围。")
    policy = {"version": version, "blocking_clauses": sorted(scope)}
    from . import research_report
    if pending["spec"]["contracts"].get(research_report.FLOW) == research_report.CURRENT:
        policy["targeted"] = True
        if pending["spec"]["purpose"] == "research_recovery":
            from .acceptance_clauses import criteria
            from .research_operations import DIMENSIONS

            doc = pending["document"]
            claims = doc["acquisition_resolution"]["claims"]
            links = {}
            for op in doc["research_operations"]["operations"]:
                cited = {c["source"] - 1 for field in DIMENSIONS for c in op[field]["citations"]}
                for cid in op["clause_ids"]:
                    links.setdefault(cid, set()).update(cited)
            requirements = {row["id"]: row["clause"]["requirement_id"] for row in
                            criteria({"acceptance_schedule": schedule}, "research") if row["id"] in scope}
            policy["supported_sources"] = {
                cid: sorted({index for row in claims if row["disposition"] == "supported"
                             and req in row["requirement_ids"] for index in row["source_indexes"]
                             if index in links.get(cid, set())})
                for cid, req in requirements.items()}
    return policy


def review_positions(fields, basis, owner, item, observations):
    """Only offered due positions may carry a product defect or evidence gap."""
    import copy

    policy = basis.get(KEY) or {}
    if not policy.get("targeted"):
        return
    slots = fields.guide["criteria"]
    allowed = {v: k for k, v in slots.items() if v in policy["blocking_clauses"]}
    rows = {r["id"]: r for r in basis["criteria"]}
    fields.guide["research_blocking_positions"] = {
        slot: [rows[cid]["clause"]["requirement_id"], rows[cid]["clause"]["key"]]
        for cid, slot in allowed.items()}
    fields.guide["research_finding_rule"] = (
        "Place each defect or evidence_gap once under its due research_blocking_positions slot. "
        "Name related claims, operations and affected fields together in that finding. Select the matching "
        "operation:<ID>:<dimension> observation keys when the issue can be localized. Check the same "
        "condition across sibling endpoints and versions. Other positions admit only advisory notes or "
        "a real dispute about the governing source. Do not assert unsupported coverage. Preserve missing "
        "judgments and open concerns. Always reassess overall scope, previous objections and all due clauses.")
    if inspection := policy.get("inspection"):
        fields.guide["research_focus"] = {k: v for k, v in inspection.items() if k != "reusable"}
    # The underlying validator still checks all mappings, statuses, authority and evidence.
    support = copy.deepcopy(item)
    restricted = support["properties"]["findings"]["items"]["properties"]["proof"]
    restricted["properties"]["kind"]["enum"] = ["advisory", "source_dispute"]
    fields.selections(restricted, "observation_refs", observations, multiple=True)
    fields.defs["ResearchSupportingAnswer"] = support
    table = owner["properties"]["coverage"]["properties"]
    for slot, cid in slots.items():
        if cid not in allowed:
            table[slot] = {"anyOf": [{"$ref": "#/$defs/ResearchSupportingAnswer"}
                                     if v.get("$ref") == "#/$defs/Answer_criteria" else v
                                     for v in table[slot]["anyOf"]]}


def _documents(basis):
    from .research_dates import version_snapshot
    observations = basis["observations"]
    documents = basis.get("citation_documents")
    if not documents or not observations.get("retrieved_sources"):
        return False
    for key, doc in documents.items():
        text = doc.get("text") or {}
        version = key.replace("citation-date:", "citation-version:", 1)
        if (text.get("kind") != "research_extracted" or type(text.get("bytes")) is not int or text["bytes"] <= 0
                or not text.get("hash") or key != "citation-date:" + digest([doc.get("url"), text["hash"]])
                or observations.get(key) != digest(doc) or not version_snapshot(basis, version)):
            return False
    return True


def document_witnesses(basis):
    """Bind each due research decision to its frozen checklist and captured sources."""
    from .research_operations import REVIEW

    decision = basis.get(KEY) or {}
    if basis.get("scope") != "research" or decision.get("version") not in (VERSION, LEGACY_VERSION):
        return {}
    observations = basis["observations"]
    if not observations.get(REVIEW) or not _documents(basis):
        return {}
    mapped = {cid for row in basis["criteria"] if row["kind"] == "research_evidence"
              and row["id"].startswith("stage:research-operation-")
              for cid in row.get("clause_ids", [])}
    result = {}
    for row in basis["criteria"]:
        clause = row.get("clause")
        cid = row["id"]
        if (clause and not row["later"]
                and row["gate"] == clause["owner"] == clause["due"] == "provider_research"
                and clause["evidence"] == "external" and cid in decision["blocking_clauses"] and cid in mapped
                and ("supported_sources" not in decision or decision["supported_sources"].get(cid))):
            witness = digest([cid, observations[REVIEW], observations["retrieved_sources"]])
            if row.get("witnesses") == [] or (decision["version"] == VERSION and row.get("witnesses") == [witness]):
                result[cid] = witness
    return result


def acquisition_identifiers(basis):
    """Derive only the identities reproducible from a frozen replacement review."""
    from .research_acquisition import CONTEXT

    observations = basis.get("observations", {})
    if (basis.get("scope") != "research" or KEY in basis or not observations.get(CONTEXT)
            or not observations.get("candidate") or observations["candidate"] != basis["candidate_hash"]
            or "failed_research" not in basis["sources"] or not _documents(basis)):
        return {}
    return {row["id"]: digest([ACQUISITION_VERSION, row["id"], basis["candidate_hash"],
                               observations[CONTEXT], observations["retrieved_sources"]])
            for row in basis["criteria"] if (clause := row.get("clause")) and not row["later"]
            and row["gate"] == clause["owner"] == clause["due"] == "provider_research"
            and clause["evidence"] == "external" and row.get("witnesses") == []}


def acquisition_choices(basis, request):
    """Expose a document set only for clauses linked through supported, source-indexed claims."""
    from .research_acquisition import CONTEXT
    from .research_dates import document_refs

    identifiers = acquisition_identifiers(basis)
    if not identifiers:
        return {}
    observations = basis["observations"]
    document = request.get("research") or {}
    acquisition = request.get(CONTEXT) or {}
    resolution = document.get("acquisition_resolution") or {}
    retrieved = request.get("retrieved_sources", [])
    sources = document.get("sources", [])
    claims = resolution.get("claims", [])
    wanted = {row["id"] for row in acquisition.get("claims", [])}
    if (document.get("output_protocol") != "workspace-files-v1" or not document.get("document_refs")
            or not sources or len(sources) != len(retrieved) or not acquisition.get("documents")
            or digest({"research": document}) != basis["candidate_hash"]
            or digest(acquisition) != observations[CONTEXT] or digest(retrieved) != observations["retrieved_sources"]
            or document_refs(retrieved) != basis["citation_documents"]
            or resolution.get("episode_id") != acquisition.get("episode_id") or resolution.get("status") != "ready"
            or resolution.get("missing_information") or not wanted or {r["claim_id"] for r in claims} != wanted
            or len(wanted) != len(claims)):
        return {}
    for source, captured in zip(sources, retrieved, strict=True):
        capture = captured.get("retrieval") or {}
        if (any(captured.get(k) != v for k, v in source.items()) or not capture.get("acquisition_receipt")
                or not capture.get("hash") or capture["hash"] != capture.get("artifact", {}).get("hash")):
            return {}
    linked = set()
    for claim in claims:
        indexes = claim["source_indexes"]
        if claim["disposition"] == "not_required" and not indexes:
            continue
        if (claim["disposition"] != "supported" or not indexes or len(indexes) != len(set(indexes))
                or any(type(i) is not int or not 0 <= i < len(retrieved) for i in indexes)):
            return {}
        linked.update(claim["requirement_ids"])
    return {r["id"]: identifiers[r["id"]] for r in basis["criteria"]
            if r["id"] in identifiers and r["clause"]["requirement_id"] in linked}


def witness_criteria(basis, choices=None):
    """Keep a dispatched v1 basis immutable, including its original empty witness lists."""
    if choices is None:
        choices = document_witnesses(basis)
    return [{**row, "witnesses": [choices[row["id"]]]} if row["id"] in choices
            else row for row in basis["criteria"]]


def review_notes(review):
    return [{**review["findings"][proof["finding_index"]], "criterion_id": proof["criterion_id"],
             "owner": proof["owner"], "source_refs": proof["observation_refs"]}
            for proof in review["authority"]["findings"] if proof["kind"] == "advisory"]


def notes(engine, run, published):
    if not published:
        return []
    pending = engine.store.get(run, "candidate/provider_research") or {}
    review = pending.get("review")
    if (not pending.get("integrated") or not review or review.get("approved") is not True
            or {k: v for k, v in published.items() if k != "verified_sources"} != pending.get("document")):
        return []
    saved = engine.store.get(run, "authority/reviews/" + digest(review)) or {}
    if not saved.get("basis", {}).get(KEY):
        return []
    receipt = engine.authority.receipt(run, review)
    if receipt.get("owned_candidate") != pending["document"]:
        raise StateConflict("研究交接意见没有对应当前已通过的报告。")
    return review_notes(review)
