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
from .design_availability import available_materials, required_urls
from .design_direction import (
    CHOOSE,
    PAIR,
    SELECT_INSTRUCTION,
    NamedReference,
    PairedPages,
    bind_decision,
    source_table,
)
from .design_references import DesignAcquisition, catalog_descriptions
from .errors import AA2Error, InvalidStructuredResponse, PolicyViolation
from .faults import HumanIntervention, StateConflict
from .models import Record, WorkspaceMetadata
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
        max_length=5, description="Shortlist of up to five supplied catalog URLs, without a final selection."
    )
    required: list[NamedReference] = Field(default_factory=list, max_length=3,
        description="Only explicitly required references from user_inputs. Include them in the shortlist or examples.")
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


async def _judgment(engine, rid, base, operation, purpose, filename, request, validate):
    """Allow one correction of a sealed proposal, never replay a refused operation."""
    from .engine import Replan

    candidates = engine.authoring.candidates
    for attempt in range(2):
        op = operation if not attempt else operation + "/correction"
        outcome = await _author(engine, rid, base, op, purpose, ["design/prototypes/aa2-study/" + filename], request)
        ref = outcome.candidate_ref
        record = candidates.record(ref)
        with source_identity_scope(ref, record["spec"]["sensitive_paths"], record["placeholders"]):
            if record["status"] == "AUTHOR_SEALED":
                candidates.precheck(ref)
            seal = candidates.verify_seal(ref, ref.seal)
        try:
            return validate(outcome.metadata), seal
        except InvalidStructuredResponse as exc:
            if attempt:
                raise Replan("prototype", str(exc)) from exc
            request = {**request, "rejected_proposal": outcome.metadata.model_dump(),
                       "correction": str(exc) + ". Return a complete corrected proposal for the same inputs."}


async def prepare_study(engine, rid, work, base, specification, request, cfg, *, compare=False):
    baseline = request.get("design_baseline", "")
    choices = request.get("design_candidates", [])
    no_catalog = request.get("design_catalog_unavailable", False)
    authority = engine.authority.identity(rid)
    key = "ui_design/study/" + digest(
        [2, base, specification, authority, None if no_catalog else choices, baseline,
         request.get("prototype_version"), request.get("feedback"), compare]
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
    from .prototype_contract import source_context
    source = source_context(store, engine.artifacts, rid)["prototype_requirement_source"]
    user_texts = [source.get("raw_requirements", ""), *(a["answer"] for a in source.get("submitted_answers", [])),
                  (request.get("prototype_version") or {}).get("feedback", "")]
    acquisition = DesignAcquisition(engine, rid, cfg)
    if cfg.design_reference_use_proxy and not cfg.download_proxy_url:
        store.event(rid, "design.network", {"label": "代理地址为空，本次直连"})
    if "catalog" not in saved:
        markdown = ""
        if choices and not any(r.get("pinned_document") for r in choices):
            readme = choices[0]["url"].split("/design-md/")[0] + "/README.md"
            try:
                _, _, data = await acquisition.fetch(readme)
                markdown = data.decode()
            except (HumanIntervention, PolicyViolation):
                raise
            except (ValueError, AA2Error, httpx.HTTPError, TimeoutError) as exc:
                saved["catalog_description_gap"] = type(exc).__name__
        saved["catalog"] = catalog_descriptions(markdown, choices)
        store.checkpoint(rid, key, saved)
    with observe_activity(store, rid, "选择视觉参考"):
        if "nomination" not in saved:
            previous = store.get(rid, key + "/select/owner")
            def check_shortlist(value):
                if not set(value.catalog_urls) <= {item["url"] for item in saved["catalog"]}:
                    raise InvalidStructuredResponse("Visual shortlist contains an unknown catalog document")
                required_urls(value, user_texts)
                return value.model_dump()

            shortlist, seal = await _judgment(
                engine, rid, base, key + "/select", SELECT, "selection.md",
                previous["request"] if previous else {
                    **common,
                    "reference_catalog": [{k: v for k, v in row.items() if k not in {"pinned_document", "revision"}}
                                          for row in saved["catalog"]],
                    **({"catalog_gap": "The user elected original design after a catalog outage. Supply only "
                        "explicitly required public examples, no optional discovery."} if no_catalog else {}),
                    "user_inputs": [text for text in user_texts if text],
                    "instruction": "Inspect project styles/assets, audience, main task, page type and desired density. Nominate "
                    "three to five distinct catalog entries where suitable and available. Treat profile keywords "
                    "as search hints only. Identify a representative page and explain the shortlist. No final "
                    "ranking until the full documents have been acquired. Preserve an established style for local "
                    "edits. Explore for new ambiguous styles or explicit redesign. Respect user_inputs including "
                    "prototype_version.feedback. Include every explicitly required site in required with an exact "
                    "user quote. Use a public example for an explicitly required site outside the catalog or a "
                    "specific layout gap only. Return metadata only. No edits.",
                }, check_shortlist,
            )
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
            saved["nomination"] = shortlist
            store.checkpoint(rid, key, saved)
        nomination = Nomination.model_validate(saved["nomination"])
        required = required_urls(nomination, user_texts)
        if no_catalog and not required and "materials" not in saved:
            saved["materials"] = {"sources": [], "images": [], "source_ids": ["project"],
                                  "gaps": [], "original_requested": True}
        materials = await available_materials(engine, rid, key, saved, nomination, required, baseline, work, cfg)
    result = {
        "version": 3,
        "nomination": saved["nomination"],
        "primary": "project",
        "materials": materials,
        "instruction": DIRECTION,
        "attempts": saved.get("attempts", []),
        "catalog_description_gap": "目录获取失败" if no_catalog else saved.get("catalog_description_gap"),
    }
    directions = []
    if not materials.get("original_requested") and (materials["sources"] or materials["images"]):
        table = source_table(engine, materials)
        mandatory = [r for r, row in table.items() if row["url"] in required]
        if "decision" not in saved:
            with observe_activity(store, rid, "比较已核验的设计参考"):
                saved["decision"], _ = await _judgment(
                    engine, rid, base, key + "/direction", CHOOSE, "direction.md", {
                        **common, "references": table, "required_source_ids": mandatory,
                        "explore": nomination.explore, "key_page": nomination.key_page,
                        "instruction": SELECT_INSTRUCTION},
                    lambda value: bind_decision(engine.artifacts, table, value, required, nomination.explore))
                store.checkpoint(rid, key, saved)
        result["decision"] = saved["decision"]
        directions = saved["decision"]["directions"]
    paired = len(directions) == 2
    if paired or (compare and nomination.explore and not baseline_required(common)):
        result.update(await compositions(engine, rid, work, base, key, common, nomination,
                                         materials, saved.get("project_assets", {}), directions))
    if directions:
        winner = result["composition_choice"]["winner"] if paired else "a"
        result["selection"] = directions[0 if winner == "a" else 1]
        result["primary"] = result["selection"]["references"][0]["url"]
        result["instruction"] += (
            " Follow selection.plan. The primary determines visual language. Adapt supporting references only "
            "for their assigned purposes. Other candidates were compared only. Explain adopted details and "
            "deliberate departures. Cite all selected documents with their individual adaptations.")
    elif materials.get("original_requested"):
        result["reason"] = "外部参考未能获取，用户选择依据项目需求原创设计。"
    else:
        result["reason"] = nomination.reason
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


async def compositions(engine, rid, work, base, key, common, nomination, materials, project_assets, directions=()):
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
        paired = len(directions) == 2
        if paired:
            request.update(page_directions=dict(zip(("a", "b"), directions, strict=True)),
                instruction="Write the two self-contained key pages at a.html and b.html using the corresponding "
                "page_directions. Use identical realistic project content, assets, viewport states, task and time. "
                "Vary visual hierarchy, layout and style according to each plan. No external resources.")
        elif directions:
            request["page_direction"] = directions[0]
        record = engine.store.get(rid, op, {})
        with observe_activity(engine.store, rid, "生成并渲染两张关键页样稿"):
            if "candidate" not in record:
                outcome = await _author(engine, rid, base, op, PAIR if paired else DRAW, paths, request)
                record = {
                    "candidate": outcome.candidate_ref.model_dump(),
                    "metadata": outcome.metadata.model_dump(),
                }
                engine.store.checkpoint(rid, op, record)
            ref = CandidateRef.model_validate(record["candidate"])
            metadata = (PairedPages if paired else Compositions).model_validate(record["metadata"])
            if not paired and (metadata.primary not in materials["source_ids"]
                               or directions and metadata.primary != directions[0]["references"][0]["url"]
                               or baseline_required(common) and metadata.primary != "project"):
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
                    **({"page_directions": request["page_directions"]} if paired else {}),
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
                **({} if paired else {"primary": metadata.primary}),
                "composition_choice": choice.model_dump(),
                "project_assets": project_assets,
                "winning_source": seal.entries[directory + "/" + winner]["object"],
                "winning_source_path": directory + "/" + winner,
                "winning_views": [v for v in record["views"] if v["page"] == winner],
            }
        feedback = choice.observations + " " + choice.tradeoff
    raise Replan("prototype", "Visual compositions need correction: " + feedback)
