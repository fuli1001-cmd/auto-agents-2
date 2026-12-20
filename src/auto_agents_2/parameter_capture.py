"""Render controlled visual comparisons without changing the authored prototype or its checks."""
import asyncio
from pathlib import Path

from .design import PreviewServer, preview_context
from .errors import PrototypeBrowserError
from .progress import current_activity
from .prototype_contract import PROTOTYPE_VIEWPORTS
from .util import digest
from .visual_parameters import variants

_APPLY = """({name, css}) => {
    const children = [...document.body.children];
    const shown = children.filter(n => n.dataset.aa2Scene === name);
    if (shown.length !== 1) return null;
    for (const node of children) {
        if (node !== shown[0]) node.style.setProperty('display','none','important');
        else node.style.removeProperty('display');
    }
    const root = document.documentElement;
    for (const [key, value] of Object.entries(css)) root.style.setProperty(key, value, 'important');
    const computed = getComputedStyle(root);
    if (Object.entries(css).some(([k,v]) => computed.getPropertyValue(k).trim() !== v)) return null;
    scrollTo(0,0);
    const rect = n => {
        const {x,y,width,height} = n.getBoundingClientRect();
        return [x,y,width,height];
    };
    const selected = shown[0];
    const [x,y,w,h] = rect(selected);
    if (w <= 0 || h <= 0 || x >= innerWidth || y >= innerHeight || x+w <= 0 || y+h <= 0) return null;
    return [innerWidth, innerHeight, x < 0 || y < 0 || x+w > innerWidth+1 || y+h > innerHeight+1,
            ...[selected,...selected.querySelectorAll('*')].map(rect)];
}"""


async def render(directory: Path, path: str, plan, output: Path):
    """One page per viewport. Reuse each scene's first capture for every applicable baseline."""
    from playwright.async_api import Error, async_playwright

    output.mkdir(parents=True, exist_ok=True)
    rows, errors = [], []
    activity = current_activity.get()
    total = len(PROTOTYPE_VIEWPORTS) * sum(1 for name in plan["scenes"] for _ in variants(plan, name))
    try:
        with PreviewServer(directory) as server:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                try:
                    for width, height in PROTOTYPE_VIEWPORTS:
                        context = await preview_context(browser, server.url, errors, width, height, static=True)
                        try:
                            page = await context.new_page()
                            url = server.url.rstrip("/") + "/" + path
                            response = await page.goto(url, wait_until="networkidle")
                            if not response or response.status != 200 or page.url != url or errors:
                                raise PrototypeBrowserError("参数样稿加载失败", rows)
                            # With page scripts disabled, asynchronous style-load events never fire.
                            await page.evaluate("""() => {
                                const style = document.head.appendChild(document.createElement('style'));
                                style.textContent = '*,*::before,*::after{animation:none!important;'
                                    + 'transition:none!important;scroll-behavior:auto!important}';
                            }""")
                            for name in plan["scenes"]:
                                for kind, option, css in variants(plan, name):
                                    geometry = await asyncio.wait_for(page.evaluate(_APPLY, {"name": name, "css": css}), 10)
                                    if not geometry or geometry[:2] != [width, height]:
                                        continue
                                    image = output / f"{name}-{kind}-{option}-{width}.png"
                                    await page.screenshot(path=str(image), full_page=False, timeout=10000)
                                    if errors or page.url != url:
                                        raise PrototypeBrowserError("参数样稿来源发生变化", rows)
                                    rows.append({"scene": name, "kind": kind, "option": option, "css": css,
                                        "page": Path(path).name, "viewport": width, "viewport_height": height,
                                        "status": response.status, "errors": [], "geometry": digest(geometry),
                                        "clipped": geometry[2],
                                        "screenshot": str(image)})
                                    if activity:
                                        activity.progress(len(rows), total)
                        finally:
                            await context.close()
                finally:
                    await browser.close()
    except (Error, OSError, TimeoutError) as exc:
        raise PrototypeBrowserError("参数样稿浏览器未完成采集", rows,
                                    failure_kind="browser_observation_unconfirmed") from exc
    return rows
