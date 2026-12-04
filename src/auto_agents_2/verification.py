from __future__ import annotations

import asyncio
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from contextvars import ContextVar
from pathlib import Path

from .artifacts import ArtifactStore
from .builds import output_hashes, overlaps, verification_commands
from .cleanup import finalize_async
from .config import Cleanup
from .environment import Environment
from .errors import CollectionError, ControllerContractError, PolicyViolation, VerificationPreparationError
from .evidence import (
    CHECKER_VERSION,
    NODE_RUNTIME_CACHES,
    check_environment,
    input_identity,
    runtime_configuration,
)
from .logs import AsyncLog, publish_log
from .models import CheckResult, Command
from .progress import Activity
from .readview import sensitive_values
from .resources import ResourceManager
from .review_evidence import ReviewEvidence, review_consumer
from .safe_files import read_regular
from .sandbox import SandboxRunner
from .state_codec import checkpoint_query_db
from .store import Store
from .test_reports import is_python, read_junit, report_command, resolve_node_launcher, test_runner
from .util import SECRET, contained, digest, scrub_text
from .workspace import tree_hash

verification_operation = ContextVar("verification_operation", default=None)
_candidate_verification_attempt = ContextVar("candidate_verification_attempt", default=None)


class VerificationRefreshNeeded(VerificationPreparationError):
    def __init__(self, checks, reason_code):
        self.checks, self.reason_code = checks, reason_code
        super().__init__("Verification observation requires a new recovery action: " + reason_code)


class InterruptedVerification(VerificationRefreshNeeded):
    def __init__(self, checks):
        super().__init__(checks, "execution_interrupted")

MAX_REPORT_BYTES = 32 * 1024 * 1024


def report_bytes(directory: Path) -> bytes:
    """Read the sandbox's report once, without privileged symlink traversal."""
    return read_regular(directory / "junit.xml", MAX_REPORT_BYTES)


def _preparation_proof(store, db, rid, key, saved):
    from .faults import StateConflict
    pointer = saved.get("preparation")
    proof = store.checkpoint_get_db(db, rid, key + "/preparation/" + pointer) if isinstance(pointer, str) else None
    if (not isinstance(proof, dict) or digest(proof) != pointer or proof.get("version") != 1
            or proof.get("operation") != key or proof.get("kind") != "report_preparation_not_started"):
        raise StateConflict("Candidate verification lost its proven pre-spawn refusal; do not replay commands")
    candidate, batch = proof["candidate"], proof["batch"]
    batch_key = "verification/batches/" + key
    if (candidate.get("status") != "started" or batch.get("phase") != "started" or batch.get("checks") != []
            or saved != {**candidate, "status": "preparation_refused", "preparation": pointer}
            or store.checkpoint_get_db(db, rid, batch_key)
                != {**batch, "phase": "preparation_refused", "preparation": pointer}):
        raise StateConflict("Candidate verification pre-spawn refusal changed; do not replay commands")
    return pointer, proof


def _publish_preparation_refusal(store, attempt, error):
    from .faults import StateConflict
    rid, key, candidate, batch = (attempt[name] for name in ("run", "key", "candidate", "batch"))
    proof = {"version": 1, "operation": key, "kind": "report_preparation_not_started",
             "candidate": candidate, "batch": batch, "reason": digest(str(error))}
    pointer, batch_key = digest(proof), "verification/batches/" + key
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if (batch is None or batch.get("checks") != [] or attempt["spawn_attempted"]
                or attempt["error"] is not error
                or store.checkpoint_get_db(db, rid, key) != candidate
                or store.checkpoint_get_db(db, rid, batch_key) != batch
                or store.checkpoint_get_db(db, rid, key + "/preparation/" + pointer) is not None):
            raise StateConflict("Verification changed before proven pre-spawn refusal publication")
        store._put(db, rid, key + "/preparation/" + pointer, proof)
        store._put(db, rid, key, {**candidate, "status": "preparation_refused", "preparation": pointer})
        store._put(db, rid, batch_key, {**batch, "phase": "preparation_refused", "preparation": pointer})


class VerificationService:
    def __init__(self, root: Path, sandbox: SandboxRunner, resources: ResourceManager | None = None):
        self.root, self.sandbox = root, sandbox
        self.resources = resources or ResourceManager(Store(root.parent), Cleanup())
        self.artifacts = ArtifactStore(root)

    def require_candidate_binding(self, binding, environment):
        """The same execution and local dependency binding applies to cached proof."""
        from .candidate_workspace import CandidateWorkspace
        from .faults import StateConflict
        candidates = CandidateWorkspace(self.resources.store, self.resources)
        ref = binding.candidate
        expected = candidates.execution_binding(ref, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise StateConflict("Formal verification binding changed")
        declared_outputs = {row["path"] for row in binding.mounts if row["role"] == "output"}
        if any(output not in declared_outputs for command in binding.commands for output in command.get("outputs", [])):
            raise ControllerContractError("verification_output_mapping")
        if binding.environment != (environment.execution_binding() if environment else {"fingerprint": "host"}):
            raise StateConflict("Formal verification environment does not match its binding")
        if environment and environment.candidate_source:
            provenance = environment.candidate_source
            if provenance["source"] != ref.source:
                raise StateConflict("Installed local inputs belong to another candidate")
            if provenance["local"]:
                from .dependencies import PipInputs
                inputs = PipInputs(local_roots=provenance["local_roots"], local_paths=provenance["local_inputs"],
                                   protected=tuple(candidates.record(ref)["spec"]["sensitive_paths"]))
                inputs.verify_local(Path(ref.source))
        return candidates

    async def run_candidate(self, binding, environment=None):
        """Run against the actual author directory and its registered runtime inputs."""
        from .candidate_workspace import execution_scope
        from .faults import StateConflict

        candidates = self.require_candidate_binding(binding, environment)
        ref = binding.candidate
        # A separately authorized recheck has its own existing workflow operation.
        # Restarting the same consumer retains the exact reservation and results.
        key = "candidate-verification/" + digest([binding.model_dump(), verification_operation.get()])
        store = self.resources.store
        saved = store.get(ref.run, key)
        if saved and saved.get("status") == "completed":
            candidates.verify_seal(ref, binding.seal)
            consumer = review_consumer.get()
            if consumer and not ReviewEvidence(store).retain(ref.run, consumer, saved["checks"]):
                raise VerificationRefreshNeeded(saved["checks"], "retired_diagnostics")
            return [CheckResult.model_validate(row) for row in saved["checks"]]
        started = {"version": 1, "status": "started", "binding": binding.model_dump()}
        retry = None
        if saved:
            if saved.get("status") != "preparation_refused" or saved.get("binding") != started["binding"]:
                raise StateConflict("Candidate verification has no durable completion; do not replay commands")
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if store.checkpoint_get_db(db, ref.run, key) != saved:
                    raise StateConflict("Verification preparation reservation changed")
                pointer, proof = _preparation_proof(store, db, ref.run, key, saved)
                started["previous_preparation"] = pointer
                retry = {**proof["batch"], "phase": "preparation_refused", "preparation": pointer}
                store._put(db, ref.run, key, started)
        else:
            store.checkpoint(ref.run, key, started)
        token = verification_operation.set(key)
        attempt = {"run": ref.run, "key": key, "candidate": started, "retry": retry,
                   "batch": None, "spawn_attempted": False, "error": None}
        attempt_token = _candidate_verification_attempt.set(attempt)
        try:
            with execution_scope(binding, candidates):
                results = await self.run([Command.model_validate(row) for row in binding.commands],
                                         Path(ref.source), environment)
        except VerificationPreparationError as error:
            if attempt["batch"] is not None and not attempt["spawn_attempted"] and attempt["error"] is error:
                candidates.verify_seal(ref, binding.seal)
                if candidates.execution_inputs(binding.candidate, binding.mounts) != binding.input_identities:
                    raise StateConflict("Dependency inputs changed before the preparation refusal")
                _publish_preparation_refusal(store, attempt, error)
            raise
        finally:
            _candidate_verification_attempt.reset(attempt_token)
            verification_operation.reset(token)
        # A success-shaped legacy CheckResult cannot hide an ignored file/mode
        # drift: complete collector identity is checked again before publication.
        candidates.verify_seal(ref, binding.seal)
        if candidates.execution_inputs(binding.candidate, binding.mounts) != binding.input_identities:
            raise StateConflict("Dependency inputs changed during formal verification")
        store.checkpoint(ref.run, key, {"version": 1, "status": "completed", "binding": binding.model_dump(),
                                       "checks": [result.model_dump() for result in results]})
        return results

    async def run(self, commands: list[Command], workspace: Path, environment: Environment | None = None) -> list[CheckResult]:
        from .candidate_workspace import require_execution_access
        require_execution_access(workspace, self.root)
        from .build_publication import BuildPublication
        BuildPublication(self.resources).recover(workspace)
        commands = verification_commands(commands, workspace)
        results = []
        baseline = tree_hash(workspace)
        store = self.resources.store
        run = store.current(unfinished=True)
        operation = verification_operation.get()
        batch_key = "verification/batches/" + operation if operation and run else None
        batch = store.get(run["id"], batch_key) if batch_key else None
        attempt = _candidate_verification_attempt.get()
        if attempt is not None and (not run or attempt["run"] != run["id"] or attempt["key"] != operation):
            from .faults import StateConflict
            raise StateConflict("Verification preparation borrowed another candidate reservation")
        restart = attempt is not None and attempt["retry"] is not None
        if batch and not restart:
            from .faults import StateConflict
            if batch["source_hash"] != baseline:
                raise StateConflict("Verification source changed; preserve its reserved observation")
            if batch["phase"] == "completed":
                if (batch.get("commands") != [command.model_dump() for command in commands]
                        or batch.get("environment_hash") != (environment.fingerprint if environment else "host")):
                    raise VerificationRefreshNeeded(batch["checks"], "execution_inputs_changed")
                if review_consumer.get() and not ReviewEvidence(store).retain(
                        run["id"], review_consumer.get(), batch["checks"]):
                    raise VerificationRefreshNeeded(batch["checks"], "review_evidence_released")
                store.event(run["id"], "verification.result_reused", {"batch": batch_key})
                return [CheckResult.model_validate(row) for row in batch["checks"]]
            if batch["phase"] == "interrupted":
                raise InterruptedVerification(batch["checks"])
            raise StateConflict("Interrupted verification has no durable completion; reservation remains occupied")
        if batch_key:
            batch = {"phase": "started", "source_hash": baseline,
                     "environment_hash": environment.fingerprint if environment else "host",
                     "commands": [c.model_dump() for c in commands], "checks": []}
            if restart:
                from .faults import StateConflict
                with store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    previous = attempt["retry"]
                    if ({**batch, "phase": "preparation_refused",
                            "preparation": previous["preparation"]} != previous
                            or store.checkpoint_get_db(db, run["id"], batch_key) != previous
                            or store.checkpoint_get_db(db, run["id"], operation) != attempt["candidate"]):
                        raise StateConflict("Retry changed its original pre-spawn inputs")
                    store._put(db, run["id"], batch_key, batch)
            else:
                store.checkpoint(run["id"], batch_key, batch)
            if attempt is not None:
                attempt["batch"] = batch
        activity = Activity(store, run["id"] if run else None, f"执行检查（{workspace.name}）", total=len(commands))
        failed_outputs, unsafe_source = set(), False
        try:
            for command in commands:
                self._report_launcher(command, workspace)
            for command in commands:
                blocked = unsafe_source or any(
                    overlaps(workspace, declared, output)
                    for declared in command.inputs for output in failed_outputs)
                if blocked:
                    results.append(CheckResult(argv=command.argv, cwd=command.cwd, exit_code=1,
                        process_exit_code=None, failure_reasons=["prerequisite_failed"], report_status="not_executed",
                        output="Not executed: a declared prerequisite failed or the source changed during verification.",
                        duration=0, source_hash=baseline, environment_hash=environment.fingerprint if environment else "host",
                        command_hash=digest(command.model_dump()), checker_version=CHECKER_VERSION))
                    failed_outputs.update(command.outputs)
                    activity.progress(len(results), len(commands))
                    continue
                with self.resources.temporary("check") as scratch, self.resources.temporary("check-log") as log_root:
                    result = await self._check(command, workspace, environment, baseline, scratch, activity, log_root)
                    results.append(result)
                    # Capture recovery can publish/adopt this result before batch completion.
                    # Transfer ownership before that publisher or scratch cleanup can collect it.
                    if batch_key and review_consumer.get():
                        self._publish_batch(run["id"], batch_key, {**batch, "checks": [r.model_dump() for r in results]})
                    if result.exit_code == 0 and run:
                        self._release_resolved_capture(run["id"], result)
                activity.progress(len(results), len(commands))
                if result.exit_code:
                    failed_outputs.update(command.outputs)
                unsafe_source |= bool({"source_changed", "execution_inputs_changed"}.intersection(result.failure_reasons))
        except asyncio.CancelledError:
            activity.finish("interrupted")
            if batch_key:
                self._publish_batch(run["id"], batch_key, {**batch, "phase": "interrupted", "checks": [r.model_dump() for r in results]})
            raise
        except Exception as exc:
            activity.fail(exc)
            raise
        if passed(results):
            activity.finish()
        else:
            activity.finish("error", diagnostic="checks_failed")
        if batch_key:
            self._publish_batch(run["id"], batch_key, {**batch, "phase": "completed", "checks": [r.model_dump() for r in results]})
        return results

    def _publish_batch(self, rid, key, batch):
        store, consumer = self.resources.store, review_consumer.get()
        if consumer:
            if not ReviewEvidence(store).retain(rid, consumer, batch["checks"], updates={key: batch}):
                raise VerificationRefreshNeeded(batch["checks"], "review_evidence_released")
        else:
            store.checkpoint(rid, key, batch)

    @staticmethod
    def _report_launcher(command, workspace):
        cwd = workspace if command.cwd == "." else contained(workspace, command.cwd)
        try:
            runner = test_runner(command.argv, cwd)
            if command.expected_tests and not runner:
                raise VerificationPreparationError(
                    "Cannot collect the declared test count for this command; use a supported test runner and launcher")
            return resolve_node_launcher(command.argv, cwd), runner
        except VerificationPreparationError as error:
            attempt = _candidate_verification_attempt.get()
            if attempt is not None and not attempt["spawn_attempted"]:
                attempt["error"] = error
            raise

    async def _check(self, command, workspace, environment, baseline, scratch, activity=None, log_root=None):
        from .candidate_workspace import current_execution, execution_path
        from .collection import capture_policy, run_collection
        policy = capture_policy(self.root)
        policy_hash = digest(["attachment-capture-v1", policy])
        inputs_before = input_identity(workspace, command)
        cwd = workspace if command.cwd == "." else contained(workspace, command.cwd)
        argv, runner = self._report_launcher(command, workspace)
        executable = Path(argv[0]).name
        if executable in {"sh", "bash", "zsh", "sudo", "conda", "pip", "pip3", "curl", "wget"}:
            raise PolicyViolation("Verification requires a direct test/build executable")
        if executable in {"npm", "pnpm", "yarn"} and len(command.argv) > 1 and command.argv[1] in {"install", "add", "update", "remove", "ci", "exec"}:
            raise PolicyViolation("Dependency installation belongs to EnvironmentManager")
        env = check_environment(workspace, command, environment, scratch)
        runtime_config = runtime_configuration(workspace, command, environment)
        for declared in command.inputs:
            contained(workspace, declared)
        if environment:
            if executable in {"pytest", "py.test"}:
                argv = [str(environment.prefix / "bin/python"), "-m", "pytest", *argv[1:]]
            elif is_python(executable):
                argv[0] = str(environment.prefix / "bin/python")
            else:
                requested = argv[0]
                if current_execution() is not None:
                    from .legacy_source import resolve_executable
                    requested = resolve_executable(self.resources.store, current_execution().candidate, requested)
                if "/" in requested and not Path(requested).is_absolute():
                    requested = str(cwd / requested)
                elif executable in {"vitest", "playwright"} and requested == executable:
                    local = cwd / "node_modules/.bin" / executable
                    if execution_path(local).is_file():
                        requested = str(local)
                execution_name = Path(requested)
                backing = execution_path(execution_name)
                resolved = shutil.which(str(backing), path=env["PATH"])
                allowed = (environment.prefix.resolve(), workspace.resolve())
                if current_execution():
                    allowed += (Path(current_execution().candidate.source).parent / "runtime",)
                if not resolved or not any(Path(resolved).resolve().is_relative_to(p) for p in allowed):
                    raise PolicyViolation("Verification executable is not owned by the selected environment or workspace")
                # Validate the backing on the host, but launch inside the same
                # namespace the candidate uses for module resolution.
                argv[0] = str(execution_name) if backing != execution_name else resolved
            if not execution_path(Path(argv[0])).is_file():
                raise PolicyViolation("Verification interpreter is missing from the selected environment")
        if self.sandbox.test_unconfined:
            argv[0] = str(execution_path(Path(argv[0])))
        try:
            report_file = scratch / "junit.xml"
            argv, report_env = report_command(argv, runner, report_file, cwd=cwd)
        except VerificationPreparationError as error:
            attempt = _candidate_verification_attempt.get()
            if attempt is not None and type(error) is VerificationPreparationError and not attempt["spawn_attempted"]:
                attempt["error"] = error
            raise
        env.update(report_env)
        generated = scratch / "generated"
        overlays = []
        for output in command.outputs:
            destination = contained(workspace, output)
            execution_path(destination).mkdir(parents=True, exist_ok=True)
            staging = generated / output
            staging.mkdir(parents=True)
            overlays.append((staging, destination))
        # A non-build probe must not manufacture Node output/dependency roots.
        # Those empty scaffolds otherwise change the runtime command's inferred
        # input contract after execution. Declared outputs use the overlays above;
        # existing legacy runtime material retains its established write boundary.
        outputs = [scratch, cwd / ".pytest_cache", cwd / "test-results",
                   *(cwd / name for name in (".next", "dist") if (cwd / name).exists()),
                   *(cwd / "node_modules" / name for name in sorted(NODE_RUNTIME_CACHES)
                     if (cwd / "node_modules").is_dir())]
        outputs = [path for path in outputs if path not in {destination for _, destination in overlays}]
        if current_execution() is not None:
            caches = {workspace / row["path"] for row in current_execution().mounts if row["role"] == "cache"}
            outputs = [scratch, *(path for path in outputs if path in caches)]
        start = time.monotonic()
        from .config import ConfigStore
        configuration = ConfigStore(self.root.parent)
        extra = configuration.load().sensitive_paths if configuration.path.exists() else []
        secrets = [v for k, v in env.items() if SECRET.search(k)] + sensitive_values(workspace, extra)
        logs = []
        try:
            for name in ("stdout.log", "stderr.log"):
                log = AsyncLog(log_root / name, secrets)
                logs.append(log)
                await log.open()
            from .candidate_generator_checks import before_check
            from .candidate_workspace import CandidateWorkspace
            if current_execution() is not None:
                before_check(CandidateWorkspace(self.resources.store, self.resources), current_execution())
            from .delivery_design_reentry import require_task_inspection_dispatch
            require_task_inspection_dispatch()
            attempt = _candidate_verification_attempt.get()
            if attempt is not None:
                attempt["spawn_attempted"] = True
            from .candidate_initial_checks import before_command as initial_check_launch
            launch = initial_check_launch(self, command, argv, cwd)
            managed_options = {'_incident_launch': launch} if launch is not None else {}
            process = await self.sandbox.spawn(argv, cwd, env, outputs,
                [workspace, environment.prefix, *self.sandbox.execution_reads(workspace)] if environment else [workspace],
                overlays=overlays, **managed_options)
        except BaseException:
            await finalize_async(*(log.close for log in logs), original=sys.exception())
            raise

        async def drain(stream, log):
            while chunk := await stream.read(8192):
                if activity:
                    activity.output()
                await log.feed(chunk)
            await log.finish()

        readers = [asyncio.create_task(drain(process.stdout, logs[0])), asyncio.create_task(drain(process.stderr, logs[1]))]
        timed_out = False
        try:
            async with asyncio.timeout(command.timeout):
                await asyncio.gather(process.wait(), *readers)
        except TimeoutError:
            timed_out = True
        finally:
            outcomes = []
            async def stop_readers():
                for reader in readers:
                    if not reader.done():
                        reader.cancel()
                outcomes.extend(await asyncio.gather(*readers, return_exceptions=True))
            await finalize_async(lambda: self.sandbox.stop(process), stop_readers,
                                 *(log.close for log in logs), original=sys.exception())
            if launch is not None:
                launch.observe(process)
        if not timed_out:
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome
        log_refs = [await publish_log(self.artifacts, log_root / name, "check_log") for name in ("stdout.log", "stderr.log")]
        for ref, log in zip(log_refs, logs):
            ref["capture_complete"] = log.complete
        output = "".join(log.tail for log in logs)
        # Stdout is diagnostic text, not controller-owned test-case evidence.
        tests, skipped = 0, 0
        test_ids, passed_test_ids, report = [], [], {}
        reasons = []
        report_status = "not_required" if not runner else "missing"
        if runner and (report_file.exists() or report_file.is_symlink()):
            try:
                raw = report_bytes(scratch)
                report = self.artifacts.put(raw, "junit")
                cases = read_junit(raw)
                test_ids, passed_test_ids = cases.ids, cases.passed
                tests, skipped, report_status = cases.passed_count, cases.skipped, "valid"
                if cases.failures:
                    reasons.append("test_report_failed")
            except (ET.ParseError, ValueError, OSError) as exc:
                report_status = "invalid"
                output += "\nJUnit report rejected: " + scrub_text(str(exc), secrets)
        attachments, capture = [], {"status": "not_required", "limits": policy}
        attachment_root = scratch / "playwright-results"
        if runner == "playwright" and (attachment_root.exists() or attachment_root.is_symlink()):
            try:
                capture = await run_collection(self.root, {"action": "attachments", "path": str(attachment_root),
                    "policy": policy, "progress": str(scratch / "capture-progress.json")}, timeout=policy["timeout_seconds"], paths=[scratch])
                attachments = capture.pop("attachments")
            except (CollectionError, OSError, ValueError) as exc:
                details = getattr(exc, "details", {})
                reasons.append("test_attachments_invalid" if details.get("reason") == "invalid_input" else "evidence_collection_failed")
                progress = {}
                try:
                    import json
                    progress = json.loads(read_regular(scratch / "capture-progress.json", 2 * 1024**2))
                except (OSError, ValueError):
                    pass
                attachments = progress.pop("attachments", [])
                run = self.resources.store.current(unfinished=True)
                hold = self.resources.hold(scratch, "failed attachment capture", run["id"] if run else None)
                capture = {"status": "failed", "limits": policy, "policy_hash": policy_hash,
                           "scratch": str(scratch), "hold": hold, **progress, **details,
                           "command_hash": digest(command.model_dump()), "source_hash": baseline,
                           "error_type": type(exc).__name__}
                if run:
                    self.resources.store.checkpoint(run["id"], "evidence/capture/" + scratch.name, capture)
        if runner and report_status != "valid":
            reasons.append("test_report_" + report_status)
        if tests < max(command.expected_tests, int(bool(runner))):
            reasons.append("insufficient_test_cases")
        if timed_out:
            reasons.append("timeout")
        if not all(log.complete for log in logs):
            reasons.append("incomplete_log_capture")
        if input_identity(workspace, command) != inputs_before:
            reasons.append("execution_inputs_changed")
        if tree_hash(workspace) != baseline:
            reasons.append("source_changed")
        if process.returncode != 0:
            reasons.append("process_failed")
        generated_outputs = {}
        if command.outputs and not reasons:
            try:
                generated_outputs = output_hashes(command, generated)
            except VerificationPreparationError as exc:
                reasons.append("build_outputs_missing_or_invalid")
                output += "\n" + str(exc)
        if command.outputs and not reasons:
            self._publish_outputs(command, workspace, generated)
        code = process.returncode if process.returncode is not None else -1
        if reasons:
            code = code or 1
            output += "\nController verification rejected: " + ", ".join(reasons) + "."
        return CheckResult(argv=command.argv, cwd=command.cwd, exit_code=code, output=output,
                           process_exit_code=process.returncode, failure_reasons=reasons,
                           test_runner=runner, report_status=report_status,
                           attachments=attachments, capture_policy_hash=policy_hash, attachment_capture=capture,
                           duration=time.monotonic() - start, source_hash=baseline,
                           environment_hash=environment.fingerprint if environment else "host",
                           environment_resolution=environment.resolution if environment else {},
                           command_hash=digest(command.model_dump()),
                           effective_argv=argv, checker_version=CHECKER_VERSION, input_hash=inputs_before,
                           runtime_config_hash=runtime_config, logs=log_refs,
                           generated_outputs=generated_outputs,
                           tests=tests, skipped=skipped, timed_out=timed_out, test_ids=test_ids,
                           passed_test_ids=passed_test_ids, report=report)

    def _release_resolved_capture(self, rid, result):
        import json
        store = self.resources.store
        with store.connect() as db:
            rows = list(checkpoint_query_db(db, "SELECT key,slot_order AS data FROM checkpoint_records WHERE run_id=? AND substr(key,1,17)='evidence/capture/'", (rid,), wire_index=1))
        for row in rows:
            saved = json.loads(row["data"])
            if (saved.get("hold") and saved.get("command_hash") == result.command_hash
                    and saved.get("source_hash") == result.source_hash):
                # Persist the successful replacement before releasing its old scratch.
                store.checkpoint(rid, row["key"], {**saved, "resolved_by": result.model_dump(), "status": "resolved"})
                self.resources.release_holds([saved["hold"]])

    def _publish_outputs(self, command, workspace, generated):
        """Publish only a successful, validated build; failed builds retain old files."""
        from .build_publication import BuildPublication
        BuildPublication(self.resources).publish(command, workspace, generated)


def passed(results: list[CheckResult]) -> bool:
    return bool(results) and all(r.exit_code == 0 and not r.timed_out and not r.failure_reasons
                                 and r.process_exit_code in {None, 0} for r in results)
