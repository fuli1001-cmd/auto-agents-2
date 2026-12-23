"""Opt-in input profiles and bounded measurements shared by prototype and application checks."""
from __future__ import annotations

import asyncio
import math
from typing import Literal, get_args

BaseAction = Literal["click", "fill", "press", "check", "mouse_down", "expect_visible", "expect_text"]
Action = Literal[BaseAction, "hover", "mouse_leave", "tap", "expect_shown", "expect_hidden", "expect_focused",
                 "measure_layout", "expect_stable", "expect_same_size", "expect_ellipsis", "expect_area_ratio",
                 "reduced_motion", "expect_motion"]
BASE = get_args(BaseAction)
MEASUREMENTS = set(get_args(Action)) - set(BASE) - {"hover", "mouse_leave", "tap", "reduced_motion"}
VERSION = 1
MAX_TARGETS = 100
TOLERANCE = 1

GUIDE = (
    " For input-specific steps set device=mouse (1440px) or touch (390px with touch emulation). "
    "Use both for shared steps. hover and mouse_leave target the hovered element on mouse only, tap on touch only. "
    "Check actual controls with expect_hidden or expect_shown (one attached node, including opacity). "
    "Use press Tab or Shift+Tab from a known anchor then expect_focused on the intended target. "
    "Use measure_layout then expect_stable on the same selector around state changes to compare document "
    "positions and sizes. expect_same_size compares up to 100 visible matches and includes the latest "
    "measure_layout for the same selector, allowing comparisons across lists or states. At least two boxes "
    "are needed. Empty value checks both dimensions, or use width or height. Layout tolerance is one CSS pixel. "
    "expect_ellipsis checks an overflowing single "
    "line with CSS ellipsis. expect_area_ratio checks the visible box intersection with the direct parent "
    "divided by parent area; value is a minimum fraction or min..max in [0,1]. Only assert requested ratios. "
    "expect_motion value running or still inspects animations on one element including its pseudo-elements. "
    "reduced_motion on html with value reduce or no-preference changes the media preference. "
    "End each input path with stable assertions. Use separate routes for different terminal screenshots."
)


class UIMismatch(AssertionError):
    """The controller observed an actual disagreement with a declared check."""


def device_for(width):
    return "touch" if width == 390 else "mouse"


def scope(step):
    if isinstance(step, dict):
        action, device = step["action"], step.get("device", "both")
    else:
        action, device = step.action, step.device
    if action in {"hover", "mouse_leave"}:
        return "mouse"
    if action == "tap":
        return "touch"
    return device


def steps_for(sequence, width):
    return [step for step in sequence if scope(step) in ("both", device_for(width))]


def terminal_start(sequence):
    """The trailing assertions of one route on one device are rechecked during capture."""
    for index in range(len(sequence) - 1, -1, -1):
        step = sequence[index]
        if not (step["action"] if isinstance(step, dict) else step.action).startswith("expect_"):
            return index + 1
    return 0


def enhanced(sequence):
    for step in sequence:
        action = step["action"] if isinstance(step, dict) else step.action
        if action not in BASE or scope(step) != "both":
            return True
    return False


def ratio_limits(value):
    try:
        low, separator, high = value.partition("..")
        interval = float(low), float(high) if separator else 1.0
        if 0 <= interval[0] <= interval[1] <= 1:
            return interval
    except ValueError:
        pass
    raise ValueError("expect_area_ratio needs a fraction or min..max in [0,1]")


def validate(step):
    if step.device not in ("both", scope(step)):
        raise ValueError(f"{step.action} is only available on {scope(step)}")
    if step.action == "expect_area_ratio":
        ratio_limits(step.value)
    if step.action == "reduced_motion" and step.selector != "html":
        raise ValueError("reduced_motion applies to the page. Set selector to html")
    choices = {"expect_same_size": ("", "width", "height"), "expect_motion": ("running", "still"),
               "reduced_motion": ("reduce", "no-preference")}
    if step.action in choices and step.value not in choices[step.action]:
        raise ValueError(f"{step.action} requires one of {choices[step.action]}")


async def input_profile(page, width):
    observed = await page.evaluate("""() => ({
        hover: matchMedia('(hover:hover)').matches,
        coarse: matchMedia('(pointer:coarse)').matches,
        touch: navigator.maxTouchPoints > 0
    })""")
    if observed != expected_profile(width):
        raise RuntimeError("Browser input capabilities do not match the requested viewport")
    return {"version": VERSION, "device": device_for(width), "input": observed, "measurements": []}


def expected_profile(width):
    touch = device_for(width) == "touch"
    return {"hover": not touch, "coarse": touch, "touch": touch}


async def leave(page, locator):
    await locator.wait_for(state="visible", timeout=10000)
    point = await locator.evaluate("""node => {
        if (!node.matches(':hover')) return null;
        const rect = node.getBoundingClientRect();
        for (const [x,y] of [[1,1],[innerWidth-2,1],[1,innerHeight-2],[innerWidth-2,innerHeight-2]]) {
            if ((x < rect.left || x >= rect.right || y < rect.top || y >= rect.bottom) &&
                !node.contains(document.elementFromPoint(x,y))) return [x,y];
        }
        return null;
    }""")
    if point is None:
        raise UIMismatch("mouse_leave requires a hovered target and an outside point")
    await page.mouse.move(*point)
    if await locator.evaluate("node => node.matches(':hover')"):
        raise UIMismatch("Pointer is still over the selected element")


# Only browser-computed measurements leave the page. No candidate JavaScript, text,
# form values or arbitrary attributes are accepted as an assertion result.
_SAMPLE = """async (nodes, {kind, limit}) => {
    if (!nodes.length || nodes.length > limit) return {count:nodes.length};
    const visible = el => el.checkVisibility({opacityProperty:true, visibilityProperty:true}) &&
        el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0;
    const first = nodes[0];
    const sample = {count:nodes.length, shown:nodes.every(visible)};
    if (kind === 'expect_focused') sample.focused = first === document.activeElement;
    if (kind === 'expect_ellipsis') {
        const css = getComputedStyle(first);
        sample.ellipsis = css.textOverflow === 'ellipsis' && css.whiteSpace === 'nowrap' &&
            ['hidden','clip'].includes(css.overflowX);
        sample.widths = [first.clientWidth,first.scrollWidth];
    }
    if (['measure_layout','expect_stable','expect_same_size','expect_area_ratio'].includes(kind)) {
        sample.rects = nodes.map(node => {
            const r = node.getBoundingClientRect();
            return [r.left + scrollX,r.top + scrollY,r.width,r.height];
        });
    }
    if (kind === 'expect_area_ratio') {
        sample.ratios = nodes.map(node => {
            const r = node.getBoundingClientRect(), p = node.parentElement?.getBoundingClientRect();
            if (!p || !p.width || !p.height) return null;
            const w = Math.max(0,Math.min(r.right,p.right)-Math.max(r.left,p.left));
            const h = Math.max(0,Math.min(r.bottom,p.bottom)-Math.max(r.top,p.top));
            return (w*h)/(p.width*p.height);
        });
    }
    if (kind === 'expect_motion') {
        sample.reduced = matchMedia('(prefers-reduced-motion:reduce)').matches;
        const active = () => first.getAnimations({subtree:true}).filter(a =>
            a.effect?.target === first && a.playState === 'running' &&
            a.effect.getComputedTiming().progress !== null);
        const before = new Map(active().map(a=>[a,a.currentTime]));
        await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
        const after = active();
        sample.running = after.length;
        sample.advancing = after.some(a=>before.has(a) && a.currentTime !== before.get(a) &&
            a.playbackRate !== 0 && a.effect.getComputedTiming().duration > 0);
    }
    return sample;
}"""


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def satisfied(action, value, sample, baseline):
    count = sample.get("count")
    if type(count) is not int or not 1 <= count <= MAX_TARGETS:
        return False
    if action == "expect_hidden":
        return count == 1 and sample.get("shown") is False
    if sample.get("shown") is not True:
        return False
    if action == "expect_shown":
        return count == 1
    if action == "expect_focused":
        return count == 1 and sample.get("focused") is True
    if action == "expect_ellipsis":
        width, content = sample["widths"]
        return (count == 1 and sample["ellipsis"] is True and _number(width) and _number(content)
                and 0 < width < content)
    if action == "expect_motion":
        if count != 1 or type(sample["running"]) is not int:
            return False
        if value == "running":
            return sample["advancing"] is True and sample["running"] > 0
        return value == "still" and sample["running"] == 0 and sample["advancing"] is False
    rects = sample["rects"]
    if (len(rects) != count or any(len(r) != 4 or not all(map(_number, r)) or min(r[2:]) <= 0 for r in rects)):
        return False
    if action == "expect_same_size":
        axes = {"width": (2,), "height": (3,), "": (2, 3)}[value]
        group = [*(baseline or []), *rects]
        return len(group) >= 2 and all(max(r[i] for r in group) - min(r[i] for r in group) <= TOLERANCE for i in axes)
    if action == "expect_stable":
        return bool(baseline and len(baseline) == count and all(
            abs(a - b) <= TOLERANCE for prev, now in zip(baseline, rects) for a, b in zip(prev, now)))
    if action == "expect_area_ratio":
        low, high = ratio_limits(value)
        return len(sample["ratios"]) == count and all(_number(n) and low <= n <= high for n in sample["ratios"])
    return action == "measure_layout"


async def measure(locator, step, baseline):
    # Permit short CSS transitions and asynchronous rendering. Require an actual
    # observation before calling a mismatch; transport and script errors propagate.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    while True:
        async with asyncio.timeout(4):
            sample = await locator.evaluate_all(_SAMPLE, {"kind": step.action, "limit": MAX_TARGETS})
        if satisfied(step.action, step.value, sample, baseline):
            return sample
        if loop.time() >= deadline:
            raise UIMismatch(f"{step.action} failed for {step.selector}: {str(sample)[:550]}")
        await asyncio.sleep(0.05)


def matches(row, sequence):
    """Verify supplied observations against their exact per-device sequence."""
    width = row["viewport"]
    expected = steps_for(sequence, width)
    if row.get("actions") != expected:
        return False
    if not enhanced(sequence):
        return "ui_checks" not in row
    checks = row.get("ui_checks")
    if (not isinstance(checks, dict) or checks.get("version") != VERSION
            or checks.get("device") != device_for(width) or checks.get("input") != expected_profile(width)):
        return False
    observations = checks.get("measurements")
    if not isinstance(observations, list):
        return False
    samples = iter(observations)
    baselines = {}
    reduced = False
    try:
        for index, action in enumerate(expected):
            if action["action"] == "reduced_motion":
                reduced = action["value"] == "reduce"
            if action["action"] not in MEASUREMENTS:
                continue
            sample = next(samples)
            if action["action"] == "expect_motion" and sample.get("reduced") is not reduced:
                return False
            if type(sample["index"]) is not int or sample["index"] != index:
                return False
            if not satisfied(action["action"], action["value"], sample, baselines.get(action["selector"])):
                return False
            if action["action"] == "measure_layout":
                baselines[action["selector"]] = sample["rects"]
        return len(observations) == sum(a["action"] in MEASUREMENTS for a in expected)
    except (KeyError, TypeError, ValueError, StopIteration, AttributeError, OverflowError):
        return False
