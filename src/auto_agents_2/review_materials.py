"""Exact controller-owned inputs for one read-only review invocation.

Only already admitted public materials are read here. Controller state, unrelated
artifacts, native profiles and writable provider outputs are not input trees.
"""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from .errors import PolicyViolation
from .faults import StateConflict
from .safe_files import directory_fd, regular_file, regular_files
from .source_permissions import directory_access, public_mode
from .util import digest


class ReviewMaterialChanged(StateConflict):
    code = "REVIEW_MATERIAL_CHANGED"

    def __init__(self, reason):
        super().__init__(reason, phase="review")
        self.reason_code = self.code

    def bind_failure(self, key, state):
        self.requirement.reason = state.get("material_failure_reason", self.requirement.reason)
        self.requirement.evidence = {"review_material_failure": {"key": key, "state": dict(state)}}
        self.args = (self.requirement.prompt(),)
        return self


def _entry(stream, comparison=1, private=False, *, archive=False):
    info = os.fstat(stream.fileno())
    mode = stat.S_IMODE(info.st_mode)
    if comparison == 2:
        if (info.st_nlink != 1 and not archive) or info.st_uid not in {0, os.geteuid()}:
            raise ValueError("Invalid review source ownership or link")
        mode = public_mode(mode, private=private)
    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    after = os.fstat(stream.fileno())
    if (info.st_size, info.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
        raise ValueError("Review source changed during collection")
    return {"sha256": checksum, "mode": mode, "bytes": info.st_size}


def _file(path, comparison=1, private_root=None, *, archive=False):
    private = directory_access(path.parent, private_root) if comparison == 2 else False
    with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
        value = _entry(stream, comparison, private, archive=archive)
        if archive and value["sha256"] != path.name:
            raise ValueError("Archive content differs from its admitted address")
        return value


def _tree(root, comparison=1, capture=None):
    if comparison == 1:
        return {name: _entry(stream) for name, stream in regular_files(root)}
    from .candidate_workspace import collect

    entries = collect(root, comparison=comparison, **(capture or {}))
    result = {}
    for name, entry in entries.items():
        if entry["kind"] == "directory":
            result[name] = {"kind": "directory"}
        elif entry["kind"] == "file":
            result[name] = {"sha256": entry["hash"], "bytes": entry["size"], "mode": entry["mode"]}
        else:
            raise ValueError("Review source contains an unsupported entry")
    return result


class ReviewMaterials:
    """Freeze each input at preparation; recheck before dispatch and acceptance."""

    @classmethod
    def for_candidate(cls, store, ref, workspace):
        from .candidate_workspace import CandidateWorkspace
        if Path(workspace) != Path(ref.source):
            raise ReviewMaterialChanged("Review workspace differs from its candidate")
        data = CandidateWorkspace(store, None).record(ref)
        capture = {"sensitive_paths": data["spec"]["sensitive_paths"], "placeholders": data["placeholders"],
                   "expected_root": [*ref.directory_identity, ref.directory_mode], "private_root": store.root}
        return cls(ref.source, comparison=ref.version, capture=capture)

    def __init__(self, workspace, *, comparison=1, capture=None):
        self.comparison = comparison
        self.capture = capture or {}
        self.private_root = self.capture.get("private_root")
        self.workspace = Path(workspace)
        self.files = {}
        self.public_files = set()
        self.archives = set()
        self.projections = {}
        try:
            self.snapshot = _tree(self.workspace, self.comparison, self.capture)
        except (OSError, ValueError, PolicyViolation, StateConflict) as exc:
            raise ReviewMaterialChanged("Review snapshot is unavailable or unsafe") from exc

    def _admitted(self, path):
        comparison = self.comparison if path in self.public_files else 1
        return _file(path, comparison, self.private_root, archive=path in self.archives)

    def admit_files(self, paths, *, public_files=(), archives=()):
        try:
            self.public_files = set(public_files) if self.comparison == 2 else set()
            self.archives = set(archives) if self.comparison == 2 else set()
            self.files = {str(path): self._admitted(path) for path in sorted(set(paths))}
        except (OSError, ValueError, PolicyViolation, StateConflict) as exc:
            raise ReviewMaterialChanged("Admitted review material is unavailable or unsafe") from exc

    def admit_projection(self, projected, destination):
        expected = {Path(path).relative_to(destination).as_posix(): entry
                    for path, entry in self.files.items() if Path(path).is_relative_to(destination)}
        self.projections[str(projected)] = expected
        self.verify()

    def _projection(self, root):
        if self.comparison == 1:
            return _tree(root)
        private = directory_access(root, self.private_root)
        result = {}
        for name, stream in regular_files(root):
            row = _entry(stream, 2, private, archive=True)
            if row["sha256"] != Path(name).name:
                raise ValueError("Archive projection differs from its content address")
            result[name] = row
        return result

    def record(self):
        value = {"version": self.comparison, "workspace": str(self.workspace), "snapshot": self.snapshot,
                 "files": self.files, "projections": self.projections}
        return {**value, "hash": digest(value)}

    def verify(self):
        try:
            if (_tree(self.workspace, self.comparison, self.capture) != self.snapshot
                    or any(self._admitted(Path(path)) != entry for path, entry in self.files.items())
                    or any(self._projection(Path(path)) != entries for path, entries in self.projections.items())):
                raise ReviewMaterialChanged("Review delivery materials changed; result cannot be accepted")
        except (OSError, ValueError, PolicyViolation, StateConflict) as exc:
            raise ReviewMaterialChanged("Review delivery materials are missing or unsafe; result cannot be accepted") from exc
