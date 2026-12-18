"""Project-bound source nomination, two key-page compositions and independent selection."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field

from . import interaction_catalog
from . import interaction_design as interaction
from .candidate_workspace import (
    CandidateSpec,
    WorkspaceAccess,
    canonical,
    execution_scope,
    source_identity_scope,
)
from .design import inspect_prototype
from .design_availability import available_materials, interaction_guides, required_urls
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
from .models import BrowserAction, Record, WorkspaceMetadata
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
    interaction_tasks: list[interaction.Task] = Field(default_factory=list)
    interaction_guides: list[interaction.Text] = Field(default_factory=list, max_length=2)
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
                raise Replan("prototype", str(exc), study_rejection={
                    "operation": op, "request": digest(request), "candidate": ref.id,
                    "proposal": digest(outcome.metadata.model_dump())}) from exc
            retry = {**request, "rejected_proposal": outcome.metadata.model_dump()}
            previous = engine.store.get(rid, op + "/correction/owner")
            if previous:
                if {k: v for k, v in previous["request"].items() if k != "correction"} != retry:
                    raise StateConflict("Visual correction lost its frozen proposal or inputs")
                request = previous["request"]
            else:
                request = {**retry, "correction": str(exc) + ". Return a complete corrected proposal for the same inputs."}


async def prepare_study(engine, rid, work, base, specification, request, cfg, *, compare=False,
                        inherited=None, analysis_gaps=()):
    baseline = request.get("design_baseline", "")
    choices = request.get("design_candidates", [])
    no_catalog = request.get("design_catalog_unavailable", False)
    authority = engine.authority.identity(rid)
    key = "ui_design/study/" + digest(
        [2, base, specification, authority, None if no_catalog else choices, baseline,
         request.get("prototype_version"), request.get("feedback"), compare]
    )
    if inherited:
        key += "/" + digest([inherited, analysis_gaps])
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
    from .prototype_contract import source_context
    source = source_context(store, engine.artifacts, rid)["prototype_requirement_source"]
    origins = interaction.origins(specification, source, request.get("prototype_version") or {})
    if baseline_required(common) and not inherited:
        result = {
            "version": 2,
            "primary": "project",
            "reason": "Retain the existing project design as specified.",
            "materials": {"source_ids": ["project"], "sources": [], "images": [], "gaps": []},
            "instruction": DIRECTION,
        }
        # An unchanged baseline without scoped requirements or version feedback needs no new study.
        if not specification.get("requirements") and not request.get("prototype_version", {}).get("feedback"):
            store.checkpoint(rid, key, {"result": engine.artifacts.put(result, "design-study")})
            return result
        inherited = result
    if inherited:
        choices = []
        common["retained_design"] = inherited.get("selection", {"primary": inherited["primary"]})
        common["prior_interactions"] = inherited.get("interactions", {})
        common["interaction_feedback"] = list(analysis_gaps)
        if inherited["materials"].get("original_requested"):
            no_catalog = True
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
        # Keep previously started studies on their original nomination and acquisition contract.
        if not no_catalog:
            saved["interaction_catalog"] = interaction_catalog.snapshot()
        store.checkpoint(rid, key, saved)
    catalog = saved.get("interaction_catalog")
    catalog_index = interaction_catalog.index(catalog) if catalog else None
    with observe_activity(store, rid, "识别关键交互与设计参考"):
        if "nomination" not in saved:
            previous = store.get(rid, key + "/select/owner")
            def check_shortlist(value):
                errors = []
                available = {item["url"] for item in saved["catalog"]}
                unknown = [i for i, url in enumerate(value.catalog_urls, 1) if url not in available]
                if unknown:
                    errors.append(f"Visual shortlist contains an unknown catalog document at {unknown}. "
                                  "Copy reference_catalog.url exactly, including /DESIGN.md")
                try:
                    interaction.validate_tasks(value, origins)
                except InvalidStructuredResponse as exc:
                    errors.append(str(exc))
                if catalog:
                    try:
                        interaction_catalog.resolve(catalog, value.interaction_guides)
                    except InvalidStructuredResponse as exc:
                        errors.append(str(exc))
                if errors:
                    raise InvalidStructuredResponse(". ".join(errors))
                if inherited and (value.public_examples or value.search_terms):
                    raise InvalidStructuredResponse("Keep the existing visual design and study interactions only")
                if no_catalog and value.interaction_guides:
                    raise InvalidStructuredResponse("No optional discovery for the requested original design")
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
                    "interaction_origins": list(origins),
                    "interaction_origin_texts": origins,
                    **({"interaction_catalog": catalog_index} if catalog_index else {}),
                    "instruction": "Inspect project styles/assets, audience, main task, page type and desired density. Nominate "
                    "three to five distinct catalog entries where suitable and available. Treat profile keywords "
                    "as search hints only. Identify a representative page and explain the shortlist. No final "
                    "ranking until the full documents have been acquired. Preserve an established style for local "
                    "edits. Explore for new ambiguous styles or explicit redesign. Respect user_inputs including "
                    "prototype_version.feedback. Include every explicitly required site in required with an exact "
                    "user quote. Use a public example for an explicitly required site outside the catalog or a "
                    "specific layout gap only. Return metadata only. No edits." + interaction.NOMINATE
                    + (interaction_catalog.NOMINATE if catalog else "")
                    + (" Keep retained_design. Return explore=false, empty visual lists and search_terms. "
                       "Reassess all relevant interactions including prior decisions in light of feedback."
                       if inherited else ""),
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
        if inherited:
            saved["materials"] = inherited["materials"]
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
    if inherited:
        result = {k: v for k, v in inherited.items() if k not in {
            "interactions", "interaction_trial", "interaction_sources", "interaction_gaps", "interaction_scope",
            "interaction_lookup"}}
        result["instruction"] = result["instruction"].removesuffix(interaction.APPLY)
        if "nomination" in result:
            result["nomination"] = {k: v for k, v in result["nomination"].items()
                                    if k not in {"interaction_tasks", "interaction_guides"}}
    table = source_table(engine, materials) if not materials.get("original_requested") else {}
    visual = bool(table and not inherited)
    tasks = nomination.interaction_tasks
    documents = {}
    if tasks:
        documents = {k: {"url": v["url"], "document": v["document"]} for k, v in table.items() if "document" in v}
        skipped = {g["source"] for g in materials["gaps"]}
        if no_catalog or materials.get("original_requested"):
            urls = []
        elif catalog:
            # Freeze the order before any download. g1, g2, ... must still name the same
            # documents if collection is interrupted or the ranking code later changes.
            if "guide_plan" not in saved:
                lookup, urls = interaction_catalog.lookup(catalog, tasks, nomination.interaction_guides, skipped)
                saved["guide_plan"] = {"lookup": lookup, "urls": urls}
                store.checkpoint(rid, key, saved)
            plan = saved["guide_plan"]
            if plan["lookup"]["hash"] != catalog["hash"]:
                raise StateConflict("Interaction guide plan belongs to a different catalog")
            result["interaction_lookup"], urls = plan["lookup"], plan["urls"]
        else:
            urls = [url for url in nomination.interaction_guides if url not in skipped]
        guides, gaps = await interaction_guides(engine, rid, acquisition, urls)
        documents.update(guides)
        result.update(interaction_sources=documents, interaction_gaps=gaps)
    if visual or tasks:
        def validate(value):
            errors, bound = [], {}
            try:
                if visual:
                    bound = bind_decision(engine.artifacts, table, value, required, nomination.explore)
                elif value.comparisons or value.directions:
                    errors.append("Keep the project style and return empty visual lists")
            except InvalidStructuredResponse as exc:
                errors.append(str(exc))
            if tasks or value.interaction_decisions:
                try:
                    bound["interactions"] = interaction.bind_choices(
                        engine.artifacts, tasks, value.interaction_decisions, documents, result.get("interaction_lookup"))
                except InvalidStructuredResponse as exc:
                    errors.append(str(exc))
            if errors:
                raise InvalidStructuredResponse(". ".join(errors))
            return bound

        if "decision" not in saved:
            previous = store.get(rid, key + "/direction/owner")
            query = {
                **common, "references": table if visual else {},
                "required_source_ids": [r for r, row in table.items() if row["url"] in required],
                "explore": nomination.explore, "key_page": nomination.key_page,
                "interaction_tasks": [t.model_dump() for t in tasks], "interaction_sources": documents,
                "interaction_options_rule": {
                    f"i{i}": "one prescribed option, trial=false" if task.prescribed_quote else
                    "at least two distinct options, eligible for the single trial"
                    for i, task in enumerate(tasks, 1)},
                "instruction": (SELECT_INSTRUCTION if visual else
                    "Keep project styling. Return empty comparisons and directions. No edits.") + interaction.DECIDE}
            if "interaction_lookup" in result:
                query["interaction_lookup"] = result["interaction_lookup"]
                query["interaction_gaps"] = result["interaction_gaps"]
                query["instruction"] += interaction_catalog.DECIDE
            with observe_activity(store, rid, "比较视觉与交互方案"):
                saved["decision"], _ = await _judgment(
                    engine, rid, base, key + "/direction", CHOOSE, "direction.md",
                    previous["request"] if previous else query, validate)
                store.checkpoint(rid, key, saved)
        if visual:
            result["decision"] = {k: saved["decision"][k] for k in ("comparisons", "directions")}
            directions = result["decision"]["directions"]
        if tasks:
            result["interactions"] = saved["decision"]["interactions"]
    if "interaction_tasks" in saved["nomination"]:
        result["interaction_scope"] = nomination.reason
    paired = len(directions) == 2
    if paired or (not inherited and compare and nomination.explore and not baseline_required(common)):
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
    elif not inherited:
        result["reason"] = nomination.reason
    if result.get("interactions"):
        result["instruction"] += interaction.APPLY
        for name, item in result["interactions"].items():
            if item["trial"]:
                trial = await compositions(engine, rid, work, base, key + "/interaction", common, nomination,
                                           materials, saved.get("project_assets", {}),
                                           trial=item, style=result.get("selection", {"primary": result["primary"]}))
                selected = 0 if trial["composition_choice"]["winner"] == "a" else 1
                result["interactions"] = {**result["interactions"], name: {**item, "selected": selected}}
                result["interaction_trial"] = {"id": name, **trial}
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


async def compositions(engine, rid, work, base, key, common, nomination, materials, project_assets, directions=(),
                       *, trial=None, style=None):
    from .candidate_workspace import CandidateRef
    from .engine import Replan

    candidates = engine.authoring.candidates
    directory = "design/prototypes/aa2-study/" + (digest(key) if trial else key.rsplit("/", 1)[1])[:16]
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
        paired = len(directions) == 2 or bool(trial)
        actions = []
        if trial:
            request.update(page_direction=style, scenario=trial["scenario"], constraint=trial["constraint"],
                interaction_options=dict(zip(("a", "b"), trial["options"][:2], strict=True)),
                instruction="Write two self-contained interactive key pages a.html and b.html with identical "
                "content, starting state, task and visual style. Vary only the assigned interaction. The controller "
                "will locate one visible stable context element [data-study-anchor], click [data-study-trigger] "
                "and assert [data-study-result] visible in the resulting state. Implement using local HTML, JS "
                "and CSS only. No downloads or external resources.")
            actions = [BrowserAction(route="/" + path, action=action, selector=f"[data-study-{target}]",
                                     value="interaction:trial" if target == "anchor" else "")
                       for path in paths for action, target in (("expect_visible", "anchor"), ("click", "trigger"),
                                                               ("expect_visible", "result"))]
        elif paired:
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
                        rows = await inspect_prototype(preview, scratch / "images", actions)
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
                    **({"page_directions": request["page_directions"]} if paired and not trial else {}),
                    "brief": common["specification"],
                    "composition": metadata.model_dump(),
                    "instruction": "Inspect the actual desktop and mobile "
                    "images. Select the composition with stronger hierarchy, fit and responsive behavior. "
                    "Use revise when the fixture differs or only colors/copy change. Explain the tradeoff.",
                }
                if trial:
                    if any(v.get("actions") != [a.model_dump() for a in actions if a.route == v.get("route")]
                           or not interaction.observed(v) for v in views):
                        raise Replan("prototype", "Both interaction samples need the executed action and state trace")
                    query.update(interaction_options=request["interaction_options"], scenario=trial["scenario"],
                        constraint=trial["constraint"], page_direction=style,
                        instruction="Compare observed outcomes on both devices for the same task, including "
                        "context movement, focus, effort and recovery. Select the better interaction and explain "
                        "the costs. Flag unobserved behavior. Request revise for unequal fixtures, style changes "
                        "or missing evidence. Use the user's language.")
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
                **({"comparison_views": record["views"]} if trial else {}),
            }
        feedback = choice.observations + " " + choice.tradeoff
    raise Replan("prototype", "Visual compositions need correction: " + feedback)
