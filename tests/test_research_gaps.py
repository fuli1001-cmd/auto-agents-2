"""A missing observation cannot silently approve a replacement or discard a sealed report."""
import asyncio
import base64
from types import SimpleNamespace

import httpx
import pytest
import test_ordinary_dispatch as transport
from test_research_document_ledger import status_error
from test_response_fields import decode

from auto_agents_2.collection_worker import execute
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import StateConflict, known_exception
from auto_agents_2.models import ReviewResult
from auto_agents_2.research import ResearchService
from auto_agents_2.research_acquisition import (
    CONTEXT,
    AcquisitionResolution,
    ResearchAcquisitionRecovery,
    ResearchRecoveryDocument,
    ResearchRecoveryMetadata,
)
from auto_agents_2.research_gaps import GapAnswers, materialize
from auto_agents_2.response_fields import ResponseFields
from auto_agents_2.review_authority import InvalidAuthorityReview, make_basis, validate_review
from auto_agents_2.workspace import WorkspaceManager, git


@pytest.mark.parametrize(("disposition", "missing", "expected"), [
    ("not_required", [], "ready"), ("supported", [], "ready"),
    ("not_required", ["Account evidence"], "blocked"), ("supported", ["Runtime evidence"], "blocked"),
    ("blocked", ["Required protocol"], "blocked"),
])
def test_derived_recovery_status_agrees_with_consumer(disposition, missing, expected):
    episode = {"id": "episode", "claims": [{"id": "original"}]}
    fields = ResponseFields(AcquisitionResolution, {CONTEXT: {"episode_id": episode["id"], "claims": episode["claims"]}})
    row = dict(disposition=disposition, source_indexes=[0] if disposition == "supported" else [],
               requirement_ids=["R1"], reason="Reviewed the original route.")
    resolution = decode(fields, {"claims": {"q1": row}, "missing_information": missing})
    assert resolution["status"] == expected
    document = ResearchRecoveryDocument(summary="Report", document="Original goal preserved.",
        sources=[dict(url="https://example.invalid/spec", claim="Route")], acquisition_resolution=resolution)
    store = SimpleNamespace(get=lambda run, key, default: {"requirements": [{"id": "R1"}]})
    recovery = ResearchAcquisitionRecovery(SimpleNamespace(store=store))
    recovery.active = lambda _: episode
    recovery.validate("run", document)
    document.acquisition_resolution.status = "ready" if expected == "blocked" else "blocked"
    with pytest.raises(InvalidStructuredResponse):
        recovery.validate("run", document)
    document.acquisition_resolution.status = "blocked"
    document.acquisition_resolution.claims.clear()
    with pytest.raises(InvalidStructuredResponse, match="exactly once"):
        recovery.validate("run", document)


def test_structure_error_without_provider_evidence_does_not_recommend_credentials():
    error = known_exception(InvalidStructuredResponse("untrusted report text"), "provider_research")
    assert "模型回复" in error.requirement.reason
    assert "认证" not in error.requirement.prompt() and "untrusted" not in error.requirement.prompt()


def test_omitted_slot_and_wrong_due_stage_cannot_clear_a_gap():
    from authority_review_fixtures import authority_review

    original = ResearchRecoveryMetadata(summary="Sealed proposal", acquisition_resolution={
        "episode_id": "episode", "claims": [], "status": "blocked",
        "missing_information": ["Limit undocumented", "Runtime test"]}).model_dump()
    schedule = {key: dict(key=key, requirement_id="R1", acceptance_index=0, source_ref="input",
        behavior="Preserve", quote="Preserve", owner=due, due=due, evidence="document")
        for key, due in (("s1", "provider_research"), ("s2", "verify"))}
    context = {"workspace_metadata_correction": {"research_gaps": {"g1": "Limit undocumented",
                "g2": "Runtime test"}, "schedule": schedule}}
    fields = ResponseFields(GapAnswers, context)
    entry = {"disposition": "documented_unknown", "reason": "Reported unknown", "schedule_rows": ["s1"]}
    first = decode(fields, {"decisions": {"m1": entry}})
    assert first["decisions"] == [{**entry, "slot": "g1"}]
    decisions = {"g1": first["decisions"][0]}
    with pytest.raises(StateConflict):
        materialize(original, decisions, schedule)
    for keys in ([], ["s1"], ["s2", "s2"], ["unknown"]):
        decisions["g2"] = dict(slot="g2", disposition="later_verification", reason="Runtime", schedule_rows=keys)
        with pytest.raises(StateConflict):
            materialize(original, decisions, schedule)
    decisions["g2"]["schedule_rows"] = ["s2"]
    corrected = materialize(original, decisions, schedule).model_dump()
    assert original["acquisition_resolution"]["status"] == "blocked"
    assert [row["information"] for row in corrected["research_followup"]] == original[
        "acquisition_resolution"]["missing_information"]
    assert corrected["research_followup"][1]["evidence_rows"] == [schedule["s2"]]
    ctx = {"research": corrected, CONTEXT: {"episode_id": "episode", "claims": []}}
    basis = make_basis("research", ctx, original="Preserve", specification={}, source_identity={})
    ctx["controller_review_basis"] = basis
    review = authority_review(ctx).model_dump()
    assert isinstance(ReviewResult.model_validate(review), ReviewResult)
    assert validate_review(review, basis)
    review["authority"]["coverage"] = [r for r in review["authority"]["coverage"]
                                       if r["criterion_id"] != "stage:research-gap:2"]
    with pytest.raises(InvalidAuthorityReview, match="incomplete_or_duplicate_coverage"):
        validate_review(review, basis)


def scenario(project, monkeypatch, mode, *, external=False, revision=False):
    project.mkdir()
    (project / "README.md").write_text("Offline baseline")
    ConfigStore(project).initialize()
    WorkspaceManager(project).initialize()
    git(project, "add", "README.md")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
    engine = WorkflowEngine(project)
    script = transport._WORKFLOW_RESPONSE.replace("not research_lineage or html_recheck", "acquisition_format").replace(
        'case == "research-lineage-format-acquisition"', 'case == "research-lineage-gaps"').replace(
        'if html_recheck and not acquisition:', 'if not acquisition:').replace(
        'https://docs.example.test/replacement', 'https://docs.example.test/cached').replace(
        '"status": "ready", "missing_information": []', '"status": "blocked", "missing_information": ["Runtime evidence"]'
    ).replace('if case.startswith("research-lineage-format"):', '''
        assert "stage:research-gap:1" in {c["id"] for c in basis["criteria"]}
        assert context["research"]["research_followup"][0]["information"] == "Runtime evidence"
        if case.startswith("research-lineage-format"):''').replace('    if case == "metadata-multifield" and "summary"', '''
    if correction_fields.get("research_gaps"):
        assert correction_fields["research_gaps"] == {"g1": "Runtime evidence"}
        assert correction_fields["schedule"]["s1"]["due"] == "verify"
        assert context["controller_answer_positions"]["research_gaps"] == {"m1":"g1"}
        result = {"decisions": {"m1": dict(disposition=MODE, schedule_rows=["s1"],
                                          reason="The sealed requirement schedules this check.")}}
    elif case == "metadata-multifield" and "summary"'''.replace("MODE", repr(mode)))
    if external:
        script = script.replace('sys.argv[2] = json.dumps(result)', '''
if context.get("workspace_authoring", {}).get("stage") == "clarify":
    result["acceptance_schedule"].append({**result["acceptance_schedule"][0],
        "key": "protocol", "owner": "provider_research", "due": "provider_research", "evidence": "external"})
if scope := context.get("research_operation_scope"):
    if context["workspace_authoring"]["contracts"].get("research_workflow"):
        assert "Before writing the report" in context["research_instructions"]
    citation = dict(source=len(result["sources"]), section="Fixture")
    detail = dict(status="documented", detail="Fixture rule", citations=[citation])
    result["research_operations"] = dict(non_operation_clauses=[], operations=[
        dict(id="read", name="Read protocol", clause_ids=list(scope), input=detail,
             limits=detail, rejections=detail, results=detail)])
if supplement := context.get("research_review_completion"):
    assert len(supplement["pending_criterion_ids"]) == 1
    assert supplement["research_document_evidence"]
    assert "research_document_evidence" in context["controller_answer_positions"]
    auth = result["authority"]
    auth["coverage"] = [c for c in auth["coverage"] if c["criterion_id"] in supplement["pending_criterion_ids"]]
    auth["coverage"][0]["reason"] += " [observation:" + next(iter(supplement["research_document_evidence"].values())) + "]"
sys.argv[2] = json.dumps(result)''')
    if revision:
        script = script.replace('doc.write_text(revised_method if correction else bad_method)', '''
    if "controller_research_base" in context:
        assert doc.exists() and "## read" in doc.read_text()
        assert "research_revision" in context["controller_answer_positions"]
    doc.write_text("## read Protocol\\n" + ("Fixed" if context.get("research_revision") else "Draft"))
''').replace('        assert "stage:research-gap:1"', '        if not context.get("research_revision"): assert "stage:research-gap:1"'
    ).replace('        assert context["research"]["research_followup"]',
              '        if not context.get("research_revision"): assert context["research"]["research_followup"]'
    ).replace('sys.argv[2] = json.dumps(result)', '''
if context.get("review_kind") == "research" and not context.get("research_revision"):
    result = authority_review(context, approved=False).model_dump(mode="json")
    result["authority"]["findings"][0]["observation_refs"] = ["operation:read:input"]
elif context.get("research_revision") and "workspace_authoring" in context:
    assert context["research_revision"]["feedback"] and context["controller_research_base"]["claims"]
    assert context["research_revision"]["unverified"][0]["information"] == "Runtime evidence"
    assert context["research_revision"]["checklist"]["same_content"]
    result["sources"] = ["s1"]
    result["research_operations"]["operations"] = ["read"]
    result["acquisition_resolution"] = dict(claims={"q1":"retain","q2":"retain"}, missing_information=[])
sys.argv[2] = json.dumps(result)''')
    monkeypatch.setattr(transport, "_WORKFLOW_RESPONSE", script)
    transport.fixture_runtime(engine, "codex", "codex", monkeypatch, response="{}", case="research-lineage-gaps")
    captures = []

    async def offline_capture(service, url):
        captures.append(url)
        if url.endswith("/spec"):
            raise status_error(url, 404)
        return execute(service.artifacts.store.root, {"action": "research", "source": url, "final_url": url,
            "mime": "text/html", "raw": base64.b64encode(transport._RESEARCH_RESPONSE).decode()})

    async def preflight(*args, **kwargs):
        return {"version": 1, "ok": True, "checks": {}, "fixture": True}

    async def no_storage_change(*args, **kwargs):
        pass

    async def forbid(*args, **kwargs):
        pytest.fail("Unexpected network call or question")

    monkeypatch.setattr(ResearchService, "capture", offline_capture)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbid)
    monkeypatch.setattr(engine.toolchain, "check", preflight)
    monkeypatch.setattr(engine, "_storage_boundary", no_storage_change)
    engine.question_handler = forbid
    return engine, captures


async def test_404_then_review_rejection_preserves_parent_checks_and_source_bindings(tmp_path, monkeypatch):
    engine, calls = scenario(tmp_path / "project", monkeypatch, "later_verification", external=True, revision=True)
    result = await engine.start(requirements_text="Preserve the committed README.", stop_after="provider_research")
    run, store = result["id"], engine.store
    assert result["data"]["pause_reason"] == "requested_stage_boundary"
    pending = store.get(run, "candidate/provider_research")
    prior = store.get(run, "recovery/gate-history/1")["checkpoints"]["candidate/provider_research"]
    assert pending["parent"] == prior["candidate"] and prior["parent"]
    assert pending["document"]["sources"] == prior["document"]["sources"]
    assert "声明的 API 或型号版本" in engine.authority.document_text(pending["document"]["document_refs"][0])
    assert pending["document"]["research_operations"] == prior["document"]["research_operations"]
    assert pending["document"]["acquisition_resolution"]["claims"] == prior["document"]["acquisition_resolution"]["claims"]
    assert pending["retrieved"][0]["retrieval"]["acquisition_receipt"]["reused"]
    assert sorted(calls) == ["https://docs.example.test/cached", "https://docs.example.test/spec"]
    text = engine.authority.document_text(pending["document"]["document_refs"][0])
    assert "Fixed" in text and text.count("官方资料采集记录") == 1
    assert engine.authority.accepted(run, "provider_research", store.get(run, "provider_research"))
    assert not any(e["kind"] == "repair.diagnosis" for e in store.events(run))


@pytest.mark.parametrize("legacy", [False, True])
async def test_replacement_document_evidence_on_first_review_and_frozen_supplement(tmp_path, monkeypatch, legacy):
    from auto_agents_2.candidate_workspace import CandidateSpec
    from auto_agents_2.research_review_completion import ReviewCompletionStopped

    engine, calls = scenario(tmp_path / "project", monkeypatch, "later_verification", external=True)
    store = engine.store
    reserve = CandidateSpec.for_run
    if legacy:
        monkeypatch.setattr("auto_agents_2.research_edits.managed", lambda _: False)
        def old_reservation(*args, **kwargs):
            kwargs.get("contracts", {}).pop("research_acquisition_evidence", None)
            return reserve(*args, **kwargs)
        monkeypatch.setattr(CandidateSpec, "for_run", old_reservation)
    request = dict(requirements_text="Preserve the committed README.", stop_after="provider_research")
    if legacy:
        with monkeypatch.context() as old:
            old.setattr("auto_agents_2.research_review_completion._enable_document_evidence",
                        lambda source, key, state, child: state)
            with pytest.raises(ReviewCompletionStopped, match="没有可选"):
                await engine.start(**request)
        run = store.current()["id"]
        with store.connect() as db:
            key, = store.checkpoint_keys_db(db, run, prefix="research-review-completion/")
        initial = store.get(run, key)
        assert len(initial["criterion_corrections"]) == 1
        request = dict(run_id=run, stop_after="provider_research")
    result = await engine.start(**request)
    rid = result["id"]
    assert len(calls) == 2
    assert result["data"]["pause_reason"] == "requested_stage_boundary"
    accepted = store.get(rid, "provider_research")
    assert engine.authority.accepted(rid, "provider_research", accepted)
    starts = [r["data"]["operation"] for r in store.events(rid) if r["kind"] == "agent.started"]
    assert sum(s.startswith("provider_research/workspace/") for s in starts) == 2
    assert sum("/coverage-completion/" in s for s in starts) == int(legacy)
    if legacy:
        final = store.get(rid, key)
        assert initial["basis"] == final["basis"] and len(final["document_evidence"]) == 1
        assert all(final["items"][k] == v for k, v in initial["items"].items())


@pytest.mark.parametrize("case", ["resume", "blocked", "tamper"])
async def test_managed_sealed_research_gap_correction(tmp_path, monkeypatch, case):
    engine, calls = scenario(tmp_path / "project", monkeypatch,
                             "required_now" if case == "blocked" else "later_verification")
    store = engine.store
    save = store.checkpoints

    def interrupt(run, values, **kwargs):
        result = save(run, values, **kwargs)
        if any(k.startswith("research-gap-review/") and v.get("result") for k, v in values.items()):
            raise asyncio.CancelledError("gap decisions recorded")
        return result

    monkeypatch.setattr(store, "checkpoints", interrupt)
    with pytest.raises(asyncio.CancelledError, match="gap decisions recorded"):
        await engine.start(requirements_text="Preserve the committed README.", stop_after="provider_research")
    rid = store.current()["id"]
    pending = store.get(rid, "candidate/provider_research")
    assert pending["document"]["acquisition_resolution"]["status"] == "blocked"
    assert not store.get(rid, "provider_research")
    assert len(calls) == 2
    monkeypatch.setattr(store, "checkpoints", save)
    if case == "tamper":
        pending["document"]["acquisition_resolution"]["missing_information"][0] = "Different evidence"
        store.checkpoint(rid, "candidate/provider_research", pending)
    result = await engine.start(run_id=rid, stop_after="provider_research")
    starts = [r["data"]["operation"] for r in store.events(rid) if r["kind"] == "agent.started"]
    assert sum(s.startswith("research-gap-review/") for s in starts) == 1
    assert sum(s.startswith("provider_research/workspace/") for s in starts) == 2
    assert sorted(calls) == ["https://docs.example.test/cached", "https://docs.example.test/spec"]
    current = store.get(rid, "candidate/provider_research")
    accepted = store.get(rid, "provider_research")
    if case == "resume":
        from auto_agents_2.research_report import collection_document

        original = collection_document(engine.artifacts, current)
        assert original["document_refs"] == pending["document"]["document_refs"]
        assert {**current["candidate"], "seal": original["document_refs"][0]["seal"]} == pending["candidate"]
        assert "文章更新时间" in engine.authority.document_text(accepted["document_refs"][0])
        assert result["data"]["pause_reason"] == "requested_stage_boundary"
        assert accepted["acquisition_resolution"]["status"] == "ready"
        assert accepted["research_followup"][0]["information"] == "Runtime evidence"
        assert engine.authority.accepted(rid, "provider_research", accepted)
    else:
        assert current["candidate"] == pending["candidate"]
        assert accepted is None and "research-review" not in starts
        assert result["status"] == "PAUSED"
        fault = store.get(rid, "recovery/current-fault")
        assert fault["reason_code"] == ("research_acquisition_blocked" if case == "blocked" else "state_conflict")
        if case == "blocked":
            assert "g1" in result["data"]["pause_reason"]
