"""Operator-selected consent for one unchanged, tracked prototype."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import subprocess
from contextlib import ExitStack
from pathlib import Path

from . import contract_reentry
from .approvals import PrototypeApprovals, prototype_identity
from .artifacts import ArtifactStore
from .errors import AA2Error
from .models import DocumentResult, parse_document
from .ordinary_managed_launch import controller_lock, require_controller_lock
from .prototype_contract import source_context
from .safe_files import directory_fd, read_regular, regular_file
from .store import Store
from .util import digest, identifier
from .workspace import git_environment

PREFIX = "prototype-admission/"
SELECTION = PREFIX + "selection"
RECEIPT = PREFIX + "receipt"
REVIEW_SOURCE = PREFIX + "review-source"
OBSERVATION = PREFIX + "observation"
PUBLICATION = PREFIX + "publication"
CANDIDATE = "prototype/admitted-candidate"
ORIGIN_CHECKPOINT = "prototype_approval"
PATHS = ("DESIGN.md", "design/prototypes")
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
COMPETING_WORK = ("replanning/pending", "recovery/active", "delivery/journal", "plan_revision/pending-handoff",
                  "recovery/output-limit-once", "environment/prerequisite-wait", "environment/prerequisite-queue",
                  "recovery/plan-review-research-obligation")


class Blocked(AA2Error):
    code = "PROTOTYPE_ADMISSION_BLOCKED"


def _require(condition, reason):
    if not condition:
        raise Blocked(reason)


def _git(work, *args):
    env = {**git_environment(), "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    result = subprocess.run(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(work),
         "-c", "core.fsmonitor=false", *args], env=env, capture_output=True, timeout=30)
    _require(result.returncode == 0, "Prototype Git objects, checkout or ancestry could not be verified")
    return os.fsdecode(result.stdout).rstrip("\n")


def _integration(store, rid, baseline):
    _require(isinstance(baseline, str) and OID.fullmatch(baseline) and Path(rid).name == rid
             and rid not in {".", ".."}, "Prototype admission requires an owned run baseline")
    work = store.root / "worktrees" / rid / "integration"
    common = Path(_git(store.root.parent, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    _require(work.resolve() == work and work.is_dir() and (work / ".git").is_file()
             and not (work / ".git").is_symlink()
             and _git(work, "rev-parse", "--show-toplevel") == str(work)
             and Path(_git(work, "rev-parse", "--path-format=absolute", "--git-common-dir")) == common,
             "The run's integration checkout is missing or has different ownership")
    metadata = Path(_git(work, "rev-parse", "--absolute-git-dir"))
    _require(metadata.parent == common / "worktrees"
             and os.fsdecode(read_regular(metadata / "gitdir", 4096)).strip() == str(work / ".git"),
             "Git worktree registration does not name this run's integration checkout")
    _git(work, "merge-base", "--is-ancestor", baseline, "HEAD")
    return work


def _entries(output):
    for row in output.split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            yield meta.split(), path


def _tracked_prototype(work):
    head = _git(work, "rev-parse", "HEAD")
    roots = {path: meta for meta, path in _entries(_git(work, "ls-tree", "-z", head, "--", *PATHS))}
    _require(set(roots) == set(PATHS) and roots[PATHS[0]][1] == "blob" and roots[PATHS[1]][1] == "tree",
             "DESIGN.md and design/prototypes must both be tracked")
    files = {path: (mode, oid) for (mode, kind, oid), path in
             _entries(_git(work, "ls-tree", "-rz", head, "--", *PATHS))}
    index = {path: (mode, oid) for (mode, oid, stage), path in
             _entries(_git(work, "ls-files", "--stage", "-z", "--", *PATHS)) if stage == "0"}
    _require(files == index, "Tracked prototype index differs from HEAD")
    children = {}
    for name in files:
        path = Path(name)
        while path.parent.is_relative_to(PATHS[1]):
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    _require(Path(PATHS[1]) in children, "The tracked prototype tree is empty")
    for directory, expected in children.items():
        with directory_fd(work / directory) as fd:
            _require(set(os.listdir(fd)) == expected, "Prototype checkout has missing or untracked members")
    for name, (mode, oid) in files.items():
        path = work / name
        _require(mode in {"100644", "100755"}, "Prototype Git entries must be regular files")
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
            info = os.fstat(stream.fileno())
            _require(info.st_nlink == 1, "Prototype files must be unlinked regular files")
            blob = hashlib.new("sha1" if len(oid) == 40 else "sha256")
            blob.update(f"blob {info.st_size}\0".encode())
            for chunk in iter(lambda: stream.read(65536), b""):
                blob.update(chunk)
        _require(blob.hexdigest() == oid and bool(info.st_mode & stat.S_IXUSR) == (mode == "100755"),
                 "Prototype checkout bytes or executable mode differ from HEAD")
    _require(head == _git(work, "rev-parse", "HEAD"), "Prototype HEAD changed during verification")
    return {"head": head, "design_blob": roots[PATHS[0]][2], "prototype_tree": roots[PATHS[1]][2]}


def _inputs(store, artifacts, rid):
    source = source_context(store, artifacts, rid)["prototype_requirement_source"]
    assessment = store.get(rid, "clarify")
    research = store.get(rid, "provider_research")
    _require(source["status"] == "available" and isinstance(assessment, dict) and assessment.get("frontend")
             and research, "Prototype admission needs captured requirements, a frontend specification and accepted research")
    return digest([source, research, store.get(rid, "ui_design/brief")])


def _closed_contract_head(store, db, rid, get, binding):
    closures = []
    binding_hash = digest(binding)
    for key in store.checkpoint_keys_db(db, rid, prefix=contract_reentry.ROOT):
        if key.endswith("/closed"):
            closure = get(key)
            if isinstance(closure, dict) and digest(closure.get("binding")) == binding_hash:
                closures.append((key, closure))
    _require(len(closures) == 1 and get("plan"), "Destination contract reentry lost its accepted plan closure")
    key, closure = closures[0]
    head = closure.get("accepted")
    _require(set(closure) == {"binding", "accepted"} and isinstance(head, str)
             and key == contract_reentry.ROOT + digest([binding, head]) + "/closed",
             "Destination contract reentry closure is invalid")
    return head


def _contract_binding(store, db, rid, *, closed_binding=None):
    def get(key):
        return store.checkpoint_get_db(db, rid, key)

    missing = object()
    binding = store.checkpoint_get_db(db, rid, contract_reentry.ACTIVE, missing)
    closed = binding is missing and closed_binding is not None
    if binding is missing:
        binding = closed_binding
        if binding is None:
            return None
    _require(isinstance(binding, dict) and set(binding) == {"version", "base", "head"}
             and type(binding["version"]) is int
             and (binding["head"] is None or isinstance(binding["head"], str) and binding["head"]),
             "Destination contract reentry binding is invalid")
    active = binding
    try:
        if closed:
            # Plan acceptance removes ACTIVE after journalling the exact successor.
            active = {**binding, "head": _closed_contract_head(store, db, rid, get, binding)}

        def contract_get(key):
            return active if key == contract_reentry.ACTIVE else get(key)

        current = contract_reentry.state(contract_get)
        clarify = get("clarify")
        _require(current["base"]["run"] == rid and isinstance(clarify, dict) and not clarify.get("questions")
                 and digest(clarify) == digest(current["specification"])
                 and not contract_reentry.needs_clarification(contract_get),
                 "Destination contract reentry requires settled clarification matching the accepted specification")
        successors = current["receipts"]
        if closed:
            _require(successors and successors[-1]["owner"] == "plan"
                     and successors[-1]["previous_head"] == binding["head"],
                     "Destination contract reentry closure does not accept its pinned chain")
            successors = successors[:-1]
        _require(all(row["owner"] == "clarify" for row in successors),
                 "Destination contract reentry contains downstream acceptance")
    except Blocked:
        raise
    except (AA2Error, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise Blocked("Could not verify the destination contract reentry chain") from exc
    return binding


def _input_state(store, db, rid, selection, *, published=False):
    checkpoints = [store.checkpoint_get_db(db, rid, key) for key in
                   ("capture", "clarify", "provider_research", "ui_design/brief")]
    binding = selection.get("contract_reentry")
    current = _contract_binding(store, db, rid, closed_binding=binding if published else None)
    _require(digest(current) == digest(binding), "Destination contract reentry binding changed")
    inputs = [checkpoints, store._submitted_answers(db, rid)]
    # Keep the existing fingerprint for selections made without a contract chain.
    if binding is not None:
        inputs.append(binding)
    return digest(inputs)


def _selection(store, rid):
    with store.connect() as db:
        get = lambda key: store.checkpoint_get_db(db, rid, key)
        selection, receipt, publication = get(SELECTION), get(RECEIPT), get(PUBLICATION)
        if selection is None:
            _require(receipt is None and publication is None and get(CANDIDATE) is None,
                     "Prototype admission selection is missing")
        else:
            _require(isinstance(selection, dict), "Prototype admission selection is invalid")
        return selection, receipt, publication


def selected(store, rid):
    return _selection(store, rid)[0] is not None


def _write(store, rid, selection, updates, *, start=False, publish=False, source_snapshot=None):
    require_controller_lock(store.root)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        get = lambda key: store.checkpoint_get_db(db, rid, key)
        _require(get(SELECTION) == selection, "Prototype admission selection changed")
        if start or RECEIPT in updates:
            run = db.execute("SELECT status,stage,data FROM runs WHERE id=?", (rid,)).fetchone()
            _require(run and (run["status"], run["stage"]) == ("PAUSED", "provider_research")
                     and (not start or store._run(run)["data"].get("pause_reason") == "requested_stage_boundary"),
                     "Prototype admission requires the paused provider_research boundary")
            conflicts = ("candidate/prototype", "candidate/design", "candidate/plan", "candidate/readme",
                         "prototype", "invocation/prototype", "invocation/design",
                         "invocation/plan", "provider-result/prototype", "prototype_browser_report",
                         "author-sequence/prototype", "replanning/pending", "recovery/active",
                         "delivery/journal", "develop/", "plan_revision/", "design", "plan")
            # Earlier clarification/research workspace candidates are valid at this boundary.
            for key in store.checkpoint_keys_db(db, rid):
                if key.startswith(PREFIX):
                    continue
                if key.startswith("workspace-candidate/"):
                    _require((get(key) or {}).get("spec", {}).get("stage") in {"clarify", "provider_research"},
                             "Prototype admission conflicts with existing downstream candidate work")
                elif key.startswith(conflicts):
                    raise Blocked("Prototype admission conflicts with existing prototype or downstream work")
            active = (*COMPETING_WORK, "control/cancel")
            correction = get("authority/correction") or {}
            _require(not any(get(key) for key in active) and (not correction or correction.get("completed"))
                     and not db.execute("SELECT 1 FROM questions WHERE run_id=? AND "
                         "(key LIKE 'prototype%' OR (answer IS NULL AND superseded=0))", (rid,)).fetchone(),
                     "Prototype admission conflicts with existing questions or recovery")
        if start:
            binding = _contract_binding(store, db, rid)
            if binding is not None:
                updates = {**updates, SELECTION: {**updates[SELECTION], "contract_reentry": binding}}
        if publish:
            approval = updates[ORIGIN_CHECKPOINT]
            observed = get(OBSERVATION) or {}
            result = get("invocation/" + review_operation(selection)) or {}
            _require(get(CANDIDATE) == updates["prototype"] and get(ORIGIN_CHECKPOINT) is None
                     and get("prototype") is None and digest(get(RECEIPT)) == selection["receipt"]
                     and observed.get("report") and observed["report"] == get("prototype_browser_report")
                     and result.get("result") == approval["review"],
                     "Prototype publication lost its candidate, browser observation or fresh review")
        receipt = updates.get(RECEIPT) or get(RECEIPT)
        if receipt:
            _require(receipt["input_state"] == _input_state(store, db, rid, selection),
                     "Destination requirement source changed before publication")
        for key, value in updates.items():
            _require(key == SELECTION or get(key) is None, "Prototype admission evidence already exists")
            store._put(db, rid, key, value, prototype_admission=True)
            store._event(db, rid, "checkpoint.saved", {"key": key})
        if publish:
            store._update_run(db, rid, stage="prototype")
        if RECEIPT in updates:
            _require(source_snapshot is not None, "Prototype admission lost its source snapshot")
            source_snapshot.verify_snapshot()
    return updates.get(SELECTION)


def _source_proof(source, rid, work, binding, actions):
    checkpoint = source.get(rid, ORIGIN_CHECKPOINT)
    _require(isinstance(checkpoint, dict) and all(checkpoint.get(k) == binding[k]
             for k in ("hash", "identity", "actions_hash")), "Source approval checkpoint lacks the exact composite identity")
    human = checkpoint.get("human") or {}
    _require(human.get("run_id") == rid and isinstance(human.get("question_id"), str),
             "Source checkpoint must name its own native approval question")
    question = source.question(human["question_id"])
    _require(question and question["run_id"] == rid and question["key"] == "prototype-approval"
             and question["artifact_hash"] == binding["identity"] and not question["superseded"]
             and question["interaction"].get("kind") == "choice", "Source approval question is missing, superseded or misbound")
    choices = [option for option in question["interaction"].get("options", []) if option["key"] == question["answer"]]
    proof = PrototypeApprovals(source, None).human(rid, work, actions, checkpoint, search_history=False)
    _require(len(choices) == 1 and choices[0]["value"] == "approve" and proof == human
             and human.get("binding") == "content_and_actions", "Source question does not approve the exact selected checkpoint")
    return {"checkpoint": {"key": ORIGIN_CHECKPOINT, "sha256": digest(checkpoint), "human": proof,
                           "binding": {k: checkpoint[k] for k in ("hash", "identity", "actions_hash")}},
            "question": {**{key: question[key] for key in
                             ("id", "run_id", "key", "artifact_hash", "answer", "superseded")},
                         "interaction": {"kind": "choice", "key": question["answer"], "value": "approve"}}}


def admit(project, rid, source_project, source_run):
    store = Store(project)
    artifacts = ArtifactStore(store.root)
    # Persist the explicit source before opening or verifying it.
    request = {"source_project": os.path.abspath(source_project), "source_run": source_run}
    try:
        with controller_lock(store.root), ExitStack() as source_scope:
            previous, receipt, _ = _selection(store, rid)
            if previous is None:
                previous = {"version": 1, "destination_run": rid, "stage": "prototype",
                            "request": request, "phase": "pending", "id": identifier("prototype-admission")}
                previous = _write(store, rid, None, {SELECTION: previous}, start=True)
            _require(previous.get("request") == request, "A different prototype source selection is already pending or admitted")
            if previous.get("phase") == "admitted":
                resolve(store, artifacts, rid)
                return {"run": rid, "phase": "admitted", "identity": receipt["identity"]}
            _require(previous.get("phase") == "pending" and receipt is None, "Prototype admission phase is invalid")
            source_path = Path(request["source_project"])
            _require(source_path.resolve() == source_path and source_path != project,
                     "Prototype admission requires a distinct canonical source project")
            source = source_scope.enter_context(Store.immutable_snapshot(source_path))
            src = _integration(source, source_run, source.get(source_run, "baseline"))
            dst = _integration(store, rid, store.get(rid, "baseline"))
            with store.connect() as db:
                input_state = _input_state(store, db, rid, previous)
            requirements = _inputs(store, artifacts, rid)
            source_git, destination_git = _tracked_prototype(src), _tracked_prototype(dst)
            _git(dst, "merge-base", "--is-ancestor", source_git["head"], destination_git["head"])
            _require(all(source_git[k] == destination_git[k] for k in ("design_blob", "prototype_tree")),
                     "Source and destination Git prototype objects differ")
            document = parse_document(source.get(source_run, "prototype"))
            _require(isinstance(document, DocumentResult), "Source prototype must retain its legacy ordered document actions")
            actions = [action.model_dump() for action in document.browser_actions]
            binding = prototype_identity(dst, actions)
            _require(prototype_identity(src, actions) == binding, "Source and destination prototype identities differ")
            origin = _source_proof(source, source_run, src, binding, actions)
            with directory_fd(dst) as parent, regular_file(parent, "DESIGN.md") as design:
                candidate = DocumentResult(summary="Operator-selected tracked prototype",
                    document=design.read().decode("utf-8"), browser_actions=document.browser_actions).model_dump()
            _require(_tracked_prototype(src) == source_git and _tracked_prototype(dst) == destination_git
                     and source.question(origin["question"]["id"]) is not None
                     and _inputs(store, artifacts, rid) == requirements,
                     "Prototype source or destination requirements changed during admission")
            receipt = {"version": 1, "destination_run": rid, "stage": "prototype", "selection": previous["id"],
                       "identity": binding["identity"], "binding": binding, "requirements": requirements,
                       "input_state": input_state,
                       "candidate": digest(candidate), "destination_git": destination_git,
                       "origin": {**request, "git": source_git, **origin}}
            _write(store, rid, previous, {CANDIDATE: candidate, RECEIPT: receipt,
                   SELECTION: {**previous, "phase": "admitted", "receipt": digest(receipt)}},
                   source_snapshot=source)
            return {"run": rid, "phase": "admitted", "identity": binding["identity"]}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        raise Blocked("Could not verify the selected native prototype evidence") from exc


def resolve(store, artifacts, rid, *, work=None, actions=None):
    """Resolve authority from the protected selection, including after publication."""
    try:
        selection, receipt, publication = _selection(store, rid)
        if selection is None:
            return None
        _require(selection.get("phase") == "admitted", "Prototype admission is pending. Retry the same selection")
        _require(isinstance(receipt, dict) and digest(receipt) == selection.get("receipt")
                 and receipt["version"] == selection["version"] == 1
                 and receipt["destination_run"] == selection["destination_run"] == rid
                 and receipt["stage"] == selection["stage"] == "prototype"
                 and receipt["selection"] == selection["id"], "Prototype admission receipt is missing or changed")
        origin = receipt["origin"]
        checkpoint, question, binding = origin["checkpoint"], origin["question"], receipt["binding"]
        human = checkpoint["human"]
        _require(all(origin[k] == selection["request"][k] for k in ("source_project", "source_run"))
                 and checkpoint["key"] == ORIGIN_CHECKPOINT
                 and checkpoint["binding"] == {k: binding[k] for k in ("hash", "identity", "actions_hash")}
                 and question["key"] == "prototype-approval"
                 and origin["source_run"] == question["run_id"] == human["run_id"]
                 and question["id"] == human["question_id"] and not question["superseded"]
                 and question["artifact_hash"] == human["artifact_hash"] == receipt["identity"] == binding["identity"]
                 and question["answer"] == human["answer"]
                 and question["interaction"] == {"kind": "choice", "key": human["answer"], "value": "approve"}
                 and human["decision"] == "approve" and human["binding"] == "content_and_actions"
                 and human["content_hash"] == binding["hash"] and human["actions_hash"] == binding["actions_hash"],
                 "Prototype admission lost its exact native origin")
        candidate = store.get(rid, CANDIDATE)
        _require(isinstance(candidate, dict) and digest(candidate) == receipt["candidate"],
                 "Admitted prototype candidate is missing or changed")
        ordered = candidate["browser_actions"]
        with store.connect() as db:
            input_state = _input_state(store, db, rid, selection, published=publication is not None)
        _require((actions is None or actions == ordered)
                 and input_state == receipt["input_state"] and _inputs(store, artifacts, rid) == receipt["requirements"],
                 "Admitted prototype actions or destination requirements changed")
        dst = _integration(store, rid, store.get(rid, "baseline"))
        current, initial = _tracked_prototype(dst), receipt["destination_git"]
        _git(dst, "merge-base", "--is-ancestor", origin["git"]["head"], current["head"])
        _require(all(current[k] == initial[k] == origin["git"][k] for k in ("design_blob", "prototype_tree"))
                 and prototype_identity(dst, ordered) == binding
                 and (work is None or work == dst or prototype_identity(work, ordered) == binding),
                 "Admitted prototype Git objects or identity changed")
        if publication is None:
            _require(current == initial and store.get(rid, "prototype") is None
                     and store.get(rid, ORIGIN_CHECKPOINT) is None
                     and not any(store.get(rid, key) for key in (*COMPETING_WORK, "design", "plan")),
                     "Prototype changed or has an unowned cached publication")
        else:
            _git(dst, "merge-base", "--is-ancestor", initial["head"], current["head"])
            approval = store.get(rid, ORIGIN_CHECKPOINT)
            observed = store.get(rid, OBSERVATION) or {}
            _require(store.get(rid, "prototype") == candidate
                     and publication == {"receipt": selection["receipt"],
                                         "approval": digest(approval)}
                     and observed.get("report") and observed["report"] == store.get(rid, "prototype_browser_report"),
                     "Published prototype or approval changed")
            report = artifacts.json(observed["report"])
            _require(report["results"] == approval["visuals"] and report["version"] == approval["browser_version"]
                     and report["error"] == "" and report["source_hash"] == binding["hash"]
                     and report["actions_hash"] == binding["actions_hash"],
                     "Published prototype browser evidence changed")
        return selection, receipt, candidate, publication
    except Blocked:
        raise
    except (AA2Error, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        raise Blocked("Could not verify the retained prototype admission evidence") from exc


def publish(store, rid, admitted, updates):
    selection, receipt, candidate, publication = admitted
    _require(publication is None, "The admitted prototype already has a publication")
    _write(store, rid, selection, {**updates, "prototype": candidate,
           PUBLICATION: {"receipt": digest(receipt), "approval": digest(updates[ORIGIN_CHECKPOINT])}}, publish=True)


def review_operation(selection):
    return "prototype-admission-review/" + selection["id"]


async def observe(engine, rid, work, document, admitted):
    """Collect normal browser evidence and reserve the existing native read-only view."""
    from .candidate_workspace import CandidateRef, CandidateSpec

    store = engine.store
    selection, receipt, _, _ = admitted
    producer = store.get(rid, REVIEW_SOURCE)
    if producer is None:
        spec = CandidateSpec.for_run(store, run=rid, operation=review_operation(selection),
            stage="prototype", purpose="prototype_admission_review", generation=1, allowed_paths=[],
            sensitive_paths=engine.config.load().sensitive_paths,
            contracts={"prototype_admission": selection["receipt"]})
        ref = engine.authoring.candidates.create(spec, receipt["destination_git"]["head"])
        producer = {"candidate": ref.model_dump(), "receipt": selection["receipt"], "spec": spec.model_dump(),
                    "authority_sources": engine.authority.identity(rid)}
        _write(store, rid, selection, {REVIEW_SOURCE: producer})
    ref = CandidateRef.model_validate(producer["candidate"])
    candidates = engine.authoring.candidates
    state = candidates.record(ref)
    candidates.verify_seal(ref, ref.seal)
    _require(ref.run == rid and state["status"] == "PREPARED" and not state.get("writer")
             and state["spec"] == producer["spec"] and producer["receipt"] == selection["receipt"]
             and state["baseline"]["commit"] == receipt["destination_git"]["head"]
             and prototype_identity(Path(ref.source), [a.model_dump() for a in document.browser_actions]) == receipt["binding"],
             "Admitted prototype review lost its exact destination source seal")
    observation = store.get(rid, OBSERVATION)
    report = (engine.artifacts.json(observation["report"]) if observation else
              await engine._prototype_browser_report(rid, work, document))
    actions = [a.model_dump() for a in document.browser_actions]
    _require(not report["error"], report["error"])
    _require(engine.approvals.browser_report_current(report, receipt["binding"], actions, engine.browser_check_version(),
             expected_routes=engine.approvals.routes(work, actions)), "Admitted prototype browser evidence is stale or incomplete")
    resolve(store, engine.artifacts, rid, work=work, actions=actions)
    if observation is None:
        observation = {"source": digest(producer), "report": store.get(rid, "prototype_browser_report")}
        _require(engine.artifacts.json(observation["report"]) == report,
                 "Admitted prototype browser report changed before review")
        _write(store, rid, selection, {OBSERVATION: observation})
    _require(observation["source"] == digest(producer)
             and observation["report"] == store.get(rid, "prototype_browser_report"),
             "Admitted prototype observation lost its exact source or report")
    return ref, report
