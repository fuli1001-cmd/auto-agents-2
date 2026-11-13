"""Consume explicit skill-development authority, never model-supplied permission."""
import os
import stat
from pathlib import Path

from .candidate_workspace import canonical, directory_identity
from .faults import StateConflict
from .interaction import choice_spec
from .readview import sensitive
from .safe_files import directory_fd, regular_file
from .util import digest
from .workspace import path_allowed


def request_contract(spec, policy_ref, targets):
    """Controller request descriptor; constructing it neither asks nor approves."""
    if spec.stage != "implement" or not spec.task or not spec.origin or not targets:
        raise StateConflict("skill_development_scope_missing")
    normalized = []
    for row in targets:
        if set(row) != {"path", "kind"} or row["kind"] not in {"directory", "file_in_place"}:
            raise StateConflict("skill_development_entry_kind_unknown")
        path = canonical(row["path"])
        if (any(char in path for char in "*?[]") or not path.startswith(".agents/skills/")
                or sensitive(Path(path), spec.sensitive_paths) or not path_allowed(path, spec.allowed_paths)):
            raise StateConflict("skill_development_requires_exact_in_scope_target")
        if any(path == old["path"] or path.startswith(old["path"] + "/") or old["path"].startswith(path + "/") for old in normalized):
            raise StateConflict("skill_development_overlapping_targets")
        normalized.append({"path": path, "kind": row["kind"]})
    return {"version": 1, "run": spec.run, "task": spec.task, "origin": spec.origin,
        "stage": spec.stage, "purpose": spec.purpose, "operation": spec.operation, "generation": spec.generation,
        "policy": policy_ref, "spec_hash": digest(spec.model_dump()), "targets": normalized}


def prompt(contract):
    return ("允许修改以下指定技能源码（任务 " + contract["task"] + "）？\n"
        + "\n".join(row["path"] + ("（目录内文件）" if row["kind"] == "directory" else "（仅原文件原位改写）")
                    for row in contract["targets"])
        + "\n仅当前隔离候选；不修改共享技能，不在本轮启用新版，不改变原生权限。")


def request_explicit_authority(candidates, spec, policy_ref, targets):
    contract = request_contract(spec, policy_ref, targets)
    return candidates.store.request(spec.run, "skill-development/" + digest(contract), prompt(contract), digest(contract),
                                    choice_spec(["允许上述精确修改", "不允许"], ["approve", "deny"], yes_no=True))


def retain_answered_authority(candidates, spec, policy_ref, targets, question_id):
    """One supported producer: an existing explicit, version-bound user answer.

    This primitive does not turn ordinary scope or a model decision into a grant.
    Original-request/accepted-contract derivation belongs to the entry adapter.
    """
    contract = request_contract(spec, policy_ref, targets)
    request_hash = digest(contract)
    question = candidates.store.question(question_id)
    if (not question or question["run_id"] != spec.run or question["superseded"]
            or question["key"] != "skill-development/" + request_hash
            or question["artifact_hash"] != request_hash or question["answer"] != "y"
            or question["prompt"] != prompt(contract)):
        raise StateConflict("skill_development_explicit_authority_missing")
    value = {"version": 1, "contract": contract, "source": {"kind": "explicit_user_answer",
             "question": question_id, "request_hash": request_hash, "answer": question["answer"]}}
    ref = candidates.artifacts.put(value, "skill_development_authority")
    key = "skills/development/" + request_hash
    with candidates.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT run_id,key,artifact_hash,answer,superseded FROM questions WHERE id=?", (question_id,)).fetchone()
        if (current is None or tuple(current) != (spec.run, question["key"], request_hash, "y", 0)
                or candidates.store.checkpoint_get_db(db, spec.run, "skills/policy") != policy_ref):
            raise StateConflict("skill_development_authority_changed_before_binding")
        old = candidates.store.checkpoint_get_db(db, spec.run, key)
        if old not in (None, ref):
            raise StateConflict("skill_development_authority_conflict")
        candidates.store._put(db, spec.run, key, ref)
    return ref


def require_authority(candidates, spec, policy_ref, ref):
    value = candidates.artifacts.json(ref)
    contract = value["contract"]
    if contract != request_contract(spec, policy_ref, contract["targets"]):
        raise StateConflict("skill_development_authority_wrong_candidate_request")
    if candidates.store.get(spec.run, "skills/development/" + digest(contract)) != ref:
        raise StateConflict("skill_development_authority_unowned")
    question = candidates.store.question(value["source"]["question"])
    if (value["source"]["kind"] != "explicit_user_answer" or not question or question["superseded"]
            or question["run_id"] != spec.run or question["artifact_hash"] != digest(contract)
            or question["key"] != "skill-development/" + digest(contract) or question["answer"] != "y"
            or question["prompt"] != prompt(contract)):
        raise StateConflict("skill_development_authority_no_longer_current")
    return contract


def source_entries(candidates, spec, candidate, policy_ref, authority):
    contract = require_authority(candidates, spec, policy_ref, authority)
    entries = []
    for target in contract["targets"]:
        path = Path(candidate.source) / target["path"]
        if not path.exists():
            raise StateConflict("skill_source_entry_missing: no file placeholder or wider parent")
        with directory_fd(path.parent) as parent:
            parent_info = os.fstat(parent)
            before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            identity = [before.st_dev, before.st_ino, stat.S_IFMT(before.st_mode), stat.S_IMODE(before.st_mode)]
            row = {**target, "parent_identity": [parent_info.st_dev, parent_info.st_ino], "identity": identity,
                "alias": "/aa2-skill-data/" + digest([candidate.id, target])[:24]}
            if target["kind"] == "directory":
                if not stat.S_ISDIR(before.st_mode):
                    raise StateConflict("skill_development_directory_missing_or_changed")
            else:
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) not in {0o644, 0o755}:
                    raise StateConflict("skill_file_in_place_requires_existing_regular_file")
                with regular_file(parent, path.name) as stream:
                    row["preimage"] = candidates.artifacts.put_stream(stream, "skill_file_preimage")
                    after = os.fstat(stream.fileno())
                    if (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size) != (
                            before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size):
                        raise StateConflict("skill_file_in_place_preimage_changed")
            if directory_identity(path.parent) != row["parent_identity"]:
                raise StateConflict("skill_source_parent_changed")
            entries.append(row)
    return {"source_entries": entries}


def verify_entries(candidate, binding):
    for row in binding.get("source_entries", []):
        path = Path(candidate.source) / canonical(row["path"])
        with directory_fd(path.parent) as parent:
            parent_info = os.fstat(parent)
            here = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if ([parent_info.st_dev, parent_info.st_ino] != row["parent_identity"]
                    or [here.st_dev, here.st_ino, stat.S_IFMT(here.st_mode), stat.S_IMODE(here.st_mode)] != row["identity"]
                    or row["kind"] == "file_in_place" and here.st_nlink != 1):
                raise StateConflict("skill_source_entry_object_changed")


def invocation_entries(candidates, access):
    """Produce exact role/lease-bound entries, not a native capability receipt."""
    from .candidate_workspace import CandidateSpec
    from .skill_candidates import require_binding
    ref = access.candidate
    if ref is None or access.input_seal != ref.seal:
        raise StateConflict("skill_source_entry_seal_mismatch")
    data = candidates.record(ref)
    binding = require_binding(candidates, ref, data)
    if not binding:
        raise StateConflict("skill_source_entry_binding_missing")
    candidates.verify_seal(ref, ref.seal)
    permission = "read"
    if access.mode == "candidate_write":
        writer = data.get("writer", {})
        if (data["status"] != "WRITING" or writer.get("lease") != access.lease
                or data["input_seal"] != access.input_seal or access.purpose != data["spec"]["purpose"]
                or not binding.get("edit_authority")):
            raise StateConflict("skill_source_entry_writer_lease_mismatch")
        require_authority(candidates, CandidateSpec.model_validate(data["spec"]), data["skill_policy_ref"], binding["edit_authority"])
        permission = "write"
    elif access.lease:
        raise StateConflict("skill_readonly_entry_cannot_inherit_writer_lease")
    return [{**row, "permission": permission, "candidate": ref.id, "input_seal": access.input_seal,
             "lease": access.lease if permission == "write" else "", "binding": data["skill_binding"]}
            for row in binding.get("source_entries", [])]
