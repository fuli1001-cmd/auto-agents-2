"""Read-only capture of an exactly authorized historical task source.

This receipt is an unaccepted input observation. It neither resumes a writer nor
claims that unknown processes, private inputs or runtime materials are reconciled.
"""
import os
import stat
from pathlib import Path

from .candidate_workspace import _shape, collect, directory_identity
from .faults import StateConflict
from .models import ImplementationResult, parse_plan
from .safe_files import read_regular
from .util import digest
from .workspace import GENERATED_DIRECTORIES, git, tree_hash, validate_prepared


def clean_reassessment_scene(engine, work, base, commands, checks):
    """Bind an unchanged Git source and exact completed legacy checker outputs.

    This narrow prerequisite adapter cannot carry unfinished source. Runtime
    locations come from these completed commands, never global name exclusions.
    """
    from .builds import output_hashes
    from .evidence import CHECKER_VERSION
    from .models import CheckResult
    from .verification import passed
    results = [CheckResult.model_validate(row) for row in checks]
    if (len(results) != len(commands) or not passed(results)
            or any(row.checker_version != CHECKER_VERSION for row in results)
            or any((engine.store.root / "processes").glob("*.json"))):
        raise StateConflict("Historical prerequisite source lacks completed checker cleanup/evidence")
    runtime = set()
    for command, result in zip(commands, results):
        if command.argv != result.argv or output_hashes(command, work) != result.generated_outputs:
            raise StateConflict("Historical prerequisite output no longer matches its completed check")
        runtime.update(command.outputs)
        runtime.update((Path(command.cwd) / name).as_posix() for name in (".pytest_cache", "test-results"))
    files = engine.workspaces.entries(base)
    directories = {parent.as_posix() for path in files for parent in Path(path).parents if parent != Path(".")}
    scene = {"root": [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)], "entries": {}}
    if scene["root"][-1] != 0o755:
        raise StateConflict("Historical prerequisite root mode cannot be silently changed")
    for parent, folders, names in os.walk(work, followlinks=False):
        for name in folders + names:
            path = Path(parent) / name
            relative = path.relative_to(work).as_posix()
            info = path.lstat()
            if relative in runtime and relative not in files and relative not in directories:
                if not stat.S_ISDIR(info.st_mode):
                    raise StateConflict("Historical checker runtime location changed type")
                scene["entries"][relative] = ["runtime", info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
                folders.remove(name)
            elif relative == ".git":
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise StateConflict("Historical source Git marker changed type")
                scene["entries"][relative] = ["git", info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode),
                                              digest(read_regular(path, 4096))]
            elif relative in directories and stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o755:
                scene["entries"][relative] = ["directory", 0o755]
            elif (relative in files and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and files[relative]["mode"] in {"100644", "100755"}
                    and stat.S_IMODE(info.st_mode) == int(files[relative]["mode"], 8) & 0o777):
                scene["entries"][relative] = ["file", stat.S_IMODE(info.st_mode)]
            else:
                raise StateConflict("Historical prerequisite source has unclassified members or modes; preserve it")
    if not files.keys() <= scene["entries"].keys() or not directories <= scene["entries"].keys():
        raise StateConflict("Historical prerequisite source lost accepted members")
    return scene


def capture_task(engine, rid, task, plan, saved):
    store = engine.store
    operation = "develop/task/" + task.id
    if store.get(rid, operation) != saved:
        raise StateConflict("Legacy capture no longer names the stored task operation")
    if ("output_protocol" in saved or saved.get("candidate") or saved.get("parent_candidate")
            or saved.get("previous_evidence", {}).get("output_protocol") or saved.get("phase") != "rejected"):
        raise StateConflict("Legacy capture requires an explicit stopped historical task")
    invocation = store.get(rid, "invocation/" + operation, {})
    raw = invocation.get("result")
    legacy_json = (isinstance(raw, dict) and "changes" in raw and "output_protocol" not in raw
                   and not invocation.get("workspace_access") and saved.get("implementation", raw) == raw)
    if legacy_json:
        ImplementationResult.model_validate(raw)
    elif raw is not None or invocation.get("workspace_access") or saved.get("implementation") is not None:
        raise StateConflict("Legacy capture lacks its exact terminal JSON operation")
    work = Path(saved.get("workspace", ""))
    if (not work.is_absolute() or work != work.resolve() or not work.is_dir()
            or not work.is_relative_to(store.root / "worktrees" / rid)
            or parse_plan(store.get(rid, "plan")) != plan
            or next((item for item in plan.tasks if item.id == task.id), None) != task):
        raise StateConflict("Legacy task workspace or current plan no longer matches")
    permit_key = saved.get("recovery_permit")
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={"repair"})
    if (not permit or permit.get("phase") != "started"
            or task.id not in permit.get("outcome", {}).get("expected_tasks", [])
            or task.id in permit.get("outcome", {}).get("tasks", {})
            or permit.get("task_scopes", {}).get(task.id) != task.allowed_paths
            or permit.get("plan_hash") != digest(plan.model_dump())
            or not saved.get("source_hash") or permit.get("source_hash") != saved["source_hash"]
            or tree_hash(work) != saved["source_hash"]):
        raise StateConflict("Legacy capture lost its exact unused source/plan/scope permit")
    recording_keys, inspection, authority_keys = [], None, None
    if not legacy_json:
        from .legacy_inspection import repair_admission
        from .recording_recovery import OWNER, task_record
        from .task_authority import repair_source_admission
        authority_keys = repair_source_admission(engine, rid, task, plan, saved, permit)
        inspection = repair_admission(engine, rid, task, plan, saved)
        if authority_keys:
            recording_keys = authority_keys
        elif inspection:
            recording_keys = inspection["keys"]
        else:
            recording = task_record(engine, rid, saved, task)
            proof = permit.get("recording", {})
            if not recording or not proof.get("observation") or not proof.get("diagnosis_permit"):
                raise StateConflict("Historical source has neither a terminal JSON operation nor an exact completed recording admission")
            recording_keys = [OWNER + task.id, proof["receipt"], proof["observation"], proof["diagnosis_permit"]]
    # No inference from absent PIDs, and no process-record deletion as a side effect.
    if any((store.root / "processes").glob("*.json")):
        raise StateConflict("Legacy capture awaits explicit process cleanup reconciliation")
    retained_source = None
    if inspection:
        old = Path(inspection["workspace"])
        if any(path.name in GENERATED_DIRECTORIES for path in old.rglob("*")):
            raise StateConflict("Historical inspection runtime material needs its owned-input reconciliation before capture")
        marker = old / ".git"
        info = marker.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
            raise StateConflict("Historical inspected source Git marker changed")
        marker_binding = {"identity": [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                          "hash": digest(read_regular(marker, 4096))}
        root = [*directory_identity(old), stat.S_IMODE(old.stat().st_mode)]
        entries = collect(old, engine.artifacts, sensitive_paths=engine.config.load().sensitive_paths,
                          expected_root=root, legacy_git_marker=marker_binding)
        if any(entry["kind"] not in {"file", "directory"}
               or entry["mode"] not in ({0o755} if entry["kind"] == "directory" else {0o644, 0o755})
               for entry in entries.values()):
            raise StateConflict("Historical inspection source contains an unsupported type or mode")
        if repair_admission(engine, rid, task, plan, saved) != inspection:
            raise StateConflict("Historical inspection source changed during complete capture")
        retained_source = {**inspection, "entries": entries, "root_identity": root, "git_marker": marker_binding}
    for path in work.rglob("*"):
        if path.name in GENERATED_DIRECTORIES:
            raise StateConflict("Legacy runtime material needs its owned-input reconciliation before capture")
    for row in validate_prepared(work, saved.get("patch", [])):
        path = work / row["path"]
        current = digest(read_regular(path, 64 * 1024 * 1024)) if path.is_file() else None
        if current != row["after"]:
            raise StateConflict("Historical prepared operation is not fully applied; continue its exact old recovery")
    marker = work / ".git"
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict("Legacy Git marker is not its owned regular worktree pointer")
    marker_binding = {"identity": [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                      "hash": digest(read_regular(marker, 4096))}
    common = Path(git(work, "rev-parse", "--git-common-dir"))
    common = (work / common).resolve() if not common.is_absolute() else common.resolve()
    expected = Path(git(engine.project, "rev-parse", "--git-common-dir"))
    expected = (engine.project / expected).resolve() if not expected.is_absolute() else expected.resolve()
    if common != expected or Path(git(work, "rev-parse", "--show-toplevel")).resolve() != work:
        raise StateConflict("Legacy source is not this controller's Git worktree")
    head = git(work, "rev-parse", "HEAD")
    root = [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)]
    with store.connect() as db:
        keys = [operation, permit_key, *(["invocation/" + operation] if legacy_json else recording_keys)]
        wires = {key: store.checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    if any(value is None for value in wires.values()):
        raise StateConflict("Legacy source lost its original checkpoint bytes")
    bindings = {key: digest(value) for key, value in wires.items()}
    entries = collect(work, engine.artifacts, sensitive_paths=engine.config.load().sensitive_paths,
                      expected_root=root, legacy_git_marker=marker_binding)
    if any(entry["kind"] not in {"file", "directory"}
           or entry["mode"] not in ({0o755} if entry["kind"] == "directory" else {0o644, 0o755})
           for entry in entries.values()):
        raise StateConflict("Legacy input contains an unsupported type or mode; preserve it without a new writer")
    if tree_hash(work) != saved["source_hash"] or git(work, "rev-parse", "HEAD") != head:
        raise StateConflict("Legacy source changed during complete capture")
    with store.connect() as db:
        if any((wire := store.checkpoint_wire_bytes_db(db, rid, key)) is None or digest(wire) != value
               for key, value in bindings.items()):
            raise StateConflict("Legacy operation or permit changed during capture")
    receipt = engine.artifacts.put({"version": 1, "kind": "unaccepted_legacy_task_source", "run": rid,
        "origin_protocol": "legacy_json_operation" if legacy_json else "legacy_inspection_repair" if inspection
            else "legacy_authority_reassessment" if authority_keys else "legacy_recording_admission",
        **({"retained_source": retained_source} if retained_source else {}),
        "task": task.id, "origin": task.origin_id or task.id, "workspace": str(work), "source_hash": saved["source_hash"],
        "head": head, "root_identity": root, "git_marker": marker_binding,
        "task_hash": digest(task.model_dump()), "plan_hash": digest(plan.model_dump()), "permit": permit_key,
        "wire_bindings": bindings, "original_wires": {key: engine.artifacts.put(value, "legacy_operation_wire")
            for key, value in wires.items()}, "entries": entries}, "legacy_source_observation")
    # The new candidate's initialization still consumes these exact directories.
    # Terminal run state alone cannot retire their physical source bindings.
    held = [str(work), *([retained_source["workspace"]] if retained_source else [])]
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for path in held:
            hold = "legacy-source/" + rid + "/" + receipt["hash"] + "/" + digest(path)
            db.execute("INSERT OR IGNORE INTO resource_holds VALUES(?,?,?,?)",
                       (hold, path, rid, "historical source initialization consumer"))
        store._put(db, rid, "legacy-source-capture/" + receipt["hash"], {"version": 1, "receipt": receipt})
    return receipt


def task_initialization(engine, rid, task, plan, saved, base):
    """Construct a private input tree before the new author; never apply old JSON."""
    from types import SimpleNamespace

    from .readview import sensitive
    from .workspace import EXCLUDED, CandidateGit
    observation = capture_task(engine, rid, task, plan, saved)
    captured = engine.artifacts.json(observation)
    for path, entry in captured["entries"].items():
        if entry["kind"] == "directory" and not any(
                child.startswith(path + "/") and value["kind"] == "file"
                for child, value in captured["entries"].items()):
            raise StateConflict("Historical independent empty directories cannot be silently dropped by Git initialization")
    if captured["head"] != base:
        return advanced_initialization(engine, rid, task, plan, saved, base, observation)
    key = "legacy-source-initialization/" + observation["hash"]
    retained = engine.store.get(rid, key)
    if retained:
        return {**engine.artifacts.json(retained["receipt"]), "receipt": retained["receipt"]}
    control = engine.store.root / "candidate-control" / rid / ("legacy_" + observation["hash"])
    engine.resources.register(control, "candidate_control", rid)
    engine.resources.hold(control, "historical source input", rid)
    control.mkdir(parents=True, exist_ok=True)
    controller = CandidateGit(engine.project, Path(captured["workspace"]), control)
    entries = controller.entries(base)
    if any(sensitive(Path(path), engine.config.load().sensitive_paths) or set(Path(path).parts) & EXCLUDED
           or entry["mode"] not in {"100644", "100755"} for path, entry in entries.items()):
        raise StateConflict("Historical private/inherited baseline needs its exact input reconciliation")
    tree = controller.build_tree({"tree": controller.tree(base), "public": entries, "inherited": {}},
                                 SimpleNamespace(entries=captured["entries"]), engine.artifacts)
    # Reobserve before publishing the immutable input; this does not consume the permit.
    if capture_task(engine, rid, task, plan, saved) != observation:
        raise StateConflict("Historical source changed while constructing its private tree")
    value = {"version": 1, "kind": "legacy_source_initialization", "run": rid, "incoming": base,
             "tree": tree, "inherited": {}, "observation": observation, "task": task.id,
             "origin": task.origin_id or task.id, "scope": task.allowed_paths,
             "permit": saved["recovery_permit"], "sensitive_paths": engine.config.load().sensitive_paths}
    receipt = engine.artifacts.put(value, "legacy_source_initialization")
    engine.store.checkpoint(rid, key, {"version": 1, "receipt": receipt})
    return {**value, "receipt": receipt}


def advanced_initialization(engine, rid, task, plan, saved, base, observation):
    """Merge archived actual legacy files privately before issuing a new writer."""
    from types import SimpleNamespace

    from .private_merge import merge_trees, public_tree, validate_configuration
    from .readview import sensitive
    from .workspace import EXCLUDED, CandidateGit, path_allowed

    captured = engine.artifacts.json(observation)
    integration = engine.store.root / "worktrees" / rid / "integration"
    def incoming_current():
        if (not integration.is_dir() or git(integration, "rev-parse", "HEAD") != base
                or git(integration, "status", "--porcelain", "--untracked-files=all")
                or not engine.workspaces.is_ancestor(captured["head"], base)):
            raise StateConflict("Historical merge requires the current accepted descendant integration baseline")
    incoming_current()
    key = "legacy-source-initialization/" + observation["hash"] + "/" + base
    old = engine.store.get(rid, key)
    if old is not None:
        if old.get("phase") != "completed":
            raise StateConflict("Historical private merge outcome unknown; preserve its journal and source")
        value = engine.artifacts.json(old["receipt"])
        if any(not path_allowed(row["path"], task.allowed_paths) for row in value["merge"]["conflicts"]):
            raise StateConflict("Historical baseline conflict lies outside the existing repair scope; retained without a writer")
        return {**value, "receipt": old["receipt"]}
    control = engine.store.root / "candidate-control" / rid / ("legacy_merge_" + digest([observation, base]))
    if control.exists() or control != control.resolve():
        raise StateConflict("Historical private merge workspace has an unowned preimage")
    resource = engine.resources.register(control, "candidate_control", rid)
    hold = engine.resources.hold(control, "historical baseline merge input", rid)
    intent = {"version": 2, "phase": "started", "observation": observation, "incoming": base,
              "control": str(control), "resource": resource, "hold": hold}
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if engine.store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict("Historical private merge reservation changed")
        engine.store._put(db, rid, key, intent)
    source = control / "source"
    source.mkdir(parents=True)
    controller = CandidateGit(engine.project, source, control)
    validate_configuration(controller)
    ancestor_entries, incoming_entries = controller.entries(captured["head"]), controller.entries(base)
    for entries in (ancestor_entries, incoming_entries):
        if any(sensitive(Path(path), engine.config.load().sensitive_paths) or set(Path(path).parts) & EXCLUDED
               or entry["mode"] not in {"100644", "100755"} for path, entry in entries.items()):
            raise StateConflict("Historical private/inherited baseline needs its exact input reconciliation")
    retained_tree = controller.build_tree({"tree": controller.tree(captured["head"]), "public": ancestor_entries, "inherited": {}},
        SimpleNamespace(entries=captured["entries"]), engine.artifacts)
    ancestor_tree = public_tree(controller, ancestor_entries)
    incoming_tree = public_tree(controller, incoming_entries)
    retained_tree = public_tree(controller, controller.entries(retained_tree))
    tree, conflict_tree, conflicts = merge_trees(controller, engine.artifacts,
        ancestor_tree, incoming_tree, retained_tree, incoming_entries, sensitive_paths=engine.config.load().sensitive_paths)
    merged_entries = collect(source, engine.artifacts, sensitive_paths=engine.config.load().sensitive_paths)
    if capture_task(engine, rid, task, plan, saved) != observation:
        raise StateConflict("Historical source changed while merging its private input")
    incoming_current()
    value = {"version": 2, "kind": "legacy_source_initialization", "run": rid, "incoming": base,
        "tree": conflict_tree or tree, "inherited": {}, "observation": observation, "task": task.id,
        "origin": task.origin_id or task.id, "scope": task.allowed_paths,
        "permit": saved["recovery_permit"], "sensitive_paths": engine.config.load().sensitive_paths,
        "entries": merged_entries, "merge": {"ancestor_tree": ancestor_tree, "incoming_tree": incoming_tree,
            "retained_tree": retained_tree, "conflicts": conflicts, "index": str(controller.index), "workspace": str(source)}}
    receipt = engine.artifacts.put(value, "legacy_source_initialization")
    with engine.store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (engine.store.checkpoint_get_db(db, rid, key) != intent
                or any(digest(engine.store.checkpoint_wire_bytes_db(db, rid, name)) != expected
                       for name, expected in captured["wire_bindings"].items())):
            raise StateConflict("Historical merge inputs changed before publication")
        engine.store._put(db, rid, key, {**intent, "phase": "completed", "receipt": receipt})
    if any(not path_allowed(row["path"], task.allowed_paths) for row in conflicts):
        raise StateConflict("Historical baseline conflict lies outside the existing repair scope; retained without a writer")
    return {**value, "receipt": receipt}


def require_initialization(candidates, spec, commit, initialization):
    """Validate a separate compatibility receipt, without inventing a v1 parent."""
    if any((candidates.store.root / "processes").glob("*.json")):
        raise StateConflict("Historical initialization awaits explicit process cleanup reconciliation")
    try:
        receipt = initialization["receipt"]
        observation = initialization["observation"]
        captured = candidates.artifacts.json(observation)
        version = initialization.get("version")
        key = "legacy-source-initialization/" + observation["hash"] + ("/" + commit if version == 2 else "")
        owned = candidates.store.get(spec.run, key, {})
        if (version not in {1, 2} or initialization.get("run") != spec.run
                or initialization.get("incoming") != commit or initialization.get("task") != spec.task
                or initialization.get("origin") != spec.origin or initialization.get("scope") != spec.allowed_paths
                or spec.operation != "develop/task/" + spec.task
                or spec.contracts.get("task") != captured["task_hash"] or spec.contracts.get("plan") != captured["plan_hash"]
                or initialization.get("sensitive_paths") != spec.sensitive_paths
                or spec.stage != "implement" or spec.purpose != "task_repair"
                or spec.permits != [initialization["permit"]] or initialization.get("inherited") != {}
                or owned.get("receipt") != receipt
                or candidates.artifacts.json(receipt) != {k: v for k, v in initialization.items() if k != "receipt"}
                or candidates.store.get(spec.run, "legacy-source-capture/" + observation["hash"], {}).get("receipt") != observation):
            raise StateConflict("Historical initialization lost its owned source/scope receipt")
        if version == 2:
            from .workspace import path_allowed
            integration = candidates.store.root / "worktrees" / spec.run / "integration"
            if (owned.get("phase") != "completed" or git(integration, "rev-parse", "HEAD") != commit
                    or git(integration, "status", "--porcelain", "--untracked-files=all")
                    or any(not path_allowed(row["path"], spec.allowed_paths) for row in initialization["merge"]["conflicts"])):
                raise StateConflict("Historical merged initialization lost its baseline or exact repair scope")
        if digest(parse_plan(candidates.store.get(spec.run, "plan")).model_dump()) != captured["plan_hash"]:
            raise StateConflict("Historical initialization plan changed after capture")
        with candidates.store.connect() as db:
            for key, expected in captured["wire_bindings"].items():
                # The task consumer may advance its own record after reserving
                # the new author; the original bytes remain in the observation.
                if key.startswith("develop/task/"):
                    wire = candidates.store.checkpoint_wire_bytes_db(db, spec.run, key)
                    if wire is None:
                        raise StateConflict("Historical task consumer disappeared")
                    if digest(wire) != expected:
                        consumer = candidates.store.checkpoint_get_db(db, spec.run, key)
                        if (consumer.get("baseline_initialization") != initialization
                                or consumer.get("recovery_permit") != initialization["permit"]):
                            raise StateConflict("Historical task consumer no longer owns this initialization")
                    continue
                wire = candidates.store.checkpoint_wire_bytes_db(db, spec.run, key)
                if wire is None or digest(wire) != expected:
                    raise StateConflict("Historical operation or dispatched permit changed before initialization")
        work = Path(captured["workspace"])
        if captured.get("retained_source"):
            retained = captured["retained_source"]
            old = Path(retained["workspace"])
            entries = collect(old, sensitive_paths=initialization["sensitive_paths"],
                expected_root=retained["root_identity"], legacy_git_marker=retained["git_marker"])
            if (_shape(entries) != _shape(retained["entries"]) or git(old, "rev-parse", "HEAD") != retained["head"]
                    or tree_hash(old) != retained["source_hash"]):
                raise StateConflict("Historical inspected source changed before direct-author continuation")
        observed = collect(work, sensitive_paths=initialization["sensitive_paths"],
            expected_root=captured["root_identity"], legacy_git_marker=captured["git_marker"])
        if _shape(observed) != _shape(captured["entries"]):
            raise StateConflict("Historical source no longer matches its complete captured observation")
        if tree_hash(work) != captured["source_hash"] or git(work, "rev-parse", "HEAD") != captured["head"]:
            raise StateConflict("Historical source changed after its capture")
        return initialization["tree"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict("Historical initialization evidence is missing or corrupt") from exc


def resolve_executable(store, ref, executable):
    """Resolve a historical logical script path to this candidate's actual bytes."""
    from .candidate_workspace import CandidateWorkspace, canonical
    candidates = CandidateWorkspace(store, None)
    data = candidates.record(ref)
    origin = data.get("legacy_origin")
    if not origin:
        return executable
    captured = candidates.artifacts.json(origin)
    original = Path(captured["workspace"])
    path = Path(executable)
    if not path.is_absolute() or not path.is_relative_to(original):
        return executable
    relative = path.relative_to(original).as_posix()
    canonical(relative)
    if (store.get(ref.run, "legacy-source-capture/" + origin["hash"], {}).get("receipt") != origin
            or captured["entries"].get(relative, {}).get("kind") != "file"):
        raise StateConflict("Historical executable has no owned source-path binding")
    current = candidates.verify_seal(ref, ref.seal).entries.get(relative, {})
    target = Path(ref.source) / relative
    if current.get("kind") != "file" or target.resolve() != target:
        raise StateConflict("Historical executable cannot resolve to the current candidate source")
    return str(target)
