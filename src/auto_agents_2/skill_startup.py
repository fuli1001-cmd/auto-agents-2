"""Normal original-project skill capture and recoverable baseline publication."""
import json
import stat

from .candidate_workspace import directory_identity
from .faults import StateConflict
from .skill_origin import (
    index_identity,
    managed_observation,
    observe_git,
    prepare_clean_admission,
    ref_oid,
    require_clean_admission,
)
from .skill_policy import SkillPolicyService
from .util import digest
from .workspace import git_environment, source_manifest, source_manifest_hash

KEY = "skills/startup"
PROJECT = "skills/original-project"


def bind_project(store, run, project, *, db=None):
    if project != project.resolve() or project != store.root.parent:
        raise StateConflict("skill_origin_unbound")
    value = {"version": 1, "run": run, "project": str(project),
             "root_identity": [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)]}
    if db is None:
        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return bind_project(store, run, project, db=connection)
    old = store.checkpoint_get_db(db, run, PROJECT)
    if old not in (None, value):
        raise StateConflict("skill_startup_project_changed")
    store._put(db, run, PROJECT, value)
    return value


def _save(store, run, before, after):
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (store.checkpoint_get_db(db, run, KEY) != before
                or store.checkpoint_get_db(db, run, PROJECT) != after["project"]
                or store.checkpoint_get_db(db, run, "capture") != after["capture"]):
            raise StateConflict("skill_startup_inputs_changed")
        store._put(db, run, KEY, after)
    return after


def initialize(engine, run, target):
    store, project = engine.store, engine.project
    ticket = store.get(run, PROJECT)
    if (not ticket or ticket.get("project") != str(project) or ticket.get("run") != run
            or ticket.get("root_identity") != [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)]):
        raise StateConflict("skill_origin_unbound: original startup project receipt required")
    pending = store.get(run, KEY)
    service = SkillPolicyService(store)
    if pending is None:
        observe_git(project, "check-ref-format", "--branch", target)
        branch = observe_git(project, "symbolic-ref", "-q", "HEAD")
        if branch != "refs/heads/" + target:
            # This is the existing no-exception path. Dirty inputs, including
            # untracked skill members, cannot acquire switch permission here.
            engine.workspaces.clean_target(target, switch=True)
        base = ref_oid(project, "refs/heads/" + target)
        pending = _save(store, run, None, {"version": 1, "phase": "reserved", "project": ticket,
            "target": target, "selected_head": base, "baseline": base, "capture": store.get(run, "capture"),
            "sensitive_paths": engine.config.load().sensitive_paths,
            "provider_bindings": {name: {"kind": row.kind, "status": "unqualified", "adapter": "local-origin-observation-v1"}
                                  for name, row in engine.config.load().providers.items()},
            "authority": {"capture": digest(store.get(run, "capture")), "scope": "frozen_run_skill_inputs"}})
    if (pending.get("version") != 1 or pending["project"] != ticket or pending["target"] != target
            or pending["capture"] != store.get(run, "capture")
            or pending["sensitive_paths"] != engine.config.load().sensitive_paths):
        raise StateConflict("skill_startup_request_changed")
    if pending["phase"] == "completed":
        if store.get(run, "baseline") != pending["baseline"]:
            raise StateConflict("skill_startup_completion_binding_changed")
        return pending["baseline"]
    if pending["baseline"] is None:
        if ref_oid(project, "HEAD") is not None or ref_oid(project, "refs/heads/" + target) is not None:
            raise StateConflict("skill_unborn_baseline_changed")
        tree = observe_git(project, "hash-object", "-w", "-t", "tree", "--stdin", input="")
        seed = {"tree": tree, "date": "2000-01-01T00:00:00+00:00", "message": f"aa2 empty baseline {run}\n"}
        if pending.get("seed") not in (None, seed):
            raise StateConflict("skill_empty_baseline_seed_changed")
        if "seed" not in pending:
            pending = _save(store, run, pending, {**pending, "seed": seed})
        from .workspace import git
        base = git(project, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "commit-tree", tree,
            input=seed["message"], env={**git_environment(), "GIT_AUTHOR_DATE": seed["date"], "GIT_COMMITTER_DATE": seed["date"]})
        pending = _save(store, run, pending, {**pending, "baseline": base})
    base = pending["baseline"]
    if "origin" not in pending:
        origin = service.bind_observed_origin(run, project, base, target=target, sensitive_paths=pending["sensitive_paths"])
        pending = _save(store, run, pending, {**pending, "origin": origin, "phase": "capturing"})
    origin = service.artifacts.json(pending["origin"])
    active = store.get(run, "skills/admission-active")
    if active and store.get(run, active, {}).get("phase") == "capturing":
        raise StateConflict("skill_admission_outcome_unknown: no startup recapture")
    policy = service.freeze_once(run, base, pending["provider_bindings"], pending["authority"],
        origin_worktree_ref=pending["origin"], sensitive_paths=pending["sensitive_paths"],
        package_paths=origin["entry"]["discovery"]["package_paths"], guards={"capture": pending["capture"]})
    if pending.get("policy") not in (None, policy):
        raise StateConflict("skill_startup_frozen_policy_changed")
    if "policy" not in pending:
        pending = _save(store, run, pending, {**pending, "policy": policy, "phase": "frozen"})
    receipt = prepare_clean_admission(store, run, project, target, policy)
    if "ref_intent" not in pending:
        private_ref = "refs/aa2/" + run + "/baseline"
        previous = ref_oid(project, private_ref)
        if previous not in (None, base):
            raise StateConflict("skill_baseline_ref_has_third_postimage")
        pending = _save(store, run, pending, {**pending, "phase": "baseline_prepared", "clean_admission": receipt,
            "ref_intent": {"ref": private_ref, "before": previous, "after": base}})
    if pending["clean_admission"] != receipt:
        raise StateConflict("skill_startup_clean_admission_changed")
    if engine.workspaces.committed_baseline(run, target, skill_admission=(run, receipt)) != base:
        raise StateConflict("skill_startup_private_baseline_changed")
    inputs = source_manifest(project, git_observer=observe_git)
    source_hash = source_manifest_hash(inputs)
    require_clean_admission(store, run, project, target, receipt)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (store.checkpoint_get_db(db, run, KEY) != pending
                or store.checkpoint_get_db(db, run, PROJECT) != ticket
                or store.checkpoint_get_db(db, run, "capture") != pending["capture"]
                or store.checkpoint_get_db(db, run, "skills/policy") != policy
                or store.checkpoint_get_db(db, run, "skills/original-entry") != origin["entry"]
                or managed_observation(store, run, db=db) != origin["entry"]["managed"]
                or ref_oid(project, pending["ref_intent"]["ref"]) != base
                or [*directory_identity(project), stat.S_IMODE(project.stat().st_mode)] != ticket["root_identity"]
                or index_identity(project) != origin["entry"]["index"]
                or observe_git(project, "symbolic-ref", "-q", "HEAD") != origin["entry"]["branch"]
                or ref_oid(project, "HEAD") != pending["selected_head"]
                or ref_oid(project, "refs/heads/" + target) != pending["selected_head"]):
            raise StateConflict("skill_baseline_publication_inputs_changed")
        for key, value in {"baseline": base, "target_base": pending["selected_head"] or "",
            "baseline/source_snapshot": {"version": 1, "commit": base, "entries": inputs, "source_hash": source_hash},
            KEY: {**pending, "phase": "completed", "source_hash": source_hash}}.items():
            store._put(db, run, key, value)
        body = json.loads(db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()[0])
        body["project_source_hash"] = source_hash
        db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(body), run))
        store._event(db, run, "skills.baseline_initialized", {"policy": policy, "baseline": base})
    return base
