"""Prove the unused preparation position of an unversioned design stop."""
import json
import os
import stat
from pathlib import Path

from .candidate_workspace import CandidateSpec
from .clarify_anchor_recovery import _processes
from .design_rejection import DESIGN, PENDING, _quiet, _reader, _require
from .provider_cleanup import require as require_cleanup
from .safe_files import directory_fd
from .skill_candidates import reservation_inputs
from .util import digest


def _authorization_sequence(owner, db):
    authorizations = list(db.execute(
        "SELECT seq,data FROM events WHERE run_id=? AND kind='design_reentry.authorized'", (owner.run,)))
    _require(len(authorizations) == 1 and json.loads(authorizations[0]["data"]) == owner.binding,
             "Legacy design stop lost its authorization event")
    return authorizations[0]["seq"]


def _sequence(owner, db, pending):
    get = _reader(owner.engine.store, db, owner.run)
    seq = _authorization_sequence(owner, db)
    events = [(row["kind"], json.loads(row["data"])) for row in db.execute(
        "SELECT kind,data FROM events WHERE run_id=? AND seq>=? ORDER BY seq", (owner.run, seq))]
    first, tail = events[:8], events[8:]
    history = get(f"recovery/gate-history/{owner.quote['generation']}")
    permit = get(pending["permit"])
    authorized = {"owner": "gates", "cycle": permit["cycle_id"], "action": "design",
                  "actor": "human", "receipt": owner.key}
    _require(first == [
        ("design_reentry.authorized", owner.binding),
        ("replan.assessed", {"stage": "design", **pending["decision"]}),
        ("recovery.authorized", authorized),
        ("checkpoint.saved", {"key": PENDING}),
        ("replan.completed", {"stage": "design", "replans": owner.quote["generation"] + 1,
                              "recovery_refs": history["recovery_refs"], "granted": True}),
        ("run.updated", {"status": "RUNNING", "stage": None, "pause_reason": None}),
        ("checkpoint.saved", {"key": DESIGN}),
        ("run.updated", {"status": "PAUSED", "stage": None, "pause_reason": "corrected_design_reentry_blocked"}),
    ] and all(kind == "design_reentry.blocked" for kind, _ in tail),
        "Legacy design stop has an unaccounted controller or provider event")
    return seq


def _completed_launch(owner, db, get, operation, stage, role, logical_attempt, *, writer=None):
    store, run = owner.engine.store, owner.run
    selected = owner.quote["selection"]
    provider = selected["provider"]
    claim = get(f"infra/{operation}/{provider}")
    if claim is None:
        return []
    result = get("provider-result/" + operation) or {}
    transport = result.get("ordinary_transport") or {}
    attempt = result.get("attempt")
    expected = {"version": 1, "kind": "ordinary_shared_provider", "status": "completed", "pending": False,
                "run": run, "operation": operation, "stage": stage, "provider": provider, "role": role,
                "attempt": attempt, "logical_attempt": logical_attempt, "owner": transport.get("owner")}
    _require(attempt and logical_attempt and expected["owner"]
             and all(claim.get(key) == value for key, value in expected.items())
             and transport.get("logical_attempt") == logical_attempt and transport.get("selection") == selected[stage],
             "Legacy design successor has an unproved managed launch")
    started = {"attempt": attempt, "operation": operation, "stage": stage, "provider": provider,
               "config_hash": selected[stage]}
    cleanup = require_cleanup(store, run, started, db=db)
    _require(cleanup["outcome"] == "success" and cleanup["supervisor"] == claim.get("process_record")
             and (writer is None or get("candidate-cleanup/" + logical_attempt) == {
                 "version": 1, "attempt": logical_attempt, "transport_attempt": attempt, "status": "cleaned",
                 "supervisor": cleanup["supervisor"], "lease": writer["lease"], "outcome": "success"}),
             "Legacy design successor lost its managed launch cleanup")
    return [("agent.started", started), ("agent.spawned", {"attempt": attempt, "pid": cleanup["supervisor_pid"]})]


def require_successor_launches(owner, db, operations, successor, lifecycle, author, *, claiming):
    get = _reader(owner.engine.store, db, owner.run)
    writer = (lifecycle or {}).get("writer")
    logical_attempt = writer["attempt"] if writer and author and writer["attempt"] == author["attempt"] else None
    expected = _completed_launch(owner, db, get, operations[0], "design", "author", logical_attempt, writer=writer)
    sealed = (author or {}).get("status") == "sealed"
    _require(not sealed or expected, "Legacy design successor lost its completed writer launch")
    review = get(owner.slot + "/review")
    if review is not None:
        ref = successor.get("candidate") or {}
        _require(sealed and len(operations) == 2 and (review["operation"], review["candidate"], review["seal"]) ==
                 (operations[1], ref["id"], ref["seal"]), "Legacy design successor lost its independent review slot")
        expected += _completed_launch(owner, db, get, operations[1], "review", "read_only",
                                      digest([operations[1], ref["seal"]]))

    # The native router records its start before the reservation commits. Only
    # the current controller-owned claim can account for that in-flight event.
    if claiming is not None:
        ticket = claiming.ticket
        expected.append(("agent.started", {"attempt": claiming.transport_attempt, "operation": ticket.operation,
                         "stage": ticket.stage, "provider": ticket.provider, "config_hash": ticket.selection}))

    after = _authorization_sequence(owner, db)
    events = [(row["kind"], json.loads(row["data"])) for row in db.execute(
        "SELECT kind,data FROM events WHERE run_id=? AND seq>? AND "
        "kind IN ('agent.started','agent.spawned') ORDER BY seq", (owner.run, after))]
    _require(len(events) == len(expected) and all(
        actual_kind == kind and all(actual.get(key) == value for key, value in fields.items())
        for (actual_kind, actual), (kind, fields) in zip(events, expected)),
        "Legacy design successor has unaccounted or out-of-sequence launch evidence")


def _historical_calls(owner, db, before, cleanup):
    store, run = owner.engine.store, owner.run
    starts, spawns = {}, set()
    for row in db.execute("SELECT kind,data FROM events WHERE run_id=? AND seq<? AND "
                          "kind IN ('agent.started','agent.spawned') ORDER BY seq", (run, before)):
        value = json.loads(row["data"])
        attempt = value["attempt"]
        if row["kind"] == "agent.started":
            _require(attempt not in starts and "provider-cleanup/" + attempt in cleanup,
                     "Legacy design stop has an unaccounted provider start")
            require_cleanup(store, run, value, db=db)
            starts[attempt] = value
        else:
            _require(attempt in starts and attempt not in spawns
                     and value["pid"] == cleanup["provider-cleanup/" + attempt]["supervisor_pid"],
                     "Legacy design stop has an unaccounted provider spawn")
            spawns.add(attempt)
    _require(set(key.removeprefix("provider-cleanup/") for key in cleanup
                 if key.startswith("provider-cleanup/")) == starts.keys() and spawns == starts.keys(),
             "Legacy design stop lost its original provider call history")
    for prefix in ("provider-cleanup/", "candidate-cleanup/"):
        _require(set(store.checkpoint_keys_db(db, run, prefix=prefix)) ==
                 {key for key in cleanup if key.startswith(prefix)},
                 "Legacy design stop has an unaccounted provider or writer cleanup")
    _require(all(key.removeprefix("provider-failure/") in starts
                 for key in store.checkpoint_keys_db(db, run, prefix="provider-failure/")),
             "Legacy design stop has an unaccounted provider failure")
    operations = {row["operation"] for row in starts.values()}
    for key, claim in store.checkpoint_rows_db(db, run, prefix="infra/"):
        started = starts.get(claim.get("attempt"))
        _require(started and key == f"infra/{started['operation']}/{started['provider']}"
                 and all(claim.get(field) == started[field] for field in ("operation", "provider", "stage")),
                 "Legacy design stop has an unaccounted provider claim")
    for prefix in ("invocation/", "provider-result/", "materials/"):
        for key, row in store.checkpoint_rows_db(db, run, prefix=prefix):
            operation = key.removeprefix(prefix)
            physical = row.get("recovered_from", operation) if prefix == "invocation/" else operation
            attempt = (row.get("provider_receipt") or row).get("attempt")
            _require(operation in operations and physical in operations
                     and (prefix == "materials/" or attempt in starts and starts[attempt]["operation"] == physical),
                     "Legacy design stop has an unaccounted invocation, material or result")
    supervisors = {Path(value["supervisor"]).name for key, value in cleanup.items()
                   if key.startswith("provider-cleanup/")}
    _require(set(_processes(store.root)) <= supervisors,
             "Legacy design stop has an unaccounted managed process record")
    return starts


def _historical_workspaces(owner, db, spec, starts, cleanup):
    store, run = owner.engine.store, owner.run
    get = _reader(store, db, run)
    candidates, control, attempts = (store.root / name / run for name in ("candidates", "candidate-control", "attempts"))
    lifecycles = {}
    writers = {}
    owned = {attempts / attempt: ("temporary", None, None) for attempt in starts}
    for key, row in store.checkpoint_rows_db(db, run, prefix="workspace-candidate/"):
        cid = key.removeprefix("workspace-candidate/")
        reference = row["ref"]
        _require(reference["id"] == cid and reference["run"] == run and row["spec"]["run"] == run
                 and Path(cid).name == cid and cid.startswith("candidate_")
                 and reference["source"] == str(candidates / cid / "source")
                 and row["spec"]["generation"] < spec.generation and "corrected_design_reentry" not in row["spec"]["contracts"]
                 and row["status"] != "WRITING" and (not row.get("writer") or key in cleanup),
                 "Legacy design stop has an unaccounted lifecycle or writer")
        lifecycles[cid] = row
        source_id, control_id = row["resources"]
        source_hold, control_hold = row["holds"]
        owned[candidates / cid] = ("candidate", source_id, source_hold)
        owned[control / cid] = ("candidate_control", control_id, control_hold)
        if row.get("writer"):
            writers[row["writer"]["lease"]] = row["writer"]["attempt"]
    for key, row in store.checkpoint_rows_db(db, run, prefix="candidate-dispatch/"):
        _require(writers.get(key.removeprefix("candidate-dispatch/")) == row["attempt"],
                 "Legacy design stop has an unaccounted writer dispatch")
    for prefix in ("skills/candidate-slot/", "skills/candidate-reservation/", "authoring/"):
        for key, row in store.checkpoint_rows_db(db, run, prefix=prefix):
            cid = row["candidate"]["id"] if prefix == "authoring/" else row["candidate"]
            lifecycle = lifecycles.get(cid)
            _require(lifecycle, "Legacy design stop has an orphan candidate or author reservation")
            old_spec = lifecycle["spec"]
            if prefix == "skills/candidate-slot/":
                matches = row["spec"] == old_spec and row["commit"] == lifecycle["baseline_commit"]
            elif prefix == "skills/candidate-reservation/":
                matches = key == prefix + digest([old_spec["operation"], old_spec["generation"]])
            else:
                matches = (key == prefix + digest([old_spec["operation"], old_spec["generation"]])
                           and row["status"] == "sealed" and row["attempt"] == lifecycle["writer"]["attempt"])
            _require(matches, "Legacy design stop has an unaccounted skill slot or writer lease")

    for key, row in store.checkpoint_rows_db(db, run, prefix="skills/admission-resources/"):
        token = key.removeprefix("skills/admission-resources/")
        _require((get("skills/admission/" + token) or {}).get("phase") == "frozen",
                 "Legacy design stop has an unaccounted skill capture")
        owned[control / ("skill-admission-" + token)] = ("skill_capture", row["resource"], row["hold"])
    for key, row in store.checkpoint_rows_db(db, run, prefix="skills/snapshot/"):
        path = control / ("skill-snapshot-" + key.removeprefix("skills/snapshot/"))
        _require(row["phase"] == "completed" and row["run"] == run and row["path"] == str(path / "tree"),
                 "Legacy design stop has an unaccounted skill snapshot")
        owned[path] = ("skill_snapshot", row["resource"], row["hold"])

    resources = {root: set() for root in (candidates, control, attempts)}
    registered = set()
    for row in db.execute("SELECT id,run_id,kind,path,state FROM resources"):
        path = Path(row["path"])
        root = next((base for base in resources if path.is_relative_to(base)), None)
        if root is None:
            continue
        kind, resource, _ = owned.get(path, (None, None, None))
        _require(row["run_id"] == run and path.parent == root and row["kind"] == kind
                 and (resource is None or resource == row["id"]),
                 "Legacy design stop has an orphan candidate or provider resource")
        registered.add(path)
        if row["state"] != "removed":
            resources[root].add(path.name)
    _require(all(resource is None or path in registered for path, (_, resource, _) in owned.items()),
             "Legacy design stop has a candidate lifecycle without its resource reservation")
    for row in db.execute("SELECT id,path,run_id FROM resource_holds"):
        path = Path(row["path"])
        if any(path.is_relative_to(root) for root in resources):
            _require(row["run_id"] == run and path in registered and owned[path][2] == row["id"],
                     "Legacy design stop has an orphan candidate resource hold")
    for root, names in resources.items():
        try:
            with directory_fd(root) as fd:
                _require(all(name in names and stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
                             for name in os.listdir(fd)), "Legacy design stop has an orphan workspace directory")
        except FileNotFoundError:
            _require(not os.path.lexists(root), "Legacy design workspace path was substituted")


def legacy_position(owner, db):
    store, run = owner.engine.store, owner.run
    get = _reader(store, db, run)
    wire_hash = owner.legacy_stop(db)
    run_row = db.execute("SELECT status,stage,data FROM runs WHERE id=?", (run,)).fetchone()
    _require((run_row["status"], run_row["stage"], json.loads(run_row["data"]).get("pause_reason")) ==
             ("PAUSED", "design", "corrected_design_reentry_blocked")
             and set(store.checkpoint_keys_db(db, run, prefix=owner.slot + "/")) ==
                 {owner.key, owner.slot + "/reset", owner.slot + "/finished"},
             "Legacy design stop is not at the paused preparation boundary")
    phase, cleanup = owner.reset_source(db)
    marker = owner.expected_marker(db, phase)
    _require(digest(get(DESIGN)) == digest(marker), "Legacy design stop does not have the exact initial candidate marker")
    spec = CandidateSpec.model_validate(marker["spec"])
    slot, legacy_slot, guard, _ = reservation_inputs(spec, marker["base"], None, None, None)
    author = "authoring/" + digest([spec.operation, spec.generation])
    _require(not store.checkpoint_rows_db(db, run, keys=(slot, legacy_slot, guard, author,
                 "design", "plan", "develop", "verify", "deliver", "authority/accepted/design", "authority/accepted/plan")),
             "Legacy design stop already has candidate, author or downstream work")
    pending = get(f"recovery/gate-history/{owner.quote['generation']}")["pending"]
    seq = _sequence(owner, db, pending)
    cleanups = {key.removeprefix("provider-cleanup/"): value for key, value in cleanup.items()
                if key.startswith("provider-cleanup/")}
    _quiet(owner.engine, db, run, parent_claim=owner.quote["rejection"]["parent_claim"], cleanups=cleanups)
    starts = _historical_calls(owner, db, seq, cleanup)
    _historical_workspaces(owner, db, spec, starts, cleanup)
    return phase, wire_hash, marker
