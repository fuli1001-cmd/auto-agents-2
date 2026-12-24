"""Bounded reference discovery and recovery at the search/acquisition boundary."""
import asyncio
from types import SimpleNamespace

import pytest
from test_browser import browser_cache as browser_cache
from test_design_modes import PREVIEWS, URLS, assessed_screen, fixture, guided, recommend

from auto_agents_2 import reference_previews as screens
from auto_agents_2 import visual_study
from auto_agents_2.design_direction import CHOOSE
from auto_agents_2.util import digest
from auto_agents_2.visual_study import SELECT, GuidedNomination, prepare_study


async def test_refill_after_deduplication_survives_interrupted_acquisition(tmp_path, monkeypatch):
    def review(ctx):
        if ctx["earlier_families"]:
            assert set(ctx["source_urls"].values()) == {URLS[3]}
            return screens.AssessmentReview(screens=[assessed_screen("r1-page", family="list")])
        return screens.AssessmentReview(screens=[
            assessed_screen("r1-page", family="grid"), assessed_screen("r2-page", family=" GRID "),
            assessed_screen("r3-page", family="stack")])

    def refill(ctx):
        assert ctx["accepted_families"] == ["grid", "stack"]
        assert set(ctx["already_tried"]) == set(URLS[:3])
        assert all(row["url"] not in URLS[:3] for row in ctx["reference_catalog"])
        return [URLS[0], URLS[3], URLS[3]]

    def propose(schema, ctx):
        if schema is GuidedNomination:
            return recommend()
        assert ctx["references"]["r3"]["url"] == URLS[3]
        return guided(["r3"])

    engine, rid, work, spec, calls, _ = fixture(tmp_path, monkeypatch, "reference", ["r3", "accept"],
                                               propose, review=review, refill=refill)
    args = engine, rid, work, engine.store.get(rid, "baseline"), spec.model_dump(), {"design_candidates": PREVIEWS}

    async def interrupt(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(visual_study, "acquire", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await prepare_study(*args, engine.config.load())
    assert calls == [SELECT, "screens", "refill"]
    result = await prepare_study(*args, engine.config.load())
    assert result["primary"] == URLS[3]
    assert calls == [SELECT, "screens", "refill", "screens", CHOOSE]


async def test_disallowed_refill_never_requests_search(tmp_path, monkeypatch):
    engine, rid, work, _, calls, _ = fixture(tmp_path, monkeypatch, "reference", [], None)
    batches, _, urls = await visual_study.screen_batches(
        engine, rid, work, engine.store.get(rid, "baseline"), "ui_design/study/" + digest("no-search"),
        None, {"r1": {"url": URLS[0]}}, {"gaps": []}, recommend(URLS[:1]), [], PREVIEWS, [],
        allow_replacements=False, constraints={})
    assert not calls and not urls and not batches[0][0].screens


async def test_later_clear_illustration_displaces_small_preview_without_changing_manual_order(tmp_path, browser_cache):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        chrome = await pw.chromium.launch()
        page = await chrome.new_page()
        await page.set_content("<nav>Library</nav><h1>Projects</h1>")
        images = []
        for w, h in [(500, 260), (1000, 280), (720, 500), (1280, 800)]:
            await page.set_viewport_size({"width": w, "height": h})
            images.append(await page.screenshot())
        await chrome.close()

    async def illustrations(_):
        for i, png in enumerate(images):
            address = f"https://example.org/{i}.png"
            yield address, (address, "image/png", png)

    async def ensure(*_):
        pass

    written = []

    def put(raw, kind):
        written.append(kind)
        return {"hash": digest(raw)}

    artifacts = SimpleNamespace(root=tmp_path, put=put)
    engine = SimpleNamespace(artifacts=artifacts, _ensure_browser=ensure)
    acquisition = SimpleNamespace(engine=engine, rid="run", illustrations=illustrations)
    image = {"purpose": "public page", "source_url": "https://example.org/guide"}
    views = await screens.collect(acquisition, tmp_path, {"r1": {"preview": image}})
    assert views["r1-image1"]["image"]["image_hash"] == digest(images[3])
    assert len(views) == 4 and written == ["design-reference-image"] * 3
    manual = await screens.illustrations(acquisition, tmp_path, image)
    assert [item["image_hash"] for item in manual] == [digest(raw) for raw in images[:3]]
