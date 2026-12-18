"""Optional source reading aids. The public workspace, seals and browser input stay byte-exact."""
from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path

from .safe_files import read_regular
from .util import digest

_MEDIA = re.compile(
    r"""(?P<uri>data:(?:(?:image|audio|video)/[\w.+-]+|application/octet-stream);base64,)"""
    r"""|(?P<script><script\b[^>]{0,1024}\btype\s*=\s*["']application/octet-stream["'][^>]{0,1024}>)""",
    re.IGNORECASE,
)
_BODY = re.compile(r"[a-zA-Z0-9+/= \t\r\n]{4096,}")
_END = re.compile(r"</script\s*>", re.IGNORECASE)


def reading_view(text):
    pieces, index = [], []
    cursor, line = 0, 1
    for start in _MEDIA.finditer(text):
        body = _BODY.match(text, start.end())
        if not body or (start["script"] and not _END.match(text, body.end())):
            continue
        payload = "".join(body[0].split())
        if len(payload) < 4096:
            continue
        try:
            decoded = base64.b64decode(payload, validate=True)
        except binascii.Error:
            continue
        line += text.count("\n", cursor, body.start())
        breaks = body[0].count("\n")
        number = len(index) + 1
        index.append({"number": number, "source_lines": [line, line + breaks],
                      "encoding": start["uri"] or "application/octet-stream",
                      "decoded_bytes": len(decoded), "sha256": digest(decoded)})
        pieces.extend((text[cursor:body.start()], f"[embedded media {number}]", "\n" * breaks))
        cursor, line = body.end(), line + breaks
    if index:
        return "".join(pieces) + text[cursor:], index
    return None


def present(workspace, project, reference):
    """Only examine admitted prototype source files; bound additional reads per presentation."""
    budget = 16 * 1024 * 1024
    for entry in [*project["files"], *project["read_on_demand"]]:
        path = entry["path"]
        if (not path.startswith("design/prototypes/")
                or Path(path).suffix.lower() not in {".html", ".htm", ".js", ".css", ".mjs"}):
            continue
        if "content" in entry:
            text = entry["content"]
        elif 4096 <= entry.get("bytes", 0) <= budget:
            try:
                raw = read_regular(workspace / path, budget)
                budget -= len(raw)
                text = raw.decode("utf-8")
            except (ValueError, OSError):
                continue
        else:
            continue
        view = reading_view(text)
        if view is None:
            continue
        entry.pop("content", None)
        source, media = view
        entry.update(source_hash=digest(text), embedded_media=media,
                     reading_copy=reference(source, "project." + path,
                         "Line-preserving reading copy with large media replaced by numbered markers. "
                         "Read original bytes from the mounted source for media checks or edits."))
        project["discovery"] = (
            "Start with reading_copy for code. Never apply this abridged text as a replacement file. "
            "Inspect exact originals on demand in the mounted public workspace. A media index does not "
            "establish validity, playability or acceptance. Existing write and evidence rules apply.")
