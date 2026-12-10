"""Project-bound source nomination, two key-page compositions and independent selection."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field

from .candidate_workspace import (
    CandidateSpec,
    WorkspaceAccess,
    canonical,
    execution_scope,
    source_identity_scope,
)
from .design import inspect_prototype
from .design_references import DesignAcquisition, catalog_descriptions
from .errors import AA2Error
from .faults import HumanIntervention, StateConflict
from .models import Record, SourceEvidence, WorkspaceMetadata
from .progress import observe_activity
from .util import digest

SELECT = "visual_nomination"
DRAW = "visual_compositions"
COMPARE = "visual_comparison"
DIRECTION = (
    "Use one visual direction across the project. In DESIGN.md when in scope, record the first thing users "
    "should see, layout proportions, type roles, density, spacing, core color values and component states. "
    "Identify concrete inherited values and explain adaptations for brand, language and legibility. "
    "Develop one complete prototype from the chosen direction. Render original "
    "project content. Public reference images and URLs belong in the prototype explanation only. Only "
    "selected pinned catalog documents belong in structured design_selection. External inspiration adds "
    "no features or acceptance criteria. Explain how the prototype applies the chosen direction."
)


class Nomination(WorkspaceMetadata):
    explore: bool = Field(description="True for unresolved visual style or requested design exploration.")
    reason: str = Field(min_length=1)
    key_page: str = Field(min_length=1)
    catalog_urls: list[str] = Field(
        max_length=3, description="Ordered shortlist of suitable supplied catalog URLs."
    )
    public_examples: list[str] = Field(
        max_length=2, description="Public official demo or documentation pages for layout gaps."
    )
    search_terms: str = Field(
        max_length=120, description="Generic public page type and task only; empty if unnecessary."
    )


class Compositions(WorkspaceMetadata):
    primary: str = Field(description="One exact source ID from the supplied available directions.")
    fixture: str = Field(min_length=1, description="Content, assets and state shared by both compositions.")
    difference: str = Field(
        min_length=1, description="Concrete differences in hierarchy, proportion, spacing or density."
    )


class Comparison(Record):
    winner: Literal["a", "b", "revise"]
    observations: str = Field(
        min_length=1, description="Contrast both desktop and mobile compositions using visible content."
    )
    tradeoff: str = Field(min_length=1)


def baseline_required(common):
    return bool(
        common.get("design_baseline")
        and (common["specification"].get("visual_brief") or {}).get("design_update") == "unchanged"
    )


def material_view(materials):
    """Pass the verified text once as a mounted artifact; retain full acquisition receipts in Store."""
    return {
        **materials,
        "sources": [
            {"url": row["url"], "document": row["retrieval"]["artifact"]} for row in materials["sources"]
        ],
    }


def owner_slot(spec):
    return spec["operation"] + "/owner"


async def _author(engine, rid, base, operation, purpose, paths, request):
    spec = CandidateSpec.for_run(
        engine.store,
        run=rid,
        operation=operation,
        stage="prototype",
        purpose=purpose,
        generation=1,
        allowed_paths=paths,
        sensitive_paths=engine.config.load().sensitive_paths,
        contracts={"visual_study": digest(request), "authority": digest(engine.authority.identity(rid))},
    )
    slot = owner_slot(spec.model_dump())
    owner = {
        "spec": spec.model_dump(),
        "request": request,
        "authority_sources": engine.authority.identity(rid),
    }
    previous = engine.store.get(rid, slot)
    if previous is None:
        engine.store.checkpoint(rid, slot, owner)
    elif previous != owner:
        raise StateConflict("Visual author input changed during a frozen operation")
    return await engine.authoring.generate(spec, base, request)


async def _materials(engine, rid, acquisition, nomination, choices, baseline, workspace):
    from .errors import (
        DocumentAcquisitionTimeout,
        DocumentAcquisitionUnavailable,
        ResearchDestinationRejected,
        ResearchResolverUnavailable,
    )

    sources, images, gaps = [], [], []
    urls = {row["url"]: row for row in choices}
    if not set(nomination.catalog_urls) <= urls.keys():
        raise AA2Error("Visual shortlist contains an unknown catalog document")
    for url in dict.fromkeys(nomination.catalog_urls):
        try:
            from .visual_design import UIDesign

            cache_key = "ui_design/pinned-source/" + digest(url)
            source = engine.store.get(rid, cache_key)
            if source is None:
                [source] = await acquisition.service.verify(
                    [SourceEvidence(url=url, claim="Candidate visual reference")]
                )
                source = UIDesign(engine.store, engine.artifacts)._source(source)
                engine.store.checkpoint(rid, cache_key, source)
            elif UIDesign(engine.store, engine.artifacts)._source(source) != source or source["url"] != url:
                raise StateConflict("Cached design source differs from its acquisition")
        except (
            DocumentAcquisitionTimeout,
            DocumentAcquisitionUnavailable,
            ResearchResolverUnavailable,
            ResearchDestinationRejected,
        ) as exc:
            gaps.append({"source": url, "status": type(exc).__name__})
            continue
        sources.append(source)
    for source in sources:
        entry = urls[source["url"]].get("entry")
        if entry:
            try:
                page_url, _, raw = await acquisition.fetch(entry)
                from .design_references import StaticPage

                page = StaticPage(page_url)
                page.feed(raw.decode("utf-8", errors="replace"))
                preview = next((link for link in page.links if "/preview" in link), None)
                if preview:
                    await engine._ensure_browser(rid, workspace)
                    images.append(
                        {
                            **await acquisition.capture(preview),
                            "purpose": "style preview",
                            "catalog_url": source["url"],
                        }
                    )
            except HumanIntervention:
                raise
            except (httpx.HTTPError, TimeoutError, AA2Error) as exc:
                gaps.append({"source": entry, "status": type(exc).__name__})

    async def capture_examples(examples):
        for url in dict.fromkeys(examples):
            try:
                await engine._ensure_browser(rid, workspace)
                images.append({**await acquisition.capture(url), "purpose": "public page"})
                return True
            except HumanIntervention:
                raise
            except (ValueError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
                gaps.append({"source_hash": digest(url), "status": type(exc).__name__})
        return False

    found = await capture_examples(nomination.public_examples)
    if not found and nomination.search_terms and acquisition.search_url:
        try:
            examples = await acquisition.search(nomination.search_terms)
        except (OSError, ValueError, TypeError, KeyError, httpx.HTTPError, TimeoutError, AA2Error) as exc:
            gaps.append({"status": type(exc).__name__, "source": "configured search"})
        else:
            await capture_examples(examples)
    ids = [row["url"] for row in sources] + [
        row["source_url"] for row in images if row["purpose"] == "public page"
    ]
    if baseline or not ids:
        ids.insert(0, "project")
    return {"source_ids": ids, "sources": sources, "images": images, "gaps": gaps}


async def prepare_study(engine, rid, work, base, specification, request, cfg, *, compare=False):
    baseline = request.get("design_baseline", "")
    choices = request.get("design_candidates", [])
    authority = engine.authority.identity(rid)
    key = "ui_design/study/" + digest(
        [2, base, specification, authority, choices, baseline, request.get("prototype_version"), request.get("feedback"), compare]
    )
    store = engine.store
    saved = store.get(rid, key, {})
    if saved.get("result"):
        return engine.artifacts.json(saved["result"])
    common = {
        "specification": specification,
        "design_baseline": baseline,
        "project": request.get("project", {}),
        "feedback": request.get("feedback"),
        **({"prototype_version": request["prototype_version"]} if request.get("prototype_version") else {}),
    }
    if not saved and baseline_required(common):
        result = {
            "version": 2,
            "primary": "project",
            "reason": "Retain the existing project design as specified.",
            "materials": {"source_ids": ["project"], "sources": [], "images": [], "gaps": []},
            "instruction": DIRECTION,
        }
        store.checkpoint(rid, key, {"result": engine.artifacts.put(result, "design-study")})
        return result
    acquisition = DesignAcquisition(engine, rid, cfg)
    if cfg.design_reference_use_proxy and not cfg.download_proxy_url:
        store.event(rid, "design.network", {"label": "代理地址为空，本次直连"})
    if "catalog" not in saved:
        markdown = ""
        if choices:
            readme = choices[0]["url"].split("/design-md/")[0] + "/README.md"
            try:
                _, _, data = await acquisition.fetch(readme)
                markdown = data.decode()
            except HumanIntervention:
                raise
            except (ValueError, AA2Error, httpx.HTTPError, TimeoutError) as exc:
                saved["catalog_description_gap"] = type(exc).__name__
        saved["catalog"] = catalog_descriptions(markdown, choices)
        store.checkpoint(rid, key, saved)
    with observe_activity(store, rid, "选择视觉参考"):
        if "nomination" not in saved:
            outcome = await _author(
                engine,
                rid,
                base,
                key + "/select",
                SELECT,
                ["design/prototypes/aa2-study/selection.md"],
                {
                    **common,
                    "reference_catalog": saved["catalog"],
                    "instruction": "Inspect project styles/assets, audience, main task, page type and desired density. Nominate "
                    "up to three catalog entries; explain fit, select a representative page. Reuse established "
                    "visual identity for local edits. Explore for new ambiguous style or explicit redesign. "
                    "Supply public references only for concrete gaps. Return metadata; no file edits needed. " + (
                        "" if compare else "Choose a direction for one complete prototype. When supplied, use the "
                        "user direction in prototype_version.feedback. Explain your choice of reference."),
                },
            )
            nomination_ref = outcome.candidate_ref
            candidates = engine.authoring.candidates
            record = candidates.record(nomination_ref)
            with source_identity_scope(
                nomination_ref, record["spec"]["sensitive_paths"], record["placeholders"]
            ):
                if record["status"] == "AUTHOR_SEALED":
                    candidates.precheck(nomination_ref)
            seal = candidates.verify_seal(nomination_ref, nomination_ref.seal)
            assets = {}
            size = 0
            for name, entry in sorted(seal.entries.items()):
                suffix = Path(name).suffix.lower()
                if (
                    entry.get("kind") != "file"
                    or suffix not in {".png", ".jpg", ".jpeg", ".webp"}
                    or any(part.startswith(".") for part in Path(name).parts)
                ):
                    continue
                obj = entry["object"]
                if obj["bytes"] <= 0 or obj["bytes"] > 4 * 1024**2 or size + obj["bytes"] > 12 * 1024**2:
                    continue
                filename = "assets/" + obj["hash"] + suffix
                assets[filename] = {"original_path": name, "object": obj}
                size += obj["bytes"]
                if len(assets) == 12:
                    break
            saved["project_assets"] = assets
            saved["nomination"] = outcome.metadata.model_dump()
            store.checkpoint(rid, key, saved)
        nomination = Nomination.model_validate(saved["nomination"])
        if "materials" not in saved:
            saved["materials"] = await _materials(
                engine, rid, acquisition, nomination, saved["catalog"], baseline, work
            )
            store.checkpoint(rid, key, saved)
    materials = saved["materials"]
    result = {
        "version": 2,
        "nomination": saved["nomination"],
        "primary": materials["source_ids"][0],
        "materials": materials,
        "instruction": DIRECTION,
    }
    if compare and nomination.explore and not baseline_required(common):
        result.update(await compositions(engine, rid, work, base, key, common, nomination,
                                         materials, saved.get("project_assets", {})))
    if engine.authority.identity(rid) != authority:
        raise StateConflict("Visual study authority changed before completion")
    saved["result"] = engine.artifacts.put(result, "design-study")
    store.checkpoint(rid, key, saved)
    return result


def materialize_pages(artifacts, preview, paths, entries, assets):
    """Mirror only the sealed pages and admitted media, preserving project-relative resource URLs."""
    parent = Path(canonical(paths[0])).parent
    for name in paths:
        destination = preview / canonical(name)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(artifacts.bytes(entries[name]["object"]))
    for alias, asset in assets.items():
        data = artifacts.bytes(asset["object"])
        for relative in (parent / canonical(alias), Path(canonical(asset["original_path"]))):
            destination = preview / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)


async def compositions(engine, rid, work, base, key, common, nomination, materials, project_assets):
    from .candidate_workspace import CandidateRef
    from .engine import Replan

    candidates = engine.authoring.candidates
    directory = "design/prototypes/aa2-study/" + key.rsplit("/", 1)[1][:16]
    paths = [directory + "/" + label + ".html" for label in ("a", "b")]
    if any((work / path).exists() for path in paths):
        raise StateConflict("Visual study paths overlap project source")
    feedback = ""
    for iteration in range(2):
        op = key + "/draw/" + str(iteration)
        request = {
            **common,
            "project_image_paths": {k: v["original_path"] for k, v in project_assets.items()},
            "reference_materials": material_view(materials),
            "key_page": nomination.key_page,
            "feedback_from_comparison": feedback,
            "instruction": "Write two self-contained static HTML key pages at the supplied paths in one call. Use "
            "identical content, assets, time, state, core palette and type roles from ONE primary source. "
            "Use the supplied assets/ paths for existing project images. Vary composition, hierarchy, proportions or density substantially. No external resources.",
        }
        record = engine.store.get(rid, op, {})
        with observe_activity(engine.store, rid, "生成并渲染两张关键页样稿"):
            if "candidate" not in record:
                outcome = await _author(engine, rid, base, op, DRAW, paths, request)
                record = {
                    "candidate": outcome.candidate_ref.model_dump(),
                    "metadata": outcome.metadata.model_dump(),
                }
                engine.store.checkpoint(rid, op, record)
            ref = CandidateRef.model_validate(record["candidate"])
            metadata = Compositions.model_validate(record["metadata"])
            if metadata.primary not in materials["source_ids"] or (
                baseline_required(common) and metadata.primary != "project"
            ):
                raise Replan("prototype", "Select one supplied primary visual reference")
            data = candidates.record(ref)
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                seal = candidates.verify_seal(ref, ref.seal)
                if not all(path in seal.entries for path in paths):
                    raise Replan("prototype", "Supply both requested composition pages")
                if data["status"] == "AUTHOR_SEALED":
                    candidates.precheck(ref)
                if candidates.record(ref)["status"] == "PRECHECKED":
                    await engine.authoring.review_protection(ref, request)
                if "views" not in record:
                    binding = candidates.execution_binding(ref, [])
                    with (
                        execution_scope(binding, candidates),
                        engine.resources.temporary("visual-study") as scratch,
                    ):
                        await engine._ensure_browser(rid, Path(ref.source))
                        preview = scratch / "pages"
                        materialize_pages(engine.artifacts, preview, paths, seal.entries, project_assets)
                        rows = await inspect_prototype(preview, scratch / "images", [])
                        for row in rows:
                            if row["page"] not in paths:
                                raise StateConflict("Visual study browser observed an unexpected page")
                            row["page"] = Path(row["page"]).name
                        record["views"] = engine._archive_visuals(rows)
                    candidates.verify_seal(ref, ref.seal)
                    engine.store.checkpoint(rid, op, record)
        compare = op + "/compare"
        with observe_activity(engine.store, rid, "比较桌面与手机样稿"):
            if "choice" not in record:
                views = record["views"]
                if {
                    (v["page"], v["viewport"])
                    for v in views
                    if v["status"] == 200 and not v["errors"] and v.get("image_artifact")
                } != {(p, w) for p in ("a.html", "b.html") for w in (1440, 390)}:
                    raise Replan(
                        "prototype", "Both visual compositions need verified desktop and mobile views"
                    )
                query = {
                    "study_views": views,
                    "directions": material_view(materials),
                    "brief": common["specification"],
                    "composition": metadata.model_dump(),
                    "instruction": "Inspect the actual desktop and mobile "
                    "images. Select the composition with stronger hierarchy, fit and responsive behavior. "
                    "Use revise when the fixture differs or only colors/copy change. Explain the tradeoff.",
                }
                producer = {
                    "candidate": ref.model_dump(),
                    "request": query,
                    "authority_sources": engine.authority.identity(rid),
                }
                engine.store.checkpoint(rid, compare + "/owner", producer)
                with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                    answer = await engine._invoke(
                        "review",
                        query,
                        Comparison,
                        Path(ref.source),
                        rid,
                        compare,
                        fresh=True,
                        interactive_retry=False,
                        workspace_access=WorkspaceAccess(
                            purpose=COMPARE, mode="read_only", candidate=ref, input_seal=ref.seal
                        ),
                    )
                record["choice"] = answer.model_dump()
                engine.store.checkpoint(rid, op, record)
        choice = Comparison.model_validate(record["choice"])
        if choice.winner != "revise":
            winner = choice.winner + ".html"
            return {
                "primary": metadata.primary,
                "composition_choice": choice.model_dump(),
                "project_assets": project_assets,
                "winning_source": seal.entries[directory + "/" + winner]["object"],
                "winning_source_path": directory + "/" + winner,
                "winning_views": [v for v in record["views"] if v["page"] == winner],
            }
        feedback = choice.observations + " " + choice.tradeoff
    raise Replan("prototype", "Visual compositions need correction: " + feedback)
