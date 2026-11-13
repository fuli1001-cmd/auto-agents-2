"""Frozen skill materialization, distinct from candidate and native capability."""
import os
import stat
from pathlib import Path

from .candidate_workspace import _shape, canonical, collect, directory_identity
from .faults import StateConflict
from .safe_files import directory_fd, write_regular
from .skill_policy import SkillPolicyService
from .util import digest


def snapshot_entries(policy, origin=None, *, root_relative=".agents/skills"):
    """Merge complete package observations without inventing container modes."""
    entries = {}
    root = Path(canonical(root_relative))
    domains = (origin or {}).get("entry", {}).get("repo_domain", {}).get("roots", [])
    roots = {row["observation"]["root"]: row["observation"] for row in domains}
    if root_relative not in (roots or {".agents/skills": {}}):
        raise StateConflict("skill_snapshot_root_not_frozen")
    observation = roots.get(root_relative, (origin or {}).get("entry", {}).get("discovery", {}))
    def add(name, entry):
        previous = entries.get(name)
        if previous is not None and _shape({name: previous}) != _shape({name: entry}):
            raise StateConflict("skill_snapshot_overlapping_package_observations_disagree")
        entries[name] = entry
    for package in policy.packages:
        path = Path(canonical(package.logical_path))
        if not path.is_relative_to(root):
            continue
        if path == root:
            raise StateConflict("skill_snapshot_origin_domain_unknown")
        relative = path.relative_to(root)
        for parent in reversed(relative.parents):
            if parent == Path("."):
                continue
            logical = (root / parent).as_posix()
            observed = observation.get("entries", {}).get(logical)
            if not observed or observed[2] != stat.S_IFDIR:
                raise StateConflict("skill_snapshot_container_observation_missing")
            add(parent.as_posix(), {"kind": "directory", "mode": observed[3]})
        add(relative.as_posix(), {"kind": "directory", "mode": package.root_identity[2]})
        for name, entry in package.entries.items():
            add(relative.as_posix() + "/" + canonical(name), entry)
    return entries


def _snapshot_input(candidates, policy, policy_ref, root_relative, external_root):
    if external_root is not None:
        from .skill_external_projection import tree
        entries, mode, anchors = tree(policy, external_root)
        return entries, mode, anchors, digest([policy_ref, "external", external_root])
    entries = snapshot_entries(policy, candidates.artifacts.json(policy.origin_worktree_ref), root_relative=root_relative)
    token = policy_ref["hash"] if root_relative == ".agents/skills" else digest([policy_ref, root_relative])
    return entries, 0o755, [], token


def require_snapshot(candidates, run, policy_ref, receipt, *, root_relative=".agents/skills", external_root=None):
    service = SkillPolicyService(candidates.store)
    policy = service.require_policy(run, policy_ref)
    if external_root is not None:
        root_relative = ""
    entries, mode, anchors, token = _snapshot_input(candidates, policy, policy_ref, root_relative, external_root)
    key = "skills/snapshot/" + token
    owned = candidates.store.get(run, key, {})
    value = candidates.artifacts.json(receipt)
    path = candidates.store.root / "candidate-control" / run / ("skill-snapshot-" + token) / "tree"
    if (owned.get("phase") != "completed" or owned.get("receipt") != receipt
            or value.get("run") != run or value.get("policy") != policy_ref or value.get("path") != str(path)
            or value.get("root_relative", ".agents/skills") != root_relative
            or value.get("external_root") != external_root or value["root_identity"][2] != mode
            or value.get("namespace_anchors", []) != anchors):
        raise StateConflict("skill_snapshot_unowned")
    observed = collect(path, sensitive_paths=policy.sensitive_paths, admission_prefix=root_relative,
                       expected_root=value["root_identity"])
    expected = _shape(entries)
    if _shape(observed) != expected or value["entries"] != expected:
        raise StateConflict("skill_snapshot_changed: retain evidence; no host refresh")
    return value


def materialize_snapshot(candidates, run, policy_ref, *, root_relative=".agents/skills", external_root=None):
    """Once-only materialization from immutable artifacts, including empty roots.

    An interrupted write remains unknown. This method never recaptures the host,
    overwrites retained material or manufactures a provider capability receipt.
    """
    policy = SkillPolicyService(candidates.store).require_policy(run, policy_ref)
    if external_root is not None:
        root_relative = ""
    entries, mode, anchors, token = _snapshot_input(candidates, policy, policy_ref, root_relative, external_root)
    key = "skills/snapshot/" + token
    existing = candidates.store.get(run, key)
    if existing is not None:
        if existing.get("phase") != "completed":
            raise StateConflict("skill_snapshot_materialization_unknown")
        require_snapshot(candidates, run, policy_ref, existing["receipt"], root_relative=root_relative, external_root=external_root)
        return existing["receipt"]
    root = candidates.store.root / "candidate-control" / run / ("skill-snapshot-" + token)
    resource = candidates.resources.register(root, "skill_snapshot", run)
    hold = candidates.resources.hold(root, "frozen run skill input", run)
    intent = {"version": 1, "phase": "started", "run": run, "policy": policy_ref,
              "path": str(root / "tree"), "resource": resource, "hold": hold, "root_relative": root_relative}
    if external_root is not None:
        intent.update(external_root=external_root, namespace_anchors=anchors)
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (candidates.store.checkpoint_get_db(db, run, key) is not None
                or candidates.store.checkpoint_get_db(db, run, "skills/policy") != policy_ref):
            raise StateConflict("skill_snapshot_reservation_changed")
        candidates.store._put(db, run, key, intent)
    with directory_fd(root, create=True) as parent:
        os.mkdir("tree", mode=0o755, dir_fd=parent)
        os.fsync(parent)
    path = root / "tree"
    with directory_fd(path) as directory:
        os.fchmod(directory, 0o755)
    identity = [*directory_identity(path), mode]
    for name, entry in sorted(entries.items(), key=lambda row: (len(Path(row[0]).parts), row[0])):
        target = path / canonical(name)
        with directory_fd(target.parent) as parent:
            if entry["kind"] == "directory":
                # Materialization is controller-owned. Restore original modes
                # after children exist, including read-only package directories.
                os.mkdir(target.name, mode=0o700, dir_fd=parent)
                with directory_fd(target) as directory:
                    os.fchmod(directory, 0o700)
                os.fsync(parent)
            elif entry["kind"] == "file":
                if os.path.lexists(target):
                    raise StateConflict("skill_snapshot_unexpected_existing_member")
                write_regular(parent, target.name, candidates.artifacts.bytes(entry["object"]), mode=entry["mode"])
            else:
                raise StateConflict("skill_snapshot_unsupported_entry")
    for name, entry in sorted(entries.items(), key=lambda row: -len(Path(row[0]).parts)):
        if entry["kind"] == "directory":
            with directory_fd(path / name) as directory:
                os.fchmod(directory, entry["mode"])
                os.fsync(directory)
    with directory_fd(path) as directory:
        os.fchmod(directory, mode)
        os.fsync(directory)
    observed = collect(path, sensitive_paths=policy.sensitive_paths, admission_prefix=root_relative, expected_root=identity)
    if _shape(observed) != _shape(entries):
        raise StateConflict("skill_snapshot_materialization_changed")
    receipt = candidates.artifacts.put({**intent, "phase": "completed", "root_identity": identity,
                                       "entries": _shape(entries)}, "skill_snapshot")
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (candidates.store.checkpoint_get_db(db, run, key) != intent
                or candidates.store.checkpoint_get_db(db, run, "skills/policy") != policy_ref):
            raise StateConflict("skill_snapshot_publication_changed")
        candidates.store._put(db, run, key, {**intent, "phase": "completed", "receipt": receipt})
    require_snapshot(candidates, run, policy_ref, receipt, root_relative=root_relative, external_root=external_root)
    return receipt


def _repo_invocation(candidates, access, policy_ref):
    policy = SkillPolicyService(candidates.store).require_policy(access.candidate.run, policy_ref)
    origin = candidates.artifacts.json(policy.origin_worktree_ref)
    layout = origin.get("entry", {}).get("repo_domain", {}).get("layout")
    if layout is None:
        return None
    root = Path(access.candidate.source)
    return {"cwd": str(root / layout["cwd"]), "repo_root": str(root),
            "additional_dirs": [str(root / name) for name in layout["additional_dirs"]],
            "native_identity": layout["native_identity"], "adapter": layout["adapter"]}


def _projection(candidates, access, snapshot, repo_domain=None, external=None):
    from .skill_candidates import require_binding, verify_anchors
    from .skill_development import invocation_entries
    ref = access.candidate
    if ref is None:
        raise StateConflict("skill_projection_requires_candidate")
    data = candidates.record(ref)
    binding = require_binding(candidates, ref, data)
    if binding is None:
        raise StateConflict("skill_projection_requires_run_policy")
    invocation = _repo_invocation(candidates, access, data["skill_policy_ref"])
    if invocation is not None:
        from .skill_repo_domain import require
        require(candidates, access, repo_domain, **invocation)
    elif repo_domain is not None:
        raise StateConflict("skill_projection_unbound_repo_domain")
    entries = invocation_entries(candidates, access)
    role = "author" if access.mode == "candidate_write" else "read_only"
    anchors = verify_anchors(candidates, ref, data)
    roots = list(dict.fromkeys(binding["discovery_roots"]))
    snapshots = snapshot.get("roots") if "roots" in snapshot else [{"root": ".agents/skills", "snapshot": snapshot}]
    if [row["root"] for row in snapshots] != roots:
        raise StateConflict("skill_projection_frozen_roots_changed")
    # A discovery root inside another frozen root needs its own alias topology.
    # Do not accidentally cover a source entry with a different frozen tree.
    if any(a != b and Path(a).is_relative_to(Path(b)) for a in roots for b in roots):
        raise StateConflict("skill_projection_nested_discovery_roots_unqualified")
    source = Path(ref.source)
    parents = {parent.as_posix() for root in roots for parent in Path(root).parents if parent != Path(".")}
    if not parents.issubset(anchors):
        raise StateConflict("skill_projection_discovery_anchor_missing")
    mounts = [{"source": str(source / parent), "target": str(source / parent),
               "permission": "write" if role == "author" else "read", "purpose": "skill_anchor"}
              for parent in sorted(parents, key=lambda path: (len(Path(path).parts), path))]
    for row in snapshots:
        frozen = require_snapshot(candidates, ref.run, data["skill_policy_ref"], row["snapshot"], root_relative=row["root"])
        mounts.append({"source": frozen["path"], "target": str(source / row["root"]),
                       "permission": "read", "purpose": "skill_snapshot"})
    mounts.extend({"source": str(source / row["path"]), "target": row["alias"],
                   "permission": row["permission"], "purpose": "skill_source"} for row in entries)
    policy = SkillPolicyService(candidates.store).require_policy(ref.run, data["skill_policy_ref"])
    external_value = None
    if policy.external_roots:
        from .skill_external_projection import require
        if external is None:
            raise StateConflict("External skill roots require their complete registered projection")
        extra_mounts, external_value = require(candidates, ref.run, data["skill_policy_ref"], policy, external)
        if any(Path(row["target"]).is_relative_to(source) or source.is_relative_to(Path(row["target"])) for row in extra_mounts):
            raise StateConflict("External skill root cannot obscure or contain candidate source")
        mounts.extend(extra_mounts)
    elif external:
        raise StateConflict("Unexpected external skill projection")
    value = {"version": 1, "run": ref.run, "role": role, "candidate": ref.model_dump(),
            "binding": data["skill_binding"], "policy": data["skill_policy_ref"], "access": access.model_dump(),
            "snapshot": snapshot, "mounts": mounts, "entries": entries,
            "qualification": "local_origin_projection_only"}
    if invocation is not None:
        value.update(invocation=invocation, repo_domain=repo_domain)
    if external_value is not None:
        value["external"] = external_value
    return value


def prepare_projection(candidates, access):
    """Prepare exact local-origin kernel inputs; no native capability is issued."""
    if access.candidate is None:
        raise StateConflict("skill_projection_requires_candidate")
    ref = access.candidate
    data = candidates.record(ref)
    policy = SkillPolicyService(candidates.store).require_policy(ref.run, data["skill_policy_ref"])
    from .skill_candidates import require_binding
    binding = require_binding(candidates, ref, data)
    if binding is None:
        raise StateConflict("skill_projection_requires_run_policy")
    roots = list(dict.fromkeys(binding["discovery_roots"]))
    snapshot = (materialize_snapshot(candidates, ref.run, data["skill_policy_ref"])
                if roots == [".agents/skills"] else {"roots": [
                    {"root": root, "snapshot": materialize_snapshot(candidates, ref.run, data["skill_policy_ref"], root_relative=root)}
                    for root in roots]})
    invocation = _repo_invocation(candidates, access, data["skill_policy_ref"])
    repo_domain = None
    if invocation is not None:
        from .skill_repo_domain import bind
        repo_domain = bind(candidates, access, **invocation)
    external = None
    if policy.external_roots:
        from .skill_external_projection import prepare
        external = prepare(candidates, ref.run, data["skill_policy_ref"], policy)
    value = _projection(candidates, access, snapshot, repo_domain, external)
    key = "skills/projection/" + digest([value["access"], snapshot])
    receipt = candidates.artifacts.put(value, "skill_projection")
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (candidates.store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data
                or candidates.store.checkpoint_get_db(db, ref.run, "skills/policy") != data["skill_policy_ref"]):
            raise StateConflict("skill_projection_inputs_changed_before_publication")
        old = candidates.store.checkpoint_get_db(db, ref.run, key)
        if old not in (None, receipt):
            raise StateConflict("skill_projection_conflict")
        candidates.store._put(db, ref.run, key, receipt)
    return receipt


def require_projection(candidates, policy, source, *, cwd=None):
    from .candidate_workspace import WorkspaceAccess
    from .provider_permissions import invocation_role
    value = candidates.artifacts.json(policy.skill_projection)
    access = WorkspaceAccess.model_validate(value["access"])
    key = "skills/projection/" + digest([value["access"], value["snapshot"]])
    if (policy.version != 2 or candidates.store.get(policy.run, key) != policy.skill_projection
            or policy.access_hash != digest(access.model_dump()) or policy.purpose != access.purpose or access.candidate is None
            or access.candidate.source != str(source) or access.candidate.run != policy.run):
        raise StateConflict("skill_projection_invocation_binding_changed")
    role = invocation_role(policy.stage, access, candidates, run=policy.run, operation=policy.operation, attempt=policy.attempt)
    invocation = value.get("invocation")
    if invocation is not None:
        if (policy.kind != "codex" or policy.native_identity != invocation["native_identity"]
                or str(cwd or source) != invocation["cwd"]):
            raise StateConflict("skill_projection_native_or_cwd_changed")
    elif Path(cwd or source) != Path(source):
        raise StateConflict("skill_projection_unbound_invocation_cwd")
    if role != policy.role or value != _projection(candidates, access, value["snapshot"], value.get("repo_domain"),
                                                   value.get("external", {}).get("snapshots")):
        raise StateConflict("skill_projection_role_or_source_changed")
    return value["mounts"]
