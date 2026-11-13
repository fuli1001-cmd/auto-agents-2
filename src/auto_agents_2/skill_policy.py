"""Run-owned skill content identity. This module grants no provider capability."""
from __future__ import annotations

import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from .artifacts import ArtifactStore
from .candidate_workspace import _shape, canonical, collect, directory_identity
from .faults import StateConflict
from .models import Record
from .readview import sensitive
from .util import digest
from .workspace import WorkspaceManager, git, git_environment


class SkillPackage(Record):
    id: str
    name: str
    source_kind: Literal["origin_worktree"]
    logical_path: str
    root_identity: list[int]
    entries: dict[str, dict]
    tree_hash: str
    dependencies: dict
    membership: dict[str, dict]


class TaskSkillPolicy(Record):
    version: Literal[1] = 1
    mode: Literal["freeze_existing"] = "freeze_existing"
    run: str
    request: str
    baseline: str
    origin_worktree_ref: dict
    provider_bindings: dict
    authority: dict
    sensitive_paths: list[str]
    packages: list[SkillPackage]
    promotion: Literal["next_run_only"] = "next_run_only"
    qualification: Literal["content_identity_only"] = "content_identity_only"


class SkillPolicyService:
    """Capture explicitly bound local packages; other origins await their adapters.

    A source-boundary checkpoint is supplied by the controller's safe-boundary
    owner. Absence/unknown cleanup never becomes quiescence from a PID check.
    This first slice does not create that receipt or qualify native discovery.
    """

    def __init__(self, store):
        self.store = store
        self.artifacts = ArtifactStore(store.root)
        self.workspaces = WorkspaceManager(store.root.parent)

    def bind_origin(self, run, project, baseline, *, boundary_key, sensitive_paths=()):
        project = Path(project)
        if (project != project.resolve() or project != self.store.root.parent
                or not project.is_dir() or not baseline
                or git(project, "rev-parse", "HEAD") != baseline):
            raise StateConflict("skill_origin_unbound")
        boundary = self.store.get(run, boundary_key, {})
        root = [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)]
        if (boundary.get("version") != 1 or boundary.get("run") != run
                or boundary.get("source") != str(project) or boundary.get("root_identity") != root
                or boundary.get("status") != "quiescent" or not boundary.get("evidence")
                or any((self.store.root / "processes").glob("*.json"))):
            raise StateConflict("skill_source_boundary_unproven")
        value = {"version": 1, "run": run, "project": str(project), "root_identity": root,
            "baseline": baseline, "discovery_root": ".agents/skills", "boundary_key": boundary_key,
            "boundary": boundary, "sensitive_paths": list(sensitive_paths)}
        return self.artifacts.put(value, "skill_origin_worktree")

    def _origin(self, run, ref, baseline, sensitive_paths):
        try:
            value = self.artifacts.json(ref)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("skill_origin_unbound") from exc
        project = Path(value.get("project", ""))
        if (value.get("version") != 1 or value.get("run") != run or value.get("baseline") != baseline
                or project != self.store.root.parent or project != project.resolve()
                or value.get("discovery_root") != ".agents/skills"
                or value.get("sensitive_paths") != list(sensitive_paths)
                or [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)] != value.get("root_identity")
                or git(project, "rev-parse", "HEAD") != baseline
                or self.store.get(run, value["boundary_key"]) != value["boundary"]
                or value["boundary"].get("status") != "quiescent"
                or any((self.store.root / "processes").glob("*.json"))):
            raise StateConflict("skill_origin_or_quiescence_changed")
        return value

    def _capture(self, origin, relative, dependencies, *, artifacts=None):
        relative = canonical(relative)
        path = Path(relative)
        if (not path.is_relative_to(".agents/skills") or path == Path(".agents/skills")
                or sensitive(path, origin["sensitive_paths"])):
            raise StateConflict("skill_package_origin_outside_admitted_root")
        root = Path(origin["project"]) / relative
        identity = [*directory_identity(root), stat.S_IMODE(root.stat().st_mode)]
        if identity[2] & 0o7000 or identity[2] & 0o500 != 0o500:
            raise StateConflict("skill_package_root_mode_unsupported")
        entries = collect(root, artifacts or self.artifacts, expected_root=identity,
            sensitive_paths=origin["sensitive_paths"], admission_prefix=relative, file_kind="skill_file")
        if ("SKILL.md" not in entries or entries["SKILL.md"]["kind"] != "file"
                or any(row["kind"] not in {"file", "directory"} or row["mode"] & 0o7000
                       or not row["mode"] & 0o400 for row in entries.values())):
            raise StateConflict("skill_package_incomplete_or_unsupported")
        baseline = self.workspaces.entries(origin["baseline"])
        indexed = {}
        for line in git(Path(origin["project"]), "ls-files", "--stage", "-z").split("\0"):
            if line:
                meta, name = line.split("\t", 1)
                mode, oid, stage = meta.split()
                if stage != "0":
                    raise StateConflict("skill_origin_index_conflict")
                indexed[name] = {"mode": mode, "oid": oid}
        membership = {}
        for name, row in entries.items():
            logical = (path / name).as_posix()
            old, index = baseline.get(logical), indexed.get(logical)
            if old != index:
                raise StateConflict("skill_tracked_or_staged_input_changed")
            if old:
                blob = subprocess.run(["git", "--literal-pathspecs", "-C", origin["project"], "cat-file", "blob", old["oid"]],
                    env=git_environment(), capture_output=True, check=True, timeout=30).stdout
                if row["kind"] != "file" or old["mode"] != row["git_mode"] or digest(blob) != row["hash"]:
                    raise StateConflict("skill_tracked_source_differs_from_baseline")
            ignored = subprocess.run(["git", "-C", origin["project"],
                "check-ignore", "--no-index", "--stdin", "-z"], input=(logical + "\0").encode(),
                env=git_environment(), capture_output=True, timeout=30)
            if ignored.returncode not in {0, 1}:
                raise StateConflict("skill_ignore_observation_incomplete")
            membership[name] = {"baseline": old, "index": index, "ignored": ignored.returncode == 0}
        content = {"root_mode": identity[2], "entries": _shape(entries), "dependencies": dependencies}
        return SkillPackage(id=digest([origin["project"], relative]), name=path.name,
            source_kind="origin_worktree", logical_path=relative, root_identity=identity,
            entries=entries, tree_hash=digest(content), dependencies=dependencies, membership=membership)

    def freeze_once(self, run, baseline, provider_bindings, authority, *, origin_worktree_ref,
                    package_paths, sensitive_paths=(), guards=None, dependencies=None):
        guards = guards or {}
        request = digest([run, baseline, provider_bindings, authority, origin_worktree_ref,
                          package_paths, list(sensitive_paths), guards, dependencies or {}])
        key = "skills/admission/" + request
        current = self.store.get(run, "skills/policy")
        if current is not None:
            policy = self.require_policy(run, current)
            if policy.request != request:
                raise StateConflict("skill_policy_already_frozen_from_different_inputs")
            return current
        origin = self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
        input_guards = {**guards, origin["boundary_key"]: origin["boundary"]}
        intent = {"version": 1, "request": request, "phase": "reserved", "guards": input_guards,
                  "origin": origin_worktree_ref}
        existing = self.store.reserve_skill_admission(run, key, intent, input_guards)
        if existing.get("phase") == "captured":
            policy_ref = existing["policy"]
            self.require_policy(run, policy_ref, published=False)
            self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
            return self.store.publish_skill_policy(run, key, existing, policy_ref, input_guards)
        if existing != intent:
            raise StateConflict("skill_admission_outcome_unknown: no recapture")
        capturing = {**intent, "phase": "capturing"}
        self.store.transition_skill_admission(run, key, intent, capturing)
        def retain_object(stream, kind):
            ref = self.artifacts.put_stream(stream, kind)
            self.store.retain_skill_capture_object(run, key, ref)
            return ref
        try:
            packages = [self._capture(origin, relative, (dependencies or {}).get(relative, {"status": "unknown"}),
                                      artifacts=SimpleNamespace(put_stream=retain_object))
                        for relative in package_paths]
            for package in packages:
                observed = collect(Path(origin["project"]) / package.logical_path,
                    expected_root=package.root_identity, sensitive_paths=sensitive_paths,
                    admission_prefix=package.logical_path)
                if _shape(observed) != _shape(package.entries):
                    raise StateConflict("skill_package_changed_before_publication")
            self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
            policy = TaskSkillPolicy(run=run, request=request, baseline=baseline,
                origin_worktree_ref=origin_worktree_ref, provider_bindings=provider_bindings,
                authority=authority, sensitive_paths=list(sensitive_paths), packages=packages)
            policy_ref = self.artifacts.put(policy.model_dump(), "task_skill_policy")
            captured = {**intent, "phase": "captured", "policy": policy_ref}
            self.store.transition_skill_admission(run, key, capturing, captured)
            return self.store.publish_skill_policy(run, key, captured, policy_ref, input_guards)
        except Exception as error:
            self.store.event(run, "skills.admission_blocked", {"request": request, "error_type": type(error).__name__})
            raise

    def require_policy(self, run, policy_ref, *, published=True):
        if published and self.store.get(run, "skills/policy") != policy_ref:
            raise StateConflict("skill_policy_missing_or_changed")
        policy = TaskSkillPolicy.model_validate(self.artifacts.json(policy_ref))
        if policy.run != run:
            raise StateConflict("skill_policy_wrong_owner")
        for package in policy.packages:
            for entry in package.entries.values():
                if entry["kind"] == "file":
                    raw = self.artifacts.bytes(entry["object"])
                    if len(raw) != entry["size"] or digest(raw) != entry["hash"]:
                        raise StateConflict("skill_package_object_changed")
            if digest({"root_mode": package.root_identity[2], "entries": _shape(package.entries),
                       "dependencies": package.dependencies}) != package.tree_hash:
                raise StateConflict("skill_package_manifest_changed")
        return policy
