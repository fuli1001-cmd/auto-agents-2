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

NOMINATE = (
    " Identify the product type, primary content and tasks. Recommend up to five suitable, distinct "
    "specific interfaces for the SAME representative key_page task in different products. Prioritize "
    "comparable full screens with enough visible content to choose the overall design. Prefer official "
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
    "Do not infer fixed spacing from a text line count, or color from content priority. Leave compare_parameters "
    "and explore false. Do not edit files."
)
GUIDE = (
    " In the same answer give a short user-facing summary: borrow (what to keep), omit (what to leave "
    "out), adjust (how to fit this product). Avoid jargon, URLs and new requirements. For an original "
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
    "The controller adds delegation and free text. No alternate designs, trial pages or edits."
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


def plan_schema(request):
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


def bind(artifacts, references, plan, targets):
    actual = {item.source: item for item in plan.adaptations}
    if len(actual) != len(plan.adaptations) or actual.keys() != references.keys():
        raise InvalidStructuredResponse(f"Adapt each selected reference exactly once: {list(references)}")
    selected = []
    for key, row in references.items():
        item = actual[key]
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
        if (question.target not in targets or question.target in seen or not question.question.strip()
                or len(set(labels)) != len(labels)):
            raise InvalidStructuredResponse("Use unique, open preference targets and distinct options")
        seen.add(question.target)
    return {"reference_plan": {"plan": plan.plan.model_dump(), "references": selected},
            **({"summary": plan.summary.model_dump()} if isinstance(plan, GuidedPlan) else {}),
            "preferences": [q.model_dump() for q in plan.questions]}
