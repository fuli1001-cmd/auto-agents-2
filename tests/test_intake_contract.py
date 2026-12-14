"""A product decision must preserve source authority without a response per sentence."""

from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from response_fields_fixtures import native_answers
from test_candidate_intake import setup
from test_intake_crosscheck import draft
from test_ordinary_provider_ticket import product, source  # noqa: F401
from test_response_fields import decode

from auto_agents_2 import intake_contract as contract
from auto_agents_2 import intake_transition, repair_history
from auto_agents_2.context_plan import ContextPlanner
from auto_agents_2.contract_reentry import catalogue
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import ReviewResult
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import (
    InvalidAuthorityReview,
    coverage_schema,
    make_basis,
    validate_review,
)
from auto_agents_2.review_completion import ReviewCompletionStopped
from auto_agents_2.review_reading import reading_contract
from auto_agents_2.util import digest


def example(
    doc=None,
    *,
    original="Show real progress。Refresh lists。",
    previous=None,
    revision=None,
    concerns=None,
    identity=None,
):
    doc = doc or draft()
    base = make_basis(
        "coverage_review",
        {"assessment": doc},
        original=original,
        specification={},
        revision=revision,
        source_identity=identity or {},
    )
    basis = contract.extend(
        base,
        doc,
        previous,
        dict(base="baseline", baseline_hash="same"),
        {"concerns": concerns} if concerns else None,
    )
    ctx = {"assessment": doc, "raw_requirements": original, "controller_review_basis": basis}
    if reading := reading_contract(basis):
        ctx["controller_review_reading"] = reading
    return ctx, basis, coverage_schema(ReviewResult, basis, revision=bool(revision))


def objection(n, gate="verify"):
    return dict(
        identity=digest(n),
        origin="old",
        description=f"Risk {n}",
        resolution=f"Case {n}",
        anchors=[["R", 0, gate, "checks" if gate == "verify" else "prototype", "interaction"]],
    )


def decide(ctx, *, approved=True, resolutions=()):
    raw = authority_review(ctx, approved=approved).model_dump()
    if ctx["controller_review_basis"]["intake_contract"]["concerns"]:
        raw["authority"]["resolutions"] = list(resolutions)
    return raw


def assignment(*names, target="r2"):
    return dict(
        concerns=list(names),
        action="verification",
        source="",
        quote="",
        targets=[target],
        reason="Exercise this regression at the assigned gate",
    )


def test_one_decision_covers_a_large_document_and_all_prior_concerns(tmp_path):
    engine, _, work, *_ = setup(tmp_path)
    original = "Click once、refresh or retry。Keep the result。\n" * 500
    ctx, basis, schema = example(original=original, concerns=[objection(n) for n in range(197)])
    assert len(basis["criteria"]) == 4 and "intake_plan" not in basis
    assert len(basis["intake_contract"]["concerns"]) == 197
    fields = frozen_fields(schema, ctx, 2)
    raw = decide(ctx, resolutions=[assignment(*basis["intake_contract"]["concerns"])])
    wire = native_answers(raw, fields.guide, fields.schema)
    assert len(wire["authority"]["coverage"]) == 4
    assert all(
        "checks" not in value and "probes" not in value for value in wire["authority"]["coverage"].values()
    )
    result = schema.model_validate(decode(fields, wire))
    assert result.approved and validate_review(result, basis)
    prepared = ContextPlanner(engine.artifacts).prepare("coverage_review", ctx, work)
    view = prepared.payload["controller_review_basis"]
    assert view["intake_contract"]["concerns"]["required_read"]
    assert engine.artifacts.json(view["criteria"]["artifact"]) == basis["criteria"]
    assert engine.artifacts.json(view["intake_contract"]["records"]["artifact"]) == basis["intake_contract"]
    assert not prepared.payload["raw_requirements"]["required_read"]
    assert prepared.payload["assessment"]["required_read"]


@pytest.mark.parametrize(
    "name",
    [
        "missing",
        "duplicate",
        "unknown",
        "wrong_gate",
        "wrong_acceptance",
        "wrong_quote",
        "candidate_withdrawal",
        "blank",
        "defer",
        "omit_goal",
    ],
)
def test_no_approval_by_omission_or_unverified_handoff(name):
    ctx, basis, schema = example(concerns=[objection(1), objection(2)])
    choice = assignment("h1", "h2")
    raw = decide(ctx, resolutions=[choice])
    if name == "missing":
        choice["concerns"].pop()
    if name == "duplicate":
        choice["concerns"].append("h1")
    if name == "unknown":
        choice["concerns"].append("h3")
    if name == "wrong_gate":
        choice["targets"] = ["r1"]
    if name == "wrong_acceptance":
        choice["targets"] = ["r3"]
    if name == "wrong_quote":
        choice.update(action="covered", source="candidate", quote="invented", targets=[])
    if name == "candidate_withdrawal":
        choice.update(action="superseded", source="candidate", quote="Measure simulated bars", targets=[])
    if name == "blank":
        choice["reason"] = " "
    if name == "defer":
        raw["authority"]["coverage"][-1]["status"] = "later_stage"
    if name == "omit_goal":
        raw["authority"]["coverage"].pop()
    with pytest.raises(InvalidAuthorityReview):
        validate_review(schema.model_validate(raw), basis)


def test_scheduled_cases_are_bound_to_the_accepted_receipt_and_prototype_and_verify():
    from auto_agents_2.prototype_review import review_basis

    ctx, basis, _ = example(concerns=[objection(1), objection(2, "prototype")])
    raw = decide(ctx, resolutions=[assignment("h1"), assignment("h2", target="r1")])
    key = "authority/reviews/" + digest(raw)
    state = {
        "clarify": draft(),
        "authority/accepted/clarify": {
            "review_key": key,
            "review_hash": digest(raw),
            "artifact_hash": digest(draft()),
        },
        key: {"owned_candidate": draft(), "basis": basis, "review_hash": digest(raw), "review": raw},
    }
    cases = contract.verification_cases(state.get, "prototype")
    assert len(cases) == 1 and list(next(iter(cases.values()))["cases"]) == ["h2"]
    assert not contract.verification_cases(state.get, "provider_research")
    assert not contract.verification_cases(state.get, "develop", {"requirement_ids": ["other"]})
    plan = contract.verification_cases(state.get, "plan")
    assert len(plan) == 1 and next(iter(plan.values()))["key"] == "real"
    final = contract.verification_cases(state.get, "verify")
    assert len(final) == 2
    proto = review_basis(
        {"status": "available", "verification_cases": cases}, draft(), {"identity": "fixture"}, []
    )
    assert [r["clause"]["key"] for r in proto["criteria"] if r.get("verification_cases")] == ["mock"]
    final_basis = make_basis(
        "verify", {}, original="Preserve output", specification=draft(), verification_cases=final
    )
    assert len([r for r in final_basis["criteria"] if r.get("verification_cases")]) == 2
    state[key]["review"]["approved"] = False
    with pytest.raises(StateConflict):
        contract.verification_cases(state.get, "verify")


def test_compact_slot_mapping_needs_an_explicit_semantic_selection():
    old = draft()
    doc = deepcopy(old)
    doc["acceptance_schedule"][0]["behavior"] = "Observe the actual prototype bars"
    before, after = catalogue("clarify", old), catalogue("clarify", doc)
    changed = sorted(before.keys() - after.keys())
    rev = dict(
        owner="clarify",
        binding="old",
        previous=old,
        previous_versions={digest(old): old},
        old={k: {**v, "source_document_hash": digest(old)} for k, v in before.items()},
        new=after,
        changed=changed,
        added=sorted(after.keys() - before.keys()),
        kept=sorted(after.keys() & before.keys()),
        effective_requirement_ids=["R"],
        sources={
            "owner_reentry": {
                "text": "Keep old goals",
                "allowed_old_ids": changed,
                "retire": False,
                "kind": "owner_reentry",
            }
        },
    )
    ctx, basis, schema = example(doc, revision=rev)
    fields = frozen_fields(schema, ctx, 2)
    raw = decide(ctx)
    raw["authority"]["revision_dispositions"] = []
    wire = native_answers(raw, fields.guide, fields.schema)
    wire["authority"]["preserved_groups"] = []
    with pytest.raises(InvalidAuthorityReview, match="complete_dispositions"):
        validate_review(decode(fields, deepcopy(wire)), basis)
    wire["authority"]["preserved_groups"] = [
        {"requirement": "R", "reason": "The same interactive test is required."}
    ]
    result = schema.model_validate(decode(fields, deepcopy(wire)))
    assert validate_review(result, basis).revision_dispositions[0].old_ids == changed
    wire["authority"]["preserved_groups"] *= 2
    with pytest.raises(InvalidAuthorityReview, match="duplicate"):
        validate_review(decode(fields, wire), basis)
    rev["new"][rev["added"][0]]["value"]["due"] = "verify"
    assert not contract.comparisons(rev)


async def test_single_revision_budget_survives_restart_and_no_diagnostic_call(tmp_path, monkeypatch):
    engine, run, *_ = setup(tmp_path)
    store = engine.store

    def forbidden(*args, **kwargs):
        pytest.fail("an independent product rejection does not need a second diagnostic model")

    monkeypatch.setattr(engine, "_invoke", forbidden)
    prior = None
    for cycle in range(2):
        identity = engine.authority.identity(run)
        ctx, basis, _ = example(previous=prior, identity=identity)
        assert basis["intake_contract"]["attempt"] == cycle
        raw = decide(ctx, approved=False)
        assert validate_review(raw, basis)
        prior = dict(review=raw, basis=basis, owned_candidate=draft(), review_hash=digest(raw))
        pending = dict(
            phase="review_rejected",
            candidate={"id": "fixture"},
            metadata=draft(),
            authority_sources=identity,
            review=raw,
            spec={"contracts": {"intake_evidence": contract.VERSION}},
        )
        store.checkpoints(run, {"candidate/clarify": pending, "authority/reviews/" + digest(raw): prior})
        context = store.get(run, "clarify_context", {})
        if not cycle:
            await repair_history.resume_intake_feedback(engine, run, context)
        else:
            with pytest.raises(ReviewCompletionStopped):
                await repair_history.resume_intake_feedback(engine, run, context)
        saved = store.get(run, "clarify_context")
        assert saved["review_feedback"] == raw and saved["repair_assessment"]["attempt"] == cycle
        await repair_history.resume_intake_feedback(engine, run, saved)
    assert sum(e["kind"] == "clarify.contract_rejected" for e in store.events(run)) == 2


def test_legacy_transition_rejects_changed_observations(tmp_path):
    engine, run, *_ = setup(tmp_path)
    pending = {
        "candidate": {"id": "frozen"},
        "metadata": draft(),
        "authority_sources": engine.authority.identity(run),
    }
    marker = {
        "version": contract.VERSION,
        "operation": "coverage-review/29/product",
        "sources": pending["authority_sources"],
        "draft": digest(draft()),
        "candidate": pending["candidate"],
        "guards": {"receipt": digest("valid")},
    }
    marker["hash"] = digest(marker)
    engine.store.checkpoints(run, {"receipt": "valid", intake_transition.slot(pending): marker})
    assert intake_transition.current(engine.store, run, pending, marker["operation"]) == marker
    engine.store.checkpoint(run, "receipt", "tampered")
    with pytest.raises(StateConflict):
        intake_transition.current(engine.store, run, pending, marker["operation"])


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_one_fresh_product_decision_after_interrupted_inventory(product, monkeypatch):  # noqa: F811
    from pathlib import Path

    from test_intake_plan import managed_sections

    from auto_agents_2 import review_completion
    from auto_agents_2.candidate_workspace import CandidateRef, WorkspaceAccess
    from auto_agents_2.ordinary_provider_ticket import coverage_source

    with managed_sections(product, monkeypatch) as (engine, store, run, op, pending, invoke):
        save = review_completion.Session.save

        def interrupt(session, before, after):
            save(session, before, after)
            if before:
                raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(review_completion.Session, "save", interrupt)
            with pytest.raises(InterruptedError):
                await invoke()
        old = [e["data"]["operation"] for e in store.events(run) if e["kind"] == "review.completion"][-1]
        state = store.get(run, old)
        assert len(state["items"]) == 1 and state["round"] == 2
        ref = CandidateRef.model_validate(pending["candidate"])
        access = WorkspaceAccess(
            mode="read_only", purpose="coverage_review", candidate=ref, input_seal=ref.seal
        )
        work = Path(ref.source)
        raw = {"assessment": pending["metadata"], "candidate_seal": ref.seal}

        def transition():
            return intake_transition.prepare(engine, run, pending, raw, work, op, access)

        claim = "infra/" + old + "/round/2/retired"
        store.checkpoint(run, claim, {"pending": True, "attempt": "unknown"})
        with pytest.raises(StateConflict):
            transition()
        assert store.get(run, intake_transition.slot(pending)) is None
        store.checkpoint(run, claim, None)
        new = transition()
        assert new == op + "/product" and transition() == new
        with coverage_source(store, ref, new):

            async def review():
                return await engine._invoke(
                    "coverage_review", raw, ReviewResult, work, run, new, fresh=True, workspace_access=access
                )

            result = await review()
            assert result.approved and await review() == result
        assert store.get(run, old) == state and not store.get(run, "invocation/" + old + "/round/2")
        starts = [e["data"]["operation"] for e in store.events(run) if e["kind"] == "agent.started"]
        assert starts == [old + "/round/1", new]
        receipt = engine.authority.receipt(run, result.model_dump())
        assert receipt["basis"]["intake_contract"]["transition"] == digest(
            store.get(run, intake_transition.slot(pending))
        )


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_normal_product_revision_reaches_acceptance_in_four_managed_calls(product, monkeypatch):  # noqa: F811
    from test_candidate_intake import publish
    from test_ordinary_dispatch import fixture_runtime

    from auto_agents_2 import ordinary_managed_launch

    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="product-revision")
    work = engine.workspaces.allocate(run, "integration", fixture.base)
    context = {
        "raw_requirements": engine.artifacts.read(store.get(run, "capture")["artifact"]),
        "submitted_answers": [],
        "project": engine.contexts.build(work),
    }
    with ordinary_managed_launch.controller_lock(store.root):
        first = await engine._candidate_intake(run, work, context)
        rejected = await engine._candidate_intake_review(run, first, context, 0)
        assert not rejected.approved
        context["review_feedback"] = rejected.model_dump()
        await repair_history.intake_feedback(
            engine, run, store.get(run, "candidate/clarify"), rejected.model_dump(), context
        )
        second = await engine._candidate_intake(run, work, context)
        accepted = await engine._candidate_intake_review(run, second, context, 1)
        assert accepted.approved and accepted.authority.resolutions[0].concerns == ["h1"]
        publish(engine, run, second, accepted)
        assert engine.authority.accepted(run, "clarify", second.model_dump())
    assert [e["data"]["operation"] for e in store.events(run) if e["kind"] == "agent.started"] == [
        "clarify/workspace/1",
        "coverage-review/0",
        "clarify/workspace/2",
        "coverage-review/1",
    ]
