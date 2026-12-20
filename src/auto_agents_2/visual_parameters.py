"""Bounded comparisons of one visual property on a shared, immutable scene."""
from __future__ import annotations

import re
from math import gcd
from typing import Literal

from pydantic import Field

from .design_direction import Decision, Text
from .models import Record
from .prototype_contract import PROTOTYPE_VIEWPORTS

Kind = Literal["theme", "media_ratio", "density", "columns", "content_width", "emphasis"]
TOKENS = {
    "theme": ["canvas", "surface", "ink", "muted"],
    "emphasis": ["accent", "on-accent"],
    "media_ratio": ["ratio"],
    "density": ["gap"],
    "columns": ["columns"],
    "content_width": ["width"],
}
LABELS = {"theme": "界面主题", "media_ratio": "媒体框比例", "density": "间距",
          "columns": "列数", "content_width": "内容宽度", "emphasis": "主操作强调色"}
NOMINATE = (
    " In visual_scope identify high-impact open visual decisions based on users, content distribution, "
    "tasks and devices. Explain omissions and fixed choices. Use compare_parameters for consequential "
    "open decisions even when only one overall style is suitable. Record fixed_parameters only when the "
    "user explicitly fixes a visual property, with a verbatim quote. Distinguish media aspect ratios "
    "from the shape of their container. Consider theme, media framing, "
    "density, columns, reading width and action emphasis. Do not assume a reference product's values "
    "fit this one. Do not reopen an unchanged baseline or retained design."
)
PLAN = (
    " Plan one controlled study of the most consequential open visual parameters in parameter_brief. "
    "For each choose an exact product origin from parameter_origins. Explain fit and costs against actual "
    "tasks, devices and content. Distinguish inherited values from your judgment. Supply two or three "
    "viable options, preferred first. Respect explicit constraints. For an open theme include light and "
    "dark when relevant. For media compare plausible frames including native aspect ratios and mixed "
    "orientations. Use the same controls in contrasting representative scenes. Set their relative importance from this product's "
    "core workflows, not only the key page. Each scene lists just the parameters it can distinguish. "
    "Cover each parameter. Exclude fixed_parameters. Do not compare combinations. Use the user's language."
)
DRAW = (
    " Write a single static parameters.html for the whole parameter_plan. Include a viewport meta "
    "tag, inline styles and one direct body section per supplied scene with data-aa2-scene equal to its "
    "key (s1, s2, ...). Each section shows one realistic compact state fitting both viewport sizes. "
    "No other body content, scripts, animations or external resources. Use the provided CSS custom "
    "properties in var() for the corresponding styles. Never redefine them. The controller supplies all "
    "defaults, shows one section and varies one parameter at a time. Keep markup and data constant. "
    "For media use aspect-ratio:var(--aa2-ratio) on the frame and show complete representative media."
)
REVIEW = (
    " Independently judge each parameter in parameter_plan using only the parameters.html rows in study_views. Compare the "
    "baseline a to each alternative in the same scene and viewport. A theme-only or ratio-only change "
    "is intentional here. Never attribute a whole composition's success to one variable. Explain what "
    "is visible on both screens, weigh scenes by product importance and state costs and limits. Supply "
    "one parameter_reviews row per kind with the exact scene keys assessed. Use undecided for limited, "
    "ambiguous or missing evidence. Do not request a redraw for parameter preferences."
)
APPLY = (
    " Apply study.parameters.factors by zero-based selected index. These individual decisions take "
    "precedence over incidental sample styles. Preserve user feedback. Explain applied values, departures "
    "and costs in the prototype report. Record provisional options as suggestions with explicit limitations."
)


class FixedParameter(Record):
    kind: Kind
    origin: Text
    quote: Text = Field(description="Exact explicit requirement fixing this UI property. Never infer it from content.")


class Option(Record):
    label: Text
    value: str = Field(max_length=80, description=(
        "For theme use four space-separated #RRGGBB values for canvas, surface, ink, muted. For emphasis "
        "use two #RRGGBB values for accent and on-accent. For media_ratio use W:H integers. For columns use "
        "1..12. Use px for density (gap) or content_width (maximum width)."))
    tradeoff: Text


class Parameter(Record):
    kind: Kind
    origin: Text
    rationale: Text
    options: list[Option] = Field(min_length=2, max_length=3)


class Scene(Record):
    name: Text
    state: Text
    importance: Literal["primary", "secondary"]
    factors: list[Kind] = Field(min_length=1, max_length=3)


class ParameterDecision(Decision):
    parameters: list[Parameter] = Field(min_length=1, max_length=3)
    scenes: list[Scene] = Field(min_length=1, max_length=4)


class Judgment(Record):
    kind: Kind
    scenes: list[str] = Field(max_length=4)
    preferred: Literal["a", "b", "c", "undecided"]
    observations: Text
    tradeoff: Text


class ParameterReview(Record):
    parameter_reviews: list[Judgment] = Field(max_length=3)


def tokens(kind, value):
    """Convert typed design values to a closed set of CSS properties. No arbitrary CSS."""
    value = value.strip()
    if kind in ("theme", "emphasis"):
        parts = value.lower().split()
        if len(parts) != len(TOKENS[kind]) or not all(re.fullmatch(r"#[a-f0-9]{6}", v) for v in parts):
            raise ValueError
    elif kind == "media_ratio":
        if not re.fullmatch(r"[1-9][0-9]{0,3}:[1-9][0-9]{0,3}", value):
            raise ValueError
        w, h = map(int, value.split(":"))
        unit = gcd(w, h)
        parts = [f"{w // unit} / {h // unit}"]
    elif kind == "columns" and re.fullmatch(r"[1-9]|1[0-2]", value):
        parts = [value]
    elif kind in ("density", "content_width") and re.fullmatch(r"(?:0|[1-9][0-9]{0,3})px", value):
        parts = [value]
    else:
        raise ValueError
    return {"--aa2-" + name: v for name, v in zip(TOKENS[kind], parts, strict=True)}


def plan(decision, origins, fixed=()):
    factors, scenes, defaults = {}, {}, {}
    for item in decision.parameters:
        if item.kind in factors or item.origin not in origins or item.kind in fixed:
            raise ValueError
        options = [{**o.model_dump(), "css": tokens(item.kind, o.value)} for o in item.options]
        if len({tuple(o["css"].values()) for o in options}) != len(options):
            raise ValueError
        factors[item.kind] = {**item.model_dump(exclude={"kind"}), "options": options}
        defaults.update(options[0]["css"])
    for i, scene in enumerate(decision.scenes, 1):
        if len(set(scene.factors)) != len(scene.factors):
            raise ValueError
        scenes[f"s{i}"] = scene.model_dump()
    if {k for row in scenes.values() for k in row["factors"]} != set(factors):
        raise ValueError
    return {"factors": factors, "scenes": scenes, "defaults": defaults}


def variants(plan, scene):
    yield "base", "a", plan["defaults"]
    for kind in plan["scenes"][scene]["factors"]:
        for index, option in enumerate(plan["factors"][kind]["options"][1:], 1):
            yield kind, "abc"[index], {**plan["defaults"], **option["css"]}


def conclusions(plan, views, judgments, gap=""):
    """A recommendation requires all matched controls and a visible difference."""
    result = {**plan, "factors": {}, "views": views}
    if gap:
        result["gap"] = gap
    for kind, factor in plan["factors"].items():
        scenes = [name for name, scene in plan["scenes"].items() if kind in scene["factors"]]
        matching = [j for j in judgments if j.kind == kind]
        review = matching[0] if len(matching) == 1 else None
        selected, status = 0, "provisional"
        limitation = gap or check_views(plan, views, kind, scenes)
        if (not limitation and review and sorted(review.scenes) == sorted(scenes)
                and review.preferred in list("abc"[:len(factor["options"])])):
            selected = "abc".index(review.preferred)
            status = "recommended"
        elif not limitation:
            limitation = "评审未形成覆盖全部场景的明确选择"
        result["factors"][kind] = {**factor, "selected": selected, "status": status, "gap": limitation,
                                   "reviews": [j.model_dump() for j in matching]}
    return result


def check_views(plan, views, kind, scenes):
    for scene in scenes:
        for width, height in PROTOTYPE_VIEWPORTS:
            subset = [r for r in views if r["scene"] == scene and r["viewport"] == width and r["kind"] in ("base", kind)]
            expected = [(k, opt, css) for k, opt, css in variants(plan, scene) if k in ("base", kind)]
            if ([(r["kind"], r["option"], r["css"]) for r in subset] != expected
                    or any(r.get("errors") or r["status"] != 200 or r["viewport_height"] != height
                           or (r.get("image_artifact") or {}).get("kind") != "screenshot" for r in subset)):
                return "缺少同一场景的完整双端对照"
            if len({r["image_artifact"]["hash"] for r in subset}) != len(expected):
                return "部分取值未产生可辨的画面差异"
            if any(r.get("clipped") for r in subset):
                return "部分样稿超出视口，截图仅覆盖可见区域"
            if kind in ("theme", "emphasis") and len({r["geometry"] for r in subset}) != 1:
                return "配色变化同时改变了布局"
    return ""
