"""Controller-owned discovery and capture of optional public visual material."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import os
import re
import socket
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .design import inspect_prototype
from .design_index import cache_directory, checked_document, publish
from .errors import AA2Error, PolicyViolation
from .faults import HumanIntervention, StateConflict
from .http_body import read_body
from .network import PublicHTTPTransport
from .network_proxy import ProxySettings
from .research import public_url
from .research_destinations import ResearchDestinationPolicy, source_cookie_jar
from .research_dns import HTTPSJSONResolver
from .safe_files import read_regular
from .util import digest

LOCAL_SEARCH_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7",
))


def local_search_address(value):
    address = ipaddress.ip_address(value)
    return any(address in network for network in LOCAL_SEARCH_NETWORKS)


def selected_proxy(cfg):
    return cfg.download_proxy_url if cfg.design_reference_use_proxy else ""


class StaticPage(HTMLParser):
    """Collect visible content, links and limited static resources. Scripts stay offline."""

    tags = set(
        "main section article div p a h1 h2 h3 h4 h5 span nav header footer aside ul ol li "
        "button label table thead tbody th td tr strong em small figure figcaption img br hr "
        "style link b i time pre code dl dt dd blockquote".split()
    )
    void = {"img", "br", "hr", "link"}

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.parts, self.assets, self.links = [], {}, []
        self.illustrations = []
        self.catalog_preview = None
        self.hidden = 0
        self.style = False
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if tag == "iframe" and not self.hidden:
            entry = re.fullmatch(r"https://getdesign\.md/([a-zA-Z0-9._-]+)/design-md", self.url)
            if entry and dict(attrs).get("src") == f"/design-md/{entry[1]}/preview.html":
                # Only collect this catalog route. No frame is included in the offline HTML.
                self.catalog_preview = urljoin(self.url, dict(attrs)["src"])
        if tag in {"script", "template", "iframe", "noscript"}:
            self.hidden += 1
        if self.hidden or tag not in self.tags:
            return
        attrs = dict(attrs)
        if tag == "img" and len(self.illustrations) < 12:
            # Count images separately so stylesheets cannot exhaust the illustration budget.
            address = attrs.get("data-src") or attrs.get("data-original") or attrs.get("src")
            if not address and attrs.get("srcset"):
                address = attrs["srcset"].split(",")[0].strip().partition(" ")[0]
            if address and not address.startswith("data:"):
                target = urljoin(self.url, address)
                if target.startswith(("https://", "http://")) and target not in self.illustrations:
                    self.illustrations.append(target)
        kept = {k: v for k, v in attrs.items() if k in {"id", "class", "style", "alt"} and v}
        if tag == "a" and attrs.get("href"):
            self.links.append(urljoin(self.url, attrs["href"]))
        if tag in {"img", "link"}:
            field = "src" if tag == "img" else "href"
            if tag == "link" and attrs.get("rel", "") != "stylesheet":
                return
            address = urljoin(self.url, attrs.get(field) or "")
            if len(self.assets) >= 12 or not address.startswith(("https://", "http://")):
                return
            filename = digest([address, tag]) + (".css" if tag == "link" else ".png")
            self.assets[filename] = (address, tag)
            kept[field] = filename
            if tag == "link":
                kept["rel"] = "stylesheet"
        self.style = tag == "style"
        attributes = " ".join(f'{k}="{html.escape(v, quote=True)}"' for k, v in kept.items())
        self.parts.append(f"<{tag} {attributes}>")

    def handle_endtag(self, tag):
        if tag in {"script", "template", "iframe", "noscript"}:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in self.tags and tag not in self.void:
            self.parts.append(f"</{tag}>")
        self.style = False

    def handle_data(self, data):
        if not self.hidden:
            self.has_text |= not self.style and bool(data.strip())
            self.parts.append(data if self.style else html.escape(data))


class DesignAcquisition:
    def __init__(self, engine, rid, cfg):
        self.engine, self.rid = engine, rid
        self.settings = ProxySettings.explicit(selected_proxy(cfg))
        self.service = engine._research_service(rid)
        self.service.proxy_settings = self.settings
        self.resolver = (
            HTTPSJSONResolver(cfg.research_resolver, self.settings) if cfg.research_resolver else None
        )
        self.search_url = os.environ.get("AA2_DESIGN_SEARCH_URL", "")

    async def pinned(self, row):
        from .collection import run_collection
        from .models import SourceEvidence

        url = row["url"]
        self.service.admit(url)
        evidence = SourceEvidence(url=url, claim="Candidate visual reference")
        binding = row.get("pinned_document")
        raw = checked_document(cache_directory(self.engine), row) if binding else None
        if raw is None:
            [source] = await self.service.verify([evidence])
            if binding and source["retrieval"]["raw"]["hash"] != binding["sha256"]:
                raise StateConflict("Downloaded reference differs from the pinned design index")
            return source
        receipt = await run_collection(self.engine.store.root, {
            "action": "research", "source": url, "final_url": url, "mime": "text/markdown", "raw": raw})
        if receipt["raw"]["hash"] != digest(raw):
            raise StateConflict("Extracted visual reference lost its Git blob binding")
        return {**evidence.model_dump(), "retrieval": receipt, "git_blob": binding["blob"],
                "verification_level": "pinned Git document; product fit requires review"}

    async def catalog_preview(self, row, workspace):
        """Share only rendered catalog previews. Never publish project or user-supplied examples."""
        url, entry = row["url"], row["entry"]
        self.service.admit(entry)
        artifacts = self.engine.artifacts
        shared = self.engine.environments.shared
        cache = None
        if shared.enabled and row.get("pinned_document") and re.fullmatch(
                r"https://getdesign\.md/[A-Za-z0-9._-]+/design-md", entry):
            cache = cache_directory(self.engine) / "previews"
            name = digest([1, url, entry, row["pinned_document"]])
            try:
                saved = json.loads(read_regular(cache / name, 16 * 1024))
            except FileNotFoundError:
                saved = None
            if saved is not None:
                info = saved["info"]
                if (saved["binding"] != digest([name, info]) or info["catalog_url"] != url
                        or not re.fullmatch("[0-9a-f]{64}", info["image_hash"])):
                    raise StateConflict("Catalog preview lost its source binding")
                self.service.admit(info["source_url"])
                self.service.admit(info["final_url"])
                raw = read_regular(cache / info["image_hash"], 16 * 1024**2)
                if digest(raw) != info["image_hash"] or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise StateConflict("Cached design preview changed")
                ref = artifacts.put(raw, "design-reference-image")
                return {**info, "image_artifact": ref, "cached": True,
                        "screenshot": str(artifacts.root / ref["hash"][:2] / ref["hash"])}
        final, _, raw = await self.fetch(entry)
        page = StaticPage(final)
        page.feed(raw.decode("utf-8", errors="replace"))
        preview = page.catalog_preview or next((link for link in page.links if "/preview" in link), None)
        if not preview:
            return None
        await self.engine._ensure_browser(self.rid, workspace)
        result = {**await self.capture(preview), "purpose": "style preview", "catalog_url": url}
        if cache and all(result[k].startswith("https://getdesign.md/") and not urlsplit(result[k]).query
                         and not urlsplit(result[k]).fragment
                         for k in ("source_url", "final_url")):
            image = artifacts.bytes(result["image_artifact"])
            if len(image) <= 16 * 1024**2 and image.startswith(b"\x89PNG\r\n\x1a\n"):
                info = {k: v for k, v in result.items() if k not in {"screenshot", "image_artifact"}}
                info["image_hash"] = digest(image)
                publish(cache, info["image_hash"], image)
                publish(cache, name, json.dumps({"info": info, "binding": digest([name, info])}).encode())
        return result

    def downloaded(self, url):
        public_url(url)
        self.service.admit(url)
        key = "ui_design/public-document/" + digest(url)
        saved = self.engine.store.get(self.rid, key)
        if saved:
            self.service.admit(saved["final"])
            raw = self.engine.artifacts.bytes(saved["body"])
            if len(raw) != saved["body"]["bytes"]:
                raise StateConflict("Cached visual reference size differs from its frozen descriptor")
            return saved["final"], saved["mime"], raw
        return None

    async def fetch(self, url):
        if saved := self.downloaded(url):
            return saved
        key = "ui_design/public-document/" + digest(url)
        final, mime, raw = await self._fetch(url)
        body = self.engine.artifacts.put(raw, "design-reference-download")
        self.engine.store.checkpoint(self.rid, key, {"final": final, "mime": mime, "body": body})
        return final, mime, raw

    async def illustrations(self, image):
        """Read the actual page behind a frozen preview, including after an upgrade."""
        if image.get("representation") != "offline static rendering of retrieved HTML":
            return
        page_source = self.downloaded(image["source_url"])
        if not page_source:
            raise StateConflict("The captured page is missing its download record")
        final, mime, raw = page_source
        if mime != "text/html" or final != image["final_url"] or digest(raw) != image["content_hash"]:
            raise StateConflict("The reference preview belongs to a different page")
        page = StaticPage(final)
        page.feed(raw.decode("utf-8", errors="replace"))
        page.close()
        attempted = {url for url, _ in page.assets.values()}
        for url in page.illustrations:
            try:
                # A missing download for a previously attempted URL may be a refusal.
                result = self.downloaded(url) if url in attempted else await self.fetch(url)
            except (StateConflict, HumanIntervention, PolicyViolation):
                raise
            except (AA2Error, httpx.HTTPError, ValueError, TimeoutError):
                continue
            if result and result[1] in {"image/png", "image/jpeg", "image/webp"}:
                yield url, result

    async def interaction_guide(self, url):
        """Reuse public-only acquisition and the controller's document extractor, never run site code."""
        from .research_sections import extract_sections

        final, mime, raw = await self.fetch(url)
        if mime not in {"text/html", "application/xhtml+xml", "text/plain", "text/markdown"}:
            raise ValueError("Unsupported guidance content")
        text, _, _ = extract_sections(raw, mime)
        if not text.strip():
            raise ValueError("No guidance text")
        return {"url": url, "final_url": final, "raw_hash": digest(raw),
                "document": self.engine.artifacts.put(text, "research_extracted")}

    async def _fetch(self, url):
        policy = ResearchDestinationPolicy(url, require_public=True)
        transport = PublicHTTPTransport(
            proxy_settings=self.settings, resolver=self.resolver, destination_policy=policy
        )
        async with (
            asyncio.timeout(15),
            httpx.AsyncClient(
                transport=transport, cookies=source_cookie_jar(), trust_env=False, timeout=8
            ) as client,
        ):
            for _ in range(6):
                self.service.admit(url)
                policy.before_request(url)
                async with client.stream("GET", url) as response:
                    if response.is_redirect and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"])
                        continue
                    response.raise_for_status()
                    return (
                        url,
                        response.headers.get("content-type", "").split(";")[0].lower(),
                        await read_body(response),
                    )
        raise AA2Error("Too many design reference redirects")

    async def search(self, query):
        if not self.search_url or not query:
            return []
        parsed = urlsplit(self.search_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise AA2Error("Invalid configured design search endpoint")
        endpoint = str(httpx.URL(self.search_url).copy_merge_params({"q": query, "format": "json"}))
        async with asyncio.timeout(5):
            addresses = await asyncio.get_running_loop().getaddrinfo(
                parsed.hostname,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        local = bool(addresses) and all(local_search_address(row[4][0]) for row in addresses)
        if local:
            # Only the operator-supplied endpoint has this route; never follow redirects here.
            async with (
                asyncio.timeout(12),
                httpx.AsyncClient(trust_env=False) as client,
                client.stream("GET", endpoint) as response,
            ):
                response.raise_for_status()
                raw = await read_body(response)
        else:
            _, _, raw = await self.fetch(endpoint)
        rows = json.loads(raw)["results"]
        if not isinstance(rows, list):
            raise ValueError("Design search returned an invalid result list")
        return [r["url"] for r in rows[:3] if isinstance(r, dict) and isinstance(r.get("url"), str)]

    async def capture(self, url):
        public_url(url)
        final, mime, raw = await self.fetch(url)
        return await self._render(url, final, mime, raw)

    async def local_image(self, value, workspace):
        """Import an explicitly supplied screenshot into this project's private artifacts."""
        from .readview import sensitive
        if re.match(r"^[A-Za-z]:[\\/]", value):
            value = "/mnt/" + value[0].lower() + "/" + value[3:].replace("\\", "/")
        if value.startswith("~") and not value.startswith("~/"):
            raise ValueError("Use an absolute path or a path relative to your home directory")
        path = Path(value).expanduser()
        project = self.engine.store.root.parent
        if not path.is_absolute():
            path = project / path
        extra = self.engine.config.load().sensitive_paths
        if ({"..", ".git", ".aa2"} & set(path.parts) or sensitive(path, extra)
                or path.is_relative_to(project) and sensitive(path.relative_to(project), extra)):
            raise ValueError("Protected screenshot path")
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
            path.suffix.lower())
        if not mime:
            raise ValueError("Unsupported screenshot format")
        raw = read_regular(path, 16 * 1024**2)
        if not ((mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"))
                or (mime == "image/jpeg" and raw.startswith(b"\xff\xd8\xff"))
                or (mime == "image/webp" and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")):
            raise ValueError("Screenshot format mismatch")
        await self.engine._ensure_browser(self.rid, workspace)
        key = "user-image:" + digest(raw)
        image = await self._render(key, key, mime, raw)
        return {**image, "representation": "user-supplied screenshot"}

    async def _render(self, url, final, mime, raw):
        artifacts = self.engine.artifacts
        row = {"source_url": url, "final_url": final, "content_hash": digest(raw)}
        if mime not in {"text/html", "image/png", "image/jpeg", "image/webp"}:
            raise AA2Error("No usable public visual material")
        with self.engine.resources.temporary("design-ref-page") as directory:
            if mime == "text/html":
                page = StaticPage(final)
                page.feed(raw.decode("utf-8", errors="replace"))
                page.close()
                if not page.has_text and not any(tag == "img" for _, tag in page.assets.values()):
                    raise AA2Error("Public page has no static visual content")
                source = directory / "source"
                source.mkdir()
                css_policy = (
                    "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self'; base-uri 'none'"
                )
                (source / "index.html").write_text(
                    f'<meta charset=utf-8><meta http-equiv="Content-Security-Policy" content="{css_policy}">'
                    + "".join(page.parts)
                )
                for name, (address, tag) in page.assets.items():
                    try:
                        _, asset_type, data = await self.fetch(address)
                    except StateConflict:
                        raise
                    except (AA2Error, httpx.HTTPError, TimeoutError):
                        continue
                    allowed_types = (
                        {"text/css"} if tag == "link" else {"image/png", "image/jpeg", "image/webp"}
                    )
                    if asset_type in allowed_types:
                        (source / name).write_bytes(data)
                row["representation"] = "offline static rendering of retrieved HTML"
            else:
                source = directory / "source"
                source.mkdir()
                filename = {"image/png": "ref.png", "image/jpeg": "ref.jpg", "image/webp": "ref.webp"}[mime]
                (source / filename).write_bytes(raw)
                (source / "index.html").write_text(
                    "<meta charset=utf-8><style>body{margin:0}img{width:100%;height:100vh;object-fit:contain}</style>"
                    + f'<img src="{filename}" alt="" onerror="throw Error(\'Invalid reference image\')">'
                )
                row["representation"] = "retrieved public image"
            results = await inspect_prototype(source, directory / "images")
            image = artifacts.put_file(Path(results[0]["screenshot"]), "design-reference-image")
        return {
            **row,
            "image_artifact": image,
            "screenshot": str(artifacts.root / image["hash"][:2] / image["hash"]),
        }


def catalog_descriptions(markdown, candidates):
    summaries = {}
    category = ""
    for line in markdown.splitlines():
        if line.startswith("### "):
            category = line[4:].strip()
        match = re.match(r"- \[\*\*(.+?)\*\*\]\(https://getdesign\.md/([^/()]+)/design-md\)\s*-\s*(.+)", line)
        if match:
            title, slug, description = match.groups()
            summaries[slug] = {
                "title": title,
                "category": category,
                "description": description,
                "entry": f"https://getdesign.md/{slug}/design-md",
            }
    return [{**row, **summaries.get(row["path"].split("/")[-2], {})} for row in candidates]
