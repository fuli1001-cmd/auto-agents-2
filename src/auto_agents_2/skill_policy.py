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
    version: Literal[1, 2] = 1
    mode: Literal["freeze_existing"] = "freeze_existing"
    run: str
    request: str
    baseline: str
    origin_worktree_ref: dict
    provider_bindings: dict
    authority: dict
    sensitive_paths: list[str]
    packages: list[SkillPackage]
    external_descriptor: dict | None = None
    external_roots: list[dict] = []
    promotion: Literal["next_run_only"] = "next_run_only"
    qualification: Literal["content_identity_only"] = "content_identity_only"


class SkillPolicyService:
    """Freeze complete local input observations; other origins await adapters.

    Normal startup uses the v2 original-project and managed-writer observation.
    Historical v1 boundary semantics remain separate. Neither input contract
    proves whole-host exclusion or qualifies native discovery/tool behavior.
    """

    def __init__(self, store):
        self.store = store
        self.artifacts = ArtifactStore(store.root, readonly=store.readonly)
        self.workspaces = WorkspaceManager(store.root.parent)

    def bind_external_domains(self, run, descriptor):
        from .codex_skill_domains import require_descriptor
        require_descriptor(descriptor)
        receipt = self.artifacts.put(descriptor, "skill_discovery_inputs")
        key = "skills/external-domain-inputs"
        conflict = False
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.store.checkpoint_get_db(db, run, key)
            if previous not in (None, receipt) or previous is None and self.store.checkpoint_get_db(db, run, "skills/policy"):
                self.store._put(db, run, "skills/external-domain-conflicts/" + receipt["hash"], receipt)
                conflict = True
            else:
                self.store._put(db, run, key, receipt)
        if conflict:
            raise StateConflict("External discovery inputs cannot replace or extend a frozen run")
        return receipt

    def bind_origin(self, run, project, baseline, *, boundary_key, sensitive_paths=()):
        """Retain v1 binding semantics; normal startup uses bind_observed_origin."""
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

    def bind_observed_origin(self, run, project, baseline, *, target, sensitive_paths=(), repo_layout=None):
        """Production input observation; no claim of external writer quiescence."""
        from .skill_origin import original_entry, ref_oid, require_observed_origin
        entry = original_entry(self.store, run, project, selected_head=ref_oid(project, "refs/heads/" + target),
            sensitive_paths=sensitive_paths, target=target, observed=True, baseline=baseline, repo_layout=repo_layout)
        value = {"version": 2, "run": run, "project": str(project), "baseline": baseline, "target": target,
            "root_identity": entry["root_identity"], "discovery_root": ".agents/skills",
            "sensitive_paths": list(sensitive_paths), "entry": entry}
        require_observed_origin(self.store, run, value, baseline, sensitive_paths)
        return self.artifacts.put(value, "skill_origin_worktree")

    def _origin(self, run, ref, baseline, sensitive_paths):
        try:
            value = self.artifacts.json(ref)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("skill_origin_unbound") from exc
        if value.get("version") == 2:
            from .skill_origin import require_observed_origin
            if value.get("run") != run or value.get("baseline") != baseline:
                raise StateConflict("skill_origin_unbound")
            return require_observed_origin(self.store, run, value, baseline, sensitive_paths)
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
        roots = ([row["observation"]["root"] for row in origin.get("entry", {}).get("repo_domain", {}).get("roots", [])]
                 or [".agents/skills"])
        if (not any(path.is_relative_to(root) and path != Path(root) for root in roots)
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
        from .skill_origin import ORIGIN_GIT_SETTINGS, observe_git
        observation_git = observe_git if origin["version"] == 2 else git
        settings = ORIGIN_GIT_SETTINGS if origin["version"] == 2 else []
        for line in observation_git(Path(origin["project"]), "ls-files", "--stage", "-z").split("\0"):
            if line:
                meta, name = line.split("\t", 1)
                mode, oid, stage = meta.split()
                if stage != "0":
                    raise StateConflict("skill_origin_index_conflict")
                indexed[name] = {"mode": mode, "oid": oid}
        membership = {}
        tracked = {name for name in {*baseline, *indexed} if name.startswith(relative + "/")}
        observed_files = {(path / name).as_posix() for name, row in entries.items() if row["kind"] == "file"}
        if tracked - observed_files:
            raise StateConflict("skill_tracked_member_missing_from_original_source")
        for name, row in entries.items():
            logical = (path / name).as_posix()
            old, index = baseline.get(logical), indexed.get(logical)
            if old != index:
                raise StateConflict("skill_tracked_or_staged_input_changed")
            if old:
                blob = subprocess.run(["git", "--literal-pathspecs", "-C", origin["project"], *settings, "cat-file", "blob", old["oid"]],
                    env=git_environment(), capture_output=True, check=True, timeout=30).stdout
                if row["kind"] != "file" or old["mode"] != row["git_mode"] or digest(blob) != row["hash"]:
                    raise StateConflict("skill_tracked_source_differs_from_baseline")
            ignored = subprocess.run(["git", "-C", origin["project"], *settings,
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
                    package_paths, sensitive_paths=(), guards=None, dependencies=None, external_descriptor=None):
        guards = guards or {}
        bound_external = self.store.get(run, "skills/external-domain-inputs")
        if bound_external != external_descriptor:
            raise StateConflict("Frozen policy must include its exact bound external discovery inputs")
        inputs = [run, baseline, provider_bindings, authority, origin_worktree_ref,
                  package_paths, list(sensitive_paths), guards, dependencies or {}]
        request = digest(inputs if external_descriptor is None else [*inputs, external_descriptor])
        key = "skills/admission/" + request
        current = self.store.get(run, "skills/policy")
        if current is not None:
            policy = self.require_policy(run, current)
            if policy.request != request:
                raise StateConflict("skill_policy_already_frozen_from_different_inputs")
            return current
        origin = self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
        external_roots = []
        if external_descriptor is not None:
            from .skill_external_inputs import selected_roots
            external_roots = selected_roots(self.artifacts.json(external_descriptor), origin, sensitive_paths)
            if self.store.get(run, "skills/external-domain-inputs") != external_descriptor:
                raise StateConflict("External discovery inputs lack their exact run binding")
            guards = {**guards, "skills/external-domain-inputs": external_descriptor}
        if origin["version"] == 2:
            domain = origin["entry"].get("repo_domain")
            expected_paths = ([path for row in domain["roots"] for path in row["observation"]["package_paths"]]
                              if domain else origin["entry"]["discovery"]["package_paths"])
            if package_paths != expected_paths:
                raise StateConflict("skill_capture_does_not_cover_discovery_domain")
            input_guards = {**guards, "skills/original-entry": origin["entry"]}
        else:
            input_guards = {**guards, origin["boundary_key"]: origin["boundary"]}
        intent = {"version": 1, "request": request, "phase": "reserved", "guards": input_guards,
                  "origin": origin_worktree_ref}
        if origin["version"] == 2:
            intent["managed"] = origin["entry"]["managed"]
        existing = self.store.reserve_skill_admission(run, key, intent, input_guards)
        if existing.get("phase") == "captured":
            policy_ref = existing["policy"]
            policy = self.require_policy(run, policy_ref, published=False)
            self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
            if policy.external_descriptor is not None:
                from .skill_external_inputs import require_unchanged
                descriptor = self.artifacts.json(policy.external_descriptor)
                for root in policy.external_roots:
                    require_unchanged(descriptor, root)
            return self.store.publish_skill_policy(run, key, existing, policy_ref, input_guards)
        if existing != intent:
            raise StateConflict("skill_admission_outcome_unknown: no recapture")
        if origin["version"] == 2:
            from .config import Cleanup
            from .resources import ResourceManager
            resource_key = "skills/admission-resources/" + request
            if self.store.get(run, resource_key) is None:
                resources = ResourceManager(self.store, Cleanup())
                path = self.store.root / "candidate-control" / run / ("skill-admission-" + request)
                resource = resources.register(path, "skill_capture", run)
                hold = resources.hold(path, "incomplete original skill capture", run)
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if self.store.checkpoint_get_db(db, run, resource_key) is None:
                        self.store._put(db, run, resource_key, {"resource": resource, "hold": hold, "origin": origin_worktree_ref})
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
            captured_roots = []
            if external_descriptor is not None:
                from .skill_external_inputs import observe, require_unchanged
                descriptor = self.artifacts.json(external_descriptor)
                captured_roots = [observe(descriptor, root, artifacts=SimpleNamespace(put_stream=retain_object),
                                          sensitive_paths=sensitive_paths) for root in external_roots]
                for root in captured_roots:
                    require_unchanged(descriptor, root)
            for package in packages:
                observed = collect(Path(origin["project"]) / package.logical_path,
                    expected_root=package.root_identity, sensitive_paths=sensitive_paths,
                    admission_prefix=package.logical_path)
                if _shape(observed) != _shape(package.entries):
                    raise StateConflict("skill_package_changed_before_publication")
            self._origin(run, origin_worktree_ref, baseline, sensitive_paths)
            policy = TaskSkillPolicy(version=2 if external_descriptor is not None else 1,
                run=run, request=request, baseline=baseline,
                origin_worktree_ref=origin_worktree_ref, provider_bindings=provider_bindings,
                authority=authority, sensitive_paths=list(sensitive_paths), packages=packages,
                external_descriptor=external_descriptor, external_roots=captured_roots)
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
        if policy.external_descriptor is not None:
            from .skill_external_inputs import require_objects, selected_roots
            descriptor = self.artifacts.json(policy.external_descriptor)
            expected = selected_roots(descriptor, self.artifacts.json(policy.origin_worktree_ref), policy.sensitive_paths)
            if (policy.version != 2 or self.store.get(run, "skills/external-domain-inputs") != policy.external_descriptor
                    or [row["root"] for row in policy.external_roots] != expected):
                raise StateConflict("Frozen external root set lost its original run inputs")
            for root in policy.external_roots:
                if root["descriptor_identity"] != digest(descriptor):
                    raise StateConflict("Frozen external root belongs to another discovery descriptor")
                require_objects(self.artifacts, root)
        elif policy.version != 1 or policy.external_roots:
            raise StateConflict("Skill policy has unbound external roots")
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
