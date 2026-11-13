"""Delivery-only preservation of frozen original skill inputs; no write grant."""
import os
import stat
from pathlib import Path

from .artifacts import ArtifactStore
from .candidate_workspace import collect, directory_identity
from .faults import StateConflict
from .skill_policy import SkillPolicyService
from .util import digest
from .workspace import WorkspaceManager

FIELD = "retained_skill_inputs"


def _identity(store, run, journal, policy_ref):
    if (journal.get("identity_version") != 3
            or journal.get("candidate_binding", {}).get("candidate", {}).get("run") != run):
        raise StateConflict("Skill retention requires its exact delivery candidate run")
    policy = SkillPolicyService(store).require_policy(run, policy_ref)
    origin = ArtifactStore(store.root, readonly=True).json(policy.origin_worktree_ref)
    if origin.get("version") != 2:
        raise StateConflict("skill_retention_requires_observed_original_input")
    manager = WorkspaceManager(store.root.parent)
    before, after = manager.entries(journal["old"]), manager.entries(journal["candidate"])
    files, directories = {}, {}
    for package in policy.packages:
        selected = []
        for relative, entry in package.entries.items():
            member = package.membership[relative]
            path = package.logical_path + "/" + relative
            if entry["kind"] == "file" and member["baseline"] is None and member["index"] is None and path not in before:
                if any(path == name or path.startswith(name + "/") or name.startswith(path + "/") for name in after):
                    raise StateConflict("Delivery would collide with a retained original skill input")
                files[path] = {"hash": entry["hash"], "mode": entry["mode"], "size": entry["size"],
                               "identity": origin["entry"]["discovery"]["entries"][path]}
                selected.append(path)
        empty = [package.logical_path + "/" + path for path, entry in package.entries.items()
                 if entry["kind"] == "directory" and not any(
                     name.startswith(path + "/") and row["kind"] == "file" for name, row in package.entries.items())]
        for path in [*selected, *empty]:
            for ancestor in ([Path(path)] if path in empty else []) + list(Path(path).parents):
                name = ancestor.as_posix()
                if name == "." or not (name == ".agents" or name.startswith(".agents/")):
                    continue
                identity = (origin["entry"]["discovery"]["entries"].get(name)
                            or origin["entry"]["discovery"]["ancestors"].get(name))
                if identity:
                    directories[name] = identity[:4]
        if selected:
            directories[package.logical_path] = [*package.root_identity[:2], stat.S_IFDIR, package.root_identity[2]]
    if any(path == name or path.startswith(name + "/") for path in directories for name in after):
        raise StateConflict("Delivery would replace a retained skill input directory")
    return {"version": 1, "run": run, "policy": policy_ref, "origin": policy.origin_worktree_ref,
        "project": origin["project"], "root_identity": origin["root_identity"], "target": journal["target"],
        "old": journal["old"], "candidate": journal["candidate"], "files": files, "directories": directories}


def _require_live(store, value, journal):
    from .safe_files import directory_fd, regular_file
    from .skill_origin import observe_git
    project = store.root.parent
    if (str(project) != value["project"] or project != project.resolve()
            or [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)] != value["root_identity"]):
        raise StateConflict("Retained skill input project identity changed")
    observe_git(project, "status", "--porcelain", "--untracked-files=all", "-z")
    for path, expected in value["directories"].items():
        with directory_fd(project / path) as fd:
            info = os.fstat(fd)
            if [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode)] != expected:
                raise StateConflict("Retained skill input directory changed")
    for path, entry in value["files"].items():
        with directory_fd((project / path).parent) as parent, regular_file(parent, Path(path).name) as stream:
            def identity(info):
                return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode),
                        info.st_size, info.st_mtime_ns, info.st_ctime_ns]
            before = os.fstat(stream.fileno())
            if before.st_nlink != 1 or identity(before) != entry["identity"]:
                raise StateConflict("Retained skill input object changed")
            if digest(stream.read()) != entry["hash"] or identity(os.fstat(stream.fileno())) != entry["identity"]:
                raise StateConflict("Retained skill input bytes changed")
    # No new ignored members or empty directories acquire the old preservation
    # exception. Actual tracked source transitions remain the publication owner's.
    policy = SkillPolicyService(store).require_policy(value["run"], value["policy"])
    manager = WorkspaceManager(project)
    tracked = {**manager.entries(value["old"]), **manager.entries(value["candidate"])}
    allowed = set(value["files"]) | set(tracked) | set(value["directories"])
    allowed |= {parent.as_posix() for path in allowed for parent in Path(path).parents if parent != Path(".")}
    for package in policy.packages:
        if not any(path.startswith(package.logical_path + "/") or path == package.logical_path for path in value["files"] | value["directories"]):
            continue
        actual = collect(project / package.logical_path, sensitive_paths=policy.sensitive_paths,
            admission_prefix=package.logical_path, expected_root=package.root_identity)
        if any(package.logical_path + "/" + path not in allowed for path in actual):
            raise StateConflict("Retained skill package acquired unclassified members")


def prepare(store, run, journal):
    policy = store.get(run, "skills/policy")
    if policy is None:
        return None
    value = _identity(store, run, journal, policy)
    if not value["files"] and not value["directories"]:
        return None
    _require_live(store, value, journal)
    artifacts = ArtifactStore(store.root)
    receipt = artifacts.put(value, "retained_skill_inputs")
    key = "skills/delivery-retention/" + digest([journal["old"], journal["candidate"], policy])
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = store.checkpoint_get_db(db, run, key)
        if store.checkpoint_get_db(db, run, "skills/policy") != policy or previous not in (None, receipt):
            raise StateConflict("Skill retention publication inputs changed")
        store._put(db, run, key, receipt)
    return receipt


def require(store, run, journal):
    receipt = journal.get(FIELD)
    if not receipt:
        return {}
    value = ArtifactStore(store.root, readonly=True).json(receipt)
    key = "skills/delivery-retention/" + digest([journal["old"], journal["candidate"], value["policy"]])
    current = store.get(run, "delivery/journal", {})
    if (store.get(run, key) != receipt or current.get(FIELD) != receipt
            or any(current.get(k) != journal.get(k) for k in ("old", "candidate", "target"))
            or value != _identity(store, run, journal, value["policy"])):
        raise StateConflict("Skill retention journal or policy binding changed")
    _require_live(store, value, journal)
    return value["files"]
