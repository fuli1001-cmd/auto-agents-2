"""Read immutable layout references from runs created by the first prototype selector."""
import re

from .faults import StateConflict
from .safe_files import read_regular
from .util import digest

MAX_IMAGE = 512 * 1024
IMAGE_KIND = "prototype-layout-reference"
PNG = b"\x89PNG\r\n\x1a\n"
def layout_context(artifacts, saved):
    if (saved.get("version") != 1
            or digest({key: value for key, value in saved.items() if key != "hash"}) != saved.get("hash")):
        raise StateConflict("Prototype layout reference record failed its integrity check")
    references = []
    for row in saved["references"]:
        if row.get("status") == "unavailable":
            references.append(row)
            continue
        ref = row["image_artifact"]
        sha = ref["hash"]
        if (ref.get("kind") != IMAGE_KIND or sha != row["sha256"] or not re.fullmatch(r"[0-9a-f]{64}", sha)
                or not 0 < ref["bytes"] <= MAX_IMAGE):
            raise StateConflict("Prototype layout reference image has an invalid identity")
        path = artifacts.root / sha[:2] / sha
        try:
            raw = read_regular(path, MAX_IMAGE)
        except (OSError, ValueError) as exc:
            raise StateConflict("Frozen prototype layout reference image is unavailable") from exc
        if len(raw) != ref["bytes"] or not raw.startswith(PNG) or digest(raw) != sha:
            raise StateConflict("Frozen prototype layout reference image changed")
        references.append({**row, "screenshot": str(path)})
    return {**saved, "references": references}
