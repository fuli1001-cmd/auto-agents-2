from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import threading
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

from . import browser_checks
from .cleanup import finalize_async
from .design_index import INDEX_VERSION, RAW, REPOSITORY, index_documents, search_order
from .errors import AA2Error, PrototypeBrowserError, PrototypeBrowserStartupError
from .evidence import NODE_RUNTIME_CACHES
from .models import validate_browser_actions
from .network import OWNERSHIP_FAILURE, PreviewProxy, preview_owner
from .process_ownership import PreviewOwnershipError
from .preview_command import PORT, preview_argv_template
from .progress import capture_output, current_activity
from .prototype_contract import PROTOTYPE_VIEWPORTS
from .prototype_downloads import DownloadBudget, PassiveDownloads
from .safe_files import directory_fd, regular_file
from .sandbox import SandboxRunner
from .util import async_file_lock, atomic_write, digest, identifier, scrub_text

PROTOTYPE_BROWSER_VERSION = 14
BROWSER_RUNTIME = {}
APPLICATION_VIEWPORTS = ((1440, 900), (390, 844))


class CatalogUnavailable(AA2Error):
    """An optional catalog source is temporarily unreachable."""


class DesignCatalog:
    def __init__(self, cache: Path, sandbox: SandboxRunner | None = None, *, proxy=None):
        self.proxy = proxy
        self.cache = cache
        self.sandbox = sandbox or SandboxRunner(cache)

    async def candidates(self, requirement_text: str) -> list[dict]:
        index = self.cache / "index.json"
        data = json.loads(index.read_text()) if index.exists() else {}
        if data.get("source") != "git-commit" or (
                (self.cache / "repository/.git").is_dir() and data.get("profile_version") != INDEX_VERSION):
            data = await self._git_catalog(data) if data.get("source") == "git-commit" else await self._git_catalog()
            atomic_write(index, json.dumps(data))
        return self._candidates(data, requirement_text)

    @classmethod
    async def project_candidates(cls, shared, resources, sandbox, rid, requirement_text, *, proxy=None):
        if not shared.enabled:
            path = resources.store.root / "cache/design"
            resources.register(path, "cache", rid)
            return await cls(path, sandbox, proxy=proxy).candidates(requirement_text)
        from .shared_cache import read_json

        shared.initialize()
        target = shared.root / "catalogs/awesome-design-md"
        async with async_file_lock(shared.root / "locks/design-catalog.lock"):
            if target.exists():
                data = read_json(target / "index.json")
                if data.get("profile_version") != INDEX_VERSION and (target / "repository/.git").is_dir():
                    data = await cls(target, sandbox, proxy=proxy)._git_catalog(data)
                    atomic_write(target / "index.json", json.dumps(data))
            else:
                with resources.temporary("design-catalog") as scratch:
                    data = await cls(scratch, sandbox, proxy=proxy)._git_catalog()
                    candidates = cls._candidates(data, requirement_text)
                    atomic_write(scratch / "index.json", json.dumps(data))
                    stage = shared.root / "staging" / identifier("design-catalog")
                    shutil.copytree(scratch, stage)
                    stage.rename(target)
                    return candidates
        return cls._candidates(data, requirement_text)

    @staticmethod
    def _candidates(data, requirement_text):
        import re

        sha = data.get("sha", "")
        if data.get("source") != "git-commit" or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise AA2Error("Design catalog lacks a pinned Git commit")
        paths = [n["path"] for n in data.get("tree", []) if n["path"].endswith("DESIGN.md")]
        if not paths:
            raise AA2Error("Design catalog contains no DESIGN.md files")
        profiles = data.get("profiles", {})
        paths.sort(key=search_order(profiles, requirement_text))
        return [{**profiles.get(p, {}), "path": p, "url": f"{RAW}{sha}/{quote(p)}",
                 "revision": sha} for p in paths]

    async def _git_catalog(self, existing=None):
        """Resolve an actual commit through public Git, without relying on API quota."""
        self.cache.mkdir(parents=True, exist_ok=True)
        repo = self.cache / "repository"
        variables = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

        route = []
        if self.proxy is not None:
            variables = {k: v for k, v in variables.items() if k.lower() not in {
                'all_proxy', 'http_proxy', 'https_proxy', 'no_proxy', 'git_config_parameters', 'git_config_count'}}
            route = ['-c', 'http.proxy=' + self.proxy, '-c', 'http.followRedirects=false']

        variables.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")

        async def command(args, batch=None):
            if args[0] != "clone":
                args = ["-C", str(repo), *args]
            process = await self.sandbox.spawn(["git", *route, "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null", *args],
                                               self.cache, variables, [repo])
            try:
                async with asyncio.timeout(120):
                    if batch:
                        process.stdin.write(batch)
                    stdout, stderr = await capture_output(process)
                if process.returncode:
                    detail = stderr.decode(errors="replace")[-1500:]
                    if any(message in detail.lower() for message in (
                            "could not resolve", "failed to connect", "connection timed out",
                            "connection reset", "couldn't connect", "502", "503", "504")):
                        raise CatalogUnavailable("Design catalog could not be reached on the selected route")
                    raise AA2Error("Design catalog Git fetch failed: " + detail)
                return stdout
            finally:
                await self.sandbox.stop(process)

        if not (repo / ".git").exists():
            if repo.exists():
                shutil.rmtree(repo)
            await command(["clone", "--depth", "1", "--filter=blob:limit=1m", "--no-checkout",
                           "--single-branch", "--branch", "main", REPOSITORY, str(repo)])
        if existing is None:
            sha = (await command(["rev-parse", "HEAD"])).decode().strip()
            paths = (await command(["ls-tree", "-r", "--name-only", "-z", sha])).decode().split("\0")
            existing = {"source": "git-commit", "sha": sha, "tree": [{"path": path} for path in paths if path]}
        return await index_documents(self.cache, existing, command)


class PreviewServer:
    def __init__(self, directory: Path, *, preview_link=None):
        from .candidate_workspace import require_execution_access
        require_execution_access(directory)
        directory = directory.absolute()
        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_head(self):
                try:
                    if preview_link is not None and self.path.startswith("/open/"):
                        target = preview_link(self.path)
                        if not target:
                            self.send_error(404, "Unknown prototype page")
                            return None
                        self.send_response(302)
                        self.send_header("Location", target)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return None
                    path = Path(self.translate_path(self.path))
                    path.relative_to(directory.absolute())
                    # Every parent and the final component are opened without following links.
                    with directory_fd(path.parent) as parent:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            with directory_fd(path) as folder:
                                parsed = urlsplit(self.path)
                                if not parsed.path.endswith("/"):
                                    self.send_response(301)
                                    self.send_header("Location", urlunsplit(parsed._replace(path=parsed.path + "/")))
                                    self.send_header("Content-Length", "0")
                                    self.end_headers()
                                    return None
                                stream = None
                                for name in ("index.html", "index.htm"):
                                    try:
                                        stream = regular_file(folder, name)
                                        path = path / name
                                        break
                                    except FileNotFoundError:
                                        continue
                                if stream is None:
                                    raise FileNotFoundError("Directory index unavailable")
                        else:
                            stream = regular_file(parent, path.name)
                    try:
                        self.send_response(200)
                        self.send_header("Content-type", self.guess_type(str(path)))
                        self.send_header("Content-Length", str(os.fstat(stream.fileno()).st_size))
                        self.end_headers()
                        return stream
                    except BaseException:
                        stream.close()
                        raise
                except (OSError, ValueError):
                    self.send_error(404, "Preview file unavailable")
                    return None
        handler = functools.partial(Handler, directory=str(directory))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self.server.server_port}/"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


class RenderedTextMismatch(AssertionError):
    """The page rendered exactly one visible target with different text."""


class RenderedTargetAbsent(AssertionError):
    """The last successful DOM observation found a missing or hidden target."""


async def _expect_rendered_text(locator, expected, *, targets=None):
    """One atomic layout/text observation per retry; not a pixel visibility proof."""
    from playwright.async_api import Error

    observation = None
    deadline = asyncio.timeout(10)
    try:
        async with deadline, AsyncExitStack() as probe:
            while True:
                try:
                    # A handle is evidence of identity only if it is still the unique
                    # element at the instant the rendered-text predicate succeeds.
                    target = None
                    if targets is not None:
                        await probe.aclose()
                        handles = await locator.first.element_handles()
                        if handles:
                            target = handles[0]
                            probe.push_async_callback(target.dispose)
                    observation = await locator.evaluate_all(r"""(elements, [expected, target]) => {
                        try {
                            const normalize = s => s.replace(/[\u200b\u00ad]/g, '').trim().replace(/\s+/g, ' ');
                            const hasBox = rects => [...rects].some(r => r.width > 0 && r.height > 0);
                            const textBox = node => {
                                const range = node.ownerDocument.createRange();
                                range.selectNodeContents(node);
                                return hasBox(range.getClientRects());
                            };
                            const visible = element => {
                                if (!element.isConnected) return false;
                                const style = getComputedStyle(element);
                                if (style.display === 'contents') {
                                    return [...element.childNodes].some(node =>
                                        node.nodeType === Node.TEXT_NODE ? style.visibility === 'visible' && textBox(node) :
                                        node.nodeType === Node.ELEMENT_NODE && visible(node));
                                }
                                if (style.visibility !== 'visible') return false;
                                if (element.checkVisibility && !element.checkVisibility({visibilityProperty:true})) return false;
                                return hasBox(element.getClientRects());
                            };
                            if (elements.length !== 1) return {count:elements.length, matches:false};
                            const element = elements[0];
                            if (!visible(element)) return {count:1, visible:false, matches:false};
                            let text;
                            if (element instanceof HTMLInputElement && ['button', 'submit', 'reset'].includes(element.type)) {
                                text = element.value;
                            } else if (element instanceof HTMLElement) {
                                text = element.innerText;
                            } else if (element instanceof SVGElement) {
                                // SVG has no innerText. Read only layout-bearing text nodes,
                                // excluding non-rendered title/desc and hidden descendants.
                                text = '';
                                const walker = element.ownerDocument.createTreeWalker(element, NodeFilter.SHOW_TEXT);
                                while (walker.nextNode()) {
                                    const node = walker.currentNode;
                                    if (getComputedStyle(node.parentElement).visibility === 'visible' && textBox(node))
                                        text += node.textContent;
                                }
                            } else {
                                return {count:1, visible:true, unsupported:element.namespaceURI, matches:false};
                            }
                            const label = normalize(text), matches = label === normalize(expected);
                            return {count:1, visible:true, text:text.slice(0, 500),
                                    observedLabel:matches && element === target ? label : null, matches};
                        } catch (error) {
                            // Page-thrown strings can equal driver lifecycle errors.
                            // Preserve their origin before Playwright serializes them.
                            let message = null;
                            try {
                                const detail = typeof error === 'string' ? error : error?.message;
                                if (typeof detail === 'string') message = detail.slice(0, 500);
                            } catch { /* Unreadable details still mean script failure. */ }
                            return {script_error: {type: typeof error, message}};
                        }
                    }""", [expected, target])
                except Error as exc:
                    # evaluate_all has no native assertion retry. Re-resolve the
                    # locator after only these canonical driver lifecycle errors.
                    # Predicate exceptions instead return the explicit script marker.
                    message = exc.message.removeprefix("Locator.evaluate_all: ")
                    if message not in {
                        "Execution context was destroyed, most likely because of a navigation",
                        "Execution context was destroyed, most likely because of a navigation.",
                        "Frame was detached",
                    }:
                        raise
                    observation = {"transient_error": message}
                    await asyncio.sleep(.1)
                    continue
                if "script_error" in observation:
                    # Outside the driver-error catch: this action must fail, not retry.
                    raise Error(f"expect_text page script failed during rendered-text observation: {observation['script_error']}")
                if observation["count"] > 1:
                    raise AssertionError("expect_text requires one element; selector matched multiple elements")
                if observation["matches"]:
                    if target is not None and observation.get("observedLabel") is not None:
                        targets.push_async_callback(probe.pop_all().aclose)
                        return target, observation["observedLabel"]
                    return None
                await asyncio.sleep(.1)
    except TimeoutError:
        if not deadline.expired():
            raise
        mismatch = observation and observation.get("visible") and "text" in observation
        absent = observation and (observation.get("count") == 0 or observation.get("visible") is False)
        failure = RenderedTextMismatch if mismatch else RenderedTargetAbsent if absent else AssertionError
        raise failure(f"Expected visible rendered text {expected!r}; last observation: {observation}") from None


def _terminal_start(sequence):
    index = len(sequence)
    while index and sequence[index - 1].action.startswith("expect_"):
        index -= 1
    return index


async def _record_transition(row, prior, index, target, label):
    """Retire only a proven earlier label of the very same control, before any capture."""
    frame = await target.owner_frame()
    if frame is None:
        return
    previous = prior.setdefault(frame, {})
    different = {i: node for i, (node, before) in previous.items() if before != label}
    if different:
        matches = await target.evaluate("""(current, nodes) => {
            const same = [];
            for (let i = 0; i < nodes.length; i++) same[i] = current === nodes[i];
            return same;
        }""", list(different.values()))
        for position, same in zip(different, matches, strict=True):
            if same is True:
                row.setdefault("intermediate_assertions", []).append({"index": position, "superseded_by": index})
                del previous[position]
    previous[index] = (target, label)


async def _interaction_sample(anchor, index):
    """Re-resolve a declared selector after rendering. Never read form values or page text."""
    from playwright.async_api import Error

    try:
        async with asyncio.timeout(3):
            sample = await anchor.evaluate_all("""nodes => {
                const rect = nodes.length === 1 ? nodes[0].getBoundingClientRect() : null;
                const active = document.activeElement;
                return {scroll: [scrollX, scrollY], matches: nodes.length,
                    bounds: rect && [rect.x, rect.y, rect.width, rect.height],
                    focus: active && {tag: active.tagName, id: active.id.slice(0, 100)}};
            }""")
    except (Error, TimeoutError):
        return {"after": index, "unavailable": True}
    return {"after": index, **sample}


async def exercise(page, actions, route, completed=None, downloads=None, *, row=None, observe_interactions=False,
                   baselines=None):
    validate_browser_actions(actions, recheck=baselines is not None)
    if completed is None:
        completed = []
    sequence = [a for a in actions if a.route == route]
    if browser_checks.enhanced(sequence):
        width = (row or {}).get("viewport") or page.viewport_size["width"]
        sequence = browser_checks.steps_for(sequence, width)
        if row is not None and "ui_checks" not in row:
            row["ui_checks"] = await browser_checks.input_profile(page, width)
    if baselines is None:
        baselines = {}
    start = _terminal_start(sequence)
    # A leading visibility assertion names the context element, not the transient action target.
    anchor = None
    if (observe_interactions and row is not None and 1 < start < len(sequence)
            and sequence[0].action == "expect_visible" and sequence[start - 1].action != "mouse_down"
            and re.fullmatch(r"interaction:(?:i[1-9][0-9]*|trial)", sequence[0].value)):
        anchor = page.locator(sequence[0].selector)
    track = (row is not None and not (start and sequence[start - 1].action == "mouse_down")
             and len({a.value for a in sequence[start:] if a.action == "expect_text"}) > 1)
    prior = {}
    async with AsyncExitStack() as handles:
        if track:
            # A Frame can survive navigation. Its old document's handles cannot.
            def forget(frame):
                prior.pop(frame, None)

            page.on("framenavigated", forget)
            handles.callback(page.remove_listener, "framenavigated", forget)
        for index, step in enumerate(sequence):
            if downloads is not None:
                downloads.window = {"phase": "action", "action_index": index, "action": step.model_dump()}
            locator = page.locator(step.selector)
            if step.action == "expect_visible":
                await locator.wait_for(state="visible", timeout=10000)
            elif step.action == "expect_text":
                observed = await _expect_rendered_text(locator, step.value,
                                                       targets=handles if track and index >= start else None)
                if observed:
                    await _record_transition(row, prior, index, *observed)
            elif step.action == "mouse_down":
                await locator.hover(timeout=10000)
                await page.mouse.down(button="left")
            elif step.action == "mouse_leave":
                await browser_checks.leave(page, locator)
            elif step.action == "reduced_motion":
                await page.emulate_media(reduced_motion=step.value)
            elif step.action in browser_checks.MEASUREMENTS:
                sample = await browser_checks.measure(locator, step, baselines.get(step.selector))
                if row is not None:
                    row["ui_checks"]["measurements"].append({"index": index, **sample})
                if step.action == "measure_layout":
                    baselines[step.selector] = sample["rects"]
            elif step.action in {"fill", "press"}:
                await getattr(locator, step.action)(step.value, timeout=10000)
            elif step.action in {"click", "check", "hover", "tap"}:
                await getattr(locator, step.action)(timeout=10000)
            else:
                raise ValueError("Unrecognized browser action")
            completed.append(step.model_dump())
            if downloads is not None:
                await downloads.after_action(settle=not step.action.startswith("expect_"))
            if anchor is not None and (index == 0 or index == len(sequence) - 1 or
                                       not sequence[index + 1].action.startswith("expect_")):
                trace = row.setdefault("interaction_trace", [])
                trace.append(await _interaction_sample(anchor, index))
    return completed


async def capture_page(page, image, row, actions=()):
    """Capture intact viewport images; Chromium's beyond-viewport capture can resize to 1x1.

    Preserve the immediate final-state image and record additional scroll positions
    for content below/outside it. Never resize, navigate, crop or stitch the evidence.
    Keep the caret: Playwright hiding it edits field styles and can trigger the
    application's mutation observers before its terminal state is rechecked.
    """
    async def geometry():
        return await page.evaluate("""() => ({x: scrollX, y: scrollY, width: innerWidth, height: innerHeight,
            content_width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
            content_height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0)})""")

    initial = await geometry()
    await page.screenshot(path=str(image), full_page=False, caret="initial")
    row.update(screenshot=str(image), viewport_height=initial["height"], capture_mode="viewport_tiles",
               capture_origin=initial, tiles=[])
    if row["errors"]:
        return
    sequence = browser_checks.steps_for([a for a in actions if a.route == row["route"]], initial["width"])
    intermediate = {r["index"] for r in row.get("intermediate_assertions", [])}
    indexes = [i for i in range(_terminal_start(sequence), len(sequence)) if i not in intermediate]
    terminal = [sequence[i] for i in indexes]
    baselines = {sequence[item["index"]].selector: item["rects"]
                 for item in row.get("ui_checks", {}).get("measurements", [])
                 if sequence[item["index"]].action == "measure_layout"}

    async def recheck():
        from playwright.async_api import TimeoutError as BrowserTimeout

        checked = []
        try:
            await exercise(page, terminal, row["route"], checked, baselines=baselines)
        except Exception as exc:
            if len(checked) < len(terminal):
                index = indexes[len(checked)]
                action = sequence[index]
                failure = row["failed_recheck"] = {"index": index, "action": action.model_dump(),
                    "mismatch": isinstance(exc, (RenderedTextMismatch, RenderedTargetAbsent, browser_checks.UIMismatch))}
                if action.action == "expect_visible" and isinstance(exc, BrowserTimeout):
                    # A timeout alone doesn't establish that the target disappeared.
                    failure["mismatch"] = not await page.locator(action.selector).is_visible()
            raise

    width, height = initial["width"], initial["height"]
    if width <= 0 or height <= 0:
        raise AA2Error("Screenshot viewport has no area")
    xs = sorted({min(x, max(0, initial["content_width"] - width))
                 for x in range(0, initial["content_width"], width)})
    ys = sorted({min(y, max(0, initial["content_height"] - height))
                 for y in range(0, initial["content_height"], height)})
    if len(xs) * len(ys) > 64:
        raise AA2Error("Page exceeds the 64 viewport screenshot capture limit")
    try:
        await recheck()
        for y in ys:
            for x in xs:
                if (x, y) == (initial["x"], initial["y"]):
                    continue
                # scrollTo updates coordinates synchronously, but controls can change
                # visibility or move in a scroll handler before the next paint.
                async with asyncio.timeout(4):
                    await page.evaluate("""async p => {
                        scrollTo({left:p.x, top:p.y, behavior:'instant'});
                        await new Promise(resolve => requestAnimationFrame(resolve));
                    }""", {"x": x, "y": y})
                current = await geometry()
                if (any(current[k] != initial[k] for k in ("width", "height", "content_width", "content_height"))
                        or abs(current["x"] - x) > 1 or abs(current["y"] - y) > 1):
                    raise AA2Error("Page geometry changed during screenshot capture")
                await recheck()
                tile = image.with_name(image.stem + f"-tile-{len(row['tiles'])}.png")
                await page.screenshot(path=str(tile), full_page=False, caret="initial")
                row["tiles"].append({"screenshot": str(tile), **current})
                await recheck()
    finally:
        await finalize_async(lambda: page.evaluate(
            "p => scrollTo({left: p.x, top: p.y, behavior: 'instant'})", initial), original=sys.exception())
    await recheck()


def _capture_failure(row):
    recheck = row.get("failed_recheck")
    if not recheck:
        return "browser_capture"
    if recheck["mismatch"] and len(row["errors"]) == 1:
        return "prototype_terminal_mismatch"
    return "browser_observation_unconfirmed"


def prototype_routes(directory: Path, actions) -> list[tuple[str, str]]:
    """Pair declared routes with local URLs; retain declarations as evidence identities."""
    pages = {"/" + p.relative_to(directory).as_posix(): p for p in sorted(directory.rglob("*.html"))}
    routes = {}
    for action in actions:
        route = action.route
        parsed = urlsplit(route)
        path = unquote(parsed.path)
        if (parsed.scheme or parsed.netloc or not path.startswith("/") or path.startswith("//")
                or "\\" in path or any(p in {".", ".."} for p in path.split("/"))):
            raise AA2Error(f"Prototype route must be a local path: {route}")
        if path.endswith("/"):
            path += "index.html"
        target = path
        if target not in pages:
            # Support old proposals rooted at a single nested prototype directory.
            matches = [p for p in pages if p.endswith(path)] if path.count("/") == 1 else []
            if len(matches) != 1:
                raise AA2Error(f"Prototype route is missing or ambiguous: {route}; use a path relative to design/prototypes")
            target = matches[0]
        if not pages[target].resolve().is_relative_to(directory.resolve()):
            raise AA2Error(f"Prototype route escapes its directory: {route}")
        routes[route] = urlunsplit(("", "", quote(target, safe="/"), parsed.query, parsed.fragment))
    for path in pages:
        if not pages[path].resolve().is_relative_to(directory.resolve()):
            raise AA2Error(f"Prototype page escapes its directory: {path}")
        resolved = quote(path, safe="/")
        if resolved not in routes.values():
            routes.setdefault(path, resolved)
    if not routes:
        raise AA2Error("Prototype has no HTML pages")
    return list(routes.items())


class PreviewContext:
    def __init__(self, context, proxy):
        self.context, self.proxy = context, proxy

    def __getattr__(self, name):
        return getattr(self.context, name)

    async def close(self):
        try:
            await self.context.close()
        except BaseException as exc:
            try:
                await self.proxy.close()
            except BaseException as cleanup:
                exc.add_note("Preview proxy cleanup failed: " + type(cleanup).__name__)
            raise
        else:
            await self.proxy.close()


async def preview_context(browser, origin, errors, width, height, *, static=False, touch=False):
    """Apply the same network boundary to every page, popup and socket."""
    expected = urlsplit(origin)
    def local(url):
        parsed = urlsplit(url)
        scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
        return scheme == expected.scheme and parsed.hostname == expected.hostname and parsed.port == expected.port

    proxy = await PreviewProxy(origin, errors).start()
    context = None
    try:
        context = await browser.new_context(viewport={"width": width, "height": height}, service_workers="block",
                                            **({"has_touch": True} if touch else {}),
                                            **({"java_script_enabled": False, "accept_downloads": False,
                                                "reduced_motion": "reduce"} if static else {}),
                                            proxy={"server": proxy.url, "bypass": "<-loopback>"})
        context.on("close", proxy.stop)
        async def route(request):
            if local(request.request.url):
                await request.continue_()
            else:
                errors.append("Preview attempted external request")
                await request.abort()
        async def websocket(socket):
            if local(socket.url):
                socket.connect_to_server()
            else:
                errors.append("Preview attempted external WebSocket request")
                await socket.close()
        await context.route("**/*", route)
        await context.route_web_socket("**/*", websocket)
        return PreviewContext(context, proxy)
    except BaseException as exc:
        try:
            if context is not None:
                await context.close()
        except BaseException as cleanup:
            exc.add_note("Browser context cleanup failed: " + type(cleanup).__name__)
        finally:
            try:
                await proxy.close()
            except BaseException as cleanup:
                exc.add_note("Preview proxy cleanup failed: " + type(cleanup).__name__)
        raise


async def inspect_prototype(directory: Path, output: Path, actions=()) -> list[dict]:
    """Render static pages in a real browser; save screenshots before human approval."""
    from .candidate_workspace import require_execution_access
    require_execution_access(directory)
    results = []
    try:
        return await _observe_prototype(directory, output, actions, results)
    except OSError as exc:
        raise PrototypeBrowserError("Prototype browser environment failed: " + scrub_text(str(exc)), results,
                                    failure_kind="browser_setup") from exc


async def _observe_prototype(directory, output, actions, results):
    try:
        from playwright.async_api import Error as PlaywrightError, async_playwright
    except ImportError as exc:
        raise PrototypeBrowserStartupError("Install aa2[browser] in the aa2 environment for prototype verification", []) from exc
    try:
        routes = prototype_routes(directory, actions)
    except (AA2Error, ValueError) as exc:
        raise PrototypeBrowserError(str(exc), results, failure_kind="prototype_route") from exc
    output.mkdir(parents=True, exist_ok=True)
    activity = current_activity.get()
    if activity:
        activity.progress(0, len(routes) * 2)
    from .workspace import tree_hash
    source_tree = tree_hash(directory)
    budget = DownloadBudget()
    with PreviewServer(directory) as server, tempfile.TemporaryDirectory(prefix="aa2-prototype-download-") as spool:
        async with AsyncExitStack() as stack:
            try:
                playwright = await stack.enter_async_context(async_playwright())
                browser = await playwright.chromium.launch(downloads_path=spool)
            except Exception as exc:
                raise PrototypeBrowserStartupError("Prototype browser startup failed: " + scrub_text(str(exc)), []) from exc
            try:
                for route, resolved in routes:
                    declared = [a for a in actions if a.route == route]
                    enhanced = browser_checks.enhanced(declared)
                    for width, height in PROTOTYPE_VIEWPORTS:
                        errors = []
                        completed = []
                        row = {"page": unquote(urlsplit(resolved).path).lstrip("/"), "route": route,
                               "resolved_route": resolved, "viewport": width, "status": 0,
                               "errors": errors, "actions": completed, "browser_runtime": dict(BROWSER_RUNTIME),
                               "actual_browser_version": browser.version}
                        results.append(row)
                        context, page, downloads = None, None, None
                        observation_failure = check_failure = None
                        page_errors = []

                        def page_error(error):
                            detail = scrub_text(str(error))
                            page_errors.append(detail)
                            errors.append(detail)

                        try:
                            try:
                                context = await preview_context(browser, server.url, errors, width, height,
                                    touch=enhanced and browser_checks.device_for(width) == "touch")
                                downloads = PassiveDownloads(browser, context, output, Path(spool), row,
                                    digest([a.model_dump() for a in actions]), source_tree, budget)
                                page = await context.new_page()
                                if enhanced:
                                    row["ui_checks"] = await browser_checks.input_profile(page, width)
                                page.on("pageerror", page_error)
                            except Exception as exc:
                                errors.append(scrub_text(str(exc)))
                                observation_failure = "browser_setup"
                            if page is not None and observation_failure is None:
                                try:
                                    response = await page.goto(server.url.rstrip("/") + resolved, wait_until="networkidle")
                                    row["status"] = response.status if response else 0
                                except Exception as exc:
                                    errors.append(scrub_text(str(exc)))
                                    observation_failure = "browser_navigation"
                            if 200 <= row["status"] < 400 and observation_failure is None:
                                try:
                                    await exercise(page, declared, route, completed, downloads, row=row,
                                                   observe_interactions=True)
                                except Exception as exc:
                                    prior_errors = len(errors)
                                    errors.append(scrub_text(str(exc)))
                                    sequence = browser_checks.steps_for(declared, width)
                                    if len(completed) < len(sequence):
                                        row["failed_action"] = sequence[len(completed)].model_dump()
                                    if isinstance(exc, RenderedTextMismatch):
                                        check_failure = "prototype_text_mismatch"
                                    elif isinstance(exc, browser_checks.UIMismatch):
                                        check_failure = "prototype_ui_mismatch"
                                    elif isinstance(exc, PlaywrightError) and re.match(
                                            r"^Locator\.\w+: (?:Error: )?strict mode violation:", exc.message):
                                        check_failure = "prototype_ambiguous_action"
                                    elif prior_errors == len(page_errors) and page_errors:
                                        check_failure = "prototype_page_error"
                                    else:
                                        observation_failure = "browser_observation_unconfirmed"
                            image = output / f"route-{digest(route)[:16]}-{width}.png"
                            try:
                                if page is not None:
                                    if downloads is not None:
                                        downloads.window = {"phase": "capture", "action_index": None, "action": None}
                                    await capture_page(page, image, row, declared)
                                else:
                                    raise AA2Error("Prototype page creation failed")
                                row["screenshot"] = str(image)
                            except Exception as exc:
                                errors.append(scrub_text(str(exc)))
                                kind = _capture_failure(row)
                                if kind == "prototype_terminal_mismatch":
                                    check_failure = kind
                                else:
                                    observation_failure = observation_failure or kind
                            if activity:
                                activity.output()
                                activity.progress(len(results), len(routes) * 2)
                        finally:
                            if downloads is not None:
                                try:
                                    downloads.window = {"phase": "post_actions", "action_index": None, "action": None}
                                    await finalize_async(downloads.finish, original=sys.exception())
                                except Exception as exc:
                                    errors.append("Download observation cleanup failed: " + scrub_text(str(exc)))
                                    observation_failure = observation_failure or "browser_cleanup"
                            if context is not None:
                                try:
                                    await finalize_async(context.close, original=sys.exception())
                                except Exception as exc:
                                    errors.append("Browser context cleanup failed: " + scrub_text(str(exc)))
                                    observation_failure = observation_failure or "browser_cleanup"
                        if errors or not 200 <= row["status"] < 400:
                            if errors and errors == page_errors:
                                check_failure = "prototype_page_error"
                            kind = observation_failure or check_failure or "browser_observation_unconfirmed"
                            raise PrototypeBrowserError("Prototype browser checks failed: " + json.dumps(row), results,
                                                        failure_kind=kind)
            except PrototypeBrowserError:
                raise
            except Exception as exc:
                raise PrototypeBrowserError("Prototype browser check failed: " + scrub_text(str(exc)), results,
                                            failure_kind="browser_observation_unconfirmed") from exc
            finally:
                original = sys.exception()
                try:
                    await browser.close()
                except Exception as exc:
                    if original is not None:
                        original.add_note("Browser cleanup failed: " + type(exc).__name__)
                    else:
                        raise PrototypeBrowserError("Prototype browser cleanup failed", results,
                                                    failure_kind="browser_cleanup") from exc
    return results


async def inspect_application(spec, workspace, output, environment, sandbox, root):
    from .candidate_workspace import require_execution_access
    require_execution_access(workspace, root)
    from .config import ConfigStore
    from .resources import ResourceManager
    from .store import Store
    resources = ResourceManager(Store(root.parent), ConfigStore(root.parent).load().cleanup)
    with resources.temporary("preview") as scratch:
        for attempt in range(3):
            try:
                return await _inspect_application(spec, workspace, output, environment, sandbox, root, scratch)
            except PreviewOwnershipError:
                if attempt == 2:
                    raise
                scratch.mkdir(exist_ok=True)


async def _inspect_application(spec, workspace, output, environment, sandbox, root, scratch):
    import asyncio

    from playwright.async_api import async_playwright

    from .util import contained

    template = preview_argv_template(spec.command.argv)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    argv = [arg.replace(PORT, str(port)) for arg in template]
    cwd = workspace if spec.command.cwd == "." else contained(workspace, spec.command.cwd)
    from .candidate_workspace import current_execution
    writes = [scratch, cwd / ".next", cwd / "dist",
              *(cwd / "node_modules" / name for name in sorted(NODE_RUNTIME_CACHES))]
    if current_execution() is not None:
        mounts = {workspace / row["path"]: row for row in current_execution().mounts}
        writes = [scratch]
        if cwd / ".next" in mounts:
            writes.append(cwd / ".next/cache")
        if cwd / "node_modules" in mounts:
            writes.extend(cwd / "node_modules" / name for name in sorted(NODE_RUNTIME_CACHES))
    process = await sandbox.spawn(argv, cwd, environment.variables(scratch),
                                  writes, [workspace, environment.prefix, *sandbox.execution_reads(workspace)])
    # Drain pipes to avoid deadlocking a long-running server; retain a bounded diagnostic tail.
    tail = []

    async def drain(stream):
        while line := await stream.read(8192):
            if current_activity.get():
                current_activity.get().output()
            tail.append(line.decode(errors="replace")[-2000:])
            del tail[:-30]

    drains, results = [], []
    owner_token = preview_owner.set(process)
    readiness = None
    try:
        drains = [asyncio.create_task(drain(process.stdout)), asyncio.create_task(drain(process.stderr))]
        activity = current_activity.get()
        if activity:
            activity.progress(0, len(spec.routes) * 2)
        output.mkdir(parents=True, exist_ok=True)
        readiness = await PreviewProxy(f"http://127.0.0.1:{port}", []).start()
        async with httpx.AsyncClient(timeout=2, trust_env=False, proxy=readiness.url) as client:
            for _ in range(60):
                if process.returncode is not None:
                    if any(marker in "".join(tail).lower() for marker in ("address already in use", "eaddrinuse")):
                        raise PreviewOwnershipError("Preview launch collided with another listener")
                    raise AA2Error("Preview process exited: " + "".join(tail))
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/")
                    if response.status_code < 500:
                        break
                except httpx.HTTPError:
                    if readiness.ownership_failed:
                        raise PreviewOwnershipError(OWNERSHIP_FAILURE) from None
                await asyncio.sleep(1)
            else:
                raise AA2Error("Preview server readiness timeout: " + "".join(tail))
        await readiness.close()
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                for index, route in enumerate(spec.routes):
                    if not route.startswith("/") or route.startswith("//"):
                        raise AA2Error("Preview routes must be local paths")
                    declared = [a for a in spec.actions if a.route == route]
                    enhanced = browser_checks.enhanced(declared)
                    for width, height in APPLICATION_VIEWPORTS:
                        errors, completed = [], []
                        check_failure = None
                        row = {"route": route, "viewport": width, "viewport_height": height,
                               "errors": errors, "status": 0, "actions": completed, "browser_runtime": dict(BROWSER_RUNTIME),
                               "actual_browser_version": browser.version}
                        results.append(row)
                        context = await preview_context(browser, f"http://127.0.0.1:{port}", errors, width, height,
                            touch=enhanced and browser_checks.device_for(width) == "touch")
                        try:
                            page = await context.new_page()
                            if enhanced:
                                row["ui_checks"] = await browser_checks.input_profile(page, width)
                            page.on("pageerror", lambda error: errors.append(scrub_text(str(error))))
                            try:
                                response = await page.goto(f"http://127.0.0.1:{port}{route}", wait_until="networkidle")
                                row["status"] = response.status if response else 0
                                await exercise(page, declared, route, completed, row=row)
                            except Exception as exc:
                                errors.append(scrub_text(str(exc)))
                                sequence = browser_checks.steps_for(declared, width)
                                if len(completed) < len(sequence):
                                    row["failed_action"] = sequence[len(completed)].model_dump()
                                if isinstance(exc, browser_checks.UIMismatch):
                                    check_failure = "prototype_ui_mismatch"
                            try:
                                screenshot = output / f"route-{index}-{width}.png"
                                await capture_page(page, screenshot, row, declared)
                                row["screenshot"] = str(screenshot)
                            except Exception as exc:
                                errors.append(scrub_text(str(exc)))
                            if activity:
                                activity.output()
                                activity.progress(len(results), len(spec.routes) * 2)
                        finally:
                            original = sys.exception()
                            try:
                                await context.close()
                            except Exception as exc:
                                if original is not None:
                                    original.add_note("Browser context cleanup failed: " + type(exc).__name__)
                                else:
                                    errors.append("Browser context cleanup failed: " + scrub_text(str(exc)))
                        if OWNERSHIP_FAILURE in errors:
                            raise PreviewOwnershipError(OWNERSHIP_FAILURE)
                        if errors or not 200 <= row["status"] < 400:
                            kind = _capture_failure(row) if row.get("failed_recheck") else check_failure
                            raise PrototypeBrowserError("Implemented UI browser checks failed", results, failure_kind=kind)
            finally:
                original = sys.exception()
                try:
                    await browser.close()
                except Exception as exc:
                    if original is None:
                        raise
                    original.add_note("Browser cleanup failed: " + type(exc).__name__)
        if not results:
            raise PrototypeBrowserError("Implemented UI browser checks produced no evidence", results)
        return results
    except (PrototypeBrowserError, PreviewOwnershipError):
        raise
    except Exception as exc:
        raise PrototypeBrowserError("Application browser check failed: " + scrub_text(str(exc)), results) from exc
    finally:
        original = sys.exception()
        preview_owner.reset(owner_token)
        cleanup_errors = []
        if readiness is not None:
            try:
                await readiness.close()
            except BaseException as exc:
                cleanup_errors.append(exc)
        try:
            await sandbox.stop(process)
        except BaseException as exc:
            cleanup_errors.append(exc)
        finally:
            try:
                for reader in drains:
                    reader.cancel()
                await asyncio.gather(*drains, return_exceptions=True)
            finally:
                if process.cleanup_confirmed:
                    shutil.rmtree(scratch, ignore_errors=True)
                for row in results:
                    row["cleanup"] = {"process_stopped": process.cleanup_confirmed,
                                      "scratch_removed": not scratch.exists()}
        if cleanup_errors:
            if original is None:
                raise cleanup_errors[0]
            for error in cleanup_errors:
                original.add_note("Preview cleanup failed: " + type(error).__name__)


def browser_environment(cache: Path, identity=None):
    """Configure this single-project CLI driver; do not alter the user's shell."""
    global BROWSER_RUNTIME
    BROWSER_RUNTIME = dict(identity or {})
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(cache)
