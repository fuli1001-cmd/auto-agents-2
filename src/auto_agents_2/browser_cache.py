"""Exact-driver browser preparation and immutable cache publication."""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import shutil
from pathlib import Path

from .browser_proxy import browser_install, browser_install_timeout
from .browser_sources import (
    download_configuration,
    equivalent_plans,
    official_plan,
)
from .errors import PolicyViolation, ToolchainUnavailable
from .shared_cache import SharedCache, browser_payload_spec, local_directory, manifest_tree, read_json
from .util import async_file_lock, digest, write_json
from .workspace import input_entry


def controller_driver():
    spec = importlib.util.find_spec("playwright")
    if not spec or not spec.origin:
        raise ToolchainUnavailable("controller Playwright", "missing", "在已选 aa2 环境安装其 browser 依赖，保留当前运行")
    driver = Path(spec.origin).parent / "driver"
    node, package = driver / "node", driver / "package"
    if not node.is_file() or not (package / "browsers.json").is_file():
        raise ToolchainUnavailable("controller Playwright", "incomplete", "恢复该环境中完整的 Playwright 驱动")
    return node, package, package / "cli.js"


def local_chromium_ready(cache):
    """Check the components of the selected controller driver on Linux/WSL."""
    _, package, _ = controller_driver()
    components = {
        "chromium": ("chrome-linux*/chrome",),
        "chromium-headless-shell": ("chrome-linux/headless_shell", "chrome-headless-shell-linux*/chrome-headless-shell"),
        "ffmpeg": ("ffmpeg-linux",),
    }
    try:
        rows = read_json(package / "browsers.json")["browsers"]
        revisions = {row["name"]: row for row in rows}
        # Older drivers derive the headless shell entry from Chromium.
        revisions.setdefault("chromium-headless-shell", revisions["chromium"])
        platform_override = os.environ.get("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE")
        for name, patterns in components.items():
            row = revisions[name]
            overrides = row.get("revisionOverrides", {})
            if not platform_override and any(not host.startswith(("mac", "win")) for host in overrides):
                raise ValueError("Unsupported Chromium component revision")
            override = overrides.get(platform_override)
            revision = override or row["revision"]
            prefix = name
            if override:
                if not re.fullmatch(r"[a-z0-9.-]+", platform_override):
                    raise ValueError("Invalid Chromium component platform")
                prefix = f"{name}_{platform_override}_special"
            if not re.fullmatch(r"[0-9]+", revision):
                raise ValueError("Invalid Chromium component revision")
            directory = cache / f"{prefix.replace('-', '_')}-{revision}"
            if (directory.is_symlink() or not (directory / "INSTALLATION_COMPLETE").is_file()
                    or not any(path.is_file() and os.access(path, os.X_OK)
                               for pattern in patterns for path in directory.glob(pattern))):
                return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ToolchainUnavailable("controller Playwright", "metadata_unavailable",
                                   "恢复所选环境中的完整 Playwright 浏览器清单") from exc
    return True


def driver_identity(package, families, environment):
    try:
        metadata = read_json(package / "package.json")
        browsers = read_json(package / "browsers.json")
        if not isinstance(metadata["version"], str) or not isinstance(browsers["browsers"], list):
            raise ValueError("Invalid driver metadata")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ToolchainUnavailable("Playwright driver", "metadata_unavailable", "恢复锁定驱动的完整 package.json/browsers.json") from exc
    return {"version": 1, "driver_version": metadata["version"], "browsers": browsers,
            "driver_hash": digest(input_entry(package, package, excluded={"node_modules", ".local-browsers", "__pycache__"})),
            "families": sorted(set(families)), "platform": platform.system(), "architecture": platform.machine(),
            "libc": list(platform.libc_ver()),
            "os_release": digest(Path("/etc/os-release").read_bytes()) if Path("/etc/os-release").is_file() else "",
            "download_configuration_hash": digest(download_configuration(environment)),
            **({"host_platform_override": environment["PLAYWRIGHT_HOST_PLATFORM_OVERRIDE"]}
               if environment.get("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE") else {})}


def cached_controller_browser():
    """Resolve the browser for local tests through the same verified index as AA2."""
    _, package, _ = controller_driver()
    cache = SharedCache()
    return cache.lookup_cached(driver_identity(package, ["chromium"], os.environ), owned_root=cache.root)


def expected_directories(output, root):
    """Read one stable CLI label, not localized titles or guessed revision suffixes."""
    paths = re.findall(r"(?m)^\s*Install location:\s*(.+?)\s*$", output)
    if not paths:
        raise ToolchainUnavailable("Playwright driver", "unsupported_metadata", "该驱动未提供可核对的安装位置；保留现场")
    names = set()
    for value in paths:
        path = Path(value)
        if path.parent != root or not re.fullmatch(r"[a-z][a-z0-9_-]*-\d+", path.name):
            raise PolicyViolation("Browser installation metadata escaped the selected cache directory")
        names.add(path.name)
    return sorted(names)


def validate_installation(root, expected):
    actual = {path.name for path in root.iterdir() if path.name != ".links"}
    if actual != set(expected):
        raise PolicyViolation("Browser install produced missing or unexpected components")
    for name in expected:
        directory = root / name
        if directory.is_symlink() or not (directory / "INSTALLATION_COMPLETE").is_file():
            raise PolicyViolation("Browser install did not complete every expected component")
        entries = manifest_tree(directory)
        if not any(row[1] == "file" and row[2] and row[3] for row in entries):
            raise PolicyViolation("Browser component has no executable content")
    # .links is package-client GC state, not browser content. The shared object is
    # owned by our explicit references; the installer never runs against it again.
    links = root / ".links"
    if links.is_symlink():
        raise PolicyViolation("Unexpected link in browser installer client metadata")
    if links.exists():
        shutil.rmtree(links)


class BrowserCache:
    def __init__(self, manager):
        self.manager, self.cache = manager, SharedCache(manager.config)

    def require_cached(self, package, families, environment, *, owned_root=None):
        """Verify an existing cache hit, including an explicitly selected read-only root."""
        spec = driver_identity(package, families, environment)
        record = self.cache.lookup_cached(spec, owned_root=owned_root)
        if record is None:
            raise ToolchainUnavailable("Playwright browser cache", "cache_miss",
                                       "A verified object for the requested browser spec is required in the selected cache")
        if driver_identity(package, families, environment) != spec:
            raise PolicyViolation("Browser driver changed during cache verification")
        return record

    def stage_cached(self, workspace, environment, *, owned_root=None):
        """Populate a disposable npm tree with a private copy of a verified cache hit."""
        modules = local_directory(workspace / "node_modules")
        package = modules / "playwright-core"
        client = modules / "playwright"
        if not os.path.lexists(package) and not os.path.lexists(client):
            return
        package = local_directory(package)
        alias = package / ".local-browsers"
        if os.path.lexists(alias):
            raise PolicyViolation("Staged Playwright package already contains browser material")
        families = self.manager.config.load().environment.playwright_browsers
        record = self.require_cached(package, families, environment, owned_root=owned_root)
        try:
            shutil.copytree(record["path"], alias, symlinks=True)
            files = manifest_tree(alias)
            if (files != record["files"] or digest(files) != record["content_hash"]
                    or digest(driver_identity(package, families, environment)) != record["requested_spec_key"]):
                raise PolicyViolation("Staged browser copy or its driver differs from the verified cache object")
        finally:
            # copytree preserves the immutable source directory modes. Make
            # only the disposable copy removable by managed-stage cleanup.
            if alias.is_dir() and not alias.is_symlink():
                for folder, _, _ in os.walk(alias, followlinks=False):
                    Path(folder).chmod(0o700)
        return record

    async def acquire(self, workspace, node, package, cli, families, environment, consumer, *, runtime):
        manager, cache = self.manager, self.cache
        spec = driver_identity(package, families, environment)
        cache.initialize()
        run = manager.store.current(unfinished=True)
        rid = run["id"] if run else None
        async with async_file_lock(cache.root / "locks" / ("browser-" + digest(browser_payload_spec(spec)) + ".lock")):
            record = cache.lookup(spec, consumer, rid)
            if record:
                if driver_identity(package, families, environment) != spec:
                    raise PolicyViolation("Browser driver changed while waiting for preparation")
                self.event(rid, record)
                return record
            with manager.resources.temporary("shared-browser-install") as scratch:
                install = scratch / "browser"
                install.mkdir()
                variables = {**environment, "PLAYWRIGHT_BROWSERS_PATH": str(install), "TMPDIR": str(scratch)}
                reads = [runtime, package]
                try:
                    raw = await manager._command([str(node), str(cli), "install", "--dry-run", *families],
                        workspace, variables, [scratch], reads, timeout=60, machine=True)
                    expected = expected_directories(raw, install)
                    plan = official_plan(raw, install)
                    provenance = {"version": 2, "spec_key": digest(spec),
                                  "download_configuration_hash": spec["download_configuration_hash"],
                                  "official_plan": plan}
                    if plan:
                        def compatible(candidate, evidence):
                            return equivalent_plans(plan, evidence.get("official_plan"))
                        record = cache.lookup(spec, consumer, rid, compatible=compatible, provenance=provenance)
                        if record:
                            if driver_identity(package, families, environment) != spec:
                                raise PolicyViolation("Browser driver changed during source comparison")
                            self.event(rid, record)
                            return record
                    config = manager.config.load()
                    argv, download_env, proxy_secrets = browser_install(config, [str(node), str(cli)], families, variables)
                    await manager._command(argv, workspace, download_env, [scratch], reads,
                        timeout=browser_install_timeout(config, families),
                        log_secrets=proxy_secrets)
                    validate_installation(install, expected)
                    # The public API resolves the exact configured family's executable.
                    probe = ("const p=require(process.argv[1]); console.log(JSON.stringify("
                             "process.argv.slice(2).map(n=>p[n].executablePath())))")
                    raw = await manager._command([str(node), "-e", probe, str(package), *families],
                        workspace, variables, [scratch], reads, timeout=60, machine=True)
                    executables = json.loads(raw)
                    if len(executables) != len(families):
                        raise PolicyViolation("Browser driver executable list is incomplete")
                    for executable in executables:
                        file = Path(executable)
                        if (not file.is_file() or not file.resolve().is_relative_to(install.resolve())
                                or file.relative_to(install).parts[0] not in expected):
                            raise PolicyViolation("The installed browser does not match this driver")
                    if driver_identity(package, families, environment) != spec:
                        raise PolicyViolation("Browser driver changed during installation")
                    record = cache.publish(spec, install, consumer, rid, provenance=provenance)
                    record["downloaded"] = True
                except BaseException:
                    hold = manager.resources.hold(scratch, "unpublished browser installation", rid)
                    if rid:
                        manager.store.checkpoint(rid, "environment/browser-failures/" + scratch.name,
                                                 {"scratch": str(scratch), "hold": hold, "spec_key": digest(spec)})
                    raise
            self.event(rid, record)
            return record

    def event(self, rid, record):
        self.manager.store.event(rid, "cache.browser", {"hit": record["hit"], "path": record["path"],
            "object_id": record["object_id"], "content_hash": record["content_hash"],
            "spec_key": record["spec_key"], "requested_spec_key": record.get("requested_spec_key", record["spec_key"]),
            "reuse": record.get("reuse"), "downloaded": record.get("downloaded", False), "driver_version": record["spec"]["driver_version"],
            "logical_bytes": record["logical_bytes"], "families": record["spec"]["families"]})

    async def node(self, workspace, environment):
        from .candidate_workspace import execution_path
        cli = execution_path(workspace / "node_modules/playwright/cli.js")
        package = execution_path(workspace / "node_modules/playwright-core")
        if not cli.is_file():
            return
        alias = package / ".local-browsers"
        # npm ci creates a private fresh tree. Never delete or import an older
        # hermetic browser directory just because sharing was enabled later.
        if alias.exists() and not alias.is_symlink():
            raise ToolchainUnavailable("project browser cache", "existing_local_install",
                "保留原浏览器目录；在新隔离安装树准备共享依赖，不自动迁移既有项目")
        with self.manager.resources.temporary("browser-variables") as scratch:
            record = await self.acquire(workspace, environment.prefix / "bin/node", package, cli,
                self.manager.config.load().environment.playwright_browsers, environment.variables(scratch), alias,
                runtime=environment.prefix)
        if alias.is_symlink():
            previous = self.manager.config.project / ".aa2/browser-bindings" / (digest(str(workspace)) + ".json")
            binding = read_json(previous)
            if binding.get("workspace") != str(workspace) or binding.get("path") != str(alias.resolve()):
                raise PolicyViolation("Refusing to replace an unregistered browser link")
            alias.unlink()
        temporary = alias.with_name(".aa2-browser-link")
        if temporary.exists() or temporary.is_symlink():
            raise PolicyViolation("An unfinished browser link publication must be reconciled")
        temporary.symlink_to(record["path"], target_is_directory=True)
        os.replace(temporary, alias)
        self.cache.save_binding(workspace, record)
        run = self.manager.store.current(unfinished=True)
        self.cache.activate(record, alias, run["id"] if run else None)

    async def prototype(self, workspace):
        node, package, cli = controller_driver()
        consumer = self.manager.root / "browser-bindings/controller.json"
        record = await self.acquire(workspace, node, package, cli, ["chromium"], dict(os.environ), consumer, runtime=node.parent)
        run = self.manager.store.current(unfinished=True)
        self.bind_controller(record, consumer, run["id"] if run else None)
        return record

    def bind_controller(self, record, consumer, rid):
        write_json(consumer, {key: record[key] for key in ("object_id", "path", "content_hash", "spec_key", "spec")})
        self.cache.activate(record, consumer, rid)

    async def import_controller(self, workspace, source):
        """Explicitly adopt a working same-driver local installation."""
        node, package, cli = controller_driver()
        from playwright.async_api import Error, async_playwright

        source = local_directory(source)
        variables = dict(os.environ)
        if download_configuration(variables):
            raise PolicyViolation("Legacy browser import requires the default Playwright download identity")
        spec = driver_identity(package, ["chromium"], variables)
        version = next((row.get("browserVersion") for row in spec["browsers"]["browsers"]
                        if row["name"] == "chromium"), None)
        if not isinstance(version, str) or not version:
            raise ToolchainUnavailable("controller Chromium", "metadata_unavailable",
                                       "恢复所选 Playwright 的 Chromium 版本清单")
        cache, manager = self.cache, self.manager
        consumer = manager.root / "browser-bindings/controller.json"
        run = manager.store.current(unfinished=True)
        rid = run["id"] if run else None
        cache.initialize()
        lock = cache.root / "locks" / ("browser-" + digest(browser_payload_spec(spec)) + ".lock")
        async with async_file_lock(lock):
            with manager.resources.temporary("browser-import") as scratch:
                staged = scratch / "browser"
                staged.mkdir()
                environment = {**variables, "PLAYWRIGHT_BROWSERS_PATH": str(staged), "TMPDIR": str(scratch)}
                output = await manager._command([str(node), str(cli), "install", "--dry-run", "chromium"],
                    workspace, environment, [scratch], [node.parent, package], timeout=60, machine=True)
                expected = expected_directories(output, staged)
                if (source == cache.root or source.is_relative_to(cache.root)
                        or {path.name for path in source.iterdir()} - {".links", "__dirlock"} != set(expected)):
                    raise PolicyViolation("The old browser cache must contain exactly the selected driver's components")
                for name in expected:
                    component = local_directory(source / name)
                    before = manifest_tree(component)
                    shutil.copytree(component, staged / name, symlinks=True)
                    if manifest_tree(staged / name) != before or manifest_tree(component) != before:
                        raise PolicyViolation("The old browser component changed while being copied")
                validate_installation(staged, expected)
                if not local_chromium_ready(staged):
                    raise PolicyViolation("The old cache lacks executable controller browser components")
                previous = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
                os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(staged)
                try:
                    async with async_playwright() as playwright:
                        browser = await playwright.chromium.launch()
                        try:
                            if browser.version != version:
                                raise PolicyViolation("The old browser does not report the selected driver's version")
                        finally:
                            await browser.close()
                except Error as exc:
                    raise ToolchainUnavailable("controller Chromium", "legacy_cache_launch_failed",
                                               "核对旧缓存和宿主依赖后再导入") from exc
                finally:
                    if previous is None:
                        os.environ.pop("PLAYWRIGHT_BROWSERS_PATH")
                    else:
                        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = previous
                if driver_identity(package, ["chromium"], os.environ) != spec:
                    raise PolicyViolation("Controller Playwright changed during browser import")
                manifest = manifest_tree(staged)
                existing = cache.lookup_cached(spec)
                if existing and existing["files"] != manifest:
                    raise PolicyViolation("The old browser differs from the verified shared object for this driver")
                # Local import establishes exact-driver operation, without a
                # native download-source witness for cross-source reuse.
                record = cache.publish(spec, staged, consumer, rid, expected_manifest=manifest)
        self.bind_controller(record, consumer, rid)
        self.event(rid, record)
        return record

    def prototype_ready(self):
        _, package, _ = controller_driver()
        spec = driver_identity(package, ["chromium"], dict(os.environ))
        consumer = self.manager.root / "browser-bindings/controller.json"
        run = self.manager.store.current(unfinished=True)
        rid = run["id"] if run else None
        record = self.cache.lookup(spec, consumer, rid)
        if record:
            self.bind_controller(record, consumer, rid)
            self.event(rid, record)
        return record

    def current_identity(self):
        """Read-only comparison; acquiring a live reference is a separate operation."""
        _, package, _ = controller_driver()
        spec = driver_identity(package, ["chromium"], dict(os.environ))
        path = self.manager.root / "browser-bindings/controller.json"
        if not path.is_file():
            return {"spec_key": digest(spec), "available": False}
        binding = read_json(path)
        record = self.cache.object(binding["object_id"])
        if any(binding[key] != record[key] for key in ("path", "content_hash", "spec_key")):
            raise PolicyViolation("Controller browser binding changed")
        return {"spec_key": digest(spec), "available": self.cache.matches(spec, record),
                "content_hash": record["content_hash"], "driver_version": spec["driver_version"]}
