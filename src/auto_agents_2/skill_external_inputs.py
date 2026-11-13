"""Complete no-follow observations of explicitly selected public native skill roots.

Only exact User/System/Admin layer roots are handled here. This does not admit
plugins, extraRoots, private native files, source .codex directories or providers.
"""
import fnmatch
import os
import stat
from pathlib import Path

from .candidate_workspace import _shape, _stat_identity, collect
from .codex_skill_domains import ADAPTER, INVOCATION_ADAPTER, SOURCE_COMMIT, absolute, require_descriptor
from .faults import StateConflict
from .readview import SENSITIVE_DIRS, sensitive
from .safe_files import directory_fd
from .util import digest


def selected_roots(descriptor, origin, sensitive_paths):
    """No partial-domain policy: unsupported roots remain an explicit blocker."""
    require_descriptor(descriptor)
    invocation = descriptor["invocation"]
    layout = origin.get("entry", {}).get("repo_domain", {}).get("layout")
    from .skill_repo_domain import ADAPTER as REPO_ADAPTER
    if (origin.get("version") != 2 or not layout or layout["adapter"] != REPO_ADAPTER
            or invocation["repo_root"] != origin["project"]
            or invocation["cwd"] != str(Path(origin["project"]) / layout["cwd"])
            or invocation["additional_dirs"] != [str(Path(origin["project"]) / name) for name in layout["additional_dirs"]]
            or invocation["native_identity"] != layout["native_identity"]):
        raise StateConflict("External discovery inputs do not bind the original repo layout")
    if descriptor["plugins"]["roots"] or descriptor["extra_roots"]["roots"]:
        raise StateConflict("Plugin and extraRoots capture adapters remain unqualified; no partial policy publication")
    expected_repo = [str(Path(origin["project"]) / row["observation"]["root"])
                     for row in origin["entry"]["repo_domain"]["roots"]]
    repo = [row["path"] for row in descriptor["roots"] if row["origin"] == "repo_cwd"]
    if repo != expected_repo:
        raise StateConflict("External discovery descriptor has a different repo root set")
    selected = []
    for root in descriptor["roots"]:
        if root["origin"] == "repo_cwd":
            continue
        admitted(descriptor, root, sensitive_paths)
        selected.append(root)
    return selected


def _configured(path, patterns):
    return any(fnmatch.fnmatchcase(item.as_posix(), pattern.rstrip("/"))
               for item in (path, *path.parents) for pattern in patterns)


def admitted(descriptor, selected, sensitive_paths):
    require_descriptor(descriptor)
    if (descriptor.get("adapter") not in {ADAPTER, INVOCATION_ADAPTER} or descriptor.get("source_commit") != SOURCE_COMMIT
            or selected not in descriptor.get("roots", []) or selected.get("scope") not in {"User", "System", "Admin"}
            or not selected.get("origin", "").startswith("layer/")):
        raise StateConflict("External skill root lacks its exact supported layer descriptor")
    path = Path(absolute(selected["path"]))
    native = Path(absolute(descriptor["invocation"]["codex_home"]))
    # A separately selected public native skills root is not a general .codex
    # source exception, and can never expose credentials beside that root.
    native_public = (native.name == ".codex" and path.is_relative_to(native / "skills")
                     and set(path.parts) & SENSITIVE_DIRS == {".codex"})
    if _configured(path, sensitive_paths) or sensitive(path) and not native_public:
        raise StateConflict("External skill root overlaps a protected material path")
    return path


def _anchors(path):
    result = {}
    for ancestor in reversed([path, *path.parents]):
        try:
            with directory_fd(ancestor) as fd:
                info = os.fstat(fd)
                result[str(ancestor)] = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        except FileNotFoundError:
            return result, str(ancestor)
    return result, None


def observe(descriptor, selected, *, artifacts=None, sensitive_paths=()):
    path = admitted(descriptor, selected, sensitive_paths)
    anchors, missing = _anchors(path)
    result = {"version": 1, "descriptor_identity": digest(descriptor), "root": selected,
              "anchors": anchors, "missing": missing, "entries": {}, "members": {},
              "sensitive_paths": list(sensitive_paths), "qualification": "content_observation_only"}
    if missing:
        if _anchors(path) != (anchors, missing):
            raise StateConflict("External absent skill root changed during observation")
        return result
    def inventory(fd, prefix):
        rows = {}
        for name in sorted(os.listdir(fd)):
            relative = prefix / name
            if (sensitive(relative, sensitive_paths) or _configured(path / relative, sensitive_paths)
                    or name in {".git", ".aa2"}):
                raise StateConflict("External skill member is a protected material path")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                    or stat.S_ISREG(info.st_mode) and info.st_nlink != 1
                    or info.st_mode & 0o7000 or not info.st_mode & stat.S_IRUSR):
                raise StateConflict("External skill member type, link or mode is unsupported")
            rows[relative.as_posix()] = list(_stat_identity(info))
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if _stat_identity(os.fstat(child)) != _stat_identity(info):
                        raise StateConflict("External skill directory changed before observation")
                    rows.update(inventory(child, relative))
                finally:
                    os.close(child)
        return rows
    with directory_fd(path) as root:
        initial = os.fstat(root)
        if initial.st_mode & 0o7000 or initial.st_mode & 0o500 != 0o500:
            raise StateConflict("External skill root mode is unsupported")
        identity = [initial.st_dev, initial.st_ino, stat.S_IMODE(initial.st_mode)]
        before = inventory(root, Path())
        entries = collect(path, artifacts, expected_root=identity, sensitive_paths=sensitive_paths, file_kind="skill_file")
        if (inventory(root, Path()) != before or _stat_identity(os.fstat(root)) != _stat_identity(initial)
                or _anchors(path) != (anchors, None)):
            raise StateConflict("External skill root changed during complete observation")
    result.update(root_identity=identity, root_stat=list(_stat_identity(initial)), entries=entries, members=before)
    if selected["scope"] == "System":
        result["system_marker"] = entries.get(".codex-system-skills.marker")
        result["native_fingerprint_match"] = "unproven"
    result["tree_hash"] = digest([identity[2], _shape(entries)])
    return result


def require_unchanged(descriptor, captured):
    """Pre-publication comparison only; a frozen run must not refresh the host."""
    current = observe(descriptor, captured["root"], sensitive_paths=captured["sensitive_paths"])
    def shape(value):
        return {**value, "entries": _shape(value["entries"]),
                **({"system_marker": {k: v for k, v in value["system_marker"].items() if k != "object"}
                    if value.get("system_marker") else None} if "system_marker" in value else {})}
    if shape(current) != shape(captured):
        raise StateConflict("External skill input changed before policy publication")


def require_objects(artifacts, captured):
    """Validate archived bytes without reopening any original root."""
    entries = captured["entries"]
    if captured.get("missing"):
        if entries or captured["members"]:
            raise StateConflict("Absent external root contains invented members")
        return
    for entry in entries.values():
        if entry["kind"] == "file":
            raw = artifacts.bytes(entry["object"])
            if len(raw) != entry["size"] or digest(raw) != entry["hash"]:
                raise StateConflict("Frozen external skill object changed")
    if digest([captured["root_identity"][2], _shape(entries)]) != captured["tree_hash"]:
        raise StateConflict("Frozen external skill tree identity changed")
    if set(entries) != set(captured["members"]):
        raise StateConflict("Frozen external skill membership identity changed")
    if captured["root"]["scope"] == "System" and (
            captured.get("system_marker") != entries.get(".codex-system-skills.marker")
            or captured.get("native_fingerprint_match") != "unproven"):
        raise StateConflict("System marker observation cannot replace native lifecycle proof")
