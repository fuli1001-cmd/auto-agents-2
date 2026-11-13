"""Candidate skill anchors are enumerable source, never skipped placeholders."""
import os
import stat
from pathlib import Path

from .candidate_workspace import canonical, directory_identity
from .faults import StateConflict
from .safe_files import directory_fd
from .skill_policy import SkillPolicyService
from .util import digest

CONTRACT = "task_skill_policy"


def policy_for(candidates, spec):
    ref = candidates.store.get(spec.run, "skills/policy")
    if ref is None and CONTRACT not in spec.contracts:
        return None  # Historical candidate API; new provider dispatch must gate it.
    if ref is None or spec.contracts.get(CONTRACT) != ref.get("hash"):
        raise StateConflict("skill_candidate_policy_missing_or_changed")
    SkillPolicyService(candidates.store).require_policy(spec.run, ref)
    return ref


def reserve_candidate(candidates, spec, commit, parent, initialization, cid, edit_authority=None):
    key = "skills/candidate-slot/" + digest([spec.model_dump(), commit,
        parent.model_dump() if parent else None, initialization, edit_authority])
    value = {"version": 1, "candidate": cid, "spec": spec.model_dump(), "commit": commit}
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = candidates.store.checkpoint_get_db(db, spec.run, key)
        if previous is not None:
            return previous["candidate"], False
        candidates.store._put(db, spec.run, key, value)
    return cid, True


def prepare_anchors(candidates, spec, source, cid, policy_ref, *, directories=()):
    """First bounded discovery domain. Other provider roots await their adapter."""
    anchors = []
    paths = {".agents", ".agents/skills"}
    for directory in directories:
        path = Path(canonical(directory))
        paths.update(parent.as_posix() for parent in (path, *path.parents) if parent != Path("."))
    for relative in sorted(paths, key=lambda path: (len(Path(path).parts), path)):
        path = source / canonical(relative)
        key = "skills/anchor/" + cid + "/" + digest(relative)
        if candidates.store.get(spec.run, key) is not None:
            raise StateConflict("skill_anchor_preparation_unknown: preserve the existing candidate")
        with directory_fd(path.parent) as parent:
            info = os.fstat(parent)
            parent_identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
            try:
                before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                before = None
            if before is not None and (not stat.S_ISDIR(before.st_mode) or stat.S_IMODE(before.st_mode) != 0o755):
                raise StateConflict("skill_anchor_existing_type_or_mode_conflict")
            intent = {"version": 1, "phase": "reserved", "run": spec.run, "candidate": cid,
                "path": relative, "parent_identity": parent_identity, "policy": policy_ref,
                "created": before is None, "mode": 0o755}
            candidates.store.checkpoint(spec.run, key, intent)
            if before is None:
                os.mkdir(path.name, 0o755, dir_fd=parent)
                os.fsync(parent)
            with directory_fd(path) as child:
                observed = os.fstat(child)
                identity = [observed.st_dev, observed.st_ino, stat.S_IMODE(observed.st_mode)]
                if identity[2] != 0o755 or before is not None and identity[:2] != [before.st_dev, before.st_ino]:
                    raise StateConflict("skill_anchor_changed_during_preparation")
            receipt = candidates.artifacts.put({**intent, "phase": "completed", "identity": identity}, "skill_mount_anchor")
            candidates.store.checkpoint(spec.run, key, {**intent, "phase": "completed", "receipt": receipt})
            anchors.append(receipt)
    return anchors


def verify_anchors(candidates, ref, data):
    result = {}
    for receipt in data.get("mount_anchors", []):
        row = candidates.artifacts.json(receipt)
        path = Path(ref.source) / canonical(row["path"])
        owned = candidates.store.get(ref.run, "skills/anchor/" + ref.id + "/" + digest(row["path"]), {})
        if (row.get("phase") != "completed" or row.get("run") != ref.run or row.get("candidate") != ref.id
                or row.get("policy") != data.get("skill_policy_ref") or owned.get("receipt") != receipt):
            raise StateConflict("skill_anchor_ownership_changed")
        with directory_fd(path) as directory, directory_fd(path.parent) as parent:
            here, above = os.fstat(directory), os.fstat(parent)
            if ([here.st_dev, here.st_ino, stat.S_IMODE(here.st_mode)] != row["identity"]
                    or [above.st_dev, above.st_ino, stat.S_IMODE(above.st_mode)] != row["parent_identity"]):
                raise StateConflict("skill_anchor_identity_changed")
        result[row["path"]] = row
    return result


def bind_candidate(candidates, spec, ref, policy_ref, anchors, entries, edit_authority=None):
    policy = SkillPolicyService(candidates.store).require_policy(spec.run, policy_ref)
    value = {"version": 1, "run": spec.run, "task": spec.task, "origin": spec.origin,
        "operation": spec.operation, "generation": spec.generation, "candidate": ref.model_dump(),
        "spec_hash": digest(spec.model_dump()), "policy": policy_ref, "anchors": anchors,
        "discovery_roots": [".agents/skills"], "edit_authority": None,
        "source_members": {package.id: {"path": package.logical_path,
            "presence": "present" if package.logical_path in entries else "absent",
            "members": {name: (package.logical_path + "/" + name) in entries for name in package.entries}}
            for package in policy.packages}}
    if edit_authority is not None:
        from .skill_development import source_entries
        value.update(source_entries(candidates, spec, ref, policy_ref, edit_authority))
        value["edit_authority"] = edit_authority
    return candidates.artifacts.put(value, "candidate_skill_binding")


def require_binding(candidates, ref, data):
    policy_ref = data.get("skill_policy_ref")
    if not policy_ref:
        if (data.get("skill_binding") or data.get("mount_anchors")
                or CONTRACT in data.get("spec", {}).get("contracts", {})
                or CONTRACT in data.get("baseline", {}).get("contracts", {})):
            raise StateConflict("skill_candidate_binding_missing")
        return None
    SkillPolicyService(candidates.store).require_policy(ref.run, policy_ref)
    binding = candidates.artifacts.json(data.get("skill_binding", {}))
    if (binding.get("policy") != policy_ref or binding.get("spec_hash") != digest(data["spec"])
            or binding.get("candidate", {}).get("id") != ref.id
            or binding.get("candidate", {}).get("source") != ref.source
            or binding.get("candidate", {}).get("directory_identity") != directory_identity(Path(ref.source))
            or binding.get("candidate", {}).get("seal") != data["input_seal"]
            or binding.get("anchors") != data.get("mount_anchors")):
        raise StateConflict("skill_candidate_binding_changed")
    verify_anchors(candidates, ref, data)
    from .skill_development import verify_entries
    verify_entries(ref, binding)
    return binding
