"""Original-worktree input identity and exact frozen-member Git admission.

Read-only input consistency is separate from authorization for later Git writes.
"""
import hashlib
import json
import os
import stat
import subprocess
from pathlib import Path

from .candidate_workspace import _shape, canonical, collect, directory_identity
from .faults import StateConflict
from .readview import sensitive
from .safe_files import directory_fd, regular_file
from .skill_policy import SkillPolicyService
from .util import digest
from .workspace import git, git_environment

ORIGIN_GIT_SETTINGS = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
                       "-c", "diff.external=", "-c", "submodule.recurse=false"]


def _reject_filter_helpers(project):
    configured = subprocess.run(["git", "--literal-pathspecs", "-C", str(project), *ORIGIN_GIT_SETTINGS,
        "config", "--local", "--includes", "--name-only", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"],
        env=git_environment(), capture_output=True, timeout=30)
    if configured.returncode != 1:
        raise StateConflict("skill_origin_git_filter_observation_unsupported")


def observe_git(project, *args, **kwargs):
    """New origin observations must not execute repository-configured helpers."""
    if args and args[0] == "status":
        _reject_filter_helpers(project)
    return git(project, *ORIGIN_GIT_SETTINGS, *args, **kwargs)


def observe_git_bytes(project, *args):
    """Keep exact blob/checkout bytes; Git's text helper strips a final newline."""
    if "--filters" in args:
        _reject_filter_helpers(project)
    result = subprocess.run(["git", "--literal-pathspecs", "-C", str(project), *ORIGIN_GIT_SETTINGS, *args],
        env=git_environment(), capture_output=True, timeout=120)
    if result.returncode:
        raise StateConflict("skill_origin_git_byte_observation_failed")
    return result.stdout


def ref_oid(project, ref):
    result = subprocess.run(["git", "--literal-pathspecs", "-C", str(project), *ORIGIN_GIT_SETTINGS,
        "rev-parse", "--verify", "--quiet", ref], env=git_environment(), capture_output=True, timeout=30)
    if result.returncode == 1 and not result.stdout:
        return None
    if result.returncode or not result.stdout.strip():
        raise StateConflict("skill_origin_git_ref_unavailable")
    return result.stdout.decode("ascii").strip()


def managed_observation(store, run, *, db=None, observed_processes=None):
    """Facts about aa2-managed launches; never an external-host exclusion."""
    from .process_records import read_record
    if db is None:
        with store.connect() as connection:
            return managed_observation(store, run, db=connection, observed_processes=observed_processes)
    writers, accounted = {}, set()
    for key, data in store.checkpoint_rows_db(db, run, prefix="workspace-candidate/"):
        writer = data.get("writer")
        if not writer:
            if data.get("status") == "WRITING":
                raise StateConflict("skill_origin_managed_writer_identity_missing")
            continue
        cleanup = data.get("cleanup", {})
        retained = store.checkpoint_get_db(db, run, "candidate-cleanup/" + writer["attempt"])
        if (data.get("status") == "WRITING" or writer.get("status") != "cleaned"
                or cleanup.get("status") != "cleaned" or cleanup != retained
                or cleanup.get("attempt") != writer["attempt"] or cleanup.get("lease") != writer.get("lease")
                or not cleanup.get("supervisor")):
            raise StateConflict("skill_origin_managed_cleanup_unproven")
        writers[key] = {"writer": writer, "cleanup": cleanup}
        if cleanup.get("transport_attempt"):
            accounted.add(cleanup["transport_attempt"])
    starts, readers = set(), {}
    from .provider_cleanup import require as require_cleanup
    for row in db.execute("SELECT data FROM events WHERE run_id=? AND kind='agent.started'", (run,)):
        started = json.loads(row[0])
        attempt = started["attempt"]
        starts.add(attempt)
        if attempt not in accounted:
            readers[attempt] = require_cleanup(store, run, started, db=db)
    processes = observed_processes
    if processes is None:
        processes = {}
        for path in sorted((store.root / "processes").glob("*.json")):
            value = read_record(path)
            if value.get("version") != 3 or value.get("status") != "cleaned":
                raise StateConflict("skill_origin_managed_process_unresolved")
            processes[path.name] = digest(value)
    value = {"version": 1, "scope": "aa2_managed_only", "writers": writers, "processes": processes,
            "agent_attempts": sorted(starts), "state": "cleaned" if writers or readers or processes else "no_author_issued"}
    if readers:
        value["provider_cleanup"] = readers
    return value


def discovery_observation(project, sensitive_paths, *, root_relative=".agents/skills"):
    """Observe the entire local discovery domain, including absent ancestors."""
    def identity(info):
        return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode),
                info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    ancestors = {}
    root_relative = canonical(root_relative)
    if Path(root_relative).parts[-2:] != (".agents", "skills") or sensitive(Path(root_relative), sensitive_paths):
        raise StateConflict("skill_discovery_root_unadmitted")
    root_parts = Path(root_relative).parts
    for relative in [".", *[Path(*root_parts[:index]).as_posix() for index in range(1, len(root_parts) + 1)]]:
        path = project / relative
        try:
            with directory_fd(path) as fd:
                info = os.fstat(fd)
                ancestors[relative] = identity(info)[:4]
        except FileNotFoundError:
            return {"version": 1, "root": root_relative, "present": False, "missing": relative,
                    "ancestors": ancestors, "entries": {}, "package_paths": []}
    entries, packages = {}, []
    def visit(fd, relative):
        before = os.fstat(fd)
        names = sorted(os.listdir(fd))
        for name in names:
            path = relative / name
            if sensitive(path, sensitive_paths) or name in {".git", ".aa2"}:
                raise StateConflict("skill_discovery_private_path")
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if info.st_mode & 0o7000 or not info.st_mode & 0o400:
                raise StateConflict("skill_discovery_unsupported_mode")
            entries[path.as_posix()] = identity(info)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if identity(os.fstat(child)) != identity(info):
                        raise StateConflict("skill_discovery_directory_changed")
                    visit(child, path)
                finally:
                    os.close(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                if name == "SKILL.md":
                    if relative.as_posix() == root_relative:
                        raise StateConflict("skill_discovery_root_package_unsupported")
                    packages.append(relative.as_posix())
            else:
                raise StateConflict("skill_discovery_unsupported_type")
        if identity(os.fstat(fd)) != identity(before) or sorted(os.listdir(fd)) != names:
            raise StateConflict("skill_discovery_members_changed")
    with directory_fd(project / root_relative) as root:
        root_identity = identity(os.fstat(root))
        visit(root, Path(root_relative))
    return {"version": 1, "root": root_relative, "present": True, "ancestors": ancestors,
            "root_identity": root_identity, "entries": entries, "package_paths": sorted(packages)}


def index_identity(project):
    path = Path(observe_git(project, "rev-parse", "--path-format=absolute", "--git-path", "index"))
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


def repo_observation(project, sensitive_paths, layout):
    """An explicit controller layout, frozen before authors; no native winner inference."""
    from .skill_repo_domain import ADAPTER, LEGACY_ADAPTER, _directory
    if (set(layout) != {"cwd", "additional_dirs", "native_identity", "adapter"}
            or layout["adapter"] not in {ADAPTER, LEGACY_ADAPTER} or not layout["native_identity"]):
        raise StateConflict("skill_repo_layout_unbound")
    roots, locations = [], []
    for chain, name in enumerate([layout["cwd"], *layout["additional_dirs"]]):
        relative = Path(".") if name == "." else Path(canonical(name))
        if layout["adapter"] == ADAPTER:
            locations.append({"path": name, "identity": _directory(project / relative)})
            if chain:
                continue
        ancestors = [relative, *relative.parents]
        if layout["adapter"] == ADAPTER:
            ancestors.reverse()
        for ancestor in ancestors:
            root = (ancestor / ".agents/skills").as_posix()
            roots.append({"chain": chain, "observation": discovery_observation(project, sensitive_paths, root_relative=root)})
    if layout["adapter"] == ADAPTER:
        return {"layout": layout, "roots": roots, "locations": locations,
                "ordering": "project root to cwd; additional_dirs are bindings, not extraRoots"}
    return {"layout": layout, "roots": roots, "ordering": "declared chains, cwd to root; not native precedence"}


def original_entry(store, run, project, *, selected_head, sensitive_paths, target=None, observed=False, baseline=None, repo_layout=None):
    """Persist the explicit original P and preimages, without asserting quiescence."""
    project = Path(project)
    if project != project.resolve() or project != store.root.parent:
        raise StateConflict("skill_origin_unbound")
    value = {"version": 1, "run": run, "project": str(project), "selected_head": selected_head,
        "root_identity": [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)],
        "index": index_identity(project), "head": ref_oid(project, "HEAD"),
        "branch": observe_git(project, "symbolic-ref", "-q", "HEAD"), "discovery_root": ".agents/skills",
        "sensitive_paths": list(sensitive_paths), "phase": "bound"}
    if observed:
        value.update(version=2, target=target, baseline=baseline or selected_head, managed=managed_observation(store, run),
            discovery=discovery_observation(project, sensitive_paths),
            status=observe_git(project, "status", "--porcelain", "--untracked-files=all", "-z"),
            consistency="complete_read_observation_not_atomic_host_snapshot")
        if repo_layout is not None:
            value["repo_domain"] = repo_observation(project, sensitive_paths, repo_layout)
    key = "skills/original-entry"
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = store.checkpoint_get_db(db, run, key)
        if old not in (None, value):
            raise StateConflict("skill_original_entry_changed: retain original admission")
        if observed and managed_observation(store, run, db=db) != value["managed"]:
            raise StateConflict("skill_origin_managed_boundary_changed")
        store._put(db, run, key, value)
    return value


def require_entry(store, run, project, target):
    entry = store.get(run, "skills/original-entry")
    if not entry or entry.get("project") != str(project) or entry.get("run") != run:
        raise StateConflict("skill_origin_unbound")
    if (project != project.resolve() or project != store.root.parent
            or [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)] != entry["root_identity"]
            or ref_oid(project, "HEAD") != entry["head"] or index_identity(project) != entry["index"]
            or observe_git(project, "symbolic-ref", "-q", "HEAD") != entry["branch"]
            or ref_oid(project, "refs/heads/" + target) != entry["selected_head"]):
        raise StateConflict("skill_original_worktree_preimage_changed")
    if entry["head"] != entry["selected_head"] or entry["branch"] != "refs/heads/" + target:
        raise StateConflict("skill_origin_branch_transition_unproven")
    return entry


def require_observed_origin(store, run, value, baseline, sensitive_paths):
    project = Path(value["project"])
    entry = require_entry(store, run, project, value["target"])
    if (entry != value["entry"] or entry.get("version") != 2 or entry["baseline"] != baseline
            or entry["sensitive_paths"] != list(sensitive_paths)
            or discovery_observation(project, sensitive_paths) != entry["discovery"]
            or observe_git(project, "status", "--porcelain", "--untracked-files=all", "-z") != entry["status"]
            or managed_observation(store, run) != entry["managed"]):
        raise StateConflict("skill_origin_observation_changed")
    if entry.get("repo_domain") and repo_observation(project, sensitive_paths, entry["repo_domain"]["layout"]) != entry["repo_domain"]:
        raise StateConflict("skill_origin_repo_domain_changed")
    return value


def _clean_admission_value(store, run, project, target, policy_ref):
    entry = require_entry(store, run, project, target)
    service = SkillPolicyService(store)
    policy = service.require_policy(run, policy_ref)
    origin = service._origin(run, policy.origin_worktree_ref, entry.get("baseline", entry["selected_head"]), entry["sensitive_paths"])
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
                or origin["version"] == 1 and store.checkpoint_get_db(db, run, origin["boundary_key"]) != origin["boundary"]
                or origin["version"] == 2 and managed_observation(store, run, db=db) != entry["managed"]):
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
