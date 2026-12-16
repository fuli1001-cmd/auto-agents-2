"""Accepted supplier documentation and static UI evidence have separate owners."""
import asyncio
from copy import deepcopy
from io import StringIO

import pytest
from authority_review_fixtures import authority_review
from browser_fixtures import prototype_rows
from prototype_review_fixtures import prototype_verdict
from rich.console import Console
from test_candidate_prototype import setup
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import product as product
from test_ordinary_provider_ticket import source as source
from test_research_evidence import CID, scenario

from auto_agents_2 import ordinary_managed_launch as launch
from auto_agents_2 import prototype_research, research_gate, research_operations, review_completion
from auto_agents_2 import prototype_review_slots as slots
from auto_agents_2.display import ProgressDisplay
from auto_agents_2.engine import Replan
from auto_agents_2.faults import HumanIntervention, StateConflict
from auto_agents_2.interaction import choice_spec, question_for_display
from auto_agents_2.models import DocumentMetadata, IntakeResult
from auto_agents_2.prototype_review import (
    InvalidPrototypeReview,
    PrototypeFinding,
    PrototypeReview,
    context_basis_current,
    validate_review,
)
from auto_agents_2.prototype_review_completion import seed
from auto_agents_2.review_authority import make_basis
from auto_agents_2.util import digest


def accepted_case(tmp_path, monkeypatch, version=research_gate.VERSION):
    case = setup(tmp_path, monkeypatch)
    engine, run, _, spec, _, _ = case
    accept_research(engine, run, spec, version)
    return case


def accept_research(engine, run, spec, version):
    context, allocation = scenario(version)
    spec = {**spec.model_dump(), **allocation}
    clause = spec["acceptance_schedule"][0]
    original = clause["quote"]
    engine.store.checkpoints(run, {"clarify": spec, "capture": {"artifact": engine.artifacts.put(original)}})
    assert engine.artifacts.put("protocol text", "research_extracted") == context["retrieved_sources"][0]["retrieval"]["artifact"]
    context["research"]["research_operations"] = context[research_operations.REVIEW]
    context[research_operations.REVIEW] = {"scope": research_operations.research_scope(spec, spec["acceptance_schedule"]),
                                           **context[research_operations.REVIEW]}
    basis = context["controller_review_basis"] = make_basis("research", context, original=original,
        specification=spec, source_identity=engine.authority.identity(run))
    result = authority_review(context)
    if version == research_gate.LEGACY_VERSION:
        row = next(r for r in result.authority["coverage"] if r["criterion_id"] == CID)
        row["reason"] += " [observation:" + research_gate.document_witnesses(basis)[CID] + "]"
    engine.authority.record(run, result, context, "research-review")
    published = {**context["research"], "verified_sources": context["retrieved_sources"]}
    engine.store.checkpoints(run, {"provider_research": published,
        **engine.authority.acceptance(run, "provider_research", published, result)})
    return spec


def request(case):
    engine, run, work, *_ = case
    return engine._prototype_review_context(run, work, {"review_kind": "prototype",
        "prototype_requirement_source": {"accepted_research": {"fabricated": True}}})


def approved(context):
    positions = slots.contract(context)
    answers = {pos: {"status": "satisfied", "rationale": "Observed the visible control",
                     "evidence_refs": ["candidate"], "findings": []} for pos in positions["answers"]}
    visual = {v.dimension: {**v.model_dump(exclude={"dimension", "criterion_ids"}), "criterion_slots": []}
              for v in prototype_verdict(context).visual_assessment}
    reply = slots.verdict({"open_concern": "", "answers": answers, "summary": "Reviewed interactions",
                           "visual_assessment": visual}, context)
    return PrototypeReview.model_validate(slots.canonical_response(reply, positions, context["prototype_review_basis"]))


def test_complete_prototype_count_is_not_a_passing_verdict(tmp_path, monkeypatch):
    engine, run, *_ = setup(tmp_path, monkeypatch)
    items = {str(i): {"coverage": {"status": status}} for i, status in enumerate(
        ["satisfied"] * 9 + ["later_stage"] * 53 + ["unverified"] * 2 + ["violated"] * 4)}
    review_completion.save(engine.store, run, "fixture", None, {"items": items, "no_progress": 0,
        "result": {"approved": False}}, stage="prototype", total=len(items))
    event = next(e for e in engine.store.events(run) if e["kind"] == "review.completion")
    output = StringIO()
    display = ProgressDisplay(Console(file=output, width=200), False)
    display.event(event)
    display.close()
    assert "68/68" in output.getvalue() and "审查未通过，仍有 6 项" in output.getvalue()


@pytest.mark.parametrize("version", [research_gate.LEGACY_VERSION, research_gate.VERSION])
def test_research_uses_its_own_witness_through_review_completion_and_approval(tmp_path, monkeypatch, version):
    case = accepted_case(tmp_path, monkeypatch, version)
    engine, run, work, *_ = case
    context = request(case)
    origin, basis = context["prototype_requirement_source"], context["prototype_review_basis"]
    assert context_basis_current(basis, context)
    assert engine.approvals.review_inputs(run, work, [], []) == (basis, origin)
    positions = slots.contract(context)
    assert list(positions["accepted_research"]) == [CID]
    assert CID not in positions["criteria"].values() and CID not in positions["deferred"]
    assert list(positions["deferred"].values()) == ["verify"]
    result = approved(context)
    assert validate_review(result, basis, origin).approved
    row = next(r for r in result.coverage if r.criterion_id == CID)
    assert row.evidence_refs[0] == "provider_research:" + engine.store.get(run, prototype_research.ACCEPTED)["review_hash"]
    incomplete = result.model_dump()
    incomplete["coverage"] = [r for r in incomplete["coverage"] if r["criterion_id"] != "stage:prototype"]
    items, _, _ = seed(context, [incomplete])
    assert items[CID]["coverage"] == row.model_dump() and "stage:prototype" not in items
    supplement = slots.contract({**context, "prototype_review_completion": {
        "pending_criterion_ids": ["stage:prototype"], "prior_findings": {}}})
    assert "accepted_research" not in supplement and len(supplement["answers"]) == 1
    row.evidence_refs = ["candidate"]
    with pytest.raises(InvalidPrototypeReview, match="changed_accepted_research"):
        validate_review(result, basis, origin)


@pytest.mark.parametrize("damage", ["receipt", "document", "body", "basis", "candidate"])
def test_damaged_research_cannot_advance_the_prototype(tmp_path, monkeypatch, damage):
    case = accepted_case(tmp_path, monkeypatch)
    engine, run, *_ = case
    store = engine.store
    accepted = store.get(run, prototype_research.ACCEPTED)
    if damage == "receipt":
        store.checkpoint(run, prototype_research.ACCEPTED, {**accepted, "review_key": "wrong"})
    elif damage == "document":
        store.checkpoint(run, "provider_research", {"document": "substitute"})
    elif damage == "body":
        sha = digest("protocol text")
        (engine.artifacts.root / sha[:2] / sha).write_text("wrong content")
    else:
        proof = store.get(run, accepted["review_key"])
        proof["basis" if damage == "basis" else "owned_candidate"]["changed"] = True
        store.checkpoint(run, accepted["review_key"], proof)
    with pytest.raises(StateConflict, match="研究报告"):
        request(case)


@pytest.mark.parametrize("change", ["missing", "capture", "clause", "prototype_due", "execution"])
def test_no_credit_for_unbound_research_or_a_live_obligation(tmp_path, monkeypatch, change):
    case = accepted_case(tmp_path, monkeypatch)
    engine, run, *_ = case
    if change == "missing":
        engine.store.invalidate(run, [prototype_research.ACCEPTED])
    elif change == "capture":
        engine.store.checkpoint(run, "capture", {"artifact": engine.artifacts.put("Changed input")})
    else:
        spec = engine.store.get(run, "clarify")
        row = spec["acceptance_schedule"][0]
        field, value = {"clause": ("behavior", "New obligation"), "prototype_due": ("due", "prototype"),
                        "execution": ("evidence", "execution")}[change]
        row[field] = value
        engine.store.checkpoint(run, "clarify", spec)
    context = request(case)
    assert CID in slots.contract(context)["criteria"].values()
    with pytest.raises(InvalidPrototypeReview, match="static_observation"):
        validate_review(approved(context), context["prototype_review_basis"], context["prototype_requirement_source"])


async def prepare(case):
    engine, run, work, spec, *_ = case
    return await engine._prepare_prototype(run, work, spec, engine.store.get(run, "clarify"), {},
                                           "Fixture UI", frozen_design_candidates=[])


async def old_refusal(case, monkeypatch, *, other):
    engine, run, _, _, author, _ = case
    invoke = author.invoke

    async def reject(stage, context, *args, **kwargs):
        result = await invoke(stage, context, *args, **kwargs)
        if stage != "review":
            return result
        gap = PrototypeFinding(criterion_id=CID, kind="evidence_gap", owner="controller",
            requested_capability="unavailable", severity="major", location="research",
            evidence="Only static observations", description="Missing research receipt",
            observation="没有提供公开协议的采集证据。", evidence_refs=["candidate", "requirements"],
            source_quote="Identify supported protocols", resolution="Bind research evidence")
        findings = [gap]
        if other == "prototype":
            findings.extend(prototype_verdict(context, approved=False, summary="Phone cover overflows").findings)
        if other == "controller":
            findings.append(gap.model_copy(update={"criterion_id": "user:original", "observation": "Another gap"}))
        return prototype_verdict(context, approved=False, findings=findings)

    with monkeypatch.context() as patch:
        patch.setattr(engine.approvals, "review_source", lambda rid, source, schedule: source)
        patch.setattr(author, "invoke", reject)
        with pytest.raises(HumanIntervention) as error:
            await prepare(case)
    assert error.value.reason_code == "prototype_evidence_capability_unavailable"
    choices = choice_spec(["重新核对", "暂停"], ["retry", "pause"], yes_no=True)
    message, interaction = question_for_display(error.value.requirement.prompt(), choices)
    assert "原型审查" in message and "公开协议" in message and interaction is choices
    return engine.store.get(run, "prototype/pending")


@pytest.mark.parametrize("other", ["prototype", "controller", "drift"])
async def test_old_mixed_refusal_keeps_other_findings_and_the_exact_review(tmp_path, monkeypatch, other):
    case = accepted_case(tmp_path, monkeypatch, research_gate.LEGACY_VERSION)
    engine, run, _, _, author, seen = case
    old = await old_refusal(case, monkeypatch, other=other)
    before = deepcopy(author.calls)
    if other == "prototype":
        with pytest.raises(Replan, match="Phone cover overflows") as replan:
            await prepare(case)
        assert replan.value.stage == "prototype" and "owner=controller" not in replan.value.reason
        assert replan.value.repair_review == digest(old["review"])
    elif other == "controller":
        with pytest.raises(HumanIntervention, match="Another gap"):
            await prepare(case)
    else:
        key = "authority/prototype-reviews/" + digest(old["review"])
        record = engine.store.get(run, key)
        record["basis"]["observations_hash"] = "unrelated"
        engine.store.checkpoint(run, key, record)
        with pytest.raises(StateConflict):
            await prepare(case)
    assert engine.store.get(run, "prototype/pending") == old
    assert author.calls == before and len(seen["browser"]) == 1 and not seen["human"]
    if other == "prototype":
        engine._controller_replan(run, replan.value)
        await engine._resume_replan(run)
        history = engine.store.get(run, "recovery/gate-history/0")
        assert history["checkpoints"]["prototype/pending"] == old
        assert engine.store.run(run)["data"]["replans"] == 1
        assert engine.store.get(run, "provider_research")
        assert "Phone cover overflows" in engine.store.get(run, "replan_feedback")["reason"]
        controller_topic = digest(["gates", "controller", "prototype", CID])
        assert not engine.store.get(run, "repair/attempts/" + controller_topic)
        ui_topic = digest(["gates", "prototype", "prototype", "stage:prototype"])
        assert engine.store.get(run, "repair/attempts/" + ui_topic)["observations"][0]["review"] == digest(old["review"])
        original = author.invoke

        async def revise(stage, context, schema, work, *args, **kwargs):
            metadata = DocumentMetadata if stage == "prototype" else schema
            result = await original(stage, context, metadata, work, *args, **kwargs)
            if stage == "review":
                assert CID in slots.contract(context)["accepted_research"]
                return approved(context)
            assert stage == "prototype"
            (work / "design/prototypes/index.html").write_text('<h1 style="max-width:100%">Fixture</h1>')
            return schema.model_validate({**result.model_dump(), "repair_account": {
                "basis_hash": context["workspace_authoring"]["repair_basis"], "trigger": "Small viewport",
                "cause_and_evidence": "Fixed width", "affected_scope": "Cover", "change": "Constrain width",
                "original_case": "Phone", "related_case": "Tablet", "counterexample": "Desktop",
                "expected_observation": "Cover fits"}})

        monkeypatch.setattr(author, "invoke", revise)
        await prepare(case)
        assert engine.store.get(run, "prototype/pending")["parent"] == old["candidate"]
        assert engine.store.get(run, "recovery/gate-history/0") == history
        assert len(seen["browser"]) == 2 and len(seen["human"]) == 1


async def test_only_upstream_gap_needs_a_new_read_only_review_then_human_consent(tmp_path, monkeypatch):
    case = accepted_case(tmp_path, monkeypatch)
    engine, run, _, _, author, seen = case
    old = await old_refusal(case, monkeypatch, other=None)
    calls = []

    async def review(stage, context, schema, work, rid, operation, fresh=False, *, access):
        assert stage == "review" and access.mode == "read_only" and access.input_seal == old["candidate"]["seal"]
        assert context["feedback"]["previous_rejection"] == old["review"]
        assert operation.startswith("prototype-review/reassess/")
        calls.append(operation)
        if len(calls) == 1:
            raise asyncio.CancelledError()
        return approved(context)

    monkeypatch.setattr(author, "invoke", review)
    with pytest.raises(asyncio.CancelledError):
        await prepare(case)
    assert not seen["human"] and not engine.store.get(run, "prototype_approval")
    await prepare(case)
    assert len(calls) == 2 and calls[0] == calls[1]
    new = engine.store.get(run, "prototype/pending")
    assert new["integrated"] and new["review"]["approved"] and new["report"] == old["report"]
    assert engine.store.get(run, "authority/prototype-reviews/" + digest(old["review"]))["review"] == old["review"]
    assert len(seen["browser"]) == len(seen["human"]) == 1


async def test_publication_rechecks_research_after_human_consent(tmp_path, monkeypatch):
    case = accepted_case(tmp_path, monkeypatch)
    engine, run, _, _, author, seen = case
    invoke = author.invoke
    publish = engine.store.publish_candidate_stage

    async def respond(stage, context, *args, **kwargs):
        result = await invoke(stage, context, *args, **kwargs)
        return approved(context) if stage == "review" else result

    def drift(*args, **kwargs):
        assert len(seen["human"]) == 1
        engine.store.invalidate(run, [prototype_research.ACCEPTED])
        return publish(*args, **kwargs)

    monkeypatch.setattr(author, "invoke", respond)
    monkeypatch.setattr(engine.store, "publish_candidate_stage", drift)
    with pytest.raises(StateConflict, match="研究报告"):
        await prepare(case)
    assert not engine.store.get(run, "prototype_approval") and not engine.store.get(run, "prototype")
    assert engine.store.get(run, "prototype/pending")["review"]["approved"]


async def test_managed_prototype_supplement_keeps_verified_research_and_human_gate(product, monkeypatch):
    engine, candidate, alias, kind, _ = product
    run, store = candidate.run, engine.store
    work = engine.workspaces.allocate(run, "integration", candidate.base)
    store.checkpoint(run, "baseline", candidate.base)
    spec = IntakeResult(summary="UI", document="Show the fixture", frontend=True)
    accepted = accept_research(engine, run, spec, research_gate.VERSION)
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="prototype-slots-missing")
    calls = []

    async def ensure(*_):
        pass

    async def inspect(directory, output, actions):
        calls.append("browser")
        return prototype_rows(directory, actions, engine.artifacts)

    async def answer(question):
        calls.append(question["key"])
        assert store.get(run, "prototype/pending")["review"]["approved"]
        assert not store.get(run, "prototype_approval")
        return "1"

    monkeypatch.setattr(engine, "_ensure_browser", ensure)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", inspect)
    engine.question_handler = answer
    with launch.controller_lock(store.root):
        await engine._prepare_prototype(run, work, spec, accepted, {}, "Show the fixture.",
                                        frozen_design_candidates=[])
    with store.connect() as db:
        key, = store.checkpoint_keys_db(db, run, prefix="prototype-review-completion/")
    state = store.get(run, key)
    assert state["round"] == 2 and state["items"][CID]["coverage"]["status"] == "satisfied"
    assert calls == ["browser", "prototype-approval"]
    receipt = engine.approvals.current(run, work, store.get(run, "prototype")["browser_actions"],
                                       engine.browser_check_version())
    assert receipt["review"] == engine.artifacts.json(state["result"])
