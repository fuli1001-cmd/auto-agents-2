"""Actual historical source capture; no new author or invented acceptance."""
from pathlib import Path

import pytest
from test_recovery_contracts import failure
from test_recovery_policy import ready

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import AA2Error
from auto_agents_2.legacy_source import capture_task, task_initialization
from auto_agents_2.models import Change, ImplementationResult
from auto_agents_2.recovery import RecoveryDecision
from auto_agents_2.state_codec import checkpoint_wire_bytes_db
from auto_agents_2.util import digest
from auto_agents_2.workspace import git, tree_hash


async def retained(tmp_path, *, excluded_scope=()):
    engine, rid, integration, plan, _ = ready(tmp_path)
    task = plan.tasks[2]
    task.allowed_paths += ["retained.bin", "tool.sh", "note.txt"]
    task.allowed_paths = [path for path in task.allowed_paths if path not in excluded_scope]
    engine.store.checkpoint(rid, "plan", plan.model_dump())
    (integration / ".gitignore").write_text("*.bin\n")
    base = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/legacy-base", "fixture accepted base")
    work = engine.workspaces.allocate(rid, "T3-p0", base)
    engine.resources.register(work, "worktree", rid)
    (work / "part3.py").write_text("retained = True\n")
    (work / "retained.bin").write_bytes(b"\x00\xfflegacy")
    (work / "tool.sh").write_text("#!/bin/sh\nexit 0\n")
    (work / "tool.sh").chmod(0o755)
    (work / "note.txt").write_text("Untracked unfinished work\n")
    proposal = ImplementationResult(summary="Historical applied proposal",
        changes=[Change(path="part3.py", content="retained = True\n")]).model_dump()
    key = "develop/task/" + task.id
    old = {"phase": "rejected", "workspace": str(work), "source_hash": tree_hash(work), "implementation": proposal}
    engine.store.checkpoints(rid, {key: old, "invocation/" + key: {"identity": "historical-operation", "result": proposal},
                                  "rounds/" + task.id: {"round": 7, "stalled": 2}})
    problem = failure(kind="proposal", evidence={"task": task.model_dump(),
        "candidate_error": "Historical controller rejection requires another scoped implementation attempt"})
    engine.recovery.submit(rid, problem)
    active = engine.store.get(rid, "recovery/active")
    selected = RecoveryDecision(failure_id=problem.id, action="repair", task_ids=[task.id], budget_owner=task.id,
        reason="Repair retained source", evidence_refs=problem.evidence_refs)
    _, permit = await engine.recovery_policy.authorize(rid, problem, active, work, plan, selected,
        operation="legacy-source-fixture", candidates={"repair": selected}, force_decision=True)
    active.update(permit=permit, decision=selected.model_dump())
    engine.store.checkpoints(rid, engine.recovery_policy.dispatch_updates(rid, active, [task.id]))
    old["recovery_permit"] = permit
    engine.store.checkpoint(rid, key, old)
    return engine, rid, task, plan, old


@pytest.mark.parametrize("changed_source", [False, True])
async def test_terminal_legacy_repair_needs_new_decision_before_capture(tmp_path, monkeypatch, changed_source):
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.recovery import RecoveryNeeded

    engine, rid, task, plan, saved = await retained(tmp_path)
    engine.recovery_policy.task_outcome(rid, saved, task.id, {"status": "failed", "kind": "proposal"})
    permit = engine.store.get(rid, saved["recovery_permit"])
    assert permit["phase"] == "completed"
    work = Path(saved["workspace"])
    if changed_source:
        (work / "note.txt").write_text("Concurrent user source must survive\n")
    with engine.store.connect() as db:
        before = {key: value for key, value in engine.store.checkpoint_rows_db(db, rid, iterate_all=True)}
    calls = list(engine.agent.calls)
    def no_capture(*args, **kwargs):
        pytest.fail("A terminal permit cannot start a new author input capture")
    monkeypatch.setattr("auto_agents_2.legacy_source.task_initialization", no_capture)
    base = git(work, "rev-parse", "HEAD")
    if changed_source:
        with pytest.raises(StateConflict, match="historical source changed"):
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert (work / "note.txt").read_text() == "Concurrent user source must survive\n"
    else:
        with pytest.raises(RecoveryNeeded) as caught:
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert caught.value.failure.task_id == task.id
        assert caught.value.failure.evidence_refs == ["develop/task/" + task.id]
    with engine.store.connect() as db:
        assert {key: value for key, value in engine.store.checkpoint_rows_db(db, rid, iterate_all=True)} == before
    assert engine.agent.calls == calls
    assert not engine.store.get(rid, "develop/task/" + task.id).get("candidate")


@pytest.mark.parametrize("damage", [None, "source", "permit", "process", "runtime", "symlink", "protocol", "mode", "record"])
async def test_legacy_capture_preserves_actual_files_wire_bytes_and_counters(tmp_path, damage):
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    if damage == "source":
        (work / "note.txt").write_text("Preserve concurrent edit\n")
    elif damage == "permit":
        grant = engine.store.get(rid, saved["recovery_permit"])
        grant["outcome"]["tasks"][task.id] = {"status": "completed"}
        engine.store.checkpoint(rid, saved["recovery_permit"], grant)
    elif damage == "process":
        (engine.store.root / "processes").mkdir(exist_ok=True)
        (engine.store.root / "processes/unknown.json").write_text('{"status":"starting"}')
    elif damage == "runtime":
        (work / "node_modules").mkdir()
    elif damage == "symlink":
        (work / "unknown-link").symlink_to("/EXAMPLE_UNREADABLE_SECRET")
        saved["source_hash"] = tree_hash(work)
        grant = engine.store.get(rid, saved["recovery_permit"])
        grant["source_hash"] = saved["source_hash"]
        engine.store.checkpoint(rid, saved["recovery_permit"], grant)
        engine.store.checkpoint(rid, "develop/task/" + task.id, saved)
    elif damage == "protocol":
        saved["output_protocol"] = "workspace-files-v1"
    elif damage == "mode":
        (work / "note.txt").chmod(0o640)
    elif damage == "record":
        saved["feedback"] = {"unpersisted": True}
    keys = ["develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id]
    with engine.store.connect() as db:
        wires = {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    index = Path(git(work, "rev-parse", "--absolute-git-dir")) / "index"
    before = index.read_bytes(), git(work, "rev-parse", "HEAD"), git(work, "show-ref")
    calls = list(engine.agent.calls)
    if damage:
        with pytest.raises(AA2Error):
            capture_task(engine, rid, task, plan, saved)
    else:
        ref = capture_task(engine, rid, task, plan, saved)
        receipt = engine.artifacts.json(ref)
        assert receipt["kind"] == "unaccepted_legacy_task_source"
        assert ".git" not in receipt["entries"]
        assert engine.artifacts.bytes(receipt["entries"]["retained.bin"]["object"]) == b"\x00\xfflegacy"
        assert receipt["entries"]["tool.sh"]["mode"] == 0o755
        assert receipt["entries"]["note.txt"]["kind"] == "file"
        assert capture_task(engine, rid, task, plan, saved) == ref
        for key, original in receipt["original_wires"].items():
            assert engine.artifacts.bytes(original) == wires[key]
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys} == wires
    assert before == (index.read_bytes(), git(work, "rev-parse", "HEAD"), git(work, "show-ref"))
    assert engine.agent.calls == calls
    assert not engine.store.get(rid, "develop/task/" + task.id).get("candidate")


async def test_capture_cannot_bind_a_head_changed_during_enumeration(tmp_path, monkeypatch):
    engine, rid, task, plan, saved = await retained(tmp_path)
    from auto_agents_2 import legacy_source
    original = legacy_source.collect
    def concurrent_commit(*args, **kwargs):
        entries = original(*args, **kwargs)
        git(Path(saved["workspace"]), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-qm", "Concurrent user commit")
        return entries
    monkeypatch.setattr(legacy_source, "collect", concurrent_commit)
    with pytest.raises(AA2Error, match="changed during"):
        capture_task(engine, rid, task, plan, saved)
    assert git(Path(saved["workspace"]), "log", "-1", "--format=%s") == "Concurrent user commit"
    assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}


@pytest.mark.parametrize("empty", ["empty", "parent/nested/empty"])
async def test_legacy_empty_directories_are_retained_and_refused_before_initialization(tmp_path, empty):
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    (work / empty).mkdir(parents=True)
    keys = ["develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id]
    with engine.store.connect() as db:
        before = {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    observation = engine.artifacts.json(capture_task(engine, rid, task, plan, saved))
    assert observation["entries"][empty] == {"kind": "directory", "mode": 0o755}
    with pytest.raises(AA2Error, match="empty directories"):
        task_initialization(engine, rid, task, plan, saved, git(work, "rev-parse", "HEAD"))
    assert (work / empty).is_dir() and not list((work / empty).iterdir())
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys} == before
        assert not engine.store.checkpoint_rows_db(db, rid, prefix="legacy-source-initialization/")


@pytest.mark.parametrize("damaged", [False, True])
async def test_historical_initialization_input_seal_matches_every_captured_entry(tmp_path, monkeypatch, damaged):
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    base = git(work, "rev-parse", "HEAD")
    init = task_initialization(engine, rid, task, plan, saved, base)
    captured = engine.artifacts.json(init["observation"])
    spec = CandidateSpec(run=rid, operation="develop/task/" + task.id, stage="implement", purpose="task_repair",
        task=task.id, origin=task.origin_id or task.id, generation=8, allowed_paths=task.allowed_paths,
        permits=[saved["recovery_permit"]], sensitive_paths=engine.config.load().sensitive_paths,
        contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())})
    service = engine.authoring.candidates
    keys = ["develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id]
    with engine.store.connect() as db:
        before = {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    if damaged:
        from auto_agents_2 import candidate_workspace
        original = candidate_workspace.collect
        def incomplete_input(source, *args, **kwargs):
            entries = original(source, *args, **kwargs)
            if source != work:
                entries.pop("retained.bin", None)
            return entries
        monkeypatch.setattr(candidate_workspace, "collect", incomplete_input)
        with pytest.raises(AA2Error, match="complete captured source"):
            service.create(spec, base, initialization=init)
    else:
        ref = service.create(spec, base, initialization=init)
        seal = engine.artifacts.json(ref.seal)
        assert seal["entries"] == captured["entries"]
        assert service.record(ref)["legacy_origin"] == init["observation"]
        assert service.record(ref)["baseline"]["commit"] == base
        assert {row["path"] for row in seal["delta"]} >= {"part3.py", "retained.bin", "tool.sh", "note.txt"}
        assert not service.record(ref).get("writer") and not service.record(ref).get("acceptance")
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys} == before


@pytest.mark.parametrize("drift", ["nested_empty", "file_mode", "root_mode", "root_identity", "git_marker"])
async def test_initialization_rechecks_complete_old_scene_after_receipt(tmp_path, drift):
    import shutil

    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    base = git(work, "rev-parse", "HEAD")
    init = task_initialization(engine, rid, task, plan, saved, base)
    keys = ["develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id]
    with engine.store.connect() as db:
        before = {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys}
    if drift == "nested_empty":
        (work / "new/nested/empty").mkdir(parents=True)
    elif drift == "file_mode":
        (work / "note.txt").chmod(0o640)
    elif drift == "root_mode":
        work.chmod(0o700)
    elif drift == "root_identity":
        previous = work.with_name(work.name + "-preserved")
        work.rename(previous)
        shutil.copytree(previous, work)
    else:
        (work / ".git").chmod(0o600)
    # These cases can retain the old legacy content/executable-only hash.
    assert tree_hash(work) == saved["source_hash"]
    assert git(work, "rev-parse", "HEAD") == base
    user_root = work.stat()
    user_mode = (work / "note.txt").stat().st_mode
    spec = CandidateSpec(run=rid, operation="develop/task/" + task.id, stage="implement", purpose="task_repair",
        task=task.id, origin=task.origin_id or task.id, generation=8, allowed_paths=task.allowed_paths,
        permits=[saved["recovery_permit"]], sensitive_paths=engine.config.load().sensitive_paths,
        contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())})
    with pytest.raises(AA2Error):
        engine.authoring.candidates.create(spec, base, initialization=init)
    assert (work.stat().st_dev, work.stat().st_ino, work.stat().st_mode) == (user_root.st_dev, user_root.st_ino, user_root.st_mode)
    assert (work / "note.txt").stat().st_mode == user_mode
    if drift == "nested_empty":
        assert (work / "new/nested/empty").is_dir()
    if drift == "root_identity":
        assert previous.is_dir()
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in keys} == before
        assert not engine.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")


@pytest.mark.parametrize("fault", [None, "after_author", "late_empty", "forged_tree", "plan", "before_writer_drift", "before_writer_process", "advanced_base", "advanced_conflict", "advanced_after_init"])
async def test_historical_new_author_edits_preserved_source_without_legacy_apply(tmp_path, monkeypatch, fault):
    import asyncio

    from auto_agents_2.models import ImplementationMetadata
    from auto_agents_2.sandbox import SandboxRunner
    engine, rid, task, plan, saved = await retained(tmp_path)
    old = Path(saved["workspace"])
    base = git(old, "rev-parse", "HEAD")
    advanced = fault in {"advanced_base", "advanced_conflict", "advanced_after_init"}
    if advanced:
        integration = engine.store.root / "worktrees" / rid / "integration"
        dependency = "part3.py" if fault == "advanced_conflict" else "dependency.py"
        (integration / dependency).write_text("accepted_dependency = 42\n")
        base = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/advanced-fixture", "accepted dependency advance")
    original_files = {path.relative_to(old).as_posix(): path.read_bytes() for path in old.rglob("*") if path.is_file()}
    with engine.store.connect() as db:
        old_wire = checkpoint_wire_bytes_db(db, rid, "develop/task/" + task.id)
        invocation_wire = checkpoint_wire_bytes_db(db, rid, "invocation/develop/task/" + task.id)
    engine.sandbox = SandboxRunner(engine.store.root)
    engine.verifier.sandbox = engine.sandbox
    engine.authoring.agent.sandbox = engine.sandbox
    invoke = engine.agent.invoke
    authored = []
    async def direct(stage, context, schema, workspace, run, operation, fresh=False, *, access=None):
        if stage == "implement":
            assert schema is ImplementationMetadata and access.mode == "candidate_write"
            assert access.purpose == "task_repair" and workspace != old
            if fault == "advanced_conflict":
                assert "<<<<<<<" in (workspace / "part3.py").read_text()
                assert "accepted_dependency = 42" in (workspace / "part3.py").read_text()
                assert "retained = True" in (workspace / "part3.py").read_text()
            else:
                assert (workspace / "part3.py").read_text() == "retained = True\n"
            assert (workspace / "retained.bin").read_bytes() == b"\x00\xfflegacy"
            assert (workspace / "tool.sh").stat().st_mode & 0o777 == 0o755
            if advanced and fault != "advanced_conflict":
                assert (workspace / "dependency.py").read_text() == "accepted_dependency = 42\n"
            assert context["feedback"]["retained_legacy_source"]["observation"]
            authored.append(str(workspace))
            (workspace / "part3.py").write_text("retained = True\nvalue = 3\n" + (
                "accepted_dependency = 42\n" if fault == "advanced_conflict" else ""))
            (workspace / "tests").mkdir()
            (workspace / "tests/test_3.py").write_text("from part3 import value, retained\ndef test_three(): assert retained and value == 3\n")
            writer = engine.authoring.candidates.record(access.candidate)["writer"]
            engine.store.checkpoint(run, "candidate-cleanup/" + writer["attempt"], {
                "version": 1, "status": "cleaned", "attempt": writer["attempt"], "lease": access.lease,
                "supervisor": "controlled-direct-legacy-handoff-fixture"})
            return ImplementationMetadata(summary="Preserved old actual work and completed the scoped repair")
        return await invoke(stage, context, schema, workspace, run, operation, fresh, access=access)
    monkeypatch.setattr(engine.agent, "invoke", direct)
    def forbidden(*args, **kwargs):
        raise AssertionError("A new author must not apply old or new JSON files")
    monkeypatch.setattr("auto_agents_2.engine.apply_prepared", forbidden)
    monkeypatch.setattr(engine, "_legacy_task", forbidden)
    from auto_agents_2 import legacy_source
    initialize = legacy_source.task_initialization
    checkpoint = engine.store.checkpoint
    def changed_input(*args, **kwargs):
        value = initialize(*args, **kwargs)
        if fault == "late_empty":
            (old / "user/nested/empty").mkdir(parents=True)
        elif fault == "forged_tree":
            value["tree"] = "0" * 40
        elif fault == "plan":
            current = engine.store.get(rid, "plan")
            current["summary"] = "Concurrent plan change"
            engine.store.checkpoint(rid, "plan", current)
        return value
    def interrupted(run, key, value):
        if fault == "after_author" and key == "develop/task/" + task.id and value.get("phase") == "sealed":
            raise asyncio.CancelledError()
        if (fault == "advanced_after_init" and key == "develop/task/" + task.id
                and value.get("baseline_initialization") and not value.get("output_protocol")):
            checkpoint(run, key, value)
            raise asyncio.CancelledError()
        return checkpoint(run, key, value)
    monkeypatch.setattr(legacy_source, "task_initialization", changed_input)
    monkeypatch.setattr(engine.store, "checkpoint", interrupted)
    if fault == "advanced_after_init":
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert not authored and engine.store.get(rid, "rounds/" + task.id)["round"] == 7
        monkeypatch.setattr(engine.store, "checkpoint", checkpoint)
        monkeypatch.setattr(legacy_source, "task_initialization", lambda *a, **k: pytest.fail("completed initialization recaptured"))
    if fault in {"before_writer_drift", "before_writer_process"}:
        begin = engine.authoring.candidates.begin_write
        def reserved(*args, **kwargs):
            raise asyncio.CancelledError()
        monkeypatch.setattr(engine.authoring.candidates, "begin_write", reserved)
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert not authored and engine.store.get(rid, "rounds/" + task.id)["round"] == 8
        if fault == "before_writer_drift":
            (old / "after-reservation/nested/empty").mkdir(parents=True)
        else:
            directory = engine.store.root / "processes"
            directory.mkdir(exist_ok=True)
            unknown = directory / "late-unknown.json"
            raw = b'{"version":3,"status":"starting","pid":2147483647}\n'
            unknown.write_bytes(raw)
            def no_pid_inference(*args, **kwargs):
                raise AssertionError("Missing PID cannot establish cleanup")
            monkeypatch.setattr("auto_agents_2.sandbox.process_start", no_pid_inference)
        monkeypatch.setattr(engine.authoring.candidates, "begin_write", begin)
        for _ in range(2):
            with pytest.raises(AA2Error, match="complete captured observation|process cleanup"):
                await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert not authored and engine.store.get(rid, "rounds/" + task.id)["round"] == 8
        if fault == "before_writer_drift":
            assert (old / "after-reservation/nested/empty").is_dir()
        else:
            assert unknown.read_bytes() == raw
        with engine.store.connect() as db:
            records = engine.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
        assert len(records) == 1 and records[0][1]["status"] == "PREPARED" and not records[0][1].get("writer")
        return
    if fault in {"late_empty", "forged_tree", "plan"}:
        with pytest.raises(AA2Error):
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert not authored and engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
        with engine.store.connect() as db:
            assert checkpoint_wire_bytes_db(db, rid, "develop/task/" + task.id) == old_wire
            assert checkpoint_wire_bytes_db(db, rid, "invocation/develop/task/" + task.id) == invocation_wire
        if fault == "late_empty":
            assert (old / "user/nested/empty").is_dir()
        return
    if fault == "after_author":
        with pytest.raises(asyncio.CancelledError):
            await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
        assert len(authored) == 1 and engine.store.get(rid, "rounds/" + task.id)["round"] == 8
        monkeypatch.setattr(engine.store, "checkpoint", checkpoint)
    commit = await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")})
    result = engine.store.get(rid, "develop/task/" + task.id)
    assert result["output_protocol"] == "workspace-files-v1" and result["commit"] == commit
    assert authored == [result["workspace"]] and result["checks"][0]["tests"] == 1
    assert engine.store.get(rid, "rounds/" + task.id)["round"] == 8
    init = result["baseline_initialization"]
    captured = engine.artifacts.json(init["observation"])
    assert engine.artifacts.bytes(captured["original_wires"]["develop/task/" + task.id]) == old_wire
    with engine.store.connect() as db:
        assert checkpoint_wire_bytes_db(db, rid, "invocation/develop/task/" + task.id) == invocation_wire
    assert original_files == {path.relative_to(old).as_posix(): path.read_bytes() for path in old.rglob("*") if path.is_file()}
    assert git(engine.project, "show", commit + ":note.txt") == "Untracked unfinished work"
    assert git(engine.project, "show", commit + ":retained.bin").encode(errors="surrogateescape") == b"\x00\xfflegacy"
    if advanced:
        assert "accepted_dependency = 42" in git(engine.project, "show", commit + ":" + dependency)
    assert await engine._task(rid, task, base, plan, {"specification": engine.store.get(rid, "clarify")}) == commit
    assert len(authored) == 1 and engine.store.get(rid, "rounds/" + task.id)["round"] == 8


@pytest.mark.parametrize("conflict", [False, True])
async def test_legacy_private_baseline_merge_preserves_old_source_index_refs_and_wires(tmp_path, conflict):
    from auto_agents_2.candidate_workspace import _shape, collect
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    integration = engine.store.root / "worktrees" / rid / "integration"
    path = "part3.py" if conflict else "dependency.py"
    (integration / path).write_text("accepted_dependency = 42\n")
    incoming = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/advanced-fixture", "accepted dependency advance")
    old_head = git(work, "rev-parse", "HEAD")
    before = collect(work, legacy_git_marker=engine.artifacts.json(capture_task(engine, rid, task, plan, saved))["git_marker"])
    index = Path(git(engine.project, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    index_bytes = index.read_bytes() if index.exists() else None
    refs = git(engine.project, "show-ref")
    with engine.store.connect() as db:
        wires = {key: checkpoint_wire_bytes_db(db, rid, key) for key in (
            "develop/task/" + task.id, "invocation/develop/task/" + task.id, saved["recovery_permit"], "rounds/" + task.id)}
    initialization = task_initialization(engine, rid, task, plan, saved, incoming)
    assert bool(initialization["merge"]["conflicts"]) == conflict
    assert initialization["version"] == 2
    assert task_initialization(engine, rid, task, plan, saved, incoming) == initialization
    spec = CandidateSpec(run=rid, operation="develop/task/" + task.id, stage="implement", purpose="task_repair",
        task=task.id, origin=task.origin_id or task.id, generation=8, allowed_paths=task.allowed_paths,
        permits=[saved["recovery_permit"]], sensitive_paths=engine.config.load().sensitive_paths,
        contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())})
    ref = engine.authoring.candidates.create(spec, incoming, initialization=initialization)
    source = Path(ref.source)
    assert (source / "retained.bin").read_bytes() == b"\x00\xfflegacy"
    assert (source / "tool.sh").stat().st_mode & 0o777 == 0o755
    assert (source / path).read_text().count("accepted_dependency = 42") == 1
    if conflict:
        assert "<<<<<<<" in (source / path).read_text() and "retained = True" in (source / path).read_text()
    else:
        assert (source / "part3.py").read_text() == "retained = True\n"
    assert git(work, "rev-parse", "HEAD") == old_head
    assert _shape(collect(work, legacy_git_marker=engine.artifacts.json(initialization["observation"])["git_marker"])) == _shape(before)
    assert git(engine.project, "show-ref") == refs
    assert (index.read_bytes() if index.exists() else None) == index_bytes
    with engine.store.connect() as db:
        assert {key: checkpoint_wire_bytes_db(db, rid, key) for key in wires} == wires
    assert not engine.authoring.candidates.record(ref).get("writer")


@pytest.mark.parametrize("fault", ["after_merge", "after_receipt", "old_source", "incoming", "permit"])
async def test_advanced_legacy_initialization_preserves_unknown_merge_and_rejects_drift(tmp_path, monkeypatch, fault):
    import asyncio

    from auto_agents_2 import private_merge
    engine, rid, task, plan, saved = await retained(tmp_path)
    old = Path(saved["workspace"])
    integration = engine.store.root / "worktrees" / rid / "integration"
    (integration / "dependency.py").write_text("accepted_dependency = 42\n")
    incoming = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/advanced-fixture", "accepted dependency advance")
    count = []
    merge = private_merge.merge_trees
    def interrupted_merge(*args, **kwargs):
        result = merge(*args, **kwargs)
        count.append(True)
        if fault == "after_merge":
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(private_merge, "merge_trees", interrupted_merge)
    put = engine.artifacts.put
    def interrupted_receipt(value, kind="document"):
        result = put(value, kind)
        if fault == "after_receipt" and kind == "legacy_source_initialization":
            raise asyncio.CancelledError()
        return result
    monkeypatch.setattr(engine.artifacts, "put", interrupted_receipt)
    if fault in {"after_merge", "after_receipt"}:
        with pytest.raises(asyncio.CancelledError):
            task_initialization(engine, rid, task, plan, saved, incoming)
        for _ in range(2):
            with pytest.raises(AA2Error, match="outcome unknown"):
                task_initialization(engine, rid, task, plan, saved, incoming)
        assert count == [True]
    else:
        init = task_initialization(engine, rid, task, plan, saved, incoming)
        if fault == "old_source":
            (old / "user/nested/empty").mkdir(parents=True)
        elif fault == "incoming":
            (integration / "dependency.py").write_text("concurrent accepted-source edit")
        else:
            grant = engine.store.get(rid, saved["recovery_permit"])
            engine.store.checkpoint(rid, saved["recovery_permit"], {**grant, "phase": "completed"})
        spec = CandidateSpec(run=rid, operation="develop/task/" + task.id, stage="implement", purpose="task_repair",
            task=task.id, origin=task.origin_id or task.id, generation=8, allowed_paths=task.allowed_paths,
            permits=[saved["recovery_permit"]], sensitive_paths=engine.config.load().sensitive_paths,
            contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())})
        with pytest.raises(AA2Error):
            engine.authoring.candidates.create(spec, incoming, initialization=init)
        if fault == "old_source":
            assert (old / "user/nested/empty").is_dir()
        if fault == "incoming":
            assert (integration / "dependency.py").read_text() == "concurrent accepted-source edit"
    assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
    assert engine.store.get(rid, "develop/task/" + task.id) == saved
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")


async def test_advanced_legacy_conflict_outside_scope_stays_rejected_on_reentry(tmp_path):
    engine, rid, task, plan, saved = await retained(tmp_path, excluded_scope=("note.txt",))
    old = Path(saved["workspace"])
    integration = engine.store.root / "worktrees" / rid / "integration"
    (integration / "note.txt").write_text("Accepted dependency-owned note\n")
    incoming = engine.workspaces.checkpoint(integration, f"refs/aa2/{rid}/advanced-fixture", "accepted dependency advance")
    index = Path(git(old, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    before_index = index.read_bytes()
    for _ in range(2):
        with pytest.raises(AA2Error, match="outside the existing repair scope"):
            task_initialization(engine, rid, task, plan, saved, incoming)
    assert (old / "note.txt").read_text() == "Untracked unfinished work\n"
    assert (integration / "note.txt").read_text() == "Accepted dependency-owned note\n"
    assert index.read_bytes() == before_index
    assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
    assert engine.store.get(rid, "develop/task/" + task.id) == saved
    with engine.store.connect() as db:
        assert not engine.store.checkpoint_rows_db(db, rid, prefix="workspace-candidate/")
        records = engine.store.checkpoint_rows_db(db, rid, prefix="legacy-source-initialization/")
    assert len(records) == 1 and records[0][1]["phase"] == "completed"
    receipt = engine.artifacts.json(records[0][1]["receipt"])
    assert {row["path"] for row in receipt["merge"]["conflicts"]} == {"note.txt"}


async def test_legacy_initialization_waits_for_real_owned_process_cleanup(tmp_path):
    import sys

    from auto_agents_2.managed_process import spawn_managed
    engine, rid, task, plan, saved = await retained(tmp_path)
    work = Path(saved["workspace"])
    base = git(work, "rev-parse", "HEAD")
    init = task_initialization(engine, rid, task, plan, saved, base)
    spec = CandidateSpec(run=rid, operation="develop/task/" + task.id, stage="implement", purpose="task_repair",
        task=task.id, origin=task.origin_id or task.id, generation=8, allowed_paths=task.allowed_paths,
        permits=[saved["recovery_permit"]], sensitive_paths=engine.config.load().sensitive_paths,
        contracts={"task": digest(task.model_dump()), "plan": digest(plan.model_dump())})
    scratch = engine.store.root / "controlled-process"
    scratch.mkdir()
    process = await spawn_managed([sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                                  scratch, {"PATH": str(Path(sys.executable).parent)}, engine.store.root, [scratch])
    record = process.record
    raw = record.read_bytes()
    try:
        for _ in range(2):
            with pytest.raises(AA2Error, match="process cleanup"):
                engine.authoring.candidates.create(spec, base, initialization=init)
        assert record.read_bytes() == raw
        assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
    finally:
        await engine.sandbox.stop(process)
    assert process.cleanup_confirmed and not record.exists()
    ref = engine.authoring.candidates.create(spec, base, initialization=init)
    assert engine.authoring.candidates.record(ref)["status"] == "PREPARED"
    assert not engine.authoring.candidates.record(ref).get("writer")
    assert engine.store.get(rid, "rounds/" + task.id) == {"round": 7, "stalled": 2}
