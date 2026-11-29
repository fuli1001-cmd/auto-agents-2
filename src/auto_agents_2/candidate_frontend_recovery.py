"""Offline recovery of an interrupted, reviewed coverage preparation."""
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .browser_cache import BrowserCache, driver_identity
from .browser_sources import download_configuration
from .candidate_workspace import (
    PROTOCOL,
    CandidateRef,
    CandidateWorkspace,
    execution_path,
    execution_scope,
    source_identity_scope,
)
from .config import ConfigStore
from .environment import Environment, EnvironmentManager, node_dependency_inputs
from .environment_evidence import _resolution_inputs
from .errors import EnvironmentCommandError, PolicyViolation, RetryableInfrastructureError
from .faults import StateConflict
from .installation_failure import CommandFailureObservation
from .models import IntakeMetadata, ReviewResult
from .native_executable import ExecutableObservation
from .node_inputs import lock_inputs
from .process_records import read_record
from .profiles import ProjectProfile
from .review_authority import review_current
from .sandbox import SandboxRunner
from .shared_cache import local_directory, manifest_tree
from .state_connection import check_project_format
from .store import Store
from .util import digest, file_lock
from .workspace import file_digest, git, tree_hash

OWNER = "candidate/clarify"
WAIT = "environment/prerequisite-wait"
QUEUE = "environment/prerequisite-queue"
RESERVATIONS = "candidate-frontend-recovery/"
RETRY_SUFFIX = "/retry"

BROWSER_PROOF = """
const path = require('node:path');
const client = path.join(process.cwd(), 'node_modules', 'playwright');
const driver = path.join(process.cwd(), 'node_modules', 'playwright-core');
if (require.resolve('playwright-core', {paths: [client]}) !== require.resolve(driver)) process.exit(1);
const playwright = require(client);
(async () => {
    for (const family of process.argv.slice(1)) {
        const browserType = playwright[family];
        if (!browserType.executablePath().startsWith(path.join(driver, '.local-browsers') + path.sep)) {
            throw new Error('Browser executable is outside the verified private payload');
        }
        const browser = await browserType.launch({headless: true});
        try {
            const page = await browser.newPage();
            await page.setContent('<title>AA2 recovery proof</title>');
            if (await page.title() !== 'AA2 recovery proof') throw new Error('Browser page proof failed');
        } finally {
            await browser.close();
        }
    }
    process.stdout.write('AA2 frontend browser proof complete\\n');
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@dataclass
class RecoveryInput:
    snapshot: dict
    plan: dict
    candidates: CandidateWorkspace
    ref: CandidateRef
    manager: EnvironmentManager
    environment: Environment
    profile: ProjectProfile
    cwd: Path
    mount: dict
    browser_root: Path


@dataclass(frozen=True)
class RecoveryAttempt:
    key: str
    reservation: dict | None
    proof: dict | None
    completed: dict | None
    prior: dict | None


def _state_sha256(snapshot):
    # Preserve the v2 approval preimage, including its empty reservation slot.
    return digest({**{key: value for key, value in snapshot.items() if key != "frontend"}, "reserved": None})


def _require_managed_quiescence(root):
    directory = root / "processes"
    if directory.is_symlink():
        raise StateConflict("Unsafe managed process directory")
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return
    for path in paths:
        if path.suffix == ".json" and (path.is_symlink() or not path.is_file()
                                       or read_record(path).get("status") != "cleaned"):
            raise StateConflict("Frontend preparation recovery requires confirmed managed process cleanup")


def _require_missing(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise StateConflict("Frontend recovery backing or staging already exists; preserve it")


def _retry_predecessor(root, snapshot, approval):
    attempt = snapshot["frontend"]
    reservation = attempt.reservation
    if not reservation or attempt.key.endswith(RETRY_SUFFIX) or attempt.prior["plan_sha256"] != approval:
        raise StateConflict("Frontend retry requires the exact spent original approval and an unused retry slot")
    if attempt.proof is not None or attempt.completed is not None:
        raise StateConflict("Original frontend proof exists; use ordinary recovery publication")
    plan = reservation["plan"]
    ref = snapshot["owner"]["candidate"]
    if (reservation["version"] != 2 or reservation["status"] != "started" or plan["version"] != 2
            or plan["kind"] != "playwright_preparation_timeout" or plan.get("retry_of") is not None
            or digest(plan) != approval
            or plan["run"] != snapshot["run"]["id"] or plan["candidate"] != ref["id"]
            or plan["question"] != snapshot["question"]["id"] or plan["wait"] != snapshot["wait"]["identity"]
            or plan["state_sha256"] != _state_sha256(snapshot)):
        raise StateConflict("Frontend retry lost its exact original wait and candidate state")
    runtime = local_directory(Path(ref["source"]).parent / "runtime")
    previous = runtime / ("frontend-recovery-" + approval)
    old_mount, mount = reservation["old_mount"], reservation["mount"]
    mounts = snapshot["candidate"]["runtime_mounts"]
    if (mount != {**old_mount, "backing": str(previous / "node_modules")} or mounts.count(old_mount) != 1
            or any(Path(row["backing"]).is_relative_to(previous) for row in mounts)):
        raise StateConflict("Frontend retry requires the original runtime and no selected predecessor backing")
    _require_missing(previous)
    # A crash can leave temporary material before the attempt has a named backing.
    scratch = root / "tmp"
    try:
        scratch.lstat()
    except FileNotFoundError:
        return attempt.prior
    if any(path.name.startswith(("offline-node-", "frontend-proof-")) for path in local_directory(scratch).iterdir()):
        raise StateConflict("Unresolved frontend staging remains; preserve it")
    return attempt.prior


def _reviewed_input(engine, store, rid, snapshot, config):
    owner = snapshot["owner"]
    ref = CandidateRef.model_validate(owner["candidate"])
    if ref.run != rid:
        raise StateConflict("Coverage candidate belongs to another iteration")
    candidates = CandidateWorkspace(store, None)
    record = candidates.record(ref)
    if (record != snapshot["candidate"] or owner.get("spec") != record["spec"]
            or record["spec"]["sensitive_paths"] != config.sensitive_paths
            or owner.get("output_protocol") != PROTOCOL or owner.get("phase") != "sealed"
            or owner.get("coverage_execution") or owner.get("commit") or record.get("acceptance")
            or record.get("status") != "EXECUTION_AUTHORIZED" or record.get("pending_derivation")
            or record.get("pending_runtime") or record.get("inspection_owner")
            or owner.get("authority_sources") != snapshot["authority"]
            or not ReviewResult.model_validate(owner["review"]).approved):
        raise StateConflict("Coverage candidate or its review is stale")
    review = snapshot["review_receipt"]
    if (not review or review.get("version") != 1 or review.get("review") != owner["review"]
            or review.get("review_hash") != digest(owner["review"]) or review.get("owned_candidate") != owner["metadata"]):
        raise StateConflict("Coverage candidate lacks its exact independent review receipt")
    basis = review["basis"]
    with source_identity_scope(ref, record["spec"]["sensitive_paths"], record["placeholders"]):
        if (not review_current(owner["review"], basis) or basis["scope"] != "coverage_review"
                or basis["source_identity"] != snapshot["authority"]
                or basis["candidate_hash"] != digest({"assessment": owner["metadata"]})
                or basis["source_hash"] != tree_hash(Path(ref.source))):
            raise StateConflict("Coverage review no longer binds the same source and assessment")
    integration = store.root / "worktrees" / rid / "integration"
    if (owner["integration"] != str(integration) or integration.resolve() != integration
            or git(integration, "rev-parse", "HEAD") != owner["base"]
            or owner["base"] != record["baseline"]["commit"] or tree_hash(integration) != owner["baseline_hash"]):
        raise StateConflict("Coverage review baseline changed")
    commands = engine._intake_coverage_commands(IntakeMetadata.model_validate(owner["metadata"]), config)
    contract = engine._coverage_environment_contract(commands)
    if not commands or snapshot["started"] != {"version": 1, "status": "started",
                                               "input_seal": ref.seal, "plan_hash": contract}:
        raise StateConflict("Original preparation does not bind the reviewed seal and coverage commands")
    return candidates, ref, contract


def _timeout(engine, snapshot):
    wait = snapshot["wait"]
    boundary = engine._environment_boundary(wait)
    if (boundary.phase not in {"clarify", "coverage_review"} or snapshot["run"]["stage"] != boundary.phase
            or boundary.reason_code not in {EnvironmentCommandError.code, RetryableInfrastructureError.code}
            or boundary.requirement.kind != "external_input"
            or snapshot["queue"] not in (None, {}, {wait["identity"]: wait})
            or snapshot["research_wait"] or snapshot["recovery"] or snapshot["cancel"]):
        raise StateConflict("Frontend preparation recovery requires its original uncontested environment wait")
    evidence = CommandFailureObservation.model_validate(boundary.requirement.evidence)
    if (evidence.outcome != "timed_out" or evidence.exit_code is not None
            or evidence.capture_status != "incomplete"
            or evidence.classification not in {"unknown", "transient_transport"}):
        raise StateConflict("Original observation is not an incomplete frontend command timeout")
    return evidence


def _node_input(candidates, ref, binding, profile, evidence):
    source = Path(ref.source)
    cwd = Path(evidence.cwd)
    if evidence.cwd != str(cwd) or list(profile.node_roots) != [cwd] or cwd.resolve() != cwd:
        raise StateConflict("Frontend recovery requires exactly one sealed Node root at the observed cwd")
    relative = cwd.relative_to(source)
    target = (relative / "node_modules").as_posix()
    backing = source.parent / "runtime" / target
    mount = {"path": target, "backing": str(backing), "kind": "directory", "role": "dependency"}
    if (mount not in binding.mounts
            or backing.resolve() != backing or not backing.is_dir()):
        raise StateConflict("Frontend timeout has no exact registered Node runtime backing")
    with execution_scope(binding, candidates):
        cli = execution_path(cwd / "node_modules/playwright/cli.js")
    if (cli != backing / "playwright/cli.js" or cli.resolve() != cli or not cli.is_file()
            or len(evidence.argv) < 2 or evidence.argv[1] != str(cli)):
        raise StateConflict("Frontend timeout did not use the registered Playwright CLI")
    seal = candidates.artifacts.json(ref.seal)["entries"]
    for name in ("package.json", "package-lock.json"):
        entry = seal.get((relative / name).as_posix(), {})
        if entry.get("kind") != "file":
            raise StateConflict("Frontend preparation requires a sealed npm manifest and lock")
    if any(os.path.lexists(cwd / name) for name in ("npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")):
        raise StateConflict("Frontend preparation has a competing dependency lock")
    lock = cwd / "package-lock.json"
    inputs = lock_inputs(cwd, lock)
    source_paths = [Path(name).relative_to(relative) for name in seal if Path(name).is_relative_to(relative)]
    dependencies = node_dependency_inputs(cwd, source_paths=source_paths)
    return cli, mount, digest([seal[(relative / lock.name).as_posix()]["hash"], inputs, dependencies])


def _directory_observation(path):
    info = local_directory(path).stat()
    return {"path": str(path), "identity": [info.st_dev, info.st_ino, info.st_mode]}


def _launch_inputs(manager, environment):
    npm, package_cache = manager.offline_node_inputs(environment)
    root = manager.shared.existing_browser_root()
    executables = {}
    for name, path in (("node", environment.prefix / "bin/node"), ("npm", npm),
                       ("python", environment.prefix / "bin/python"), ("sandbox", manager.sandbox.binary)):
        observed = ExecutableObservation.read(path)
        if name != "sandbox" and not Path(observed.path).is_relative_to(environment.prefix):
            raise StateConflict("Recovery executable resolves outside the ready prefix")
        executables[name] = {**asdict(observed), "identity": list(observed.identity)}
    variables = environment.variables(manager.root)
    return root, {"executables": executables, "npm_cache": _directory_observation(package_cache),
                  "browser_cache": _directory_observation(root),
                  "browser_source_sha256": digest([download_configuration(variables),
                                                     variables.get("PLAYWRIGHT_HOST_PLATFORM_OVERRIDE")])}


async def _make_plan(config, store, rid, question, *, reservation=None, retry_of=None):
    from .engine import WorkflowEngine

    _require_managed_quiescence(store.root)
    snapshot = store.frontend_recovery_snapshot(rid)
    if snapshot["question"]["id"] != question:
        raise StateConflict("Operator request does not name the exact active prerequisite question")
    if retry_of is not None:
        prior = _retry_predecessor(store.root, snapshot, retry_of)
    elif snapshot["frontend"].reservation != reservation:
        raise StateConflict("Frontend preparation already has a durable recovery reservation")
    else:
        prior = reservation["plan"].get("retry_of") if reservation else None
    cfg = config.load()
    evidence = _timeout(WorkflowEngine, snapshot)
    candidates, ref, contract = _reviewed_input(WorkflowEngine, store, rid, snapshot, cfg)
    binding = candidates.execution_binding(ref, [])
    profile = ProjectProfile.detect(Path(ref.source), cfg.project_profile)
    cli, mount, lock_hash = _node_input(candidates, ref, binding, profile, evidence)
    manager = EnvironmentManager(config, SandboxRunner(store.root, cfg.sandbox_binary), store=store)
    environment = await manager.ready_candidate(binding, profile.name)
    ready = manager.ready_observation(binding, profile.name, environment)
    _resolution_inputs(manager, environment)
    node = environment.prefix / "bin/node"
    if (evidence.argv != [str(node), str(cli), "install", *cfg.environment.playwright_browsers]
            or not node.resolve().is_relative_to(environment.prefix) or not node.is_file() or not os.access(node, os.X_OK)):
        raise StateConflict("Frontend timeout did not use the current ready Node prefix and configured browser families")
    browser_root, launch = _launch_inputs(manager, environment)
    if store.frontend_recovery_snapshot(rid) != snapshot or config.load() != cfg:
        raise StateConflict("Frontend preparation inputs changed during inspection")
    _require_managed_quiescence(store.root)
    plan = {
        "version": 2, "kind": "playwright_preparation_timeout", "run": rid, "question": question,
        "wait": snapshot["wait"]["identity"], "candidate": ref.id, "seal_sha256": ref.seal["hash"],
        "state_sha256": _state_sha256(snapshot), "coverage_commands_sha256": contract, "lock_sha256": lock_hash,
        "execution_binding_sha256": digest(binding.model_dump()), "ready_sha256": digest(ready),
        "config_sha256": digest(cfg.model_dump(mode="json")), "browser_families": cfg.environment.playwright_browsers,
        "launch": launch, "timeout_cli_sha256": file_digest(cli),
    }
    if prior is not None:
        plan.update(version=3, retry_of=prior)
    return RecoveryInput(snapshot, plan, candidates, ref, manager, environment, profile, Path(evidence.cwd), mount, browser_root)


async def prepare(project, rid, question, *, retry_of=None):
    """Read the exact preparation and the inputs an operator can approve."""
    check_project_format(project)
    config = ConfigStore(project)
    store = Store(project, readonly=True)
    try:
        with file_lock(store.root / "controller.lock", blocking=False, existing=True):
            inputs = await _make_plan(config, store, rid, question, retry_of=retry_of)
            approval = digest(inputs.plan)
            if retry_of is not None:
                _staged_mount(inputs, approval)
                _probe_offline(inputs.manager.sandbox)
            return {"status": "eligible", "execution_available": True, "plan_sha256": approval, "plan": inputs.plan}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Frontend preparation recovery evidence is unavailable or malformed") from None


def _staged_mount(inputs, approval):
    runtime = local_directory(Path(inputs.ref.source).parent / "runtime")
    backing = runtime / ("frontend-recovery-" + approval) / "node_modules"
    if not os.access(runtime, os.W_OK | os.X_OK) or backing.resolve() != backing:
        raise StateConflict("Unsafe frontend recovery backing")
    _require_missing(backing.parent)
    return {**inputs.mount, "backing": str(backing)}


def _populate(inputs, workspace):
    seal = inputs.candidates.verify_seal(inputs.ref, inputs.ref.seal)
    cwd = inputs.cwd.relative_to(inputs.ref.source)
    for name, entry in sorted(seal.entries.items()):
        path = Path(name)
        if path == cwd or not path.is_relative_to(cwd):
            continue
        target = workspace / path.relative_to(cwd)
        if entry["kind"] == "directory":
            target.mkdir(mode=0o700)
        elif entry["kind"] == "file":
            target.write_bytes(inputs.candidates.artifacts.bytes(entry["object"]))
            target.chmod(entry["mode"])
        else:
            raise StateConflict("Unsupported sealed frontend staging input")


def _probe_offline(sandbox):
    """Check namespace availability before consuming the one-shot attempt."""
    try:
        result = subprocess.run([sandbox.binary, "--unshare-net", "--unshare-pid", "--unshare-ipc",
                                 "--ro-bind", "/", "/", "--", "/bin/true"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is None or result.returncode:
        raise PolicyViolation("Frontend recovery requires a working offline bubblewrap namespace")


def _browser_proof_inputs(manager, environment, backing, browser, scratch):
    variables = environment.variables(scratch)
    for key in ("NODE_OPTIONS", "NODE_PATH"):
        variables.pop(key, None)
    variables.update(HOME=str(scratch), XDG_CONFIG_HOME=str(scratch / "config"), XDG_DATA_HOME=str(scratch / "data"))
    package = local_directory(backing / "playwright-core")
    cli = backing / "playwright/cli.js"
    manifest = manifest_tree(package / ".local-browsers")
    identity = driver_identity(package, manager.config.load().environment.playwright_browsers, variables)
    if (cli.resolve() != cli or not cli.is_file() or digest(identity) != browser["driver_sha256"]
            or digest(manifest) != browser["content_sha256"]):
        raise StateConflict("Private browser payload or its installed Playwright driver changed")
    return variables, package


def _require_completion(completion):
    if (completion.get("status") != "cleaned" or completion.get("returncode") != 0
            or not completion.get("identity")):
        raise StateConflict("Frontend recovery command lacks successful managed completion")


async def _execute(inputs, store, attempt):
    manager = EnvironmentManager(inputs.manager.config, inputs.manager.sandbox, store=store)
    candidates = CandidateWorkspace(store, manager.resources)
    ref, environment, cwd = inputs.ref, inputs.environment, inputs.cwd
    reservation = attempt.reservation
    backing = Path(reservation["mount"]["backing"])
    expected = {**inputs.snapshot, "frontend": attempt}

    def before_launch():
        _require_managed_quiescence(store.root)
        binding = candidates.execution_binding(ref, [])
        if (store.frontend_recovery_snapshot(ref.run) != expected
                or digest(binding.model_dump()) != inputs.plan["execution_binding_sha256"]
                or digest(manager.config.load().model_dump(mode="json")) != inputs.plan["config_sha256"]
                or digest(manager.ready_observation(binding, inputs.profile.name, environment)) != inputs.plan["ready_sha256"]
                or _launch_inputs(manager, environment)[1] != inputs.plan["launch"]):
            raise StateConflict("Frontend recovery inputs changed before offline npm launch")
        if attempt.key.endswith(RETRY_SUFFIX):
            predecessor = inputs.snapshot["frontend"].reservation
            _require_missing(Path(predecessor["mount"]["backing"]).parent)

    def before_npm():
        before_launch()
        _require_missing(backing.parent)

    stage = {}
    async with manager.stage_node_cache_only(environment, populate=lambda workspace: _populate(inputs, workspace),
            owned_browser_cache=inputs.browser_root, before_launch=before_npm, observation=stage,
            readonly=(Path(inputs.mount["backing"]),)) as staged:
        _require_completion(stage["npm"])
        cache = stage["browser"]
        if cache is None:
            raise StateConflict("Offline npm did not install the Playwright driver required by the original timeout")
        browser = {"object_id": cache["object_id"], "driver_sha256": cache["requested_spec_key"],
                   "content_sha256": cache["content_hash"]}
        modules = staged / "node_modules"
        tree = digest(manifest_tree(modules))
        backing.parent.mkdir(mode=0o700)
        manager.resources.register(backing.parent, "candidate-runtime", ref.run)
        shutil.copytree(modules, backing, symlinks=True)
        if digest(manifest_tree(backing)) != tree:
            raise StateConflict("Copied frontend dependency tree differs from the offline install")

    before_launch()
    binding = candidates.execution_binding(ref, [], frontend_recovery=reservation, environment=environment.execution_binding())
    proof_command, resolution_command = {}, {}
    with manager.resources.temporary("frontend-proof") as scratch, execution_scope(binding, candidates):
        variables, _ = _browser_proof_inputs(manager, environment, backing, browser, scratch)
        argv = [str(environment.prefix / "bin/node"), "-e", BROWSER_PROOF, *inputs.plan["browser_families"]]
        output = await manager._command(argv, cwd, variables, [scratch], [environment.prefix],
                                        timeout=180, machine=True, offline=True, completion=proof_command)
        _require_completion(proof_command)
        if output != "AA2 frontend browser proof complete\n":
            raise StateConflict("Managed Playwright command did not complete the browser page proof")
        resolved = await manager.with_resolution(Path(ref.source), environment, offline=True, completion=resolution_command)
        _require_completion(resolution_command)
    proof = {"version": 1, "reservation_sha256": digest(reservation), "binding": binding.model_dump(),
             "runtime_sha256": tree, "browser": browser, "npm": stage["npm"], "playwright": proof_command,
             "resolution": resolution_command,
             "receipt": {"version": 1, "status": "completed", "final_seal": ref.seal,
                         "plan_hash": inputs.plan["coverage_commands_sha256"],
                         "environment": {"prefix": str(resolved.prefix), "fingerprint": resolved.fingerprint,
                                         "resolution": resolved.resolution, "candidate_source": resolved.candidate_source}}}
    candidates.verify_seal(ref, ref.seal)
    if digest(manifest_tree(backing)) != tree:
        raise StateConflict("Frontend dependency tree changed during proof")
    _require_managed_quiescence(store.root)
    store._save_frontend_recovery_proof(ref.run, expected, proof)
    return proof


def _verify_proof(inputs, reservation, proof):
    if (proof.get("version") != 1 or proof["reservation_sha256"] != digest(reservation)
            or proof["receipt"]["final_seal"] != inputs.ref.seal
            or proof["receipt"]["plan_hash"] != inputs.plan["coverage_commands_sha256"]):
        raise StateConflict("Frontend recovery proof belongs to another reservation or sealed source")
    for command in ("npm", "playwright", "resolution"):
        _require_completion(proof[command])
    binding = inputs.candidates.execution_binding(inputs.ref, [], environment=inputs.environment.execution_binding(),
                                                  frontend_recovery=reservation)
    backing = Path(reservation["mount"]["backing"])
    browser = proof["browser"]
    variables, package = _browser_proof_inputs(inputs.manager, inputs.environment, backing, browser, backing.parent)
    cache = BrowserCache(inputs.manager).require_cached(package, inputs.plan["browser_families"], variables,
                                                       owned_root=inputs.browser_root)
    raw = proof["receipt"]["environment"]
    if (binding.model_dump() != proof["binding"] or digest(manifest_tree(backing)) != proof["runtime_sha256"]
            or cache["object_id"] != browser["object_id"] or cache["content_hash"] != browser["content_sha256"]
            or cache["requested_spec_key"] != browser["driver_sha256"]
            or raw["prefix"] != str(inputs.environment.prefix) or raw["fingerprint"] != inputs.environment.fingerprint
            or raw["candidate_source"] != inputs.environment.candidate_source
            or inputs.candidates.artifacts.json(raw["resolution"])["environment_hash"] != inputs.environment.fingerprint):
        raise StateConflict("Frontend recovery lost its exact staged binding, cache object or resolution receipt")


def _require_completed_runtime(completed, reservation, proof, mounts):
    if (completed["proof_sha256"] != digest(proof) or completed["receipt"] != proof["receipt"]
            or proof["reservation_sha256"] != digest(reservation) or reservation["mount"] not in mounts):
        raise StateConflict("Completed frontend recovery lost its durable runtime selection")
    backing = Path(reservation["mount"]["backing"])
    try:
        exact = backing.resolve() == backing and digest(manifest_tree(backing)) == proof["runtime_sha256"]
    except (OSError, RuntimeError, PolicyViolation):
        exact = False
    if not exact:
        raise StateConflict("Completed frontend recovery lost its exact selected frontend dependency tree")
    return backing


async def recover(project, rid, question, expected_sha256, *, retry_of=None):
    """Run the approved recovery or publish its already durable proof."""
    check_project_format(project)
    config, store = ConfigStore(project), Store(project, readonly=True)
    try:
        with file_lock(store.root / "controller.lock", blocking=False, existing=True):
            snapshot = store.frontend_recovery_snapshot(rid, replay_question=question)
            if snapshot["question"]["id"] != question:
                raise StateConflict("Operator request does not name the exact active prerequisite question")
            attempt = snapshot["frontend"]
            reservation = attempt.reservation
            if reservation is not None and (retry_of is None or attempt.key.endswith(RETRY_SUFFIX)):
                if (reservation["plan_sha256"] != expected_sha256
                        or retry_of is not None and attempt.prior["plan_sha256"] != retry_of):
                    raise StateConflict("Frontend recovery approval does not match its durable reservation")
                proof = attempt.proof
                if proof is None:
                    raise StateConflict("Frontend preparation has a durable recovery reservation without proof; preserve it without relaunching npm")
                if attempt.completed is not None:
                    if reservation["plan"]["question"] != question:
                        raise StateConflict("Completed frontend recovery belongs to its original prerequisite question")
                    _require_completed_runtime(attempt.completed, reservation, proof, snapshot["candidate"]["runtime_mounts"])
                    return attempt.completed
            else:
                inputs = await _make_plan(config, store, rid, question, retry_of=retry_of)
                if digest(inputs.plan) != expected_sha256:
                    raise StateConflict("Frontend preparation recovery approval or inputs changed before reservation")
                mount = _staged_mount(inputs, expected_sha256)
                _probe_offline(inputs.manager.sandbox)
                if _launch_inputs(inputs.manager, inputs.environment)[1] != inputs.plan["launch"]:
                    raise StateConflict("Frontend launch prerequisites changed before reservation")
                writer = Store(project)
                _require_managed_quiescence(store.root)
                attempt = writer._claim_frontend_recovery(rid, inputs.snapshot, inputs.plan, expected_sha256,
                                                          inputs.mount, mount)
                reservation = attempt.reservation
                proof = await _execute(inputs, writer, attempt)
            inputs = await _make_plan(config, store, rid, question, reservation=reservation)
            if inputs.plan != reservation["plan"] or digest(inputs.plan) != expected_sha256:
                raise StateConflict("Frontend preparation evidence changed before publishing recovery")
            _verify_proof(inputs, reservation, proof)
            return Store(project)._publish_frontend_recovery(rid, inputs.snapshot, proof)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        raise StateConflict("Frontend preparation recovery evidence is unavailable or malformed") from None


def completed_environment(engine, ref, contract):
    """Read a selected recovery receipt through the original preparation boundary."""
    from .candidate_workspace import ExecutionBinding

    store = engine.store
    attempt = store.frontend_recovery_attempt(ref.run, ref.id)
    if attempt.completed is None:
        return None
    reservation, proof = attempt.reservation, attempt.proof
    receipt = attempt.completed["receipt"]
    question = store.question(reservation["plan"]["question"])
    candidates = engine.authoring.candidates
    if (receipt["plan_hash"] != contract or receipt["final_seal"] != ref.seal
            or not question or question["answer"] != "y" or question["superseded"]
            or question["artifact_hash"] != reservation["plan"]["wait"] or store.get(ref.run, WAIT)):
        raise StateConflict("Frontend recovery handoff requires its exact completed remedy and ordinary prerequisite answer")
    backing = _require_completed_runtime(attempt.completed, reservation, proof, candidates.record(ref)["runtime_mounts"])
    raw = receipt["environment"]
    environment = Environment(Path(raw["prefix"]), raw["fingerprint"], raw["resolution"], raw["candidate_source"])
    binding = candidates.execution_binding(ref, [], environment=environment.execution_binding())
    if (binding != ExecutionBinding.model_validate(proof["binding"])
            or candidates.artifacts.json(environment.resolution)["environment_hash"] != environment.fingerprint):
        raise StateConflict("Frontend recovery handoff lost its exact execution binding or resolution receipt")
    _browser_proof_inputs(engine.environments, environment, backing, proof["browser"], backing.parent)
    return receipt
