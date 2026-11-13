"""Exact candidate repo-domain observations; not native precedence or admission."""
import stat
from pathlib import Path

from .candidate_workspace import directory_identity
from .faults import StateConflict
from .safe_files import directory_fd
from .util import digest
from .workspace import git

LEGACY_ADAPTER = "codex-repo-domain-v1"
ADAPTER = "codex-repo-domain-v2"


def _directory(path):
    with directory_fd(path) as fd:
        import os
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def _observe(candidates, access, *, cwd, repo_root, additional_dirs, native_identity, adapter):
    ref = access.candidate
    if ref is None or ref.seal != access.input_seal or adapter not in {ADAPTER, LEGACY_ADAPTER} or not native_identity:
        raise StateConflict("skill_repo_domain_invocation_unbound")
    root, cwd = Path(repo_root), Path(cwd)
    if root != Path(ref.source) or root != root.resolve():
        raise StateConflict("skill_repo_domain_wrong_public_git_root")
    data = candidates.record(ref)
    seal = candidates.verify_seal(ref, ref.seal)
    if access.mode == "candidate_write" and (data["status"] != "WRITING"
            or data.get("writer", {}).get("lease") != access.lease or access.purpose != data["spec"]["purpose"]):
        raise StateConflict("skill_repo_domain_writer_binding_changed")
    if access.mode == "read_only" and access.lease:
        raise StateConflict("skill_repo_domain_reader_inherited_writer")
    public_git = root.parent / "public-git"
    if directory_identity(root / ".git") != data["placeholders"][".git"]["identity"]:
        raise StateConflict("skill_repo_domain_public_git_placeholder_changed")
    roots, locations = [], []
    for number, directory in enumerate([cwd, *map(Path, additional_dirs)]):
        if directory != directory.resolve() or not directory.is_relative_to(root):
            raise StateConflict("skill_repo_domain_external_or_alias_directory_unadmitted")
        locations.append({"path": str(directory), "identity": _directory(directory)})
        if adapter == ADAPTER and number:
            continue  # --add-dir is not evidence of a native extraRoots entry.
        ancestors = [ancestor for ancestor in [directory, *directory.parents] if ancestor.is_relative_to(root)]
        if adapter == ADAPTER:
            ancestors.reverse()
        for ancestor in ancestors:
            relative = (ancestor / ".agents/skills").relative_to(root).as_posix()
            path = root / relative
            chain = {}
            missing = None
            for component in [ancestor, ancestor / ".agents", path]:
                name = component.relative_to(root).as_posix()
                try:
                    chain[name] = _directory(component)
                except FileNotFoundError:
                    missing = name
                    break
            members = {name.removeprefix(relative + "/"): entry for name, entry in seal.entries.items()
                       if name.startswith(relative + "/")}
            if missing and members:
                raise StateConflict("skill_repo_domain_absence_disagrees_with_source_seal")
            packages = []
            for name, entry in members.items():
                if Path(name).name != "SKILL.md" or entry["kind"] != "file":
                    continue
                package = Path(name).parent.as_posix()
                prefix = "" if package == "." else package + "/"
                packages.append({"path": str(path / package), "manifest": entry["object"],
                    "members": {key.removeprefix(prefix): value for key, value in members.items()
                                if key.startswith(prefix)}})
            roots.append({"chain": number, "path": str(path), "relative": relative, "ancestors": chain,
                "present": missing is None, "missing": missing, "members": members, "packages": packages})
    return {"version": 2 if adapter == ADAPTER else 1, "provider_kind": "codex", "adapter": adapter, "native_identity": native_identity,
        "candidate": ref.model_dump(), "access": access.model_dump(), "cwd": str(cwd), "repo_root": str(root),
        "additional_dirs": list(map(str, additional_dirs)), "locations": locations,
        "public_git": {"path": str(public_git), "identity": _directory(public_git), "tree": git(public_git, "rev-parse", "HEAD^{tree}")},
        "roots": roots, "source_role": "candidate_data_not_frozen_skill_rules",
        "ordering": ("project_root_to_cwd; additional_dirs are bindings, not extraRoots; catalog order is separate"
                     if adapter == ADAPTER else "cwd_to_repo_root_then_declared_additional_chains; native precedence not asserted"),
        "qualification": "repo_domain_observation_only"}


def bind(candidates, access, *, cwd, repo_root, additional_dirs=(), native_identity, adapter=ADAPTER):
    before = digest(candidates.record(access.candidate)) if access.candidate else None
    value = _observe(candidates, access, cwd=cwd, repo_root=repo_root, additional_dirs=additional_dirs,
                     native_identity=native_identity, adapter=adapter)
    receipt = candidates.artifacts.put(value, "skill_repo_domain")
    candidates.verify_seal(access.candidate, access.input_seal)
    key = "skills/repo-domain/" + digest([access.model_dump(), str(cwd), str(repo_root), list(map(str, additional_dirs)), native_identity, adapter])
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = candidates.store.checkpoint_get_db(db, access.candidate.run, key)
        candidate = candidates.store.checkpoint_get_db(db, access.candidate.run, candidates._key(access.candidate.id))
        if current not in (None, receipt) or digest(candidate) != before:
            raise StateConflict("skill_repo_domain_changed_before_binding")
        candidates.store._put(db, access.candidate.run, key, receipt)
    return receipt


def require(candidates, access, receipt, **inputs):
    persisted = candidates.artifacts.json(receipt)
    value = _observe(candidates, access, adapter=inputs.pop("adapter", persisted.get("adapter")),
                     additional_dirs=inputs.pop("additional_dirs", ()), **inputs)
    key = "skills/repo-domain/" + digest([access.model_dump(), value["cwd"], value["repo_root"],
        value["additional_dirs"], value["native_identity"], value["adapter"]])
    if candidates.store.get(access.candidate.run, key) != receipt or candidates.artifacts.json(receipt) != value:
        raise StateConflict("skill_repo_domain_receipt_or_invocation_changed")
    return value
