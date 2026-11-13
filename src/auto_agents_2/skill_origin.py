"""Original-worktree input identity and exact frozen-member Git admission.

Read-only input consistency is separate from authorization for later Git writes.
"""
import hashlib
import os
import stat
from pathlib import Path

from .candidate_workspace import _shape, collect, directory_identity
from .faults import StateConflict
from .safe_files import directory_fd, regular_file
from .skill_policy import SkillPolicyService
from .util import digest
from .workspace import git


def index_identity(project):
    path = Path(git(project, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    with directory_fd(path.parent) as parent:
        try:
            before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return {"path": str(path), "present": False}
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise StateConflict("skill_origin_index_type_unproven")
        with regular_file(parent, path.name) as stream:
            opened = os.fstat(stream.fileno())
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
            after = os.fstat(stream.fileno())
        def identity(info):
            return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        if identity(before) != identity(opened) or identity(before) != identity(after):
            raise StateConflict("skill_origin_index_changed_during_observation")
        return {"path": str(path), "present": True, "identity": identity(before), "hash": sha}


def original_entry(store, run, project, *, selected_head, sensitive_paths):
    """Persist the explicit original P and preimages, without asserting quiescence."""
    project = Path(project)
    if project != project.resolve() or project != store.root.parent:
        raise StateConflict("skill_origin_unbound")
    value = {"version": 1, "run": run, "project": str(project), "selected_head": selected_head,
        "root_identity": [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)],
        "index": index_identity(project), "head": git(project, "rev-parse", "HEAD"),
        "branch": git(project, "symbolic-ref", "-q", "HEAD"), "discovery_root": ".agents/skills",
        "sensitive_paths": list(sensitive_paths), "phase": "bound"}
    key = "skills/original-entry"
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = store.checkpoint_get_db(db, run, key)
        if old not in (None, value):
            raise StateConflict("skill_original_entry_changed: retain original admission")
        store._put(db, run, key, value)
    return value


def require_entry(store, run, project, target):
    entry = store.get(run, "skills/original-entry")
    if not entry or entry.get("project") != str(project) or entry.get("run") != run:
        raise StateConflict("skill_origin_unbound")
    if (project != project.resolve() or project != store.root.parent
            or [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)] != entry["root_identity"]
            or git(project, "rev-parse", "HEAD") != entry["head"] or index_identity(project) != entry["index"]
            or git(project, "symbolic-ref", "-q", "HEAD") != entry["branch"]
            or git(project, "rev-parse", "refs/heads/" + target) != entry["selected_head"]):
        raise StateConflict("skill_original_worktree_preimage_changed")
    if entry["head"] != entry["selected_head"] or entry["branch"] != "refs/heads/" + target:
        raise StateConflict("skill_origin_branch_transition_unproven")
    return entry


def _clean_admission_value(store, run, project, target, policy_ref):
    entry = require_entry(store, run, project, target)
    service = SkillPolicyService(store)
    policy = service.require_policy(run, policy_ref)
    origin = service._origin(run, policy.origin_worktree_ref, entry["selected_head"], entry["sensitive_paths"])
    if origin["project"] != entry["project"] or origin["root_identity"] != entry["root_identity"]:
        raise StateConflict("skill_clean_admission_origin_changed")
    files = {}
    for package in policy.packages:
        observed = collect(project / package.logical_path, expected_root=package.root_identity,
            sensitive_paths=entry["sensitive_paths"], admission_prefix=package.logical_path)
        if _shape(observed) != _shape(package.entries):
            raise StateConflict("skill_original_package_changed_before_baseline")
        for name, member in package.entries.items():
            membership = package.membership[name]
            if member["kind"] == "file" and membership["baseline"] is None and membership["index"] is None:
                files[package.logical_path + "/" + name] = {"package": package.id, "hash": member["hash"], "mode": member["mode"]}
    require_entry(store, run, project, target)
    return {"version": 1, "run": run, "entry": entry, "target": target, "policy": policy_ref,
            "origin": policy.origin_worktree_ref, "untracked_files": files}, origin


def prepare_clean_admission(store, run, project, target, policy_ref):
    """Grant only exact untracked files of the complete, unchanged frozen input."""
    value, origin = _clean_admission_value(store, run, project, target, policy_ref)
    entry = value["entry"]
    service = SkillPolicyService(store)
    ref = service.artifacts.put(value, "skill_clean_admission")
    key = "skills/clean-admission/" + digest([target, entry])
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (store.checkpoint_get_db(db, run, "skills/original-entry") != entry
                or store.checkpoint_get_db(db, run, "skills/policy") != policy_ref
                or store.checkpoint_get_db(db, run, origin["boundary_key"]) != origin["boundary"]):
            raise StateConflict("skill_clean_admission_publication_changed")
        previous = store.checkpoint_get_db(db, run, key)
        if previous not in (None, ref):
            raise StateConflict("skill_clean_admission_conflict")
        store._put(db, run, key, ref)
    return ref


def require_clean_admission(store, run, project, target, ref):
    service = SkillPolicyService(store)
    value = service.artifacts.json(ref)
    entry = require_entry(store, run, project, target)
    if (value.get("entry") != entry or value.get("run") != run or value.get("target") != target
            or store.get(run, "skills/clean-admission/" + digest([target, entry])) != ref):
        raise StateConflict("skill_clean_admission_unowned")
    current, _ = _clean_admission_value(store, run, project, target, value["policy"])
    if current != value:
        raise StateConflict("skill_clean_admission_changed")
    return value["untracked_files"]
