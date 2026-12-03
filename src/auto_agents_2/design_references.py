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
from .errors import AA2Error
from .faults import StateConflict
from .http_body import read_body
from .network import PublicHTTPTransport
from .network_proxy import ProxySettings
from .research import public_url
from .research_destinations import ResearchDestinationPolicy, source_cookie_jar
from .research_dns import HTTPSJSONResolver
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
        self.hidden = 0
        self.style = False
        self.has_text = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "template", "iframe", "noscript"}:
            self.hidden += 1
        if self.hidden or tag not in self.tags:
            return
        attrs = dict(attrs)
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

    async def fetch(self, url):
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
        final, mime, raw = await self._fetch(url)
        body = self.engine.artifacts.put(raw, "design-reference-download")
        self.engine.store.checkpoint(self.rid, key, {"final": final, "mime": mime, "body": body})
        return final, mime, raw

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
                    + f'<img src="{filename}" alt="">'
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
