"""Project-bound source nomination, two key-page compositions and independent selection."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from . import (
    design_choices,
    design_dialogue,
    interaction_catalog,
    parameter_capture,
    reference_plan,
    reference_previews,
    study_samples,
)
from . import interaction_design as interaction
from . import visual_parameters as parameters
from .candidate_workspace import (
    CandidateSpec,
    WorkspaceAccess,
    canonical,
    execution_scope,
    source_identity_scope,
)
from .design import inspect_prototype
from .design_availability import acquire, available_materials, interaction_guides, required_urls
from .design_direction import (
    CHOOSE,
    PAIR,
    SELECT_INSTRUCTION,
    InteractionPages,
    NamedReference,
    PairedPages,
    bind_decision,
    source_table,
)
from .design_references import DesignAcquisition, catalog_descriptions
from .errors import AA2Error, InvalidStructuredResponse, PolicyViolation, PrototypeBrowserError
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
    interaction_tasks: list[interaction.Task] = Field(default_factory=list)
    interaction_guides: list[interaction.Text] = Field(default_factory=list, max_length=2)
    search_terms: str = Field(
        max_length=120, description="Generic public page type and task only; empty if unnecessary."
    )


class ScopedNomination(Nomination):
    # The strict provider schema always requests the new shape. Existing in-process
    # clients can also supply a complete legacy nomination, never a mixed one.
    interaction_tasks: list[interaction.ScopedTask | SkipJsonSchema[interaction.Task]]
    visual_scope: str = Field(default="", max_length=1000, json_schema_extra={"minLength": 1})
    fixed_parameters: list[parameters.FixedParameter] = Field(default_factory=list)
    compare_parameters: bool = False

    @model_validator(mode="after")
    def check_scope(self):
        scoped = bool(self.visual_scope.strip())
        if ((self.compare_parameters or self.fixed_parameters) and not scoped
                or any(isinstance(t, interaction.ScopedTask) != scoped for t in self.interaction_tasks)):
            raise ValueError("Provide visual_scope and an explicit decision list for every current task")
        return self


class ReferenceNomination(ScopedNomination):
    public_examples: list[str] = Field(max_length=5)
    reference_notes: list[reference_plan.PageNote] = Field(max_length=5)


class GuidedNomination(ReferenceNomination):
    fixed_parameters: list[reference_plan.FixedPreference] = Field(default_factory=list)


def nomination_from(data):
    if "reference_notes" in data:
        return GuidedNomination.model_validate(data)
    return (ScopedNomination if "visual_scope" in data else Nomination).model_validate(data)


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


class SampleCorrection(Record):
    issue: Literal["unequal_fixture", "indistinguishable_alternatives", "unreadable_layout"]
    change: str = Field(min_length=1, max_length=500, description="One local change supported by the observed views.")


class ScopedComparison(Comparison):
    correction: SampleCorrection | None = Field(default=None, description=(
        "Only for revise with a concrete defect in this comparison. Null for a winner or an "
        "inconclusive comparison outside the available observations."))


class JointComparison(ScopedComparison):
    parameter_reviews: list[parameters.Judgment] = Field(max_length=3)


def comparison_schema(query):
    if query.get("parameter_plan"):
        return parameters.ParameterReview if query["sample_kind"] == "parameters" else JointComparison
    return ScopedComparison if "sample_kind" in query else Comparison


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
    slot = operation + "/owner"
    previous = engine.store.get(rid, slot)
    generation = previous["spec"]["generation"] if previous else 1
    authority = engine.authority.identity(rid)
    interrupted = None
    if purpose in (DRAW, PAIR):
        original, request = request, study_samples.sample_input(request)
    if previous and purpose in (DRAW, PAIR):
        from . import study_interruption
        # An old owner may still carry the full recovery context. Match it before projecting.
        frozen = previous["request"]
        if not any({**row, "instruction": frozen["instruction"]} == frozen for row in (request, original)):
            raise StateConflict("Sample inputs changed during a frozen operation")
        with engine.store.connect() as db:
            interrupted = study_interruption.inspect(engine, rid, base, previous, db)
        if not interrupted:
            request = frozen
    contracts = {"visual_study": digest(request), "authority": digest(authority)}
    if purpose == SELECT and "reference_views" in request:
        contracts["reference_screens"] = reference_previews.review_version(request)
    elif purpose == SELECT and request.get("reference_refill"):
        contracts["reference_refill"] = "1"
    elif purpose == SELECT and request.get("revision_scope") == 1:
        contracts["revision_scope"] = "1"
    elif purpose in (SELECT, CHOOSE) and request.get("design_mode") == "reference":
        contracts["reference_design"] = "2" if request.get("guided_selection") else "1"
        if purpose == CHOOSE and request.get("product_layout"):
            contracts["reference_design"] = "3"
    if (purpose == SELECT and request.get("decision_scope") or purpose == CHOOSE and request.get("parameter_brief")):
        contracts["design_decisions"] = "1"
    if (purpose == PAIR and "interaction_options" in request
            and (not previous or interrupted or "study_steps" in previous["spec"]["contracts"])):
        contracts["study_steps"] = "1"
    spec = CandidateSpec.for_run(
        engine.store,
        run=rid,
        operation=operation,
        stage="prototype",
        purpose=purpose,
        generation=generation + int(bool(interrupted)),
        allowed_paths=paths,
        sensitive_paths=engine.config.load().sensitive_paths,
        contracts=contracts,
    )
    owner = {"spec": spec.model_dump(), "request": request, "authority_sources": authority}
    if previous is None:
        engine.store.checkpoint(rid, slot, owner)
    elif interrupted:
        study_interruption.publish(engine, rid, base, interrupted, owner)
    elif previous != owner:
        raise StateConflict("Visual author input changed during a frozen operation")
    if "reference_screens" in contracts:
        from . import screen_interruption
        return await screen_interruption.generate(engine, owner, base)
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


async def inspect_screens(engine, rid, work, base, key, nomination, acquisition, table, exclude,
                          constraints, earlier=()):
    """Freeze the images before asking the visual author to identify what they show."""
    slot = key + "/screens"
    saved = engine.store.get(rid, slot, {})
    inputs = [table, nomination.key_page, nomination.visual_scope, sorted(exclude)]
    if "request" not in saved or "design_constraints" in saved["request"]:
        inputs.extend([constraints, earlier])
    binding = digest(inputs)
    if "request" not in saved:
        views = await reference_previews.collect(acquisition, work, table)
        saved["binding"] = binding
        saved["request"] = reference_previews.assessment_request(nomination, views, table, constraints, earlier)
        engine.store.checkpoint(rid, slot, saved)
    request = saved["request"]
    if saved.get("binding") != binding:
        raise StateConflict("The reference screen inspection belongs to a different shortlist")
    schema = reference_previews.review_schema(request)
    if not request["reference_views"] and not request["allow_replacements"]:
        empty = {"screens": []}
        if schema is not reference_previews.AssessmentReview:
            empty["replacement_urls"] = []
        return schema.model_validate(empty), {}, table
    if "review" not in saved:
        saved["review"], _ = await _judgment(engine, rid, base, slot, SELECT, "screens.md", request,
                                              lambda proposal: proposal.model_dump())
        engine.store.checkpoint(rid, slot, saved)
    review = schema.model_validate(saved["review"])
    return review, request["reference_views"], table


async def _replacement_urls(engine, rid, base, key, first, initial, catalog, tried, gaps):
    """Keep the single search separate from both pixel judgments, even across restarts."""
    review, _, table = first
    if not isinstance(review, reference_previews.AssessmentReview):
        # Old reviews already made the search decision, including an empty answer.
        return review.replacement_urls
    slot = key + "/refill"
    frozen = engine.store.get(rid, key + "/screens")
    binding = digest([frozen, sorted(tried), gaps, catalog, [row["url"] for row in initial.values()]])
    saved = engine.store.get(rid, slot)
    if saved is None:
        request = reference_previews.refill_request(frozen["request"], review, table, initial, catalog, tried, gaps)
        saved = {"binding": binding, "request": request}
        engine.store.checkpoint(rid, slot, saved)
    if saved["binding"] != binding:
        raise StateConflict("The supplemental reference search lost its original screen evidence")
    if "result" not in saved:
        saved["result"], _ = await _judgment(engine, rid, base, slot, SELECT, "refill.md", saved["request"],
                                            lambda proposal: proposal.model_dump())
        engine.store.checkpoint(rid, slot, saved)
    return reference_previews.ReplacementSearch.model_validate(saved["result"]).replacement_urls


async def screen_batches(engine, rid, work, base, key, acquisition, table, materials, nomination, required,
                         catalog, excluded, *, allow_replacements, constraints):
    if not table and not (nomination.catalog_urls or nomination.public_examples):
        return [], materials, []
    tried = {*excluded, *nomination.catalog_urls, *nomination.public_examples,
             *(row["url"] for row in table.values()), *(g["source"] for g in materials["gaps"])}
    first = await inspect_screens(engine, rid, work, base, key, nomination, acquisition,
                                  table, tried if allow_replacements else set(), constraints)
    batches = [first]
    extra_urls = []
    # Only main screens count towards refilling. Keep the original inputs to a frozen second review.
    legacy = not isinstance(first[0], reference_previews.AssessmentReview)
    initial = reference_previews.arrange(reference_previews.select(*first, previous=legacy), required,
                                         previous=legacy)
    if allow_replacements and sum(row["screen"]["role"] == "main" for row in initial.values()) < 3:
        urls = await _replacement_urls(engine, rid, base, key, first, initial, catalog, tried, materials["gaps"])
        extra = reference_previews.replacements(nomination, urls, catalog, tried)
        extra_urls = extra.catalog_urls + extra.public_examples
        if extra_urls:
            slot = key + "/more"
            batch = engine.store.get(rid, slot)
            if batch is None:
                batch = await acquire(engine, rid, acquisition, extra, catalog, "", work, [])
                engine.store.checkpoint(rid, slot, batch)
            additional = source_table(engine, batch)
            if additional:
                earlier = [row["screen"]["family"] for row in initial.values()
                           if row.get("screen", {}).get("family")]
                batches.append(await inspect_screens(engine, rid, work, base, slot, nomination, acquisition,
                                                     additional, set(), constraints, earlier))
            materials = {**materials, "sources": materials["sources"] + batch["sources"],
                         "gaps": materials["gaps"] + batch["gaps"]}
    return batches, materials, extra_urls


def _documents(table):
    return {k: {"url": v["url"], "document": v["document"]} for k, v in table.items() if "document" in v}


async def _reference_decision(engine, rid, base, key, common, nomination, required, table, choice,
                              result, inherited, guided, prior):
    store = engine.store
    saved = store.get(rid, key, {})
    if "decision" in saved:
        return saved["decision"]
    tasks = nomination.interaction_tasks
    documents = result.get("interaction_sources", {})
    targets = {}
    if not inherited and not choice["delegated"]:
        fixed = set() if guided else {f.kind for f in nomination.fixed_parameters}
        targets = reference_plan.open_preferences(tasks, fixed, guided=guided)
        for item in choice.get("prior_preferences", []):
            targets.pop(item["target"], None)

    def validate(value):
        bound = reference_plan.bind(engine.artifacts, table, value, query["open_preferences"], request=query)
        bound["interactions"] = interaction.bind_choices(
            engine.artifacts, tasks, [c.choice() for c in value.direct_interactions], documents,
            result.get("interaction_lookup"), direct=True)
        return bound

    previous = store.get(rid, key + "/direction/owner")
    query = {
        **common, "references": table, "reference_choice": choice, "open_preferences": targets,
        "required_source_ids": [r for r, row in table.items() if row["url"] in required],
        "explore": nomination.explore, "key_page": nomination.key_page,
        "interaction_tasks": [t.model_dump() for t in tasks], "interaction_sources": documents,
        "visual_scope": result.get("visual_scope"), "fixed_parameters": result.get("fixed_parameters"),
        "instruction": reference_plan.DIRECT + " " + interaction.EVIDENCE}
    if guided:
        query["product_layout"] = True
        query["constraint_candidates"] = query.pop("fixed_parameters") or []
        if not choice["delegated"]:
            query["guided_selection"] = True
        query["instruction"] += reference_plan.PRODUCT + reference_plan.GUIDE
        if prior:
            query["prior_plan"] = prior
    if "interaction_lookup" in result:
        query["interaction_lookup"] = result["interaction_lookup"]
        query["interaction_gaps"] = result["interaction_gaps"]
        query["instruction"] += interaction_catalog.DECIDE
    if previous:
        query = previous["request"]
    with observe_activity(store, rid, "按所选参考拟定设计"):
        saved["decision"], _ = await _judgment(
            engine, rid, base, key + "/direction", CHOOSE, "direction.md",
            query, validate)
        store.checkpoint(rid, key, saved)
    return saved["decision"]


async def prepare_study(engine, rid, work, base, specification, request, cfg, *, compare=False,
                        inherited=None, analysis_gaps=(), revision_parent=None):
    refresh = {}
    while True:
        result = await _prepare_study(engine, rid, work, base, specification, request, cfg, compare=compare,
                                      inherited=inherited, analysis_gaps=analysis_gaps, refresh=refresh,
                                      revision_parent=revision_parent)
        if "refresh" not in result:
            design_dialogue.verify(engine.store, rid, result)
            return result
        refresh = result["refresh"]


async def _prepare_study(engine, rid, work, base, specification, request, cfg, *, compare,
                         inherited, analysis_gaps, refresh, revision_parent):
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
        design_dialogue.verify(engine.store, rid, inherited)
    elif refresh:
        key += "/" + digest(refresh)
    store = engine.store
    saved = store.get(rid, key, {})
    if "revision_parent" in saved and saved["revision_parent"] != revision_parent:
        raise StateConflict("The selected prototype revision parent changed during the design study")
    if saved.get("result"):
        return engine.artifacts.json(saved["result"])
    if "refresh" in saved:
        return {"refresh": saved["refresh"]}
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
        if inherited.get("user_choices"):
            common["prior_user_choices"] = inherited["user_choices"]
        if inherited.get("design_input"):
            common["prior_design_input"] = inherited["design_input"]
        common["interaction_feedback"] = list(analysis_gaps)
        if inherited.get("presentation_revisions"):
            common["prior_presentation_revisions"] = inherited["presentation_revisions"]
        if inherited["materials"].get("original_requested"):
            no_catalog = True
        # Older studies have already reserved a full nomination. Never switch
        # their protocol or retry a provider failure through a different operation.
        if (revision_parent and not analysis_gaps and not saved and inherited.get("interaction_scope")
                and inherited.get("interactions") and not inherited.get("unresolved")
                and not inherited.get("interaction_trial", {}).get("unresolved")):
            variant = common["prototype_version"]
            query = {**common, "revision_scope": 1, "revision_parent": revision_parent,
                     "prior_scope": inherited["interaction_scope"], "instruction": interaction.REVISION}
            with observe_activity(store, rid, "核对本次修改影响的交互"):
                proposal, _ = await _judgment(engine, rid, base, key + "/revision", SELECT, "revision.md",
                                               query, lambda value: value)
            if engine.authority.identity(rid) != authority:
                raise StateConflict("Prototype inputs changed while assessing the revision")
            saved.update(revision_parent=revision_parent, revision_scope=proposal.model_dump())
            revised = interaction.local_revision(inherited, variant, revision_parent, proposal)
            if revised:
                saved["result"] = engine.artifacts.put(revised, "design-study")
            store.checkpoint(rid, key, saved)
            if revised:
                return revised
        if "revision_scope" in saved:
            common["scope_requiring_reassessment"] = saved["revision_scope"]
    user_texts = [source.get("raw_requirements", ""), *(a["answer"] for a in source.get("submitted_answers", [])),
                  (request.get("prototype_version") or {}).get("feedback", "")]
    acquisition = DesignAcquisition(engine, rid, cfg)
    if cfg.design_reference_use_proxy and not cfg.download_proxy_url:
        store.event(rid, "design.network", {"label": "代理地址为空，本次直连"})
    if "catalog" not in saved:
        mode = store.get(rid, "ui_design/mode") or getattr(cfg, "design_choice", "auto")
        if inherited:
            mode = inherited.get("design_input", {}).get("mode", "auto")
        if refresh:
            mode = "reference"
        if mode != "auto":
            saved["design_mode"] = mode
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
        saved["catalog"] = [row for row in catalog_descriptions(markdown, choices)
                            if row["url"] not in refresh.get("exclude", [])]
        # Keep previously started studies on their original nomination and acquisition contract.
        if not no_catalog:
            saved["interaction_catalog"] = interaction_catalog.snapshot()
        store.checkpoint(rid, key, saved)
    direct = saved.get("design_mode") == "reference"
    show_samples = saved.get("design_mode") == "sample" and not inherited
    if direct or show_samples:
        common["design_mode"] = saved["design_mode"]
    if refresh:
        common["excluded_references"] = refresh["exclude"]
    dialogue = design_dialogue.Dialogue(engine, rid, key, refresh.get("receipts", []))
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
                if direct:
                    urls = [*value.catalog_urls, *value.public_examples]
                    if len(value.reference_notes) != len(urls) or len(urls) > 5:
                        errors.append("Supply one reference_notes row per URL, at most five total")
                    if set(urls).intersection(refresh.get("exclude", [])):
                        errors.append("Omit previous optional references. Supply fewer if necessary")
                    if value.explore or value.compare_parameters or not value.visual_scope.strip():
                        errors.append("Describe visual_scope. Keep explore=false and compare_parameters=false")
                try:
                    interaction.validate_tasks(value, origins)
                except InvalidStructuredResponse as exc:
                    errors.append(str(exc))
                for fixed in getattr(value, "fixed_parameters", ()):
                    if fixed.quote not in origins.get(fixed.origin, ""):
                        errors.append(f"fixed_parameters.{fixed.kind} requires an exact quote at its own origin")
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
                    **common, "decision_scope": 1,
                    **({"guided_selection": True} if direct and not inherited else {}),
                    "reference_catalog": [{k: v for k, v in row.items() if k not in {"pinned_document", "revision"}}
                                          for row in saved["catalog"]],
                    **({"catalog_gap": "The user elected original design after a catalog outage. Supply only "
                        "explicitly required public examples, no optional discovery."} if no_catalog else {}),
                    "user_inputs": [text for text in user_texts if text],
                    "interaction_origins": list(origins),
                    "interaction_origin_texts": origins,
                    **({"interaction_catalog": catalog_index} if catalog_index else {}),
                    "instruction": (reference_plan.NOMINATE if direct else
                    "Inspect project styles/assets, audience, main task, page type and desired density. Nominate "
                    "three to five distinct catalog entries where suitable and available. Treat profile keywords "
                    "as search hints only. Identify a representative page and explain the shortlist. No final "
                    "ranking until the full documents have been acquired. Preserve an established style for local "
                    "edits. Explore for new ambiguous styles or explicit redesign. Respect user_inputs including "
                    "prototype_version.feedback. Include every explicitly required site in required with an exact "
                    "user quote. Use a public example for an explicitly required site outside the catalog or a "
                    "specific layout gap only. Return metadata only. No edits. Name a single directly visible "
                    "state for key_page. Put behavioral alternatives only in interaction_tasks.")
                    + interaction.NOMINATE + interaction.CAPABILITIES
                    + ("" if direct else parameters.NOMINATE)
                    + (" Plan two visually distinct lightweight layouts for human selection. Set explore=true."
                       if show_samples else "")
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
        nomination = nomination_from(saved["nomination"])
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
            "interaction_lookup", "presentation_revisions", "revision_instruction"}}
        result["instruction"] = result["instruction"].removesuffix(interaction.TRIAL_LIMITS).removesuffix(interaction.APPLY)
        if "user_choices" in result:
            # An interaction ID is positional within its original study. Reassessment
            # has the prior decisions as context, but its positions may be different.
            result["user_choices"] = {k: v for k, v in result["user_choices"].items()
                                      if k == "direction" or k in parameters.LABELS}
        if "nomination" in result:
            result["nomination"] = {k: v for k, v in result["nomination"].items()
                                    if k not in {"interaction_tasks", "interaction_guides"}}
    table = source_table(engine, materials) if not materials.get("original_requested") else {}
    if direct and inherited:
        by_url = {row["url"]: row for row in table.values()}
        table = {ref["id"]: by_url[ref["url"]] for ref in result.get("selection", {}).get("references", [])}
    guided = False
    if direct and not inherited:
        legacy = "gallery_version" not in saved and dialogue.answered_shortlist(table, materials, nomination, required)
        extra_urls = []
        if not legacy:
            if "gallery_version" not in saved:
                saved["gallery_version"] = 3
                store.checkpoint(rid, key, saved)
            elif saved["gallery_version"] not in (1, 2, 3):
                raise StateConflict("无法识别已保存的参考选型版本，已保留原记录。")
            constraints = {"brief": specification.get("visual_brief"),
                           "fixed": [f.model_dump() for f in nomination.fixed_parameters],
                           "feedback": (common.get("prototype_version") or {}).get("feedback")}
            with observe_activity(store, rid, "核对关键页面截图并补充设计参考"):
                batches, collected, extra_urls = await screen_batches(
                    engine, rid, work, base, key, acquisition, table, materials, nomination, required,
                    saved["catalog"], refresh.get("exclude", []), constraints=constraints,
                    allow_replacements=not no_catalog and not materials.get("original_requested"))
            if saved["gallery_version"] in (1, 2):
                table, materials = reference_previews.gallery(batches, collected, required, previous=True)
                if not dialogue.answered_shortlist(table, materials, nomination, required, legacy=False,
                                                   guided=saved["gallery_version"] == 2):
                    saved["gallery_version"] = 3
                    store.checkpoint(rid, key, saved)
            if saved["gallery_version"] == 3:
                table, materials = reference_previews.gallery(batches, collected, required)
            guided = saved["gallery_version"] in (2, 3)

        gallery, available = table, materials

        async def pick_reference():
            selection = await dialogue.choose_reference(acquisition, work, gallery, available, nomination, required,
                                                        legacy=legacy, guided=guided,
                                                        explain=saved.get("gallery_version") == 3)
            if selection is None:
                excluded = [*refresh.get("exclude", []), *nomination.catalog_urls, *nomination.public_examples, *extra_urls]
                saved["refresh"] = {"exclude": sorted(set(excluded) - set(required)), "receipts": dialogue.receipts}
                store.checkpoint(rid, key, saved)
            return selection

        selection = await pick_reference()
        if selection is None:
            return {"refresh": saved["refresh"]}
        table, materials, result["design_input"] = selection
        result["nomination"] = {"key_page": nomination.key_page}
    visual = bool(table and not inherited and not direct)
    tasks = nomination.interaction_tasks
    documents = {}
    if tasks:
        documents = _documents(table)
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
    assess = isinstance(nomination, ScopedNomination) and nomination.compare_parameters and not inherited
    if isinstance(nomination, ScopedNomination) and nomination.visual_scope:
        result["decision_protocol"] = 1
    if isinstance(nomination, ScopedNomination) and not inherited:
        result["visual_scope"] = nomination.visual_scope
        result["fixed_parameters"] = [fixed.model_dump() for fixed in nomination.fixed_parameters]
    if direct and (tasks or not inherited):
        choice = result["design_input"]
        prior = None
        while True:
            interactive = guided and not choice["delegated"]
            # Keep each draft and its correction bound to the exact sequence of earlier answers.
            draft_key = key + "/" + digest(dialogue.receipts) if guided else key
            if interactive:
                old = store.get(rid, draft_key, {}).get("decision")
                if (old and "layout_review" not in old["reference_plan"]["plan"]
                        and not dialogue.answered_plan(old, choice, gallery, required)):
                    # Preserve the original draft, its writer and any recovery history. Only the
                    # unconfirmed proposal is superseded, never the selection or captured screens.
                    draft_key = key + "/" + digest(["product-layout-v1", dialogue.receipts, old])
            decision = await _reference_decision(engine, rid, base, draft_key, common, nomination, required,
                                                 table, choice, result, inherited, guided, prior)
            if not interactive:
                if not guided:
                    saved["decision"] = decision
                if not inherited:
                    choice["preferences"] = await dialogue.preferences(decision["preferences"])
                break
            action, updated = await dialogue.confirm_plan(decision, choice, gallery, required)
            if action == "accept":
                choice = updated
                result["instruction"] += reference_plan.CONFIRMED
                break
            if action == "reselect":
                selection = await pick_reference()
                if selection is None:
                    return {"refresh": saved["refresh"]}
                table, materials, choice = selection
                prior = None
            else:
                choice = updated
                table, materials = design_dialogue.selected_materials(gallery, available, choice["use"])
                prior = {"plan": decision["reference_plan"]["plan"], "summary": decision["summary"]}
            if tasks:
                result["interaction_sources"] = {**_documents(table), **guides}
        if not inherited:
            result["materials"] = materials
            result["design_input"] = {**choice, "receipts": dialogue.receipts}
            chosen = decision["reference_plan"]
            if layout := chosen["plan"].get("layout_review"):
                result["fixed_parameters"] = [c["candidate"] for c in layout["constraints"] if c["scope"] == "fixed"]
                result["instruction"] += reference_plan.PRODUCT_APPLY
            if table:
                result["selection"] = chosen
                result["primary"] = chosen["references"][0]["url"]
                result["decision"] = {"directions": [], "comparisons": []}
            else:
                result["original_plan"] = chosen["plan"]
            result["reason"] = chosen["plan"]["reason"]
            result["instruction"] += reference_plan.APPLY
        if tasks:
            result["interactions"] = decision["interactions"]
    elif visual or tasks or assess:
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
            if assess:
                try:
                    bound["parameter_plan"] = parameters.plan(value, origins, {f.kind for f in nomination.fixed_parameters})
                except ValueError:
                    bound["parameter_gap"] = "参数、取值或代表场景未能形成有效对照，保留整体设计依据。"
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
            if assess:
                query.update(parameter_brief=nomination.visual_scope, parameter_origins=list(origins),
                             fixed_parameters=result["fixed_parameters"])
                query["instruction"] += parameters.PLAN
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
            if result.get("decision_protocol") and len(directions) > 1:
                urls = {r["url"] for d in directions for r in d["references"] if r["kind"] == "document"}
                result["direction_candidates"] = [item for item in choices if item["url"] in urls]
        if tasks:
            result["interactions"] = saved["decision"]["interactions"]
    if "interaction_tasks" in saved["nomination"]:
        result["interaction_scope"] = nomination.reason
    paired = len(directions) == 2
    whole = show_samples or paired or (not direct and not inherited and compare and nomination.explore
                                       and not baseline_required(common))
    plan = saved.get("decision", {}).get("parameter_plan") if assess else None
    if assess and not plan:
        result["parameter_gap"] = saved["decision"].get("parameter_gap", "没有可用的专项对照")
    if show_samples:
        await choose_composition(engine, rid, work, base, key, common, nomination, materials,
                                 saved.get("project_assets", {}), directions, plan, dialogue, result)
    elif whole or plan:
        result.update(await compositions(engine, rid, work, base, key, common, nomination,
                                         materials, saved.get("project_assets", {}), directions,
                                         plan=plan, only=not whole))
        if plan:
            result["instruction"] += parameters.APPLY
    if directions:
        winner = None if result.get("unresolved") else result.get("composition_choice", {}).get("winner")
        winner = result.get("design_input", {}).get("sample") or winner
        result["selection"] = directions[1 if paired and winner == "b" else 0]
        result["primary"] = result["selection"]["references"][0]["url"]
        result["instruction"] += (
            " Follow selection.plan. The primary determines visual language. Adapt supporting references only "
            "for their assigned purposes. Other candidates were compared only. Explain adopted details and "
            "deliberate departures. Cite all selected documents with their individual adaptations.")
    elif not direct and materials.get("original_requested"):
        result["reason"] = "外部参考未能获取，用户选择依据项目需求原创设计。"
    elif not direct and not inherited:
        result["reason"] = nomination.reason
    if result.get("unresolved"):
        result["instruction"] += (
            " Visual exploration was inconclusive. The initial plan is provisional. Address the unresolved "
            "observations in the full prototype and explain how actual evidence resolves or limits each one.")
    if result.get("interactions"):
        result["sample_protocol"] = 1
        result["instruction"] += interaction.APPLY + interaction.TRIAL_LIMITS
        for name, item in result["interactions"].items():
            if item["trial"]:
                style = result.get("selection", {"primary": result["primary"]})
                if "parameters" in result:
                    selected = {k: f["options"][f["selected"]]["value"]
                                for k, f in result["parameters"]["factors"].items()}
                    style = {**style, "selected_parameters": selected}
                trial = await compositions(engine, rid, work, base, key + "/interaction", common, nomination,
                                           materials, saved.get("project_assets", {}), trial=item, style=style)
                winner = None if trial.get("unresolved") else trial.get("composition_choice", {}).get("winner")
                selected = {"a": 0, "b": 1}.get(winner, item["selected"])
                result["interactions"] = {**result["interactions"], name: {**item, "selected": selected}}
                result["interaction_trial"] = {"id": name, **trial}
    if engine.authority.identity(rid) != authority:
        raise StateConflict("Visual study authority changed before completion")
    saved["result"] = engine.artifacts.put(result, "design-study")
    store.checkpoint(rid, key, saved)
    return result


async def choose_composition(engine, rid, work, base, key, common, nomination, materials,
                             assets, directions, plan, dialogue, result):
    changes = []
    draw_key = key
    while True:
        sample = await compositions(engine, rid, work, base, draw_key, common, nomination, materials,
                                    assets, directions, plan=plan)
        value = await dialogue.choose_sample({**result, **sample})
        if value != "adjust":
            break
        changes.append(await dialogue.ask("请说明希望保留、组合或调整的地方，或输入新的方向"))
        common = {**common, "sample_feedback": changes, "prior_views": sample["comparison_views"]}
        draw_key = key + "/" + digest(dialogue.receipts)
    if value != "auto":
        design_choices.bind_sample(sample, value)
        if len(directions) == 2:
            result["user_choices"] = {"direction": int(value == "b")}
    result.update(sample, design_input={"mode": "sample", "delegated": value == "auto",
                                        "sample": None if value == "auto" else value,
                                        "changes": changes, "receipts": dialogue.receipts})
    result["instruction"] += (
        " Use winning_views and the user's adjustments. Later explicit feedback and user_choices take "
        "priority over the initial design_input.sample and tentative plans. The independent composition_choice "
        "records the original recommendation only. Retain any unresolved observations.")
    if plan:
        result["instruction"] += parameters.APPLY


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
                       *, trial=None, style=None, plan=None, only=False):
    from .candidate_workspace import CandidateRef
    from .prototype_recovery import BROWSER_FAILURES

    candidates = engine.authoring.candidates
    directory = "design/prototypes/aa2-study/" + (digest(key) if trial else key.rsplit("/", 1)[1])[:16]
    pages = [] if only else [directory + "/" + label + ".html" for label in ("a", "b")]
    sheet = directory + "/parameters.html"
    if any((work / path).exists() for path in pages + ([sheet] if plan else [])):
        raise StateConflict("Visual study paths overlap project source")
    feedback = ""
    unresolved = []
    extra = {}
    for iteration in range(2):
        op = key + "/draw/" + str(iteration)
        include_sheet = plan and "parameters" not in extra
        paths = pages + ([sheet] if include_sheet else [])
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
        paired = only or len(directions) == 2 or bool(trial)
        if only:
            request.update(page_direction=directions[0] if directions else {"primary": "project"},
                           instruction="Produce only parameters.html. No whole-page pair is needed.")
        elif trial:
            request.update(page_direction=style, scenario=trial["scenario"], constraint=trial["constraint"],
                interaction_options=dict(zip(("a", "b"), trial["options"][:2], strict=True)),
                instruction=study_samples.INTERACTIVE + interaction.CAPABILITIES)
        elif paired:
            request.update(page_directions=dict(zip(("a", "b"), directions, strict=True)),
                instruction="Write the two self-contained key pages at a.html and b.html using the corresponding "
                "page_directions. Use identical realistic project content, assets, viewport states, task and time. "
                "Vary visual hierarchy, layout and style according to each plan. No external resources.")
        elif directions:
            request["page_direction"] = directions[0]
        request["instruction"] += study_samples.LIGHTWEIGHT
        if not trial and not only:
            request["instruction"] += study_samples.STATIC
            if common.get("design_mode") == "sample" and not paired:
                request["instruction"] += (
                    " Prepare two visibly different layouts for human selection. Use the primary URL in "
                    "page_direction.references, or project when no reference is supplied.")
            if common.get("sample_feedback"):
                request["instruction"] += (
                    " Revise the two samples according to sample_feedback in order, using prior_views. "
                    "Preserve product constraints. Make the requested adjustments visible on both devices.")
        if include_sheet:
            request["parameter_plan"] = plan
            request["instruction"] += parameters.DRAW
        record = engine.store.get(rid, op, {})
        with observe_activity(engine.store, rid, "生成并操作交互样稿" if trial else "生成并渲染视觉样稿"):
            if "candidate" not in record:
                outcome = await _author(engine, rid, base, op, PAIR if paired else DRAW, paths, request)
                record = {
                    "candidate": outcome.candidate_ref.model_dump(),
                    "metadata": outcome.metadata.model_dump(),
                }
                engine.store.checkpoint(rid, op, record)
            ref = CandidateRef.model_validate(record["candidate"])
            schema = InteractionPages if trial else PairedPages if paired else Compositions
            metadata = schema.model_validate(record["metadata"])
            actions = study_samples.trial_actions(paths, metadata.cases) if trial else []
            problem = study_samples.case_error(metadata.cases) if trial else ""
            if not paired and (metadata.primary not in materials["source_ids"]
                               or directions and metadata.primary != directions[0]["references"][0]["url"]
                               or baseline_required(common) and metadata.primary != "project"):
                problem = "Select one supplied primary visual reference"
            data = candidates.record(ref)
            with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                seal = candidates.verify_seal(ref, ref.seal)
                if not all(path in seal.entries for path in pages):
                    problem = "Supply both requested composition pages"
                if data["status"] == "AUTHOR_SEALED":
                    candidates.precheck(ref)
                if candidates.record(ref)["status"] == "PRECHECKED":
                    frozen = engine.store.get(rid, op + "/owner")
                    await engine.authoring.review_protection(ref, frozen["request"])
                if problem:
                    record["sample_error"] = problem
                    engine.store.checkpoint(rid, op, record)
                if "views" not in record and not record.get("sample_error"):
                    binding = candidates.execution_binding(ref, [])
                    with (
                        execution_scope(binding, candidates),
                        engine.resources.temporary("visual-study") as scratch,
                    ):
                        await engine._ensure_browser(rid, Path(ref.source))
                        preview = scratch / "pages"
                        if pages:
                            materialize_pages(engine.artifacts, preview, pages, seal.entries, project_assets)
                        try:
                            rows = await inspect_prototype(preview, scratch / "images", actions) if pages else []
                        except PrototypeBrowserError as exc:
                            failed = next((v for v in reversed(exc.results) if v.get("errors")), None)
                            if (exc.failure_kind not in BROWSER_FAILURES or not failed
                                    or failed.get("page") not in paths):
                                raise
                            record["sample_error"] = (
                                f"{exc.failure_kind} on {failed['route']} at {failed['viewport']}px "
                                f"during {failed.get('failed_action') or failed.get('failed_recheck') or 'load'}")
                            record["failed_views"] = engine._archive_visuals(exc.results)
                        else:
                            for row in rows:
                                if row["page"] not in pages:
                                    raise StateConflict("Visual study browser observed an unexpected page")
                                row["page"] = Path(row["page"]).name
                            if include_sheet and sheet in seal.entries:
                                fixed = scratch / "parameters"
                                materialize_pages(engine.artifacts, fixed, [sheet], seal.entries, project_assets)
                                rows.extend(await parameter_capture.render(fixed, sheet, plan, scratch / "variants"))
                            record["views"] = engine._archive_visuals(rows)
                    candidates.verify_seal(ref, ref.seal)
                    engine.store.checkpoint(rid, op, record)
        if record.get("sample_error"):
            feedback = record["sample_error"]
            unresolved.append({"problem": feedback})
            continue
        views = [v for v in record["views"] if v["page"] != "parameters.html"]
        variations = [v for v in record["views"] if v["page"] == "parameters.html"]
        if pages and not study_samples.complete(views, actions):
            raise StateConflict("Sample comparison lost an exact page, viewport, action trace or screenshot")
        if common.get("design_mode") == "sample" and not trial and pages:
            extra["sample_sources"] = {Path(path).stem: [path, seal.entries[path]["object"]] for path in pages}
            extra["project_assets"] = project_assets
        if only and not variations:
            return {"parameters": parameters.conclusions(plan, [], [], "缺少可比较的参数样稿")}
        compare = op + "/compare"
        with observe_activity(engine.store, rid, "比较交互操作与结果" if trial else "比较视觉层次与布局"):
            if "choice" not in record:
                query = {
                    "sample_kind": "parameters" if only else "interaction" if trial else "visual",
                    "study_views": record["views"],
                    "directions": material_view(materials),
                    **({"page_directions": request["page_directions"]} if "page_directions" in request else {}),
                    "brief": study_samples.sample_input(common)["specification"],
                    "composition": record["metadata"],
                    "instruction": study_samples.VISUAL_REVIEW,
                }
                if include_sheet:
                    query["parameter_plan"] = plan
                    query["instruction"] = ("" if only else study_samples.VISUAL_REVIEW) + parameters.REVIEW
                if common.get("sample_feedback"):
                    query["sample_feedback"] = common["sample_feedback"]
                    query["instruction"] += " Check how each layout incorporates the user's requested adjustments."
                if trial:
                    query.update(interaction_options=request["interaction_options"], scenario=trial["scenario"],
                        constraint=trial["constraint"], page_direction=style,
                        instruction=study_samples.TRIAL_REVIEW)
                producer = {
                    "candidate": ref.model_dump(),
                    "request": query,
                    "authority_sources": engine.authority.identity(rid),
                }
                frozen = engine.store.get(rid, compare + "/owner")
                if frozen:
                    if "sample_kind" not in frozen["request"]:
                        query.pop("sample_kind")
                    query["instruction"] = frozen["request"]["instruction"]
                    if frozen["request"]["brief"] == common["specification"]:
                        query["brief"] = common["specification"]
                    if producer != frozen:
                        raise StateConflict("Comparison lost its original owner or evidence")
                else:
                    engine.store.checkpoint(rid, compare + "/owner", producer)
                with source_identity_scope(ref, data["spec"]["sensitive_paths"], data["placeholders"]):
                    answer = await engine._invoke(
                        "review",
                        query,
                        comparison_schema(query),
                        Path(ref.source),
                        rid,
                        compare,
                        fresh=True,
                        interactive_retry=False,
                        workspace_access=WorkspaceAccess(
                            purpose=COMPARE, mode="read_only", candidate=ref, input_seal=ref.seal
                        ),
                    )
                record["choice"] = comparison_schema(query).model_validate(answer.model_dump()).model_dump()
                engine.store.checkpoint(rid, op, record)
        owner = engine.store.get(rid, compare + "/owner")
        choice = comparison_schema(owner["request"]).model_validate(record["choice"])
        if include_sheet:
            if owner["request"].get("parameter_plan") != plan or owner["request"]["study_views"] != record["views"]:
                raise StateConflict("Parameter comparison lost its frozen plan or views")
            extra["parameters"] = parameters.conclusions(plan, variations, choice.parameter_reviews)
            if only:
                return extra
            choice = ScopedComparison.model_validate(choice.model_dump(exclude={"parameter_reviews"}))
        correction = getattr(choice, "correction", None)
        if choice.winner != "revise" and correction is None:
            winner = choice.winner + ".html"
            return {
                **extra,
                **({} if paired else {"primary": metadata.primary}),
                "composition_choice": choice.model_dump(),
                "project_assets": project_assets,
                "winning_source": seal.entries[directory + "/" + winner]["object"],
                "winning_source_path": directory + "/" + winner,
                "winning_views": [v for v in record["views"] if v["page"] == winner],
                "comparison_views": views,
                **({"cases": metadata.model_dump()["cases"]} if trial else {}),
            }
        unresolved.append(choice.model_dump())
        if isinstance(choice, ScopedComparison):
            if correction is None or choice.winner != "revise":
                break
            feedback = correction.change
        else:
            feedback = choice.observations + " " + choice.tradeoff
    # Exploration cannot approve or reject a prototype. Keep the initial proposal and
    # all objections visible to the author, independent reviewer and human approver.
    engine.store.event(rid, "study.inconclusive", {"study": key, "attempts": len(unresolved)})
    if plan and "parameters" not in extra:
        extra["parameters"] = parameters.conclusions(plan, [], [], "整体样稿未完成可核验的比较")
    if "views" not in record:
        extra.pop("sample_sources", None)
    return {
        **extra,
        "unresolved": unresolved,
        **({"composition_choice": record["choice"]} if "choice" in record else {}),
        "comparison_views": [v for v in record.get("views", []) if v["page"] != "parameters.html"],
        **({"cases": metadata.model_dump()["cases"]} if trial else {}),
        **({"primary": metadata.primary} if not paired and metadata.primary in materials["source_ids"] else {}),
    }
