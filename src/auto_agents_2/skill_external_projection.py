"""Artifact-only external root topology; native installation remains unqualified."""
from pathlib import Path

from .candidate_workspace import _shape
from .faults import StateConflict


def top_roots(policy):
    paths = [row["root"]["path"] for row in policy.external_roots]
    return [path for path in paths if not any(path != parent and Path(path).is_relative_to(parent) for parent in paths)]


def tree(policy, top):
    if top not in top_roots(policy):
        raise StateConflict("External snapshot must name an exact frozen top-level root")
    captured = next(row for row in policy.external_roots if row["root"]["path"] == top)
    original = captured["entries"]
    entries, anchors = dict(original), []
    for child in policy.external_roots:
        path = child["root"]["path"]
        if path == top or not Path(path).is_relative_to(top):
            continue
        relative = Path(path).relative_to(top)
        name = relative.as_posix()
        if not child["missing"]:
            subset = {key.removeprefix(name + "/"): entry for key, entry in original.items() if key.startswith(name + "/")}
            if (captured["missing"] or original.get(name) != {"kind": "directory", "mode": child["root_identity"][2]}
                    or _shape(subset) != _shape(child["entries"])
                    or captured["members"].get(name) != child["root_stat"]):
                raise StateConflict("Nested external roots do not describe the same captured source")
            continue
        if name in original or any(key.startswith(name + "/") for key in original):
            raise StateConflict("Absent nested external root conflicts with captured members")
        for parent in reversed([relative, *relative.parents]):
            if parent == Path("."):
                continue
            key = parent.as_posix()
            if key in entries:
                if entries[key]["kind"] != "directory":
                    raise StateConflict("External root anchor would obscure a captured file")
            else:
                entries[key] = {"kind": "directory", "mode": 0o755}
                anchors.append(key)
    return entries, 0o755 if captured["missing"] else captured["root_identity"][2], anchors


def prepare(candidates, run, policy_ref, policy):
    from .skill_projection import materialize_snapshot
    return [{"root": root, "snapshot": materialize_snapshot(candidates, run, policy_ref, external_root=root)}
            for root in top_roots(policy)]


def require(candidates, run, policy_ref, policy, snapshots):
    from .skill_projection import require_snapshot
    if [row["root"] for row in snapshots] != top_roots(policy):
        raise StateConflict("External projection omitted or reordered a frozen root")
    mounts, roots = [], []
    for row in snapshots:
        frozen = require_snapshot(candidates, run, policy_ref, row["snapshot"], external_root=row["root"])
        mounts.append({"source": frozen["path"], "target": row["root"], "permission": "read", "purpose": "skill_snapshot"})
    for captured in policy.external_roots:
        path = captured["root"]["path"]
        owner = next(row for row in snapshots if Path(path).is_relative_to(row["root"]))
        relative = Path(path).relative_to(owner["root"]).as_posix()
        roots.append({"root": captured["root"], "snapshot": owner["snapshot"], "relative": relative,
                      "original_presence": "absent" if captured["missing"] else "present"})
    return mounts, {"descriptor": policy.external_descriptor, "snapshots": snapshots, "roots": roots,
                    "native_installation": "unproven", "qualification": "controlled_projection_only"}
