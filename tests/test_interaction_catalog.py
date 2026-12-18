"""The controller can locate workflow evidence without a model supplying a URL."""
import asyncio
import json
from copy import deepcopy

import pytest
from test_candidate_prototype import setup

from auto_agents_2 import interaction_catalog as catalog
from auto_agents_2 import interaction_design as ix
from auto_agents_2.design_direction import CHOOSE, Decision
from auto_agents_2.design_references import DesignAcquisition
from auto_agents_2.errors import InvalidStructuredResponse, ResearchDestinationRejected
from auto_agents_2.faults import StateConflict
from auto_agents_2.prototype_versions import PrototypeGallery
from auto_agents_2.research import public_url
from auto_agents_2.visual_study import SELECT, Nomination, prepare_study

QUOTE = "A short creation flow can preserve the surrounding task."
TASK = ix.Task(scenario="创建作品", origin="user:original", constraint="同一表单预估和确认", prescribed_quote="")
CHOICE = ix.Choice(options=[
    ix.Option(desktop="弹窗", mobile="全屏", tradeoff="独立滚动"),
    ix.Option(desktop="页内展开", mobile="页内展开", tradeoff="列表下移")],
    rationale="保留列表位置", evidence=[ix.Citation(source="g1", quote=QUOTE, applicability="仅作参考")],
    verification=["验证列表位置"], gap="", trial=False)


def test_bilingual_local_lookup_and_limits():
    data = catalog.snapshot()
    entries = data["entries"]
    assert len(entries) == len({row["url"] for row in entries.values()}) == len(catalog._ENTRIES)
    assert len({row["category"] for row in entries.values()}) == 6
    for row in entries.values():
        assert row["url"].startswith("https://")
        public_url(row["url"])
    for activity, expected in [
        ("点击创建作品", "create"), ("创建作品的页内展开", "inline"), ("返回修改", "edit"),
        ("展开抽屉", "drawer"), ("切换选项卡", "tabs"), ("批量删除", "delete"),
        ("Task progress", "progress"), ("MODAL_dialog", "dialog-focus"),
        ("键盘切换焦点", "keyboard"), ("undo", "undo"), ("Material Dialog", "material"),
        ("React Aria Modal", "react-aria"), ("Ant Design Drawer", "ant-drawer"),
    ]:
        task = TASK.model_copy(update={"scenario": activity})
        lookup, urls = catalog.lookup(data, [task], [], set())
        assert expected in lookup["matches"]["i1"]
        assert entries[expected]["url"] in urls
        assert len(urls) <= 2
    tasks = [TASK.model_copy(update={"scenario": t}) for t in
             ("创建作品", "弹窗", "删除", "键盘", "切换选项卡", "进度")]
    lookup, urls = catalog.lookup(data, tasks, [], set())
    assert len(urls) == data["limit"]
    assert [c["key"] for c in lookup["candidates"].values()] == [
        "create", "dialog", "delete", "keyboard", "tabs", "progress"]
    assert catalog.lookup(json.loads(json.dumps(data, sort_keys=True)), tasks, [], set()) == (lookup, urls)
    fixed = TASK.model_copy(update={"prescribed_quote": "用户已指定方式"})
    unrelated = TASK.model_copy(update={"scenario": "stable platform", "constraint": "no matching topic"})
    assert not catalog.lookup(data, [fixed, unrelated], [], set())[1]


def test_aliases_deduplication_and_origin_checks():
    data = catalog.snapshot()
    create = data["entries"]["create"]["url"]
    drawer = data["entries"]["drawer"]["url"]
    lookup, urls = catalog.lookup(data, [TASK, TASK], ["catalog:drawer"], set())
    assert urls == [drawer, create] and lookup["candidates"]["g1"]["tasks"] == ["i1", "i2"]
    assert catalog.lookup(data, [TASK], ["catalog:drawer"], {drawer})[1] == [create]
    for refs in (["catalog:missing"], ["catalog:drawer", drawer]):
        with pytest.raises(InvalidStructuredResponse):
            catalog.resolve(data, refs)
    data["entries"]["create"]["url"] = drawer
    with pytest.raises(StateConflict):
        catalog.index(data)


def test_catalog_metadata_is_not_evidence_and_other_sources_need_explanation(tmp_path, monkeypatch):
    engine, *_ = setup(tmp_path, monkeypatch)
    lookup, _ = catalog.lookup(catalog.snapshot(), [TASK], [], set())
    docs = {key: {"document": engine.artifacts.put(QUOTE, "research_extracted")} for key in ("g1", "r1")}
    def bind(choice):
        return ix.bind_choices(engine.artifacts, [TASK], [choice], docs, lookup)

    with pytest.raises(InvalidStructuredResponse, match="citation"):
        bind(CHOICE.model_copy(update={"evidence": [ix.Citation(
            source="g1", quote=lookup["candidates"]["g1"]["title"], applicability="Title only")]}))
    other = deepcopy(CHOICE)
    other.evidence[0].source = "r1"
    with pytest.raises(InvalidStructuredResponse, match="matched guidance"):
        bind(other)
    other.gap = "This application needs a longer form."
    assert bind(other)["i1"]["gap"] == other.gap
    assert bind(CHOICE)["i1"]["evidence"][0]["source"] == "g1"


@pytest.mark.parametrize("original", [False, True])
async def test_study_fetches_only_matches_and_resumes_frozen_selection(tmp_path, monkeypatch, original):
    engine, rid, work, spec, author, _ = setup(tmp_path, monkeypatch)
    engine.store.checkpoint(rid, "capture", {"artifact": engine.artifacts.put("创建作品", "requirements")})
    base = engine.store.get(rid, "baseline")
    entries = catalog.snapshot()["entries"]
    calls, network = [], []
    frozen = catalog.snapshot()

    async def fetch(self, url):
        network.append(url)
        if url == entries["drawer"]["url"]:
            raise ResearchDestinationRejected("example.test")
        return url, "text/html", f"<section>{QUOTE}</section>".encode()

    async def invoke(stage, context, schema, source, run_id, operation, fresh=False, *, access=None):
        calls.append(access.purpose)
        writer = engine.authoring.candidates.record(access.candidate)["writer"]["attempt"]
        engine.store.checkpoint(rid, "candidate-cleanup/" + writer, {"version": 1, "status": "cleaned",
                                "attempt": writer, "supervisor": "fixture", "lease": access.lease})
        if access.purpose == SELECT:
            if original:
                assert "interaction_catalog" not in context
            else:
                assert context["interaction_catalog"] == catalog.index(frozen)
            return Nomination(explore=False, reason="创建是主流程", key_page="创建作品", catalog_urls=[],
                              public_examples=[], search_terms="", interaction_tasks=[TASK])
        assert access.purpose == CHOOSE
        choice = deepcopy(CHOICE)
        if original:
            assert "interaction_lookup" not in context and not context["interaction_sources"]
            choice.evidence = []
            choice.gap = "按用户要求原创"
        else:
            assert context["interaction_lookup"]["hash"] == frozen["hash"]
            assert set(context["interaction_sources"]) == {"g1"}
            assert context["interaction_gaps"][0]["source"] == entries["drawer"]["url"]
        return Decision(comparisons=[], directions=[], interaction_decisions=[choice])

    monkeypatch.setattr(DesignAcquisition, "fetch", fetch)
    monkeypatch.setattr(author, "invoke", invoke)
    args = engine, rid, work, base, spec.model_dump(), {"design_catalog_unavailable": original}, engine.config.load()
    if not original:
        async def interrupted(*_):
            raise asyncio.CancelledError

        with monkeypatch.context() as interrupted_dispatch:
            interrupted_dispatch.setattr("auto_agents_2.visual_study.interaction_guides", interrupted)
            with pytest.raises(asyncio.CancelledError):
                await prepare_study(*args)
        assert calls == [SELECT] and not network
        monkeypatch.setattr(catalog, "lookup", lambda *_: pytest.fail("Do not relabel a pending guide plan"))
    monkeypatch.setattr(catalog, "snapshot", lambda: pytest.fail("A resumed study must use its frozen input"))
    result = await prepare_study(*args)
    assert await prepare_study(*args) == result
    assert calls == [SELECT, CHOOSE]
    assert network == ([] if original else [entries["create"]["url"], entries["drawer"]["url"]])
    ref = engine.artifacts.put(result, "design-study")
    with PrototypeGallery(engine) as gallery:
        gallery.root = tmp_path
        html = gallery.reference_details({"visual_study": ref, "spec": {"contracts": {"visual_study": ref["hash"]}}})
        if original:
            assert "交互参考目录" not in html
        else:
            assert "Carbon v10 · Create flows" in html and "Fluent 2 · Drawer（未取得正文）" in html
            assert html.count("匹配场景 · 创建作品") == 2
            assert QUOTE in html and "未取得的交互参考" in html
