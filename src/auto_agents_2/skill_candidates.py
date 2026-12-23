"""Candidate skill anchors are enumerable source, never skipped placeholders."""
import os
import re
import stat
from pathlib import Path

from .candidate_workspace import canonical, directory_identity
from .faults import HumanIntervention, HumanRequirement, StateConflict
from .safe_files import directory_fd
from .skill_policy import SkillPolicyService
from .util import digest

CONTRACT = "task_skill_policy"
ANCHOR_MODE_MISMATCH = "skill_anchor_changed_during_preparation"
INITIALIZATION_UNKNOWN = "skill_candidate_initialization_unknown: no replacement candidate"


def require_fresh_candidate_umask():
    """Return whether fresh public source needs a scoped default ACL."""
    try:
        with Path("/proc/self/status").open("rb") as status:
            raw_mask = next((line.removeprefix(b"Umask:").strip()
                             for line in status if line.startswith(b"Umask:")), b"")
    except OSError:
        raw_mask = b""
    if re.fullmatch(rb"0[0-7]{3}", raw_mask):
        mask = int(raw_mask, 8)
        if mask == 0o077:
            return True
        # Anchors request 0755. Materialized source parents use mkdir's default 0777.
        anchor_mode, parent_mode = 0o755 & ~mask, 0o777 & ~mask
        if (anchor_mode, parent_mode) == (0o755, 0o755):
            return False
        reason = (f"Controller umask {mask:04o} yields anchor mode {anchor_mode:04o} and source parent "
                  f"mode {parent_mode:04o}. Fresh skill candidates require both modes to be 0755.")
    else:
        reason = "Cannot read a valid controller Umask from /proc/self/status for fresh skill candidates."
    raise HumanIntervention(HumanRequirement(kind="external_input", reason=reason,
        action="Ensure /proc/self/status is readable and restart the AA2 controller with umask 022.",
        resume_condition="The controller verifies compatible creation modes before reserving a fresh candidate."),
        reason_code="skill_candidate_creation_mode_unavailable", phase="candidate_preparation")


def discovery_roots(candidates, run, policy_ref):
    policy = SkillPolicyService(candidates.store).require_policy(run, policy_ref)
    origin = candidates.artifacts.json(policy.origin_worktree_ref)
    domain = origin.get("entry", {}).get("repo_domain")
    return [row["observation"]["root"] for row in domain["roots"]] if domain else [".agents/skills"]


def policy_for(candidates, spec):
    ref = candidates.store.get(spec.run, "skills/policy")
    if ref is None and CONTRACT not in spec.contracts:
        return None  # Historical candidate API; new provider dispatch must gate it.
    if ref is None or spec.contracts.get(CONTRACT) != ref.get("hash"):
        raise StateConflict("skill_candidate_policy_missing_or_changed")
    SkillPolicyService(candidates.store).require_policy(spec.run, ref)
    return ref


def reservation_inputs(spec, commit, parent, initialization, edit_authority):
    inputs = [spec.model_dump(), commit, parent.model_dump() if parent else None, initialization]
    key = "skills/candidate-slot/" + digest(inputs)
    legacy_key = "skills/candidate-slot/" + digest([*inputs, edit_authority])
    guard = "skills/candidate-reservation/" + digest([spec.operation, spec.generation])
    return key, legacy_key, guard, digest([*inputs, edit_authority])


def reservation_value(spec, commit, cid, edit_authority):
    return {"version": 1, "candidate": cid, "spec": spec.model_dump(), "commit": commit,
            "edit_authority": edit_authority}


def reserve_candidate(candidates, spec, commit, parent, initialization, cid, edit_authority=None, *, preparation=None,
                      retry=None):
    from .candidate_preparation import ordinary_source

    key, legacy_key, guard, request = reservation_inputs(spec, commit, parent, initialization, edit_authority)
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if retry is not None:
            from .provider_recovery import ProviderRecovery
            if type(retry) is not ProviderRecovery or preparation is not None or initialization is not None:
                raise StateConflict("Invalid model retry reservation")
            return retry.reserve_candidate(candidates, db, spec, request, cid)
        if preparation is not None:
            preparation.require(candidates.store, spec)
            if preparation.admit is not None:
                preparation.admit(db, cid)
        reservation = candidates.store.checkpoint_get_db(db, spec.run, guard)
        if reservation is not None:
            if reservation["request"] != request:
                raise StateConflict("skill_candidate_reservation_changed")
            if spec.stage == "clarify":
                from .clarify_anchor_recovery import claim_materialization
                if claim_materialization(candidates, db, spec, key, reservation):
                    return reservation["candidate"], True, ordinary_source(candidates.store.root, spec.run)
            return reservation["candidate"], False, None
        # Preserve earlier slot records byte-for-byte. A changed request cannot
        # allocate another source under the same operation/generation.
        for old_key, previous in candidates.store.checkpoint_rows_db(db, spec.run, prefix="skills/candidate-slot/"):
            old_spec = previous["spec"]
            if (old_spec["operation"], old_spec["generation"]) != (spec.operation, spec.generation):
                continue
            if (old_key not in {key, legacy_key}
                    or old_key == key and previous.get("edit_authority") != edit_authority):
                raise StateConflict("skill_candidate_reservation_changed")
            candidates.store._put(db, spec.run, guard, {"request": request, "candidate": previous["candidate"]})
            return previous["candidate"], False, None
        creation = preparation or ordinary_source(candidates.store.root, spec.run)
        candidates.store._put(db, spec.run, key, reservation_value(spec, commit, cid, edit_authority))
        candidates.store._put(db, spec.run, guard, {"request": request, "candidate": cid})
    return cid, True, creation


def anchor_paths(candidates, spec, policy_ref, directories=()):
    paths = set()
    for directory in [*discovery_roots(candidates, spec.run, policy_ref), *directories]:
        path = Path(canonical(directory))
        paths.update(parent.as_posix() for parent in (path, *path.parents) if parent != Path("."))
    return sorted(paths, key=lambda path: (len(Path(path).parts), path))


def prepare_anchors(candidates, spec, source, cid, policy_ref, *, directories=(), parent_candidate=None):
    """Prepare every frozen repo root; other provider domains remain unqualified."""
    anchors = []
    inherited = {}
    if parent_candidate is not None:
        previous = candidates.record(parent_candidate)
        candidates.verify_seal(parent_candidate, parent_candidate.seal)
        if previous.get("skill_policy_ref") != policy_ref:
            raise StateConflict("skill_anchor_parent_policy_changed")
        for ref in previous.get("mount_anchors", []):
            row = candidates.artifacts.json(ref)
            if row["created"] or row.get("inherited"):
                inherited[row["path"]] = ref
    for relative in anchor_paths(candidates, spec, policy_ref, directories):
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
            if before is not None and relative in inherited:
                intent["inherited"] = {"candidate": parent_candidate.model_dump(), "anchor": inherited[relative]}
            candidates.store.checkpoint(spec.run, key, intent)
            if before is None:
                os.mkdir(path.name, 0o755, dir_fd=parent)
                os.fsync(parent)
            with directory_fd(path) as child:
                observed = os.fstat(child)
                identity = [observed.st_dev, observed.st_ino, stat.S_IMODE(observed.st_mode)]
                if identity[2] != 0o755 or before is not None and identity[:2] != [before.st_dev, before.st_ino]:
                    raise StateConflict(ANCHOR_MODE_MISMATCH)
            receipt = candidates.artifacts.put({**intent, "phase": "completed", "identity": identity}, "skill_mount_anchor")
            candidates.store.checkpoint(spec.run, key, {**intent, "phase": "completed", "receipt": receipt})
            anchors.append(receipt)
    return anchors


def verify_anchors(candidates, ref, data):
    result = {}
    # Every inherited anchor must name this candidate's single recorded parent.
    # Check its complete seal once per traversal, but verify each anchor independently.
    previous = None
    for receipt in data.get("mount_anchors", []):
        row = candidates.artifacts.json(receipt)
        path = Path(ref.source) / canonical(row["path"])
        owned = candidates.store.get(ref.run, "skills/anchor/" + ref.id + "/" + digest(row["path"]), {})
        if (row.get("phase") != "completed" or row.get("run") != ref.run or row.get("candidate") != ref.id
                or row.get("policy") != data.get("skill_policy_ref") or owned.get("receipt") != receipt):
            raise StateConflict("skill_anchor_ownership_changed")
        if row.get("inherited"):
            from .candidate_workspace import CandidateRef
            parent = CandidateRef.model_validate(row["inherited"]["candidate"])
            if data.get("parent") != parent.model_dump() or parent.id == ref.id:
                raise StateConflict("skill_anchor_inheritance_changed")
            if previous is None:
                previous = candidates.record(parent)
                candidates.verify_seal(parent, parent.seal)
            ancestor = candidates.artifacts.json(row["inherited"]["anchor"])
            if (previous.get("skill_policy_ref") != data.get("skill_policy_ref")
                    or row["inherited"]["anchor"] not in previous.get("mount_anchors", [])
                    or ancestor["path"] != row["path"] or not (ancestor["created"] or ancestor.get("inherited"))):
                raise StateConflict("skill_anchor_inheritance_unowned")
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
        "discovery_roots": discovery_roots(candidates, spec.run, policy_ref), "edit_authority": None,
        "source_members": {package.id: {"path": package.logical_path,
            "presence": "present" if package.logical_path in entries else "absent",
            "members": {name: (package.logical_path + "/" + name) in entries for name in package.entries}}
            for package in policy.packages}}
    if edit_authority is not None:
        from .skill_development import source_entries
        value.update(source_entries(candidates, spec, ref, policy_ref, edit_authority))
        value["edit_authority"] = edit_authority
    from .skill_development import describe_entries
    present = [{"path": path, "kind": "directory"} for path, entry in entries.items()
               if Path(path).parent.as_posix() in value["discovery_roots"] and entry["kind"] == "directory"]
    selected = value.get("source_entries", [])
    for target in present:
        if not any(row["path"] == target["path"] for row in selected):
            selected.extend(describe_entries(candidates, ref, [target])["source_entries"])
    value["source_entries"] = selected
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
            or binding.get("anchors") != data.get("mount_anchors")
            or binding.get("discovery_roots") != discovery_roots(candidates, ref.run, policy_ref)):
        raise StateConflict("skill_candidate_binding_changed")
    verify_anchors(candidates, ref, data)
    from .skill_development import verify_entries
    verify_entries(ref, binding)
    return binding
