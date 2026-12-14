"""Per-source inventory, independent sections, and cross-generation evidence."""

from copy import deepcopy
from pathlib import Path

import pytest
from authority_review_fixtures import authority_review
from response_fields_fixtures import native_answers
from test_candidate_intake import setup
from test_candidate_workspace import sealed
from test_intake_crosscheck import draft, rejection
from test_ordinary_dispatch import fixture_runtime
from test_ordinary_provider_ticket import make_spec, product, source  # noqa: F401
from test_response_fields import decode

from auto_agents_2 import (
    intake_evidence,
    intake_plan,
    intake_progress,
    ordinary_managed_launch,
    review_completion,
)
from auto_agents_2.acceptance_clauses import VERSION
from auto_agents_2.authority_completion import SectionResult, part_schema
from auto_agents_2.candidate_workspace import WorkspaceAccess, source_identity_scope
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.ordinary_provider_ticket import coverage_source
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    coverage_schema,
    make_basis,
    validate_review,
)
from auto_agents_2.util import digest


def test_review_progress_tracks_siblings_reopened_and_stalled_sweeps(monkeypatch):
    monkeypatch.setattr(intake_plan, "MAX_ROWS", 4)
    previous = progress = None

    def step(target, sweep=False):
        nonlocal previous, progress
        basis = fixture_plan(draft(), previous, text="Show real progress。Refresh lists。", sweep=sweep)
        review = (
            rejection(basis) if target else authority_review({"controller_review_basis": basis}).model_dump()
        )
        if target:
            review["authority"]["findings"][0]["obligations"][0]["target"] = target
        validate_review(review, basis)
        previous = dict(basis=basis, review=review, review_hash=digest(review), owned_candidate=draft())
        progress = intake_progress.measure(previous, progress)
        return progress

    assert step("r1")["new"] == 1
    assert step("r2")["resolved"] == 1 and progress["new"] == 1
    assert step("r1")["reopened"] == 1 and progress["mode"] == "sweep"
    assert step("r1", True)["repeated"] == 1 and progress["failed_sweeps"] == 1
    assert step("r2", True)["mode"] == "pause"
    with pytest.raises(review_completion.ReviewCompletionStopped, match="两轮集中排查"):
        intake_progress.after_handoff(progress)
    assert step(None, True)["mode"] == "complete" and progress["resolved"] == 1


def test_source_bound_statistics_are_durable_and_require_a_real_recheck(tmp_path):
    engine, run, *_ = setup(tmp_path)
    previous = None

    def persist(text):
        nonlocal previous
        base = make_basis(
            "coverage_review",
            {"assessment": draft()},
            original=text,
            specification={},
            source_identity=engine.authority.identity(run),
        )
        basis = intake_evidence.extend_basis(base, draft(), previous, crosscheck=True)
        review = rejection(basis)
        key = digest(review)
        previous = dict(basis=basis, review=review, review_hash=key, owned_candidate=draft())
        engine.store.checkpoint(run, "authority/reviews/" + key, previous)
        return review

    initial = persist("Show real progress。Refresh lists。")
    first = intake_progress.record(engine, run, initial)
    assert intake_progress.record(engine, run, initial) == first
    same = persist("Show real progress。Refresh lists。")
    assert intake_progress.record(engine, run, same)["repeated"] == 1
    changed = persist("Show real progress。Refresh lists。Check history。")
    stats = intake_progress.record(engine, run, changed)
    assert stats["previous"] is None and stats["new"] == 1
    assert len([e for e in engine.store.events(run) if e["kind"] == "clarify.coverage_progress"]) == 3
    other = deepcopy(previous)
    other["review"]["authority"]["findings"] = []
    missing = intake_progress.measure(other, first)
    assert missing["unknown"] == 1 and missing["resolved"] == 0


def test_archived_methods_need_matching_permit_receipt_row_and_diagnosis(tmp_path, monkeypatch):
    from auto_agents_2 import intake_repair
    from auto_agents_2 import repair_history as history

    engine, rid, *_ = setup(tmp_path)
    store = engine.store
    basis = fixture_plan(draft(), text="Show real progress。Refresh lists。")
    review = rejection(basis)
    review_hash = digest(review)
    proof = dict(review=review, basis=basis, review_hash=review_hash, owned_candidate=draft())
    candidate = {"id": "older", "run": rid, "seal": draft()["document_refs"][0]["seal"]}
    owner = digest(candidate)
    current_id = digest([review_hash, 0])
    comparison = {
        "current": {"topic": [{"id": current_id, "review": review_hash, "clause": "input:goals"}]},
        "previous": {},
    }
    context = {
        **comparison,
        "comparison_hash": digest(comparison),
        "failure": {"evidence": {"review": review}},
    }
    diagnosis = "repair/diagnosis/" + digest([history.INTAKE_METHOD_PROTOCOL, owner, comparison])
    request = "recovery/invocation-inputs/" + digest(["recovery_diagnosis", diagnosis])
    call = "invocation/" + diagnosis
    review_key = "authority/reviews/" + review_hash
    record = dict(
        version=history.INTAKE_METHOD_PROTOCOL,
        permit=owner,
        candidate=candidate,
        request=digest(context),
        authority_sources=basis["source_identity"],
        intake_review=review_hash,
        guards={review_key: digest(proof)},
    )
    method = history.MethodAssessment(
        comparison_hash=digest(comparison),
        action="clarify",
        prerequisite="in_scope",
        comparisons=[
            history.MethodComparison(
                current_id=current_id,
                previous_id="old",
                relationship="shared_cause",
                cause="Missing check",
                location="form",
                previous_method="Check display",
                next_method="Check events",
                original_case="valid",
                sibling_case="expired",
                counterexample="stale",
                expected="rejected",
                strategy="change_verification",
                previous_strategy="change_source",
                previous_target="form",
                target="criterion/input:goals",
                current_fact="current",
                previous_fact="prior",
                change_supported=True,
            )
        ],
    ).model_dump()

    def trial(key):
        return "repair/trial/" + digest(
            [history.METHOD_PROTOCOL, "acceptance_schedule", "clarify", "change_verification", ("R", key)]
        )

    receipt = dict(
        candidate_seal=candidate["seal"],
        artifact=engine.artifacts.put(method, "method"),
        result=method,
        logical_input=request,
    )
    store.checkpoints(
        rid,
        {
            review_key: proof,
            diagnosis: record,
            call: receipt,
            request: {"context": context},
            trial("mock"): owner,
            trial("real"): owner,
        },
    )
    monkeypatch.setattr(history, "_intake_review_rows", lambda *_: {current_id: ("topic", {("R", "mock")})})
    guards = {}

    def lookup():
        return intake_repair._legacy_trials(store, rid, basis["intake_evidence"], guards, engine=engine)

    recovered = lookup()
    assert {diagnosis, call, request} <= guards.keys()
    assert recovered["r1"][0]["method"] == "Check events"
    assert recovered["r2"][0]["method"] == ""
    store.checkpoint(rid, call, {**receipt, "candidate_seal": {"hash": "changed"}})
    with pytest.raises(StateConflict):
        lookup()
    store.checkpoint(rid, call, None)
    assert lookup()["r1"][0]["method"] == ""


def fixture_plan(
    doc,
    prior=None,
    *,
    text="重复点击、刷新或重试请求不得重复提交。\nShow real progress。Refresh lists。",
    sweep=False,
):
    base = make_basis(
        "coverage_review", {"assessment": doc}, original=text, specification={}, source_identity={}
    )
    basis = intake_evidence.extend_basis(base, doc, prior, crosscheck=True)
    progress = {"review": prior["review_hash"], "mode": "sweep"} if prior and sweep else {}
    return intake_plan.extend(
        basis,
        doc,
        prior,
        dict(baseline_hash="test", base="base", request={"repair_assessment": {"progress": progress}}),
    )


def test_all_source_cases_bound_and_required():
    basis = fixture_plan(draft())
    ctx = {"controller_review_basis": basis}
    model = coverage_schema(ReviewResult, basis, revision=False)
    fields = frozen_fields(model, ctx, 5)
    raw = authority_review(ctx).model_dump()
    wire = native_answers(raw, fields.guide, fields.schema)
    valid = decode(fields, deepcopy(wire))
    validate_review(valid, basis)
    slot = next(slot for slot, row in wire["authority"]["coverage"].items() if "checks" in row)
    cases = wire["authority"]["coverage"][slot]["checks"]
    assert list(cases) == ["u1_1", "u1_2", "u1_3"]
    del cases["u1_2"]
    incomplete = decode(fields, wire)
    assert not incomplete["approved"]
    with pytest.raises(InvalidAuthorityReview, match="incomplete_source_inventory"):
        validate_review(incomplete, basis)
    row = next(r for r in valid["authority"]["coverage"] if r.get("checks"))
    row["checks"][0]["targets"] = ["a1"]
    with pytest.raises(InvalidAuthorityReview, match="unallocated_required_behavior"):
        validate_review(valid, basis)

    missing = draft()
    del missing["acceptance_schedule"]
    with pytest.raises(StateConflict, match="验收项与完整排期"):
        fixture_plan(missing)


def test_source_objection_stays_bound_in_final_review_and_next_author_input(tmp_path):
    from auto_agents_2.authority_completion import _items, _joined
    from auto_agents_2.context_plan import ContextPlanner

    basis = fixture_plan(draft())
    raw = authority_review({"controller_review_basis": basis}, approved=False).model_dump()
    authority = raw["authority"]
    (proof,) = authority["findings"]
    next(r for r in authority["coverage"] if r["criterion_id"] == proof["criterion_id"])["status"] = (
        "satisfied"
    )
    source_row = next(r for r in authority["coverage"] if r["checks"])
    source_row["status"] = "unverified"
    source_row["checks"][0]["targets"] = ["a1"]
    proof.update(
        criterion_id=source_row["criterion_id"],
        kind="source_dispute",
        method_source="candidate",
        method_quote="Measure simulated bars",
        source_quote="",
        obligations=[
            dict(
                target="a1",
                trigger="u1",
                expected="u1",
                gap="Missing retry",
                counterexample="Double submit",
                verification="Observe a single write",
            )
        ],
    )
    validate_review(raw, basis)
    specialist = coverage_schema(SectionResult, basis, revision=False)
    items = _items(
        specialist.model_validate({**raw, "open_concern": ""}),
        basis,
        basis["response_contract"]["criterion_ids"],
    )
    final = authority_review({"controller_review_basis": basis}).model_dump()
    final["approved"] = False
    joined = _joined(specialist.model_validate({**final, "open_concern": ""}), basis, items)
    assert joined["findings"] == raw["findings"] and not joined["approved"]
    validate_review(joined, basis)
    engine, _, work, *_ = setup(tmp_path)
    context = {
        "workspace_authoring": {"contracts": {"intake_plan": intake_plan.PROTOCOL}},
        "review_feedback": joined,
    }
    view = ContextPlanner(engine.artifacts).prepare("clarify", context, work).payload["review_feedback"]
    assert view["authority"]["coverage"] == [source_row]
    assert engine.artifacts.json(view["authority"]["all_assessments"]["artifact"]) == authority["coverage"]
    proof["obligations"][0].update(trigger="u2", expected="u2")
    with pytest.raises(InvalidAuthorityReview, match="unrelated_intake_source"):
        validate_review(raw, basis)


def test_reuse_only_identical_positive_items_and_always_finish_jointly(monkeypatch):
    monkeypatch.setattr(intake_plan, "MAX_ROWS", 4)
    doc = draft()
    doc["requirements"].append(dict(id="S", description="Share", acceptance=["Keep file"]))
    doc["acceptance_schedule"].append(dict(doc["acceptance_schedule"][1], key="share", requirement_id="S"))
    basis = fixture_plan(doc)
    review = authority_review({"controller_review_basis": basis}).model_dump()
    validate_review(review, basis)
    previous = dict(basis=basis, owned_candidate=doc, review=review, review_hash=digest(review))
    updated = deepcopy(doc)
    updated["acceptance_schedule"][0]["behavior"] = "Measure twice"
    revision = fixture_plan(updated, previous)
    plan = revision["intake_plan"]
    kept = intake_plan.reusable(revision, previous)
    rows = revision["intake_evidence"]["targets"]
    assert rows["r4"]["criterion"] in kept
    assert rows["r2"]["criterion"] not in kept
    assert set(plan["reuse"]) == set(kept)
    assert not set(plan["sections"][-1]["ids"]) & kept.keys()
    assert not fixture_plan(updated, previous, text="New direction")["intake_plan"]["reuse"]
    assert not fixture_plan(updated, previous, sweep=True)["intake_plan"]["reuse"]
    assert sorted(i for section in plan["sections"] for i in section["ids"]) == sorted(
        revision["response_contract"]["criterion_ids"]
    )


def test_specialist_concern_requires_explicit_disposition():
    basis = fixture_plan(draft())
    pending = [basis["criteria"][-1]["id"]]
    ctx = {"controller_review_basis": basis, "authority_completion": {"pending_criterion_ids": pending}}
    model = part_schema(coverage_schema(SectionResult, basis, revision=False), False)
    fields = frozen_fields(model, ctx, 5)
    raw = authority_review(ctx).model_dump()
    raw["authority"]["coverage"] = raw["authority"]["coverage"][-1:]
    wire = native_answers({"response": raw}, fields.guide, fields.schema)
    wire["response"]["open_concern"] = "Check a second producer"
    reply = model.model_validate(decode(fields, wire)).response
    disputed = {}
    intake_plan.retain_concerns(reply, {}, disputed, basis["intake_plan"])
    assert next(iter(disputed.values()))["concern"] == "Check a second producer"
    check = reply.authority.coverage[0].checks[0]
    check.kind = "context"
    check.targets = []
    intake_plan.retain_concerns(
        reply, {}, disputed, {"prior_required": {check.case_id: "Do not submit twice"}}
    )
    assert any(issue.get("previous_requirement") == "Do not submit twice" for issue in disputed.values())


def test_large_batch_reading_keeps_exact_catalogue_and_scopes_the_assignment(tmp_path):
    from auto_agents_2.context_plan import ContextPlanner
    from auto_agents_2.review_reading import reading_contract

    engine, _, work, *_ = setup(tmp_path)
    basis = fixture_plan(
        draft(), text="Double click、refresh or retry must never duplicate submissions。\n" * 180
    )
    plan = basis["intake_plan"]
    frozen = digest(basis)
    review = authority_review({"controller_review_basis": basis})
    local = {
        r["criterion_id"]: {"coverage": r, "findings": []}
        for r in review.model_dump()["authority"]["coverage"]
        if r.get("checks")
    }
    for group in (plan["sections"][0], plan["sections"][-1]):
        context = {
            "controller_review_basis": basis,
            "controller_review_reading": reading_contract(basis),
            "authority_completion": {"pending_criterion_ids": group["ids"], "retained_items": local},
        }
        intake_plan.scope_request(context, group, {"items": {}}, plan)
        prepared = ContextPlanner(engine.artifacts).prepare("coverage_review", context, work)
        reading = prepared.payload["controller_review_reading"]
        view = prepared.payload["controller_review_basis"]
        assert reading["section"]["scope"] == group["scope"]
        assert view["response_contract"]["criterion_ids"] == group["ids"]
        assert not view["all_criteria"]["required_read"]
        if group["scope"] == "integration":
            ref = prepared.payload["authority_completion"]
            assert ref["required_read"]
            summary = engine.artifacts.json(ref["artifact"])
            assert len(summary["behavior_index"]) == 180 * 3
            assert engine.artifacts.json(summary["all_assessments"]["artifact"]) == local
        assert engine.artifacts.json(view["all_criteria"]["artifact"]) == basis["criteria"]
        assert digest(basis) == frozen


def test_large_list_on_one_input_line_keeps_every_focus_once():
    basis = fixture_plan(draft(), text="、".join(f"Alternative {i}" for i in range(500)))
    parts = [c["source_line"] for c in basis["criteria"] if c.get("source_line")]
    assert [len(p["cases"]) for p in parts] == [180, 180, 140]
    assert len({v["id"] for p in parts for v in p["cases"].values()}) == 500


@pytest.mark.parametrize("product", ["codex", "antigravity"], indirect=True)
async def test_managed_sections_resume_without_repeating_items(product, monkeypatch):  # noqa: F811
    engine, fixture, alias, kind, _ = product
    monkeypatch.setattr(intake_plan, "MAX_ROWS", 4)
    store, run = engine.store, fixture.run
    candidates = engine.authoring.candidates
    spec = make_spec(fixture)
    spec.contracts.update(
        intake_evidence=intake_evidence.VERSION,
        intake_crosscheck=intake_evidence.CROSSCHECK,
        intake_plan=intake_plan.PROTOCOL,
        acceptance_schedule=VERSION,
    )
    ref = sealed(candidates, candidates.create(spec, fixture.base), lambda work: None)
    candidates.precheck(ref)
    candidates.authorize_execution(ref)
    metadata = draft()
    metadata.pop("document_refs")
    pending = dict(
        spec=spec.model_dump(),
        candidate=ref.model_dump(),
        metadata=metadata,
        phase="sealed",
        authority_sources=engine.authority.identity(run),
        baseline_hash="base",
        base=fixture.base,
        request={},
    )
    store.checkpoint(run, "candidate/clarify", pending)
    op = "coverage-review/0"
    access = WorkspaceAccess(mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal)
    data = candidates.record(ref)
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="authority-completion")

    async def invoke():
        return await engine._invoke(
            "coverage_review",
            {"assessment": metadata, "candidate_seal": ref.seal},
            ReviewResult,
            Path(ref.source),
            run,
            op,
            fresh=True,
            workspace_access=access,
        )

    with (
        ordinary_managed_launch.controller_lock(store.root),
        coverage_source(store, ref, op),
        source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]),
    ):
        save = review_completion.Session.save

        def interrupt(session, before, after):
            save(session, before, after)
            if before:
                raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(review_completion.Session, "save", interrupt)
            with pytest.raises(InterruptedError):
                await invoke()
        result = await invoke()
        assert result.approved and await invoke() == result
        inv = store.get(run, "invocation/" + op)
        state = store.get(run, inv["completion"])
        assert set(s["scope"] for s in state["sections"]) == {"source", "module", "integration"}
        assert state["sections"][-1]["scope"] == "integration"
        assert len(state["sections"]) == sum(e["kind"] == "agent.started" for e in store.events(run))
        store.checkpoint(run, "candidate/clarify", {**pending, "review": result.model_dump()})
        assert await invoke() == result
        store.checkpoint(run, inv["completion"], {**state, "sections": state["sections"][1:]})
        with pytest.raises(StateConflict):
            await invoke()
        store.checkpoint(run, inv["completion"], state)
        first = next(k for k in state["observations"] if k.startswith("provider-cleanup/"))
        store.checkpoint(run, first, {})
        with pytest.raises(StateConflict):
            await invoke()
