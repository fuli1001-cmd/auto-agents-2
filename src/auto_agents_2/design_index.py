"""Bounded search hints and pinned public material, independent of any project brief."""
from __future__ import annotations

import hashlib
import io
import re
from urllib.parse import quote

from .faults import StateConflict
from .safe_files import directory_fd, read_regular, write_regular
from .util import digest

INDEX_VERSION = 1
DOCUMENT_LIMIT = 1024 * 1024
REPOSITORY = "https://github.com/VoltAgent/awesome-design-md.git"
RAW = "https://raw.githubusercontent.com/VoltAgent/awesome-design-md/"
PATH = re.compile(r"design-md/([a-zA-Z0-9._-]+)/DESIGN\.md")
# These are search terms that occur in the document, never a style verdict.
FACETS = {
    "product": ("dashboard", "editor", "developer", "commerce", "marketplace", "finance", "media", "music",
                "video", "productivity", "travel", "booking", "portfolio", "analytics", "news", "ai"),
    "style": ("minimal", "minimalist", "editorial", "immersive", "playful", "industrial", "brutalist",
              "glassmorphism", "geometric", "monochrome", "cinematic"),
    "palette": ("dark", "light", "neutral", "vibrant", "saturated", "pastel", "muted", "accent", "gradient"),
    "layout": ("grid", "cards", "card", "sidebar", "columns", "list", "table", "carousel", "gallery", "canvas"),
    "density": ("dense", "compact", "high density", "airy", "whitespace", "white space", "spacious", "generous"),
    "tasks": ("browse", "search", "filter", "edit", "create", "playback", "checkout", "form", "upload", "chat"),
    "components": ("serif", "sans-serif", "monospace", "rounded", "shadow", "border", "modal", "focus", "hover"),
}

SEARCH_TERMS = {
    "视频": "video", "媒体": "media", "播放": "playback", "图库": "gallery", "音乐": "music",
    "创作": "create", "编辑器": "editor", "仪表盘": "dashboard", "后台": "dashboard", "表格": "table",
    "表单": "form", "卡片": "card", "网格": "grid", "列表": "list", "极简": "minimal",
    "紧凑": "compact", "留白": "whitespace", "深色": "dark", "浅色": "light",
}


def search_order(profiles, requirement_text):
    text = requirement_text.lower()
    words = set(re.findall(r"[a-z0-9][a-z0-9.-]{2,}", text))
    words.update(word for term, word in SEARCH_TERMS.items() if term in text)

    def key(path):
        row = profiles.get(path, {})
        summary = " ".join([path, row.get("category", ""), row.get("description", "")]).lower()
        matches = {t for values in row.get("profile", {}).values() for t in values}
        return -sum(word in summary or word in matches for word in words), path

    return key


def description(raw):
    text = raw.decode("utf-8", errors="replace")
    if text.startswith("---"):
        head, _, text = text[3:].partition("\n---")
        match = re.search(r"^description:[ \t]*(.+)$", head, re.MULTILINE)
        if match:
            return match[1].strip()[:320]
    return next((line.strip()[:320] for line in text.splitlines()
                 if line.strip() and not line.startswith(("#", "---", "```"))), "")


def profile(raw):
    text = raw.decode("utf-8", errors="replace").lower()
    words = set(re.findall(r"[a-z]+(?:-[a-z]+)*", text))
    result = {}
    for name, terms in FACETS.items():
        found = [term for term in terms if (term in text if " " in term else term in words)]
        if found:
            result[name] = found
    colors = list(dict.fromkeys(re.findall(r"#[a-f0-9]{6}\b", text)))
    if colors:
        result["colors"] = colors[:6]
    return result


def cache_directory(engine):
    shared = engine.environments.shared
    if shared.enabled:
        shared.initialize()
        return shared.root / "catalogs/awesome-design-md"
    return engine.store.root / "cache/design"


def publish(root, name, raw):
    with directory_fd(root, create=True) as parent:
        write_regular(parent, name, raw)


def blob_id(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()


def checked_document(root, row):
    binding = row.get("pinned_document")
    if not binding:
        return None
    revision = row["revision"]
    if (not re.fullmatch("[a-f0-9]{40}", revision) or not PATH.fullmatch(row["path"])
            or row["url"] != RAW + revision + "/" + quote(row["path"])
            or not re.fullmatch("[a-f0-9]{64}", binding["sha256"])
            or binding["identity"] != digest([revision, row["path"], binding["blob"]])):
        raise StateConflict("Design catalog document lost its pinned location")
    try:
        raw = read_regular(root / "documents" / binding["sha256"], DOCUMENT_LIMIT)
    except FileNotFoundError:
        # A frozen comparison arm may be using another project's catalog.
        return None
    if digest(raw) != binding["sha256"] or blob_id(raw) != binding["blob"]:
        raise StateConflict("Design catalog document changed")
    return raw


def _blobs(objects, batch):
    stream = io.BytesIO(batch)
    for path, oid in objects.items():
        fields = stream.readline().decode().split()
        if fields == [oid, "missing"]:
            continue
        if len(fields) != 3 or fields[:2] != [oid, "blob"] or not fields[2].isdigit():
            raise StateConflict("Invalid catalog batch result")
        raw = stream.read(int(fields[2]))
        if stream.read(1) != b"\n" or blob_id(raw) != oid:
            raise StateConflict("Design catalog blob differs from the pinned tree")
        yield path, raw
    if stream.read(1):
        raise StateConflict("Unexpected catalog batch data")


async def index_documents(root, data, command):
    """Read just README and design blobs in a single bounded batch, without checking out repository files."""
    from .design_references import catalog_descriptions

    sha = data["sha"]
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise StateConflict("Invalid design index revision")
    paths = {row["path"] for row in data["tree"] if PATH.fullmatch(row["path"])}
    if not paths:
        return data
    objects = {}
    for line in (await command(["ls-tree", "-rz", sha])).split(b"\0"):
        if not line:
            continue
        metadata, path = line.split(b"\t", 1)
        name = path.decode("utf-8", errors="replace")
        if name in paths or name == "README.md":
            mode, kind, oid = metadata.decode().split()
            if mode not in {"100644", "100755"} or kind != "blob" or not re.fullmatch("[a-f0-9]{40}", oid):
                raise StateConflict("Design index entry must be a regular Git blob")
            objects[name] = oid
    if not paths.issubset(objects):
        raise StateConflict("Design catalog no longer matches the pinned tree")
    request = "".join(oid + "\n" for oid in objects.values()).encode()
    bodies = dict(_blobs(objects, await command(["cat-file", "--batch"], request)))
    if len(bodies) < len(objects):
        # Upgrade an earlier blob:none catalog once, without moving its fixed commit.
        await command(["fetch", "--no-tags", "--no-write-fetch-head", "--depth=1", "--refetch",
                       "--filter=blob:limit=1m", REPOSITORY, sha])
        bodies = dict(_blobs(objects, await command(["cat-file", "--batch"], request)))
    markdown, documents = "", {}
    for path, raw in bodies.items():
        oid = objects[path]
        if not raw or len(raw) > DOCUMENT_LIMIT:
            continue
        if path == "README.md":
            markdown = raw.decode("utf-8", errors="replace")
            continue
        fingerprint = digest(raw)
        publish(root / "documents", fingerprint, raw)
        documents[path] = {"description": description(raw), "profile": profile(raw), "pinned_document": {
            "sha256": fingerprint, "blob": oid, "identity": digest([sha, path, oid])}}
    enriched = catalog_descriptions(markdown, [{"path": p, **documents.get(p, {})} for p in sorted(paths)])
    return {**data, "profiles": {row["path"]: row for row in enriched}, "profile_version": INDEX_VERSION}
