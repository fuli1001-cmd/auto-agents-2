"""Recover missing design material without losing the shortlist or replaying an old answer."""
from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from .design import CatalogUnavailable, DesignCatalog
from .design_index import RAW
from .design_references import DesignAcquisition, selected_proxy
from .errors import (
    AA2Error,
    DocumentAcquisitionTimeout,
    DocumentAcquisitionUnavailable,
    InvalidStructuredResponse,
    PolicyViolation,
    ResearchDestinationRejected,
    ResearchResolverUnavailable,
)
from .faults import HumanIntervention, StateConflict
from .interaction import choice_spec
from .research_acquisition import failure_observation
from .util import digest
from .visual_design import UIDesign

SCREEN_DIMENSIONS = {"layout": "布局", "hierarchy": "内容主次", "density": "信息密度"}


def label(url):
    if url.startswith("user-image:"):
        return "用户截图 " + url.split(":", 1)[1][:8]
    if url.startswith(RAW) and url.endswith("/DESIGN.md"):
        return url.split("/")[-2]
    try:
        return urlsplit(url).hostname or "公开页面"
    except ValueError:
        return "公开页面"


def gap_message(gap):
    url = gap.get("source", "")
    if url.startswith("https://getdesign.md/") and url.endswith("/design-md"):
        name = url.split("/")[-2] + " 预览"
    else:
        name = label(url) if url else "公开示例"
    status = gap["status"]
    if status == "ScreenConflict":
        fields = "、".join(SCREEN_DIMENSIONS[key] for key in gap["dimensions"])
        reason = f"已取得截图，{fields}与需求冲突。{gap['limits']}"
    elif status == "ScreenNotSelected":
        reason = "已取得截图，核对后未推荐"
    elif "Timeout" in status:
        reason = "获取超时"
    else:
        reason = {"PreviewMissing": "缺少预览入口", "NoInterfacePreview": "缺少可辨认的相关界面",
                  "ResearchDestinationRejected": "目标地址未通过校验",
                  "ResearchResolverUnavailable": "域名解析失败", "DocumentAcquisitionUnavailable": "下载失败",
                  "HTTPStatusError": "页面不可用", "ConnectError": "无法连接"}.get(status, status)
    return f"{name}（{reason}）"


async def missing_choice(engine, rid, key, state, message, *, mandatory, retryable):
    labels, values = [], []
    if retryable:
        labels.append("按当前项目代理设置重新获取缺失材料")
        values.append("retry")
    if not mandatory:
        labels.append("根据项目需求继续原创设计")
        values.append("original")
    elif not retryable:
        labels.append("返回需求澄清，修订指定的参考要求")
        values.append("requirements")
    labels.append("保存进度，暂时退出")
    values.append("pause")
    spec = choice_spec(labels, values)
    spec["pause_on"] = spec["options"][-1]["key"]
    receipt = {}
    binding = digest([key, state, message, spec])
    value = await engine._ask(rid, "design-reference/" + digest(key), message, binding, spec,
                              _receipt_out=receipt)
    if value == "requirements":
        from .engine import Replan

        note = await engine._ask(rid, "prototype-requirements/" + receipt["question"]["id"],
                                 "请填写修改后的设计参考要求", binding)
        raise Replan("clarify", note, diagnostic="prototype_user_feedback")
    return value


async def load_catalog(engine, rid, original, identity):
    """Freeze even an unsuccessful catalog attempt before prompting or suspending."""
    key = "ui_design/catalog/" + digest(identity)
    saved = engine.store.get(rid, key, {"failures": []})
    while "rows" not in saved:
        if saved.get("waiting"):
            decision = await missing_choice(engine, rid, key, saved,
                "设计目录暂时无法获取。请检查网络和项目的设计参考代理设置。", mandatory=False, retryable=True)
            if decision == "original":
                saved["rows"] = None
            saved.pop("waiting")
        else:
            try:
                saved["rows"] = await DesignCatalog.project_candidates(
                    engine.environments.shared, engine.resources, engine.sandbox, rid, original,
                    proxy=selected_proxy(engine.config.load()))
            except (CatalogUnavailable, TimeoutError) as exc:
                saved["failures"].append(type(exc).__name__)
                saved["waiting"] = True
                engine.store.event(rid, "design.reference_unavailable", {"label": "设计目录不可达"})
        engine.store.checkpoint(rid, key, saved)
    return saved["rows"]


def required_urls(nomination, user_texts):
    proposed = set(nomination.catalog_urls + nomination.public_examples)
    if len(proposed) != len(nomination.catalog_urls) + len(nomination.public_examples):
        raise InvalidStructuredResponse("Nominate each visual reference only once")
    required = []
    for item in nomination.required:
        if (item.url not in proposed or item.url in required
                or not any(item.quote in text for text in user_texts)):
            raise InvalidStructuredResponse("A required reference needs a distinct nomination and exact user wording")
        required.append(item.url)
    return required


async def documents(engine, rid, acquisition, nomination, catalog, previous):
    visual = UIDesign(engine.store, engine.artifacts)
    sources, gaps = [], []
    if not set(nomination.catalog_urls) <= catalog.keys():
        raise InvalidStructuredResponse("Visual shortlist contains an unknown catalog document")
    for url in nomination.catalog_urls:
        key = "ui_design/pinned-source/" + digest(url)
        source = engine.store.get(rid, key)
        refused = engine.store.get(rid, key + "/refused")
        if source is not None:
            if visual._source(source) != source or source["url"] != url:
                raise StateConflict("Cached design source differs from its acquisition")
        elif refused or url in previous:
            gaps.append(refused or previous[url])
            continue
        else:
            try:
                source = visual._source(await acquisition.pinned(catalog[url]))
            except (DocumentAcquisitionTimeout, DocumentAcquisitionUnavailable,
                    ResearchResolverUnavailable, ResearchDestinationRejected) as exc:
                gap = {"source": url, "status": type(exc).__name__,
                       "retryable": failure_observation(exc)["automatic"]}
                if not gap["retryable"]:
                    engine.store.checkpoint(rid, key + "/refused", gap)
                gaps.append(gap)
                continue
            if source["url"] != url:
                raise StateConflict("Acquired design source differs from the requested document")
            engine.store.checkpoint(rid, key, source)
        sources.append(source)
    return sources, gaps


async def interaction_guides(engine, rid, acquisition, urls):
    """Optional references never change the visual shortlist or authorize retry of a refusal."""
    guides, gaps = {}, []
    for index, url in enumerate(urls, 1):
        key = "ui_design/interaction-guide/" + digest(url)
        saved = engine.store.get(rid, key)
        if saved is None:
            try:
                saved = await acquisition.interaction_guide(url)
            except (HumanIntervention, PolicyViolation):
                raise
            except (ValueError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
                saved = {"source": url, "status": type(exc).__name__}
            engine.store.checkpoint(rid, key, saved)
        if "status" in saved:
            gaps.append(saved)
        else:
            if saved["url"] != url or not engine.artifacts.read(saved["document"]).strip():
                raise StateConflict("Interaction guide differs from its acquisition")
            guides[f"g{index}"] = saved
    return guides, gaps


async def acquire(engine, rid, acquisition, nomination, choices, baseline, workspace, required, previous=None):
    """Never repeat a successful or denied request during explicit recovery."""
    catalog = {row["url"]: row for row in choices}
    retained = {g["source"]: g for g in (previous or {}).get("gaps", []) if not g.get("retryable")}
    sources, gaps = await documents(engine, rid, acquisition, nomination, catalog, retained)
    images = list((previous or {}).get("images", []))
    for source in sources:
        url = source["url"]
        row = catalog[url]
        if not row.get("entry") or any(i.get("catalog_url") == url for i in images):
            continue
        if row["entry"] in retained:
            gaps.append(retained[row["entry"]])
            continue
        try:
            preview = await acquisition.catalog_preview(row, workspace)
            if preview:
                images.append(preview)
            else:
                gaps.append({"source": row["entry"], "status": "PreviewMissing"})
        except (HumanIntervention, PolicyViolation):
            raise
        except (ValueError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
            gaps.append({"source": row["entry"], "status": type(exc).__name__})

    async def capture_examples(examples):
        for url in dict.fromkeys(examples):
            if (hasattr(nomination, "reference_notes") and url not in required
                    and len(sources) + sum(i["purpose"] == "public page" for i in images) >= 5):
                break
            if any(i["source_url"] == url for i in images):
                continue
            if url in retained:
                gaps.append(retained[url])
                continue
            if (url not in required and not hasattr(nomination, "reference_notes")
                    and any(i["purpose"] == "public page" for i in images)):
                continue
            try:
                await engine._ensure_browser(rid, workspace)
                images.append({**await acquisition.capture(url), "purpose": "public page"})
            except (HumanIntervention, PolicyViolation):
                raise
            except (ValueError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
                gaps.append({"source": url, "status": type(exc).__name__,
                             "retryable": isinstance(exc, (TimeoutError, httpx.TimeoutException))})

    await capture_examples(nomination.public_examples)
    if (not any(i["purpose"] == "public page" for i in images) and nomination.search_terms
            and acquisition.search_url and previous is None):
        try:
            examples = await acquisition.search(nomination.search_terms)
        except (HumanIntervention, PolicyViolation):
            raise
        except (OSError, ValueError, TypeError, KeyError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
            gaps.append({"status": type(exc).__name__, "source": "configured search"})
        else:
            await capture_examples(examples)
    ids = [row["url"] for row in sources] + [
        row["source_url"] for row in images if row["purpose"] == "public page"]
    if baseline or not ids:
        ids.insert(0, "project")
    return {"source_ids": ids, "sources": sources, "images": images, "gaps": gaps}


async def available_materials(engine, rid, key, saved, nomination, required, baseline, work, cfg):
    while "materials" not in saved:
        if "attempt" not in saved:
            attempt = await acquire(engine, rid, DesignAcquisition(engine, rid, cfg), nomination,
                                    saved["catalog"], baseline, work, required, saved.get("retry_materials"))
            saved["attempt"] = attempt
            engine.store.checkpoint(rid, key, saved)
        attempt = saved["attempt"]
        missing = set(required).difference(attempt["source_ids"])
        no_documents = nomination.catalog_urls and not attempt["sources"]
        no_examples = nomination.public_examples and attempt["source_ids"] == ["project"] and not baseline
        if missing or (not required and not hasattr(nomination, "reference_notes") and (no_documents or no_examples)):
            blocked = missing or set(nomination.catalog_urls or nomination.public_examples)
            issues = [g for g in attempt["gaps"] if g["source"] in blocked]
            details = "、".join(gap_message(g) for g in issues)
            reason = "指定的设计参考未能获取" if missing else "候选设计参考均未能获取"
            retryable = {g["source"] for g in issues if g.get("retryable")}
            decision = await missing_choice(engine, rid, key, saved, reason + "。" + details,
                mandatory=bool(missing), retryable=missing <= retryable if missing else bool(retryable))
            saved.setdefault("attempts", []).append({"gaps": attempt["gaps"], "decision": decision})
            if decision == "retry":
                saved["retry_materials"] = saved.pop("attempt")
                engine.store.checkpoint(rid, key, saved)
                cfg = engine.config.load()
                continue
            attempt = {**attempt, "source_ids": ["project"], "original_requested": True}
        saved["materials"] = attempt
        saved.pop("attempt")
        saved.pop("retry_materials", None)
        engine.store.checkpoint(rid, key, saved)
    return saved["materials"]
