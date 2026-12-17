"""Bound research drafts and sparse, explicit selections of their unchanged data."""
from copy import deepcopy

from . import research_acquisition, research_operations, research_report
from .faults import StateConflict
from .util import digest

KEY = "research_edits"
BASE = "controller_research_base"
PENDING = "candidate/provider_research"


def _require(condition):
    if not condition:
        raise StateConflict("调研修订没有匹配的上版报告、采集记录或修订许可。", phase="provider_research")


def predecessor(get, generation, upstream, base, *, guards=None):
    """Only the previous authorized return can supply files to a new writer."""
    def read(name):
        value = get(name)
        if guards is not None:
            guards[name] = value
        return value

    history = read(f"recovery/gate-history/{generation - 1}") or {}
    prior = history.get("checkpoints", {}).get(PENDING) or {}
    reset = history.get("pending") or {}
    if (reset.get("stage") != "provider_research" or prior.get("phase") != "sealed"
            or prior.get("integrated") or prior.get("upstream_sources") != upstream
            or prior.get("base") != base or not prior.get("candidate") or not prior.get("document")
            or not prior["document"].get("research_operations") or not reset.get("permit")):
        return None
    if "retrieved" in prior:
        checked = research_report.revision_inputs(read, generation, upstream)
        if not checked:
            return None
        _require(checked[0] == prior)
    else:
        # Collection failed before a review existed. Never infer a verdict
        # from the successful siblings, or ask to re-fetch a terminal URL.
        pointer = read(research_acquisition.CURRENT) or {}
        if reset.get("display_diagnostic") != "research_source" or not pointer:
            return None
        _require(pointer["key"] == research_acquisition.PREFIX + pointer["id"])
        record = read(pointer["key"]) or {}
        failure = record.get("pending") or {}
        attempt = (record.get("attempts") or [{}])[-1]
        if attempt.get("generation") != generation - 1 or attempt.get("document_protocol") != 1:
            return None
        permit = read(reset["permit"]) or {}
        outcome = {"status": "gate_reset", "stage": "provider_research"}
        _require(reset.get("generation") == generation - 1 and reset.get("granted") is True
                 and record.get("id") == pointer["id"] and not record.get("completed") and not record.get("collecting")
                 and failure.get("generation") == generation - 1 and failure.get("reason") == reset.get("reason")
                 and failure.get("candidate_hash") == attempt.get("candidate_hash") == digest(prior["document"])
                 and attempt.get("sources") == prior["document"]["sources"]
                 and permit.get("phase") == "completed" and permit.get("outcome") == outcome
                 and permit.get("outcome_hash") == digest(outcome)
                 and permit.get("action", {}).get("action") == "provider_research"
                 and permit["authority_failure"]["evidence"]["pending"]["reason"] == reset["reason"])
    return prior


def catalogue(prior, generation):
    document = prior["document"]
    return {"generation": generation, "hash": digest(document), "sources": document["sources"],
            "research_operations": document["research_operations"],
            "claims": (document.get("acquisition_resolution") or {}).get("claims", [])}


def presentation(fields):
    """Keep complete internal records and let the author select immutable entries by handle."""
    context = fields.context
    contracts = (context.get("workspace_authoring") or {}).get("contracts", {})
    if KEY not in contracts or context.get("workspace_metadata_correction") or context.get("citation_correction"):
        return {}
    base = context.get(BASE)
    _require(base and digest(base) == contracts[KEY] and contracts.get(research_report.FLOW) == research_report.CURRENT)
    sources = fields.schema["properties"]["sources"]
    ops = fields.defs["ResearchChecklist"]["properties"]["operations"]
    handles = [f"s{i}" for i in range(1, len(base["sources"]) + 1)]
    old_ops = [op["id"] for op in base["research_operations"]["operations"]]
    for node, keys in ((sources, handles), (ops, old_ops)):
        if keys and len(keys) == len(set(keys)):
            node["items"] = {"anyOf": [node["items"], {"type": "string", "enum": keys}]}
    fields.guide["research_revision"] = (
        "The sealed previous report is already in this candidate. Edit affected sections in place. "
        "Use controller_research_base. Return sources and research_operations.operations in full final order, "
        "using s1, s2, ... for unchanged one-based previous source rows and the operation ID for unchanged "
        "operations. Write objects only for changes and additions. Keep independent supported facts and "
        "all still-required routes. Omission removes a row. Retained operations and claims can only reference "
        "explicitly retained sources. The controller renumbers their structured citations. New operations use "
        "one-based positions and new claim dispositions use zero-based indexes in the final source list. "
        "Use retain at an offered qN only after checking the original decision and reason still apply. "
        "Correct affected and related claims explicitly. Keep prior unverified observations and scheduled "
        "checks visible unless new evidence resolves them. Leave the appendix at the end for controller renewal.")
    fields.then(fields.schema, lambda row: restore(base, row))
    return {r["claim_id"]: r for r in base["claims"] if r["disposition"] != "blocked"}


def split_sources(fields):
    """A single document can assert several separately recoverable facts."""
    from .response_fields import object_schema

    sources = fields.schema["properties"]["sources"]
    detail = object_schema({"claim": {"type": "string", "minLength": 1},
                            "validation": {"type": "string"}})
    grouped = object_schema({"claims": {"type": "array", "minItems": 2, "items": detail},
                             "url": {"type": "string"}, "version": {"type": "string"}})
    sources["items"] = {"anyOf": [sources["items"], grouped]}
    fields.guide["independent_sources"] = (
        "For independent facts in one version of one document use claims with separate validation per fact. "
        "Each fact becomes one source in order. Number checklist citations from 1 after expansion. "
        "Separate task identifiers, returned usage, settlement and account observations when their support differs.")

    def expand(rows):
        result = []
        for row in rows:
            if "claims" not in row:
                result.append(row)
                continue
            for entry in row["claims"]:
                if not entry["claim"].strip():
                    raise ValueError("Empty research claim")
                result.append({"url": row["url"], "version": row["version"], **entry})
        return result
    fields.then(fields.schema, lambda row: {**row, "sources": expand(row["sources"])})


def reserve(engine, rid, generation, upstream, base, scope, context, contracts):
    """A new revision preserves the old scope, including the prior report's exact seal."""
    def get(name):
        return engine.store.get(rid, name)
    prior = predecessor(get, generation, upstream, base)
    if not prior or research_operations.checked_scope(prior) != scope:
        return None
    from .candidate_workspace import CandidateRef
    parent = CandidateRef.model_validate(prior["candidate"])
    candidates = engine.authoring.candidates
    _require(parent.run == rid and candidates.record(parent)["spec"] == prior["spec"]
             and prior["document"]["document_refs"] == [
                 candidates.document(parent, research_report.PATH).model_dump()])
    source = catalogue(prior, generation)
    context[BASE] = source
    contracts[KEY] = digest(source)
    return prior["candidate"]


def managed(agent):
    from .providers import ProviderRouter
    return isinstance(agent, ProviderRouter)


def bind_parent(get, guards, ref, data, candidates):
    pending = get(PENDING) or {}
    spec = data["spec"]
    request = pending.get("request", {})
    source = request.get(BASE) or {}
    _require(spec["stage"] == spec["operation"] == "provider_research"
             and spec["purpose"] in {"research", "research_recovery"}
             and spec["contracts"].get(research_report.FLOW) == research_report.CURRENT
             and pending.get("spec") == spec and pending.get("parent") == data["parent"]
             and data.get("parent") and source and spec["contracts"].get(KEY) == digest(source)
             and source["generation"] == candidates.store.run(ref.run)["data"].get("replans", 0))
    previous = predecessor(get, source["generation"], pending["upstream_sources"], pending["base"], guards=guards)
    _require(previous and catalogue(previous, source["generation"]) == source
             and previous["candidate"] == data["parent"] and previous["candidate"]["run"] == ref.run
             and previous["candidate"]["id"] != ref.id and previous["spec"]["generation"] < spec["generation"]
             and previous["baseline_hash"] == pending["baseline_hash"]
             and previous["integration"] == pending["integration"] and data["baseline_commit"] == pending["base"]
             and research_operations.checked_scope(previous) == research_operations.checked_scope(pending))
    slot = candidates._key(previous["candidate"]["id"])
    old = get(slot) or {}
    initial = candidates.artifacts.json(data["input_seal"])
    _require(old.get("ref") == data["parent"] and old.get("spec") == previous["spec"]
             and old.get("skill_policy_ref") == data["skill_policy_ref"]
             and initial.get("origin") == "baseline" and initial.get("candidate") == ref.id
             and initial.get("predecessor") == data["parent"]["seal"])
    guards.update({slot: old, PENDING: pending})


def restore(base, response):
    """Expand references only after checking the final ordered list of sources."""
    old = {f"s{i}": row for i, row in enumerate(base["sources"], 1)}
    selected = response["sources"]
    references = [key for key in selected if isinstance(key, str)]
    if len(set(references)) != len(references) or not set(references) <= old.keys():
        raise ValueError("Invalid or duplicate retained source")
    positions = {int(key[1:]): i for i, key in enumerate(selected, 1) if isinstance(key, str)}

    def remap(index):
        if index not in positions:
            raise ValueError("A retained operation or claim depends on a changed or removed source")
        return positions[index]

    response["sources"] = [deepcopy(old[key]) if isinstance(key, str) else key for key in selected]
    checklist = response["research_operations"]
    previous = {op["id"]: op for op in base["research_operations"]["operations"]}
    operations = []
    for value in checklist["operations"]:
        if isinstance(value, str):
            value = deepcopy(previous[value])
            for dimension in research_operations.DIMENSIONS:
                for citation in value[dimension]["citations"]:
                    citation["source"] = remap(citation["source"])
        operations.append(value)
    checklist["operations"] = operations
    prior_claims = {row["claim_id"]: row for row in base["claims"]}
    for row in response.get("acquisition_resolution", {}).get("claims", []):
        if row.pop("_retain", False):
            prior = deepcopy(prior_claims[row["claim_id"]])
            prior["source_indexes"] = [remap(i + 1) - 1 for i in prior["source_indexes"]]
            row.update(prior)
    return response
