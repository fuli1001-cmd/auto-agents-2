"""Evidence and in-stage correction for incidental source dates in research drafts."""
from .errors import AA2Error
from .faults import StateConflict
from .util import digest

VERSION = "research-citation-v1"
CORRECTION = ("Correct the cited attributions throughout the complete report and matching source metadata. "
              "Preserve the complete research scope and substantive conclusions for fresh independent review.")
SOURCE_RULE = (
    "Distinguish the API/model version, article update date and controller capture date. A site generation "
    "or index date does not date the article. When no article date is visible say so; identify the readable "
    "primary document and model. Attribute each capability to the specific primary document that supports it."
)
REVIEW_RULE = SOURCE_RULE + (
    " For an incidental incorrect attribution whose correction leaves every "
    "capability and requirement supported, reject the draft with a source_dispute on stage:research, "
    "method_source=candidate, exact method_quote from the report or source metadata, location and exactly "
    "one citation-date observation in observation_refs. Put an exact supporting excerpt from that captured "
    "body in source_quote and explain why the conclusion survives. For an explicitly required revision, "
    "missing body or version-dependent capability, report an ordinary substantive finding on the affected "
    "requirement or capability and identify the missing evidence. Cite the citation-version reference of the "
    "available snapshot, or retrieved_sources if no corresponding snapshot exists. An explicitly required "
    "revision remains binding even when an older document appears similar. Preserve all accompanying substantive findings."
)

APPENDIX_REVIEW_RULE = (
    "The controller records article update dates from archived page metadata in the source appendix. An absent "
    "or incidental update date is a citation note. The provider API/model version, an explicitly required dated "
    "revision, missing primary text and version-dependent capability claims still require independent evidence. "
    "For a substantive gap cite the affected criterion and the relevant citation-version observation, or "
    "retrieved_sources if the corresponding snapshot is missing. Use an advisory finding for any date attribution "
    "that leaves the applicable version and capabilities supported."
)


def document_refs(retrieved):
    refs = {}
    for row in retrieved:
        capture = row.get("retrieval") or {}
        ref = capture.get("artifact") or {}
        if ref.get("hash") and ref.get("bytes") and capture.get("hash") == ref["hash"]:
            name = "citation-date:" + digest([row["url"], ref["hash"]])
            doc = refs.setdefault(name, {"url": row["url"], "text": ref, "captured_at": capture.get("captured_at"),
                                         "claimed_versions": []})
            if row.get("version") and row["version"] not in doc["claimed_versions"]:
                doc["claimed_versions"].append(row["version"])
    return refs


def date_reference(finding):
    refs = [ref for ref in finding.observation_refs if ref.startswith("citation-date:")]
    return refs[0] if len(refs) == 1 else None


def version_snapshot(basis, ref):
    doc = basis.get("citation_documents", {}).get(ref.replace("citation-version:", "citation-date:", 1))
    if doc and basis.get("observations", {}).get(ref) == digest(doc):
        return doc


def validate_citations(assessment, basis, artifacts, fail):
    documents = basis.get("citation_documents", {})
    for finding in assessment.findings:
        versions = [ref for ref in finding.observation_refs if ref.startswith("citation-version:")]
        if versions:
            if (finding.kind not in {"evidence_gap", "source_dispute", "defect", "advisory"}
                    or any(ref.startswith("citation-date:") for ref in finding.observation_refs)
                    or not finding.rationale.strip() or any(not version_snapshot(basis, ref) for ref in versions)):
                fail("invalid_research_version_impact")
            continue
        if not any(ref.startswith("citation-date:") for ref in finding.observation_refs):
            if (finding.kind == "source_dispute" and finding.method_source == "candidate" and any(
                    finding.method_quote in doc["claimed_versions"] for doc in documents.values())):
                fail("research_version_dispute_requires_impact")
            continue
        doc = documents.get(date_reference(finding))
        if (not doc or finding.kind != "source_dispute" or finding.method_source != "candidate"
                or finding.criterion_id != "stage:research" or finding.owner != "provider_research"
                or not finding.source_quote.strip() or not finding.rationale.strip()
                or any(finding.method_quote in other["claimed_versions"] for other in documents.values())
                and finding.method_quote not in doc["claimed_versions"]):
            fail("invalid_research_date_citation")
        try:
            text = artifacts.read(doc["text"])
        except (OSError, ValueError) as exc:
            raise StateConflict("引用的官方正文已缺失或发生变化。") from exc
        if finding.source_quote not in text:
            fail("invalid_research_date_citation")


def local_only(proof, pending):
    if (not pending or pending.get("integrated") or pending.get("citation_predecessor")
            or pending.get("scope_reassessment") or pending.get("phase") != "sealed"
            or proof["review"].get("approved") is not False
            or not (proof.get("operation") == "research-review" or
                    (proof.get("operation") or "").startswith("research-review/candidate/"))
            or pending.get("spec", {}).get("contracts", {}).get("citation_policy") != VERSION
            or pending.get("spec", {}).get("purpose") != "research" or pending.get("followup")
            or proof.get("owned_candidate") != pending.get("document") or proof["basis"].get("scope") != "research"
            or not proof["basis"].get("citation_documents")):
        return False
    findings = [f for f in proof["review"]["authority"]["findings"] if f["kind"] != "advisory"]
    return bool(findings) and all(f["kind"] == "source_dispute" and f["method_source"] == "candidate"
        and f["criterion_id"] == "stage:research" and f["owner"] == "provider_research"
        and not any(ref.startswith("citation-version:") for ref in f["observation_refs"])
        and any(ref in proof["basis"]["citation_documents"] for ref in f["observation_refs"]) for f in findings)


def predecessor(get, pending):
    key = pending["citation_predecessor"]
    old = get(key) or {}
    review = old.get("review")
    proof = get("authority/reviews/" + digest(review)) or {}
    if (not proof or key != "candidate/research-history/" + digest([old.get("draft"), review])
            or proof.get("review") != review or not local_only(proof, old.get("draft"))
            or old["draft"]["spec"]["generation"] + 1 != pending["spec"]["generation"]
            or any(old["draft"][k] != pending[k] for k in ("base", "baseline_hash", "integration", "authority_sources"))):
        raise StateConflict("研究引用更正失去了原稿或独立审查记录。")
    draft = old["draft"]
    request = dict(pending["request"])
    correction = request.pop("citation_correction", {})
    from .research_report import active
    if active(pending):
        if request.pop("retrieved_sources", None) != draft["retrieved"]:
            raise StateConflict("引用修订失去了上一稿已采集的资料。")
        if "retrieved_sources" in draft["request"]:
            request["retrieved_sources"] = draft["request"]["retrieved_sources"]
    report = correction.get("previous_report")
    if (request != draft["request"] or pending["spec"] != {**draft["spec"], "generation": draft["spec"]["generation"] + 1}
            or not isinstance(report, str) or digest(report.encode()) != draft["document"]["document_refs"][0]["object"]["hash"]
            or correction != {"previous_report": report, "previous_sources": draft["document"]["sources"],
                              "review": review, "verified_sources": proof["basis"]["citation_documents"],
                              "instruction": CORRECTION}):
        raise StateConflict("研究引用更正与原审查指定的资料不一致。")
    return old


def review_context(get, context):
    policy_fields = {"research_citation_policy", "previous_citation_findings", "citation_changed"}
    result = {k: v for k, v in context.items() if k not in policy_fields}
    draft = get("candidate/provider_research") or {}
    if (draft.get("spec", {}).get("contracts", {}).get("citation_policy") != VERSION
            or draft.get("document") != context.get("research") or draft.get("retrieved") != context.get("retrieved_sources")):
        return result
    result["research_citation_policy"] = VERSION
    if draft.get("citation_predecessor"):
        prior = predecessor(get, draft)
        previous = prior["draft"]["document"]
        current = draft["document"]
        result["previous_citation_findings"] = [
            {"index": f["finding_index"], "attribution": f["method_quote"], "excerpt": f["source_quote"]}
            for f in prior["review"]["authority"]["findings"] if f["kind"] != "advisory"]
        result["citation_changed"] = (
            current["document_refs"][0]["object"] != previous["document_refs"][0]["object"]
            or current["sources"] != previous["sources"] or
            set(document_refs(prior["draft"]["retrieved"])) != set(document_refs(draft["retrieved"])))
    return result


class CitationCorrection(AA2Error):
    def __init__(self, review):
        super().__init__("研究报告中的引用日期需要更正。")
        self.review = review


def reserve(engine, run, pending, review):
    """Archive the exact negative review and reserve a normal full successor writer atomically."""
    store = engine.store
    key = "candidate/provider_research"
    proof = engine.authority.receipt(run, review)
    if not local_only(proof, pending) or engine.authority.identity(run) != pending["authority_sources"]:
        raise StateConflict("研究引用更正的原报告或审查依据已变化。")
    previous = "candidate/research-history/" + digest([pending, review])
    seq_key = "author-sequence/provider_research"
    generation = pending["spec"]["generation"]
    request = {**pending["request"], "citation_correction": {
        "previous_report": engine.authority.document_text(pending["document"]["document_refs"][0]),
        "previous_sources": pending["document"]["sources"], "review": review,
        "verified_sources": proof["basis"]["citation_documents"],
        "instruction": CORRECTION}}
    from .research_report import active
    if active(pending):
        request["retrieved_sources"] = pending["retrieved"]
    spec = {**pending["spec"], "generation": generation + 1}
    next_draft = {k: pending[k] for k in ("output_protocol", "base", "baseline_hash", "integration",
                                          "authority_sources", "upstream_sources")}
    next_draft.update(spec=spec, request=request, parent=None, followup=0, citation_predecessor=previous)
    guards = {key: pending, seq_key: generation, previous: None, "authority/reviews/" + digest(review): proof}

    def guard(db, _):
        from .review_authority import source_identity
        def get(k):
            return store._submitted_answers(db, run) if k == "authority/submitted-answers" else store.checkpoint_get_db(db, run, k)
        if (get("control/cancel") or get("replanning/pending") or get("delivery/journal")
                or source_identity(get) != pending["authority_sources"]
                or db.execute("SELECT status FROM runs WHERE id=?", (run,)).fetchone()[0] != "RUNNING"
                or any(store.checkpoint_get_db(db, run, k) != val for k, val in guards.items())):
            raise StateConflict("研究引用更正已有新的进度。")
        return {}
    store.checkpoints(run, {key: next_draft, seq_key: generation + 1, previous: {"draft": pending, "review": review}},
                      publication=guard, event=("research.correcting_citation", {}))
