"""Controller-owned capture appendix and the evidence supplied to research revisions."""
from datetime import datetime, timezone
from html import escape
from urllib.parse import urldefrag, urlsplit

from . import research_gate, research_operations
from .faults import StateConflict
from .util import digest

PATH = "docs/aa2/provider_research.md"
LEGACY = "research-report-v1"
VERSION = "research-report-v2"
FLOW = "research_workflow"
CURRENT = "research-workflow-v1"
START = "<!-- aa2:research-captures:start -->"
END = "<!-- aa2:research-captures:end -->"
SCOPE = (
    "Use the accepted requirements to enumerate each external operation the product actually needs. "
    "For each operation record supported input forms and formats, documented limits and configuration precedence, "
    "incompatible options, rejection conditions, and output or billing constraints that affect the project. "
    "Use a table or grouped rows per service and operation. Cite the specific captured document and section "
    "for each applicable rule. Say when a dimension does not apply, documents conflict, or a value needs testing. "
    "Keep the documented fact separate from live evidence. The controller generates the capture times in the "
    "report appendix and records them with the verified sources. Keep article update dates and API/model versions "
    "separate from capture times. Do not manually transcribe capture times or edit the generated appendix."
)
REVISION = (
    "Use the complete previous report as the starting draft and use the retained sources to resolve the current "
    "review findings. Change the affected rows and their citations. Keep previously supported facts unless the "
    "current evidence requires a correction. Check related fields for the same operation and deliver a complete report."
)
OPERATION_CHECKS = {
    "input": "For every external operation used by the product, check the supported input formats and representations.",
    "limits": "Check documented size, count and other operational limits, including which settings override defaults.",
    "rejections": "Check incompatible options, eligibility and rejection conditions that affect implementation.",
    "results": "Check output, billing or retention constraints that affect the accepted requirements.",
}


def version(pending):
    return pending.get("spec", {}).get("contracts", {}).get("research_report")


def active(pending):
    return version(pending) in {LEGACY, VERSION}


def needs_appendix(pending):
    return active(pending) and "retrieved" in pending and "capture_appendix" not in pending


def author_rules(contracts):
    from .research_dates import SOURCE_RULE

    rules = [
        SCOPE, SOURCE_RULE,
        "The controller records the article date or its absence, capture time and hash. Leave these to "
        "the appendix. Use sources[].version for the applicable API/model version and any required revision. "
        "Use one independently verifiable claim per source row. Split compound claims with different support "
        "or necessity into separate rows, even at the same URL. A claim about task status does not establish "
        "billing or usage fields. Distinguish optional comparison sources from required routes. "
        "Check the exact version and endpoint for each field and exercise the same constraint across "
        "related endpoints, including combinations, modes, defaults and explicit exceptions.",
    ]
    if research_operations.SCOPE in contracts:
        rules.extend([research_operations.AUTHOR_RULE, research_gate.AUTHOR_RULE,
                      "Start each operation section with a Markdown heading beginning with its exact ID. "
                      "Keep shared policy and cross-operation rules separate. Preserve unrelated sections verbatim."])
    return "\n".join(rules)


def _body_without_appendix(text):
    if START not in text and END not in text:
        return text.rstrip()
    if text.count(START) != 1 or text.count(END) != 1 or not text.rstrip().endswith(END):
        raise StateConflict("研究报告的自动采集记录标记不完整。")
    before, _ = text.split(START)
    return before.rstrip()


def render(engine, rid, document, retrieved, *, article_dates=False, versions=False):
    from .research_article_dates import article_date
    from .research_documents import validate_capture

    sources = document["sources"]
    if len(sources) != len(retrieved):
        raise StateConflict("研究报告与已采集资料数量不一致。")
    original = engine.authority.document_text(document["document_refs"][0])
    if not sources and START not in original and END not in original:
        return original
    body = _body_without_appendix(original)
    lines = [START, "## 官方资料采集记录", ""]
    if article_dates:
        version_column = " 声明的 API 或型号版本 |" if versions else ""
        lines += ["文章更新时间取自网页标注。采集时间取自 AA2 的原始采集记录，统一使用 UTC。", "",
                  f"| 来源序号 | 官方资料 |{version_column} 文章更新时间 | 采集时间（UTC） | 正文 SHA-256 |",
                  "|" + " --- |" * (6 if versions else 5)]
    else:
        lines += ["以下时间由 AA2 从原始采集记录写入，统一使用 UTC。", "",
                  "| 来源序号 | 官方资料 | 采集时间（UTC） | 正文 SHA-256 |", "| --- | --- | --- | --- |"]
    checked = {}
    for index, (source, row) in enumerate(zip(sources, retrieved), start=1):
        capture = row.get("retrieval") or {}
        requested_url = urldefrag(source["url"])[0]
        if (any(row.get(key) != val for key, val in source.items()) or not capture.get("manifest")
                or capture.get("source") != requested_url):
            raise StateConflict("研究来源无法对应到已保存的完整正文。")
        stamp = capture["manifest"]["hash"]
        if stamp not in checked:
            validate_capture(engine.store, rid, requested_url,
                             {k: v for k, v in capture.items() if k != "acquisition_receipt"})
            checked[stamp] = article_date(engine.artifacts, capture) if article_dates else None
        url = urlsplit(source["url"])
        # Keep query parameters and fragments out of the report's generated ledger.
        label = escape((url.hostname or "") + url.path).replace("|", "&#124;").replace("`", "&#96;")
        time = datetime.fromtimestamp(capture["captured_at"], timezone.utc).isoformat(timespec="seconds")
        fields = [str(index), label]
        if article_dates:
            if versions:
                version = " ".join(source.get("version", "").split()) or "未声明"
                fields.append(escape(version).replace("|", "&#124;").replace("`", "&#96;"))
            fields.append(checked[stamp] or "未见明确日期")
        lines.append("| " + " | ".join([*fields, time, f"`{capture['artifact']['hash']}`"]) + " |")
    if sources:
        body = body + "\n\n" + "\n".join([*lines, "", END])
    return body + "\n"


def seal(engine, rid, pending):
    from .candidate_workspace import CandidateRef

    key = "candidate/provider_research"
    ref = CandidateRef.model_validate(pending["candidate"])
    document = pending["document"]
    report_version = version(pending)
    text = render(engine, rid, document, pending["retrieved"], article_dates=report_version == VERSION,
                  versions=pending["spec"]["contracts"].get(FLOW) == CURRENT)
    candidates = engine.authoring.candidates
    receipt = None
    if text != engine.authority.document_text(document["document_refs"][0]):
        ref, receipt = candidates.derive_text(ref, generator="research-source-capture-appendix",
                                              version=report_version, path=PATH, text=text)
    updated = {**pending, "candidate": ref.model_dump(), "document": {
        **document, "document_refs": [candidates.document(ref, PATH).model_dump()]},
        "capture_appendix": {"version": report_version, "retrieved": digest(pending["retrieved"]), "receipt": receipt,
                             "input_document": document}}

    def guard(db, _):
        get = engine.store.checkpoint_get_db
        if get(db, rid, key) != pending or get(db, rid, "control/cancel"):
            raise StateConflict("生成采集记录时，研究报告或续跑状态已经变化。")
        return {}

    engine.store.checkpoints(rid, {key: updated}, publication=guard)
    return updated


def collection_document(artifacts, pending):
    """A completed capture still belongs to the author seal that requested it."""
    document = pending["document"]
    appendix = pending.get("capture_appendix")
    if appendix is None:
        return document
    original = appendix.get("input_document") or {}
    report_version = version(pending)
    if (not active(pending) or appendix.get("version") != report_version
            or appendix.get("retrieved") != digest(pending["retrieved"])
            or {k: v for k, v in original.items() if k != "document_refs"} !=
               {k: v for k, v in document.items() if k != "document_refs"}):
        raise StateConflict("研究报告的采集记录与原始请求不一致。")
    if original != document:
        receipt = artifacts.json(appendix["receipt"]) if appendix.get("receipt") else {}
        if (receipt.get("generator") != "research-source-capture-appendix" or receipt.get("generator_version") != report_version
                or receipt.get("candidate") != pending["candidate"]["id"] or receipt.get("outputs") != [PATH]
                or receipt.get("input_seal") != original["document_refs"][0]["seal"]
                or receipt.get("output_seal") != pending["candidate"]["seal"]):
            raise StateConflict("已生成的采集记录无法对应原始报告。")
    return original


def revision_inputs(get, generation, upstream, *, guard=None):
    """Select the exact rejected report from the last authorized research return."""
    history_key = f"recovery/gate-history/{generation - 1}"
    history = get(history_key) or {}
    reset = history.get("pending") or {}
    prior = (history.get("checkpoints") or {}).get("candidate/provider_research") or {}
    permit_key = reset.get("permit")
    if (not permit_key or reset.get("generation") != generation - 1 or reset.get("stage") != "provider_research"
            or reset.get("granted") is not True or prior.get("upstream_sources") != upstream
            or not prior.get("document") or "retrieved" not in prior or prior.get("integrated")):
        return None
    permit = get(permit_key) or {}
    failure = (permit.get("authority_failure") or {}).get("evidence", {})
    preflight = reset.get("display_diagnostic") == research_operations.DIAGNOSTIC
    raw = failure.get("review")
    if raw is None and reset.get("repair_review"):
        raw = (get("authority/reviews/" + reset["repair_review"]) or {}).get("review")
    if not raw and not preflight:
        return None
    outcome = {"status": "gate_reset", "stage": "provider_research"}
    if (permit.get("phase") != "completed" or permit.get("outcome") != outcome
            or permit.get("outcome_hash") != digest(outcome)
            or permit.get("action", {}).get("action") != "provider_research"
            or failure.get("pending", {}).get("reason") != reset.get("reason")):
        raise StateConflict("研究返修缺少与上一稿相符的修订许可。")
    if guard is not None:
        guard.update({history_key: history, permit_key: permit})
    if preflight:
        problems = research_operations.preflight(prior)
        if raw or not problems or failure["pending"].get("display_diagnostic") != research_operations.DIAGNOSTIC:
            raise StateConflict("研究返修缺少与上一稿相符的提交前核对结果。")
        feedback = [{"severity": "major", "location": "research_operations", "description": problem,
                        "evidence": "Controller preflight of the saved checklist",
                        "resolution": "Correct the checklist and the affected report entries."} for problem in problems]
        return prior, feedback, []
    review_key = "authority/reviews/" + digest(raw)
    proof = get(review_key) or {}
    basis = proof.get("basis") or {}
    if (raw.get("approved") is not False or proof.get("review") != raw or basis.get("scope") != "research"
            or proof.get("owned_candidate") != prior["document"]
            or basis.get("observations", {}).get("retrieved_sources") != digest(prior["retrieved"])):
        raise StateConflict("研究返修缺少相符的上一稿、审查结论或已采集资料。")
    if guard is not None:
        guard[review_key] = proof
    if basis.get(research_gate.KEY):
        blocking = [raw["findings"][p["finding_index"]] for p in raw["authority"]["findings"] if p["kind"] != "advisory"]
        return prior, blocking, research_gate.review_notes(raw)
    return prior, raw["findings"], []


def context_for_repair(get, generation, upstream, *, guard=None):
    binding = revision_inputs(get, generation, upstream, guard=guard)
    if binding is None:
        return {}
    previous, feedback, notes = binding
    ref, = previous["document"]["document_refs"]
    operations = previous["document"].get("research_operations")
    followup = previous["document"].get("research_followup")
    return {"research_revision": {"report": ref, "feedback": feedback, "instruction": REVISION,
                                  **({"notes": notes} if notes else {}),
                                  **({"unverified": followup} if followup and
                                     previous["spec"]["contracts"].get(FLOW) == CURRENT else {}),
                                  **({"checklist": operations} if operations is not None else {})},
            "retrieved_sources": previous["retrieved"]}
