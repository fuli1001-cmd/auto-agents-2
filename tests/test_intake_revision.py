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
from auto_agents_2.review_completion import ReviewCompletionStopped
from auto_agents_2.util import digest

GOAL = "input:goals"
PRODUCT = "product:R"


def rejection(engine, run, previous, positions, *, change, closed=0, note="", citations=None, request=None):
    doc = draft()
    doc["requirements"][0]["description"] = change
    doc["summary"] = note
    identity = engine.authority.identity(run)
    text = "Show real progress。Refresh lists。"
    if citations is not None:
        text += "".join(f"Requirement number {i} must be checked。" for i in range(1, 64))
    ctx, basis, schema = example(doc, previous=previous, identity=identity, original=text, request=request)
    contract = basis["intake_contract"]
    issues = [
        dict(
            severity="blocking",
            location=k,
            description=f"Missing outcome {i} {note}",
            evidence=(f"Original 「Requirement number {citations[i]} must be checked」" if citations is not None
                      else "Draft leaves behavior open"),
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


def legacy_question(engine, run, proof):
    pending = engine.store.get(run, "candidate/clarify")
    progress, best = intake_revision.evaluate(engine, run, proof, {}, legacy=True)
    assert progress["mode"] == "stalled"
    repair = dict(version=intake_contract.VERSION, review=proof["review_hash"],
                  attempt=proof["basis"]["intake_contract"]["attempt"], action="clarify",
                  instruction=intake_contract.AUTHOR, progress=progress,
                  revision=intake_revision.guidance(progress, best, proof))
    engine.store.checkpoint(run, "clarify_context", dict(review_feedback=proof["review"], repair_assessment=repair))
    return intake_revision.previous_question(pending, progress)


async def test_legacy_exhaustion_preserves_the_exact_question_and_submitted_answer(tmp_path, monkeypatch):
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
    question = legacy_question(engine, run, prior)
    with pytest.raises(InterruptedError):
        await engine._ask(run, **question)
    (pending,) = engine.store.pending(run)
    assert pending["key"].startswith("clarify/contract-")
    engine.store.answer(pending["id"], "Show actual progress through the refresh.")
    assert (await handoff(engine, run))["progress"]["mode"] == "stalled"
    assert not engine.store.pending(run) and len(engine.store.submitted_answers(run)) == 1
    updated = rejection(engine, run, prior, [PRODUCT], change="Unchanged")
    assert updated["basis"]["intake_contract"]["attempt"] == 0
    assert (await handoff(engine, run))["progress"]["mode"] == "revise"


def paused_revision(engine, run):
    prior = None
    for index, count in enumerate((12, 7, 2, 4, 7, 5, 3)):
        prior = rejection(engine, run, prior, [PRODUCT] * count, change=f"Draft {index}",
                          closed=len(prior["review"]["findings"]) if prior else 0,
                          citations=list(range(index * 8 + 1, index * 8 + count + 1)))
    question = legacy_question(engine, run, prior)
    return prior, engine.store.request(run, **question)


async def test_real_progress_above_minimum_upgrades_once_and_keeps_editing(tmp_path):
    engine, run, *_ = setup(tmp_path)
    prior, question = paused_revision(engine, run)
    store = engine.store
    pending = store.get(run, "candidate/clarify")
    store.update(run, status="PAUSED")
    store.update(run, status="RUNNING")
    result = await handoff(engine, run)
    assert result["progress"]["mode"] == "retarget"
    assert result["progress"]["remaining"] == result["progress"]["new_clauses"] == 3
    assert result["progress"]["closed"] == 5 and not result["progress"]["unconfirmed"]
    assert result["progress"]["best"] == 2 and result["progress"]["tried"] == ["focus", "reconcile", "restore"]
    assert not store.pending(run) and not store.submitted_answers(run)
    assert store.question(question["id"]) == {**question, "superseded": 1}
    assert pending == store.get(run, "candidate/clarify")
    assert await handoff(engine, run) == result
    assert sum(e["kind"] == "clarify.contract_resumed" for e in store.events(run)) == 1
    # Removing one of the new issues reaches the historic minimum, but is
    # still verified progress. Retain the other two and the previous limits.
    prior = rejection(engine, run, prior, [PRODUCT] * 2, change="Amended", closed=1,
                      citations=[50, 51], request=store.get(run, "clarify_context"))
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] == "continue" and progress["first_closures"] == 1
    assert progress["recurring_clauses"] == 2 and progress["best"] == 2
    assert progress["tracking_from"] == result["progress"]["tracking_from"]
    assert len(progress["tried"]) == 3
    # Rewording findings cannot restart automated attempts or ask the user
    # to supply the same explicit product requirement.
    rejection(engine, run, prior, [PRODUCT] * 2, change="Reworded", closed=2,
              citations=[50, 51], request=store.get(run, "clarify_context"))
    for _ in range(2):
        with pytest.raises(ReviewCompletionStopped, match="未能核实新的进展"):
            await handoff(engine, run)
    assert not store.pending(run) and not store.submitted_answers(run)


@pytest.mark.parametrize("damage", ["answer", "binding", "rollback", "progress"])
async def test_stale_or_contested_stall_cannot_be_retired(tmp_path, monkeypatch, damage):
    engine, run, *_ = setup(tmp_path)
    store = engine.store
    _, question = paused_revision(engine, run)
    if damage == "binding":
        store.request(run, question["key"], "Different decision", question["artifact_hash"], {"kind": "text"})
    if damage == "progress":
        saved = store.get(run, "clarify_context")
        saved["repair_assessment"]["progress"]["closed"] += 1
        store.checkpoint(run, "clarify_context", saved)
    if damage == "answer":
        persist = store.checkpoints

        def race(*args, **kwargs):
            store.answer(question["id"], "Keep the user's decision.")
            return persist(*args, **kwargs)

        monkeypatch.setattr(store, "checkpoints", race)
    if damage == "rollback":
        def crash(*args, **kwargs):
            raise StateConflict("Interruption before handoff commit")

        monkeypatch.setattr(store, "_put", crash)
    original = store.get(run, "clarify_context")
    with pytest.raises(StateConflict):
        await handoff(engine, run)
    assert not store.question(question["id"])["superseded"]
    assert store.get(run, "clarify_context") == original
    if damage == "answer":
        assert store.submitted_answers(run)[0]["answer"] == "Keep the user's decision."
    assert not any(e["kind"] == "clarify.contract_resumed" for e in store.events(run))


async def test_same_criterion_with_unverified_disappearance_or_reopened_source(tmp_path):
    engine, run, *_ = setup(tmp_path)
    first = rejection(engine, run, None, [PRODUCT], change="Draft", citations=[1])
    await handoff(engine, run)
    second = rejection(engine, run, first, [PRODUCT], change="Another draft", citations=[2],
                       request=engine.store.get(run, "clarify_context"))
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] != "retarget" and progress["unconfirmed"] == 1 and not progress["closed"]
    rejection(engine, run, second, [PRODUCT], change="Back to first gap", citations=[1], closed=1,
              request=engine.store.get(run, "clarify_context"))
    progress = (await handoff(engine, run))["progress"]
    assert progress["reopened_clauses"] == 1 and not progress["new_clauses"]
    assert progress["mode"] not in {"retarget", "advance", "continue"}


async def test_moving_an_objection_to_another_criterion_is_not_progress(tmp_path):
    engine, run, *_ = setup(tmp_path)
    first = rejection(engine, run, None, [GOAL], change="Before", citations=[7])
    await handoff(engine, run)
    rejection(engine, run, first, [PRODUCT], change="Moved objection", citations=[7], closed=1,
              request=engine.store.get(run, "clarify_context"))
    progress = (await handoff(engine, run))["progress"]
    assert progress["mode"] == "focus"
    assert progress["recurring_clauses"] == 1
    assert not progress["closed"] and not progress["new_clauses"]


def test_source_anchors_ignore_paraphrases_ambiguous_quotes_and_disputes():
    item = {"criterion_id": PRODUCT, "kind": "defect"}
    sources = {"input": "用户明确继续后只恢复必要分支。暂停时保留历史。", "answer:1": "启动时保留历史。"}

    def anchor(evidence):
        return intake_revision._anchor(sources, item, {"evidence": evidence})

    assert anchor("「用户明确继续后只恢复必要分支」") == anchor("适用“只恢复必要分支”")
    assert anchor("「用户明确继续后只恢复必要分支」") != anchor("「暂停时保留历史」")
    assert anchor("「保留历史」") is None
    assert anchor("「补充文字」") is None
    item["kind"] = "source_dispute"
    assert anchor("「暂停时保留历史」") is None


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
