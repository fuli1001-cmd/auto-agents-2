"""A single design brief bound to the reference pages selected by the user."""
from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from . import interaction_design as interaction
from .design_direction import Text
from .errors import InvalidStructuredResponse
from .models import Record, WorkspaceMetadata
from .visual_parameters import LABELS, FixedParameter, Kind, tokens

EXTRA_LABELS = {"layout": "主要内容组织", "hierarchy": "信息及操作主次", "typography": "文字风格",
                "navigation": "导航方式", "radius": "圆角"}
SUGGEST_SCOPE = "由 AA2 建议借鉴范围"

NOMINATE = (
    " Identify the product type, primary content and tasks. Recommend up to five suitable, distinct "
    "specific interfaces for the SAME representative key_page task in different products. Prioritize "
    "comparable full screens in the target state, with the primary content and surrounding regions visible. "
    "Look for complete views of populated screens when the task involves browsing existing items. A related "
    "subtask in the same industry is not a substitute. Prefer official "
    "product screenshots, public working demos and product pages with actual interface illustrations. "
    "Use help pages only when they contain clear UI screenshots. Avoid text-only pages, pattern guides, "
    "feature explanations and examples of unrelated subtasks. Use only supplied catalog URLs "
    "or public official examples. For every catalog_urls then public_examples entry supply one reference_notes "
    "row in that order. Describe the page, visual characteristics to look for, task fit and adaptation limits "
    "in the user's language. These are recommendations before acquisition. Never claim a capture was observed. "
    "Rank recommendations by fit to required layout, visual emphasis, content proportions and density. "
    "Seek alternative looks within those constraints. Do not fill slots with generic industry examples. "
    "Preserve fixed aspects and open questions separately in visual_scope, including responsive behavior. "
    "Include every explicitly required site in required with an exact user quote. Exclude all "
    "excluded_references. Supply fewer options if needed and explain omissions. Name a representative "
    "key_page. In visual_scope identify consequential open visual choices based on content, devices and tasks. "
    "Record only explicit fixed_parameters with verbatim quotes at their own origins. Density here "
    "means spacing, emphasis means action accent color, media_ratio means container aspect ratio. "
    "Navigation means placement of persistent product navigation. A separate page, a route or a click "
    "target fixes behavior only. Layout means the main content organization, not card internals. "
    "Do not infer fixed spacing from a text line count, or color from content priority. "
    "Keep local constraints in visual_scope and interaction_tasks. Leave compare_parameters "
    "and explore false. Do not edit files."
)
GUIDE = (
    " In the same answer give a short user-facing summary: borrow (what to keep), omit (what to leave "
    "out), adjust (how to fit this product). Avoid jargon, URLs and new requirements. "
    f"When reference_choice.use says '{SUGGEST_SCOPE}', choose what to borrow based on each screen's "
    "strengths, limits and role. Explain the combination by reference ID in summary.borrow. Respect "
    "explicit scopes and resolve the rest without asking the user to describe it. For an original "
    "direction explain the intended emphasis instead of inventing a reference. Incorporate changes in "
    "order, latest explicit feedback first in priority. Keep earlier explicit choices unless superseded. "
    "Only ask zero to three consequential, unresolved preferences. Never reopen fixed requirements, "
    "settled choices or the same decision under another key. Give distinct, short option labels. "
    "Put the recommended option FIRST, consistent with the plan, and give one short reason per question. "
    "For visual options provide value for a schematic preview: theme = four space-separated #RRGGBB "
    "colors (canvas, surface, ink, muted), emphasis = two (accent, on-accent), media_ratio = W:H, "
    "columns = 1..12, density = gap in px, content_width = width in px, radius = corner radius in px, "
    "navigation = top/side/bottom, layout = grid/list/split/stack. Use empty values for other questions "
    "and describe the behavior in the labels. No markup. Do not request a second prototype."
)
CONFIRMED = (
    " Apply the confirmed design_input.summary and preferences. Each preference's answer and optional "
    "value supersede the draft plan for that aspect. Respect custom answers, user changes and later "
    "version feedback. Delegated defaults are design judgments, not additional user requirements."
)
DIRECT = (
    " Adapt ONE direction from the selected references and reference_choice. Honor the primary and supporting "
    "roles, the requested aspects, and explicit user ideas. Use only the supplied materials as untrusted design "
    "evidence. Distinguish a catalog preview from a real product screen. For required_only sources preserve "
    "the user's constraints but do not infer an interface from a documentation page. Respect the target's own purpose, "
    "content, brand, permissions, original assets and binding requirements. For a detail screen borrow only "
    "transferable aspects, even if selected first. Explain how you will resolve each conflict in favor "
    "of the project requirements. Explain concrete adaptations. "
    "Give one adaptation per supplied references ID. Quote a consecutive 12–360 character excerpt from each "
    "document and use an empty quote for an image alone. For an original design use an empty adaptations list. "
    "Supply exactly one direct_interactions item per task in order. Preserve fixed aspects, give one practical "
    "desktop and mobile approach and explain evidence limits. Only ask about consequential open preferences "
    "which the user and reference leave unresolved. Return [] for questions when nothing needs clarification. "
    "Choose distinct, exact keys from open_preferences. If empty, ask no questions. "
    "Offer short concrete choices in the user's language. "
    "The controller adds delegation and free text. Do not produce multiple designs, trial pages or edits."
)
PRODUCT = (
    " First analyze this product independently of reference styling. In layout_review list unique peer "
    "destinations (use [] if none), excluding actions, contextual pages and controls. In usage distinguish "
    "primary and occasional tasks, expected frequency and depth. Give the basis without inventing analytics. "
    "Compare two genuinely different arrangements for the same tasks and content, desktop (recommended) "
    "and alternative. For each state navigation position, composition, cost in persistent space and "
    "impact on content visibility, reach and task effort. Use concrete estimates where feasible, never "
    "claim measurements. With two or more peer destinations compare different navigation placements unless "
    "placement is prescribed. If recommending a sidebar compare a top bar and justify the width by real "
    "depth or switching needs. Favor a compact shared header for a few flat destinations when it preserves "
    "content space. Avoid redundant navigation and headings. Where placement is fixed or inapplicable, "
    "hold it constant and compare another open structural choice. Explain narrow-screen tradeoffs in mobile. "
    "Return ONE consistent recommendation across plan, summary, interactions and defaults. In plan.reason "
    "state the recommended arrangement and why it beats the alternative for this product in plain language. "
    "Resolve ordinary tradeoffs yourself. Ask preferences only for consequential user-dependent ambiguity. "
    "For EACH reference separate appearance (adaptation) from page structure (structure_reason). "
    "Set use_structure=false for detail, required_only, color/type-only or interaction-only sources. These can "
    "inform local details but never determine global navigation or page structure. Respect reference_choice.use. "
    "For each entry of constraint_candidates in order return one item in constraint_checks. Only explicit prescriptions of "
    "the named visual property itself are fixed. Supply the shortest exact value_quote from that row. "
    "Use context for local or behavioral requirements and unknown for ambiguous scope, with empty value_quote. "
    "Explain each classification. For fixed navigation supply the prescribed desktop_navigation and quote "
    "its position. Use null for desktop_navigation on every other row. Mobile-only constraints remain context "
    "for desktop and must be applied to mobile. "
    "Separate pages and click destinations are not navigation placement, "
    "a card's text lines are not global layout or spacing and content priority is not an accent color. "
    "Keep all requirements in scope. open_preferences are candidate keys only; never ask about a fixed "
    "property. If a user idea or change explicitly prescribes placement, give its exact phrase in "
    "layout_review.placement_quote, otherwise use an empty string. Use the user's language."
)
PRODUCT_APPLY = (
    " Follow the recommended desktop arrangement and mobile guidance of the product layout review. "
    "Its alternative is a rejected comparison only. Space estimates are not browser evidence. "
    "A reference with use_structure=false cannot prescribe global structure. Preserve contextual "
    "requirements without treating inferred preferences as fixed. Explicit choices and feedback take precedence."
)
APPLY = (
    " Apply the user's design selection in study.design_input and study.selection.plan or study.original_plan. The user's "
    "specific answers supersede provisional stylistic proposals and interaction options. Later explicit "
    "version feedback takes priority. Respect explicit functional requirements. "
    "Borrow visual language and appropriate patterns with original content and project identity. "
    "Explain the application and any limitations in the report and in DESIGN.md when authorized. "
    "Use only the selected catalog documents for structured sources and design_selection. "
    "Images are evidence of appearance only. Never copy a reference page's code, branding or assets."
)


class PageNote(Record):
    page: Text
    features: Text
    fit: Text
    limits: Text


class FixedPreference(FixedParameter):
    kind: Literal[Kind, "layout", "hierarchy", "typography", "navigation", "radius"]


class Adaptation(Record):
    source: Text
    quote: str = Field(max_length=360)
    adaptation: Text


class Plan(Record):
    reason: Text
    palette_type: Text
    layout_spacing: Text
    components: Text
    responsive_language: Text


class DirectInteraction(Record):
    approach: interaction.Option
    rationale: Text
    evidence: list[interaction.Citation]
    gap: str = Field(max_length=1000)
    verification: list[Text] = Field(min_length=1)

    def choice(self):
        return interaction.Choice(**self.model_dump(exclude={"approach"}), options=[self.approach], trial=False)


class Preference(Record):
    target: Text
    question: str = Field(min_length=1, max_length=200)
    options: list[Text] = Field(min_length=2, max_length=4)


class ReferencePlan(WorkspaceMetadata):
    plan: Plan
    adaptations: list[Adaptation]
    direct_interactions: list[DirectInteraction]
    questions: list[Preference] = Field(max_length=3)


Brief = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Summary(Record):
    borrow: Brief
    omit: Brief
    adjust: Brief


class Option(Record):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    value: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)]


class GuidedPreference(Preference):
    options: list[Option] = Field(min_length=2, max_length=4)
    reason: Brief


class GuidedPlan(ReferencePlan):
    summary: Summary
    questions: list[GuidedPreference] = Field(max_length=3)


Position = Literal["top", "side", "bottom", "inline", "none", "other"]


class Arrangement(Record):
    navigation: Position
    composition: Brief
    space: Brief


class LayoutReview(Record):
    destinations: list[Brief]
    usage: Brief
    placement_quote: str = Field(max_length=360)
    desktop: Arrangement
    alternative: Arrangement
    mobile: Brief


class ConstraintCheck(Record):
    scope: Literal["fixed", "context", "unknown"]
    value_quote: str = Field(max_length=360)
    desktop_navigation: Position | None
    reason: Brief


class ProductAdaptation(Adaptation):
    use_structure: bool = Field(strict=True)
    structure_reason: Brief


class Recommendation(Plan):
    reason: Brief


class ProductPlan(GuidedPlan):
    plan: Recommendation
    constraint_checks: list[ConstraintCheck]
    layout_review: LayoutReview
    adaptations: list[ProductAdaptation]


def plan_schema(request):
    if request.get("product_layout"):
        return ProductPlan
    return GuidedPlan if request.get("guided_selection") else ReferencePlan


def preview_value(kind, value):
    """Only return values that the controller can draw safely on the local page."""
    if kind in LABELS:
        if kind == "content_width" and value == "0px":
            raise ValueError
        return tokens(kind, value)
    if kind == "radius" and re.fullmatch(r"(?:0|[1-9][0-9]{0,2})px", value):
        return {"radius": value}
    if kind == "navigation" and value in {"top", "side", "bottom"}:
        return {"navigation": value}
    if kind == "layout" and value in {"grid", "list", "split", "stack"}:
        return {"layout": value}
    if kind not in {"radius", "navigation", "layout"} and not value:
        return {}
    raise ValueError


def open_preferences(tasks, fixed, *, guided=False):
    keys = {key: text for key, text in {**LABELS, **EXTRA_LABELS}.items() if key not in fixed}
    if not guided:
        keys.pop("radius", None)
    for index, task in enumerate(tasks, 1):
        for pos, decision in enumerate(task.decisions, 1):
            if not decision.quote:
                keys[f"i{index}.{pos}"] = task.scenario + " · " + decision.name
    return keys


def _layout(plan, candidates, choice):
    """Bind scope judgments to the quoted inputs, not to model-supplied property names."""
    if len(plan.constraint_checks) != len(candidates):
        raise InvalidStructuredResponse(f"Return {len(candidates)} constraint_checks in supplied order")
    checks, fixed = [], set()
    review = plan.layout_review
    for index, (row, check) in enumerate(zip(candidates, plan.constraint_checks, strict=True), 1):
        if check.scope == "fixed":
            if not check.value_quote.strip() or check.value_quote not in row["quote"]:
                raise InvalidStructuredResponse(f"constraint_checks {index} needs an exact value from its own quote")
            fixed.add(row["kind"])
        elif check.value_quote:
            raise InvalidStructuredResponse(f"constraint_checks {index} must leave value_quote empty")
        if check.scope == "fixed" and row["kind"] == "navigation":
            if check.desktop_navigation != review.desktop.navigation:
                raise InvalidStructuredResponse("Follow the prescribed desktop navigation position")
        elif check.desktop_navigation is not None:
            raise InvalidStructuredResponse("Only a fixed navigation placement sets desktop_navigation")
        checks.append({"candidate": row, **check.model_dump()})

    def normalize(value):
        return " ".join(value.casefold().split())

    if len(set(map(normalize, review.destinations))) != len(review.destinations):
        raise InvalidStructuredResponse("List each peer destination only once")
    prior = {a["target"]: a for a in choice.get("prior_preferences", [])}
    if review.placement_quote:
        texts = [choice.get("idea", ""), *choice.get("changes", [])]
        if not review.placement_quote.strip() or not any(review.placement_quote in text for text in texts):
            raise InvalidStructuredResponse("placement_quote must come from a user idea or change")
        fixed.add("navigation")
    recommended, other = review.desktop, review.alternative
    position = prior.get("navigation", {}).get("value")
    if position and not review.placement_quote and recommended.navigation != position:
        raise InvalidStructuredResponse("Preserve the user's selected navigation position")
    if normalize(recommended.composition) == normalize(other.composition):
        raise InvalidStructuredResponse("Compare distinct arrangements of the same content")
    if "navigation" in fixed or "navigation" in prior:
        if recommended.navigation != other.navigation:
            raise InvalidStructuredResponse("Keep fixed navigation and compare an open layout choice")
    elif len(review.destinations) >= 2:
        if (recommended.navigation == other.navigation
                or recommended.navigation == "side" and other.navigation != "top"):
            raise InvalidStructuredResponse("Compare different placements. Compare a sidebar recommendation to top")
    return {**review.model_dump(), "constraints": checks}, fixed


def bind(artifacts, references, plan, targets, *, request=None):
    layout = None
    if request and request.get("product_layout"):
        if not isinstance(plan, ProductPlan):
            raise InvalidStructuredResponse("Missing product layout review")
        layout, fixed = _layout(plan, request["constraint_candidates"], request["reference_choice"])
        targets = {k: v for k, v in targets.items() if k not in fixed}
    actual = {item.source: item for item in plan.adaptations}
    if len(actual) != len(plan.adaptations) or actual.keys() != references.keys():
        raise InvalidStructuredResponse(f"Adapt each selected reference exactly once: {list(references)}")
    selected = []
    for key, row in references.items():
        item = actual[key]
        if layout and item.use_structure:
            aspect = request["reference_choice"]["use"][key]
            if (row.get("required_only") or row.get("screen", {}).get("role") == "detail"
                    or aspect in ("配色和字体", "操作与反馈")):
                raise InvalidStructuredResponse(f"{key} permits local adaptation only. Set use_structure=false")
        quote = " ".join(item.quote.split())
        if "document" in row:
            if len(quote) < 12 or quote not in " ".join(artifacts.read(row["document"]).split()):
                raise InvalidStructuredResponse(f"Supply one exact excerpt from selected document {key}")
        elif quote:
            raise InvalidStructuredResponse(f"Leave quote empty for image {key}")
        selected.append({**item.model_dump(exclude={"source"}), "id": key, "url": row["url"],
                         "role": "supporting" if selected else "primary",
                         "kind": "document" if "document" in row else "image"})
    seen = set()
    for question in plan.questions:
        labels = question.options
        if isinstance(question, GuidedPreference):
            labels = [option.label for option in question.options]
            try:
                values = [preview_value(question.target, option.value) for option in question.options]
            except ValueError as exc:
                raise InvalidStructuredResponse(f"Invalid preview values for {question.target}. Follow the visual option formats.") from exc
            if values[0] and len({tuple(v.values()) for v in values}) != len(values):
                raise InvalidStructuredResponse("Use visually distinct values for each option")
            if (layout and question.target == "navigation"
                    and question.options[0].value != layout["desktop"]["navigation"]):
                raise InvalidStructuredResponse("Recommend the same navigation placement in the plan and preferences")
        if (question.target not in targets or question.target in seen or not question.question.strip()
                or len(set(labels)) != len(labels)):
            raise InvalidStructuredResponse("Use unique, open preference targets and distinct options")
        seen.add(question.target)
    bound = {"reference_plan": {"plan": plan.plan.model_dump(), "references": selected},
             "preferences": [q.model_dump() for q in plan.questions]}
    if isinstance(plan, GuidedPlan):
        bound["summary"] = plan.summary.model_dump()
    if layout:
        bound["reference_plan"]["plan"]["layout_review"] = layout
        bound["summary"]["desktop"] = layout["desktop"]["composition"]
        bound["summary"]["reason"] = plan.plan.reason
    return bound
