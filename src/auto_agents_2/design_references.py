"""Controller-owned discovery and capture of optional public visual material."""
from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from .design import inspect_prototype
from .errors import AA2Error
from .http_body import read_body
from .network import PublicHTTPTransport
from .network_proxy import ProxySettings
from .research import public_url
from .research_destinations import ResearchDestinationPolicy, source_cookie_jar
from .research_dns import HTTPSJSONResolver
from .util import digest


def selected_proxy(cfg):
    return cfg.download_proxy_url if cfg.design_reference_use_proxy else ""


class StaticPage(HTMLParser):
    """Collect visible content, links and limited static resources. Scripts stay offline."""
    tags = set("main section article div p a h1 h2 h3 h4 h5 span nav header footer aside ul ol li "
               "button label table thead tbody th td tr strong em small figure figcaption img br hr "
               "style link b i time pre code dl dt dd blockquote".split())
    void = {"img", "br", "hr", "link"}

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.parts, self.assets, self.links = [], {}, []
        self.hidden = 0
        self.style = False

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
            self.parts.append(data if self.style else html.escape(data))


class DesignAcquisition:
    def __init__(self, engine, rid, cfg):
        self.engine, self.rid = engine, rid
        self.settings = ProxySettings.explicit(selected_proxy(cfg))
        self.service = engine._research_service(rid)
        self.service.proxy_settings = self.settings
        self.resolver = HTTPSJSONResolver(cfg.research_resolver, self.settings) if cfg.research_resolver else None
        self.search_url = os.environ.get("AA2_DESIGN_SEARCH_URL", "")

    async def fetch(self, url):
        policy = ResearchDestinationPolicy(url, require_public=True)
        transport = PublicHTTPTransport(proxy_settings=self.settings, resolver=self.resolver, destination_policy=policy)
        async with asyncio.timeout(15), httpx.AsyncClient(
                transport=transport, cookies=source_cookie_jar(), trust_env=False, timeout=8) as client:
            for _ in range(6):
                self.service.admit(url)
                policy.before_request(url)
                async with client.stream("GET", url) as response:
                    if response.is_redirect and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"])
                        continue
                    response.raise_for_status()
                    return url, response.headers.get("content-type", "").split(";")[0].lower(), await read_body(response)
        raise AA2Error("Too many design reference redirects")

    async def search(self, query):
        if not self.search_url or not query:
            return []
        parsed = urlsplit(self.search_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
            raise AA2Error("Invalid configured design search endpoint")
        endpoint = str(httpx.URL(self.search_url).copy_merge_params({"q": query, "format": "json"}))
        local = parsed.hostname == "localhost" or "." not in parsed.hostname
        try:
            local = ipaddress.ip_address(parsed.hostname).is_private
        except ValueError:
            pass
        if local:
            # Only the operator-supplied endpoint has this route; never follow redirects here.
            async with asyncio.timeout(12), httpx.AsyncClient(trust_env=False) as client, client.stream("GET", endpoint) as response:
                response.raise_for_status()
                raw = await read_body(response)
        else:
            _, _, raw = await self.fetch(endpoint)
        rows = json.loads(raw)["results"]
        return [r["url"] for r in rows[:3] if isinstance(r.get("url"), str)]

    async def capture(self, url):
        public_url(url)
        final, mime, raw = await self.fetch(url)
        artifacts = self.engine.artifacts
        row = {"source_url": url, "final_url": final, "content_hash": digest(raw)}
        if mime == "image/png" and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            image = artifacts.put(raw, "design-reference-image")
        elif mime == "text/html":
            page = StaticPage(final)
            page.feed(raw.decode("utf-8", errors="replace"))
            page.close()
            with self.engine.resources.temporary("design-ref-page") as directory:
                source = directory / "source"
                source.mkdir()
                css_policy = "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self'; base-uri 'none'"
                (source / "index.html").write_text(
                    f'<meta charset=utf-8><meta http-equiv="Content-Security-Policy" content="{css_policy}">'
                    + "".join(page.parts))
                for name, (address, tag) in page.assets.items():
                    try:
                        _, asset_type, data = await self.fetch(address)
                    except (AA2Error, httpx.HTTPError, TimeoutError):
                        continue
                    allowed_types = {"text/css"} if tag == "link" else {"image/png", "image/jpeg", "image/webp"}
                    if asset_type in allowed_types:
                        (source / name).write_bytes(data)
                # The prototype browser's local-only proxy applies to external snapshots too.
                results = await inspect_prototype(source, directory / "images")
                image = artifacts.put_file(Path(results[0]["screenshot"]), "design-reference-image")
            row["representation"] = "offline static rendering of retrieved HTML"
        else:
            raise AA2Error("No usable public visual material")
        return {**row, "image_artifact": image,
                "screenshot": str(artifacts.root / image["hash"][:2] / image["hash"])}


def catalog_descriptions(markdown, candidates):
    summaries = {}
    category = ""
    for line in markdown.splitlines():
        if line.startswith("### "):
            category = line[4:].strip()
        match = re.match(r"- \[\*\*(.+?)\*\*\]\(https://getdesign\.md/([^/()]+)/design-md\)\s*-\s*(.+)", line)
        if match:
            title, slug, description = match.groups()
            summaries[slug] = {"title": title, "category": category, "description": description,
                               "entry": f"https://getdesign.md/{slug}/design-md"}
    return [{**row, **summaries.get(row["path"].split("/")[-2], {})} for row in candidates]
