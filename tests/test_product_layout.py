"""Product-led reference adaptation and compatibility with previously displayed drafts."""
import asyncio
from copy import deepcopy

import pytest
from test_design_modes import PREVIEWS, THEME, URLS, fixture, guided, matched_screen, recommend

from auto_agents_2 import design_dialogue, reference_plan, reference_previews, visual_study
from auto_agents_2.design_direction import CHOOSE
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import StateConflict
from auto_agents_2.visual_study import SELECT, GuidedNomination, prepare_study

ROUTE = {"kind": "navigation", "origin": "user:original", "quote": "新建和详情分别使用独立页面。"}
LOCAL = {"scope": "context", "value_quote": "", "desktop_navigation": None, "reason": "页面打开方式没有规定入口位置"}
SIDE = {"kind": "navigation", "origin": "user:original", "quote": "桌面的导航采用常驻左侧栏。"}
FIXED = {"scope": "fixed", "value_quote": "常驻左侧栏", "desktop_navigation": "side", "reason": "用户明确指定位置"}
NAV = {"target": "navigation", "question": "入口位置？", "reason": "为作品留出宽度",
       "options": [{"label": "上方", "value": "top"}, {"label": "左侧", "value": "side"}]}


def bind(plan, candidates=(), **choice):
    request = {"product_layout": True, "constraint_candidates": list(candidates), "reference_choice": choice}
    return reference_plan.bind(None, {}, plan, {"navigation": "导航方式"}, request=request)


def test_navigation_scope_needs_its_own_quote_and_distinct_comparison():
    proposal = guided([], [NAV])
    proposal.constraint_checks = [reference_plan.ConstraintCheck(**LOCAL)]
    result = bind(proposal, [ROUTE])
    review = result["reference_plan"]["plan"]["layout_review"]
    assert review["constraints"] == [{"candidate": ROUTE, **LOCAL}] and result["preferences"] == [NAV]
    proposal.constraint_checks = [reference_plan.ConstraintCheck(**FIXED)]
    with pytest.raises(InvalidStructuredResponse, match="own quote"):
        bind(proposal, [ROUTE])
    with pytest.raises(InvalidStructuredResponse, match="2 constraint_checks"):
        bind(proposal, [SIDE, ROUTE])
    with pytest.raises(InvalidStructuredResponse, match="prescribed desktop"):
        bind(proposal, [SIDE])
    proposal.layout_review.desktop.navigation = "side"
    proposal.layout_review.desktop.composition = "常驻侧栏，右侧三列"
    proposal.layout_review.alternative.navigation = "top"
    with pytest.raises(InvalidStructuredResponse, match="Keep fixed navigation"):
        bind(proposal, [SIDE])
    proposal.layout_review.alternative.navigation = "side"
    proposal.questions[0].options.reverse()
    with pytest.raises(InvalidStructuredResponse, match="open preference"):
        bind(proposal, [SIDE])
    proposal.questions = []
    assert bind(proposal, [SIDE])["reference_plan"]["plan"]["layout_review"]["desktop"]["navigation"] == "side"


def test_sidebar_needs_a_comparison_unless_explicitly_chosen():
    proposal = guided([])
    review = proposal.layout_review
    review.desktop, review.alternative = review.alternative, review.desktop
    review.destinations = ["报表", "工作区", "财务", "设置"]
    assert bind(proposal)["reference_plan"]["plan"]["layout_review"]["desktop"]["navigation"] == "side"
    review.alternative.navigation = "inline"
    with pytest.raises(InvalidStructuredResponse, match="sidebar"):
        bind(proposal)
    review.alternative.navigation = "side"
    with pytest.raises(InvalidStructuredResponse, match="different placements"):
        bind(proposal)
    review.placement_quote = "左侧导航"
    with pytest.raises(InvalidStructuredResponse, match="user idea"):
        bind(proposal, changes=["更简洁"])
    bind(proposal, changes=["保留左侧导航"])
    review.placement_quote = ""
    with pytest.raises(InvalidStructuredResponse, match="selected navigation"):
        bind(proposal, prior_preferences=[{"target": "navigation", "value": "top"}])
    review.alternative.composition = review.desktop.composition
    with pytest.raises(InvalidStructuredResponse, match="distinct arrangements"):
        bind(proposal, prior_preferences=[{"target": "navigation", "value": "side"}])


@pytest.mark.parametrize("detail", [True, False])
async def test_reject_unrequested_structure_then_accept_one_bound_recommendation(tmp_path, monkeypatch, detail):
    def review(context):
        return reference_previews.MatchedScreenReview(screens=[
            matched_screen("r1-page", density="conflict" if detail else "match")], replacement_urls=[])

    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend(URLS[:1])
        assert schema is reference_plan.ProductPlan and context["product_layout"]
        response = guided(["r1"])
        response.plan.reason = "两个入口共用顶栏能为封面保留更多宽度。"
        response.layout_review.mobile = "手机单行<script>"
        if "correction" not in context:
            response.adaptations[0].use_structure = True
        else:
            assert "local adaptation only" in context["correction"]
        return response

    answers = (["r1"] if detail else ["mix", "r1", "配色和字体"]) + ["accept"]
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "reference", answers, propose, review=review)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    result = await prepare_study(*args, engine.config.load())
    assert calls == [SELECT, "screens", CHOOSE, CHOOSE] and not answers
    assert sum("<title>参考适配方案</title>" in page for page in pages) == 1
    assert "推荐理由" in pages[-1] and "比较过的布局" in pages[-1]
    assert "手机单行&lt;script&gt;" in pages[-1] and "结构取舍" in pages[-1]
    assert not result["selection"]["references"][0]["use_structure"]
    question = engine.store.question(result["design_input"]["receipts"][-1]["question"])
    assert "推荐理由　两个入口共用顶栏" in question["prompt"]
    altered = deepcopy(result)
    altered["selection"]["plan"]["layout_review"]["desktop"]["navigation"] = "side"
    with pytest.raises(StateConflict, match="参考方案"):
        design_dialogue.verify(engine.store, rid, altered)


@pytest.mark.parametrize("stop", ["pause", "pending", "accepted", "adjust"])
async def test_upgrade_unanswered_draft_once_preserving_selection_and_prior_actions(tmp_path, monkeypatch, stop):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend(URLS[:1])
        assert schema is reference_plan.ProductPlan
        return guided(["r1"])

    answers = ["r1"]
    if stop == "pause":
        answers.append("pause")
    if stop == "adjust":
        answers.extend(["adjust", "pause"])
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    owner = {}

    async def old_decision(engine, rid, base, key, common, nomination, required, table, *_):
        old = reference_plan.bind(engine.artifacts, table, guided(["r1"], [THEME], legacy=True), {"theme": "主题"})
        owner[key] = {"decision": old}
        engine.store.checkpoint(rid, key, owner[key])
        return old

    answer = engine.question_handler

    async def interrupt(q):
        if q["prompt"].startswith("参考适配方案"):
            raise asyncio.CancelledError
        return await answer(q)

    with monkeypatch.context() as patch:
        patch.setattr(visual_study, "_reference_decision", old_decision)
        if stop in ("pending", "accepted"):
            patch.setattr(engine, "question_handler", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args, engine.config.load())
    if stop in ("pending", "accepted"):
        [old] = engine.store.pending(rid)
        if stop == "accepted":
            engine.store.answer(old["id"], "1", old["artifact_hash"])
    upgrade = stop in ("pending", "pause")
    if upgrade:
        answers.extend(["pause", "accept"])
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args, engine.config.load())
    elif stop == "adjust":
        answers.extend(["1", "accept"])
    study = await prepare_study(*args, engine.config.load())
    assert ("layout_review" in study["selection"]["plan"]) == upgrade
    assert calls == [SELECT, "screens"] + ([CHOOSE] if upgrade else [])
    assert study["primary"] == URLS[0] and not answers and not engine.store.pending(rid)
    [original] = owner
    assert engine.store.get(rid, original) == owner[original]
    if stop == "pending":
        assert engine.store.question(old["id"])["superseded"]
    design_dialogue.verify(engine.store, rid, study)
