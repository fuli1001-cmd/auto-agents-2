"""Reference choices stay tied to the proposed design and the displayed images."""
import asyncio
from copy import deepcopy

import pytest
from test_design_modes import PREVIEWS, THEME, URLS, adapt, fixture, guided, matched_screen, recommend

from auto_agents_2 import design_dialogue, reference_options, reference_plan, reference_previews
from auto_agents_2.design_direction import CHOOSE
from auto_agents_2.errors import InvalidStructuredResponse
from auto_agents_2.faults import StateConflict
from auto_agents_2.visual_study import SELECT, GuidedNomination, prepare_study


def test_screen_order_respects_layout_content_density_and_distinct_looks():
    table = {str(i): {"url": f"source-{i}"} for i in range(5)}
    views = {k: {"source": k, "image": {"image_artifact": {"hash": k}}} for k in table}
    review = reference_previews.MatchedScreenReview(screens=[
        matched_screen("0", layout="conflict"),
        matched_screen("1", family="Loose Cards", density="partial"),
        matched_screen("2", family="Compact Table", hierarchy="partial"),
        matched_screen("3", family="loose  cards"),
        matched_screen("4", hierarchy="unknown"),
    ], replacement_urls=[])
    entries = reference_previews.select(review, views, table)
    kept = reference_previews.arrange(entries, [])
    assert [v["url"] for v in kept.values()] == ["source-3", "source-2", "source-4"]
    assert kept["r3"]["screen"]["role"] == "detail"
    assert "source-1" in [v["url"] for v in reference_previews.arrange(entries, ["source-1"]).values()]


def test_screen_gaps_distinguish_failed_missing_omitted_and_conflicting_screens(tmp_path):
    table = {str(i): {"url": url, "preview": {"image_artifact": {"hash": str(i)}}}
             for i, url in enumerate(URLS)}
    views = {k: {"source": k, "image": row["preview"]} for k, row in table.items()}
    del table["4"]["preview"], views["4"]
    review = reference_previews.MatchedScreenReview(screens=[
        matched_screen("0", layout="conflict", limits="<script>wrong layout</script>"),
        matched_screen("1", hierarchy="conflict", density="conflict"),
        matched_screen("2", layout="unknown", density="conflict"),
        matched_screen("unknown-view", density="conflict"),
    ], replacement_urls=[])
    materials = {"gaps": [{"source": "https://example.org/", "status": "HTTPStatusError"}]}
    gallery, result = reference_previews.gallery([(review, views, table)], materials, [URLS[1]])
    assert len(gallery) == 1 and gallery["r1"]["required_only"]
    gaps = result["gaps"]
    assert [g["status"] for g in gaps] == ["HTTPStatusError", "ScreenConflict", "ScreenConflict",
                                           "ScreenConflict", "ScreenNotSelected", "NoInterfacePreview"]
    prompt, _, options, _ = design_dialogue._menu(gallery, {}, [URLS[1]], legacy=False, gaps=gaps)
    assert not options and "已取得截图" in prompt and "布局、内容主次、信息密度" in prompt
    assert "2 项材料或预览未取得" in prompt and "<script>" not in prompt
    gallery["r1"]["preview"]["source_url"] = URLS[1]
    html = design_dialogue.references(None, tmp_path, gallery, {}, gaps)
    assert "已取得截图，布局与需求冲突" in html and "内容主次、信息密度与需求冲突" in html
    assert "页面不可用" in html and "核对后未推荐" in html
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_density_fallback_never_displaces_a_better_view_or_becomes_a_main():
    table = {"a": {"url": URLS[0]}, "b": {"url": URLS[1]}}
    views = {k: {"source": k[0], "image": {"image_artifact": {"hash": k}}} for k in ("a1", "a2", "b1")}
    review = reference_previews.MatchedScreenReview(screens=[
        matched_screen("a1", density="conflict"), matched_screen("b1", density="conflict"),
        matched_screen("a2", layout="partial")], replacement_urls=[])
    result = reference_previews.arrange(reference_previews.select(review, views, table), [])
    assert result["r1"]["preview"] == views["a2"]["image"]
    assert result["r2"]["screen"]["role"] == "detail" and result["r2"]["screen"]["density"] == "conflict"


async def test_delegation_does_not_promote_a_density_conflict(tmp_path, monkeypatch):
    def review(context):
        return reference_previews.MatchedScreenReview(
            screens=[matched_screen("r1-page", density="conflict")], replacement_urls=[])

    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend(URLS[:1])
        assert not context["references"] and not context["reference_choice"]["use"]
        return guided([])

    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "reference", ["auto"], propose, review=review)
    study = await prepare_study(engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(),
                                {"design_candidates": PREVIEWS}, engine.config.load())
    first = engine.store.question(study["design_input"]["receipts"][0]["question"])
    assert "直接按项目需求设计" in first["prompt"] and "局部参考" in pages[0]
    assert calls == [SELECT, "screens", CHOOSE] and study["primary"] == "project"


@pytest.mark.parametrize("stop", ["pause", "pending", "answered"])
async def test_two_frozen_reviews_upgrade_only_before_a_reference_choice(tmp_path, monkeypatch, stop):
    def review(context):
        first = context["allow_replacements"]
        screens = [matched_screen(k, density="conflict", hierarchy="partial", limits="封面下有多行文字")
                   for k in context["reference_views"]]
        if stop == "answered" and first:
            screens[0]["density"] = "match"
        return reference_previews.MatchedScreenReview(screens=screens, replacement_urls=URLS[1:3] if first else [])

    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend(URLS[:1])
        assert schema is reference_plan.ProductPlan
        if stop != "answered":
            assert "信息密度按项目需求调整" in context["reference_choice"]["use"]["r2"]
            assert context["references"]["r2"]["screen"]["role"] == "detail"
        return guided(list(context["references"]))

    answers = {"pause": ["pause", "r2", "accept"], "pending": ["r2", "accept"],
               "answered": ["r1", "accept"]}[stop]
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "reference", answers, propose, review=review)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    original = design_dialogue.Dialogue.choose_reference
    gallery = reference_previews.gallery

    async def old_menu(self, *args, **kwargs):
        saved = engine.store.get(rid, self.key)
        engine.store.checkpoint(rid, self.key, {**saved, "gallery_version": 2})
        await original(self, *args, **{**kwargs, "explain": False})
        raise asyncio.CancelledError

    async def interrupt(q):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(reference_previews, "gallery", lambda *args: gallery(*args, previous=True))
        patch.setattr(design_dialogue.Dialogue, "choose_reference", old_menu)
        if stop == "pending":
            patch.setattr(engine, "question_handler", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args, engine.config.load())
    if stop == "pending":
        [old] = engine.store.pending(rid)
    elif stop == "pause":
        assert "<img " not in pages[0]
    result = await prepare_study(*args, engine.config.load())
    assert not answers and not engine.store.pending(rid) and calls == [SELECT, "screens", "screens", CHOOSE]
    first = engine.store.question(result["design_input"]["receipts"][0]["question"])
    if stop == "answered":
        assert result["primary"] == URLS[0] and len(pages) == 2
        assert [g["status"] for g in result["materials"]["gaps"]] == ["NoInterfacePreview"] * 2
    else:
        assert result["primary"] == URLS[1] and not result["materials"]["gaps"]
        assert "本批只有局部参考" in first["prompt"] and "信息密度需调整" in first["interaction"]["options"][0]["label"]
        assert pages[-2].count("<img ") == 3 and "封面下有多行文字" in pages[-2]
        if stop == "pending":
            assert engine.store.question(old["id"])["superseded"]


def test_only_open_preferences_with_safe_distinct_illustrations():
    targets = reference_plan.open_preferences([], {"navigation", "layout", "media_ratio"}, guided=True)
    assert {"navigation", "layout", "media_ratio"}.isdisjoint(targets)
    assert "radius" in targets
    for target, values in (("theme", ["#001111 #aaaaaa #EEEEEE #dddddd", "url(https://example.org/)"]),
                           ("columns", ["1", "-1"]), ("radius", ["3px", "4px;background:red"]),
                           ("theme", [THEME["options"][0]["value"], THEME["options"][0]["value"].upper()]),
                           ("navigation", ["side", "top"])):
        options = [{"label": str(i), "value": val} for i, val in enumerate(values)]
        with pytest.raises(InvalidStructuredResponse):
            reference_plan.bind(None, {}, guided([], [{**THEME, "target": target, "options": options}]), targets)


@pytest.mark.parametrize("kind,values", [
    ("theme", ["#eeeeee #ffffff #000000 #666666", "#121212 #191919 #eeeeee #cccccc"]),
    ("emphasis", ["#005533 #ffffff", "#0088bb #000000"]),
    ("density", ["4px", "32px"]), ("columns", ["2", "6"]),
    ("radius", ["0px", "18px"]), ("content_width", ["560px", "940px"]),
    ("layout", ["grid", "list"]), ("navigation", ["top", "side"]),
    ("media_ratio", ["4:3", "16:9"]),
])
def test_options_have_distinct_local_illustrations(kind, values):
    issue = {**THEME, "target": kind, "question": "<script>unsafe</script>",
             "options": [{"label": str(i), "value": v} for i, v in enumerate(values)]}
    html = reference_options.question(issue)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert html.count('class="demo"') == 2 and html.count("推荐") == 1
    assert reference_options.illustration(kind, values[0]) != reference_options.illustration(kind, values[1])


async def test_accept_recommendation_once_and_catch_changed_preferences(tmp_path, monkeypatch):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend()
        assert schema is reference_plan.ProductPlan and list(context["references"]) == ["r2"]
        return guided(["r2"], [THEME])

    answers = ["r2", "accept"]
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    study = await prepare_study(*args, engine.config.load())
    assert study == await prepare_study(*args, engine.config.load())
    assert calls == [SELECT, "screens", CHOOSE] and not answers
    assert len(pages) == 2 and "推荐" in pages[1] and "暗色便于查看图片" in pages[1]
    assert pages[1].count("<img ") == 1 and "针对本项目调整" in pages[1]
    assert study["primary"] == URLS[1] and "comparison_views" not in study
    [answer] = study["design_input"]["preferences"]
    assert answer["source"] == "recommended" and answer["value"] == THEME["options"][0]["value"]
    assert len(study["design_input"]["receipts"]) == 2
    for field in ["preference", "summary", "image", "plan"]:
        altered = deepcopy(study)
        if field == "preference":
            altered["design_input"]["preferences"][0]["answer"] = "changed"
        elif field == "summary":
            altered["design_input"]["summary"]["omit"] = "changed"
        elif field == "image":
            altered["materials"]["images"][0]["image_artifact"]["hash"] = "changed"
        else:
            altered["selection"]["plan"]["components"] = "changed"
        with pytest.raises(StateConflict, match="参考方案"):
            design_dialogue.verify(engine.store, rid, altered)


async def test_supporting_reference_and_short_feedback_update_plan_then_resume(tmp_path, monkeypatch):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend()
        refs = list(context["references"])
        if refs == ["r1"]:
            return guided(refs, [THEME])
        assert refs == ["r1", "r2"] and "prior_plan" in context
        assert context["reference_choice"]["primary"] == "r1"
        assert "theme" not in context["open_preferences"]
        assert context["reference_choice"]["prior_preferences"][0]["answer"] == "浅色"
        output = guided(refs)
        if "changes" in context["reference_choice"]:
            output.summary.adjust = context["reference_choice"]["changes"][0]
        return output

    answers = ["r1", "adjust", "1", "add", "r2", "配色和字体", "done", "change", "更简洁", "pause", "accept"]
    engine, rid, work, spec, calls, pages = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    with pytest.raises(asyncio.CancelledError):
        await prepare_study(*args, engine.config.load())
    assert "更简洁" in pages[-1]
    assert "result" not in engine.store.get(rid, keys_for_study(engine, rid)[0])
    study = await prepare_study(*args, engine.config.load())
    assert not answers and calls == [SELECT, "screens", CHOOSE, CHOOSE, CHOOSE]
    assert study["design_input"]["changes"] == ["更简洁"]
    assert study["design_input"]["summary"]["adjust"] == "更简洁"
    assert [r["role"] for r in study["selection"]["references"]] == ["primary", "supporting"]
    assert study["materials"]["source_ids"] == URLS[:2]
    assert URLS[2] not in str(study)


def keys_for_study(engine, rid):
    with engine.store.connect() as db:
        return [k for k in engine.store.checkpoint_keys_db(db, rid, prefix="ui_design/study/") if k.count("/") == 2]


async def test_reselect_drops_old_direction_without_recollecting(tmp_path, monkeypatch):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend()
        assert "prior_plan" not in context
        return guided(list(context["references"]))

    answers = ["r1", "reselect", "r2", "accept"]
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    result = await prepare_study(engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(),
                                 {"design_candidates": PREVIEWS}, engine.config.load())
    assert not answers and calls == [SELECT, "screens", CHOOSE, CHOOSE]
    assert result["primary"] == URLS[1] and URLS[0] not in str(result)


@pytest.mark.parametrize("answered", [False, True])
async def test_existing_gallery_upgrades_only_before_first_answer(tmp_path, monkeypatch, answered):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend()
        assert list(context["references"]) == ["r2"]
        if answered:
            assert schema is reference_plan.ReferencePlan
            return adapt(["r2"])
        assert schema is reference_plan.ProductPlan
        return guided(["r2"])

    answers = ["r2", "accept"] if not answered else ["r2"]
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}
    original = design_dialogue.Dialogue.choose_reference

    async def old_menu(self, *args, **kwargs):
        checkpoint = engine.store.get(rid, self.key)
        engine.store.checkpoint(rid, self.key, {**checkpoint, "gallery_version": 1})
        await original(self, *args, **{**kwargs, "guided": False})
        raise asyncio.CancelledError

    async def interrupt(q):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(design_dialogue.Dialogue, "choose_reference", old_menu)
        if not answered:
            patch.setattr(engine, "question_handler", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args, engine.config.load())
    if not answered:
        [old] = engine.store.pending(rid)
    result = await prepare_study(*args, engine.config.load())
    assert not answers and calls == [SELECT, "screens", CHOOSE]
    assert result["primary"] == URLS[1] and not engine.store.pending(rid)
    assert ("confirmation" in result["design_input"]) != answered
    if not answered:
        assert engine.store.question(old["id"])["superseded"]


async def test_per_question_delegation_is_distinct_from_an_explicit_choice(tmp_path, monkeypatch):
    def propose(schema, context):
        if schema is GuidedNomination:
            return recommend()
        return guided(["r1"], [THEME, {"target": "hierarchy", "question": "优先突出什么？", "reason": "缩短查找时间",
                                      "options": [{"label": "正文", "value": ""}, {"label": "标题", "value": ""}]}])

    answers = ["r1", "adjust", "auto", "1", "accept"]
    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", answers, propose)
    study = await prepare_study(engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(),
                                {"design_candidates": PREVIEWS}, engine.config.load())
    assert not answers and calls == [SELECT, "screens", CHOOSE]
    assert [(item["answer"], item["source"]) for item in study["design_input"]["preferences"]] == [
        ("深色", "delegated"), ("标题", "selected")]
