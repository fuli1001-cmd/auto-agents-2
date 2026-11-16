"""Preserve scoped task acceptance across proven reviewed local plan patches.

This is not a verification-cache hit or an execution permit. Original reviews,
check source/environment identities and cumulative budgets remain immutable.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import PurePosixPath

from .errors import AA2Error
from .faults import StateConflict
from .models import parse_plan
from .plan_revision import apply_patch, parse_plan_patch
from .planning import task_dependencies
from .review_authority import source_identity, validate_review
from .util import digest
from .workspace import git, git_environment, path_allowed, source_manifest, source_manifest_hash, tree_hash

REASSESSMENT = {"authority_reassessment": "Retain accepted implementation; obtain a current grounded verdict."}


_MISSING = object()


def retained_commands(task, work, plan):
    """A proof reader cannot publish ordinary task-preparation recovery state."""
    from .builds import verification_commands
    from .errors import VerificationPreparationError
    try:
        return verification_commands(task.checks, work, plan.runtime_prepare)
    except VerificationPreparationError as exc:
        raise StateConflict("Retained native task command preparation changed; require scoped recheck") from exc


class _StateReadFailure(Exception):
    """Keep storage failures outside the proof validator's business fallbacks."""

    def __init__(self, error):
        self.error, self.traceback = error, error.__traceback__


def _read(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception as error:
        raise _StateReadFailure(error) from error


class _CheckpointView:
    """One transaction's exact-key decoded values, never a full-run snapshot."""

    def __init__(self, store, db, rid):
        self.store, self.db, self.rid = store, db, rid
        self.reader = _read(store.checkpoint_reader, db)
        self.write_epoch = db.write_epoch
        self.values = {}
        self.journal_keys = None

    def _check(self):
        _read(self.reader.check)
        if self.write_epoch != self.db.write_epoch:
            self.values.clear()
            self.journal_keys = None
            self.write_epoch = self.db.write_epoch

    def get(self, key, default=None):
        self._check()
        if key not in self.values:
            if key == "authority/submitted-answers":
                value = _read(self.store._submitted_answers, self.db, self.rid)
            else:
                value = _read(self.store.checkpoint_get_db, self.db, self.rid, key,
                              _MISSING, reader=self.reader)
            self.values[key] = value
        value = self.values[key]
        return default if value is _MISSING else value

    def __getitem__(self, key):
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value

    def journal_items(self):
        self._check()
        if self.journal_keys is None:
            self.journal_keys = _read(lambda: list(self.store.checkpoint_keys_db(
                self.db, self.rid, prefix="plan_revision/journal/", order="rowid", reader=self.reader)))
        return [(key, self[key]) for key in self.journal_keys]


def retained_record(saved):
    """Recognize only the old controller's untouched invalidation envelope."""
    if not isinstance(saved, dict):
        return None
    original = saved.get("previous_evidence", {})
    if not isinstance(original, dict):
        return None
    if (saved == {"phase": "reverify", "resume_base": original.get("commit"),
                  "previous_evidence": original, "feedback": REASSESSMENT}
            and original.get("commit")):
        return original
    return None


def _receipt(rows, raw, scope):
    record = rows.get("authority/reviews/" + digest(raw), {})
    if (not raw.get("approved") or record.get("review") != raw
            or record.get("review_hash") != digest(raw) or record.get("basis", {}).get("scope") != scope):
        raise ValueError("Missing exact independent review")
    validate_review(raw, record["basis"])
    return record


def _chain(rows, identity, task, saved, basis, *, journal_items=None):
    if journal_items is None:
        def journal_items():
            return ((key, value) for key, value in rows.items() if key.startswith("plan_revision/journal/"))
    current = rows["plan"]
    tasks = {t.id: t for t in parse_plan(current).tasks}
    if task.model_dump() != tasks[task.id].model_dump():
        return None
    closure = task_dependencies(task, tasks) | {task.id}
    before = basis["source_identity"]
    if (set(before) != set(identity) or any(before[k] != identity[k]
            for k in identity if k not in {"plan", "plan_revision/current"})):
        return None
    revision = rows["plan_revision/current"]["revision"]
    links = []
    while identity != before and revision > 1:
        matches = [(key, j) for key, j in journal_items() if j.get("phase") == "activated"
                   and j.get("base_revision") == revision - 1 and j.get("plan") == current]
        if len(matches) != 1:
            return None
        key, journal = matches[0]
        # Recording, timing and source-reaudit amendments retain their own paths.
        if (journal.get("recording") or journal.get("authority_reassessment")
                or journal["patch"].get("timing_corrections")):
            return None
        history = rows.get(f"plan_revision/history/{revision - 1}", {})
        previous = journal["previous_plan"]
        historical = history.get("tasks", {})
        if (history.get("plan") != previous or task.id not in historical.get("develop/done", [])
                or historical.get("develop/task/" + task.id) != saved
                or historical.get("task_state/" + task.id, {}).get("implementation") != "accepted"
                or historical.get("task_state/" + task.id, {}).get("evidence") != "valid"):
            return None
        protocol = journal.get("output_protocol")
        if protocol not in {None, "workspace-files-v1"}:
            return None
        document_fields = {"document", "tasks"}
        if protocol == "workspace-files-v1":
            from .candidate_workspace import CandidateRef, DocumentRef
            ref = CandidateRef.model_validate(journal["candidate"])
            documents = [DocumentRef.model_validate(row) for row in current["document_refs"]]
            if (current.get("output_protocol") != protocol or journal["patch"].get("output_protocol") != protocol
                    or len(documents) != 1 or documents[0].path != "docs/aa2/plan.md"
                    or documents[0].seal != ref.seal or not journal.get("handoff_completed")):
                return None
            # The document is intentionally revised. Its complete references are
            # still checked by patch reconstruction and the independent receipt
            # below; they are not global task/check obligations.
            document_fields |= {"document_refs", "output_protocol"}
        elif any("output_protocol" in value for value in (previous, current, journal["patch"])):
            return None
        if ({k: v for k, v in previous.items() if k not in document_fields}
                != {k: v for k, v in current.items() if k not in document_fields}):
            return None
        if journal["patch"].get("contract_corrections"):
            # Revalidate the explicit correction in its original plan context.
            # This proves a historical transition; it never reuses its permit.
            # Legacy journals without both frozen role inputs remain conservative.
            if journal.get("version") != 3:
                return None
            from .contract_corrections import validate_contract_journal
            def historical_get(key, default=None):
                if key == "plan":
                    return previous
                if key == "plan_revision/current":
                    return {"version": 1, "revision": revision - 1}
                return rows.get(key, default)
            validate_contract_journal(journal, historical_get)
        old = parse_plan(previous)
        patch = parse_plan_patch(journal["patch"])
        candidate, affected, reopen = apply_patch(old, patch, revision - 1, set(patch.failure_ids),
                                                  {t.id: t.origin_id for t in old.tasks})
        from .check_production import journal_affected
        affected |= journal_affected(old, candidate, journal)
        if (candidate.model_dump() != current or affected != set(journal["affected"])
                or reopen != set(journal["reopen"]) or closure & affected
                or any(tasks[tid].model_dump() not in previous["tasks"] for tid in closure)):
            return None
        prior = {**identity, "plan": digest(previous),
                 "plan_revision/current": digest({"version": 1, "revision": revision - 1})}
        review = _receipt(rows, journal["review"], "plan_patch")
        proof = review["basis"]
        if (proof["source_identity"] != prior
                or proof != journal.get("evidence_admission", {}).get("authority")
                or proof["source_hash"] != (journal.get("candidate_source_hash")
                    if protocol == "workspace-files-v1" else journal.get("source_hash"))
                or proof["candidate_hash"] != digest({k: journal[k] for k in ("plan", "patch", "previous_plan")})):
            return None
        links.append({"journal": key, "journal_hash": digest(journal), "review_hash": review["review_hash"]})
        current, identity, revision = previous, prior, revision - 1
    if identity != before or not links:
        return None
    return links, closure, tasks


def _committed_manifest(workspaces, commit):
    entries = workspaces.entries(commit)
    if any(v["mode"] not in {"100644", "100755"} for v in entries.values()):
        return None  # Symlink/submodule observations need the existing full reassessment.
    oids = sorted({v["oid"] for v in entries.values()})
    result = subprocess.run(["git", "-C", str(workspaces.project), "cat-file", "--batch"],
        input=("\n".join(oids) + "\n").encode(), capture_output=True, env=git_environment(), timeout=120)
    if result.returncode:
        return None
    hashes, offset = {}, 0
    for oid in oids:
        end = result.stdout.index(b"\n", offset)
        actual, kind, size = result.stdout[offset:end].decode().split()
        size = int(size)
        body = result.stdout[end + 1:end + 1 + size]
        if actual != oid or kind != "blob" or len(body) != size or result.stdout[end + 1 + size:end + 2 + size] != b"\n":
            return None
        hashes[oid] = hashlib.sha256(body).hexdigest()
        offset = end + 2 + size
    return {p: ["file", v["mode"] == "100755", hashes[v["oid"]]] for p, v in entries.items()}


def _source(engine, work, task, saved, closure, tasks):
    commit = git(work, "rev-parse", "HEAD")
    if not engine.workspaces.is_ancestor(saved["commit"], commit):
        return None
    original = _committed_manifest(engine.workspaces, saved["commit"])
    actual = source_manifest(work)
    if (original is None or source_manifest_hash(original) != saved["source_hash"]
            or actual != _committed_manifest(engine.workspaces, commit)):
        return None
    scopes = []
    for tid in closure:
        current = tasks[tid]
        scopes += current.allowed_paths
        for command in current.checks:
            if not command.inputs or any(p == "." for p in command.inputs):
                return None  # Unknown input boundaries cannot justify selective reuse.
            scopes += command.inputs
    # Execution resolves ./ and repeated separators; raw scope matching does not.
    # Unknown aliases must reverify, never silently omit a declared input.
    if any(not p.rstrip("/") or "\\" in p or PurePosixPath(p).is_absolute()
           or PurePosixPath(p).as_posix() in {".", ""}
           or PurePosixPath(p).as_posix() != p.rstrip("/") or ".." in PurePosixPath(p).parts
           for p in scopes):
        return None
    paths = sorted(p for p in original.keys() | actual.keys() if path_allowed(p, scopes))
    if any(original.get(p) != actual.get(p) for p in paths):
        return None
    return {"commit": commit, "source_hash": source_manifest_hash(actual), "scopes": sorted(set(scopes)),
            "scoped_source_hash": digest({p: actual[p] for p in paths})}


def retain(engine, rid, task, saved, work):
    """Prove and publish acceptance continuity under one state transaction."""
    try:
        return _retain(engine, rid, task, saved, work)
    except _StateReadFailure as failure:
        error, traceback = failure.error, failure.traceback
    # Restore outside the handler and after Store.connect has rolled back.
    raise error.with_traceback(traceback)


def _retain(engine, rid, task, saved, work):
    if work is None:
        return None
    original = retained_record(saved) or saved
    if not original.get("commit") or not original.get("source_hash"):
        return None
    store, key = engine.store, "develop/task/" + task.id
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = _CheckpointView(store, db, rid)
        if rows.get(key) != saved:
            raise StateConflict("Task acceptance changed during continuity assessment")
        state = rows.get("task_state/" + task.id, {})
        restoring = original != saved
        if (state.get("implementation") != "accepted" or state.get("evidence") != ("stale" if restoring else "valid")
                or not restoring and task.id not in rows.get("develop/done", [])):
            return None
        identity = source_identity(rows.get)
        try:
            record = _receipt(rows, original.get("review", {}), "implementation")
            basis = record["basis"]
            if (record.get("operation") != "develop/task/" + task.id + "/review"
                    or basis["source_hash"] != original["source_hash"]
                    or basis["observations"].get("checks") != digest(original.get("checks"))
                    or basis["observations"].get("implementation") != digest(original.get("implementation"))):
                return None
            chain = _chain(rows, identity, task, original, basis, journal_items=rows.journal_items)
            if chain is None:
                return None
            links, closure, tasks = chain
            source = _source(engine, work, task, original, closure, tasks)
            if source is None:
                return None
        except (AA2Error, KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError):
            return None  # Missing/damaged proof retains the existing reverify gate.
        history = rows["plan_revision/history/" + str(rows["plan_revision/current"]["revision"] - 1)]["tasks"]
        old_state = history["task_state/" + task.id]
        if {**state, "evidence": "valid"} != old_state:
            return None
        if (git(work, "rev-parse", "HEAD") != source["commit"]
                or source_manifest_hash(source_manifest(work)) != source["source_hash"]):
            raise StateConflict("Source changed during task continuity assessment")
        proof = {"version": 1, "task": task.id, "from": basis["source_identity"], "to": identity,
            "review_hash": record["review_hash"], "accepted_record_hash": digest(original),
            "accepted_commit": original["commit"], "accepted_source_hash": original["source_hash"],
            "transitions": links, "current_source": source,
            "meaning": "Retained scoped acceptance, not new execution evidence or permission."}
        proof_key = "authority/task-continuity/" + task.id
        if rows.get(proof_key) != proof or restoring:
            store._put(db, rid, proof_key, proof)
            if restoring:
                store._put(db, rid, key, original)
                store._put(db, rid, "task_state/" + task.id, old_state)
                store._put(db, rid, "develop/done", sorted(set(rows.get("develop/done", [])) | {task.id}))
            store._event(db, rid, "task.authority_retained", {"task": task.id, "proof": proof_key,
                "review_hash": record["review_hash"], "restored": restoring})
        return original


def _retain_native_design(engine, rid, task, saved, work):
    """Retain original native evidence only through this reviewed design/plan chain."""
    if work is None or saved.get("phase") != "accepted" or not saved.get("commit"):
        return None
    from .delivery_design_reentry import DeliveryDesignReentry, current_published_plan_consumer
    store = engine.store
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        published = current_published_plan_consumer(engine, rid, db=db)
        if published is None:
            return None
        owner = published["delivery_design_reentry"]
        service = DeliveryDesignReentry(engine)
        pointer, mapping = service.require_task_transition_db(db, rid, owner)
        mapped = mapping["tasks"].get(task.id, {})
        if mapped.get("disposition") != "retain":
            return None
        proof, evidence = _native_design_continuity(engine, db, rid, task, saved, work, owner, pointer, mapping)
        service.require_current_db(db, rid, owner)
        service.require_task_transition_db(db, rid, owner)
        if (store.checkpoint_get_db(db, rid, "develop/task/" + task.id) != saved
                or _native_design_continuity(engine, db, rid, task, saved, work, owner, pointer, mapping) != (proof, evidence)):
            raise StateConflict("Original native task/source/input proof changed before continuity publication")
        store._put(db, rid, "authority/task-continuity/" + task.id, proof)
    return saved


def _native_design_continuity(engine, db, rid, task, saved, work, owner, pointer, mapping):
    """Reconstruct scopes and input facts from the approved mapping, never a proof slot."""
    from pathlib import Path

    from .candidate_task_handoff import snapshot
    from .candidate_workspace import CandidateRef, SourceSeal
    from .skill_origin import observe_git
    store = engine.store
    evidence = _native_design_evidence(engine, db, rid, task, saved, owner, mapping)
    ref = CandidateRef.model_validate(saved["candidate"])
    seal = SourceSeal.model_validate(evidence["seal"])
    plan = parse_plan(store.checkpoint_get_db(db, rid, "plan"))
    tasks = {row.id: row for row in plan.tasks}
    closure = task_dependencies(task, tasks) | {task.id}
    scopes = []
    for tid in closure:
        entry = mapping["tasks"].get(tid, {})
        current = tasks[tid]
        if entry.get("disposition") != "retain" or entry.get("before") != current.model_dump() or entry.get("after") != current.model_dump():
            raise StateConflict("Retained native task dependency requires its own current proof")
        scopes.extend(current.allowed_paths)
        for command in current.checks:
            if not command.inputs or any(path == "." for path in command.inputs):
                raise StateConflict("Unknown native task input scope requires a scoped recheck")
            scopes.extend(command.inputs)
    if any(not path.rstrip("/") or "\\" in path or PurePosixPath(path).is_absolute()
            or PurePosixPath(path).as_posix() != path.rstrip("/") or ".." in PurePosixPath(path).parts for path in scopes):
        raise StateConflict("Noncanonical native task input scope requires a scoped recheck")
    source = snapshot(engine, work, observe_git(work, "rev-parse", "HEAD"))
    old = _committed_manifest(engine.workspaces, saved["commit"])
    actual = _committed_manifest(engine.workspaces, source["head"])
    if old is None or actual is None or not engine.workspaces.is_ancestor(saved["commit"], source["head"]):
        raise StateConflict("Retained native task lost its accepted integration ancestry")
    from .candidate_workspace import ExecutionBinding, execution_scope
    old_plan = parse_plan(store.checkpoint_get_db(db, rid, owner + "/plan-activation")["journal"]["previous_plan"])
    binding = ExecutionBinding.model_validate(evidence["checks"]["binding"])
    with execution_scope(binding, engine.authoring.candidates):
        original_dependencies = _native_dependency_inputs(engine, Path(ref.source), old_plan,
            [path for path, entry in seal.entries.items() if entry["kind"] == "file"])
    current_dependencies = _native_dependency_inputs(engine, work, plan, list(source["entries"]))
    if original_dependencies != current_dependencies:
        raise StateConflict("Retained native task dependency inputs changed; require scoped recheck")
    selected = {path for path in set(old) | set(actual) if path_allowed(path, scopes)}
    if any(old.get(path) != actual.get(path) for path in selected):
        raise StateConflict("Retained native task source/dependency inputs changed; require scoped recheck")
    for path, entry in seal.entries.items():
        if path_allowed(path, scopes) and source["modes"].get(path) != entry["mode"]:
            raise StateConflict("Retained native task scoped mode/membership changed")
    proof = {"version": 2, "task": task.id, "from": mapping["sources"]["before"], "to": mapping["sources"]["after"],
        "design_transition": pointer, "accepted_record_hash": digest(saved), "accepted_commit": saved["commit"],
        "accepted_source_hash": saved["source_hash"], "review_hash": digest(saved["review"]), "candidate": ref.model_dump(),
        "current_source": source, "scopes": sorted(set(scopes)), "dependency_inputs_hash": digest(original_dependencies),
        "environment_config_hash": digest(evidence["config"]),
        "scoped_source_hash": digest({path: actual.get(path) for path in sorted(selected)}),
        "meaning": "Original scoped acceptance applies through approved design/plan transitions; no new execution or permission."}
    return proof, evidence


def require_native_design_continuity(engine, db, rid, task, saved, work, owner, pointer, mapping):
    """Validate the stored proof by reconstructing its complete current applicability."""
    from .delivery_design_reentry import DeliveryDesignReentry
    try:
        expected, evidence = _native_design_continuity(engine, db, rid, task, saved, work, owner, pointer, mapping)
        actual = engine.store.checkpoint_get_db(db, rid, "authority/task-continuity/" + task.id)
        if (not isinstance(actual, dict) or set(actual) != set(expected)
                or {key: value for key, value in actual.items() if key != "current_source"}
                   != {key: value for key, value in expected.items() if key != "current_source"}):
            raise StateConflict("Native continuity differs from its actual mapping/task/dependency proof")
        scenes = [expected["current_source"]]
        handoff = DeliveryDesignReentry(engine).task_handoff_state(db, rid, owner)
        if handoff is not None:
            scenes.append(handoff[1]["before"])
        if actual["current_source"] not in scenes:
            raise StateConflict("Native continuity source is not an exact authorized integration image")
        return {"original": evidence, "continuity": actual, "current": expected}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Native continuity inputs are missing/corrupt; require scoped recheck") from exc


def _native_design_evidence_value(engine, db, rid, task, saved, owner, mapping):
    from pathlib import Path

    from .candidate_workspace import (
        AcceptanceReceipt,
        CandidateRef,
        ExecutionBinding,
        SourceSeal,
        WorkspaceAccess,
        execution_scope,
    )
    from .delivery_design_reentry import DeliveryDesignReentry
    from .environment import Environment
    from .evidence import assess_observation
    from .models import CheckResult, Command, ImplementationMetadata
    service = DeliveryDesignReentry(engine)
    store, candidates = engine.store, engine.authoring.candidates
    mapped = mapping["tasks"].get(task.id, {})
    ref = CandidateRef.model_validate(saved["candidate"])
    data = candidates.execution_state(ref)
    seal = candidates.verify_seal(ref, ref.seal)
    state = store.checkpoint_get_db(db, rid, "task_state/" + task.id)
    policy = store.checkpoint_get_db(db, rid, "skills/policy")
    config = engine.config.load()
    environment_config = config.environment.model_dump(mode="json")
    admitted_environment = store.run(rid)["data"].get("config", {}).get("environment")
    if (store.checkpoint_get_db(db, rid, "develop/task/" + task.id) != saved
            or digest(saved) != mapped.get("previous_record_hash") or state != mapped.get("previous_state")
            or state.get("implementation") != "accepted" or state.get("evidence") != "valid"
            or task.id not in store.checkpoint_get_db(db, rid, "develop/done")
            or mapped.get("before") != task.model_dump() or mapped.get("after") != task.model_dump()
            or mapped.get("method_contract_unchanged") is not True
            or saved.get("authority_sources") != mapping["sources"]["before"]
            or data["spec"]["contracts"] != saved.get("contracts")
            or data["spec"]["task"] != task.id or data["spec"]["origin"] != (task.origin_id or task.id)
            or data["spec"]["allowed_paths"] != task.allowed_paths
            or data["spec"]["sensitive_paths"] != config.sensitive_paths
            or saved["contracts"].get("task_skill_policy") != (policy["hash"] if policy else None)
            or admitted_environment != environment_config):
        raise StateConflict("Retained native task lost its genuine unchanged implementation/authority mapping")
    service.require_task_commit(task, saved)
    formal = service.require_publication_artifact(data["gates"]["formal_checks"])
    checked = service.require_publication_artifact(formal["evidence"][0])
    reviewed = service.require_publication_artifact(data["gates"]["implementation_review"])
    invocation = service.require_publication_artifact(reviewed["evidence"][0])
    operation = "develop/task/" + task.id + "/candidate-review/" + digest([ref.seal, saved.get("observation_id"), saved.get("recovery_permit")])
    authority = engine.authority.receipt(rid, saved["review"])
    acceptance = service.require_publication_artifact(data["acceptance"])
    metadata = service.require_publication_artifact(acceptance["metadata"])
    implementation = ImplementationMetadata.model_validate(saved["implementation"]).model_dump()
    access = WorkspaceAccess(mode="read_only", purpose="implementation_review", candidate=ref, input_seal=ref.seal)
    if (formal.get("seal") != ref.seal or checked.get("checks") != saved.get("checks")
            or reviewed.get("seal") != ref.seal or invocation.get("result") != saved.get("review")
            or invocation.get("candidate_seal") != ref.seal or invocation.get("workspace_access") != digest(access.model_dump())
            or store.checkpoint_get_db(db, rid, "invocation/" + operation) != invocation
            or authority.get("operation") != operation or authority["basis"]["source_identity"] != mapping["sources"]["before"]
            or authority["basis"].get("source_hash") != saved["source_hash"]
            or authority["basis"].get("observations", {}).get("checks") != digest(saved["checks"])
            or authority["basis"].get("observations", {}).get("implementation") != digest(implementation)
            or metadata != {**implementation, "output_protocol": "workspace-files-v1"}
            or service.require_publication_artifact(invocation["artifact"]) != saved["review"]):
        raise StateConflict("Retained native task lost its exact original independent review/check gates")
    binding = ExecutionBinding.model_validate(checked["binding"])
    completion = store.checkpoint_get_db(db, rid, "candidate-environment/" + ref.id)
    if (binding.candidate != ref or binding.seal != ref.seal or not completion
            or completion.get("status") != "completed" or completion.get("final_seal") != ref.seal):
        raise StateConflict("Retained native task lost its original completed environment binding")
    activation = store.checkpoint_get_db(db, rid, owner + "/plan-activation")
    old_plan = parse_plan(activation["journal"]["previous_plan"])
    raw = completion["environment"]
    expected_completion = {"version": 1, "status": "completed", "final_seal": ref.seal,
        "plan_hash": digest(old_plan.model_dump()), "environment": {name: raw[name] for name in
            ("prefix", "fingerprint", "resolution", "candidate_source")},
        **({"inspection_owner": data["inspection_owner"]} if data.get("inspection_owner") else {})}
    if completion != expected_completion or saved["contracts"]["plan"] != digest(old_plan.model_dump()):
        raise StateConflict("Retained native task completed environment envelope changed")
    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    if not engine.environments.valid(environment.prefix, environment.fingerprint):
        raise StateConflict("Retained native task environment changed; require scoped recheck")
    commands = [Command.model_validate(row) for row in binding.commands]
    checks = [CheckResult.model_validate(row) for row in saved["checks"]]
    activation = store.checkpoint_get_db(db, rid, owner + "/plan-activation")
    old_plan = parse_plan(activation["journal"]["previous_plan"])
    current_plan = parse_plan(store.checkpoint_get_db(db, rid, "plan"))
    if (binding.gate != data.get("execution_gate") or binding.derivations != data.get("derivations")
            or binding.mounts != data.get("runtime_mounts")
            or commands != retained_commands(task, Path(ref.source), old_plan)
            or current_plan.runtime_prepare != old_plan.runtime_prepare
            or current_plan.environment_file != old_plan.environment_file
            or current_plan.requirements_file != old_plan.requirements_file
            or candidates.execution_inputs(ref, binding.mounts) != binding.input_identities
            or binding.environment != environment.execution_binding()):
        raise StateConflict("Retained native task execution/environment inputs changed")
    with execution_scope(binding, candidates):
        operation_id = engine._verification_operation(rid, commands, Path(ref.source), environment, task)
        producer = "candidate-verification/" + digest([binding.model_dump(), operation_id])
        if store.checkpoint_get_db(db, rid, producer) != {"version": 1, "status": "completed", "binding": binding.model_dump(), "checks": saved["checks"]}:
            raise StateConflict("Retained native task lost its exact original verifier producer")
        if tree_hash(Path(ref.source)) != saved["source_hash"] or any(
                not assess_observation(command, result, Path(ref.source), environment, engine.artifacts).valid
                for command, result in zip(commands, checks, strict=True)):
            raise StateConflict("Retained native task original execution evidence changed")
    protection = _native_protection_proof(engine, db, ref, data, seal, saved, mapping)
    receipt = AcceptanceReceipt.model_validate(acceptance)
    if (receipt.contracts != saved["contracts"] or receipt.gates != data["gates"]
            or receipt.spec_hash != digest(data["spec"]) or receipt.candidate != ref.id or receipt.seal != ref.seal):
        raise StateConflict("Retained native task acceptance changed original contracts/source/gates")
    author = SourceSeal.model_validate(service.require_publication_artifact(data["author_seal"]))
    writer, cleanup = data.get("writer", {}), data.get("cleanup", {})
    if (writer.get("status") != "cleaned" or cleanup.get("version") != 1
            or cleanup.get("attempt") != writer.get("attempt") or cleanup.get("lease") != writer.get("lease")
            or cleanup.get("status") != "cleaned" or not cleanup.get("supervisor") or author.cleanup != cleanup
            or store.checkpoint_get_db(db, rid, "candidate-cleanup/" + writer["attempt"]) != cleanup):
        raise StateConflict("Retained native task lost its actual writer cleanup")
    return {"candidate": data, "state": state, "policy": policy, "config": environment_config,
        "environment": completion, "authority": authority, "invocation": invocation,
        "checks": checked, "acceptance": acceptance, "seal": seal.model_dump(), "verifier": producer, "protection": protection}


def _native_protection_proof(engine, db, ref, data, seal, saved, mapping):
    from pathlib import Path

    from .authoring import protection_context
    from .candidate_workspace import WorkspaceAccess
    from .delivery_design_reentry import DeliveryDesignReentry
    from .review_authority import candidate_data
    from .workspace import protected_change_path
    service, store = DeliveryDesignReentry(engine), engine.store
    precheck = service.require_publication_artifact(data["precheck"])
    required = {row["path"] for row in seal.delta if any(
        entry and entry["kind"] != "directory" for entry in (row["before"], row["after"])) and (
        protected_change_path(row["path"]) or Path(row["path"]).name in {".gitignore", ".gitattributes"})}
    if (precheck.get("version") != 1 or precheck.get("candidate") != ref.id or precheck.get("seal") != ref.seal
            or precheck.get("spec") != digest(data["spec"]) or precheck.get("delta") != seal.delta
            or not required <= set(precheck.get("protected_paths", []))):
        raise StateConflict("Retained native task protection precheck changed its original source/classification")
    candidates = engine.authoring.candidates
    candidates._require_generated_scope(ref, data, seal)
    execution = service.require_publication_artifact(data["execution_gate"])
    pointer = data["gates"].get("protection")
    if required or precheck["protected_paths"] or pointer:
        protected = service.require_publication_artifact(pointer)
        context = saved["request"]
        history = store.checkpoint_get_db(db, ref.run, "candidate-protection-history/" + ref.id + "/" + ref.seal["hash"])
        if ref.seal == data.get("author_seal"):
            if (not history or history.get("candidate") != ref.model_dump()
                    or history.get("history", {}).get("source_hash") != saved["source_hash"]):
                raise StateConflict("Retained native task lost its original protection source history")
            context = {**context, "source_history": history["history"]}
        elif history is not None:
            raise StateConflict("Generated protection source cannot borrow an unrelated history producer")
        request = protection_context(ref, context, seal, data["precheck"])
        operation = "candidate-protection/" + ref.id + "/" + ref.seal["hash"]
        invocation = protected.get("invocation", {})
        raw = invocation.get("result", {})
        review = raw.get("review", raw)
        authority = engine.authority.receipt(ref.run, review)
        access = WorkspaceAccess(mode="read_only", purpose="protection_review", candidate=ref, input_seal=ref.seal)
        if (protected.get("version") != 1 or protected.get("candidate") != ref.id or protected.get("seal") != ref.seal
                or protected.get("approved") is not True or protected.get("operation") != operation
                or protected.get("request") != digest(request) or data.get("protection_request") != digest(request)
                or store.checkpoint_get_db(db, ref.run, "invocation/" + operation) != invocation
                or invocation.get("candidate_seal") != ref.seal or not invocation.get("identity")
                or invocation.get("workspace_access") != digest(access.model_dump())
                or service.require_publication_artifact(invocation.get("artifact")) != raw
                or authority.get("operation") != operation or authority.get("reviewed_changes") != request["candidate_changes"]
                or authority["basis"].get("scope") != "test_changes"
                or authority["basis"].get("source_identity") != mapping["sources"]["before"]
                or authority["basis"].get("source_hash") != saved["source_hash"]
                or authority["basis"].get("candidate_hash") != digest(candidate_data("test_changes", request))
                or history is not None and authority["basis"].get("observations", {}).get("source_history") != digest(history["history"])
                or data["execution_gate"] != pointer or execution != protected):
            raise StateConflict("Retained native task lost its original protection invocation/authority/execution proof")
        return {"precheck": precheck, "protection": protected, "authority": authority, "execution": execution, "history": history}
    if execution != {"version": 1, "candidate": ref.id, "seal": ref.seal,
            "kind": "no_protected_delta", "precheck": data["precheck"]}:
        raise StateConflict("Retained native task no-protection execution binding changed")
    return {"precheck": precheck, "execution": execution}


def _native_dependency_inputs(engine, work, plan, source_paths):
    """The installer's read-only resolver, with complete controller enumeration."""
    from dataclasses import asdict

    from .environment import dependency_source_inputs, node_dependency_inputs
    from .node_inputs import lock_inputs
    config = engine.config.load()
    # Controller input identities use the installer's existing limits. They are
    # not model materials; node_dependency_inputs returns .npmrc hashes only.
    conda, document, controller, pip = dependency_source_inputs(work, config.environment,
        plan.environment_file, plan.requirements_file, protected=config.sensitive_paths)
    node = node_dependency_inputs(work, source_paths=source_paths)
    locks = []
    for path in sorted(source_paths):
        if PurePosixPath(path).name == "package-lock.json":
            lock = work / path
            locks.append((path, digest(lock.read_bytes()), lock_inputs(lock.parent, lock)))
    return {"conda": (conda.relative_to(work).as_posix(), digest(conda.read_bytes())) if conda else None,
        "conda_document": document, "controller_dependencies": controller, "pip": asdict(pip), "node": node, "locks": locks}


def _native_design_evidence(engine, db, rid, task, saved, owner, mapping):
    try:
        return _native_design_evidence_value(engine, db, rid, task, saved, owner, mapping)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Original native task proof is missing/corrupt; preserve its scoped recheck boundary") from exc


def retain_native_design(engine, rid, task, saved, work):
    try:
        return _retain_native_design(engine, rid, task, saved, work)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Native task continuity evidence is missing/corrupt; preserve the original task and scoped recheck boundary") from exc
