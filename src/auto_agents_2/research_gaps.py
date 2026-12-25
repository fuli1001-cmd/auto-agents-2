"""Classify unresolved observations on an existing, sealed research replacement."""
from pathlib import Path
from typing import Literal

from pydantic import Field

from . import completion_dispatch, research_report, review_completion
from . import research_acquisition as acquisition
from .acceptance_clauses import ORDER
from .authoring import author_context
from .candidate_workspace import CandidateSpec, WorkspaceAccess
from .faults import HumanIntervention, HumanRequirement, StateConflict
from .model_selection import progress_binding
from .models import Record
from .util import digest
from .workspace import git, tree_hash

STAGE = "provider_research"
PENDING = "candidate/provider_research"
PREFIX = "research-gap-review/"
INSTRUCTION = (
    "Classify every original missing_information item, including every part of compound items. "
    "Inspect the sealed report, the accepted specification and the acquisition receipts. No network requests, "
    "file changes, account checks or new sources. Use required_now for any unsupported fact needed to decide "
    "the route, safety, cost feasibility or an obligation due now, or if the scope is unclear. "
    "Use documented_unknown only when the research obligation permits recording an unknown and the report "
    "explicitly does so. Use later_verification for evidence due at later gates. Select all relevant sN rows "
    "from schedule for nonblocking items. Include the research row for documented_unknown and later rows for "
    "any later evidence. If any part blocks, the whole item blocks. Explain what is unverified, why and how "
    "to check it. Preserve original claims and explicit concerns. Independent review remains mandatory."
)
INDEX_INSTRUCTION = (
    "Classify every original concern about the indexed draft, including all parts of compound questions. "
    "The report and index are unverified proposals. Source collection and independent review are still pending. "
    "Do not use web search, open URLs, run commands or edit files. Select required_now for a missing product "
    "choice, an unsupported fact essential to route selection, cost or safety, or an unclear obligation. "
    "Only use documented_unknown when the research clause explicitly allows recording this uncertainty "
    "and the draft makes it clear. Select its research schedule row. Use later_verification only for evidence "
    "due later, such as actual account access, runtime tests or observed media quality. Select the relevant "
    "later schedule rows. Explain which evidence remains missing and how to verify it. If any part blocks, "
    "mark the entire item required_now. Never turn a missing observation into a pass."
)


class GapChoice(Record):
    slot: str
    disposition: Literal["required_now", "documented_unknown", "later_verification"]
    schedule_rows: list[str]
    reason: str = Field(min_length=1)


class GapAnswers(Record):
    decisions: list[GapChoice]


def _require(condition):
    if not condition:
        raise StateConflict("调研缺口补正与封存报告、原始判断或受管回执不一致，已保留现场。", phase=STAGE)


def _schedule(specification):
    return {f"s{i}": row for i, row in enumerate(specification.get("acceptance_schedule") or [], 1)}


def _valid_target(choice, schedule):
    keys = choice.schedule_rows
    if not choice.reason.strip() or not keys or len(set(keys)) != len(keys) or not set(keys) <= schedule.keys():
        return False
    due = {schedule[k]["due"] for k in keys}
    return (choice.disposition != "required_now" and due <= set(ORDER[ORDER.index(STAGE):])
            and (STAGE in due) == (choice.disposition == "documented_unknown"))


def _followup(gaps, decisions, schedule):
    _require(gaps and set(decisions) == {f"g{i}" for i in range(1, len(gaps) + 1)})
    followup = []
    for i, information in enumerate(gaps, 1):
        choice = GapChoice.model_validate(decisions[f"g{i}"])
        _require(choice.slot == f"g{i}" and _valid_target(choice, schedule))
        rows = [schedule[key] for key in choice.schedule_rows]
        followup.append({"information": information, "disposition": choice.disposition,
                         "reason": choice.reason, "evidence_rows": rows})
    return followup


def materialize(original, decisions, schedule):
    """Only the controller moves exact gap text to existing obligations, never to a verified fact."""
    resolution = original["acquisition_resolution"]
    _require(resolution["status"] == "blocked" and all(c["disposition"] != "blocked" for c in resolution["claims"]))
    followup = _followup(resolution["missing_information"], decisions, schedule)
    schema = acquisition.recovery_schema(scoped="research_operations" in original, classified=True)
    return schema.model_validate({
        **original, "research_followup": followup,
        "acquisition_resolution": {**resolution, "status": "ready", "missing_information": []}})


def indexed_document(original, decisions, schedule):
    followup = _followup(original["questions"], decisions, schedule)
    schema = acquisition.ClassifiedScopedDraft if "research_operations" in original else acquisition.ClassifiedDraftMetadata
    return schema.model_validate({**original, "questions": [], "research_followup": followup})


def _writer(engine, rid, pending, ref, record):
    """Replay the already completed managed writer receipt without authorizing a new attempt."""
    store = engine.store
    spec = CandidateSpec.model_validate(pending["spec"])
    key = "authoring/" + digest([spec.operation, spec.generation])
    op = f"{STAGE}/workspace/{spec.generation}"
    writer = store.get(rid, key) or {}
    data = engine.authoring.candidates.record(ref)
    integration = Path(pending["integration"])
    _require(spec.run == ref.run == rid and spec.stage == spec.operation == STAGE
             and spec.purpose == "research_recovery" and spec.allowed_paths == [research_report.PATH]
             and not pending.get("integrated") and "retrieved" not in pending
             and pending["phase"] == "sealed" and data["status"] == "EXECUTION_AUTHORIZED"
             and data["author_seal"] == ref.seal and data["spec"] == pending["spec"]
             and pending["candidate"] == writer.get("candidate") == ref.model_dump()
             and writer.get("status") == "sealed" and writer.get("context") == author_context(spec, pending["request"])
             and writer.get("request") == digest([pending["spec"], pending["base"], writer["context"], pending["parent"]])
             and data["baseline_commit"] == pending["base"] == git(integration, "rev-parse", "HEAD")
             and pending["baseline_hash"] == tree_hash(integration))
    access = WorkspaceAccess.model_validate(writer["access"])
    invocation = store.get(rid, "invocation/" + op) or {}
    _require(access.mode == "candidate_write" and access.purpose == spec.purpose
             and access.input_seal == data["input_seal"]
             and access.candidate.model_copy(update={"seal": ref.seal}) == ref
             and invocation.get("result") == writer["metadata"])
    from .authoring import registered_author_schema
    prepared, schema = engine._prepare_invocation_context(
        STAGE, writer["context"], registered_author_schema(STAGE, spec.purpose, spec), Path(ref.source), rid, op, access)
    receipt = engine._retained_ordinary_completion(
        STAGE, prepared, schema, Path(ref.source), rid, op, access, digest(access.input_seal), invocation,
        require_retired_cleanup=True)
    _require(receipt and not receipt[-1] and prepared[acquisition.CONTEXT]["episode_id"] == record["id"])
    result = receipt[3]
    expected = result.model_copy(update={"output_protocol": "workspace-files-v1",
        "document_refs": [engine.authoring.candidates.document(ref, research_report.PATH).model_dump()]})
    _require(expected.model_dump() == pending["document"])
    native = invocation["provider_receipt"]
    provider = invocation["execution_provider"]
    _require(native["ordinary_transport"]["logical_attempt"] == writer["attempt"])
    keys = [key, "invocation/" + op, "provider-result/" + op, "infra/" + op + "/" + provider,
            "candidate-cleanup/" + writer["attempt"], "provider-cleanup/" + native["attempt"]]
    guards = {k: digest(store.get(rid, k)) for k in keys}
    if pending["parent"] or data["parent"]:
        from .research_edits import bind_parent
        rows = {}
        bind_parent(lambda k: store.get(rid, k), rows, ref, data, engine.authoring.candidates)
        # The current report and active episode have their own publication guards.
        for name in (PENDING, acquisition.CURRENT, acquisition.PREFIX + record["id"]):
            rows.pop(name, None)
        guards.update({k: digest(v) for k, v in rows.items()})
    return guards


def verify(engine, rid, document, record):
    """Rebuild the correction on resume and again before accepting the independent verdict."""
    store = engine.store
    pending = store.get(rid, PENDING) or {}
    collected = research_report.collection_document(engine.artifacts, pending)
    author_ref = {**pending["candidate"], "seal": collected["document_refs"][0]["seal"]}
    key = PREFIX + digest([record["id"], author_ref])
    state = store.get(rid, key) or {}
    _require(state.get("result") and not state.get("blocked") and state.get("observations")
             and pending.get("gap_review") == digest(state)
             and state["authority"] == pending["authority_sources"] and state["episode"] == record["id"]
             and pending["document"] == document and all(digest(store.get(rid, name)) == sha
                for name, sha in {**state["writer"], **state["observations"]}.items()))
    original = engine.artifacts.json(state["original"])
    _require(digest(original) == state["proposal"] and engine.artifacts.json(state["result"]) == collected
             and materialize(original, state["items"], _schedule(store.get(rid, "clarify"))).model_dump() == collected)


async def classify(engine, rid, recovery, pending, ref, document):
    from .providers import ProviderRouter

    resolution = document.acquisition_resolution
    if (not isinstance(engine.agent, ProviderRouter) or not engine.config.load().automation.enabled
            or not isinstance(document, acquisition.ResearchRecoveryMetadata)
            or any(c.disposition == "blocked" for c in resolution.claims)
            or not resolution.missing_information or document.questions):
        return None
    store = engine.store
    record = recovery.active(rid)
    _require(record and record["id"] == resolution.episode_id and pending["document"] == document.model_dump())
    writer = _writer(engine, rid, pending, ref, record)
    key = PREFIX + digest([record["id"], pending["candidate"]])
    authority = pending["authority_sources"]
    guards = {**writer, PENDING: digest(pending), acquisition.PREFIX + record["id"]: digest(record),
              acquisition.CURRENT: digest(store.get(rid, acquisition.CURRENT)),
              "workspace-candidate/" + ref.id: digest(engine.authoring.candidates.record(ref))}
    access = WorkspaceAccess(mode="read_only", purpose="metadata_correction", candidate=ref, input_seal=ref.seal)
    saved, schedule = await _classify(engine, rid, key, access, authority, guards, pending["document"], writer=writer)
    if saved.get("blocked"):
        recovery.block(rid, "调研阶段仍缺少必要依据。", pending["document"],
                       gap_review={"receipt": key, "items": saved["items"]})
    result = materialize(pending["document"], saved["items"], schedule)
    _require(engine.artifacts.json(saved["result"]) == result.model_dump())
    updated = {**pending, "document": result.model_dump(), "gap_review": digest(saved)}

    def guard(db, _):
        review_completion.require_sources(store, db, rid, authority)
        get = store.checkpoint_get_db
        _require(get(db, rid, key) == saved and not get(db, rid, "control/cancel")
                 and all(digest(get(db, rid, name)) == sha for name, sha in
                         {**guards, **saved["observations"]}.items()))
        return {}

    store.checkpoints(rid, {PENDING: updated}, publication=guard,
                      event=("research.gaps_classified", {"count": len(resolution.missing_information), "receipt": key}))
    return updated, result


async def classify_index(engine, rid, access, pending, original, report, guards):
    from .research_interruption import GAPS

    saved, schedule = await _classify(engine, rid, GAPS, access, pending["authority_sources"], guards,
                                      original, draft=report)
    _require(saved["observations"] and engine.artifacts.json(saved["original"]) == original)
    if saved.get("blocked"):
        raise HumanIntervention(HumanRequirement(kind="external_input",
            reason="调研草稿仍缺少当前阶段必须核实的依据。", action="核对标为 required_now 的原始问题及理由。",
            resume_condition="缺口有了新依据并通过调研核验和独立审查。", evidence_refs=[GAPS],
            evidence={"missing_information": original["questions"], "gap_review": {
                "receipt": GAPS, "items": saved["items"]}}), reason_code="research_acquisition_blocked", phase=STAGE)
    result = indexed_document(original, saved["items"], schedule).model_dump()
    _require(engine.artifacts.json(saved["result"]) == result)
    return result, {GAPS: digest(saved), **saved["observations"]}


async def _classify(engine, rid, key, access, authority, guards, original, *, draft=None, writer=None):
    from . import research_index_recovery

    ref = access.candidate
    spec = engine.store.get(rid, "clarify")
    schedule = _schedule(spec)
    state = engine.store.get(rid, key)
    binding = {"authority": authority, "proposal": digest(original), "parent": digest(guards),
               **progress_binding(engine, rid, STAGE, state)}
    if draft is not None:
        questions = original["questions"]
        _require(draft and schedule and questions and all(q.strip() for q in questions))
        binding.update(draft=digest(draft), schedule=digest(schedule))
        inputs = {"draft": draft, "instruction": INDEX_INSTRUCTION}
        run_round = research_index_recovery.run_round
        assemble = indexed_document
    else:
        resolution = original["acquisition_resolution"]
        questions = resolution["missing_information"]
        binding.update(episode=resolution["episode_id"], writer=writer)
        inputs = {"original_resolution": resolution, "instruction": INSTRUCTION}
        run_round = completion_dispatch.run_round
        assemble = materialize
    gaps = {f"g{i}": text for i, text in enumerate(questions, 1)}
    session = review_completion.Session(engine, rid, key, access, binding, guards, authority, "metadata", len(gaps))
    if state is None:
        state = {**binding, "round": 1, "items": {}, "observations": {}, "no_progress": 0,
                 "original": engine.artifacts.put(original, "research_gap_proposal")}
        session.save(None, state)

    async def step(old):
        missing = {k: v for k, v in gaps.items() if k not in old["items"]}
        request = {"specification": spec, "workspace_metadata_correction": {
            "candidate_seal": ref.seal, "report": research_report.PATH,
            "research_gaps": missing, "schedule": schedule, "retained_decisions": old["items"],
            **inputs, "sources": original["sources"],
            "corrections": old.get("corrections", {})}}
        op = key + "/round/" + str(old["round"])
        request, schema = engine._prepare_invocation_context(STAGE, request, GapAnswers, Path(ref.source), rid, op, access)
        if draft is not None:
            request["controller_research_output"] = {"mode": "read_only_classification", "report_path": research_report.PATH}
        part, evidence = await run_round(completion_dispatch.Round(
            engine, rid, STAGE, op, access, request, schema, key, old, guards, authority))
        items = dict(old["items"])
        errors = {}
        if part is not None:
            for choice in part.decisions:
                _require(choice.slot in missing and choice.slot not in items)
                if choice.disposition == "required_now" or _valid_target(choice, schedule):
                    items[choice.slot] = choice.model_dump()
                else:
                    errors[choice.slot] = ("Recheck the disposition, nonempty reason and distinct schedule rows. "
                                           "Only documented_unknown includes a research row. Never defer a blocker.")
        updated = {**old, **review_completion.advance_progress(old, items), "items": items,
                   "corrections": errors,
                   "round": old["round"] + 1, "observations": {**old["observations"], **evidence}}
        if part is None:
            updated["stopped"] = "调研缺口补正回复未通过核验，已保留封存报告与失败回执。"
        elif any(c["disposition"] == "required_now" for c in items.values()):
            updated["blocked"] = True
            updated["result"] = old["original"]
        elif items.keys() == gaps.keys():
            result = assemble(original, items, schedule)
            updated["result"] = engine.artifacts.put(result.model_dump(), "research_gap_resolution")
        elif review_completion.stalled(updated):
            updated["stopped"] = "调研缺口连续两轮没有补齐，未判断的事项仍待核实。"
        return updated

    return await session.run_to_completion(state, step, lambda saved: (saved, schedule))
