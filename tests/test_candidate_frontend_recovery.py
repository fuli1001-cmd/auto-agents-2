"""Native Playwright recovery admission uses recorded facts and real Store transactions."""
import asyncio
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from test_candidate_intake import setup
from test_installation_provenance import fake_installer
from typer.testing import CliRunner

from auto_agents_2 import candidate_frontend_recovery as recovery
from auto_agents_2.browser_cache import driver_identity
from auto_agents_2.candidate_frontend_recovery import OWNER, QUEUE, RESERVATIONS, WAIT, prepare, recover
from auto_agents_2.candidate_workspace import CandidateRef, execution_path
from auto_agents_2.cli import app
from auto_agents_2.environment import Environment, EnvironmentManager
from auto_agents_2.errors import (
    AA2Error,
    BusyProject,
    EnvironmentCommandError,
    PolicyViolation,
    RetryableInfrastructureError,
    ToolchainUnavailable,
)
from auto_agents_2.faults import StateConflict, known_exception
from auto_agents_2.installation_evidence import REPORT
from auto_agents_2.installation_failure import command_failure
from auto_agents_2.models import IntakeMetadata
from auto_agents_2.research_acquisition import WAIT as RESEARCH_WAIT
from auto_agents_2.resources import ResourceManager
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.shared_cache import SharedCache, manifest_tree
from auto_agents_2.store import Store
from auto_agents_2.util import digest, file_lock, write_json

NPM = """#!/bin/sh
set -eu
test "$1 $2" = 'ci --offline'
test "$PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD" = 1
mkdir -p node_modules/playwright node_modules/playwright-core
mkdir -p node_modules/fixture-leaf/.cache
printf '%s' '{"main":".cache/index.js"}' > node_modules/fixture-leaf/package.json
printf '%s' 'module.exports = 7;' > node_modules/fixture-leaf/.cache/index.js
printf '%s' 'installed driver' > node_modules/playwright/cli.js
printf '%s' '{"version":"1.60.0"}' > node_modules/playwright-core/package.json
printf '%s' '{"browsers":[]}' > node_modules/playwright-core/browsers.json
readlink /proc/self/ns/net > node_modules/npm-network
if [ "${AA2_FIXTURE_WAIT:-}" = 1 ]; then sleep 60; fi
"""


NODE = """#!/bin/sh
set -eu
test "$1" = '-e'
test "$PLAYWRIGHT_BROWSERS_PATH" = 0
test "$3 $4" = 'chromium firefox'
test "${AA2_FIXTURE_PROOF_FAIL:-}" != 1
test "$(cat node_modules/playwright/cli.js)" = 'installed driver'
for family in "$3" "$4"; do
    test "$(node_modules/playwright-core/.local-browsers/$family-1/browser)" = 'fixture browser'
done
printf 'AA2 frontend browser proof complete\\n'
"""


def executable(path, script):
    path.write_text(script)
    path.chmod(0o755)


@pytest.fixture
async def waiting(tmp_path, monkeypatch):
    engine, rid, work, context, _ = setup(tmp_path, satisfied=True)
    manager, store, _ = fake_installer(tmp_path, monkeypatch)
    engine.environments = manager
    cfg = engine.config.load().model_dump(mode="json")
    cfg["environment"]["playwright_browsers"] = ["chromium", "firefox"]
    cfg["shared_cache"] = {"enabled": True, "root": str(tmp_path.parent / (tmp_path.name + "-cache"))}
    write_json(engine.config.path, cfg)
    SharedCache(engine.config).initialize()
    cfg["shared_cache"]["enabled"] = False
    write_json(engine.config.path, cfg)
    (store.root / "cache/npm").mkdir(parents=True)
    store.update(rid, stage="clarify")
    node_root = work / "frontend"
    node_root.mkdir()
    (node_root / "package.json").write_text('{"devDependencies":{"playwright":"1.60.0"}}')
    (node_root / "package-lock.json").write_text('{"lockfileVersion":3,"packages":{}}')
    (work / "requirements.txt").write_text("app==1.0\n")
    command = manager._command

    async def fixture_command(argv, cwd, *args, **kwargs):
        if str(argv[1]).endswith("/node_modules/playwright/cli.js"):
            raise RetryableInfrastructureError("Dependency preparation timed out", evidence=command_failure(
                argv, cwd, outcome="timed_out", classification="transient_transport", capture_status="incomplete"))
        result = await command(argv, cwd, *args, **kwargs)
        if "create" in argv:
            prefix = Path(argv[argv.index("-p") + 1])
            executable(prefix / "bin/node", NODE)
            executable(prefix / "bin/npm", NPM)
            metadata = {"prefix": str(prefix), "runtime": {"python": "3.13.0", "platform": "linux", "machine": "x86_64"},
                "packages": [{"name": "app", "version": "1.0", "requires_python": "", "requires_dist": ["leaf>=2"],
                              "provides_extra": []}]}
            executable(prefix / "bin/python", "#!/bin/sh\n"
                f'if [ "$1" != -I ]; then exec {shlex.quote(sys.executable)} "$@"; fi\n'
                "cat <<'AA2'\n" + json.dumps(metadata) + "\nAA2\n")
            (prefix / "conda-meta").mkdir()
            write_json(prefix / "conda-meta/python.json", {"name": "python", "version": "3.13.0", "build": "fixture"})
        return result

    async def fixture_install(cwd, environment, *, frozen, completion, **kwargs):
        assert frozen
        cli = execution_path(cwd / "node_modules/playwright/cli.js")
        cli.parent.mkdir(parents=True)
        cli.write_text("fixture retained driver")
        await manager.prepare_node_browsers(cwd, environment)

    monkeypatch.setattr(manager, "_command", fixture_command)
    monkeypatch.setattr(manager, "install_node", fixture_install)
    metadata = await engine._candidate_intake(rid, work, context)
    legacy = {"status": "spent", "owner": "old-conda-question"}
    store.checkpoint(rid, "candidate-environment-prerequisite/old-conda/reservation", legacy)
    with file_lock(store.root / "controller.lock"):
        with pytest.raises(RetryableInfrastructureError) as failure:
            await engine._candidate_intake_review(rid, metadata, context, 0)
        boundary = known_exception(failure.value, store.run(rid)["stage"])
        task = asyncio.create_task(engine._wait_prerequisite(rid, boundary))
        await asyncio.sleep(0)
        question, = store.pending(rid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert store.run(rid)["status"] == "WAITING_USER"

    return engine, store, rid, question


@pytest.fixture
def read_only(monkeypatch):

    async def forbidden(*args, **kwargs):
        pytest.fail("Recovery admission must not run a managed command, installer or stage")

    for name in ("_command", "_prepare", "install_node", "stage_node_cache_only"):
        monkeypatch.setattr(EnvironmentManager, name, forbidden)
    monkeypatch.setattr(ResourceManager, "register", lambda *args, **kwargs: pytest.fail(
        "Recovery admission must not register or renew resources"))


def _cli(command, store, rid, question, *options):
    return CliRunner().invoke(app, [command, "--project", str(store.root.parent), "--run", rid,
                                   "--question", question, *options])


def _reservations(store, rid):
    with store.connect() as db:
        return store.checkpoint_rows_db(db, rid, prefix=RESERVATIONS)


async def test_native_cli_plan_and_unavailable_recovery_preserve_wait_and_preparation(waiting, read_only):
    engine, store, rid, question = waiting
    key = "candidate-environment/" + store.get(rid, OWNER)["candidate"]["id"]
    before = {name: store.get(rid, name) for name in (key, WAIT, OWNER, "prerequisite/" + question["artifact_hash"],
        "candidate-environment-prerequisite/old-conda/reservation")}
    events = store.events(rid)
    result = await asyncio.to_thread(_cli, "plan-frontend-recovery", store, rid, question["id"])
    assert result.exit_code == 0, (result.output, result.exception)
    planned = json.loads(result.output)
    assert planned["status"] == "eligible" and planned["execution_available"] is True
    assert planned["plan"]["wait"] == question["artifact_hash"]
    assert planned["plan"]["kind"] == "playwright_preparation_timeout"
    assert planned["plan"]["browser_families"] == ["chromium", "firefox"]
    assert planned["plan_sha256"] == digest(planned["plan"])
    assert not _reservations(store, rid) and store.events(rid) == events
    refused = await asyncio.to_thread(_cli, "recover-frontend", store, rid, question["id"],
                                      "--expected-sha256", "0" * 64)
    assert refused.exit_code == 2 and not _reservations(store, rid)
    removed = await asyncio.to_thread(_cli, "claim-frontend-recovery", store, rid, question["id"],
                                      "--expected-sha256", planned["plan_sha256"])
    assert removed.exit_code == 2 and not _reservations(store, rid)
    assert store.question(question["id"]) == question and store.run(rid)["status"] == "WAITING_USER"
    assert {name: store.get(rid, name) for name in before} == before
    ref = engine.authoring.candidates.derived_ref(_candidate(store, rid))
    commands = engine._intake_coverage_commands(
        IntakeMetadata.model_validate(before[OWNER]["metadata"]), engine.config.load())
    with pytest.raises(StateConflict, match="unfinished or changed"):
        await engine._candidate_environment(ref, rid, None, {}, coverage_commands=commands)


def _candidate(store, rid):
    return CandidateRef.model_validate(store.get(rid, OWNER)["candidate"])


def _change_observation(store, rid, question, **change):
    wait = store.get(rid, WAIT)
    wait["requirement"]["evidence"].update(change)
    identity = digest([wait["reason_code"], wait["phase"], wait["requirement"]])
    store.checkpoint(rid, WAIT, {**wait, "identity": identity})
    store.supersede_questions(rid, question["key"])
    return store.request(rid, "prerequisite/" + identity + "/0", question["prompt"], identity, question["interaction"])


@pytest.mark.parametrize("damage", [
    "question", "question_artifact", "answered", "stage", "queue", "research_wait", "competing_question", "controller", "process",
    "review", "review_receipt", "commands", "seal", "lock", "backing", "wrong_prefix", "runtime_report", "cwd", "browser_families",
    "npm_ci", "outcome", "exit_code", "capture_status",
])
async def test_inexact_or_tampered_inputs_fail_closed(waiting, damage, read_only):
    _, store, rid, question = waiting
    project = store.root.parent
    wait = store.get(rid, WAIT)
    evidence = wait["requirement"]["evidence"]
    node, cli, *_ = evidence["argv"]
    candidate = _candidate(store, rid)
    if damage == "question":
        question = {**question, "id": "question_other"}
    elif damage == "question_artifact":
        question = store.request(rid, question["key"], question["prompt"], "stale", question["interaction"])
    elif damage == "answered":
        store.answer(question["id"], "y", question["artifact_hash"])
    elif damage == "stage":
        store.update(rid, stage="develop")
    elif damage == "queue":
        store.checkpoint(rid, QUEUE, {"other": {**wait, "identity": "other"}})
    elif damage == "research_wait":
        store.checkpoint(rid, RESEARCH_WAIT, {"id": "other"})
    elif damage == "competing_question":
        store.request(rid, "another-wait", "Another operator decision")
    elif damage == "controller":
        with file_lock(store.root / "controller.lock"):
            with pytest.raises(BusyProject):
                await prepare(project, rid, question["id"])
        return
    elif damage == "process":
        path = store.root / "processes" / "process_fixture.json"
        path.parent.mkdir(exist_ok=True)
        write_json(path, {"version": 3, "status": "starting", "cwd": evidence["cwd"], "paths": [evidence["cwd"]]})
    elif damage == "review":
        owner = store.get(rid, OWNER)
        owner["review"]["approved"] = False
        store.checkpoint(rid, OWNER, owner)
    elif damage == "review_receipt":
        key = "authority/reviews/" + digest(store.get(rid, OWNER)["review"])
        receipt = store.get(rid, key)
        store.checkpoint(rid, key, {**receipt, "owned_candidate": {}})
    elif damage in {"commands", "seal"}:
        key = "candidate-environment/" + candidate.id
        field = "input_seal" if damage == "seal" else "plan_hash"
        store.checkpoint(rid, key, {**store.get(rid, key), field: "stale"})
    elif damage == "lock":
        (Path(evidence["cwd"]) / "package-lock.json").write_text("{}")
    elif damage == "backing":
        Path(cli).unlink()
        Path(cli).symlink_to(Path(node))
    elif damage == "wrong_prefix":
        prefix = Path(node).parent.parent
        other = prefix.with_name(prefix.name + "-other")
        shutil.copytree(prefix, other)
        assert EnvironmentManager.valid(other, EnvironmentManager.installed_identity(prefix))
        question = _change_observation(store, rid, question, argv=[str(other / "bin/node"), *evidence["argv"][1:]])
    elif damage == "runtime_report":
        (Path(node).parent.parent / REPORT).unlink()
    elif damage == "cwd":
        question = _change_observation(store, rid, question, cwd=candidate.source)
    elif damage == "browser_families":
        question = _change_observation(store, rid, question, argv=[node, cli, "install", "firefox", "chromium"])
    elif damage == "npm_ci":
        question = _change_observation(store, rid, question, argv=[str(Path(node).with_name("npm")), "ci"])
    else:
        values = {"outcome": "nonzero_exit", "exit_code": 0, "capture_status": "complete"}
        question = _change_observation(store, rid, question, **{damage: values[damage]})
    with pytest.raises(StateConflict):
        await prepare(project, rid, question["id"])
    assert not _reservations(store, rid)


def approved_cache(waiting, tmp_path, *, source_alias=False):
    engine, store, rid, _ = waiting
    prefix = Path(store.get(rid, WAIT)["requirement"]["evidence"]["argv"][0]).parent.parent
    driver = tmp_path / "driver"
    driver.mkdir()
    (driver / "package.json").write_text('{"version":"1.60.0"}')
    (driver / "browsers.json").write_text('{"browsers":[]}')
    payload = tmp_path / "browser-payload"
    for family in ("chromium", "firefox"):
        component = payload / (family + "-1")
        component.mkdir(parents=True)
        (component / "INSTALLATION_COMPLETE").touch()
        executable(component / "browser", "#!/bin/sh\nprintf 'fixture browser'\n")
    spec = driver_identity(driver, ["chromium", "firefox"], Environment(prefix, "fixture").variables(tmp_path))
    config = engine.config.load().model_dump(mode="json")
    config["shared_cache"]["enabled"] = True
    write_json(engine.config.path, config)
    cache = SharedCache(engine.config)
    consumer = store.root / "browser-bindings/fixture.json"
    provenance = None
    if source_alias:
        original = cache.publish({**spec, "download_configuration_hash": digest(
            {"PLAYWRIGHT_DOWNLOAD_HOST": "https://producer.invalid"})}, payload, consumer, rid)
        provenance = {"version": 2, "spec_key": digest(spec),
                      "download_configuration_hash": spec["download_configuration_hash"], "official_plan": None}
    result = cache.publish(spec, payload, consumer, rid, provenance=provenance)
    if source_alias:
        assert result["reuse"] == "verified-content-v1" and result["object_id"] == original["object_id"]
        assert result["requested_spec_key"] == digest(spec) != result["spec_key"]
    config["shared_cache"]["enabled"] = False
    write_json(engine.config.path, config)
    return result


def recovery_paths(store, rid):
    snapshot = store.frontend_recovery_snapshot(rid)
    argv = snapshot["wait"]["requirement"]["evidence"]["argv"]
    return Path(argv[1]).parents[1], Path(argv[0]).parents[1] / "aa2-ready.json"


def observe_launches(monkeypatch, old):
    launched = []
    real_spawn = SandboxRunner.spawn

    async def spawn(runner, argv, cwd, env, writes, reads, **options):
        if options.get("network") is False:
            is_npm = Path(argv[0]).name == "npm"
            assert options == {"network": False, "discover_git": False}
            assert old not in writes
            if is_npm:
                assert old in reads
                assert argv[1:4] == ["ci", "--offline", "--cache"]
            else:
                assert not ("install" in argv or Path(argv[0]).name == "conda")
            process = await real_spawn(runner, argv, cwd, env, writes, reads, **options)
            launched.append((Path(argv[0]).name, cwd, process))
            return process
        return await real_spawn(runner, argv, cwd, env, writes, reads, **options)

    monkeypatch.setattr(SandboxRunner, "spawn", spawn)
    return launched


@pytest.mark.parametrize("disconnect", [False, True])
async def test_controller_race_and_disconnect_after_real_offline_launch(waiting, monkeypatch, disconnect):
    from auto_agents_2 import environment as module

    _, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    approved = (await prepare(project, rid, qid))["plan_sha256"]
    old, ready = recovery_paths(store, rid)
    old_hash, ready_bytes = digest(manifest_tree(old)), ready.read_bytes()
    launched = observe_launches(monkeypatch, old)
    if disconnect:
        monkeypatch.setenv("AA2_FIXTURE_WAIT", "1")
    started, finish = asyncio.Event(), asyncio.Event()
    capture = module.capture_diagnostics

    async def hold_after_start(process, *args):
        name, cwd, child = launched[0]
        assert name == "npm" and process is child
        marker = cwd / "node_modules/npm-network"
        async with asyncio.timeout(5):
            while not marker.is_file() or not marker.read_text().strip():
                await asyncio.sleep(0.01)
        assert marker.read_text().strip() != os.readlink("/proc/self/ns/net")
        started.set()
        await finish.wait()
        return await capture(process, *args)

    monkeypatch.setattr(module, "capture_diagnostics", hold_after_start)
    task = asyncio.create_task(recover(project, rid, qid, approved))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        assert _reservations(store, rid)[0][1]["status"] == "started"
        with pytest.raises(BusyProject):
            await recover(project, rid, qid, approved)
        with pytest.raises(AA2Error, match="waiting for a verified recovery completion"):
            store.answer(qid, "y", question["artifact_hash"])
        if disconnect:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            finish.set()
            with pytest.raises(ToolchainUnavailable, match="cache_miss"):
                await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(StateConflict, match="without relaunching npm"):
        await recover(project, rid, qid, approved)
    assert [row[0] for row in launched] == ["npm"]
    assert launched[0][2].cleanup_confirmed and not launched[0][1].exists()
    assert digest(manifest_tree(old)) == old_hash and ready.read_bytes() == ready_bytes
    assert len(_reservations(store, rid)) == 1
    assert store.frontend_recovery_snapshot(rid)["candidate"]["runtime_mounts"][0]["backing"] == str(old)
    assert store.question(qid) == question


async def test_answer_at_reservation_boundary_rejects_stale_approval(waiting, monkeypatch):
    _, store, rid, question = waiting
    project = store.root.parent
    approved = await prepare(project, rid, question["id"])
    claim = Store._claim_frontend_recovery

    def answer_first(writer, *args):
        store.answer(question["id"], "y", question["artifact_hash"])
        return claim(writer, *args)

    monkeypatch.setattr(Store, "_claim_frontend_recovery", answer_first)
    with pytest.raises(StateConflict, match="unanswered"):
        await recover(project, rid, question["id"], approved["plan_sha256"])
    assert not _reservations(store, rid)
    assert store.question(question["id"])["answer"] == "y"


async def test_previous_approval_cannot_claim_a_changed_plan(waiting):
    engine, store, rid, question = waiting
    project = store.root.parent
    approved = await prepare(project, rid, question["id"])
    cfg = engine.config.load().model_dump(mode="json")
    cfg["execution"]["wait_poll_seconds"] = cfg["execution"]["wait_poll_seconds"] + 1
    write_json(engine.config.path, cfg)
    with pytest.raises(StateConflict, match="approval or inputs changed"):
        await recover(project, rid, question["id"], approved["plan_sha256"])
    assert not _reservations(store, rid)
    updated = await prepare(project, rid, question["id"])
    assert updated["plan_sha256"] != approved["plan_sha256"]


async def test_interrupted_claim_stays_occupied_when_reopened(waiting, monkeypatch):
    _, store, rid, question = waiting
    project = store.root.parent
    approved = await prepare(project, rid, question["id"])
    claim = Store._claim_frontend_recovery

    def interrupt_after_commit(writer, *args):
        claim(writer, *args)
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_claim_frontend_recovery", interrupt_after_commit)
        with pytest.raises(asyncio.CancelledError):
            await recover(project, rid, question["id"], approved["plan_sha256"])
    reopened = Store(project)
    reservation, = _reservations(reopened, rid)
    assert reservation[1]["plan_sha256"] == approved["plan_sha256"]
    with pytest.raises(StateConflict, match="durable recovery reservation"):
        await recover(project, rid, question["id"], approved["plan_sha256"])
    assert _reservations(reopened, rid) == [reservation]
    assert reopened.question(question["id"]) == question


async def test_unavailable_offline_sandbox_never_consumes_attempt(waiting, monkeypatch):
    _, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    approved = (await prepare(project, rid, qid))["plan_sha256"]

    def refuse(_):
        raise PolicyViolation("offline namespace unavailable")

    monkeypatch.setattr(recovery, "_probe_offline", refuse)
    with pytest.raises(PolicyViolation, match="offline namespace unavailable"):
        await recover(project, rid, qid, approved)
    assert not _reservations(store, rid)


async def test_browser_proof_failure_retains_original_runtime_and_no_receipt(waiting, tmp_path, monkeypatch):
    engine, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    approved_cache(waiting, tmp_path)
    approved = (await prepare(project, rid, qid))["plan_sha256"]
    old, ready = recovery_paths(store, rid)
    old_hash, ready_bytes = digest(manifest_tree(old)), ready.read_bytes()
    launched = observe_launches(monkeypatch, old)
    monkeypatch.setenv("AA2_FIXTURE_PROOF_FAIL", "1")

    with pytest.raises(EnvironmentCommandError):
        await recover(project, rid, qid, approved)
    with pytest.raises(StateConflict, match="without relaunching npm"):
        await recover(project, rid, qid, approved)
    ref = _candidate(store, rid)
    assert engine.authoring.candidates.record(ref)["runtime_mounts"][0]["backing"] == str(old)
    assert digest(manifest_tree(old)) == old_hash and ready.read_bytes() == ready_bytes
    assert [row[0] for row in launched] == ["npm", "node"]
    assert len(_reservations(store, rid)) == 1


@pytest.mark.parametrize("replay", ["exact", "source_alias", "changed_question", "changed_runtime"])
async def test_proven_runtime_publishes_once_and_native_checks_require_original_answer(
        waiting, tmp_path, monkeypatch, replay):
    engine, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    if replay == "source_alias":
        monkeypatch.setenv("PLAYWRIGHT_DOWNLOAD_HOST", "https://requested.invalid")
    cache = approved_cache(waiting, tmp_path, source_alias=replay == "source_alias")
    shared = Path(engine.config.load().shared_cache.root)
    shared_before = manifest_tree(shared)
    approved = (await prepare(project, rid, qid))["plan_sha256"]
    old, ready = recovery_paths(store, rid)
    old_hash, ready_bytes = digest(manifest_tree(old)), ready.read_bytes()
    launched = observe_launches(monkeypatch, old)
    owner = store.get(rid, OWNER)
    ref = _candidate(store, rid)
    key = RESERVATIONS + ref.id

    with monkeypatch.context() as patch:
        def interrupt_at_publication(*args):
            browser = store.get(rid, key + "/proof")["browser"]
            assert browser["object_id"] == cache["object_id"]
            assert browser["driver_sha256"] == cache["requested_spec_key"]
            raise asyncio.CancelledError

        patch.setattr(Store, "_publish_frontend_recovery", interrupt_at_publication)
        with pytest.raises(asyncio.CancelledError):
            await recover(project, rid, qid, approved)

    assert [row[0] for row in launched] == ["npm", "node", "python"]
    assert all(row[2].cleanup_confirmed for row in launched)
    assert engine.authoring.candidates.record(ref)["runtime_mounts"][0]["backing"] == str(old)
    assert not store.get(rid, key + "/completed")
    if replay == "exact":
        with pytest.raises(StateConflict, match="use ordinary recovery publication"):
            await prepare(project, rid, qid, retry_of=approved)
        with pytest.raises(StateConflict, match="use ordinary recovery publication"):
            await recover(project, rid, qid, "0" * 64, retry_of=approved)
        assert not store.get(rid, key + "/retry")
    if replay in {"changed_question", "changed_runtime"}:
        if replay == "changed_question":
            store.supersede_questions(rid, question["key"])
            prerequisite = "prerequisite/" + question["artifact_hash"]
            store.checkpoint(rid, prerequisite, 1)
            new_question = store.request(rid, prerequisite + "/1", question["prompt"], question["artifact_hash"],
                                         question["interaction"])
            assert new_question["id"] != qid
            with pytest.raises(StateConflict):
                await recover(project, rid, new_question["id"], approved)
        else:
            backing = Path(store.get(rid, key)["mount"]["backing"])
            (backing / "playwright/cli.js").write_text("changed after proof")
        with pytest.raises(StateConflict):
            await recover(project, rid, qid, approved)
        assert not store.get(rid, key + "/completed")
        assert engine.authoring.candidates.record(ref)["runtime_mounts"][0]["backing"] == str(old)
        assert [row[0] for row in launched] == ["npm", "node", "python"]
        return

    result = await asyncio.to_thread(_cli, "recover-frontend", store, rid, qid, "--expected-sha256", approved)
    assert result.exit_code == 0, (result.output, result.exception)
    completed = json.loads(result.output)
    assert completed == store.get(rid, key + "/completed") == await recover(project, rid, qid, approved)
    assert sum(row["kind"] == "environment.frontend_recovery_completed" for row in store.events(rid)) == 1
    assert [row[0] for row in launched] == ["npm", "node", "python"]
    selected = Path(engine.authoring.candidates.record(ref)["runtime_mounts"][0]["backing"])
    assert selected != old and selected.is_relative_to(Path(ref.source).parent / "runtime")
    assert digest(manifest_tree(old)) == old_hash and ready.read_bytes() == ready_bytes
    assert not engine.config.load().shared_cache.enabled
    assert store.get(rid, OWNER) == owner and store.question(qid) == question
    assert store.get(rid, "candidate-environment/" + ref.id)["status"] == "started"
    metadata = IntakeMetadata.model_validate(owner["metadata"])
    commands = engine._intake_coverage_commands(metadata, engine.config.load())
    with pytest.raises(StateConflict, match="ordinary prerequisite answer"):
        await engine._candidate_environment(ref, rid, None, {}, coverage_commands=commands)
    store.answer(qid, "y", question["artifact_hash"])
    result = await asyncio.to_thread(_cli, "recover-frontend", store, rid, qid, "--expected-sha256", approved)
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output) == completed
    assert [row[0] for row in launched] == ["npm", "node", "python"]
    await engine._resume_environment_waits(rid)
    assert store.get(rid, WAIT) is None
    context = {"raw_requirements": engine.artifacts.read(store.get(rid, "capture")["artifact"]), "submitted_answers": [],
               "project": engine.contexts.build(Path(owner["integration"]))}
    await engine._candidate_intake_review(rid, metadata, context, 0)
    proof = store.get(rid, OWNER)["coverage_execution"]
    assert proof["binding"]["mounts"][0]["backing"] == str(selected)
    assert proof["environment"] == completed["receipt"]["environment"]
    assert proof["checks"][0]["exit_code"] == 0 and len(proof["checks"][0]["passed_test_ids"]) == 1
    assert manifest_tree(shared) == shared_before


@pytest.mark.parametrize("damage", ["modified_dependency", "missing_runtime"])
async def test_completed_recovery_rejects_runtime_drift_before_coverage(waiting, tmp_path, monkeypatch, damage):
    engine, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    approved_cache(waiting, tmp_path)
    approved = (await prepare(project, rid, qid))["plan_sha256"]
    old, ready = recovery_paths(store, rid)
    old_hash, conda_hash = digest(manifest_tree(old)), digest(manifest_tree(ready.parent))
    launched = observe_launches(monkeypatch, old)
    completed = await recover(project, rid, qid, approved)
    assert [row[0] for row in launched] == ["npm", "node", "python"]
    store.answer(qid, "y", question["artifact_hash"])

    owner = store.get(rid, OWNER)
    ref = _candidate(store, rid)
    key = RESERVATIONS + ref.id
    selected = Path(store.get(rid, key)["mount"]["backing"])
    if damage == "modified_dependency":
        (selected / "fixture-leaf/.cache/index.js").write_text("module.exports = 8;")
    else:
        selected.rename(tmp_path / "displaced-runtime")

    async def no_launch(*args, **kwargs):
        pytest.fail("Completed recovery drift must block all managed commands and coverage")

    def no_browser_check(*args, **kwargs):
        pytest.fail("Completed recovery must verify the full tree before using browser inputs")

    monkeypatch.setattr(SandboxRunner, "spawn", no_launch)
    monkeypatch.setattr(engine, "_run_checks", no_launch)
    monkeypatch.setattr(recovery, "_browser_proof_inputs", no_browser_check)
    events = store.events(rid)
    result = await asyncio.to_thread(_cli, "recover-frontend", store, rid, qid, "--expected-sha256", approved)
    assert result.exit_code == 2
    assert "exact selected frontend dependency tree" in " ".join(result.output.split())
    assert store.events(rid) == events

    await engine._resume_environment_waits(rid)
    assert store.get(rid, WAIT) is None
    metadata = IntakeMetadata.model_validate(owner["metadata"])
    context = {"raw_requirements": engine.artifacts.read(store.get(rid, "capture")["artifact"]), "submitted_answers": [],
               "project": engine.contexts.build(Path(owner["integration"]))}
    with pytest.raises(StateConflict, match="exact selected frontend dependency tree"):
        await engine._candidate_intake_review(rid, metadata, context, 0)
    assert store.get(rid, OWNER) == owner and store.question(qid)["answer"] == "y"
    assert not engine.authoring.candidates.record(ref).get("acceptance")
    assert store.get(rid, key + "/completed") == completed
    assert digest(manifest_tree(old)) == old_hash and digest(manifest_tree(ready.parent)) == conda_hash


async def test_explicit_retry_preserves_spent_attempt_and_resumes_with_successor(waiting, tmp_path, monkeypatch):
    engine, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    ref = _candidate(store, rid)
    key = RESERVATIONS + ref.id
    retry_key = key + "/retry"
    start_key = "candidate-environment/" + ref.id
    start, wait, owner = (store.get(rid, name) for name in (start_key, WAIT, OWNER))
    original = await prepare(project, rid, qid)
    previous = original["plan_sha256"]
    snapshot = store.frontend_recovery_snapshot(rid)
    legacy_state = {key: value for key, value in snapshot.items() if key != "frontend"}
    assert original["plan"]["state_sha256"] == digest({**legacy_state, "reserved": None})
    assert original["plan"]["version"] == 2 and "retry_of" not in original["plan"]
    old, ready = recovery_paths(store, rid)
    old_hash, conda_hash = digest(manifest_tree(old)), digest(manifest_tree(ready.parent))
    launches = observe_launches(monkeypatch, old)
    spawn = SandboxRunner.spawn

    async def offline_only(runner, argv, *args, **options):
        assert options.get("network") is False
        assert "create" not in argv and Path(argv[0]).name != "conda"
        return await spawn(runner, argv, *args, **options)

    def predecessor_bytes():
        with store.connect() as db:
            return store.checkpoint_wire_bytes_db(db, rid, key)

    with pytest.raises(ToolchainUnavailable, match="cache_miss"):
        await recover(project, rid, qid, previous)
    prior_snapshot = store.frontend_recovery_snapshot(rid)
    prior_record, prior_bytes = store.get(rid, key), predecessor_bytes()
    assert [row[0] for row in launches] == ["npm"]
    assert launches[0][2].cleanup_confirmed and not launches[0][1].exists()
    assert not Path(prior_record["mount"]["backing"]).parent.exists()
    assert not store.get(rid, key + "/proof") and not store.get(rid, key + "/completed")
    approved_cache(waiting, tmp_path)
    shared = Path(engine.config.load().shared_cache.root)
    shared_before = manifest_tree(shared)
    events = store.events(rid)
    result = await asyncio.to_thread(_cli, "plan-frontend-recovery", store, rid, qid, "--retry-of", previous)
    assert result.exit_code == 0, (result.output, result.exception)
    fresh = json.loads(result.output)
    approved = fresh["plan_sha256"]
    assert fresh["plan"]["retry_of"] == {"plan_sha256": previous, "reservation_wire_sha256": digest(prior_bytes)}
    assert approved == digest(fresh["plan"]) != previous
    assert fresh["plan"]["wait"] == question["artifact_hash"] and fresh["plan"]["question"] == qid
    assert predecessor_bytes() == prior_bytes and store.events(rid) == events

    with pytest.raises(StateConflict, match="exact spent original approval"):
        await prepare(project, rid, qid, retry_of="0" * 64)
    with pytest.raises(StateConflict, match="approval or inputs changed"):
        await recover(project, rid, qid, previous, retry_of=previous)
    with pytest.raises(StateConflict, match="approval does not match"):
        await recover(project, rid, qid, approved)
    with pytest.raises(StateConflict, match="owning transaction"):
        store.checkpoint(rid, retry_key, prior_record)
    assert _reservations(store, rid) == [(key, prior_record)]

    entered, continue_execution = asyncio.Event(), asyncio.Event()
    execute = recovery._execute
    publish = Store._publish_frontend_recovery
    stale_proof = {"reservation_sha256": digest(prior_record)}

    async def hold_after_retry_claim(inputs, writer, attempt):
        assert attempt.key == retry_key
        with pytest.raises(StateConflict, match="approval or inputs changed"):
            writer._claim_frontend_recovery(rid, inputs.snapshot, inputs.plan, approved,
                                           inputs.mount, attempt.reservation["mount"])
        with pytest.raises(StateConflict, match="exact active reservation"):
            writer._save_frontend_recovery_proof(rid, prior_snapshot, stale_proof)
        with pytest.raises(StateConflict, match="exact active wait or durable proof"):
            publish(writer, rid, prior_snapshot, stale_proof)
        with pytest.raises(StateConflict, match="exact candidate registration"):
            engine.authoring.candidates.execution_binding(ref, [], frontend_recovery=prior_record)
        with pytest.raises(AA2Error, match="waiting for a verified recovery completion"):
            store.answer(qid, "y", question["artifact_hash"])
        entered.set()
        await continue_execution.wait()
        return await execute(inputs, writer, attempt)

    def disconnect_at_publication(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(SandboxRunner, "spawn", offline_only)
        patch.setattr(recovery, "_execute", hold_after_retry_claim)
        patch.setattr(Store, "_publish_frontend_recovery", disconnect_at_publication)
        task = asyncio.create_task(recover(project, rid, qid, approved, retry_of=previous))
        claim_reached = asyncio.create_task(entered.wait())
        try:
            done, _ = await asyncio.wait((task, claim_reached), timeout=10, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                await task
            assert claim_reached in done
            with pytest.raises(BusyProject):
                await recover(project, rid, qid, approved, retry_of=previous)
            continue_execution.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            for pending in (task, claim_reached):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(task, claim_reached, return_exceptions=True)

    proof = store.get(rid, retry_key + "/proof")
    reservation = store.get(rid, retry_key)
    assert proof["reservation_sha256"] == digest(reservation)
    assert reservation["mount"] != prior_record["mount"]
    assert not store.get(rid, retry_key + "/completed")
    assert engine.authoring.candidates.record(ref)["runtime_mounts"] == [prior_record["old_mount"]]
    assert [row[0] for row in launches] == ["npm", "npm", "node", "python"]
    assert all(row[2].cleanup_confirmed for row in launches)
    assert launches[1][1] != launches[0][1]
    with pytest.raises(StateConflict, match="approval does not match"):
        await recover(project, rid, qid, previous)
    with pytest.raises(StateConflict, match="unused retry slot"):
        await prepare(project, rid, qid, retry_of=previous)
    with pytest.raises(StateConflict, match="owning transaction"):
        store.checkpoint(rid, key + "/proof", stale_proof)
    with pytest.raises(StateConflict, match="immutable"):
        store.invalidate(rid, [key])

    completed = await recover(project, rid, qid, approved)
    assert completed == store.get(rid, retry_key + "/completed")
    assert completed["proof_sha256"] == digest(proof)
    assert store.get(rid, start_key) == start and store.get(rid, WAIT) == wait and store.get(rid, OWNER) == owner
    assert store.question(qid) == question
    assert predecessor_bytes() == prior_bytes
    assert not store.get(rid, key + "/proof") and not store.get(rid, key + "/completed")
    assert not Path(prior_record["mount"]["backing"]).parent.exists()
    reserved = [row for row in store.events(rid) if row["kind"] == "environment.frontend_recovery_reserved"]
    assert len(reserved) == 2 and all(row in store.events(rid) for row in events)
    assert sum(row["kind"] == "environment.frontend_recovery_completed" for row in store.events(rid)) == 1

    metadata = IntakeMetadata.model_validate(owner["metadata"])
    commands = engine._intake_coverage_commands(metadata, engine.config.load())
    with pytest.raises(StateConflict, match="ordinary prerequisite answer"):
        await engine._candidate_environment(ref, rid, None, {}, coverage_commands=commands)
    store.answer(qid, "y", question["artifact_hash"])
    result = await asyncio.to_thread(_cli, "recover-frontend", store, rid, qid,
                                     "--expected-sha256", approved, "--retry-of", previous)
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output) == completed
    await engine._resume_environment_waits(rid)
    assert store.get(rid, WAIT) is None
    context = {"raw_requirements": engine.artifacts.read(store.get(rid, "capture")["artifact"]), "submitted_answers": [],
               "project": engine.contexts.build(Path(owner["integration"]))}
    await engine._candidate_intake_review(rid, metadata, context, 0)
    coverage = store.get(rid, OWNER)["coverage_execution"]
    assert coverage["binding"]["mounts"] == [reservation["mount"]]
    assert coverage["environment"] == completed["receipt"]["environment"]
    assert coverage["checks"][0]["exit_code"] == 0
    assert [row[0] for row in launches] == ["npm", "npm", "node", "python"]
    assert digest(manifest_tree(old)) == old_hash and digest(manifest_tree(ready.parent)) == conda_hash
    assert manifest_tree(shared) == shared_before


@pytest.mark.parametrize("damage", ["backing", "staging", "selected", "question", "process", "namespace"])
async def test_explicit_retry_preserves_uncertain_predecessor(waiting, monkeypatch, damage):
    engine, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]
    ref = _candidate(store, rid)
    key = RESERVATIONS + ref.id
    previous = (await prepare(project, rid, qid))["plan_sha256"]

    async def interrupt_after_claim(*args):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "_execute", interrupt_after_claim)
        with pytest.raises(asyncio.CancelledError):
            await recover(project, rid, qid, previous)
    prior = store.get(rid, key)
    active = await prepare(project, rid, qid, retry_of=previous)
    if damage == "backing":
        Path(prior["mount"]["backing"]).parent.symlink_to(project / "missing-backing")
    elif damage == "staging":
        (store.root / "tmp" / "offline-node-interrupted").mkdir(parents=True)
    elif damage == "selected":
        record = engine.authoring.candidates.record(ref)
        store.checkpoint(rid, "workspace-candidate/" + ref.id, {**record, "runtime_mounts": [prior["mount"]]})
    elif damage == "question":
        store.supersede_questions(rid, question["key"])
        prerequisite = "prerequisite/" + question["artifact_hash"]
        store.checkpoint(rid, prerequisite, 1)
        qid = store.request(rid, prerequisite + "/1", question["prompt"], question["artifact_hash"],
                            question["interaction"])["id"]
    elif damage == "process":
        write_json(store.root / "processes" / "pending.json", {"version": 3, "status": "starting",
                   "paths": [str(project)], "cwd": str(project)})
    else:
        def unavailable(_):
            raise PolicyViolation("offline namespace unavailable")

        monkeypatch.setattr(recovery, "_probe_offline", unavailable)

    async def unexpected_launch(*args, **kwargs):
        pytest.fail("An uncertain predecessor must block managed launches")

    monkeypatch.setattr(SandboxRunner, "spawn", unexpected_launch)
    error = PolicyViolation if damage == "namespace" else StateConflict
    with pytest.raises(error):
        await prepare(project, rid, qid, retry_of=previous)
    with pytest.raises(error):
        await recover(project, rid, qid, active["plan_sha256"], retry_of=previous)
    assert _reservations(store, rid) == [(key, prior)]


async def test_interrupted_retry_consumes_its_only_slot(waiting, monkeypatch):
    _, store, rid, question = waiting
    project, qid = store.root.parent, question["id"]

    async def interrupt_after_claim(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(recovery, "_execute", interrupt_after_claim)
    previous = (await prepare(project, rid, qid))["plan_sha256"]
    with pytest.raises(asyncio.CancelledError):
        await recover(project, rid, qid, previous)
    fresh = (await prepare(project, rid, qid, retry_of=previous))["plan_sha256"]
    with pytest.raises(asyncio.CancelledError):
        await recover(project, rid, qid, fresh, retry_of=previous)

    for prior in (previous, fresh):
        with pytest.raises(StateConflict, match="unused retry slot"):
            await prepare(project, rid, qid, retry_of=prior)
    with pytest.raises(StateConflict, match="without relaunching npm"):
        await recover(project, rid, qid, fresh, retry_of=previous)
    with pytest.raises(StateConflict, match="without relaunching npm"):
        await recover(project, rid, qid, fresh)
    assert len(_reservations(store, rid)) == 2
    assert store.question(qid) == question
