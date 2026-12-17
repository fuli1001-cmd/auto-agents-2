"""Operator authorization for one clarification successor after a retained 0700 anchor."""
import os
import re
import stat
from pathlib import Path
from typing import Literal

from .candidate_workspace import (
    PROTOCOL,
    CandidateRef,
    CandidateSpec,
    CandidateWorkspace,
    _shape,
    canonical,
    collect,
)
from .config import Config, ConfigStore
from .faults import StateConflict
from .interaction import choice_spec, question_text
from .models import Record
from .ordinary_managed_launch import require_controller_lock
from .readview import sensitive
from .review_authority import source_identity
from .safe_files import directory_fd, regular_file
from .skill_candidates import (
    ANCHOR_MODE_MISMATCH,
    CONTRACT,
    INITIALIZATION_UNKNOWN,
    anchor_paths,
    policy_for,
    require_fresh_candidate_umask,
    reservation_inputs,
    reservation_value,
)
from .skill_origin import managed_observation, observe_git, ref_oid
from .state_connection import check_project_format
from .store import Store
from .util import digest, file_lock
from .workspace import EXCLUDED, CandidateGit, source_manifest_hash

OWNER = "candidate/clarify"
SEQUENCE = "author-sequence/clarify"
PREFIX = "clarify-anchor-recovery/"
KIND = "clarification_anchor_mode_successor"
BLOCKERS = ("clarify", "control/cancel", "delivery/journal", "environment/prerequisite-wait",
    "environment/prerequisite-queue", "recovery/research-acquisition/prerequisite-wait", "recovery/active",
    "recovery/path-exhausted", "replanning/pending", "plan_revision/pending-handoff")
OWNER_FIELDS = {"output_protocol", "input", "request", "spec", "base", "baseline_hash", "integration",
                "authority_sources", "parent", "phase"}


class AnchorSuccessorPermit(Record):
    version: Literal[1] = 1
    kind: Literal["clarification_anchor_mode_successor"] = KIND
    actor: Literal["human"] = "human"
    decision: Literal["authorize"] = "authorize"
    run: str
    question: str
    approval: str
    predecessor: str
    original_owner: str
    scene_sha256: str
    predecessor_sha256: str
    policy_sha256: str
    spec: CandidateSpec
    candidate: str


def _generation_key(spec):
    return PREFIX + "generation/" + digest([spec.operation, spec.generation])


def _permit_key(question):
    return PREFIX + "question/" + question


def _authority(store, db, rid):
    return source_identity(lambda key: store._submitted_answers(db, rid) if key == "authority/submitted-answers"
                           else store.checkpoint_get_db(db, rid, key))


def _config(store):
    location = ConfigStore(store.root.parent)
    # Project policy only. Do not resolve a provider, load native app state or start a controller.
    with directory_fd(location.path.parent) as parent, regular_file(parent, location.path.name) as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            raise StateConflict("Recovery requires an unlinked project policy file")
        config = Config.model_validate_json(stream.read())
    config.require_current_provider_settings()
    return config


def _policy(store, db, rid, spec):
    config = _config(store)

    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    if (config.sensitive_paths != spec.sensitive_paths or any(get(key) for key in BLOCKERS)
            or (get("recovery/output-limit-once") or {}).get("state") not in {None, "accepted"}):
        raise StateConflict("Existing recovery policy or another responsibility blocks clarification anchor recovery")
    return digest([config.config_revision, config.automation.model_dump(), config.active_provider,
                   config.sensitive_paths, get("skills/policy"), get("skills/external-domain-inputs"),
                   get("authority/protocol"), get("replan_feedback"), get("recovery/contract-reentry/active")])


def _question_contract(reason):
    fault = StateConflict(reason)
    requirement = fault.requirement.model_dump()
    identity = digest([fault.reason_code, fault.phase, requirement])
    record = {"route": "human", "reason_code": fault.reason_code, "phase": fault.phase,
              "human_requirement": requirement}
    interaction = choice_spec(["已处理，重新核对", "暂停，稍后续跑"], ["retry", "pause"], yes_no=True)
    return record, identity, question_text(fault.requirement.prompt()), {**interaction, "pause_on": "n"}


def _blocking_question(store, db, rid, question, created):
    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    questions = {row["id"]: store._question(row) for row in db.execute(
        "SELECT * FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,))}
    if question not in questions:
        raise StateConflict("Recovery requires the exact unanswered blocking question")
    current = questions.pop(question)
    mismatch, original, original_prompt, original_interaction = _question_contract(ANCHOR_MODE_MISMATCH)
    replay, repeated, repeated_prompt, repeated_interaction = _question_contract(INITIALIZATION_UNKNOWN)
    earlier = None
    earlier_counter = None
    if get("recovery/current-fault") == mismatch:
        fault, identity, prompt, interaction = mismatch, original, original_prompt, original_interaction
    elif get("recovery/current-fault") == replay:
        fault, identity, prompt, interaction = replay, repeated, repeated_prompt, repeated_interaction
        if current["artifact_hash"] != repeated:
            raise StateConflict("Recovery question is stale for the current initialization replay")
        # The generic replay fence alone does not identify the cause of the interruption.
        original_questions = [store._question(row) for row in db.execute(
            "SELECT * FROM questions WHERE run_id=? AND artifact_hash=? AND (answer='y' OR answer IS NULL) AND superseded=0 "
            "AND created>=? AND created<=?", (rid, original, created, current["created"]))]
        original_questions = [row for row in original_questions if row["prompt"] == original_prompt
                              and row["interaction"] == original_interaction
                              and re.fullmatch(f"prerequisite/{original}/[0-9]+", row["key"])]
        if len(original_questions) != 1 or get("recovery/faults/" + digest(mismatch)) != mismatch:
            raise StateConflict("Initialization replay lacks its original exact anchor mismatch question and fault")
        earlier, = original_questions
        earlier_counter = store.checkpoint_get_db(db, rid, "prerequisite/" + original, 0)
        past_attempt = int(earlier["key"].rsplit("/", 1)[-1])
        # An answer saved while stopped may never have been consumed by its
        # original controller. Preserve that distinction and either exact counter.
        if (type(earlier_counter) is not int
                or earlier_counter not in {past_attempt, past_attempt + int(earlier["answer"] == "y")}):
            raise StateConflict("Original anchor mismatch attempt counter changed")
        if earlier["answer"] is None:
            questions.pop(earlier["id"])
    else:
        raise StateConflict("Current fault is outside the exact anchor mode mismatch recovery")
    attempt = store.checkpoint_get_db(db, rid, "prerequisite/" + identity, 0)
    if (questions or type(attempt) is not int or attempt < 0 or current["key"] != f"prerequisite/{identity}/{attempt}"
            or current["artifact_hash"] != identity or current["prompt"] != prompt
            or current["interaction"] != interaction or current["created"] < created
            or get("recovery/faults/" + digest(fault)) != fault):
        raise StateConflict("Recovery question differs from its current fault, attempt or original allocation")
    return current, fault, attempt, earlier, earlier_counter


def _owner_spec(candidates, db, rid, owner):
    from . import acceptance_clauses, intake_contract, intake_evidence

    store = candidates.store
    spec = CandidateSpec.model_validate(owner["spec"])
    scope = [f"docs/requirements/{rid}.md"]
    operation = spec.operation
    valid_operation = (operation == "clarify" or re.fullmatch(r"clarify/reentry-refresh/[a-f0-9]{64}", operation))
    authority = _authority(store, db, rid)
    policy = store.checkpoint_get_db(db, rid, "skills/policy")
    captured = store.checkpoint_get_db(db, rid, "capture")
    request = owner["request"]
    # An interrupted directory allocation predates any writer. Match only
    # complete contracts issued by the corresponding clarification entry point.
    extra = {}
    if "acceptance_schedule" in spec.contracts:
        extra["acceptance_schedule"] = acceptance_clauses.VERSION
        if operation == "clarify" and spec.contracts.get("intake_evidence") == intake_contract.VERSION:
            extra["intake_evidence"] = intake_contract.VERSION
            from . import intake_matrix, intake_scope
            if intake_matrix.KEY in spec.contracts:
                extra[intake_matrix.KEY] = digest(intake_matrix.baseline(request))
                if intake_scope.FOCUS in spec.contracts:
                    extra[intake_scope.FOCUS] = intake_scope.VERSION
        else:
            extra.update(intake_evidence=intake_evidence.VERSION, intake_crosscheck=intake_evidence.CROSSCHECK)
    if (set(owner) != OWNER_FIELDS or owner["phase"] != "authoring" or owner["output_protocol"] != PROTOCOL
            or not valid_operation or not policy or spec != CandidateSpec(run=rid, operation=operation, stage="clarify",
                purpose="specification" if operation == "clarify" else "clarification_reentry", generation=spec.generation,
                allowed_paths=scope, generated_paths=scope, sensitive_paths=spec.sensitive_paths,
                contracts={"authority": digest(authority), "input": digest(request.get("raw_requirements")),
                           CONTRACT: policy["hash"], **extra})
            or spec.model_dump() != owner["spec"] or owner["authority_sources"] != authority
            or owner["input"] != digest([request, authority])
            or request.get("raw_requirements") != candidates.artifacts.read(captured["artifact"])
            or request.get("submitted_answers") != store._submitted_answers(db, rid)
            or owner["integration"] != str(store.root / "worktrees" / rid / "integration")
            or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", owner["base"])):
        raise StateConflict("Original clarification owner, scope or frozen inputs changed")
    return spec


def _paths(store, rid, cid):
    return store.root / "candidates" / rid / cid, store.root / "candidate-control" / rid / cid


def _require_no_dispatch(store, db, spec, cid):
    rid = spec.run
    operation = f"{spec.operation}/workspace/{spec.generation}"
    prefixes = tuple(f"{kind}/{operation}" for kind in ("infra", "invocation", "provider-result"))
    for prefix in prefixes:
        if any(key == prefix or key.startswith(prefix + "/")
               for key in store.checkpoint_keys_db(db, rid, prefix=prefix)):
            raise StateConflict("Clarification candidate already has an invocation or transport reservation")
    for key in ("authoring/" + digest([spec.operation, spec.generation]), "candidate-environment/" + cid):
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict("Clarification candidate already has authoring or initialization evidence")


def _predecessor(candidates, db, spec, owner):
    store, rid = candidates.store, spec.run
    parent = CandidateRef.model_validate(owner["parent"]) if owner["parent"] is not None else None
    key, legacy, guard, request = reservation_inputs(spec, owner["base"], parent, None, None)
    reservation = store.checkpoint_get_db(db, rid, guard)
    cid = reservation["candidate"]
    record_key = candidates._key(cid)
    value = reservation_value(spec, owner["base"], cid, None)
    slots = [(name, row) for name, row in store.checkpoint_rows_db(db, rid, prefix="skills/candidate-slot/")
             if (row["spec"]["operation"], row["spec"]["generation"]) == (spec.operation, spec.generation)]
    if (reservation != {"request": request, "candidate": cid} or len(slots) != 1
            or slots[0][0] not in {key, legacy} or slots[0][1] != value):
        raise StateConflict("Original exact skill slot and generation guard changed")
    record = store.checkpoint_get_db(db, rid, record_key)
    if (record != {"version": 1, "protocol": PROTOCOL, "status": "RESERVED", "spec": spec.model_dump(),
                   "resources": record["resources"], "holds": record["holds"], "baseline_commit": owner["base"],
                   "parent": owner["parent"]} or len(set(record["resources"])) != 2 or len(set(record["holds"])) != 2):
        raise StateConflict("Original candidate is outside the uninitialized reservation boundary")
    _require_no_dispatch(store, db, spec, cid)
    ownership = []
    for path, kind, resource, hold in zip(_paths(store, rid, cid), ("candidate", "candidate_control"),
                                          record["resources"], record["holds"], strict=True):
        row = dict(db.execute("SELECT * FROM resources WHERE id=?", (resource,)).fetchone())
        protection = dict(db.execute("SELECT * FROM resource_holds WHERE id=?", (hold,)).fetchone())
        if (row["path"] != str(path) or row["kind"] != kind or row["run_id"] != rid
                or row["state"] != "live" or row["refs"] < 1
                or protection != {"id": hold, "path": str(path), "run_id": rid, "purpose": "candidate lifecycle"}):
            raise StateConflict("Original candidate resource ownership or hold changed")
        ownership.append([row, protection])
    anchors = dict(store.checkpoint_rows_db(db, rid, prefix=f"skills/anchor/{cid}/"))
    raw = {name: store.checkpoint_wire_sha256_db(db, rid, name) for name in (slots[0][0], guard, record_key, *anchors)}
    return cid, parent, anchors, max(row["created"] for row, _ in ownership), digest([raw, ownership])


def _processes(root, *, starting=None):
    from .process_records import read_record
    from .sandbox import process_start
    result = {}
    try:
        with directory_fd(root / "processes") as fd:
            for name in sorted(os.listdir(fd)):
                if not name.endswith(".json"):
                    raise StateConflict("Unclassified managed process state is present")
                path = root / "processes" / name
                row = read_record(path, parent_fd=fd)
                if starting == (path, row) and row.get("status") == "starting":
                    continue
                if row.get("status") != "cleaned" or process_start(row["pid"]) == row["start"]:
                    raise StateConflict("Recovery requires confirmed managed process cleanup")
                result[name] = digest(row)
    except FileNotFoundError:
        if os.path.lexists(root / "processes"):
            raise
    return result


def _quiescence(candidates, db, rid):
    store = candidates.store
    observation = managed_observation(store, rid, db=db, observed_processes=_processes(store.root))
    for _, row in store.checkpoint_rows_db(db, rid, prefix="infra/"):
        if isinstance(row, dict) and (row.get("pending") or row.get("status") in {"starting", "invoking", "running"}):
            raise StateConflict("An invocation remains outstanding; preserve its authority and process state")
    denials = []
    for key, ref in store.checkpoint_rows_db(db, rid, prefix="provider-failure/"):
        row = candidates.artifacts.json(ref)
        if row.get("run_id") != rid or key != "provider-failure/" + row["attempt"]:
            raise StateConflict("Provider failure ownership is uncertain")
        if _native_refusal(row):
            raise StateConflict("A recorded native refusal blocks clarification anchor recovery")
        denials.append(ref)
    return digest([observation, denials])


def _native_refusal(row):
    from .provider_failure import denial_diagnostic
    codes = {"DENIED", "PERMISSION_DENIED", "ACCESS_DENIED", "UNAUTHORIZED", "UNAUTHENTICATED", "POLICY_DENIED",
             "POLICY_VIOLATION", "SAFETY", "SAFETY_POLICY", "SANDBOX_DENIED", "USER_DENIED", "NOT_AUTHORIZED"}
    terminals = [*row["terminal_failures"], row["last_terminal"] or {}]
    errors = [*row.get("errors", []), *(item["error"] for item in row.get("tool_errors", [])),
              *(terminal["error"] for terminal in terminals if "error" in terminal)]
    return (denial_diagnostic(row) or any(terminal.get("denied_actions_present")
            or terminal.get("status", {}).get("value") in codes for terminal in terminals)
            or any(error.get("code", {}).get("value") in codes
                   or codes.intersection(error.get("observed_signals", {}).get("public_codes", [])) for error in errors)
            or row.get("stage") in {"clarify", "coverage_review"} and row.get("projection_complete") is not True)


def _directory(path, names=None):
    with directory_fd(path) as fd:
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if (info.st_uid != os.geteuid() or mode not in {0o700, 0o755}
                or names is not None and set(os.listdir(fd)) != names):
            raise StateConflict("Unexpected directory ownership, mode or members in retained preparation")
        return [info.st_dev, info.st_ino, mode]


def _git_source(git, spec, commit):
    files = {}
    for path, row in git.entries(git.tree(commit)).items():
        relative = Path(canonical(path))
        if (sensitive(relative, spec.sensitive_paths) or set(relative.parts) & EXCLUDED
                or row["mode"] not in {"100644", "100755"}):
            raise StateConflict("Recovery cannot verify an unsafe or nonpublic integration baseline")
        raw = git.blob(row["oid"])
        mode = 0o755 if row["mode"] == "100755" else 0o644
        files[path] = {"kind": "file", "mode": mode, "hash": digest(raw), "size": len(raw), "git_mode": row["mode"]}
    return files


def _source_entries(files, directory_mode):
    directories = {parent.as_posix(): {"kind": "directory", "mode": directory_mode} for path in files
                   for parent in Path(path).parents if parent != Path(".")}
    return {**directories, **files}


def _integration(git, spec, owner, files):
    work = Path(owner["integration"])
    root = _directory(work)
    with directory_fd(work) as fd, regular_file(fd, ".git") as stream:
        info = os.fstat(stream.fileno())
        contents = stream.read(4097) if info.st_nlink == 1 else b""
        marker = {"identity": [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size], "hash": digest(contents)}
    if not contents.startswith(b"gitdir: ") or len(contents) != info.st_size or len(contents) > 4096:
        raise StateConflict("Clarification integration has no safe linked worktree marker")
    gitdir = Path(os.fsdecode(contents.removeprefix(b"gitdir: ").removesuffix(b"\n")))
    if (not gitdir.is_absolute() or gitdir.parent != git.git_dir / "worktrees" or gitdir.resolve() != gitdir
            or observe_git(work, "rev-parse", "--show-toplevel") != str(work)
            or observe_git(work, "rev-parse", "HEAD") != owner["base"]
            or ref_oid(git.project, f"refs/aa2/{spec.run}/stage-input/clarify") != owner["base"]
            or observe_git(work, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--name-only", "-z")
            or set(observe_git(work, "ls-files", "-z").split("\0")) - {""} != files.keys()):
        raise StateConflict("Clarification stage-input ref, integration baseline or index changed")
    expected = _source_entries(files, root[2])
    identities = {}
    observed = collect(work, expected_root=root, legacy_git_marker=marker, expected_paths=expected,
                       sensitive_paths=spec.sensitive_paths, identities_out=identities)
    manifest = {path: ["file", row["git_mode"] == "100755", row["hash"]] for path, row in files.items()}
    if (observed.keys() != expected.keys()
            or any(not _matches_checkout(row, expected[path]) for path, row in observed.items())
            or source_manifest_hash(manifest) != owner["baseline_hash"]):
        raise StateConflict("Clarification integration bytes or membership differ from the frozen baseline")
    return digest(identities)


def _matches_checkout(row, expected):
    mode = expected["mode"]
    modes = {0o700, 0o755} if row["kind"] == "directory" else {mode, mode & 0o700}
    return row["mode"] in modes and {**row, "mode": mode} == expected


def _anchor_postimage(candidates, spec, policy, cid, expected, anchors, identities, inherited):
    paths = anchor_paths(candidates, spec, policy)
    if not 1 <= len(anchors) <= len(paths):
        raise StateConflict("Original ordered anchor intents are missing or ambiguous")
    for index, path in enumerate(paths[:len(anchors)]):
        key = f"skills/anchor/{cid}/" + digest(path)
        parent = identities[Path(path).parent.as_posix()]
        child = identities[path]
        parent_id = [*parent[:2], stat.S_IMODE(parent[2])]
        child_id = [*child[:2], stat.S_IMODE(child[2])]
        created = path not in expected
        intent = {"version": 1, "phase": "reserved", "run": spec.run, "candidate": cid,
                  "path": path, "parent_identity": parent_id, "policy": policy, "created": created, "mode": 0o755}
        if not created and path in inherited:
            intent["inherited"] = inherited[path]
        if index == len(anchors) - 1:
            if anchors.get(key) != intent or not created or child_id[2] != 0o700:
                raise StateConflict("Recovery requires the exact created 0700 anchor with a reserved 0755 intent and no receipt")
        else:
            receipt = anchors[key]["receipt"]
            intent["phase"] = "completed"
            if (anchors[key] != {**intent, "receipt": receipt} or child_id[2] != 0o755
                    or candidates.artifacts.json(receipt) != {**intent, "identity": child_id}):
                raise StateConflict("Previously completed anchor receipt or identity changed")
        expected[path] = {"kind": "directory", "mode": child_id[2]}


def _scene(candidates, spec, owner, cid, parent, anchors):
    from .candidate_workspace import _stat_identity
    store, rid = candidates.store, spec.run
    base, control = _paths(store, rid, cid)
    source = base / "source"
    integration = Path(owner["integration"])
    # Reject mount overlays, including bind mounts that report the same device.
    with Path("/proc/self/mountinfo").open("rb") as stream:
        mounts = [Path(os.fsdecode(re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), row.split()[4])))
                  for row in stream]
    if any(mount.is_relative_to(path) for path in (base.parent, control.parent, integration.parent) for mount in mounts):
        raise StateConflict("Mounted paths cannot establish the retained partial preparation scene")
    base_id = _directory(base, {"source", "runtime"})
    control_id = _directory(control, set())
    runtime_id = _directory(base / "runtime", set())
    git_id = _directory(source / ".git", set())
    root = _directory(source)
    if any(row[2] != root[2] for row in (base_id, control_id, runtime_id, git_id)):
        raise StateConflict("Partial preparation scaffolding has unexplained directory modes")
    policy = policy_for(candidates, spec)
    git = CandidateGit(store.root.parent, source, control, readonly=True)
    if ref_oid(git.project, f"refs/aa2/{rid}/candidates/{cid}") is not None or observe_git(git.project,
            "for-each-ref", "--format=%(refname)", f"refs/aa2/{rid}/recovery-candidates/{cid}"):
        raise StateConflict("Original partial candidate already has a Git ref")
    files = _git_source(git, spec, owner["base"])
    integration_id = _integration(git, spec, owner, files)
    expected, inherited = _source_entries(files, root[2]), {}
    if parent is not None:
        if parent.run != rid or parent.id == cid or parent.model_dump() != owner["parent"]:
            raise StateConflict("Clarification parent lost its exact lineage")
        record = candidates.record(parent)
        seal = candidates.verify_seal(parent, parent.seal)
        if record["spec"]["sensitive_paths"] != spec.sensitive_paths:
            raise StateConflict("Clarification parent scope changed")
        if record["baseline"]["commit"] == owner["base"]:
            if record.get("skill_policy_ref") != policy:
                raise StateConflict("Clarification parent skill policy changed")
            expected = {path: {**row, "mode": root[2]} if row["kind"] == "directory" else row
                        for path, row in _shape(seal.entries).items()}
            for ref in record["mount_anchors"]:
                anchor = candidates.artifacts.json(ref)
                if anchor["created"] or anchor.get("inherited"):
                    inherited[anchor["path"]] = {"candidate": owner["parent"], "anchor": ref}
        elif (not candidates.execution_state(parent).get("acceptance") or record.get("commit") != owner["base"]
                or git.tree(owner["base"]) != record.get("commit_intent", {}).get("tree")):
            raise StateConflict("Clarification parent no longer binds the original accepted commit")
    paths = {**expected, **{path: {"kind": "directory"} for path in anchor_paths(candidates, spec, policy)[:len(anchors)]}}
    identities = {}
    observed = collect(source, expected_root=root, placeholders={".git": {"kind": "directory", "identity": git_id[:2]}},
                       expected_paths=paths, sensitive_paths=spec.sensitive_paths, identities_out=identities)
    _anchor_postimage(candidates, spec, policy, cid, expected, anchors, identities, inherited)
    if (observed != expected or any(_directory(path, names) != prior for path, names, prior in (
            (base, {"source", "runtime"}, base_id), (control, set(), control_id),
            (base / "runtime", set(), runtime_id), (source / ".git", set(), git_id)))
            or any(info[0] != root[0] for info in identities.values())):
        raise StateConflict("Original partial tree contains unexplained bytes, modes or directory changes")
    with directory_fd(source) as fd:
        if _stat_identity(os.fstat(fd)) != identities["."]:
            raise StateConflict("Original partial root was replaced during observation")
    return digest([base_id, control_id, runtime_id, git_id, identities, integration_id])


def _ensure_successor_unused(candidates, db, spec, owner, parent, cid):
    store, rid = candidates.store, spec.run
    key, legacy, guard, request = reservation_inputs(spec, owner["base"], parent, None, None)
    if (any(store.checkpoint_get_db(db, rid, name) is not None for name in (key, legacy, guard, _generation_key(spec)))
            or any((row["spec"]["operation"], row["spec"]["generation"]) == (spec.operation, spec.generation)
                   for _, row in store.checkpoint_rows_db(db, rid, prefix="skills/candidate-slot/"))):
        raise StateConflict("The next clarification generation is already allocated")
    coverage = f"coverage-review/{spec.generation - 1}"
    for kind in ("invocation", "provider-result", "infra"):
        prefix = f"{kind}/{coverage}"
        if any(name == prefix or name.startswith(prefix + "/")
               for name in store.checkpoint_keys_db(db, rid, prefix=prefix)):
            raise StateConflict("The successor's independent coverage operation is already occupied")
    _require_no_dispatch(store, db, spec, cid)
    _absent_candidate(candidates, db, rid, cid)
    return key, guard, request


def _absent_candidate(candidates, db, rid, cid):
    store = candidates.store
    if store.checkpoint_get_db(db, rid, candidates._key(cid)) is not None:
        raise StateConflict("Successor candidate already has a lifecycle record")
    if store.checkpoint_keys_db(db, rid, prefix=f"skills/anchor/{cid}/"):
        raise StateConflict("Successor candidate already has an anchor record")
    for path in _paths(store, rid, cid):
        with directory_fd(path.parent) as fd:
            if path.name in os.listdir(fd):
                raise StateConflict("Successor candidate path is already occupied")
        if (db.execute("SELECT 1 FROM resources WHERE path=?", (str(path),)).fetchone()
                or db.execute("SELECT 1 FROM resource_holds WHERE path=?", (str(path),)).fetchone()):
            raise StateConflict("Successor candidate already has resource ownership records")
    if ref_oid(store.root.parent, f"refs/aa2/{rid}/candidates/{cid}") is not None:
        raise StateConflict("Successor candidate already has a Git ref")


def _plan(candidates, db, rid, question):
    store = candidates.store
    run = db.execute("SELECT id,status,stage,created,updated FROM runs WHERE id=?", (rid,)).fetchone()
    if run is None or run["status"] not in {"WAITING_USER", "PAUSED"}:
        raise StateConflict("Anchor recovery requires the active paused clarification iteration")
    owner = store.checkpoint_get_db(db, rid, OWNER)
    spec = _owner_spec(candidates, db, rid, owner)
    sequence = store.checkpoint_get_db(db, rid, SEQUENCE)
    if type(sequence) is not int or sequence != spec.generation:
        raise StateConflict("Clarification author sequence differs from its original allocation")
    policy = _policy(store, db, rid, spec)
    cid, parent, anchors, created, predecessor = _predecessor(candidates, db, spec, owner)
    wait = _blocking_question(store, db, rid, question, created)
    quiescence = _quiescence(candidates, db, rid)
    scene = _scene(candidates, spec, owner, cid, parent, anchors)
    next_spec = spec.model_copy(update={"generation": sequence + 1})
    # A quote names the generation, and uses a deterministic distinct ID so the
    # exact destination can be checked during both quote and publication.
    successor = "candidate_" + digest([KIND, rid, cid, next_spec.model_dump()])
    if successor == cid:
        raise StateConflict("The next clarification candidate is not distinct from the original allocation")
    slot, guard, request = _ensure_successor_unused(candidates, db, next_spec, owner, parent, successor)
    plan = {"version": 1, "kind": KIND, "run": rid, "question": question, "predecessor": cid,
            "generation": sequence, "successor_generation": next_spec.generation, "successor": successor,
            "operation": spec.operation, "allowed_paths": spec.allowed_paths,
            "state_sha256": digest([dict(run), wait, quiescence,
                                    store.checkpoint_wire_sha256_db(db, rid, OWNER), owner, policy, predecessor, scene])}
    permit = AnchorSuccessorPermit(run=rid, question=question, approval=digest(plan), predecessor=cid,
        original_owner=digest(owner), scene_sha256=scene, policy_sha256=policy, predecessor_sha256=predecessor,
        spec=next_spec, candidate=successor)
    current, _, _, earlier, _ = wait
    retire = [row["id"] for row in (current, earlier) if row and row["answer"] is None]
    return plan, permit, owner, slot, guard, request, retire


def _permit(store, db, rid, question):
    raw = store.checkpoint_get_db(db, rid, _permit_key(question))
    if raw is None:
        return None
    permit = AnchorSuccessorPermit.model_validate(raw)
    if (permit.model_dump() != raw or permit.run != rid or permit.spec.run != rid or permit.question != question
            or permit.predecessor == permit.candidate
            or store.checkpoint_get_db(db, rid, _generation_key(permit.spec)) != question):
        raise StateConflict("Published anchor successor permit lost its exact binding")
    return permit


def _publish(store, db, permit, owner, slot, guard, request, retire):
    rid, question, spec = permit.run, permit.question, permit.spec
    archive = OWNER + "-history/" + permit.original_owner
    previous = store.checkpoint_get_db(db, rid, archive)
    if previous is not None and previous != owner:
        raise StateConflict("Archived original clarification owner conflicts with its exact recovery input")
    # The old question is retired without submitting a product answer or spending
    # a normal retry. All historical observations and prior grants stay in place.
    for qid in retire:
        if db.execute("UPDATE questions SET superseded=1 WHERE id=? AND run_id=? AND answer IS NULL AND superseded=0",
                      (qid, rid)).rowcount != 1:
            raise StateConflict("Blocking question changed before anchor successor publication")
    if previous is None:
        store._put(db, rid, archive, owner)
    for key, value in ((_permit_key(question), permit.model_dump()), (_generation_key(spec), question)):
        store._put(db, rid, key, clarify_anchor_recovery=True, value=value)
    store._put(db, rid, slot, reservation_value(spec, owner["base"], permit.candidate, None))
    store._put(db, rid, guard, {"request": request, "candidate": permit.candidate})
    store._put(db, rid, SEQUENCE, spec.generation)
    store._put(db, rid, OWNER, {**owner, "spec": spec.model_dump(), "anchor_successor": question})
    store._event(db, rid, "clarification.anchor_successor_authorized", {"question": question,
                 "predecessor": permit.predecessor, "candidate": permit.candidate, "generation": spec.generation,
                 "approval": permit.approval})


def _result(permit):
    return {"status": "authorized", "run": permit.run, "question": permit.question, "plan_sha256": permit.approval,
            "predecessor": permit.predecessor, "successor": permit.candidate, "generation": permit.spec.generation}


def _operate(project, rid, question, expected_sha256=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid) or not re.fullmatch(r"[A-Za-z0-9_-]+", question):
        raise StateConflict("Anchor recovery requires exact controller run and question identifiers")
    check_project_format(project)
    store = Store(project, readonly=expected_sha256 is None)
    try:
        with (file_lock(store.root / "controller.lock", blocking=False, existing=True),
              file_lock(store.root / "config.lock", blocking=False, existing=True), store.connect() as db):
            db.execute("BEGIN" if store.readonly else "BEGIN IMMEDIATE")
            permit = _permit(store, db, rid, question)
            if permit is not None:
                if expected_sha256 is not None and permit.approval != expected_sha256:
                    raise StateConflict("Anchor recovery approval differs from the published permit")
                return _result(permit)
            plan, permit, owner, slot, guard, request, retire = _plan(CandidateWorkspace(store, None), db, rid, question)
            if expected_sha256 is None:
                require_fresh_candidate_umask()
                return {"status": "eligible", "plan_sha256": permit.approval, "plan": plan}
            if expected_sha256 != permit.approval:
                raise StateConflict("Anchor recovery approval or its exact current inputs changed")
            require_fresh_candidate_umask()
            _publish(store, db, permit, owner, slot, guard, request, retire)
            return _result(permit)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Clarification anchor recovery evidence is unavailable or malformed") from None


def prepare(project, rid, question):
    return _operate(project, rid, question)


def recover(project, rid, question, expected_sha256):
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise StateConflict("Anchor recovery requires the exact approved plan SHA-256")
    return _operate(project, rid, question, expected_sha256)


def require_intake(store, rid, pending, integration, context, operation):
    """Require the ordinary stage to reach exactly the frozen successor request."""
    require_controller_lock(store.root)
    try:
        with store.connect() as db:
            db.execute("BEGIN")
            question = pending["anchor_successor"]
            permit = _permit(store, db, rid, question)
            if (permit is None or operation != permit.spec.operation or pending["spec"] != permit.spec.model_dump()
                    or str(integration) != pending["integration"] or context != pending["request"]):
                raise StateConflict("Clarification continuation differs from the explicitly authorized frozen request")
            original = store.checkpoint_get_db(db, rid, OWNER + "-history/" + permit.original_owner)
            _require_selected(store, db, permit, original, pending)
            if store.checkpoint_get_db(db, rid, _materialization_key(permit)) is not None:
                source = _paths(store, rid, permit.candidate)[0] / "source"
                git = CandidateGit(store.root.parent, source, source.parent, readonly=True)
                _integration(git, permit.spec, pending, _git_source(git, permit.spec, pending["base"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Clarification successor request is unavailable or malformed") from None


def _materialization_key(permit):
    return _permit_key(permit.question) + "/materialization"


def _require_selected(store, db, permit, original, current):
    rid, spec = permit.run, permit.spec
    if (digest(original) != permit.original_owner or store.checkpoint_get_db(db, rid, SEQUENCE) != spec.generation
            or current != {**original, "spec": spec.model_dump(), "anchor_successor": permit.question}
            or current["authority_sources"] != _authority(store, db, rid)
            or _policy(store, db, rid, spec) != permit.policy_sha256):
        raise StateConflict("Clarification successor lost its original operation, authority or stage owner")


def claim_materialization(candidates, db, spec, key, reservation):
    store, rid = candidates.store, spec.run
    question = store.checkpoint_get_db(db, rid, _generation_key(spec))
    if question is None:
        return False
    try:
        permit = _permit(store, db, rid, question)
        if permit is None or permit.spec != spec or permit.candidate != reservation["candidate"]:
            raise StateConflict("Candidate reservation differs from the published anchor successor permit")
        started = _materialization_key(permit)
        claim = {"version": 1, "candidate": permit.candidate, "permit": digest(permit.model_dump())}
        saved = store.checkpoint_get_db(db, rid, started)
        if saved is not None:
            if saved != claim:
                raise StateConflict("Clarification successor materialization claim changed")
            return False  # Ordinary PREPARED replay or ordinary partial-state fence.
        require_controller_lock(store.root)
        original = store.checkpoint_get_db(db, rid, OWNER + "-history/" + permit.original_owner)
        current = store.checkpoint_get_db(db, rid, OWNER)
        _require_selected(store, db, permit, original, current)
        original_spec = _owner_spec(candidates, db, rid, original)
        if (spec != original_spec.model_copy(update={"generation": original_spec.generation + 1})
                or db.execute("SELECT 1 FROM questions WHERE run_id=? AND answer IS NULL AND superseded=0", (rid,)).fetchone()
                or store.checkpoint_get_db(db, rid, key) != reservation_value(spec, original["base"], permit.candidate, None)):
            raise StateConflict("Clarification successor slot or prerequisite changed before materialization")
        cid, parent, anchors, _, predecessor = _predecessor(candidates, db, original_spec, original)
        _quiescence(candidates, db, rid)
        _require_no_dispatch(store, db, spec, permit.candidate)
        _absent_candidate(candidates, db, rid, permit.candidate)
        if (cid != permit.predecessor or predecessor != permit.predecessor_sha256
                or _scene(candidates, original_spec, original, cid, parent, anchors) != permit.scene_sha256):
            raise StateConflict("Retained clarification preparation changed after successor authorization")
        require_fresh_candidate_umask()
        store._put(db, rid, started, claim, clarify_anchor_recovery=True)
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Clarification successor materialization evidence is unavailable or malformed") from None
