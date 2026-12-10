from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .errors import AA2Error, IntegrationConflict, PolicyViolation, ProtectedChange, ReplacementMismatch
from .faults import StateConflict
from .models import Change
from .source_permissions import directory_access, observed_mode, public_directory, writeback_mode
from .util import atomic_write, contained, digest, identifier

EXCLUDED = {".git", ".aa2", ".conda-env", ".venv", "node_modules", ".next", "__pycache__",
            ".pytest_cache", ".ruff_cache", ".cache", "test-results", "dist", "build", ".aws", ".ssh", ".codex", ".gemini"}
GENERATED_DIRECTORIES = {"node_modules", ".next", "__pycache__", ".pytest_cache", ".ruff_cache",
                         ".cache", "test-results", "dist", "build"}
PROTECTED_NAMES = {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "conftest.py", "pytest.ini",
                   "playwright.config.ts", "vitest.config.ts", "vitest.config.js", "jest.config.js", "jest.config.ts",
                   "pyproject.toml", "package.json", "package-lock.json", "tox.ini", "setup.cfg", "tsconfig.json",
                   "Makefile", "justfile"}


_git_environment = ContextVar("git_environment", default=None)
_manifest_observers = ContextVar("manifest_observers", default={})
_git_read_validation = ContextVar("git_read_validation", default=None)


@contextmanager
def manifest_observation(roots, observer):
    """Select safe read observers only for the caller's explicit source roots."""
    token = _manifest_observers.set({**_manifest_observers.get(), **{str(Path(root).absolute()): observer for root in roots}})
    try:
        yield
    finally:
        _manifest_observers.reset(token)


def git_environment(env=None):
    base = env if env is not None else _git_environment.get() or os.environ
    variables = {key: value for key, value in base.items() if not key.startswith("GIT_")}
    variables.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
    if env is not None:
        # Only explicit controller settings may override isolation.
        for key in ("GIT_INDEX_FILE", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            if key in env:
                variables[key] = env[key]
    return variables


@contextmanager
def isolated_git():
    variables = git_environment()
    token = _git_environment.set(variables)
    try:
        yield variables
    finally:
        _git_environment.reset(token)


def git(root: Path, *args: str, input: str | None = None, env: dict | None = None) -> str:
    result = subprocess.run(["git", "--literal-pathspecs", "-C", str(root), *args],
                            input=os.fsencode(input) if input is not None else None,
                            capture_output=True, env=git_environment(env), timeout=120)
    if result.returncode:
        raise AA2Error(os.fsdecode(result.stderr).strip() or "Git operation failed")
    output = os.fsdecode(result.stdout)
    return output if "-z" in args else output.removesuffix("\n")


def repository_workspace(root: Path) -> bool:
    """Distinguish explicit filesystem snapshots from a broken Git checkout."""
    if not root.is_dir():
        return False
    for parent in (root, *root.parents):
        marker = parent / ".git"
        if marker.is_file() or marker.is_symlink():
            return True
        if marker.is_dir() and (parent == root or (marker / "HEAD").exists() or (marker / "objects").exists()):
            return True
    return False


def files(root: Path):
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = [f for f in folders if f not in EXCLUDED and not Path(directory, f).is_symlink()]
        for name in sorted(names):
            path = Path(directory, name)
            if name not in EXCLUDED and not path.is_symlink() and name != ".env" and (not name.startswith(".env.") or name == ".env.example"):
                yield path


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def input_entry(path: Path, root: Path, seen=frozenset(), excluded=None, *, omitted=frozenset(), overlay=None):
    """Execution identity, deliberately independent of the model's read policy."""
    from .candidate_workspace import execution_path
    path, root = execution_path(path), execution_path(root)
    omitted = {execution_path(item) for item in omitted}
    excluded = EXCLUDED if excluded is None else excluded
    overlay = overlay or {}
    if path in overlay:
        return overlay[path] if overlay[path] is not None else ["missing"]
    if path in seen:
        return ["cycle", str(path)]
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ["missing"]
    if stat.S_ISLNK(info.st_mode):
        target = os.readlink(path)
        resolved = path.parent / target
        try:
            resolved = resolved.resolve()
        except RuntimeError:
            return ["link", target, ["cycle"]]
        return ["link", target, input_entry(resolved, root, seen | {path}, excluded, omitted=omitted, overlay=overlay)]
    if stat.S_ISREG(info.st_mode):
        return ["file", bool(info.st_mode & stat.S_IXUSR), file_digest(path)]
    if stat.S_ISDIR(info.st_mode):
        children = set(path.iterdir()) | {p for p, value in overlay.items() if p.parent == path and value is not None}
        return ["directory", [(p.name, input_entry(p, root, seen | {path}, excluded, omitted=omitted, overlay=overlay))
                              for p in sorted(children) if p.name not in excluded and p not in omitted
                              and not (p in overlay and overlay[p] is None)]]
    raise PolicyViolation(f"Unsupported execution input type: {path.name}")


def legacy_tree_hash(root: Path) -> str:
    """Read-only v1 compatibility proof; never used for new acceptance evidence."""
    return digest([(str(p.relative_to(root)), file_digest(p)) for p in sorted(files(root))])


def _tree_paths(root: Path, *, git_observer=None):
    paths = set()
    for directory, folders, names in os.walk(root, followlinks=False):
        for name in folders + names:
            path = Path(directory, name)
            if name not in EXCLUDED and (path.is_symlink() or path.is_file()):
                paths.add(path.relative_to(root).as_posix())
        folders[:] = [f for f in folders if f not in EXCLUDED and not Path(directory, f).is_symlink()]
    # Tracked inputs remain relevant even when hidden from model material or normally generated.
    tracked = set()
    if repository_workspace(root):
        tracked.update(p for p in (git_observer or git)(root, "ls-files", "-z").split("\0") if p)
        paths.update(tracked)
    return paths, tracked


def tree_hash(root: Path) -> str:
    return source_manifest_hash(source_manifest(root))


def source_manifest(root: Path, *, git_observer=None) -> dict:
    from .candidate_workspace import scoped_source_manifest
    candidate = scoped_source_manifest(root)
    if candidate is not None:
        return candidate
    observer = git_observer or _manifest_observers.get().get(str(root.absolute()))
    paths, _ = _tree_paths(root, git_observer=observer)
    return {p: input_entry(root / p, root) for p in sorted(paths)}


def source_manifest_hash(entries: dict) -> str:
    return digest(["execution-v2", sorted(entries.items())])


def prepared_before_hash(root: Path, prepared: list[dict]) -> str:
    """Reconstruct the recorded preimage identity without reverting any actual file."""
    paths, tracked = _tree_paths(root)
    overrides = {}
    for item in prepared:
        _, path = write_path(root, item["path"])
        if item["before"] is None:
            overrides[root / path] = None
            if not item.get("was_tracked", path in tracked):
                paths.discard(path)
            for directory in item.get("created_parents", []):
                overrides[root / directory] = None
        else:
            paths.add(path)
            overrides[root / path] = ["file", bool(item.get("mode", 0o644) & stat.S_IXUSR), item["before"]]
    return digest(["execution-v2", [(p, input_entry(root / p, root, overlay=overrides)) for p in sorted(paths)]])


def write_path(root: Path, relative: str) -> tuple[Path, str]:
    path = contained(root, relative)
    canonical = path.relative_to(root).as_posix()
    current = root
    for part in Path(canonical).parts:
        current /= part
        if current.is_symlink():
            raise PolicyViolation(f"Symlink write path: {canonical}")
    return path, canonical


def path_allowed(path: str, scopes: list[str]) -> bool:
    return any(path == scope.rstrip("/") or path.startswith(scope.rstrip("/") + "/")
               or fnmatch.fnmatchcase(path, scope) for scope in scopes)


def protected_change_path(path):
    path = Path(path)
    return (path.name in PROTECTED_NAMES
            or any(p in {"tests", "test", "__tests__", "__snapshots__", "fixtures", "scripts", ".github"} for p in path.parts)
            or path.name.startswith("test_") or path.name.endswith(("_test.py", ".snap"))
            or ".test." in path.name or ".spec." in path.name)


def prepare_changes(root: Path, changes: list[Change], scopes: list[str], *, protected: bool = True, contracts: bool = False):
    # Validate all non-reviewable errors before requesting test/rule authorization.
    if protected:
        prepare_changes(root, changes, scopes, protected=False, contracts=contracts)
    prepared = []
    by_path = {}
    _, tracked = _tree_paths(root)
    for index, change in enumerate(changes):
        path, canonical = write_path(root, change.path)
        previous = by_path.get(path)
        if previous is not None and (previous["operation"] != "replace" or change.operation != "replace"):
            raise PolicyViolation(f"Duplicate change: {change.path}; only sequential replacements may share a path")
        parts = Path(canonical).parts
        if any(p in EXCLUDED for p in parts) or path.name == ".env" or (path.name.startswith(".env.") and path.name != ".env.example"):
            raise PolicyViolation(f"Protected path: {change.path}")
        if not path_allowed(canonical, scopes):
            raise PolicyViolation(f"Out-of-scope change: {change.path}")
        if not contracts and path_allowed(canonical, ["DESIGN.md", "docs/aa2", "docs/requirements", "design/prototypes"]):
            raise PolicyViolation(f"Accepted contracts require a stage replan: {change.path}")
        if protected and protected_change_path(canonical):
            raise ProtectedChange(f"Test/rule change requires independent authorization: {change.path}")
        if path.exists() and not path.is_file():
            raise PolicyViolation(f"Expected regular file: {canonical}")
        original = path.read_bytes() if previous is None and path.is_file() else None
        if change.operation == "replace":
            try:
                source = previous["content"] if previous is not None else (original.decode("utf-8") if original is not None else None)
            except UnicodeError as exc:
                raise PolicyViolation(f"Replacement requires supported UTF-8 text: {canonical}") from exc
            if source is None or not change.old_text or source.count(change.old_text) != 1:
                matches = source.count(change.old_text) if source is not None and change.old_text else 0
                reason = ("missing_file" if source is None else "empty_old_text" if not change.old_text
                          else "not_found" if matches == 0 else "ambiguous")
                raise ReplacementMismatch(canonical, index, matches, reason)
            content = source.replace(change.old_text, change.content, 1)
        else:
            content = change.content
        if previous is not None:
            # One before/after pair per file makes partially applied batches replayable.
            previous.update(content=content, after=digest(content))
        else:
            item = {"comparison": 2, "path": canonical, "mode": stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644, "operation": change.operation, "content": content,
                    "before": digest(original) if original is not None else None,
                    "after": None if change.operation == "delete" else digest(content)}
            item["created_parents"] = [p.relative_to(root).as_posix() for p in path.parents
                                       if p != root and p.is_relative_to(root) and not p.exists()]
            item["was_tracked"] = canonical in tracked
            by_path[path] = item
            prepared.append(item)
    validate_patch_structure(prepared)
    return prepared


def validate_patch_structure(prepared):
    live = [Path(item["path"]) for item in prepared if item["after"] is not None]
    for index, path in enumerate(live):
        if any(path.is_relative_to(other) or other.is_relative_to(path) for other in live[index + 1:]):
            raise PolicyViolation("Conflicting ancestor/descendant file changes")


def prepared_mode_matches(path, item):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return False
    comparison = item.get("comparison", 1)
    mode = observed_mode(path, info, comparison)
    expected = item.get("mode", 0o644)
    if comparison == 2:
        expected = 0o755 if expected & stat.S_IXUSR else 0o644
    return mode == expected


def validate_prepared(root: Path, prepared: list[dict]) -> list[dict]:
    """Check replay safety and return application order without writing files."""
    validate_patch_structure(prepared)
    ordered = sorted(prepared, key=lambda row: (row["after"] is not None,
                     -len(Path(row["path"]).parts) if row["after"] is None else len(Path(row["path"]).parts)))
    for item in ordered:
        path, _ = write_path(root, item["path"])
        if path.is_dir() and item["after"] is None:
            children = {str(child.relative_to(root)) for child in path.rglob("*") if child.is_symlink() or not child.is_dir()}
            owned = {row["path"] for row in prepared if row["after"] is not None}
            if children <= owned and any(Path(name).is_relative_to(item["path"]) for name in owned):
                continue  # A partially applied, owned file-to-directory conversion.
        if path.exists() and not prepared_mode_matches(path, item):
            raise PolicyViolation(f"File type or mode changed after candidate preparation: {item['path']}")
        current = digest(path.read_bytes()) if path.is_file() else None
        if current not in {item["before"], item["after"]}:
            raise PolicyViolation(f"File changed after candidate preparation: {item['path']}")
    return ordered


def apply_prepared(root: Path, prepared: list[dict]):
    ordered = validate_prepared(root, prepared)
    for item in ordered:
        path, _ = write_path(root, item["path"])
        op, content = item["operation"], item["content"]
        if path.is_dir() and item["after"] is None:
            continue
        current = digest(path.read_bytes()) if path.is_file() else None
        if current == item["after"]:
            continue
        if op == "delete":
            if path.is_file():
                path.unlink()
        else:
            if item.get("comparison") == 2:
                executable = bool(item["mode"] & stat.S_IXUSR)
                write_public_file(path, content, executable, item["before"], executable)
            else:
                atomic_write(path, content, item.get("mode", 0o644))


def write_public_file(path, content, executable, before_hash, before_executable):
    from .safe_files import regular_file, write_regular

    raw = content.encode() if isinstance(content, str) else content
    with public_directory(path.parent, create=True) as (parent, _):
        if before_hash is None:
            write_regular(parent, path.name, raw, create_mode=0o777 if executable else 0o666)
            return
        with regular_file(parent, path.name) as stream:
            info = os.fstat(stream.fileno())
            observed_mode(path, info, 2)
            if bool(info.st_mode & stat.S_IXUSR) != before_executable or digest(stream.read()) != before_hash:
                raise StateConflict("Public file changed before replacement")
        write_regular(parent, path.name, raw, mode=writeback_mode(stat.S_IMODE(info.st_mode), executable),
                      expected=info)


def apply_changes(root: Path, changes: list[Change], scopes: list[str], *, protected: bool = True, contracts: bool = False):
    apply_prepared(root, prepare_changes(root, changes, scopes, protected=protected, contracts=contracts))


class CandidateGit:
    """Explicit controller Git context. Never discover HEAD through author .git.

    Raw blobs bypass attributes/filters. A private index starts with the accepted
    tree and inherits nonpublic entries; the sealed public membership replaces
    only the admitted baseline membership. No execution source is copied.
    """

    def __init__(self, project, source, control, *, readonly=False):
        from .safe_files import directory_fd
        self.project, self.source, self.control = project, source, control
        self.git_dir = Path(git(project, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        self.index = control / "index"
        self.readonly = readonly
        self._directory_identities = {}
        for path in ((self.git_dir,) if readonly else (self.git_dir, control)):
            try:
                with directory_fd(path) as fd:
                    info = os.fstat(fd)
                    self._directory_identities[str(path.absolute())] = (info.st_dev, info.st_ino)
            except OSError as exc:
                raise StateConflict('Candidate Git directory is missing or linked') from exc

    def run(self, *args, raw=None, env=None, git_dir=None, index=None, return_status=False):
        from contextlib import ExitStack, nullcontext

        from .safe_files import directory_fd, regular_file
        variables = git_environment(env)
        selected_index, selected_git = Path(index or self.index), Path(git_dir or self.git_dir)
        command_offset = 0
        while command_offset < len(args) and args[command_offset] == '-c':
            command_offset += 2
        command = args[command_offset] if command_offset < len(args) else ''
        index_write = command in {'read-tree', 'update-index', 'merge-recursive', 'merge-index'}
        object_write = command in {'write-tree', 'commit-tree', 'merge-recursive', 'merge-index'} or command == 'hash-object' and '-w' in args
        combined_write = index_write and object_write
        quarantine = None
        validation = _git_read_validation.get() == (self, args)
        if self.readonly and (index is not None or git_dir is not None or not args or not (validation or
                args[0] in {'rev-parse', 'ls-tree', 'rev-list', 'for-each-ref', 'merge-base'}
                or args[:2] in {('cat-file', 'blob'), ('cat-file', '-t'), ('cat-file', '-p')})):
            raise StateConflict('Read-only candidate Git observer cannot perform index or object writes')
        try:
            with ExitStack() as stack, (nullcontext(None) if self.readonly else directory_fd(selected_index.parent)) as index_fd, directory_fd(selected_git) as git_fd:
                for path, fd in ((selected_index.parent, index_fd), (selected_git, git_fd)):
                    if fd is None:
                        continue
                    info = os.fstat(fd)
                    identity = (info.st_dev, info.st_ino)
                    previous = self._directory_identities.setdefault(str(path.absolute()), identity)
                    if previous != identity:
                        raise StateConflict('Candidate Git directory identity changed')
                for leaf in (() if self.readonly else (selected_index.name, selected_index.name + '.lock')):
                    try:
                        info = os.stat(leaf, dir_fd=index_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise StateConflict('Candidate private index or lock is not an unlinked regular file')
                from .candidate_workspace import controller_git_read_scope, provider_scope
                from .sandbox import SandboxRunner
                private_index = Path('/tmp/aa2-controller-index')
                # Attribute validation reads an empty index. An existing zero-byte
                # /dev/null is invalid to Git; the namespace-local absent path
                # cannot address the host's private or shared index.
                variables['GIT_INDEX_FILE'] = ('/tmp/aa2-absent-index' if validation else os.devnull) if self.readonly else str(private_index / selected_index.name)
                # Modern merge-recursive writes the per-worktree AUTO_MERGE
                # pseudo-ref. Give it namespace-local worktree metadata while
                # retaining the read-only common refs and quarantined objects.
                merge_metadata = command == "merge-recursive" and selected_git == self.git_dir
                command_git_dir = "/tmp/aa2-merge-metadata" if merge_metadata else str(selected_git)
                argv = ["git", "--literal-pathspecs", '--git-dir=' + command_git_dir,
                    "--work-tree=" + str(self.source), "-c", "core.hooksPath=/dev/null",
                    "-c", "maintenance.auto=false", "-c", "gc.auto=0", "-c", "core.fsmonitor=false",
                    "-c", "core.untrackedCache=false", *args]
                # Controller Git uses the existing sandbox primitive, not the
                # candidate's formal-runtime mounts. Its repository root stays
                # readonly: even a leaf swap cannot create the user's index.lock.
                with (controller_git_read_scope(self) if self.readonly else provider_scope()):
                    launch = SandboxRunner(self.project / '.aa2').command(argv, self.source, [],
                        [self.git_dir, selected_git], discover_git=False)
                descriptors = [git_fd]
                mounts = ['--ro-bind', f'/proc/self/fd/{git_fd}', str(selected_git)]
                if merge_metadata:
                    head = stack.enter_context(regular_file(git_fd, "HEAD"))
                    descriptors.append(head.fileno())
                    mounts += ["--dir", command_git_dir, "--ro-bind", f"/proc/self/fd/{head.fileno()}",
                               command_git_dir + "/HEAD"]
                    variables["GIT_COMMON_DIR"] = str(selected_git)
                source_fd = stack.enter_context(directory_fd(self.source))
                descriptors.append(source_fd)
                mounts += ['--bind' if self.source.is_relative_to(self.control) and not self.readonly else '--ro-bind',
                           f'/proc/self/fd/{source_fd}', str(self.source)]
                if not self.readonly:
                    common_fd = git_fd if selected_git == self.git_dir else stack.enter_context(directory_fd(self.git_dir))
                    common_info = os.fstat(common_fd)
                    if (common_info.st_dev, common_info.st_ino) != self._directory_identities[str(self.git_dir.absolute())]:
                        raise StateConflict('Controller common Git directory identity changed')
                    if combined_write:
                        from .private_git_objects import ObjectQuarantine
                        quarantine = stack.enter_context(ObjectQuarantine(self, args, selected_index, common_fd))
                        if quarantine.replay:
                            result = quarantine.finish()
                            if not return_status and result.returncode:
                                raise StateConflict('Retained controller Git operation failed; no replay')
                            return (result.returncode, result.stdout) if return_status else result.stdout
                    def child_directory(parent_fd, names, *, create=False):
                        current = parent_fd
                        for name in names:
                            if create:
                                try:
                                    os.mkdir(name, mode=0o700, dir_fd=current)
                                    os.fsync(current)
                                except FileExistsError:
                                    pass
                            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                            stack.callback(os.close, child)
                            current = child
                        return current
                    if (os.fstat(index_fd).st_dev, os.fstat(index_fd).st_ino) == (os.fstat(common_fd).st_dev, os.fstat(common_fd).st_ino):
                        raise StateConflict('Private index cannot use the shared repository directory')
                    descriptors += [index_fd, common_fd]
                    mounts += ['--ro-bind', f'/proc/self/fd/{common_fd}', str(self.git_dir)]
                    if index_write:
                        mounts += ['--bind', f'/proc/self/fd/{index_fd}', str(private_index)]
                    else:
                        # Object-writing commands read an inode-bound index file,
                        # never the mutable host leaf. Cache updates can only hit
                        # the namespace-local mountpoint, not shared objects.
                        try:
                            input_fd = os.open(selected_index.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=index_fd)
                        except FileNotFoundError:
                            variables['GIT_INDEX_FILE'] = '/tmp/aa2-absent-index'
                        else:
                            stack.callback(os.close, input_fd)
                            info = os.fstat(input_fd)
                            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                                raise StateConflict('Controller index input is not an owned regular file')
                            descriptors.append(input_fd)
                            variables['GIT_INDEX_FILE'] = '/tmp/aa2-readonly-index'
                            mounts += ['--ro-bind', f'/proc/self/fd/{input_fd}', variables['GIT_INDEX_FILE']]
                    if selected_git != self.git_dir:
                        # Explicit newly-owned public/worktree metadata only.
                        mounts += ['--bind', f'/proc/self/fd/{git_fd}', str(selected_git)]
                    objects = self.git_dir / 'objects'
                    objects_fd = child_directory(common_fd, ('objects',))
                    descriptors.append(objects_fd)
                    mounts += ['--bind' if object_write and not combined_write else '--ro-bind', f'/proc/self/fd/{objects_fd}', str(objects)]
                    if quarantine is not None:
                        output_fd = quarantine.objects_fd
                        info = os.fstat(output_fd)
                        if [info.st_dev, info.st_ino] != quarantine.record['objects_root']:
                            raise StateConflict('Private Git quarantine directory changed before dispatch')
                        descriptors.append(output_fd)
                        variables['GIT_OBJECT_DIRECTORY'] = '/tmp/aa2-quarantined-objects'
                        variables['GIT_ALTERNATE_OBJECT_DIRECTORIES'] = str(objects)
                        mounts += ['--bind', f'/proc/self/fd/{output_fd}', variables['GIT_OBJECT_DIRECTORY']]
                    if command == 'update-ref' and selected_git == self.git_dir:
                        target = args[command_offset + 1] if command_offset + 1 < len(args) else ''
                        if not target.startswith('refs/aa2/') or '..' in target:
                            raise StateConflict('Controller Git writes only its private ref namespace')
                        for parts in (('refs', 'aa2'), ('logs', 'refs', 'aa2')):
                            path = self.git_dir.joinpath(*parts)
                            fd = child_directory(common_fd, parts, create=True)
                            descriptors.append(fd)
                            mounts += ['--bind', f'/proc/self/fd/{fd}', str(path)]
                position = launch.index('--chdir')
                launch[position:position] = mounts
                if quarantine is not None:
                    quarantine.launched()
                result = subprocess.run(launch, input=raw, capture_output=True,
                    env=variables, timeout=120, pass_fds=tuple(descriptors))
                if quarantine is not None:
                    quarantine.observed(result)
                    result = quarantine.finish()
        except OSError as exc:
            raise StateConflict('Candidate Git private directory boundary changed') from exc
        if return_status:
            return result.returncode, result.stdout
        if result.returncode:
            # Native configuration, file contents and filter output are not logs.
            raise StateConflict("Controller candidate Git operation failed: " + args[0])
        return result.stdout

    def tree(self, commit):
        return self.run("rev-parse", "--verify", commit + "^{tree}").decode().strip()

    def entries(self, tree):
        result = {}
        for row in self.run("ls-tree", "-rz", tree).split(b"\0"):
            if row:
                meta, path = row.split(b"\t", 1)
                mode, kind, oid = meta.decode("ascii").split()
                try:
                    path = path.decode("utf-8")
                except UnicodeError:
                    raise PolicyViolation("Candidate Git baseline has non-UTF-8 paths") from None
                result[path] = {"mode": mode, "kind": kind, "oid": oid}
        return result

    def blob(self, oid):
        return self.run("cat-file", "blob", oid)

    def public_snapshot(self, destination, entries, artifacts):
        destination.mkdir()
        # No templates, remote, alternates, native Git configuration or history.
        result = subprocess.run(["git", "-c", "init.templateDir=", "init", "--bare", str(destination)],
                                env=git_environment(), capture_output=True, timeout=120)
        if result.returncode:
            raise StateConflict("Could not initialize public snapshot Git")
        opts = {"git_dir": destination, "index": destination / "index"}
        self.run("config", "core.bare", "false", **opts)
        self.run("read-tree", "--empty", **opts)
        rows = []
        for path, entry in sorted(entries.items()):
            if entry["kind"] == "file":
                raw = artifacts.bytes(entry["object"])
                oid = self.run("hash-object", "-w", "--stdin", raw=raw, **opts).strip()
                rows.append(entry["git_mode"].encode() + b" " + oid + b"\t" + path.encode() + b"\0")
        self.run("update-index", "-z", "--index-info", raw=b"".join(rows), **opts)
        tree = self.run("write-tree", **opts).decode().strip()
        head = self.run("-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "commit-tree", tree,
                        raw=b"Public candidate baseline\n", **opts).decode().strip()
        self.run("update-ref", "refs/heads/main", head, **opts)
        self.run("symbolic-ref", "HEAD", "refs/heads/main", **opts)

    @staticmethod
    def sealed_git_mode(entry):
        """Both legacy admitted modes and v2 normalized entries encode one Git file class."""
        modes = {0o644: "100644", 0o755: "100755"}
        git_mode = modes.get(entry.get("mode"))
        if entry["kind"] != "file" or git_mode is None or git_mode != entry.get("git_mode"):
            raise PolicyViolation("Unsafe candidate entry cannot enter a Git tree")
        return git_mode

    def build_tree(self, baseline, seal, artifacts):
        self.run("read-tree", baseline["tree"])
        expected = dict(baseline["inherited"])
        rows = []
        for path in sorted(baseline["public"]):
            rows.append(b"0 " + b"0" * len(baseline["tree"]) + b"\t" + path.encode() + b"\0")
        for path, entry in sorted(seal.entries.items()):
            if entry["kind"] == "directory":
                continue
            mode = self.sealed_git_mode(entry)
            raw = artifacts.bytes(entry["object"])
            if digest(raw) != entry["hash"] or len(raw) != entry["size"]:
                raise StateConflict("Candidate archive changed before Git tree construction")
            oid = self.run("hash-object", "-w", "--stdin", raw=raw).decode().strip()
            expected[path] = {"mode": mode, "kind": "blob", "oid": oid}
            rows.append(mode.encode() + b" " + oid.encode() + b"\t" + path.encode() + b"\0")
        self.run("update-index", "-z", "--index-info", raw=b"".join(rows))
        tree = self.run("write-tree").decode().strip()
        if self.entries(tree) != expected:
            raise StateConflict("Private candidate tree differs from complete expected membership")
        self.require_checkout_bytes(tree, seal)
        return tree

    def require_tree(self, tree, baseline, seal, artifacts):
        """Verify complete immutable membership without touching any Git index."""
        import hashlib
        if len(tree) not in {40, 64} or any(c not in '0123456789abcdef' for c in tree):
            raise StateConflict('Candidate tree has an invalid object identity')
        algorithm = hashlib.sha1 if len(tree) == 40 else hashlib.sha256
        expected = dict(baseline['inherited'])
        for path, entry in seal.entries.items():
            if entry['kind'] == 'directory':
                continue
            mode = self.sealed_git_mode(entry)
            raw = artifacts.bytes(entry['object'])
            if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                raise StateConflict('Candidate archive changed before tree verification')
            oid = algorithm(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
            expected[path] = {'mode': mode, 'kind': 'blob', 'oid': oid}
        if self.entries(tree) != expected:
            raise StateConflict('Private tree differs from complete sealed and inherited membership')

    def require_commit(self, intent, commit):
        """Verify the full fixed controller commit object, not only tree/parents."""
        import hashlib
        from datetime import datetime, timezone
        try:
            date = datetime.fromisoformat(intent['date'])
            if date.utcoffset() != timezone.utc.utcoffset(date):
                raise ValueError('Expected fixed UTC controller date')
            stamp = str(int(date.timestamp())) + ' +0000'
        except (ValueError, TypeError, OverflowError, AttributeError):
            raise StateConflict('Candidate commit lost its fixed controller date') from None
        raw = ('tree ' + intent['tree'] + '\n' + ''.join('parent ' + parent + '\n' for parent in intent['parents'])
               + f'author aa2 <aa2@localhost> {stamp}\ncommitter aa2 <aa2@localhost> {stamp}\n\n'
               + intent['message']).encode()
        if not isinstance(commit, str) or len(commit) not in {40, 64}:
            raise StateConflict('Candidate commit object identity is invalid')
        algorithm = hashlib.sha1 if len(commit) == 40 else hashlib.sha256
        if (algorithm(b'commit ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != commit
                or self._validation_read('cat-file', 'commit', commit) != raw):
            raise StateConflict('Candidate commit object differs from its fixed intent')

    def require_checkout_bytes(self, tree, seal):
        """Never accept raw verified bytes that publication would transform."""
        for path, entry in seal.entries.items():
            if entry["kind"] != "file":
                continue
            attributes = self._validation_read("check-attr", "-z", "filter", "ident", "working-tree-encoding", "--", path).split(b"\0")
            if any(attributes[i] not in {b"unspecified", b"unset"} for i in range(2, len(attributes) - 1, 3)):
                raise PolicyViolation("Candidate checkout requires an unsupported external conversion")
            converted = self._validation_read("cat-file", "--filters", tree + ":" + path)
            if digest(converted) != entry["hash"]:
                raise StateConflict("Checkout changes candidate bytes; a pre-validation derivation is required")

    def _validation_read(self, *args):
        """Exact queries for these validators, retaining readonly index/ref mounts."""
        if not args or not (args[0] == 'check-attr' or args[:2] in {('cat-file', 'commit'), ('cat-file', '--filters')}):
            raise StateConflict('Unsupported candidate Git validation query')
        token = _git_read_validation.set((self, args))
        try:
            return self.run(*args)
        finally:
            _git_read_validation.reset(token)

    def commit(self, intent):
        if (not intent["ref"].startswith("refs/aa2/") or ".." in intent["ref"]
                or any(not oid or any(c not in "0123456789abcdef" for c in oid)
                       for oid in [intent["tree"], *intent["parents"]])):
            raise PolicyViolation("Candidate commit intent must use private refs and exact Git object identities")
        env = {**git_environment(), "GIT_AUTHOR_DATE": intent["date"], "GIT_COMMITTER_DATE": intent["date"]}
        args = ["-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "commit-tree", intent["tree"]]
        for parent in intent["parents"]:
            args += ["-p", parent]
        commit = self.run(*args, raw=intent["message"].encode(), env=env).decode().strip()
        if self.tree(commit) != intent["tree"]:
            raise StateConflict("Candidate commit tree differs from intent")
        parents = self.run("rev-list", "--parents", "-n", "1", commit).decode().split()[1:]
        if parents != intent["parents"]:
            raise StateConflict("Candidate commit parents differ from intent")
        current = self.run("for-each-ref", "--format=%(objectname)", intent["ref"]).decode().strip()
        if current == commit:
            return commit  # Git succeeded before the durable consumer recorded it.
        if current != intent["before"]:
            raise StateConflict("Candidate ref has an unknown third postimage; preserve it")
        self.run("update-ref", intent["ref"], commit, current or "0" * len(commit))
        return commit


class WorkspaceManager:
    def __init__(self, project: Path):
        self.project = project.resolve()
        self.root = self.project / ".aa2"

    def snapshot_candidate(self, candidates, ref):
        """Preserve a stopped source for recovery without granting acceptance."""
        from datetime import datetime, timezone
        if candidates.store.root != self.root:
            raise StateConflict("Recovery snapshot belongs to a different project")
        data = candidates.record(ref)
        if (data["status"] not in {"AUTHOR_SEALED", "INITIALIZED", "PRECHECKED", "EXECUTION_AUTHORIZED", "VALIDATION_READY",
                                   "VERIFIED", "ACCEPTED", "COMMITTED", "INTEGRATED"}
                or data.get("pending_derivation") or data.get("pending_runtime")):
            raise StateConflict("Recovery snapshot requires a stopped owned candidate; preserve unfinished work")
        if data.get("writer"):
            if (data.get("cleanup", {}).get("status") != "cleaned"
                    or data.get("cleanup", {}).get("lease") != data["writer"].get("lease")):
                raise StateConflict("Recovery snapshot requires its completed writer cleanup")
        else:
            # An inspection input has no writer to clean. Its owned observation
            # closes initialization; fabricated cleanup must never replace it.
            from .candidate_workspace import CandidateRef, CandidateSpec
            try:
                observation = candidates.require_initialization_observation(ref, data)
                if observation["kind"] != "controller_baseline_inspection":
                    initialization = candidates.artifacts.json(data["initialization"])
                    candidates.require_initialization(CandidateSpec.model_validate(data["spec"]),
                        data["baseline"]["commit"], CandidateRef.model_validate(data["parent"]),
                        {**initialization, "receipt": data["initialization"]})
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise StateConflict("Recovery snapshot lost its controller initialization evidence") from exc
        seal = candidates.verify_seal(ref, ref.seal)
        control = self.root / "candidate-control" / ref.run / ref.id / "recovery"
        if control.absolute() != control.resolve() or (control / "index").is_symlink():
            raise StateConflict("Recovery private index ownership changed")
        control.mkdir(exist_ok=True)
        controller = CandidateGit(self.project, Path(ref.source), control)
        key = "candidate-recovery-snapshot/" + ref.id + "/" + ref.seal["hash"]
        saved = candidates.store.get(ref.run, key)
        tree = controller.build_tree(data["baseline"], seal, candidates.artifacts)
        if saved is None:
            target = f"refs/aa2/{ref.run}/recovery-candidates/{ref.id}/{ref.seal['hash']}"
            if controller.run("for-each-ref", "--format=%(objectname)", target).decode().strip():
                raise StateConflict("Unowned recovery ref exists; preserve its unknown outcome")
            intent = {"version": 1, "tree": tree, "parents": [data["baseline"]["commit"]],
                "ref": target, "before": "", "date": datetime.now(timezone.utc).isoformat(),
                "message": "aa2: unaccepted recovery source snapshot"}
            saved = {"version": 1, "kind": "unaccepted_recovery", "phase": "prepared",
                     "candidate": ref.model_dump(), "spec_hash": digest(data["spec"]), "intent": intent}
            candidates.store.checkpoint(ref.run, key, saved)
        if (saved.get("version") != 1 or saved.get("kind") != "unaccepted_recovery"
                or saved.get("candidate") != ref.model_dump() or saved.get("spec_hash") != digest(data["spec"])
                or saved["intent"]["tree"] != tree or saved["intent"]["parents"] != [data["baseline"]["commit"]]):
            raise StateConflict("Recovery snapshot inputs changed; preserve the original journal")
        commit = controller.commit(saved["intent"])
        candidates.verify_seal(ref, ref.seal)
        completed = {**saved, "phase": "completed", "commit": commit}
        if saved != completed:
            candidates.store.checkpoint(ref.run, key, completed)
        return completed

    def merge_candidate_trees(self, candidates, ref, snapshot, incoming, *, common_ancestor=False):
        """Compute a private public-source merge; no ref or acceptance is published."""
        from .candidate_workspace import canonical
        from .readview import sensitive
        if candidates.store.root != self.root or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", incoming):
            raise StateConflict("Baseline merge requires its owned project and exact incoming commit")
        data = candidates.record(ref)
        if common_ancestor:
            candidates.execution_state(ref)
            if not data.get("acceptance") or not data.get("commit"):
                raise StateConflict("Delivery ancestry merge requires its already accepted source")
        seal = candidates.verify_seal(ref, ref.seal)
        key = "candidate-recovery-snapshot/" + ref.id + "/" + ref.seal["hash"]
        if (snapshot != candidates.store.get(ref.run, key) or snapshot.get("phase") != "completed"
                or snapshot.get("candidate") != ref.model_dump() or snapshot.get("kind") != "unaccepted_recovery"):
            raise StateConflict("Baseline merge requires its exact owned recovery snapshot")
        control = self.root / "candidate-control" / ref.run / ref.id / identifier("merge")
        if control.absolute() != control.resolve():
            raise StateConflict("Private merge directory ownership changed")
        control.mkdir()
        source = control / "source"
        source.mkdir()
        controller = CandidateGit(self.project, source, control)
        if controller.tree(snapshot["commit"]) != snapshot["intent"]["tree"]:
            raise StateConflict("Recovery snapshot tree changed before baseline merge")
        from .private_merge import merge_trees, public_tree, validate_configuration
        validate_configuration(controller)
        incoming_entries = controller.entries(incoming)
        public, inherited = {}, {}
        for path, entry in incoming_entries.items():
            canonical(path)
            if (sensitive(Path(path), data["spec"]["sensitive_paths"]) or set(Path(path).parts) & EXCLUDED
                    or entry["mode"] not in {"100644", "100755"}):
                inherited[path] = entry
            else:
                public[path] = entry
        retained_entries = controller.entries(snapshot["commit"])
        retained = {path: retained_entries[path] for path, entry in seal.entries.items() if entry["kind"] == "file"}
        if any(path == hidden or path.startswith(hidden + "/") or hidden.startswith(path + "/")
               for path in retained for hidden in inherited):
            raise StateConflict("Retained source conflicts with the incoming nonpublic baseline")

        ancestor = None
        if common_ancestor:
            ancestors = controller.run("merge-base", "--all", snapshot["commit"], incoming).decode().splitlines()
            if len(ancestors) != 1:
                raise StateConflict("Delivery merge has no unique common ancestor; preserve both accepted histories")
            ancestor = ancestors[0]
            base_entries = {}
            for path, entry in controller.entries(ancestor).items():
                canonical(path)
                if (not sensitive(Path(path), data["spec"]["sensitive_paths"]) and not set(Path(path).parts) & EXCLUDED
                        and entry["mode"] in {"100644", "100755"}):
                    base_entries[path] = entry
            base_tree = public_tree(controller, base_entries)
        else:
            base_tree = public_tree(controller, data["baseline"]["public"])
        incoming_tree, retained_tree = public_tree(controller, public), public_tree(controller, retained)
        tree, conflict_tree, conflicts = merge_trees(controller, candidates.artifacts,
            base_tree, incoming_tree, retained_tree, public, sensitive_paths=data["spec"]["sensitive_paths"])
        candidates.verify_seal(ref, ref.seal)
        result = {"version": 1, "kind": "unaccepted_baseline_merge", "candidate": ref.model_dump(),
            "snapshot": snapshot["commit"], "incoming": incoming, "base_tree": base_tree,
            "incoming_public_tree": incoming_tree, "retained_public_tree": retained_tree,
            "tree": tree, "conflict_tree": conflict_tree, "conflicts": conflicts, "workspace": str(source), "index": str(controller.index),
            "inherited": inherited}
        if common_ancestor:
            result["ancestry"] = {"kind": "accepted_delivery_common_ancestor", "commit": ancestor,
                                  "acceptance": data["acceptance"], "accepted_commit": data["commit"]}
        receipt = candidates.artifacts.put(result, "candidate_baseline_merge")
        candidates.store.checkpoint(ref.run, "candidate-baseline-merge/" + receipt["hash"], {
            "version": 1, "receipt": receipt, "candidate": ref.model_dump(),
            "incoming": incoming, "snapshot": snapshot["commit"]})
        return {**result, "receipt": receipt}

    def accept_candidate(self, candidates, ref, acceptance, message, *, publication=None, before_commit=None, before_tree=None):
        """Commit an already accepted same-source candidate through a private index."""
        from datetime import datetime, timezone

        from .candidate_initial_commit import require_own_close
        from .candidate_workspace import AcceptanceReceipt

        def persist(data):
            if publication is None:
                candidates._save(ref, data)
            else:
                publication(ref, data)
        data = candidates.record(ref)
        require_own_close(candidates, ref, publication=publication, before_tree=before_tree, before_commit=before_commit)
        receipt = AcceptanceReceipt.model_validate(candidates.artifacts.json(acceptance))
        if (data.get("acceptance") != acceptance or receipt.candidate != ref.id or receipt.seal != ref.seal
                or receipt.spec_hash != digest(data["spec"]) or data["status"] not in {"ACCEPTED", "COMMITTED", "INTEGRATED"}):
            raise StateConflict("Candidate commit requires its owned, current acceptance receipt")
        seal = candidates.verify_seal(ref, ref.seal)
        control = self.root / "candidate-control" / ref.run / ref.id
        controller = CandidateGit(self.project, Path(ref.source), control)
        if before_tree is not None:
            before_tree(ref, data, controller)
        if data.get('commit_intent'):
            tree = data['commit_intent']['tree']
            controller.require_tree(tree, data['baseline'], seal, candidates.artifacts)
            controller.require_checkout_bytes(tree, seal)
        else:
            tree = controller.build_tree(data["baseline"], seal, candidates.artifacts)
        if data["spec"]["purpose"] == "reuse_verification" and tree == controller.tree(data["baseline"]["commit"]):
            candidates.require_initialization_observation(ref, data)
            intent = {"version": 1, "kind": "verified_existing_tree", "tree": tree,
                      "commit": data["baseline"]["commit"], "seal": ref.seal, "acceptance": acceptance}
            if data.get("commit_intent") not in (None, intent) or data.get("commit") not in (None, intent["commit"]):
                raise StateConflict("Existing-tree acceptance changed its exact commit binding")
            persist({**data, "commit_intent": intent, "commit": intent["commit"],
                     "status": "INTEGRATED" if data["status"] == "INTEGRATED" else "COMMITTED"})
            return intent["commit"]
        parents = [data["baseline"]["commit"]]
        if data["spec"]["purpose"] in {"delivery_recheck", "delivery_repair", "architecture_reassessment"} and data.get("initialization"):
            if data["spec"]["purpose"] == "architecture_reassessment":
                from .delivery_design_reentry import require_design_source
                require_design_source(candidates, ref, data)
            from .candidate_workspace import CandidateRef, CandidateSpec
            initialization = candidates.artifacts.json(data["initialization"])
            candidates.require_initialization(CandidateSpec.model_validate(data["spec"]), parents[0],
                CandidateRef.model_validate(data["parent"]), {**initialization, "receipt": data["initialization"]})
            ancestry = initialization.get("ancestry", {})
            if ancestry.get("kind") != "accepted_delivery_common_ancestor":
                raise StateConflict("Delivery commit lost its accepted merge ancestry")
            if ancestry["accepted_commit"] not in parents:
                parents.append(ancestry["accepted_commit"])
        intent = data.get("commit_intent")
        if intent is None:
            target = f"refs/aa2/{ref.run}/candidates/{ref.id}"
            before = controller.run("for-each-ref", "--format=%(objectname)", target).decode().strip()
            if before:
                raise StateConflict("An unowned candidate ref already exists")
            intent = {"version": 1, "seal": ref.seal, "acceptance": acceptance, "tree": tree,
                "parents": parents, "message": message.rstrip("\n") + "\n",
                "date": datetime.now(timezone.utc).isoformat(), "ref": target, "before": ""}
            data["commit_intent"] = intent
            persist(data)
        if (intent["tree"] != tree or intent["seal"] != ref.seal or intent["acceptance"] != acceptance
                or intent["parents"] != parents):
            raise StateConflict("Candidate commit intent changed")
        if before_commit is not None:
            before_commit(ref, data)
        commit = controller.commit(intent)
        if data.get("commit") and data["commit"] != commit:
            raise StateConflict("Recorded candidate commit differs from its fixed intent")
        data.update(status="INTEGRATED" if data["status"] == "INTEGRATED" else "COMMITTED", commit=commit)
        persist(data)
        return commit

    def handoff_candidate(self, candidates, ref, target, *, publication=None, before_handoff=None):
        """Journal an exact stage fast-forward; never adopt a third Git postimage."""
        from .safe_files import directory_fd, regular_file
        from .skill_origin import observe_git
        data = candidates.record(ref)
        def persist(after):
            if publication is None:
                candidates._save(ref, after)
            else:
                publication(ref, after)
        seal = candidates.verify_seal(ref, ref.seal)
        from .skill_candidates import verify_anchors
        anchors = verify_anchors(candidates, ref, data)
        omitted_anchors = sorted(name for name in anchors
            if not any(path.startswith(name + "/") and entry["kind"] != "directory"
                        for path, entry in seal.entries.items()))
        if data["status"] not in {"COMMITTED", "INTEGRATED"} or not data.get("acceptance"):
            raise StateConflict("Stage handoff requires a privately committed accepted candidate")
        commit = data["commit"]
        intent = data.get("handoff_intent")
        target = target.absolute()
        if target != target.resolve() or not target.is_relative_to(self.root / "worktrees" / ref.run):
            raise StateConflict("Stage handoff target is not its owned integration checkout")
        from .legacy_plan_document import finish_mode, handoff_preimage, mode_intent, require_mode_preimage
        legacy_mode = mode_intent(candidates, ref, data, target, seal)
        if intent is None:
            before = observe_git(target, "rev-parse", "HEAD")
            if before != data["baseline"]["commit"] or observe_git(target, "status", "--porcelain", "--untracked-files=all"):
                raise StateConflict("Stage integration baseline changed before handoff")
            intent = {"version": 1, "target": str(target), "before": before, "commit": commit,
                      "tree": data["commit_intent"]["tree"], "seal": ref.seal, "acceptance": data["acceptance"]}
            if seal.version == 2:
                intent["comparison"] = 2
            if omitted_anchors:
                intent["git_omitted_anchors"] = omitted_anchors
            if legacy_mode:
                intent["legacy_plan_mode"] = legacy_mode
            data["handoff_intent"] = intent
            persist(data)
        if (intent["target"] != str(target) or intent["commit"] != commit or intent["seal"] != ref.seal
                or intent["acceptance"] != data["acceptance"] or intent["before"] != data["baseline"]["commit"]
                or intent.get("git_omitted_anchors", []) != omitted_anchors
                or intent.get("comparison", 1) != seal.version or intent.get("legacy_plan_mode") != legacy_mode):
            raise StateConflict("Stage handoff intent changed")
        if before_handoff is not None:
            before_handoff(ref, data)
        head = observe_git(target, "rev-parse", "HEAD")
        if head not in {intent["before"], commit} or observe_git(target, "status", "--porcelain", "--untracked-files=all"):
            raise StateConflict("Stage handoff has a third user postimage; preserve the journal")
        if head == intent["before"]:
            if legacy_mode:
                require_mode_preimage(candidates, ref, data, target)
            # Git may overwrite ignored untracked files during checkout. Validate
            # the complete source delta's preimages before granting Git that step.
            for change in seal.delta:
                path = target / change["path"]
                before = change["before"]
                before = handoff_preimage(candidates, ref, data, target, change["path"], before)
                if before is None:
                    if os.path.lexists(path):
                        raise StateConflict("Stage handoff would overwrite an unowned path, including ignored user files")
                elif before["kind"] == "directory":
                    with directory_fd(path) as directory:
                        if observed_mode(path, os.fstat(directory), seal.version, self.root) != before["mode"]:
                            raise StateConflict("Stage directory preimage mode changed")
                    if change["after"] and change["after"]["kind"] != "directory":
                        known = data["baseline"]["accepted_entries"]
                        if any(p.relative_to(target).as_posix() not in known for p in path.rglob("*")):
                            raise StateConflict("Stage directory replacement contains unowned user data")
                else:
                    with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
                        if (observed_mode(path, os.fstat(stream.fileno()), seal.version, self.root) != before["mode"]
                                or digest(stream.read()) != before["hash"]):
                            raise StateConflict("Stage source preimage changed before handoff")
            git(target, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "submodule.recurse=false", "-c", "commit.gpgsign=false",
                "-c", "merge.verifySignatures=false",
                "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                "merge", "--ff-only", "--no-edit", commit)
        finish_mode(target, intent)
        self.verify_stage_checkout(target, intent, seal)
        data.update(status="INTEGRATED", handoff_receipt={**intent, "status": "completed"})
        persist(data)
        return commit

    @staticmethod
    def verify_stage_checkout(target, intent, seal):
        """Read-only handoff check, including the consumer publication boundary."""
        from .safe_files import directory_fd, regular_file
        from .skill_origin import observe_git
        if (str(target) != intent["target"] or observe_git(target, "rev-parse", "HEAD") != intent["commit"]
                or observe_git(target, "rev-parse", "HEAD^{tree}") != intent["tree"]):
            raise StateConflict("Stage handoff Git result differs from its fixed intent")
        # Check real checkout bytes and mode, not merely tree identity. This does
        # not read inherited secret bodies or copy source into the checkout.
        if intent.get("comparison", 1) != seal.version:
            raise StateConflict("Stage handoff has a different source comparison version")
        private_root = Path(seal.source).parents[3]
        for name, entry in seal.entries.items():
            if name in intent.get("git_omitted_anchors", []):
                if (entry["kind"] != "directory" or os.path.lexists(target / name)
                        or any(path.startswith(name + "/") and child["kind"] != "directory"
                               for path, child in seal.entries.items())):
                    raise StateConflict("Git-omitted candidate anchor has an unexpected checkout postimage")
                continue
            if entry["kind"] == "directory":
                with directory_fd(target / name) as directory:
                    if observed_mode(target / name, os.fstat(directory), seal.version, private_root) != entry["mode"]:
                        raise StateConflict("Stage checkout directory mode differs from the accepted source")
                continue
            if entry["kind"] != "file":
                continue
            path = target / name
            with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
                info = os.fstat(stream.fileno())
                if observed_mode(path, info, seal.version, private_root) != entry["mode"] or digest(stream.read()) != entry["hash"]:
                    raise StateConflict("Stage checkout bytes or mode differ from the accepted source")
        if observe_git(target, "status", "--porcelain", "--untracked-files=all"):
            raise StateConflict("Stage checkout changed during handoff verification")

    def initialize(self):
        try:
            top = Path(git(self.project, "rev-parse", "--show-toplevel")).resolve()
        except AA2Error:
            if repository_workspace(self.project):
                raise
            git(self.project, "init", "-b", "main")
        else:
            if top != self.project:
                raise StateConflict("Project must be a Git repository root")
        self._ensure_exclusions()

    def _ensure_exclusions(self):
        exclude = Path(git(self.project, "rev-parse", "--git-path", "info/exclude"))
        if not exclude.is_absolute():
            exclude = self.project / exclude
        old = exclude.read_text() if exclude.exists() else ""
        patterns = {f"/{name}/" for name in EXCLUDED - {".git"}} | {f"{name}/" for name in GENERATED_DIRECTORIES}
        additions = sorted(patterns - set(old.splitlines()))
        if additions:
            atomic_write(exclude, old + "\n" + "\n".join(additions) + "\n")

    def allocate(self, run_id: str, name: str, base: str) -> Path:
        if not name.replace("-", "").replace("_", "").isalnum():
            raise PolicyViolation("Unsafe workspace name")
        # Also upgrade repositories initialized before nested generated directories
        # were excluded. The shared private exclude file covers existing worktrees.
        self._ensure_exclusions()
        path = self.root / "worktrees" / run_id / name
        if path.exists():
            git(path, "rev-parse", "--show-toplevel")
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        git(self.project, "worktree", "add", "--detach", str(path), base)
        return path

    @staticmethod
    def _stage_checkpoint(path, env=None):
        # Preserve already tracked files, including user .env files; never add new secrets.
        git(path, "add", "-u", env=env)
        new_files = [p for p in git(path, "ls-files", "--others", "--exclude-standard", "-z", env=env).split("\0")
                     if p and not any(part in EXCLUDED for part in Path(p).parts)
                     and Path(p).name != ".env" and (not Path(p).name.startswith(".env.") or Path(p).name == ".env.example")]
        for start in range(0, len(new_files), 100):
            git(path, "add", "--", *new_files[start:start + 100], env=env)

    def _checkpoint_tree(self, path, index, flags=""):
        with tempfile.TemporaryDirectory(prefix="aa2-index-") as scratch:
            env = {**git_environment(), "GIT_INDEX_FILE": str(Path(scratch) / "index")}
            git(path, "read-tree", "--empty", env=env)
            git(path, "update-index", "-z", "--index-info", input=index, env=env)
            for row in flags.split("\0"):
                if not row:
                    continue
                tag, name = row[0], row[2:]
                if tag.upper() == "S":
                    git(path, "update-index", "--skip-worktree", "--", name, env=env)
                if tag.islower():
                    git(path, "update-index", "--assume-unchanged", "--", name, env=env)
            self._stage_checkpoint(path, env)
            return git(path, "write-tree", env=env)

    def checkpoint(self, path: Path, ref: str, message: str, *, expected_ref=None, expected_tree=None, expected_parents=None) -> str:
        self._stage_checkpoint(path)
        if expected_tree and git(path, "write-tree") != expected_tree:
            raise StateConflict("Prepared checkpoint tree changed; preserving staged user changes")
        merge_file = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
        if merge_file.exists() or git(path, "diff", "--cached", "--name-only"):
            git(path, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost", "commit", "-m", message)
        commit = git(path, "rev-parse", "HEAD")
        if expected_tree and git(path, "rev-parse", "HEAD^{tree}") != expected_tree:
            raise StateConflict("Prepared checkpoint commit does not contain the complete reviewed tree")
        if expected_parents is not None and git(path, "rev-list", "--parents", "-n", "1", commit).split()[1:] != expected_parents:
            raise StateConflict("Prepared checkpoint merge parents changed; preserving recovery state")
        git(self.project, "update-ref", ref, commit, *([] if expected_ref is None else [expected_ref or "0" * len(commit)]))
        return commit

    def checkpoint_intent(self, path, ref):
        head = git(path, "rev-parse", "HEAD")
        index = git(path, "ls-files", "--stage", "-z")
        flags = git(path, "ls-files", "-v", "-z")
        merge_file = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
        return {"version": 2, "tree": self._checkpoint_tree(path, index, flags), "index_flags": flags,
                "head": head, "parents": [head, *(merge_file.read_text().splitlines() if merge_file.exists() else [])],
                "ref": ref, "ref_before": git(self.project, "for-each-ref", "--format=%(objectname)", ref),
                "source": tree_hash(path), "index": index}

    def finish_checkpoint(self, path, intent):
        """Reconcile an interrupted, reviewed commit without accepting unrelated index/HEAD edits."""
        if tree_hash(path) != intent["source"]:
            raise StateConflict("Prepared checkpoint source changed; preserving user changes")
        expected_tree = intent.get("tree")
        if expected_tree is None:
            if "index" not in intent:
                raise StateConflict("Legacy checkpoint lacks enough evidence to reconstruct its tree")
            flags = git(path, "ls-files", "-v", "-z")
            if any(row and row[0] != "H" for row in flags.split("\0")):
                raise StateConflict("Legacy checkpoint lacks the original index flags; preserve it for reconciliation")
            expected_tree = self._checkpoint_tree(path, intent["index"])
        head = git(path, "rev-parse", "HEAD")
        current_ref = git(self.project, "for-each-ref", "--format=%(objectname)", intent["ref"])
        if current_ref not in {intent["ref_before"], head}:
            raise StateConflict("Prepared checkpoint reference changed")
        if head == intent["head"]:
            merge_file = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"))
            parents = [head, *(merge_file.read_text().splitlines() if merge_file.exists() else [])]
            if parents != intent["parents"]:
                raise StateConflict("Prepared checkpoint merge parents changed; preserving user changes")
            def entries(raw):
                result = {}
                for row in raw.split("\0"):
                    if row:
                        metadata, name = row.split("\t", 1)
                        result.setdefault(name, []).append(metadata)
                return result
            before = entries(intent["index"])
            current = entries(git(path, "ls-files", "--stage", "-z"))
            view = WorkspaceManager(path)
            for name in before.keys() | current.keys():
                if current.get(name) == before.get(name):
                    continue
                actual = view.file_entry(name)
                expected = [f"{actual['mode']} {actual['oid']} 0"] if actual and "oid" in actual else None
                if current.get(name) != expected:
                    raise StateConflict("Prepared checkpoint index changed; preserving staged user changes")
            if self._checkpoint_tree(path, git(path, "ls-files", "--stage", "-z"), git(path, "ls-files", "-v", "-z")) != expected_tree:
                raise StateConflict("Prepared checkpoint tree changed; preserving staged user changes")
            return self.checkpoint(path, intent["ref"], "aa2: reviewed integration repair",
                                   expected_ref=current_ref, expected_tree=expected_tree,
                                   expected_parents=intent["parents"] if len(intent["parents"]) > 1 or git(path, "rev-parse", "HEAD^{tree}") != expected_tree else None)
        parents = git(path, "rev-list", "--parents", "-n", "1", head).split()[1:]
        if (parents != intent["parents"] or git(path, "diff", "--name-only", "HEAD")
                or git(path, "rev-parse", "HEAD^{tree}") != expected_tree):
            raise StateConflict("Prepared checkpoint HEAD changed; preserving user commits")
        git(self.project, "update-ref", intent["ref"], head, current_ref or "0" * len(head))
        return head

    def integrate(self, target: Path, commit: str):
        options = []
        controlled = target.absolute().is_relative_to(self.root / "worktrees")
        if controlled:
            from types import SimpleNamespace

            from .private_merge import validate_configuration
            from .safe_files import read_regular
            controller = CandidateGit(self.project, target, self.root / "candidate-control" / "merge-observer", readonly=True)
            metadata = Path(git(target, "rev-parse", "--path-format=absolute", "--git-dir"))
            if (target.absolute() != target.resolve() or not metadata.is_relative_to(controller.git_dir / "worktrees")
                    or Path(read_regular(metadata / "gitdir", 4096).decode().strip()) != target / ".git"
                    or read_regular(metadata / "HEAD", 4096).decode().strip() != git(target, "rev-parse", "HEAD")):
                raise StateConflict("Controlled task merge requires its owned detached private checkout")
            options = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                "-c", "core.untrackedCache=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
                "-c", "commit.gpgsign=false", "-c", "merge.gpgsign=false", "-c", "merge.verifySignatures=false",
                "-c", "merge.autoStash=false", "-c", "rerere.enabled=false", "-c", "merge.renormalize=false",
                "-c", "submodule.recurse=false"]
            def read_configuration(*args, return_status=False):
                if not return_status or args[:2] not in {("config", "--get"), ("config", "--get-regexp")}:
                    raise StateConflict("Controlled merge configuration adapter supports read queries only")
                observed = subprocess.run(["git", "--literal-pathspecs", "-C", str(target), *options,
                    "config", "--includes", *args[1:]], env=git_environment(), capture_output=True, timeout=30)
                return observed.returncode, observed.stdout
            validate_configuration(SimpleNamespace(run=read_configuration))
        try:
            git(target, *options, "merge-base", "--is-ancestor", commit, "HEAD")
            return
        except AA2Error:
            pass
        try:
            git(target, *options, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost",
                "merge", "--no-edit", "--no-ff", *(["--strategy=ort", "--no-gpg-sign", "--no-verify-signatures"] if controlled else []), commit)
        except AA2Error as exc:
            conflicts = git(target, *options, "diff", "--name-only", "--diff-filter=U", "-z").strip("\0")
            try:
                git(target, *options, "rev-parse", "--verify", "MERGE_HEAD")
            except AA2Error:
                pass
            else:
                git(target, *options, "merge", "--abort")
            if conflicts:
                raise IntegrationConflict("Integration conflict: " + conflicts.replace("\0", ", ")) from exc
            raise

    def release(self, path: Path):
        if path.exists():
            git(self.project, "worktree", "remove", "--force", str(path))

    def head(self, branch: str) -> str:
        try:
            return git(self.project, "rev-parse", "--verify", f"refs/heads/{branch}")
        except AA2Error:
            return ""

    def target_candidates(self) -> list[str]:
        branches = git(self.project, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
        if not branches:
            return ["main"]
        try:
            default = git(self.project, "symbolic-ref", "refs/remotes/origin/HEAD").removeprefix("refs/remotes/origin/")
            if default in branches:
                return [default]
        except AA2Error:
            pass
        conventional = [b for b in branches if b in {"main", "master"}]
        return conventional if len(conventional) == 1 else branches

    def clean_target(self, branch: str, *, switch: bool = False, skill_admission=None, publication=None):
        from .skill_origin import observe_git
        selected_git = observe_git if skill_admission is not None or publication is not None else git
        selected_git(self.project, "check-ref-format", "--branch", branch)
        if branch.startswith("-"):
            raise StateConflict("Invalid target branch")
        admitted = {}
        if publication is not None:
            from .skill_retention import require
            from .store import Store
            if skill_admission is not None or switch or publication[1]["target"] != branch:
                raise StateConflict("Delivery skill retention is not startup or branch-switch authority")
            admitted = require(Store(self.project, readonly=True), publication[0], publication[1])
        if skill_admission is not None:
            from .skill_origin import require_clean_admission
            from .store import Store
            run, receipt = skill_admission
            admitted = require_clean_admission(Store(self.project, readonly=True), run, self.project, branch, receipt)
        status = selected_git(self.project, "status", "--porcelain", "--untracked-files=all", "-z")
        if any(row and (not row.startswith("?? ") or row[3:] not in admitted) for row in status.split("\0")):
            raise StateConflict("项目主目录有未提交或未跟踪的修改。请自行提交或保存到其它目录，再回复 retry；aa2 不会自动暂存或覆盖。")
        for record in selected_git(self.project, "worktree", "list", "--porcelain").split("\n\n"):
            lines = record.splitlines()
            if f"branch refs/heads/{branch}" in lines and f"worktree {self.project}" not in lines:
                raise StateConflict(f"目标分支 {branch} 被另一个 worktree 占用，请先释放该分支")
        try:
            current = selected_git(self.project, "symbolic-ref", "-q", "HEAD")
        except AA2Error:
            current = ""
        if current != f"refs/heads/{branch}":
            if not switch:
                raise StateConflict(f"主目录分支已变化，请切回 {branch} 后继续")
            if not self.head(branch):
                raise StateConflict(f"目标分支不存在：{branch}")
            selected_git(self.project, "switch", "--no-overwrite-ignore", branch)
        if skill_admission is not None:
            require_clean_admission(Store(self.project, readonly=True), run, self.project, branch, receipt)
        if publication is not None:
            require(Store(self.project, readonly=True), publication[0], publication[1])

    def committed_baseline(self, rid: str, target: str, *, skill_admission=None) -> str:
        if skill_admission is not None and skill_admission[0] != rid:
            raise StateConflict("Skill input admission belongs to another run")
        self.clean_target(target, switch=True, skill_admission=skill_admission)
        if skill_admission is not None:
            from .artifacts import ArtifactStore
            entry = ArtifactStore(self.root, readonly=True).json(skill_admission[1])["entry"]
            base = entry.get("baseline", entry["selected_head"])
        else:
            base = self.head(target)
        if not base:
            # Detached empty baseline; the unborn target is not advanced until delivery.
            tree = git(self.project, "hash-object", "-w", "-t", "tree", "--stdin", input="")
            base = git(self.project, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost",
                       "commit-tree", tree, input=f"aa2 empty baseline {rid}\n")
        baseline_ref = f"refs/aa2/{rid}/baseline"
        if skill_admission is not None:
            from .skill_origin import observe_git
            previous = observe_git(self.project, "for-each-ref", "--format=%(objectname)", baseline_ref)
            if previous not in {"", base}:
                raise StateConflict("Skill baseline ref has a third postimage")
            observe_git(self.project, "update-ref", baseline_ref, base, previous or "0" * len(base))
        else:
            git(self.project, "update-ref", baseline_ref, base)
        if skill_admission is not None:
            from .skill_origin import require_clean_admission
            from .store import Store
            require_clean_admission(Store(self.project, readonly=True), rid, self.project, target, skill_admission[1])
        return base

    def is_ancestor(self, older: str, newer: str) -> bool:
        if not older:
            return True
        try:
            git(self.project, "merge-base", "--is-ancestor", older, newer)
            return True
        except AA2Error:
            return False

    def entries(self, commit: str) -> dict:
        if not commit:
            return {}
        result = {}
        for entry in git(self.project, "ls-tree", "-rz", commit).split("\0"):
            if entry:
                meta, path = entry.split("\t", 1)
                mode, kind, oid = meta.split()
                if kind != "blob":
                    raise StateConflict("Automatic delivery does not support submodule entries")
                result[path] = {"mode": mode, "oid": oid}
        return result

    def bind_published_inputs(self, journal, baseline, baseline_hash, snapshot=None):
        """Prove retained main-directory inputs without changing verified source or excluding files globally."""
        work = Path(journal["work"])
        from .skill_origin import ORIGIN_GIT_SETTINGS, observe_git
        observer = observe_git if journal.get("retained_skill_inputs") else None
        verified = source_manifest(work, git_observer=observer)
        current = source_manifest(self.project, git_observer=observer)
        if (source_manifest_hash(verified) != journal["source_hash"]
                or git(work, "rev-parse", "HEAD") != journal["candidate"]):
            raise StateConflict("已验证候选发生变化，无法核对主目录保留输入", phase="delivery")
        if any(current.get(path) != entry for path, entry in verified.items()):
            raise StateConflict("主目录中的已验证文件与候选不符", phase="delivery")
        retained = sorted(current.keys() - verified.keys())
        old_tracked = self.entries(baseline)
        if not retained or set(retained) & old_tracked.keys():
            raise StateConflict("主目录存在无法归因的源码差异", phase="delivery")
        # check-ignore rejects Git's literal-pathspec magic. NUL-delimited stdin
        # supplies exact filenames without shell expansion or option parsing.
        result = subprocess.run(["git", "-C", str(self.project), *(ORIGIN_GIT_SETTINGS if observer else []),
            "check-ignore", "--no-index", "-z", "--stdin"],
            input=os.fsencode("\0".join(retained) + "\0"), capture_output=True, env=git_environment(), timeout=120)
        ignored = set(os.fsdecode(result.stdout).split("\0")) if result.returncode == 0 else set()
        skill_files = self.retained_skill_paths(journal)
        if not set(retained) <= ignored | set(skill_files):
            raise StateConflict("主目录新增文件未通过保留输入核对", phase="delivery")
        if snapshot:
            original = snapshot["entries"]
            proven = (snapshot.get("version") == 1 and snapshot.get("commit") == baseline
                      and snapshot.get("source_hash") == baseline_hash and source_manifest_hash(original) == baseline_hash
                      and all(original.get(path) == current[path] for path in retained))
            proof = "admission_snapshot"
        else:
            if journal.get("retained_skill_inputs"):
                raise StateConflict("Skill input retention requires its original startup snapshot")
            # Old runs recorded a full execution hash but no per-path snapshot.
            # Reconstruct the original baseline from immutable Git objects and
            # still-preserved inputs. Unsupported symlinks fail closed.
            self.checkout_policy(self.project, sorted(old_tracked))
            now_tracked = self.entries(journal["candidate"])
            original = {path: entry for path, entry in current.items() if path not in now_tracked}
            for path, entry in old_tracked.items():
                if entry["mode"] not in {"100644", "100755"}:
                    raise StateConflict("旧基线包含无法安全重建的输入，保留现场核对", phase="delivery")
                content = subprocess.run(["git", "-C", str(self.project), "cat-file", "--filters", f"{baseline}:{path}"],
                    capture_output=True, check=True, env=git_environment(), timeout=120).stdout
                original[path] = ["file", entry["mode"] == "100755", digest(content)]
            proven = source_manifest_hash(original) == baseline_hash
            proof = "reconstructed_admission"
        if not proven:
            raise StateConflict("主目录保留输入已变化，或无法证明其与入场记录一致", phase="delivery")
        binding = {"version": 1, "candidate": journal["candidate"], "source_hash": journal["source_hash"],
            "source_paths": sorted(verified), "retained_paths": retained,
            "retained_hash": digest([(path, current[path]) for path in retained]),
            "baseline": baseline, "baseline_hash": baseline_hash, "proof": proof}
        if journal.get("retained_skill_inputs"):
            binding["skill_retention"] = journal["retained_skill_inputs"]
        binding["digest"] = digest(binding)
        return binding

    def published_input_hash(self, journal, binding):
        if (binding.get("version") != 1
                or binding.get("digest") != digest({key: value for key, value in binding.items() if key != "digest"})
                or binding.get("candidate") != journal["candidate"] or binding.get("source_hash") != journal["source_hash"]):
            raise StateConflict("发布输入绑定与已验证候选不符", phase="delivery")
        if journal.get("retained_skill_inputs"):
            if binding.get("skill_retention") != journal["retained_skill_inputs"]:
                raise StateConflict("Published skill input preservation binding changed")
            self.retained_skill_paths(journal)
        from .skill_origin import observe_git
        current = source_manifest(self.project, git_observer=observe_git if journal.get("retained_skill_inputs") else None)
        source_paths, retained = binding["source_paths"], binding["retained_paths"]
        if set(current) != set(source_paths) | set(retained) or set(source_paths) & set(retained):
            raise StateConflict("主目录输入集合发生变化，保留新增或缺失文件的现场", phase="delivery")
        if source_manifest_hash({path: current[path] for path in source_paths}) != journal["source_hash"]:
            raise StateConflict("主目录中的已验证源码发生变化", phase="delivery")
        if digest([(path, current[path]) for path in retained]) != binding["retained_hash"]:
            raise StateConflict("保留的主目录运行输入已变化，需要核对后重新验证", phase="runtime")
        return source_manifest_hash(current)

    @staticmethod
    def raw_file_hash(path):
        if path.is_symlink():
            return digest(os.readlink(path).encode())
        return file_digest(path) if path.is_file() else None

    def publication_manifest(self, old: str, new: str, work: Path | None = None, *, git_observer=None) -> dict:
        before, after = self.entries(old), self.entries(new)
        view = work or self.project
        self.checkout_policy(view, sorted(after), git_observer=git_observer)
        manifest = {}
        structure = {name: {"before": before.get(name), "after": after.get(name)} for name in before.keys() | after.keys()}
        for name in before.keys() | after.keys():
            entry = after.get(name)
            content = None
            if entry:
                conversion = ["blob", entry["oid"]] if entry["mode"] == "120000" else ["--filters", f"{new}:{name}"]
                if git_observer:
                    from .skill_origin import observe_git_bytes
                    content = observe_git_bytes(view, "cat-file", *conversion)
                else:
                    content = subprocess.run(["git", "-C", str(view), "cat-file", *conversion],
                                             capture_output=True, check=True, env=git_environment(), timeout=120).stdout
            actual = self.publication_entry(name, structure, git_observer=git_observer)
            before_bytes = self.raw_file_hash(self.project / name) if actual and actual != {"directory": True} else None
            after_bytes = digest(content) if content is not None else None
            if before.get(name) != entry or before_bytes != after_bytes:
                manifest[name] = {"before": before.get(name), "after": entry,
                                  "before_bytes": before_bytes, "after_bytes": after_bytes}
        return manifest

    def file_entry(self, name: str, *, git_observer=None):
        path = self.project / name
        # Never inspect through a symlinked parent.
        for parent in path.parents:
            if parent == self.project:
                break
            if parent.is_symlink():
                raise StateConflict(f"Symlinked publication parent: {name}")
        if path.is_symlink():
            content = os.readlink(path).encode()
            mode = "120000"
        elif path.is_file():
            content = path.read_bytes()
            mode = "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"
        elif path.exists():
            return {"directory": True}
        else:
            return None
        if git_observer:
            oid = git_observer(self.project, "hash-object", "--stdin",
                              *([] if mode == "120000" else ["--path", name]), input=os.fsdecode(content))
            return {"mode": mode, "oid": oid.strip()}
        proc = subprocess.run(["git", "-C", str(self.project), "hash-object", "--stdin",
                               *([] if mode == "120000" else ["--path", name])], input=content, capture_output=True, check=True, env=git_environment(), timeout=120)
        return {"mode": mode, "oid": proc.stdout.decode().strip()}

    def check_publication_paths(self, manifest: dict, *, git_observer=None):
        for name, images in manifest.items():
            actual = self.publication_entry(name, manifest, git_observer=git_observer)
            if actual == {"directory": True} and images["before"] is None:
                self._attributable_directory(name, manifest, git_observer=git_observer)
                continue
            if actual != images["before"]:
                raise StateConflict(f"发布路径与基线不符（可能含被忽略的用户文件）：{name}")

    def publication_entry(self, name, manifest, *, git_observer=None):
        """A verified file/link ancestor can hide an absent journal descendant."""
        relative = Path(name)
        for parent in reversed(relative.parents):
            if parent == Path("."):
                continue
            path = self.project / parent
            if path.is_symlink() or path.is_file():
                images = manifest.get(parent.as_posix(), {})
                actual = self.file_entry(parent.as_posix(), git_observer=git_observer)
                if any(actual == images.get(phase) and images.get(phase) is not None
                       and manifest[name].get(phase) is None for phase in ("before", "after")):
                    return None
                raise StateConflict(f"Unattributable publication parent: {name}")
        return self.file_entry(name, git_observer=git_observer)

    def _attributable_directory(self, name, manifest, recovery=False, *, git_observer=None):
        path = self.project / name
        for child in path.rglob("*"):
            relative = child.relative_to(self.project).as_posix()
            if child.is_dir() and not child.is_symlink():
                continue
            if relative not in manifest or not recovery and manifest[relative]["after"] is not None:
                raise StateConflict(f"Publication directory contains unrelated data: {relative}")
            if self.file_entry(relative, git_observer=git_observer) not in (manifest[relative]["before"], manifest[relative]["after"] if recovery else None):
                raise StateConflict(f"Publication directory contains modified data: {relative}")

    @staticmethod
    def checkout_policy(work, paths, *, git_observer=None):
        selected_git = git_observer or git
        records = []
        for start in range(0, len(paths), 100):
            raw = selected_git(work, "check-attr", "-z", "filter", "ident", "working-tree-encoding", "text", "eol", "--", *paths[start:start + 100])
            fields = raw.split("\0")
            for index in range(0, len(fields) - 2, 3):
                path, attribute, value = fields[index:index + 3]
                if attribute in {"filter", "ident", "working-tree-encoding"} and value not in {"unspecified", "unset"}:
                    raise PolicyViolation(f"Unsupported publication conversion: {path} ({attribute})")
                records.append([path, attribute, value])
        for setting in ("core.autocrlf", "core.eol"):
            try:
                value = selected_git(work, "config", "--get", setting)
            except AA2Error:
                value = ""
            records.append([setting, value])
        return digest(records)

    def normalize_checkout(self, work: Path, commit: str) -> str:
        entries = self.entries(commit)
        policy = self.checkout_policy(work, sorted(entries))
        for name, entry in entries.items():
            if entry["mode"] == "120000":
                continue
            path, _ = write_path(work, name)
            content = subprocess.run(["git", "-C", str(work), "cat-file", "--filters", f"{commit}:{name}"],
                                     capture_output=True, check=True, env=git_environment(), timeout=120).stdout
            if path.read_bytes() != content:
                atomic_write(path, content, stat.S_IMODE(path.stat().st_mode))
        return policy

    def retained_skill_paths(self, journal):
        if not journal.get("retained_skill_inputs"):
            return {}
        from .skill_retention import require
        from .store import Store
        run = journal.get("candidate_binding", {}).get("candidate", {}).get("run")
        if not run:
            raise StateConflict("Retained skill delivery lost its candidate run")
        return require(Store(self.project, readonly=True), run, journal)

    def publish(self, target: str, old: str, candidate: str, journal=None, *, publication=None):
        self.clean_target(target, **({"publication": publication} if publication is not None else {}))
        if self.head(target) != old:
            raise StateConflict("Target advanced before publication; reintegration required")
        if journal is None:
            journal = {"target": target, "old": old, "candidate": candidate, "source_comparison": 2,
                       "manifest": self.publication_manifest(old, candidate)}
        if (journal["target"], journal["old"], journal["candidate"]) != (target, old, candidate):
            raise StateConflict("Publication journal does not own the requested fast-forward")
        from .skill_origin import observe_git
        self.check_publication_paths(journal["manifest"], git_observer=observe_git if publication else None)
        # Use the same checked per-file writes on first publication and on
        # replay. A Git checkout can recreate an existing private file as 0644.
        self.recover_publication(journal)

    def recover_publication(self, journal: dict):
        """Repair only journal-attributable pre/post images; never reset a user's tree."""
        target, old, new = journal["target"], journal["old"], journal["candidate"]
        from .skill_origin import observe_git
        selected_git = observe_git if journal.get("retained_skill_inputs") else git
        comparison = journal.get("source_comparison", 1)
        if comparison not in (1, 2):
            raise StateConflict("Unknown publication source comparison")
        if comparison == 2:
            if old:
                try:
                    selected_git(self.project, "merge-base", "--is-ancestor", old, new)
                except AA2Error as exc:
                    raise StateConflict("Public source publication requires a fast-forward") from exc
            directory_access(self.project)
        retained_skills = self.retained_skill_paths(journal)
        observer = selected_git if journal.get("retained_skill_inputs") else None
        current = self.head(target)
        if current not in {old, new}:
            if self.is_ancestor(new, current):
                raise StateConflict("交付后目标分支又有新提交，请恢复交付版本或人工核对后继续；不会重置用户提交")
            raise StateConflict("发布中目标分支发生未知变化，需要人工核对")
        if selected_git(self.project, "symbolic-ref", "-q", "HEAD") != f"refs/heads/{target}":
            raise StateConflict("发布恢复需要主目录位于目标分支")
        lock = Path(selected_git(self.project, "rev-parse", "--git-path", "index.lock"))
        if not lock.is_absolute():
            lock = self.project / lock
        if lock.exists():
            raise StateConflict("Git index.lock 存在，请确认没有其它 Git 进程后处理；aa2 不会删除未知锁")
        tree = selected_git(self.project, "write-tree")
        empty = selected_git(self.project, "hash-object", "-t", "tree", "--stdin", input="")
        old_tree = selected_git(self.project, "rev-parse", f"{old}^{{tree}}") if old else empty
        new_tree = selected_git(self.project, "rev-parse", f"{new}^{{tree}}")
        if tree not in {old_tree, new_tree}:
            raise StateConflict("发布恢复发现未知暂存区修改，保留现场等待处理")
        manifest = journal["manifest"]
        if journal.get("checkout_policy"):
            policy = self.checkout_policy(Path(journal["work"]), sorted(self.entries(new)), git_observer=observer)
            if policy != journal["checkout_policy"]:
                raise StateConflict("Publication conversion policy changed during recovery")
        for name, images in manifest.items():
            actual = self.publication_entry(name, manifest, git_observer=observer)
            if comparison == 2 and actual and actual.get("mode") in {"100644", "100755"}:
                path = self.project / name
                observed_mode(path, path.lstat(), comparison)
            if actual == {"directory": True} and (images["before"] is None or images["after"] is None):
                self._attributable_directory(name, manifest, recovery=True, git_observer=observer)
                continue
            if actual not in (images["before"], images["after"]):
                raise StateConflict(f"发布恢复发现用户修改：{name}")
            raw = self.raw_file_hash(self.project / name) if actual and actual != {"directory": True} else None
            if "before_bytes" in images and raw not in (images["before_bytes"], images["after_bytes"]):
                raise StateConflict(f"Publication recovery found changed file bytes: {name}")
        # Unchanged tracked files must remain clean; nonignored untracked files also block.
        changed = set(selected_git(self.project, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z").split("\0")) - {""}
        untracked = set(selected_git(self.project, "ls-files", "--others", "--exclude-standard", "-z").split("\0")) - {""}
        if changed - manifest.keys() or untracked - manifest.keys() - retained_skills.keys():
            raise StateConflict("发布恢复发现无关用户修改，保留现场等待处理")
        # Remove old leaves before creating parents or replacing directories.
        ordered = sorted(manifest, key=lambda n: (manifest[n]["after"] is not None,
                                                  -len(Path(n).parts) if manifest[n]["after"] is None else len(Path(n).parts), n))
        for name in ordered:
            images = manifest[name]
            actual = self.publication_entry(name, manifest, git_observer=observer)
            raw = self.raw_file_hash(self.project / name) if actual and actual != {"directory": True} else None
            if actual == images["after"] and ("after_bytes" not in images or raw == images["after_bytes"]):
                continue
            if actual == {"directory": True} and images["after"] is None:
                continue
            structural = actual == {"directory": True} and images["before"] is None
            if actual != images["before"] and not structural:
                raise StateConflict(f"发布恢复期间文件变化：{name}")
            path = self.project / name
            after = images["after"]
            if after is None:
                if path.is_dir() and not path.is_symlink():
                    continue  # A completed file-to-directory transition.
                path.unlink(missing_ok=True)
            else:
                if path.is_dir() and not path.is_symlink():
                    for directory in sorted(path.rglob("*"), key=lambda p: -len(p.parts)):
                        directory.rmdir()
                    path.rmdir()
                conversion = ["blob", after["oid"]] if after["mode"] == "120000" else ["--filters", f"{new}:{name}"]
                if observer:
                    from .skill_origin import observe_git_bytes
                    content = observe_git_bytes(self.project, "cat-file", *conversion)
                else:
                    content = subprocess.run(["git", "-C", str(self.project), "cat-file", *conversion],
                                             capture_output=True, check=True, env=git_environment(), timeout=120).stdout
                if "after_bytes" in images and digest(content) != images["after_bytes"]:
                    raise StateConflict("Checkout bytes changed during recovery")
                if after["mode"] == "120000":
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.unlink(missing_ok=True)
                    path.symlink_to(os.fsdecode(content))
                else:
                    if path.is_symlink():
                        path.unlink()
                    if comparison == 2:
                        regular_before = (images["before"] or {}).get("mode") in {"100644", "100755"}
                        write_public_file(path, content, after["mode"] == "100755",
                                          images["before_bytes"] if regular_before else None,
                                          regular_before and images["before"]["mode"] == "100755")
                    else:
                        atomic_write(path, content, 0o755 if after["mode"] == "100755" else 0o644)
        selected_git(self.project, "read-tree", new)
        selected_git(self.project, "update-ref", f"refs/heads/{target}", new, current or "0" * len(new))
        publication = ((journal["candidate_binding"]["candidate"]["run"], journal)
                       if journal.get("retained_skill_inputs") else None)
        self.clean_target(target, **({"publication": publication} if publication is not None else {}))
