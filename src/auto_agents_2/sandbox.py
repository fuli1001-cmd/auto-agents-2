from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import PolicyViolation
from .util import atomic_write, identifier


class SandboxRunner:
    """A process-wide read-only host view with explicit, controller-owned write mounts."""

    def __init__(self, state_root: Path, binary: str = "bwrap", *, _test_unconfined: bool = False):
        self.root = state_root.resolve()
        local = Path(sys.executable).parent / binary
        self.binary = shutil.which(binary) or str(local if local.is_file() else Path(binary).expanduser())
        self.test_unconfined = _test_unconfined

    def command(self, argv: list[str], cwd: Path, writable: list[Path],
                readable: list[Path] | None = None, overlays: list[tuple[Path, Path]] | None = None, hidden: list[Path] | None = None, cache_writes=None, readonly_overlays=None, *, discover_git=True) -> list[str]:
        from .candidate_workspace import current_execution, execution_path, generation_outputs
        binding = current_execution()
        runtime_mounts = []
        if binding is not None:
            source = Path(binding.candidate.source)
            for path in writable:
                if (path.is_relative_to(source) and execution_path(path) == path
                        and path not in generation_outputs()):
                    raise PolicyViolation("Formal candidate execution cannot write undeclared source")
            for row in binding.mounts:
                backing, target = Path(row["backing"]), source / row["path"]
                runtime_mounts.append((backing, target, any(path in {backing, target} for path in writable)))
                for path in writable:
                    if path not in {backing, target} and (path.is_relative_to(target) or path.is_relative_to(backing)):
                        relative = path.relative_to(target if path.is_relative_to(target) else backing)
                        if row["role"] == "dependency":
                            from .evidence import NODE_RUNTIME_CACHES
                            if relative.parts[0] not in NODE_RUNTIME_CACHES:
                                raise PolicyViolation("Only declared dependency cache roots may be writable during checks")
                        runtime_mounts.append((backing / relative, target / relative, True))
            writable = [execution_path(path) for path in writable]
            readable = [execution_path(path) for path in readable or []]
            readonly_overlays = [*(readonly_overlays or []), (source.parent / "public-git", source / ".git")]
            local = binding.environment.get("candidate_source", {})
            if local.get("editable"):
                alias = Path(binding.environment["prefix"]) / "aa2-source"
                if local.get("source") != str(source) or not alias.is_dir():
                    raise PolicyViolation("Editable execution alias does not match this candidate")
                readonly_overlays.append((source, alias))
        if self.test_unconfined:
            return argv
        if not Path(self.binary).is_file():
            raise PolicyViolation("bubblewrap 不可用；请在 aa2 专用环境安装后运行 aa2 doctor")
        for source, destination in readonly_overlays or []:
            if (source.absolute() != source.resolve() or not (source.is_dir() or source.is_file())
                    or not source.resolve().is_relative_to(self.root)
                    or destination.absolute() != destination.resolve()
                    or destination == self.root or not destination.is_relative_to(self.root)):
                raise PolicyViolation("Read-only overlays must use owned state subdirectories")
        destinations = [destination for _, destination in readonly_overlays or []]
        if any(left == right or left.is_relative_to(right) or right.is_relative_to(left)
               for index, left in enumerate(destinations) for right in destinations[index + 1:]):
            raise PolicyViolation("Read-only overlay destinations must not overlap")
        cmd = [self.binary, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        user_home = Path.home()
        cmd += ["--tmpfs", str(user_home)]
        for path in hidden or []:
            if path.exists():
                cmd += ["--tmpfs", str(path.resolve())]
        from .config import ConfigStore
        from .shared_cache import SharedCache
        cache = None
        configuration = ConfigStore(self.root.parent)
        if configuration.path.is_file():
            cache = SharedCache(configuration)
            if cache.enabled and cache.root.exists():
                # Configured roots outside /home and /tmp must be hidden too.
                # Only explicit object reads or installer cache writes reopen them.
                cmd += ["--tmpfs", str(cache.root)]
        if cache_writes:
            if cache is None:
                raise PolicyViolation("Shared cache writes require project configuration")
            cache.validate_writes(cache_writes)
        mounts = [Path(sys.prefix).resolve(), cwd.resolve(), *(p.resolve() for p in readable or []),
                  *(backing for backing, _, _ in runtime_mounts)]
        if binding is not None:
            mounts.append(Path(binding.candidate.source))
        implicit = [Path(sys.prefix).resolve()]
        direct = []
        executable = Path(argv[0])
        if executable.is_absolute() and executable.is_file():
            real = executable.resolve()
            if real.is_relative_to(user_home) or real.is_relative_to(Path("/tmp")):
                prefix = next((p for p in (*executable.parents, *real.parents)
                               if p.is_relative_to(user_home) and
                               ((p / "bin/python").exists() or (p / "bin/node").exists())), None)
                mounts.insert(0, prefix or real)
                implicit.append((prefix or real).resolve())
                # A selected environment can contain a Node/npm symlink to a
                # separately installed runtime. Mounting only the link's prefix
                # leaves its target hidden behind the private home view.
                real_prefix = next((p for p in real.parents if p.is_relative_to(user_home)
                                    and ((p / "bin/python").exists() or (p / "bin/node").exists())), None)
                if real_prefix is not None and real_prefix != prefix:
                    mounts.insert(0, real_prefix)
                    implicit.append(real_prefix.resolve())
                if executable != real and not (prefix and executable.is_relative_to(prefix)):
                    direct.append((real, executable))
        for path in [*implicit, *(p for pair in direct for p in pair)]:
            if any(path == h.resolve() or path.is_relative_to(h.resolve()) or h.resolve().is_relative_to(path)
                   for h in hidden or []):
                raise PolicyViolation("Provider runtime mount would expose a protected project root")
        for source, destination in direct:
            cmd += ["--ro-bind", str(source), str(destination)]
        from .workspace import git_environment
        public_git = any(destination == cwd / ".git" for _, destination in readonly_overlays or [])
        metadata = (subprocess.run(["git", "--literal-pathspecs", "-C", str(cwd), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                  capture_output=True, text=True, timeout=10, env=git_environment())
                    if binding is None and discover_git and not public_git else None)
        if metadata is not None and metadata.returncode == 0:
            mounts.append(Path(metadata.stdout.strip()))
        for path in mounts:
            if hidden and any(h.resolve() == path or h.resolve().is_relative_to(path) for h in hidden):
                raise PolicyViolation("Provider runtime mount would expose a protected project root")
            if path.is_relative_to(self.root):
                continue
            if path.exists():
                cmd += ["--ro-bind", str(path), str(path)]
        # Mask state AFTER a parent project mount; restore only explicitly selected children.
        cmd += ["--tmpfs", str(self.root)]
        for path in mounts:
            if (path.is_relative_to(self.root) and path.exists()
                    and not any(path.is_relative_to(destination) for _, destination in readonly_overlays or [])):
                cmd += ["--ro-bind", str(path), str(path)]
        for backing, target, can_write in runtime_mounts:
            if can_write and not backing.exists():
                backing.mkdir(parents=True)
            if (backing.absolute() != backing.resolve() or not backing.is_relative_to(self.root)
                    or not backing.is_dir()):
                raise PolicyViolation("Candidate runtime mount is missing or unsafe")
            cmd += ["--bind" if can_write else "--ro-bind", str(backing), str(target)]
        for path in writable:
            if path.absolute() != path.resolve() or not any(path.resolve().is_relative_to(root) for root in (self.root, cwd.resolve())):
                raise PolicyViolation(f"Writable mount must be an owned path without symlinks: {path}")
            if not path.is_file():
                path.mkdir(parents=True, exist_ok=True)
            cmd += ["--bind", str(path.resolve()), str(path.resolve())]
        for path in cache_writes or []:
            cmd += ["--bind", str(path), str(path)]
        for source, destination in overlays or []:
            if source.absolute() != source.resolve() or not source.resolve().is_relative_to(self.root):
                raise PolicyViolation("Provider session overlays must be owned by the controller")
            cmd += ["--bind", str(source.resolve()), str(destination)]
        # Last mounts win in bwrap. A writable source/session ancestor must never
        # reopen immutable Git, evidence, accepted contracts or exact input files.
        for source, destination in readonly_overlays or []:
            cmd += ["--ro-bind", str(source), str(destination)]
        # Hidden tmpfs mounts are absence views, not extra writable workspaces.
        # Nonrecursive remount preserves explicitly restored writable children.
        masked = [user_home, *(path.resolve() for path in hidden or [] if path.exists())]
        if cache is not None and cache.enabled and cache.root.exists():
            masked.append(cache.root)
        masked.append(self.root)
        # A later ancestor tmpfs hides earlier descendant mounts. Remounting an
        # obscured path would make bwrap recreate it after the ancestor became
        # read-only (notably the original view of a nested material probe).
        visible_masks = [path for index, path in enumerate(masked)
                         if not any(path.is_relative_to(later) for later in masked[index + 1:])]
        for path in visible_masks:
            cmd += ["--remount-ro", str(path)]
        cmd += ["--chdir", str(cwd.resolve()), "--", *argv]
        return cmd

    def execution_reads(self, workspace):
        """Checks/previews opt into their own registered immutable browser objects.

        Installers deliberately do not mount old browser objects: a corrupt old
        alias must not prevent npm ci or an isolated replacement installation.
        """
        from .config import ConfigStore
        from .shared_cache import SharedCache
        config = ConfigStore(self.root.parent)
        if not config.path.is_file():
            return []
        return SharedCache(config).browser_reads(workspace)

    def provider_command(self, argv, cwd, policy, *, forbidden=()):
        """Normal projection never permits a writable backing outside project state."""
        return self._provider_command(argv, cwd, policy, forbidden=forbidden)

    def prepare_offline_backed_projection(self, argv, cwd, env, prepared, *, controller_state, forbidden=()):
        """No-network argument preparation only, never ordinary dispatch."""
        from .native_ordinary_prepare import LocalNativeCompilation
        if type(prepared) is not LocalNativeCompilation:
            raise PolicyViolation("Offline provider projection needs its exact controller backing preparation")
        return self._provider_command(argv, cwd, prepared.policy, forbidden=forbidden,
                                      offline_backing=(prepared, env, controller_state))

    def _provider_command(self, argv, cwd, policy, *, forbidden, offline_backing=None):
        from .candidate_workspace import current_execution
        from .provider_permissions import canonical_path, validate_mounts
        if self.test_unconfined or not Path(self.binary).is_file():
            raise PolicyViolation('Provider projection requires actual bubblewrap enforcement')
        if current_execution() is not None:
            raise PolicyViolation('Provider projection cannot inherit a formal execution binding')
        cwd = canonical_path(str(cwd))
        scoped_external = None
        if offline_backing is not None:
            from .native_ordinary_prepare import require_offline_backing
            prepared, env, controller_state = offline_backing
            scoped_external = require_offline_backing(prepared, state=self.root, controller_state=controller_state,
                                                       argv=argv, cwd=cwd, env=env)
        source = cwd
        skill_mounts = []
        if policy.skill_projection is not None:
            from .candidate_workspace import CandidateWorkspace
            from .skill_projection import require_projection
            from .store import Store
            sources = [row for row in policy.mounts if row.purpose == 'source']
            if len(sources) != 1:
                raise PolicyViolation('Provider projection requires exactly one source mount')
            source = canonical_path(sources[0].source)
            skill_mounts = require_projection(CandidateWorkspace(Store(self.root.parent), None), policy, source, cwd=cwd)
        mounts = validate_mounts(policy.mounts, role=policy.role, source=source, forbidden=forbidden,
                                 skill_mounts=skill_mounts)
        for row in mounts:
            backing = Path(row.source)
            if row.permission == 'write' and not backing.is_relative_to(self.root) and row != scoped_external:
                raise PolicyViolation('Provider writes require invocation-owned state subdirectories')
            if row.purpose in {'runtime', 'system'} and (backing == self.root.parent
                    or backing.is_relative_to(self.root.parent) or self.root.parent.is_relative_to(backing)):
                raise PolicyViolation('Provider runtime would expose the original project or state')
        executable = canonical_path(argv[0])
        if not any(row.purpose in {'runtime', 'system'} and row.permission == 'read'
                   and executable.is_relative_to(Path(row.target)) for row in mounts):
            raise PolicyViolation('Provider executable is outside its selected runtime projection')
        cmd = [self.binary, '--die-with-parent', '--new-session', '--unshare-pid', '--unshare-ipc',
               '--tmpfs', '/', '--dev', '/dev', '--proc', '/proc']
        if scoped_external is not None:
            cmd.append('--unshare-net')
        for row in mounts:
            cmd += ['--bind' if row.permission == 'write' else '--ro-bind', row.source, row.target]
        for link, destination in policy.runtime_links.items():
            if (link not in {'/lib', '/lib64', '/bin'}
                    or not any(row.purpose in {'runtime', 'system'} and row.permission == 'read'
                        and Path(destination).is_relative_to(Path(row.target)) for row in mounts)
                    or any(Path(row.target).is_relative_to(link) for row in mounts)):
                raise PolicyViolation('Provider runtime link is not a selected immutable system alias')
            canonical_path(destination)
            cmd += ['--symlink', destination, link]
        # The scaffold is immutable; only the explicit child mounts may write.
        cmd += ['--remount-ro', '/', '--chdir', str(cwd), '--', *argv]
        return cmd

    async def spawn_provider(self, argv, cwd, env, policy, capability, *, forbidden=(), transport_attempt=None,
                             ordinary_codex=None):
        """Launch a protected ordinary reviewer or require established capability evidence."""
        if ordinary_codex is not None:
            from .codex_ordinary_runtime import OrdinaryCodexLaunch
            from .codex_ordinary_scope import CodexMaterialRead, active
            from .codex_project_scope import ProjectAction
            from .managed_process import spawn_managed
            from .store import Store

            scope = active(self.root)
            probe = type(scope) is CodexMaterialRead
            project_action = type(scope) is ProjectAction
            expected = (('read_only','material_probe','material_probe') if probe else
                        (scope.owner['role'],scope.stage,scope.access.purpose) if project_action else
                        ('read_only','review','implementation_review'))
            if (type(ordinary_codex) is not OrdinaryCodexLaunch or scope is None or capability is not None
                    or scope.run != ordinary_codex.run or scope.operation != ordinary_codex.operation
                    or (policy.version,policy.kind,policy.role,policy.stage,policy.purpose) != (2,'codex',*expected)
                    or policy.provider != scope.provider
                    or cwd != (scope.workspace if probe or project_action else Path(scope.candidate.source))):
                raise PolicyViolation('Only a locally recognized exact ordinary Codex reviewer may launch')
            store = Store(self.root.parent)
            with ordinary_codex.pinned(self,argv,cwd,env,policy,transport_attempt) as (command,fds):
                key = "infra/" + scope.operation + "/" + scope.provider
                claimed = ordinary_codex.reservation()
                with store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    get = lambda name: store.checkpoint_get_db(db,scope.run,name)
                    if (get("control/cancel") or not (scope.owns_launch(get) if project_action else scope.owns(get))
                            or get("skills/policy")!=ordinary_codex.owner["policy"]
                            or any(get(name) is not None for name in
                                (key,"invocation/"+scope.operation,"provider-result/"+scope.operation))):
                        raise PolicyViolation('Ordinary Codex review ownership changed or its launch is occupied')
                    store._put(db,scope.run,key,claimed)
                if Store(self.root.parent,readonly=True).get(scope.run,key)!=claimed:
                    raise PolicyViolation('Ordinary Codex existing transport reservation did not commit')
                # The external auth leaf is not an AA2 GC resource; keep its
                # protected path out of the managed process record.
                paths = [Path(row.source) for row in policy.mounts if row.source!=str(ordinary_codex.leaf)]
                return await spawn_managed(command,cwd,env,self.root,paths,pinned_fds=fds)
        capability.require(policy)
        if policy.version == 2:
            capability.require_terminal_binding(policy, argv, transport_attempt)
            if policy.kind == 'antigravity':
                from .agy_keyring import require_keyring

                await asyncio.to_thread(require_keyring, policy, env)
            # No approved ordinary issuer can yet resolve these artifact refs
            # to native terminal events. A caller's record (even a structurally
            # complete one) must not open a managed v2 launch or a resume.
            raise PolicyViolation('Native v2 terminal isolation has no trusted ordinary observer; no dispatch')
        command = await self._prepare_provider_projection(argv, cwd, env, policy, forbidden=forbidden)
        from .managed_process import spawn_managed
        return await spawn_managed(command, cwd, env, self.root, [Path(row.source) for row in policy.mounts])

    async def _prepare_provider_projection(self, argv, cwd, env, policy, *, forbidden=()):
        """Check the selected image and construct arguments only; never start a process."""
        from .native_executable import ExecutableObservation
        from .util import digest
        if digest(env) != policy.cli_environment_hash:
            raise PolicyViolation('Provider transport environment changed after policy freeze')
        executable = await asyncio.to_thread(ExecutableObservation.read, argv[0])
        executable.require(policy.native_identity)
        command = await asyncio.to_thread(self.provider_command, argv, cwd, policy, forbidden=forbidden)
        if ExecutableObservation.read(argv[0]) != executable:
            raise PolicyViolation('Selected native executable changed during launch preparation')
        # This early refusal is an additional check, not proof that path-based
        # execution pins the image across subprocess launch. The ordinary gate
        # remains closed until the actual enforcement and native evidence agree.
        return command

    def probe(self) -> tuple[bool, str]:
        if self.test_unconfined:
            return True, "test-only runner"
        scratch = self.root / "tmp" / identifier("sandbox_probe")
        scratch.mkdir(parents=True)
        protected = scratch / "protected.txt"
        atomic_write(protected, "original")
        out = scratch / "out"
        out.mkdir()
        script = 'test "$(cat protected.txt)" = original && ! (echo bad > protected.txt) && echo ok > out/ok'
        try:
            result = subprocess.run(self.command(["/bin/sh", "-c", script], scratch, [out]),
                                    capture_output=True, text=True, timeout=10)
            ok = result.returncode == 0 and protected.read_text() == "original" and (out / "ok").exists()
            return ok, "read-only enforcement passed" if ok else result.stderr[-2000:]
        except (OSError, subprocess.TimeoutExpired, PolicyViolation) as exc:
            return False, str(exc)
        finally:
            shutil.rmtree(scratch)

    async def spawn(self, argv, cwd, env, writable, readable=None, overlays=None, hidden=None, cache_writes=None,
                    readonly_overlays=None, _incident_launch=None, discover_git=True):
        executable = shutil.which(argv[0], path=env.get("PATH", os.defpath))
        if not executable:
            raise PolicyViolation(f"Executable unavailable in selected environment: {argv[0]}")
        argv = [executable, *argv[1:]]
        env = {**env, "GIT_OPTIONAL_LOCKS": "0"}
        command = await asyncio.to_thread(self.command, argv, cwd, writable, readable, overlays, hidden, cache_writes,
                                          readonly_overlays, discover_git=discover_git)
        from .managed_process import spawn_managed
        paths = [cwd, *writable, *(readable or []), *(cache_writes or []), *(p for pair in overlays or [] for p in pair),
                 *(source for source, _ in readonly_overlays or [])]
        # Overlay destinations are virtual, not use of the complete host directory.
        # Keep the original readable leaf paths above for exact artifact GC pins.
        if _incident_launch is not None:
            return await spawn_managed(command, cwd, env, self.root, paths, _incident_launch=_incident_launch)
        return await spawn_managed(command, cwd, env, self.root, paths)

    async def stop(self, process):
        if (process.stop_task is None or process.stop_task.done()
                and (process.stop_task.cancelled() or process.stop_task.exception() is not None)):
            process.stop_task = asyncio.create_task(self._stop(process))
        task = process.stop_task
        cancelled = None
        while True:
            try:
                await asyncio.shield(task)
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
                if task.cancelled():
                    raise
            except BaseException as exc:
                if cancelled is None:
                    raise
                cancelled.add_note("Process termination failed: " + type(exc).__name__)
                break
        if cancelled is not None:
            raise cancelled

    async def _stop(self, process):
        try:
            try:
                process.control.write_eof()
            except (OSError, RuntimeError):
                process.control.close()
            from .managed_process import finish_supervisor
            await finish_supervisor(process.supervisor, process.record)
            try:
                await process.monitor
            except Exception:
                # A closed/malformed channel is recoverable once the supervisor's
                # durable acknowledgement proves every child has been reaped.
                from .process_records import read_record
                if read_record(process.record).get("status") != "cleaned":
                    raise
            process.cleanup_confirmed = True
            process.record.unlink(missing_ok=True)
        finally:
            process.control.close()

    def confirm_record(self, value):
        record = Path(value)
        if record.parent != self.root / "processes":
            raise PolicyViolation("Invalid process cleanup record")
        if not record.exists():
            return
        from .process_records import read_record
        data = read_record(record)
        if data.get("status") != "cleaned":
            raise PolicyViolation("Validated provider result awaits process cleanup; preserve it without redispatch")
        record.unlink(missing_ok=True)

    def reap_orphans(self):
        directory = self.root / "processes"
        if not directory.exists():
            return
        for file in directory.glob("*.json"):
            from .process_records import read_record, require_identity
            data = read_record(file)
            if data.get("version") == 3 and data.get("status") == "cleaned":
                file.unlink(missing_ok=True)
                continue
            require_identity(data)
            current = process_start(data["pid"])
            if current == data["start"]:
                raise PolicyViolation("A recorded process is still live; preserve its recovery record until owned cleanup completes")
            if data.get("version") == 3:
                raise PolicyViolation("Process cleanup lacks confirmation; preserving recovery record and mounted resources")
            file.unlink(missing_ok=True)


def process_start(pid: int) -> str:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return "" if fields[0] == "Z" else fields[19]
    except FileNotFoundError:
        return ""
    except (OSError, IndexError, ValueError) as exc:
        raise PolicyViolation("Process identity cannot be inspected; preserving recovery state") from exc
