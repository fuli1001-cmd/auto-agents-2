"""Automatic contract edits follow verified review outcomes, including after an interruption."""

from copy import deepcopy

import pytest
from authority_review_fixtures import authority_review
from test_candidate_intake import setup
from test_intake_contract import example
from test_intake_crosscheck import draft
from test_ordinary_provider_ticket import product, source  # noqa: F401

from auto_agents_2 import intake_contract, intake_revision, repair_history
from auto_agents_2.faults import StateConflict
from auto_agents_2.response_fields import frozen_fields
from auto_agents_2.review_authority import validate_review
from auto_agents_2.util import digest

GOAL = "input:goals"
PRODUCT = "product:R"


def rejection(engine, run, previous, positions, *, change, closed=0, note=""):
    doc = draft()
    doc["requirements"][0]["description"] = change
    doc["summary"] = note
    identity = engine.authority.identity(run)
    ctx, basis, schema = example(doc, previous=previous, identity=identity)
    contract = basis["intake_contract"]
    issues = [
        dict(
            severity="blocking",
            location=k,
            description=f"Missing outcome {i} {note}",
            evidence="Draft leaves behavior open",
            resolution=f"Check outcome {i}",
        )
        for i, k in enumerate(positions)
    ]
    raw = authority_review(ctx, approved=False, findings=issues).model_dump()
    authority = raw["authority"]
    criteria = {c["id"]: c for c in basis["criteria"]}
    for proof, cid in zip(authority["findings"], positions, strict=True):
        proof.update(criterion_id=cid, source_quote=criteria[cid]["statement"])
    for row in authority["coverage"]:
        row["status"] = "violated" if row["criterion_id"] in positions else "satisfied"
    if contract["concerns"]:
        names = [name for name, item in contract["concerns"].items() if item["origin"] == contract["parent"]]
        assert len(names) >= closed
        authority["resolutions"] = (
            [
                dict(
                    concerns=names[:closed],
                    action="covered",
                    source="candidate",
                    quote=change,
                    targets=[],
                    reason="Verified in the revised behavior",
                )
            ]
            if closed
            else []
        )
        if contract["attempt"]:
            assert set(frozen_fields(schema, ctx, 2).guide["previous_blockers"]) == set(names)
    validate_review(raw, basis)
    proof = dict(review=raw, basis=basis, owned_candidate=doc, review_hash=digest(raw))
    pending = dict(
        phase="review_rejected",
        candidate={"id": digest(raw)},
        metadata=doc,
        authority_sources=identity,
        review=raw,
        spec={"contracts": {"intake_evidence": intake_contract.VERSION}},
    )
    engine.store.checkpoints(run, {"candidate/clarify": pending, "authority/reviews/" + digest(raw): proof})
    return proof


async def handoff(engine, run):
    await repair_history.resume_intake_feedback(engine, run, engine.store.get(run, "clarify_context", {}))
    return engine.store.get(run, "clarify_context")["repair_assessment"]


async def test_continue_automatically_while_reducing_grounded_blockers(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior = None
    size = 0
    for n in (10, 7, 4, 2, 1):
        prior = rejection(engine, run, prior, [PRODUCT] * n, change=f"Remaining {n}", closed=max(0, size - n))
        saved = await handoff(engine, run)
        progress = saved["progress"]
        assert progress["mode"] == ("revise" if n == 10 else "advance")
        assert progress["remaining"] == progress["best"] == n and not progress["tried"]
        assert progress["closed"] == max(0, size - n)
        assert await handoff(engine, run) == saved
        size = n
    assert saved["attempt"] == 4
    assert not engine.store.pending(run)
    assert sum(e["kind"] == "clarify.contract_rejected" for e in engine.store.events(run)) == 5


async def test_verified_positions_advance_but_missing_evidence_only_prompts_a_recheck(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior = rejection(engine, run, None, [GOAL] * 9 + [PRODUCT], change="Before")
    await handoff(engine, run)
    prior = rejection(engine, run, prior, [PRODUCT], change="Preserve the user goal")
    after = (await handoff(engine, run))["progress"]
    assert after["closed"] == 9 and after["mode"] == "advance"
    regression = rejection(engine, run, prior, [GOAL, PRODUCT], change="Lost earlier behavior")
    decision = await handoff(engine, run)
    assert decision["progress"]["mode"] == "restore" and decision["progress"]["regressed"] == [GOAL]
    rejection(engine, run, regression, [PRODUCT], change="Recovered ground")
    restored = (await handoff(engine, run))["progress"]
    assert restored["mode"] != "advance" and restored["best"] == 1


async def test_fewer_findings_on_the_same_row_does_not_dispose_unanswered_objections(tmp_path):
    engine, run, *_ = setup(tmp_path)
    first = rejection(engine, run, None, [PRODUCT] * 10, change="Start")
    await handoff(engine, run)
    second = rejection(engine, run, first, [PRODUCT], change="Partially edited")
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] == "check" and progress["closed"] == 0
    assert progress["unconfirmed"] == 9 and progress["best"] == 10
    assert len(second["basis"]["intake_contract"]["concerns"]) == 10
    assert not engine.store.pending(run)


async def test_stagnation_changes_approach_and_a_real_gain_releases_new_work(tmp_path):
    engine, run, *_ = setup(tmp_path)
    first = rejection(engine, run, None, [PRODUCT] * 2, change="Before")
    await handoff(engine, run)
    second = rejection(engine, run, first, [PRODUCT] * 2, change="Still missing", note="Reworded")
    local = await handoff(engine, run)
    assert local["progress"]["mode"] == "focus"
    third = rejection(engine, run, second, [PRODUCT] * 2, change="Before", note="Changed summary only")
    cycle = await handoff(engine, run)
    assert cycle["progress"]["mode"] == "reconcile"
    assert cycle["progress"]["repeated_draft"] and cycle["revision"] != local["revision"]
    rejection(engine, run, third, [PRODUCT], change="Verified change", closed=1)
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] == "advance" and progress["tried"] == []


async def test_exhaustion_asks_about_actual_gap_and_resumes_same_question(tmp_path, monkeypatch):
    engine, run, *_ = setup(tmp_path)
    prior = None
    for n in range(3):
        prior = rejection(engine, run, prior, [PRODUCT], change="Unchanged", note=str(n))
        if n < 2:
            await handoff(engine, run)

    async def interrupt(question):
        assert "Missing outcome" in question["prompt"]
        raise InterruptedError

    monkeypatch.setattr(engine, "question_handler", interrupt)
    with pytest.raises(InterruptedError):
        await handoff(engine, run)
    (pending,) = engine.store.pending(run)
    assert pending["key"].startswith("clarify/contract-")
    engine.store.answer(pending["id"], "Show actual progress through the refresh.")
    assert (await handoff(engine, run))["progress"]["mode"] == "stalled"
    assert not engine.store.pending(run) and len(engine.store.submitted_answers(run)) == 1
    updated = rejection(engine, run, prior, [PRODUCT], change="Unchanged")
    assert updated["basis"]["intake_contract"]["attempt"] == 0
    assert (await handoff(engine, run))["progress"]["mode"] == "revise"


async def test_legacy_one_round_stop_is_upgraded_once_without_losing_receipts(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior = None
    for n in (2, 1):
        prior = rejection(engine, run, prior, [PRODUCT] * n, change=f"State {n}", closed=2 - n)
        engine.store.checkpoint(
            run,
            "clarify_context",
            dict(
                review_feedback=prior["review"],
                repair_assessment=dict(
                    version=intake_contract.VERSION,
                    attempt=2 - n,
                    action="clarify",
                    review=prior["review_hash"],
                    instruction=intake_contract.AUTHOR,
                ),
            ),
        )
    decision = await handoff(engine, run)
    assert decision["attempt"] == 1 and decision["progress"]["mode"] == "advance"
    assert await handoff(engine, run) == decision
    assert sum(e["kind"] == "clarify.contract_resumed" for e in engine.store.events(run)) == 1


async def test_missing_or_racing_review_cannot_renew_revisions(tmp_path, monkeypatch):
    engine, run, *_ = setup(tmp_path)
    first = rejection(engine, run, None, [PRODUCT] * 2, change="Initial")
    await handoff(engine, run)
    saved = engine.store.get(run, "clarify_context")
    rejection(engine, run, first, [PRODUCT], change="Repaired one", closed=1)
    key = "authority/reviews/" + first["review_hash"]
    persist = engine.store.checkpoints

    def race(*args, **kwargs):
        persist(run, {key: None})
        return persist(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine.store, "checkpoints", race)
        with pytest.raises(StateConflict):
            await handoff(engine, run)
    with pytest.raises(StateConflict):
        await handoff(engine, run)
    assert engine.store.get(run, "clarify_context") == saved


def test_metadata_and_reordering_cannot_mint_a_new_draft():
    doc = draft()
    revised = deepcopy(doc)
    revised["summary"] = "Changed wording"
    revised["document_refs"][0]["seal"] = {"hash": "another generation"}
    revised["acceptance_schedule"].reverse()
    assert intake_revision._content(doc) == intake_revision._content(revised)


async def test_same_count_with_a_new_criterion_can_advance_but_not_oscillate(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior = rejection(engine, run, None, [GOAL], change="Missing original")
    await handoff(engine, run)
    prior = rejection(engine, run, prior, [PRODUCT], change="Original restored")
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] == "retarget" and progress["new_positions"] == [PRODUCT]
    rejection(engine, run, prior, [GOAL], change="Product restored but original lost")
    repeated = (await handoff(engine, run))["progress"]
    assert repeated["mode"] not in {"advance", "retarget"} and not repeated["new_positions"]


@pytest.mark.parametrize("product", ["codex"], indirect=True)
async def test_product_reaches_third_review_automatically_with_all_objections(product, monkeypatch):  # noqa: F811
    from test_candidate_intake import publish
    from test_ordinary_dispatch import fixture_runtime

    from auto_agents_2 import ordinary_managed_launch

    engine, fixture, alias, kind, _ = product
    store, run = engine.store, fixture.run
    fixture_runtime(engine, alias, kind, monkeypatch, response="{}", case="product-progress")
    work = engine.workspaces.allocate(run, "integration", fixture.base)
    context = {
        "raw_requirements": engine.artifacts.read(store.get(run, "capture")["artifact"]),
        "submitted_answers": [],
        "project": engine.contexts.build(work),
    }
    with ordinary_managed_launch.controller_lock(store.root):
        for turn in range(3):
            draft_result = await engine._candidate_intake(run, work, context)
            verdict = await engine._candidate_intake_review(run, draft_result, context, turn)
            if turn < 2:
                assert not verdict.approved
                await repair_history.intake_feedback(
                    engine, run, store.get(run, "candidate/clarify"), verdict.model_dump(), context
                )
                assert context["repair_assessment"]["progress"]["mode"] == (
                    "revise" if turn == 0 else "advance"
                )
                context = store.get(run, "clarify_context")
                await repair_history.resume_intake_feedback(engine, run, context)
            else:
                assert verdict.approved
                assert {i for r in verdict.authority.resolutions for i in r.concerns} == {"h1", "h2", "h3"}
                publish(engine, run, draft_result, verdict)
                assert engine.authority.accepted(run, "clarify", draft_result.model_dump())
    assert not store.pending(run)
    assert [e["data"]["operation"] for e in store.events(run) if e["kind"] == "agent.started"] == [
        op for n in range(3) for op in (f"clarify/workspace/{n + 1}", f"coverage-review/{n}")
    ]


async def test_long_receipt_chain_keeps_advancing_without_a_turn_limit(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior = None
    for remaining in range(22, 0, -1):
        prior = rejection(
            engine,
            run,
            prior,
            [PRODUCT] * remaining,
            change=f"Remaining {remaining}",
            closed=int(prior is not None),
        )
    decision = await handoff(engine, run)
    assert decision["attempt"] == 21 and decision["progress"]["mode"] == "advance"
    assert decision["progress"]["best"] == 1 and not engine.store.pending(run)


async def test_edited_progress_on_restart_cannot_authorize_another_edit(tmp_path):
    engine, run, *_ = setup(tmp_path)
    rejection(engine, run, None, [PRODUCT], change="Initial")
    await handoff(engine, run)
    saved = engine.store.get(run, "clarify_context")
    saved["repair_assessment"]["progress"]["mode"] = "advance"
    engine.store.checkpoint(run, "clarify_context", saved)
    with pytest.raises(StateConflict, match="历次独立审查"):
        await handoff(engine, run)
