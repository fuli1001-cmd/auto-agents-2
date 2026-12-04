from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shlex
import shutil
import sys
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .artifacts import ArtifactStore
from .browser_proxy import browser_install, browser_install_timeout
from .conda_proxy import conda_download
from .config import ConfigStore
from .dependencies import copy_execution_source, manifest_reference, pip_inputs
from .diagnostics import DiagnosticOperation, current_diagnostics
from .errors import (
    AA2Error,
    DependencyResolutionError,
    DependencySolverError,
    EnvironmentCommandError,
    PolicyViolation,
    RetryableInfrastructureError,
    ToolchainUnavailable,
)
from .environment_generation import LOCK as LOCK_GENERATOR, NAMES as GENERATOR_OUTPUTS, TYPES as TYPE_GENERATOR
from .evidence import RUNTIME_CACHES
from .installation_evidence import has_installation_record, save_installation
from .installation_failure import command_failure
from .logs import capture_diagnostics
from .progress import capture_output
from .readview import sensitive_values
from .resources import ResourceManager
from .sandbox import SandboxRunner
from .shared_cache import SharedCache, local_directory
from .store import Store
from .toolchain import require_executable
from .util import SECRET, async_file_lock, atomic_write, contained, digest, identifier, scrub_text, write_json
from .workspace import files, input_entry, tree_hash


@dataclass(frozen=True)
class Environment:
    prefix: Path
    fingerprint: str
    resolution: dict = field(default_factory=dict)
    candidate_source: dict = field(default_factory=dict)

    def execution_binding(self):
        return {"fingerprint": self.fingerprint, **({"prefix": str(self.prefix),
            "candidate_source": self.candidate_source} if self.candidate_source else {})}

    def variables(self, scratch: Path) -> dict[str, str]:
        # Target checks are headless. Inheriting WSLg/desktop endpoints can freeze
        # Chromium's frame clock even though DOM evaluation continues to work.
        env = {k: v for k, v in os.environ.items() if k not in {
            "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"}
               and not SECRET.search(k)}
        env.update(PATH=str(self.prefix / "bin") + os.pathsep + env.get("PATH", ""),
                   CONDA_PREFIX=str(self.prefix), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
                   XDG_CACHE_HOME=str(scratch / "cache"), TMPDIR=str(scratch),
                   npm_config_cache=str(scratch / "npm-cache"), npm_config_update_notifier="false",
                   NEXT_TELEMETRY_DISABLED="1", PLAYWRIGHT_BROWSERS_PATH="0")
        # Proxy clients disagree on CIDR/wildcard syntax. Validation servers always
        # bind loopback; explicit entries keep their probes off external proxies.
        bypass = list(dict.fromkeys(part.strip() for name in ("no_proxy", "NO_PROXY", "npm_config_no_proxy", "npm_config_noproxy")
                                    for part in env.get(name, "").split(",") if part.strip()))
        bypass = list(dict.fromkeys([*bypass, "127.0.0.1", "localhost", "[::1]", "::1"]))
        for name in ("no_proxy", "NO_PROXY", "npm_config_no_proxy", "npm_config_noproxy"):
            if name != "npm_config_no_proxy" or name in env:
                env[name] = ",".join(bypass)
        return env


def node_dependency_inputs(workspace, *, source_paths=None):
    selected = files(workspace) if source_paths is None else (workspace / name for name in source_paths)
    manifests = sorted(p for p in selected if p.name in {"package.json", ".npmrc"})
    dependency_inputs = [(p.relative_to(workspace).as_posix(), digest(p.read_bytes())) for p in manifests]
    for manifest in manifests:
        if manifest.name != "package.json":
            continue
        data = json.loads(manifest.read_text())
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            for value in data.get(section, {}).values():
                if isinstance(value, str) and value.startswith("file:"):
                    path = (manifest.parent / value.removeprefix("file:")).resolve()
                    if not path.is_relative_to(workspace.resolve()) or not path.exists():
                        raise AA2Error("Local npm dependency must exist inside the execution workspace")
                    dependency_inputs.append((path.relative_to(workspace).as_posix(), input_entry(path, workspace)))
    return dependency_inputs


def conda_toolchain_dependencies(dependencies, python_version):
    """Add only the controller's missing preparation tools; keep project specs intact.

    Recognize package names before MatchSpec constraints, including channel-qualified
    and bracket forms. This does not parse or relax the solver's version constraints.
    """
    names = set()
    for spec in dependencies:
        name = re.match(r"([a-zA-Z0-9_.-]+)(?=[\s=<>!~\[]|$)", spec.rsplit("::", 1)[-1].strip())
        if name:
            names.add(name[1])
    return [spec for name, spec in (("python", f"python={python_version}"), ("pip", "pip"))
            if name not in names]



def dependency_source_inputs(workspace, cfg, environment_file="", requirements_file="", *, protected=()):
    """Read the exact manifest/local-input selection used by environment preparation."""
    conda_name, pip_name = environment_file or cfg.environment_file, requirements_file or cfg.requirements_file
    manifest_reference(conda_name, "environment_file")
    manifest_reference(pip_name, "requirements_file")
    conda_file = workspace / conda_name if conda_name else None
    if conda_file is None and (workspace / "environment.yml").exists():
        conda_file = workspace / "environment.yml"
    if conda_file and (not conda_file.resolve().is_relative_to(workspace.resolve()) or not conda_file.is_file()):
        raise AA2Error("environment_file must refer to an existing file inside the execution workspace")
    conda_document, extra_pip, controller_dependencies = None, [], []
    if conda_file:
        try:
            conda_document = yaml.safe_load(conda_file.read_text())
            if not isinstance(conda_document, dict):
                raise ValueError("Expected a mapping")
            dependencies = conda_document.get("dependencies", [])
            if not isinstance(dependencies, list):
                raise ValueError("Expected a dependency list")
            for dependency in dependencies:
                if isinstance(dependency, dict):
                    if set(dependency) != {"pip"} or not isinstance(dependency["pip"], list):
                        raise ValueError("Unsupported Conda dependency section")
                    extra_pip.extend(dependency["pip"])
                elif not isinstance(dependency, str):
                    raise ValueError("Invalid Conda dependency")
            if not all(isinstance(line, str) for line in extra_pip):
                raise ValueError("Invalid pip entries")
            conda_document["dependencies"] = [d for d in dependencies if isinstance(d, str)]
            controller_dependencies = conda_toolchain_dependencies(conda_document["dependencies"], cfg.python_version)
            conda_document["dependencies"].extend(controller_dependencies)
        except (ValueError, AttributeError, yaml.YAMLError) as exc:
            raise AA2Error("Invalid Conda environment document") from exc
    inputs = pip_inputs(workspace, pip_name, extra_pip, protected=protected)
    return conda_file, conda_document, controller_dependencies, inputs

class EnvironmentManager:
    async def generate_candidate_lock(self, binding, environment, directory="."):
        """Resolve a declared lock on the same candidate; do not authorize npm ci."""
        from .candidate_workspace import CandidateWorkspace, derivation_scope
        candidates = CandidateWorkspace(self.store, self.resources)
        ref = binding.candidate
        source = Path(ref.source)
        work = source if directory == "." else contained(source, directory)
        lock = work / GENERATOR_OUTPUTS[LOCK_GENERATOR]
        if lock.exists():
            raise PolicyViolation("Lock generation requires an absent declared output")
        expected = candidates.execution_binding(ref, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise PolicyViolation("Lock generation input binding changed")
        intent = candidates.begin_derivation(ref, generator=LOCK_GENERATOR, version="1",
            outputs=[lock.relative_to(source).as_posix()], execution=True)
        completion = {}
        # A file mount grants exactly this output, not its parent source directory.
        # An empty placeholder is not a lock or resolver evidence.
        atomic_write(lock, b"", 0o644)
        try:
            with derivation_scope(binding, candidates, intent), self.resources.temporary("candidate-lock") as scratch:
                await self._npm_command([str(environment.prefix / "bin/npm"), "install", "--package-lock-only", "--ignore-scripts"],
                    work, environment.variables(scratch), [lock, scratch], [environment.prefix],
                    environment, completion=completion)
        except EnvironmentCommandError as exc:
            if (exc.evidence.get("outcome") == "nonzero_exit" and exc.evidence.get("capture_status") == "complete"
                    and completion.get("status") == "cleaned"):
                from .candidate_environment_failure import retain_lock_failure
                observation = retain_lock_failure(candidates, ref, intent, exc.evidence, completion, environment)
                exc.evidence = {**exc.evidence, "candidate_failed_generator": observation}
            raise
        from .node_inputs import lock_inputs
        lock_inputs(work, lock)
        return candidates.finish_derivation(ref, intent, cleanup=completion)

    async def install_candidate_node(self, binding, environment, directory=".", *, completion=None, prepare_browsers=True):
        """Install resolved inputs after the current seal's supplemental review."""
        from .candidate_workspace import CandidateWorkspace, execution_scope
        candidates = CandidateWorkspace(self.store, self.resources)
        ref = binding.candidate
        expected = candidates.execution_binding(ref, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise PolicyViolation("Node installation input binding changed")
        source = Path(ref.source)
        work = source if directory == "." else contained(source, directory)
        if not (work / "package-lock.json").is_file():
            raise PolicyViolation("Candidate npm ci requires a sealed and reviewed lock")
        completion = {} if completion is None else completion
        try:
            with execution_scope(binding, candidates):
                await self.install_node(work, environment, frozen=True, completion=completion,
                    **({"prepare_browsers": False} if not prepare_browsers else {}))
        except EnvironmentCommandError as exc:
            from .candidate_install_failure import authored_lock, retain_ci_failure
            if (exc.evidence.get('outcome') == 'nonzero_exit' and exc.evidence.get('capture_status') == 'complete'
                    and completion.get('status') == 'cleaned' and authored_lock(candidates, ref, directory)):
                observation = retain_ci_failure(candidates, binding, directory, exc.evidence, completion, environment)
                exc.evidence = {**exc.evidence, 'candidate_failed_installation': observation}
            raise
        candidates.verify_seal(ref, ref.seal)

    async def generate_candidate_types(self, binding, environment, directory="."):
        """Next declarations are a finite generator operation with their own seal."""
        from .candidate_workspace import CandidateWorkspace, derivation_scope, execution_path, execution_scope
        candidates = CandidateWorkspace(self.store, self.resources)
        ref = binding.candidate
        source = Path(ref.source)
        work = source if directory == "." else contained(source, directory)
        expected = candidates.execution_binding(ref, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise PolicyViolation("Type generation input binding changed")
        with execution_scope(binding, candidates):
            package = execution_path(work / "node_modules/next/package.json")
            if not package.is_file() or not (work / "tsconfig.json").exists():
                return ref, None
            version = json.loads(package.read_text())["version"]
        if tuple(int(n) for n in re.findall(r"\d+", version)[:2]) < (15, 5):
            return ref, None
        declaration = work / GENERATOR_OUTPUTS[TYPE_GENERATOR]
        if declaration.exists() and declaration.read_text().strip() and "This file should not be edited" not in declaration.read_text():
            raise PolicyViolation("Generated type target contains custom declarations")
        intent = candidates.begin_derivation(ref, generator=TYPE_GENERATOR, version=version,
            outputs=[declaration.relative_to(source).as_posix()], execution=True)
        if not declaration.exists():
            atomic_write(declaration, b"", 0o644)
        completion = {}
        with derivation_scope(binding, candidates, intent), self.resources.temporary("candidate-types") as scratch:
            await self._command([str(environment.prefix / "bin/node"), str(work / "node_modules/next/dist/bin/next"), "typegen"],
                work, environment.variables(scratch), [scratch, work / ".next", declaration], [environment.prefix],
                timeout=120, completion=completion)
        return candidates.finish_derivation(ref, intent, cleanup=completion)

    async def ensure_candidate(self, binding, profile, environment_file="", requirements_file=""):
        """Install only after this candidate's protection gate, retaining source identity."""
        from .candidate_workspace import CandidateWorkspace, execution_scope
        from .faults import StateConflict
        candidates = CandidateWorkspace(self.store, self.resources)
        expected = candidates.execution_binding(binding.candidate, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise StateConflict("Environment preparation binding changed")
        with execution_scope(binding, candidates):
            environment = await self.ensure(Path(binding.candidate.source), profile, environment_file, requirements_file)
        candidates.verify_seal(binding.candidate, binding.seal)
        return environment

    async def ready_candidate(self, binding, profile, environment_file="", requirements_file=""):
        """Use the same input recipe, but never create or repair an environment."""
        from .candidate_workspace import CandidateWorkspace, execution_scope
        from .faults import StateConflict
        candidates = CandidateWorkspace(self.store, self.resources)
        expected = candidates.execution_binding(binding.candidate, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise StateConflict('Ready environment lookup changed its exact candidate binding')
        with execution_scope(binding, candidates):
            environment = await self.ensure(Path(binding.candidate.source), profile, environment_file, requirements_file,
                                            ready_only=True)
        candidates.verify_seal(binding.candidate, binding.seal)
        return environment

    def ready_observation(self, binding, profile, environment, environment_file="", requirements_file="", *, _platform=None):
        """Read current cache facts for the exact recipe; this is not acceptance."""
        from .candidate_workspace import CandidateWorkspace, execution_scope
        from .environment_evidence import read
        from .faults import StateConflict
        candidates = CandidateWorkspace(self.store, self.resources)
        expected = candidates.execution_binding(binding.candidate, binding.commands, mounts=binding.mounts,
                                                 environment=binding.environment)
        if binding != expected:
            raise StateConflict('Ready observation lost its actual candidate execution input')
        try:
            with execution_scope(binding, candidates):
                fingerprint, source_binding, _, _, _ = self._preparation_input(Path(binding.candidate.source), profile,
                    environment_file, requirements_file, _platform=_platform)
            prefix = environment.prefix
            if (prefix != self._selected_prefix(fingerprint, strict=True) or prefix.absolute() != prefix.resolve()
                    or environment.resolution or environment.candidate_source != source_binding):
                raise StateConflict('Ready observation changed its owned prefix/source recipe')
            before = prefix.stat(follow_symlinks=False)
            raw = read(prefix / 'aa2-ready.json')
            ready = json.loads(raw)
            if (ready['fingerprint'] != fingerprint or self.installed_identity(prefix) != environment.fingerprint
                    or not self.valid(prefix, fingerprint) or not self.valid(prefix, environment.fingerprint)
                    or not has_installation_record(prefix)):
                raise StateConflict('Ready observation lacks exact current input/installation evidence')
            after = prefix.stat(follow_symlinks=False)
            if ((before.st_dev, before.st_ino, before.st_mode) != (after.st_dev, after.st_ino, after.st_mode)
                    or read(prefix / 'aa2-ready.json') != raw or prefix != self._selected_prefix(fingerprint, strict=True)):
                raise StateConflict('Ready observation changed during its complete read')
            return {'version': 1, 'input_fingerprint': fingerprint,
                'environment': {'prefix': str(prefix), 'fingerprint': environment.fingerprint,
                    'resolution': {}, 'candidate_source': source_binding},
                'directory_identity': [after.st_dev, after.st_ino, after.st_mode],
                'ready_hash': digest(raw), 'ready_bytes': len(raw.encode()),
                'installation_hash': ready['installation_hash']}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict('Ready observation evidence is missing or changed; no installer fallback') from exc

    async def install_browser(self, workspace, cache, scratch):
        """One project-local install. The recovery controller decides subsequent attempts."""
        from .browser_cache import local_chromium_ready
        from .candidate_workspace import require_execution_access
        require_execution_access(workspace, self.root)
        env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": str(cache), "TMPDIR": str(scratch)}
        config = self.config.load()
        families = ["chromium"]
        argv, env, proxy_secrets = browser_install(config, [sys.executable, "-m", "playwright"], families, env)
        with DiagnosticOperation(self.store, self.resources, "prototype-browser/" + str(cache)) as operation:
            start = len(operation.logs)
            try:
                await self._command(argv, workspace, env, [cache, scratch],
                                    timeout=browser_install_timeout(config, families), log_secrets=proxy_secrets)
            except EnvironmentCommandError as exc:
                # Preserve this caller's existing bounded installer-retry policy;
                # the shared observation itself grants no such authority.
                raise RetryableInfrastructureError(str(exc), evidence=exc.evidence) from exc
            if not local_chromium_ready(cache):
                secrets = [*proxy_secrets, *(v for k, v in env.items() if SECRET.search(k)),
                           *sensitive_values(workspace, config.sensitive_paths)]
                raise RetryableInfrastructureError("Browser installation is missing complete controller Chromium components",
                    evidence=command_failure(argv, workspace, outcome="postcondition_failed", exit_code=0,
                        capture_status="complete", logs=operation.logs[start:], secrets=secrets))

    def __init__(self, config: ConfigStore, sandbox: SandboxRunner, *, store: Store | None = None):
        self.config, self.sandbox = config, sandbox
        self.root = config.project / ".aa2"
        self.store = Store(config.project) if store is None else store
        self.resources = ResourceManager(self.store, config.load().cleanup)
        self.shared = SharedCache(config)

    def _preparation_input(self, workspace, profile, environment_file="", requirements_file="", *, _platform=None):
        from .candidate_workspace import current_execution, require_execution_access
        require_execution_access(workspace, self.root)
        candidate = current_execution()
        cfg = self.config.load().environment
        conda_file, conda_document, controller_dependencies, inputs = dependency_source_inputs(
            workspace, cfg, environment_file, requirements_file, protected=self.config.load().sensitive_paths)
        local = inputs.local
        source_binding = ({"version": 1, "source": str(workspace), "seal": candidate.seal,
            "local": local, "editable": any(line.startswith("-e ") and "{AA2_SOURCE}" in line
                                             for line in inputs.requirements),
            "local_roots": inputs.local_roots, "local_inputs": inputs.local_paths,
            "source_paths": inputs.source_paths} if candidate else {})
        fingerprint = digest({"format": 4, "platform": platform.platform() if _platform is None else _platform, "python": cfg.python_version,
                              "node": cfg.node_version, "profile": profile, "manifests": inputs.manifests,
                              "resolver_configuration": digest({k: v for k, v in os.environ.items()
                                                                  if k.startswith(("PIP_", "CONDA_"))}),
                              "conda": conda_file.read_text() if conda_file else "",
                              **({"controller_dependencies": {"version": 1, "added": controller_dependencies}}
                                 if controller_dependencies else {}),
                              "requirements": inputs.requirements, "constraints": inputs.constraints,
                              "local_paths": inputs.local_paths, "source_paths": inputs.source_paths,
                              "private_source": [str(workspace), tree_hash(workspace)] if local else None,
                              **({"candidate_source": source_binding} if local and candidate else {}),
                              **({"source_copy_version": 2} if local else {})})
        return fingerprint, source_binding, conda_file, conda_document, inputs

    def _selected_prefix(self, fingerprint, *, strict=False):
        from .environment_evidence import read

        default = self.root / "environments" / fingerprint
        location = self.root / "environment-records" / fingerprint / "instance.json"
        if not strict and not location.is_file():
            return default
        try:
            selected = Path(json.loads(read(location) if strict else location.read_text())["prefix"])
            if selected.parent == default.parent:
                return selected
            raise ValueError("Environment instance is outside its owned prefix root")
        except FileNotFoundError:
            return default
        except (OSError, ValueError, KeyError, TypeError):
            if strict:
                raise
            return default

    async def ensure(self, workspace: Path, profile: str, environment_file="", requirements_file="", *, ready_only=False) -> Environment:
        if self.store.readonly and not ready_only:
            raise PolicyViolation("Read-only environment inspection requires ready-only lookup")
        fingerprint, source_binding, conda_file, conda_document, inputs = self._preparation_input(
            workspace, profile, environment_file, requirements_file)
        local = inputs.local
        location = self.root / "environment-records" / fingerprint / "instance.json"
        run = self.store.current(unfinished=True)
        lock = (nullcontext() if self.store.readonly else
                async_file_lock(self.root / "environment-locks" / f"{fingerprint}.lock"))
        async with lock:
            prefix = self._selected_prefix(fingerprint, strict=self.store.readonly)
            if ready_only:
                from .faults import StateConflict
                if prefix.absolute() != prefix.resolve():
                    raise StateConflict('Ready environment lookup requires its owned canonical prefix')
                try:
                    before = prefix.stat(follow_symlinks=False)
                    identity = before.st_dev, before.st_ino, before.st_mode
                except FileNotFoundError:
                    identity = None
            if self.valid(prefix, fingerprint) and has_installation_record(prefix):
                if ready_only:
                    try:
                        environment = Environment(prefix, self.installed_identity(prefix), candidate_source=source_binding)
                        after = prefix.stat(follow_symlinks=False)
                        if (identity != (after.st_dev, after.st_ino, after.st_mode)
                                or not self.valid(prefix, fingerprint) or not self.valid(prefix, environment.fingerprint)
                                or not has_installation_record(prefix)):
                            raise StateConflict('Ready environment changed while verifying its exact installed input')
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise StateConflict('Ready environment evidence disappeared or changed; do not reinstall') from exc
                    if not self.store.readonly:
                        self.resources.register(prefix, "environment", run["id"] if run else None)
                    return environment
                self.resources.register(prefix, "environment", run["id"] if run else None)
                return Environment(prefix, self.installed_identity(prefix), candidate_source=source_binding)
            if ready_only:
                raise StateConflict('Selected environment is not ready with verified installation evidence; no installer was started')
            # A corrupt or interrupted instance can still be referenced by recovery records.
            if prefix.exists():
                prefix = prefix.with_name(fingerprint + "-" + identifier("instance"))
            ready = prefix / "aa2-ready.json"
            self.resources.register(prefix, "environment", run["id"] if run else None)
            with self.resources.temporary("pip-inputs") as scratch:
                source = prefix / "aa2-source" if local else workspace
                requirements, constraints = inputs.rendered(source)
                constraint_file = scratch / "constraints.txt"
                atomic_write(constraint_file, constraints)
                pip_file = scratch / "requirements.txt" if inputs.requirements else None
                if pip_file:
                    atomic_write(pip_file, f"-c {constraint_file}\n" + requirements)
                selected_conda = conda_file
                if conda_document is not None:
                    selected_conda = scratch / "environment.yml"
                    atomic_write(selected_conda, yaml.safe_dump(conda_document))
                try:
                    await self._prepare(prefix, ready, fingerprint, profile, selected_conda, pip_file, workspace, [], local, inputs)
                except DependencyResolutionError as exc:
                    annotated = DependencyResolutionError(
                        f"Conda manifest {conda_file.relative_to(workspace)}: {exc}", evidence=exc.evidence)
                    completion = getattr(exc, 'command_completion', None)
                    if completion is not None:
                        annotated.command_completion = deepcopy(completion)
                    raise annotated from exc
            write_json(location, {"prefix": str(prefix)})
        return Environment(prefix, self.installed_identity(prefix), candidate_source=source_binding)

    async def with_resolution(self, workspace: Path, environment: Environment, *, completion=None, observation=None,
                              result_observation=None, offline=False) -> Environment:
        from .environment_evidence import capture_resolution
        evidence = await capture_resolution(self, workspace, environment,
            **({"completion": completion} if completion is not None else {}),
            **({"observation": observation} if observation is not None else {}),
            **({"result_observation": result_observation} if result_observation is not None else {}),
            **({"offline": True} if offline else {}))
        return Environment(environment.prefix, environment.fingerprint, evidence, environment.candidate_source)

    @staticmethod
    def integrity(prefix: Path) -> str:
        # Interpreter, packages, copied source and resolved locks; writable caches are excluded.
        return digest(["prefix-v3", input_entry(prefix, prefix, excluded=RUNTIME_CACHES,
                                              omitted={prefix / "aa2-ready.json"})])

    @staticmethod
    def installed_identity(prefix: Path) -> str:
        ready = json.loads((prefix / "aa2-ready.json").read_text())
        return digest(["installed-v3", ready["fingerprint"], ready["integrity"]])

    @classmethod
    def valid(cls, prefix: Path, fingerprint: str) -> bool:
        try:
            ready = json.loads((prefix / "aa2-ready.json").read_text())
            if not isinstance(ready, dict) or any(not isinstance(ready.get(key), str)
                    for key in ("fingerprint", "integrity")):
                return False
            return (fingerprint in {ready.get("fingerprint"), cls.installed_identity(prefix)} and (prefix / "bin/python").is_file()
                    and ready.get("integrity") == cls.integrity(prefix))
        except (OSError, ValueError, KeyError, RecursionError):
            return False

    async def _command(self, argv, workspace, env, writes, reads=(), timeout=1800, *, conda_manifest=False,
                       npm_resolution=False, machine=False, cache_writes=(), completion=None,
                       conda_config_probe=False, log_secrets=(), offline=False):
        if offline and self.sandbox.test_unconfined:
            raise PolicyViolation("Offline environment commands require network isolation")
        from .candidate_environment_prerequisite import forbid_readiness_command
        forbid_readiness_command()
        from .candidate_workspace import require_execution_access
        require_execution_access(workspace, self.root)
        from .candidate_generator_recheck import before_command
        before_command(self.store, argv, workspace, env=env)
        options = {"cache_writes": list(cache_writes)} if cache_writes else {}
        if offline or conda_config_probe:
            options["network"] = False
        if offline:
            options["discover_git"] = False
        from .candidate_environment_prerequisite import readiness_command
        metadata_launch = readiness_command(self, argv, workspace, env, writes, reads,
            {'timeout': timeout, 'machine': machine, 'conda_manifest': conda_manifest,
             'npm_resolution': npm_resolution, 'cache_writes': list(cache_writes)})
        from .candidate_initial_environment_runtime import before_command as initial_repair_command
        initial_launch = initial_repair_command(self, argv, workspace)
        if metadata_launch is not None and initial_launch is not None:
            from .faults import StateConflict
            raise StateConflict('Environment command cannot borrow another preparation owner')
        if metadata_launch is not None or initial_launch is not None:
            options['_incident_launch'] = metadata_launch or initial_launch
        logs = []
        secrets = [*log_secrets, *(v for k, v in env.items() if SECRET.search(k)),
                   *sensitive_values(workspace, self.config.load().sensitive_paths)]
        artifacts = ArtifactStore(self.root)
        def retain(refs):
            run = self.store.current(unfinished=True)
            operation = current_diagnostics.get()
            if operation:
                operation.capture(refs)
            elif run:
                self.store.checkpoint(run["id"], "environment/logs/" + identifier("command"),
                                      {"logs": refs, "exit_code": process.returncode})
        try:
            from .delivery_design_reentry import require_task_inspection_dispatch
            require_task_inspection_dispatch()
            process = await self.sandbox.spawn(argv, workspace, env, [p for p in writes if p not in cache_writes], list(reads), **options)
        except OSError as exc:
            # The spawn boundary observed an OS failure; no untrusted exception
            # text or assumed dependency diagnosis becomes a repair permission.
            raise EnvironmentCommandError("Environment command could not start", evidence=command_failure(
                argv, workspace, outcome="start_failed", capture_status="not_started", secrets=secrets)) from exc
        observed_failure = None
        stdout = stderr = None
        try:
            async with asyncio.timeout(timeout):
                if conda_config_probe:
                    stdout, _ = await capture_output(process, machine_limit=1024 * 1024)
                    return stdout if process.returncode == 0 else b""
                if machine:
                    stdout, stderr = await capture_output(process)
                else:
                    stdout, stderr, logs = await capture_diagnostics(process, self.resources, artifacts, secrets)
                    retain(logs)
            if process.returncode:
                if machine:
                    logs = [artifacts.put(scrub_text(stream.decode(errors="replace"), secrets), "dependency_log")
                            for stream in (stdout, stderr)]
                    retain(logs)
                diagnostic = scrub_text((stdout + b"\n" + stderr).decode(errors="replace"), secrets)
                # Only recognized failures in a declared resolver context reach diagnosis.
                # This grants no edit/retry authority; other failures keep their boundary.
                resolution = re.search(r"(?m)^(?:ResolvePackageNotFound|PackagesNotFoundError|"
                                       r"UnsatisfiableError|LibMambaUnsatisfiableError):[^\n]*", diagnostic)
                failure = DependencyResolutionError if conda_manifest and resolution else EnvironmentCommandError
                if npm_resolution:
                    codes = set(re.findall(r"(?m)^npm (?:error|ERR!) code (\S+)[ \t]*$", diagnostic))
                    rejection = re.search(r"(?m)^npm (?:error|ERR!) code (?:ERESOLVE|ETARGET)\s*$", diagnostic)
                    crash = re.search(r"(?m)^npm (?:error|ERR!) Cannot read properties of null "
                                      r"\(reading 'edgesOut'\)\s*$", diagnostic)
                    if rejection and codes <= {"ERESOLVE", "ETARGET"}:
                        failure, resolution = DependencyResolutionError, rejection
                    elif crash and not codes:
                        failure = DependencySolverError
                if not resolution and re.search(r"CondaHTTPError|ConnectionError|ConnectionResetError|ReadTimeout|ETIMEDOUT|ECONNRESET|EAI_AGAIN", diagnostic):
                    failure = RetryableInfrastructureError
                detail = diagnostic[-2000:]
                if failure is DependencyResolutionError and resolution.group() not in detail:
                    detail = resolution.group() + "\n" + detail
                if failure is DependencySolverError:
                    detail = "Npm resolver crashed on declared package.json/lock inputs; not proof that " \
                             "the manifest is invalid. Diagnose the resolver and dependency graph before repair.\n" + detail
                message = "Dependency preparation failed: " + detail
                classification = {DependencyResolutionError: "declared_resolution", DependencySolverError: "solver_crash",
                                  RetryableInfrastructureError: "transient_transport"}.get(failure, "unknown")
                observed_failure = failure(message, evidence=command_failure(argv, workspace, outcome="nonzero_exit",
                    exit_code=process.returncode, classification=classification, capture_status="complete",
                    logs=logs, secrets=secrets))
                raise observed_failure
            return stdout.decode(errors="replace")
        except TimeoutError as exc:
            raise RetryableInfrastructureError("Dependency preparation timed out", evidence=command_failure(
                argv, workspace, outcome="timed_out", classification="transient_transport",
                capture_status="incomplete", logs=logs, secrets=secrets)) from exc
        finally:
            await self.sandbox.stop(process)
            if metadata_launch is not None:
                metadata_launch.observe(process, stdout, stderr, secrets)
            if initial_launch is not None:
                initial_launch.observe(process)
            if observed_failure is not None and process.cleanup_confirmed:
                # Controller-only handoff, separate from the public v2 failure
                # wire. A caller may durably bind it to its own preparation
                # attempt; it grants no retry, source write or acceptance.
                observed_failure.command_completion = {
                    "version": 1, "observation": deepcopy(observed_failure.evidence),
                    "cleanup_record": str(process.record), "cleanup_confirmed": True,
                    "returncode": process.returncode}
            if completion is not None and process.cleanup_confirmed:
                completion.update(status="cleaned", identity=str(process.record), returncode=process.returncode)

    async def _prepare(self, prefix, ready, fingerprint, profile, conda_file, pip_file, workspace, dependencies, local, inputs=None):
        async with self.shared.downloads(("conda", "pip")) as caches:
            return await self._prepare_cached(prefix, ready, fingerprint, profile, conda_file, pip_file,
                                              workspace, dependencies, local, inputs, caches)

    async def _prepare_cached(self, prefix, ready, fingerprint, profile, conda_file, pip_file, workspace, dependencies, local, inputs, caches):
        with DiagnosticOperation(self.store, self.resources, "prepare/" + str(prefix)) as operation:
            config = self.config.load()
            cfg = config.environment
            from .resolution import load_resolution, save_resolution
            records = self.root / "environment-records" / fingerprint
            resolution_record = load_resolution(records) if not local else None
            conda = require_executable("conda", cfg.conda)
            if prefix.exists():
                shutil.rmtree(prefix)
            prefix.mkdir(parents=True)
            cache = caches.get("conda", self.root / "cache/conda")
            cache.mkdir(parents=True, exist_ok=True)
            run = self.store.current(unfinished=True)
            if not caches:
                self.resources.register(cache, "cache", run["id"] if run else None)
            else:
                self.store.event(run["id"] if run else None, "cache.downloads", {"paths": {k: str(v) for k, v in caches.items()}})
            records = self.root / "environment-records" / fingerprint
            with self.resources.temporary("environment") as scratch:
                environment = Environment(prefix, fingerprint)
                env = environment.variables(scratch)
                env.pop("CONDA_PREFIX", None)
                env.update(CONDA_PKGS_DIRS=str(cache), PIP_CACHE_DIR=str(caches.get("pip", scratch / "pip")), CONDA_ALWAYS_COPY="true")
                replay_lock = resolution_record is not None
                saved_pip, saved_conda = scratch / "saved-pip.lock", scratch / "saved-conda.lock"
                if replay_lock:
                    atomic_write(saved_pip, resolution_record["pip"])
                    atomic_write(saved_conda, resolution_record["conda"])
                if replay_lock:
                    argv = [conda, "create", "-y", "--copy", "-p", str(prefix), "--file", str(saved_conda)]
                elif conda_file:
                    argv = [conda, "env", "create", "-p", str(prefix), "-f", str(conda_file)]
                else:
                    argv = [conda, "create", "-y", "--copy", "-p", str(prefix), f"python={cfg.python_version}", "pip", "pytest"]
                    if profile in {"node", "python-node", "react", "next", "python-react", "python-next"}:
                        argv += [f"nodejs={cfg.node_version}", "--channel", "conda-forge"]
                reads = [Path(conda).resolve().parent.parent]
                if conda_file:
                    reads.append(conda_file.parent)
                if records.exists():
                    reads.append(records)
                await conda_download(self, config, argv, workspace, env, [prefix, cache, scratch], reads,
                                     conda_manifest=bool(conda_file) and not replay_lock,
                                     cache_writes=list(caches.values()))
                if not shutil.which(str(prefix / "bin/python"), path=env["PATH"]):
                    raise ToolchainUnavailable("project Python", "missing",
                        "Conda 安装后缺少该项目环境的可执行 Python；保留安装记录，核对环境清单和安装结果后重建独立实例")
                install_workspace = workspace
                if local:
                    # Editable bindings live in this private environment and never point into another task.
                    install_workspace = prefix / "aa2-source"
                    copy_execution_source(workspace, install_workspace, inputs)
                if dependencies and pip_file is None:
                    pip_file = scratch / "dependencies.txt"
                    atomic_write(pip_file, "\n".join(dependencies) + "\n")
                report_path, installation_logs = None, []
                if pip_file:
                    if replay_lock and not saved_pip.is_file():
                        raise AA2Error("Recorded pip resolution is missing; preserving the previous environment identity")
                    constraints = ["-c", str(saved_pip)] if replay_lock else []
                    report_path = scratch / "pip-install-report.json"
                    log_start = len(operation.logs)
                    await self._command([str(prefix / "bin/python"), "-m", "pip", "install", "--report", str(report_path),
                                         "--verbose", "-r", str(pip_file), *constraints],
                                        install_workspace, env, [prefix, scratch], [prefix, pip_file.parent, *reads], cache_writes=list(caches.values()))
                    installation_logs = operation.logs[log_start:]
                await self._command([str(prefix / "bin/python"), "-m", "pip", "check"],
                                    workspace, env, [scratch], [prefix], timeout=60)
                identity = await self._command([str(prefix / "bin/python"), "-c", "import sys; print(sys.prefix)"],
                                               workspace, env, [scratch], [prefix], timeout=30, machine=True)
                if Path(identity.strip()).resolve() != prefix.resolve():
                    raise ToolchainUnavailable("project Python", "prefix_mismatch", "保留该环境并修复解释器前缀；不能改用系统 Python")
                frozen = await self._command([str(prefix / "bin/python"), "-m", "pip", "freeze"], workspace, env, [scratch], [prefix], timeout=30, machine=True)
                explicit = await self._command([conda, "list", "--explicit", "-p", str(prefix)], workspace, env,
                                               [scratch], [prefix, *reads], timeout=30, machine=True)
                if replay_lock:
                    def resolution(text):
                        return sorted(line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#"))
                    if resolution(frozen) != resolution(resolution_record["pip"]):
                        raise AA2Error("Reconstructed pip resolution differs from the saved lock; previous records retained")
                if replay_lock and resolution(explicit) != resolution(resolution_record["conda"]):
                    raise AA2Error("Reconstructed Conda resolution differs from the saved generation")
                installation_hash = save_installation(self, prefix, report_path, installation_logs, workspace=workspace)
                atomic_write(prefix / "aa2-pip.lock", frozen)
                atomic_write(prefix / "aa2-conda.lock", explicit)
                if not local and not replay_lock:
                    save_resolution(records, frozen, explicit)
                write_json(ready, {"fingerprint": fingerprint, "private": local, "installation_hash": installation_hash,
                                   "pip_hash": digest(frozen), "conda_hash": digest(explicit),
                                   "integrity": self.integrity(prefix)})

    async def _npm_command(self, argv, workspace, env, writes, reads, environment, **options):
        # One owned directory per command, not a path named by untrusted stderr.
        # Preserve logs-max (including an explicit 0), registry/TLS and solve settings.
        from .installation_failure import npm_debug_logs
        with self.resources.temporary("npm-diagnostics") as directory:
            variables = {**env, "npm_config_logs_dir": str(directory)}
            try:
                return await self._command(argv, workspace, variables, [*writes, directory], reads,
                                           npm_resolution=True, **options)
            except (EnvironmentCommandError, RetryableInfrastructureError) as exc:
                secrets = [v for k, v in variables.items() if SECRET.search(k)] + sensitive_values(workspace, self.config.load().sensitive_paths)
                debug = npm_debug_logs(directory, ArtifactStore(self.root), secrets)
                operation = current_diagnostics.get()
                if operation:
                    operation.capture(debug["logs"])
                exc.evidence = {**exc.evidence, "runtime_identity": environment.fingerprint,
                                "npm_debug": debug}
                raise

    def offline_node_inputs(self, environment):
        if self.sandbox.test_unconfined:
            raise PolicyViolation("Offline environment commands require network isolation")
        prefix = local_directory(environment.prefix)
        npm = require_executable("project npm", prefix / "bin/npm")
        require_executable("project Node", prefix / "bin/node")
        try:
            cache = (self.shared.existing_download_path("npm") if self.shared.enabled
                     else local_directory(self.root / "cache/npm"))
        except FileNotFoundError as exc:
            raise ToolchainUnavailable("npm cache", "cache_miss", "An existing configured npm cache is required") from exc
        return npm, cache

    @asynccontextmanager
    async def stage_node_cache_only(self, environment: Environment, *, populate, owned_browser_cache=None,
                                    before_launch=None, observation=None, readonly=()):
        """Run offline npm ci in a new managed stage populated with controller-selected inputs.

        The caller supplies the existing runtime and populates the empty source directory.
        A Playwright dependency requires a verified object for its requested spec.
        An explicit owned_browser_cache path permits reads from that root for this call only.
        The stage is temporary and carries no readiness or runtime binding.
        """
        from .browser_cache import BrowserCache
        from .candidate_workspace import current_execution
        from .node_inputs import lock_inputs

        if current_execution() is not None:
            raise PolicyViolation("Offline npm staging requires a separate execution workspace")
        npm, package_cache = self.offline_node_inputs(environment)
        prefix = environment.prefix
        with self.resources.temporary("offline-node") as stage:
            workspace, scratch = stage / "source", stage / "scratch"
            workspace.mkdir(mode=0o700)
            scratch.mkdir(mode=0o700)
            original = workspace.stat()
            populate(workspace)
            current = workspace.stat()
            modules = workspace / "node_modules"
            if (workspace.resolve() != workspace or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
                    or os.path.lexists(modules)):
                raise PolicyViolation("Offline npm requires a fresh staging tree")
            lock = workspace / "package-lock.json"
            if any(p.is_symlink() or not p.is_file() for p in (workspace / "package.json", lock)):
                raise PolicyViolation("Offline npm requires staged package.json and package-lock.json files")
            if any(os.path.lexists(workspace / name) for name in ("npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")):
                raise PolicyViolation("Offline npm requires package-lock.json as the project lock")
            node_dependency_inputs(workspace)
            lock_inputs(workspace, lock)
            variables = {**environment.variables(scratch), "npm_config_cache": str(package_cache),
                         "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1"}
            for key in ("NODE_PATH", "NODE_OPTIONS"):
                variables.pop(key, None)
            if before_launch is not None:
                before_launch()
            completion = {}
            await self._npm_command([npm, "ci", "--offline", "--cache", str(package_cache)], workspace, variables, [modules, scratch],
                                    [prefix, package_cache, *readonly], environment, timeout=900, offline=True, completion=completion)
            if completion.get("status") != "cleaned" or completion.get("returncode") != 0:
                raise PolicyViolation("Offline npm stage lacks confirmed command completion and cleanup")
            browser = BrowserCache(self).stage_cached(workspace, variables, owned_root=owned_browser_cache)
            if observation is not None:
                observation.update(npm=completion, browser=browser)
            yield workspace

    async def install_node(self, workspace: Path, environment: Environment, *, frozen: bool = False, completion=None, prepare_browsers=True):
        from .candidate_workspace import require_execution_access
        require_execution_access(workspace, self.root)
        if not (workspace / "package.json").is_file():
            return
        async with self.shared.downloads(("npm",)) as caches:
            return await self._install_node_cached(workspace, environment, frozen=frozen, caches=caches, completion=completion,
                **({"prepare_browsers": False} if not prepare_browsers else {}))

    async def _install_node_cached(self, workspace: Path, environment: Environment, *, frozen: bool, caches, completion=None, prepare_browsers=True):
        with DiagnosticOperation(self.store, self.resources, "node/" + str(workspace)):
            if not (workspace / "package.json").is_file():
                return
            if any((workspace / p).exists() for p in ("pnpm-lock.yaml", "yarn.lock")):
                raise AA2Error("首期 Node 安装器使用 npm；已有 pnpm/yarn 锁文件需要对应安装器，不能自动改写包管理器")
            package_cache = caches.get("npm", self.root / "cache/npm")
            package_cache.mkdir(parents=True, exist_ok=True)
            run = self.store.current(unfinished=True)
            if not caches:
                self.resources.register(package_cache, "cache", run["id"] if run else None)
            else:
                self.store.event(run["id"] if run else None, "cache.downloads", {"paths": {k: str(v) for k, v in caches.items()}})
            npm = str(environment.prefix / "bin/npm")
            if not Path(npm).exists():
                raise ToolchainUnavailable("project npm", "missing", "在所选项目环境中恢复锁定的 Node/npm 工具链")
            dependency_inputs = node_dependency_inputs(workspace)
            from .node_inputs import lock_inputs
            lock = workspace / "package-lock.json"
            with self.resources.temporary("node") as scratch:
                variables = environment.variables(scratch)
                variables["npm_config_cache"] = str(package_cache)
                if not lock.exists():
                    if frozen:
                        raise AA2Error("发布版本缺少 package-lock.json，必须在隔离工作区补齐并重新验收")
                    staging = scratch / "resolve"
                    staging.mkdir()
                    copy_execution_source(workspace, staging)
                    await self._npm_command([npm, "install", "--package-lock-only", "--ignore-scripts"], staging,
                                        variables, [scratch, package_cache], [environment.prefix], environment,
                                        timeout=900, cache_writes=list(caches.values()))
                    lock_inputs(workspace, staging / "package-lock.json")
                    atomic_write(lock, (staging / "package-lock.json").read_bytes(), 0o644)
                dependency_inputs += lock_inputs(workspace, lock)
                locked_inputs = digest([dependency_inputs, lock.read_bytes().hex()])
                from .candidate_workspace import execution_path
                modules = execution_path(workspace / "node_modules")
                marker = self.root / "node-records" / (digest(str(workspace)) + ".json")
                identity = digest(["node-install-v4/shared=" + str(self.shared.root) if self.shared.enabled else "node-install-v3", environment.fingerprint, dependency_inputs,
                                   self.config.load().environment.playwright_browsers,
                                   (workspace / "package.json").read_text(), lock.read_text()])
                try:
                    installed = json.loads(marker.read_text())
                except (OSError, ValueError):
                    installed = {}
                if not isinstance(installed, dict):
                    installed = {}
                actual = digest(input_entry(modules, modules, excluded=RUNTIME_CACHES)) if modules.exists() else ""
                browsers_valid = True
                if self.shared.enabled and (modules / "playwright/cli.js").is_file():
                    try:
                        browsers_valid = bool(self.shared.browser_reads(workspace))
                    except (OSError, ValueError, KeyError, PolicyViolation):
                        browsers_valid = False
                if installed.get("fingerprint") == identity and installed.get("integrity") == actual and browsers_valid:
                    if not prepare_browsers:
                        raise AA2Error("Bounded candidate npm-ci cannot replace its command receipt with an unrelated full installation marker")
                    if not frozen:
                        await self.prepare_generated_types(workspace, environment)
                    return
                await self._npm_command([npm, "ci"], workspace, variables, [modules, scratch, package_cache],
                                        [environment.prefix], environment, timeout=900, cache_writes=list(caches.values()),
                                        **({'completion': completion} if completion is not None else {}))
                if digest([node_dependency_inputs(workspace) + lock_inputs(workspace, lock), lock.read_bytes().hex()]) != locked_inputs:
                    raise AA2Error("Npm installation inputs changed; installed files retained for reconciliation")
                if not prepare_browsers:
                    if completion is None:
                        raise AA2Error("Bounded npm-ci requires its command completion consumer")
                    completion["node_installation"] = {"kind": "candidate_npm_ci", "workspace": str(workspace),
                        "fingerprint": identity, "integrity": digest(input_entry(modules, modules, excluded=RUNTIME_CACHES)),
                        "browser_preparation": "pending"}
                    return
                await self.prepare_node_browsers(workspace, environment)
                installed_result = {"fingerprint": identity, "integrity": digest(input_entry(modules, modules, excluded=RUNTIME_CACHES))}
                write_json(marker, installed_result)
                if completion is not None:
                    completion["node_installation"] = {"marker": str(marker), "record": installed_result}
                if not frozen:
                    await self.prepare_generated_types(workspace, environment)

    async def prepare_node_browsers(self, workspace: Path, environment: Environment):
        """Install browsers with the locked project's CLI, inside its node_modules.

        Installation precedes the Node readiness marker. Browser binaries are part
        of the same immutable execution-input identity as the installed packages.
        """
        if self.shared.enabled:
            from .browser_cache import BrowserCache
            return await BrowserCache(self).node(workspace, environment)
        from .candidate_workspace import execution_path
        cli = execution_path(workspace / "node_modules/playwright/cli.js")
        if not cli.is_file():
            return
        with self.resources.temporary("node-browsers") as scratch:
            config = self.config.load()
            families = config.environment.playwright_browsers
            argv, variables, proxy_secrets = browser_install(config, [str(environment.prefix / "bin/node"), str(cli)],
                families, environment.variables(scratch))
            await self._command(argv, workspace, variables, [workspace / "node_modules", scratch],
                                [environment.prefix], timeout=browser_install_timeout(config, families),
                                log_secrets=proxy_secrets)

    async def prepare_delivery(self, environment: Environment, command_directories=()):
        """Handoff the verified immutable environment, installing only frozen Node outputs."""
        from .profiles import ProjectProfile
        project = self.config.project
        if environment.prefix.is_relative_to(self.root / "environments") and not self.valid(environment.prefix, environment.fingerprint):
            raise AA2Error("Verified environment integrity changed; preserve it and reverify a new instance before handoff")
        if not (environment.prefix / "bin/python").is_file():
            raise AA2Error("已验证的运行环境缺失；保留发布记录，需恢复该环境后续跑")
        for root in ProjectProfile.detect(project, self.config.load().project_profile).node_roots:
            await self.install_node(root, environment, frozen=True)
        paths = [project / "src", project]
        for directory in command_directories:
            cwd = project if directory == "." else contained(project, directory)
            paths.extend([cwd / "src", cwd])
        python_path = os.pathsep.join(dict.fromkeys(str(p) for p in paths))
        # Editable source copies belong to the environment, never to disposable worktrees.
        atomic_write(self.root / "runtime.sh", "# Generated by aa2; source this file from the project root.\n"
                     + f"export CONDA_PREFIX={shlex.quote(str(environment.prefix))}\n"
                     + f'export PATH={shlex.quote(str(environment.prefix / "bin"))}:"$PATH"\n'
                     + f"export PYTHONPATH={shlex.quote(python_path)}\n"
                     + "export PYTHONNOUSERSITE=1\nunset PYTHONHOME\n", 0o600)

    async def prepare_generated_types(self, workspace: Path, environment: Environment):
        from .candidate_workspace import execution_path
        package = execution_path(workspace / "node_modules/next/package.json")
        if not package.exists() or not (workspace / "tsconfig.json").exists():
            return
        version = json.loads(package.read_text())["version"]
        if tuple(int(n) for n in re.findall(r"\d+", version)[:2]) < (15, 5):
            return  # Older projects retain their existing framework declaration file.
        declaration = workspace / "next-env.d.ts"
        if declaration.is_symlink():
            raise AA2Error("Generated declarations must be local files")
        if declaration.exists() and declaration.read_text().strip() and "This file should not be edited" not in declaration.read_text():
            raise AA2Error("next-env.d.ts contains custom declarations; move these to an application declaration file before regenerating")
        if not declaration.exists():
            atomic_write(declaration, "", 0o644)
        with self.resources.temporary("next-types") as scratch:
            before = digest(declaration.read_bytes())
            await self._command(["node", str(workspace / "node_modules/next/dist/bin/next"), "typegen"], workspace,
                                environment.variables(scratch), [scratch, workspace / ".next", declaration],
                                [environment.prefix], timeout=120)
            after = digest(declaration.read_bytes())
            if before != after:
                run = self.store.current(unfinished=True)
                self.store.event(run["id"] if run else None, "framework.types_prepared",
                                 {"path": str(declaration), "before": before, "after": after, "version": version})
