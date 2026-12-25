"""Controller-owned source candidates, complete collection and capability contracts.

The source directory is the author's output AND the execution input. Seals are
immutable observations, not acceptance. No method imports author files into a
second execution checkout. Git authority lives outside the author's mount.
"""
from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import Field, model_serializer, model_validator

from .artifacts import ArtifactStore
from .errors import CandidatePathScopeViolation, ControllerContractError, PolicyViolation
from .faults import StateConflict
from .models import Record
from .readview import sensitive
from .safe_files import directory_fd, regular_file
from .source_permissions import directory_access, public_mode
from .util import digest, identifier

PROTOCOL = "workspace-files-v1"
_source_scope = ContextVar("candidate_source_identity", default=None)
_execution_scope = ContextVar("candidate_execution", default=None)
_derivation_outputs = ContextVar("candidate_derivation_outputs", default=())


@contextmanager
def source_identity_scope(ref, sensitive_paths=(), placeholders=(".git",)):
    """Explicit identity adapter for existing checkers; never discover public Git."""
    token = _source_scope.set((ref, tuple(sensitive_paths), placeholders))
    try:
        yield
    finally:
        _source_scope.reset(token)


def scoped_source_manifest(root):
    value = _source_scope.get()
    if value is None or Path(value[0].source) != root:
        return None
    ref, sensitive_paths, placeholders = value
    if (directory_identity(root) != ref.directory_identity
            or stat.S_IMODE(root.stat().st_mode) != ref.directory_mode):
        raise StateConflict("Execution candidate directory was replaced")
    return {"": {"kind": "root", "mode": ref.directory_mode},
            **_shape(collect(root, sensitive_paths=sensitive_paths, placeholders=placeholders,
                             expected_root=[*ref.directory_identity, ref.directory_mode],
                             comparison=ref.version, private_root=root.parents[3] if ref.version == 2 else None))}


@contextmanager
def execution_scope(binding, candidates):
    from .candidate_environment_prerequisite import require_readiness_binding
    from .candidate_initial_checks import require_binding as require_initial_checks
    from .candidate_initial_environment_runtime import require_binding as require_initial_runtime
    require_readiness_binding(candidates, binding)
    require_initial_runtime(binding)
    require_initial_checks(binding)
    data = candidates.execution_state(binding.candidate)
    token = _execution_scope.set(binding)
    try:
        with source_identity_scope(binding.candidate, data["spec"]["sensitive_paths"], data["placeholders"]):
            yield
    finally:
        _execution_scope.reset(token)


def current_execution():
    return _execution_scope.get()


@contextmanager
def provider_scope():
    """A provider never inherits formal execution's dependency/secret mounts."""
    from .candidate_environment_prerequisite import forbid_readiness_provider
    forbid_readiness_provider()
    token = _execution_scope.set(None)
    outputs = _derivation_outputs.set(())
    try:
        yield
    finally:
        _derivation_outputs.reset(outputs)
        _execution_scope.reset(token)


@contextmanager
def controller_git_read_scope(controller):
    """Readonly controller queries omit formal mounts without entering a provider."""
    if not controller.readonly:
        raise StateConflict('Controller read scope cannot authorize a Git writer')
    from .candidate_environment_prerequisite import require_controller_git_read
    require_controller_git_read(controller)
    token = _execution_scope.set(None)
    outputs = _derivation_outputs.set(())
    try:
        yield
    finally:
        _derivation_outputs.reset(outputs)
        _execution_scope.reset(token)


@contextmanager
def derivation_scope(binding, candidates, intent):
    if candidates.record(binding.candidate).get("pending_derivation") != intent:
        raise StateConflict("Generator has no matching durable derivation intent")
    token = _derivation_outputs.set(tuple(Path(binding.candidate.source) / path for path in intent["outputs"]))
    try:
        with execution_scope(binding, candidates):
            yield
    finally:
        _derivation_outputs.reset(token)


def generation_outputs():
    return _derivation_outputs.get()


def require_execution_access(workspace, state_root=None):
    """Reject bare-Path formal execution of a registered candidate namespace.

    Path recognition only rejects an unbound call; it never grants acceptance or
    execution. An actual capability must still match owned Store records.
    """
    if state_root is None:
        state_root = next((parent for parent in workspace.parents
                           if parent.name == ".aa2" and workspace.is_relative_to(parent / "candidates")), None)
    if state_root is None or not workspace.is_relative_to(state_root / "candidates"):
        return
    binding = current_execution()
    if binding is None or not workspace.is_relative_to(Path(binding.candidate.source)):
        raise PolicyViolation("Formal candidate execution requires its explicit execution binding")
    from .store import Store
    candidates = CandidateWorkspace(Store(state_root.parent, readonly=True), None)
    data = candidates.execution_state(binding.candidate)
    if data.get("execution_gate") != binding.gate or candidates.artifacts.json(binding.gate).get("seal") != binding.seal:
        raise StateConflict("Candidate execution gate is unavailable or stale")
    if data.get("pending_derivation"):
        if not generation_outputs():
            raise StateConflict("An unfinished source generator blocks ordinary execution")
    else:
        candidates.verify_seal(binding.candidate, binding.seal)


def execution_path(path):
    """Resolve a declared execution path to its exact host backing, not a copy."""
    binding = current_execution()
    if binding is None:
        return path
    source = Path(binding.candidate.source)
    for mount in sorted(binding.mounts, key=lambda row: len(Path(row["path"]).parts), reverse=True):
        target = source / mount["path"]
        if path == target or path.is_relative_to(target):
            return Path(mount["backing"]) / path.relative_to(target)
    return path


def canonical(path: str) -> str:
    value = PurePosixPath(path)
    try:
        path.encode("utf-8")
    except UnicodeError:
        raise PolicyViolation("Candidate filenames must be UTF-8") from None
    if (not path or value.is_absolute() or str(value) != path or ".." in value.parts
            or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise PolicyViolation("Noncanonical candidate path")
    return path


class CandidateSpec(Record):
    version: Literal[1] = 1
    protocol: Literal["workspace-files-v1"] = PROTOCOL
    run: str
    operation: str
    stage: str
    purpose: str
    generation: int = Field(ge=1)
    allowed_paths: list[str]
    task: str = ""
    origin: str = ""
    revision: str = ""
    permits: list[str] = []
    generated_paths: list[str] = []
    sensitive_paths: list[str] = []
    contracts: dict[str, str] = {}
    repair_basis: str | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_spec(self, handler):
        data = handler(self)
        if self.repair_basis is None:
            data.pop("repair_basis", None)
        return data

    @model_validator(mode="after")
    def scope_kind(self):
        if self.purpose == "prototype_admission_review":
            if self.stage != "prototype" or self.allowed_paths or not self.contracts.get("prototype_admission"):
                raise ValueError("Admitted prototype review requires an empty author scope and its receipt")
            return self
        if not self.allowed_paths and not (self.stage == "readme" and self.purpose == "reuse_verification"
                                           and self.contracts.get("reuse_input")):
            raise ValueError("An author candidate requires a nonempty scope")
        if self.purpose == "reuse_verification" and (self.stage != "readme" or self.allowed_paths):
            raise ValueError("A no-author reuse candidate requires an empty scope")
        return self

    @classmethod
    def for_run(cls, store, **values):
        """Bind a new reservation; never rewrite an already persisted spec."""
        contracts = dict(values.get("contracts", {}))
        from .acceptance_clauses import repair_basis
        basis = repair_basis(store, values)
        if basis is not None:
            values["repair_basis"] = digest(basis)
        policy = store.get(values["run"], "skills/policy")
        if policy is not None:
            from .skill_policy import SkillPolicyService
            SkillPolicyService(store).require_policy(values["run"], policy)
            if contracts.get("task_skill_policy", policy["hash"]) != policy["hash"]:
                raise StateConflict("Candidate request has a different run skill policy")
            contracts["task_skill_policy"] = policy["hash"]
        return cls(**{**values, "contracts": contracts})


class CandidateRef(Record):
    version: Literal[1, 2] = 1
    id: str
    run: str
    source: str
    directory_identity: list[int]
    directory_mode: int
    baseline: dict
    seal: dict | None = None


class WorkspaceAccess(Record):
    version: Literal[1] = 1
    mode: Literal["read_only", "candidate_write"]
    purpose: str
    candidate: CandidateRef | None = None
    lease: str = ""
    input_seal: dict | None = None

    @model_validator(mode="after")
    def writer_identity(self):
        if self.mode == "candidate_write" and (self.candidate is None or not self.lease or self.input_seal is None):
            raise ValueError("Candidate writes require an owned candidate, input seal and exclusive lease")
        return self


class SourceSeal(Record):
    version: Literal[1, 2] = 1
    candidate: str
    source: str
    directory_identity: list[int]
    root_mode: int
    origin: Literal["baseline", "author", "controller"]
    predecessor: dict | None = None
    entries: dict[str, dict]
    delta: list[dict]
    author_delta: list[dict]
    complete: Literal[True] = True
    cleanup: dict | None = None


class DocumentRef(Record):
    version: Literal[1] = 1
    path: str
    object: dict
    seal: dict


class DerivationReceipt(Record):
    version: Literal[1] = 1
    candidate: str
    generator: str
    generator_version: str
    input_seal: dict
    output_seal: dict
    outputs: list[str]
    delta: list[dict]
    runtime_artifacts: list[dict] = []
    cleanup: dict
    intent: dict | None = None


class ExecutionBinding(Record):
    version: Literal[1] = 1
    candidate: CandidateRef
    seal: dict
    gate: dict
    commands: list[dict]
    mounts: list[dict] = []
    environment: dict = {}
    derivations: list[dict] = []
    input_identities: dict[str, str] = {}


class AcceptanceReceipt(Record):
    version: Literal[1] = 1
    candidate: str
    seal: dict
    spec_hash: str
    metadata: dict
    gates: dict[str, dict]
    contracts: dict[str, str]


def directory_identity(path):
    with directory_fd(path) as fd:
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino]


def _stat_identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _shape(entries):
    # Objects name the same bytes but their kind is not source identity.
    return {path: {key: value for key, value in entry.items() if key != "object"}
            for path, entry in entries.items()}


def delta(before, after):
    left, right = _shape(before), _shape(after)
    return [{"path": path, "before": before.get(path), "after": after.get(path)}
            for path in sorted(left.keys() | right.keys()) if left.get(path) != right.get(path)]


def collect(source: Path, artifacts: ArtifactStore | None = None, *, sensitive_paths=(), placeholders=(), expected_root=None,
            legacy_git_marker=None, admission_prefix="", file_kind="candidate_file", expected_paths=None,
            identities_out=None, comparison=1, private_root=None):
    """Enumerate every entry without following links or consulting Git/ignore rules.

    Unsafe types are observations, never read targets. Sensitive path conflicts
    stop before opening bytes. Two complete descriptor-relative traversals bind
    the member set and stat identities; each file's hash and archive use one fd.
    This does NOT establish writer quiescence; the caller must prove cleanup.
    """
    placeholders = ({canonical(p): value for p, value in placeholders.items()} if isinstance(placeholders, dict)
                    else {canonical(p): {"kind": "directory"} for p in placeholders})
    if comparison not in (1, 2):
        raise StateConflict("Unknown source collection comparison version")
    private = directory_access(source, private_root) if comparison == 2 else False
    entries, observations = {}, {}

    def scan(parent, prefix, *, archive):
        names = sorted(os.listdir(parent))
        result = {}
        for name in names:
            path = canonical((prefix / name).as_posix())
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            result[path] = _stat_identity(info)
            mode = stat.S_IMODE(info.st_mode)
            if path == ".git" and legacy_git_marker is not None:
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or [info.st_dev, info.st_ino, mode, info.st_size] != legacy_git_marker["identity"]):
                    raise StateConflict("Retained legacy Git marker changed")
                with regular_file(parent, name) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != legacy_git_marker["hash"]:
                        raise StateConflict("Retained legacy Git marker changed")
                continue
            if path in placeholders:
                placeholder = placeholders[path]
                if placeholder.get("identity") not in (None, [info.st_dev, info.st_ino]):
                    raise StateConflict("Candidate mount placeholder was replaced")
                if placeholder.get("kind") == "file":
                    if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
                        raise StateConflict("Candidate file placeholder contains unclassified writes")
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    raise StateConflict("Candidate mount placeholder changed type")
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if os.listdir(child) or _stat_identity(os.fstat(child)) != _stat_identity(info):
                        raise StateConflict("Candidate mount placeholder contains unclassified writes")
                finally:
                    os.close(child)
                continue
            if sensitive(Path(admission_prefix) / path, sensitive_paths):
                raise PolicyViolation("Candidate contains a protected material path; bytes were not archived")
            if ".git" in PurePosixPath(path).parts or ".aa2" in PurePosixPath(path).parts:
                raise PolicyViolation("Candidate contains unregistered Git or controller metadata")
            if expected_paths is not None:
                kind = expected_paths.get(path, {}).get("kind")
                if info.st_uid != os.geteuid() or not ((kind == "directory" and stat.S_ISDIR(info.st_mode))
                        or (kind == "file" and stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                    raise StateConflict("Unexpected member or type in retained candidate preparation source")
            if comparison == 2 and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                if info.st_uid not in {0, os.geteuid()}:
                    raise PolicyViolation("Public source has an untrusted owner: " + path)
                mode = public_mode(mode, directory=stat.S_ISDIR(info.st_mode), private=private)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if _stat_identity(os.fstat(child)) != _stat_identity(info):
                        raise StateConflict("Candidate directory changed during enumeration")
                    result.update(scan(child, PurePosixPath(path), archive=archive))
                    if _stat_identity(os.fstat(child)) != _stat_identity(info):
                        raise StateConflict("Candidate directory changed during enumeration")
                finally:
                    os.close(child)
                entry = {"kind": "directory", "mode": mode}
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                with regular_file(parent, name) as stream:
                    if _stat_identity(os.fstat(stream.fileno())) != _stat_identity(info):
                        raise StateConflict("Candidate file changed before capture")
                    if artifacts is not None and archive:
                        ref = artifacts.put_stream(stream, file_kind)
                        sha = ref["hash"]
                    else:
                        ref = None
                        sha = hashlib.file_digest(stream, "sha256").hexdigest()
                    if _stat_identity(os.fstat(stream.fileno())) != _stat_identity(info):
                        raise StateConflict("Candidate file changed during capture")
                entry = {"kind": "file", "mode": mode, "size": info.st_size, "hash": sha,
                         "git_mode": "100755" if mode & 0o111 else "100644"}
                if ref is not None:
                    entry["object"] = ref
            else:
                kind = ("hardlink" if stat.S_ISREG(info.st_mode) else "symlink" if stat.S_ISLNK(info.st_mode)
                        else "special")
                entry = {"kind": kind, "mode": mode, "links": info.st_nlink}
            if archive:
                entries[path] = entry
            elif _shape({path: entries[path]}) != _shape({path: entry}):
                raise StateConflict("Candidate content changed during enumeration")
            if _stat_identity(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stat_identity(info):
                raise StateConflict("Candidate entry changed during enumeration")
        if sorted(os.listdir(parent)) != names:
            raise StateConflict("Candidate members changed during enumeration")
        return result

    try:
        with directory_fd(source) as root:
            info = os.fstat(root)
            if expected_root is not None and [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != list(expected_root):
                raise StateConflict("Candidate traversal root does not match its frozen device, inode and mode")
            identity = _stat_identity(info)
            observations = scan(root, PurePosixPath(), archive=True)
            if scan(root, PurePosixPath(), archive=False) != observations or _stat_identity(os.fstat(root)) != identity:
                raise StateConflict("Candidate changed during complete collection")
            if comparison == 2 and directory_access(source, private_root) != private:
                raise StateConflict("Candidate isolation changed during collection")
            if identities_out is not None:
                identities_out.update({".": identity, **observations})
    except (OSError, ValueError, KeyError) as error:
        raise StateConflict("Candidate enumeration incomplete; preserve the source and retry only after reconciliation") from error
    return entries


def materialize_directory_metadata(source, entries, root_contract, root_mode):
    """Restore verified directory metadata on a newly owned input, using one root fd."""
    directories = [(canonical(name), row) for name, row in entries.items() if row['kind'] == 'directory']
    with directory_fd(source) as root:
        info = os.fstat(root)
        if [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != root_contract:
            raise StateConflict('Repair input root changed before materialization')
        @contextmanager
        def opened(name, create=False):
            fd = os.dup(root)
            try:
                for part in PurePosixPath(name).parts:
                    if create:
                        try:
                            os.mkdir(part, 0o755, dir_fd=fd)
                        except FileExistsError:
                            pass
                    child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = child
                yield fd
            finally:
                os.close(fd)
        identities = {}
        for name, _ in sorted(directories, key=lambda row: len(PurePosixPath(row[0]).parts)):
            with opened(name, create=True) as directory:
                info = os.fstat(directory)
                identities[name] = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]
        for name, entry in sorted(directories, key=lambda row: -len(PurePosixPath(row[0]).parts)):
            with opened(name) as directory:
                info = os.fstat(directory)
                if [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)] != identities[name]:
                    raise StateConflict('Repair input directory changed during materialization')
                os.fchmod(directory, entry['mode'])
                os.fsync(directory)
        os.fchmod(root, root_mode)
        os.fsync(root)
        if directory_identity(source) != root_contract[:2]:
            raise StateConflict('Repair input root was replaced during materialization')
        root_contract[2] = root_mode


class CandidateWorkspace:
    def __init__(self, store, resources):
        self.store, self.resources = store, resources
        self.artifacts = ArtifactStore(store.root, store=store)

    def _key(self, cid):
        if not cid.startswith("candidate_") or not cid.replace("_", "").isalnum():
            raise StateConflict("Invalid controller candidate ID")
        return "workspace-candidate/" + cid

    def record(self, ref: CandidateRef):
        data = self.store.get(ref.run, self._key(ref.id))
        if not data or data.get("version") != 1 or data.get("protocol") != PROTOCOL:
            raise StateConflict("Missing or unknown candidate contract")
        current = CandidateRef.model_validate(data["ref"])
        expected = self.store.root / "candidates" / ref.run / ref.id / "source"
        if (current != ref or Path(ref.source) != expected or expected.absolute() != expected.resolve()
                or directory_identity(expected) != ref.directory_identity
                or stat.S_IMODE(expected.stat().st_mode) != ref.directory_mode):
            raise StateConflict("Candidate identity changed; preserve its directory")
        return data

    def unaccepted_document_hash(self, ref, data, document):
        """Bind a cleaned writer's private tree without treating any of its edits as a proposal."""
        from .skill_candidates import require_binding
        require_binding(self, ref, data)
        initial = self.artifacts.json(ref.seal)
        if (initial["origin"] != "baseline" or initial["candidate"] != ref.id
                or initial["predecessor"] != (data["parent"] or {}).get("seal")):
            raise StateConflict("Unaccepted document lost its original input seal")
        live = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"],
                       placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                       comparison=ref.version, private_root=self.store.root)
        for change in delta(initial["entries"], live):
            path, after = change["path"], change["after"]
            if not (path == document and after and after["kind"] == "file" and after["mode"] == 0o644
                    or Path(path) in Path(document).parents and change["before"] is None
                    and after == {"kind": "directory", "mode": 0o755}):
                raise StateConflict("Unaccepted writer changed files outside the original document scope")
        return digest(live)

    def derived_ref(self, ref):
        """Reconcile only this candidate's durable, contiguous controller derivations."""
        data = self.store.get(ref.run, self._key(ref.id), {})
        current = CandidateRef.model_validate(data.get("ref", {}))
        if current.model_copy(update={"seal": ref.seal}) != ref:
            raise StateConflict("Candidate derivation changed source ownership")
        expected = ref.seal
        if current.seal != expected:
            for item in data.get("derivations", []):
                receipt = DerivationReceipt.model_validate(self.artifacts.json(item))
                if receipt.candidate == ref.id and receipt.input_seal == expected:
                    expected = receipt.output_seal
            if expected != current.seal:
                raise StateConflict("Candidate successor lacks its complete controller derivation chain")
        self.verify_seal(current, current.seal)
        return current

    def _save(self, ref, data):
        from .candidate_environment_prerequisite import forbid_readiness_mutation
        forbid_readiness_mutation()
        self.store.checkpoint(ref.run, self._key(ref.id), data)

    def require_initialization(self, spec, commit, parent, initialization):
        """Validate the owned merge before reserving another writer or its budget."""
        if initialization.get('kind') == 'legacy_report_initialization':
            if parent is not None:
                raise StateConflict('Historical report initialization cannot substitute a candidate parent')
            from .legacy_report_reassessment import require_initialization
            return require_initialization(self, spec, commit, initialization)
        if initialization.get('kind') == 'failed_generator_repair_input':
            if parent is not None:
                raise StateConflict('A failed generator input cannot substitute a normal successful parent seal')
            from .candidate_environment_repair import require_initialization
            return require_initialization(self, spec, commit, initialization)
        if initialization.get('kind') == 'failed_initial_resolution_repair_input':
            if parent is not None:
                raise StateConflict('Initial resolver repair cannot substitute a successful parent seal')
            from .candidate_initial_repair import require_initialization
            return require_initialization(self, spec, commit, initialization)
        if initialization.get("kind") == "legacy_source_initialization":
            if parent is not None:
                raise StateConflict("Historical input cannot substitute a new-protocol parent")
            from .legacy_source import require_initialization
            return require_initialization(self, spec, commit, initialization)
        try:
            receipt = initialization.get("receipt", {})
            owned = self.store.get(spec.run, "candidate-baseline-merge/" + receipt.get("hash", ""), {})
            if not isinstance(owned, dict):
                raise StateConflict("Candidate initialization lacks its exact owned merge and repair purpose")
            conflict = bool(initialization.get("conflicts"))
            tree = initialization.get("conflict_tree") if conflict else initialization.get("tree")
            if (parent is None or parent.run != spec.run or initialization.get("kind") != "unaccepted_baseline_merge"
                    or initialization.get("candidate") != parent.model_dump() or initialization.get("incoming") != commit
                    or not tree or conflict and (spec.stage != "implement" or spec.purpose not in {"merge_repair", "delivery_repair"})
                    or owned.get("receipt") != receipt or owned.get("candidate") != parent.model_dump()
                    or owned.get("incoming") != commit or owned.get("snapshot") != initialization.get("snapshot")
                    or self.artifacts.json(receipt) != {k: v for k, v in initialization.items() if k != "receipt"}
                    or self.record(parent)["spec"]["sensitive_paths"] != spec.sensitive_paths):
                raise StateConflict("Candidate initialization lacks its exact owned merge and repair purpose")
            self.verify_seal(parent, parent.seal)
            ancestry = initialization.get("ancestry")
            if ancestry is not None:
                accepted = self.execution_state(parent)
                if (ancestry.get("kind") != "accepted_delivery_common_ancestor"
                        or ancestry.get("acceptance") != accepted.get("acceptance")
                        or ancestry.get("accepted_commit") != accepted.get("commit")):
                    raise StateConflict("Delivery merge lost its original accepted input")
            return tree
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("Candidate initialization evidence is unavailable or corrupt") from exc

    def initialize_recheck(self, ref):
        """Close a controller merge input without inventing an author or approval."""
        data = self.record(ref)
        if data["status"] != "PREPARED" or data.get("writer") or not data.get("initialization") or not data.get("parent"):
            raise StateConflict("Read-only baseline continuation requires an unissued owned merge input")
        merge = self.artifacts.json(data["initialization"])
        self.require_initialization(CandidateSpec.model_validate(data["spec"]), data["baseline"]["commit"],
            CandidateRef.model_validate(data["parent"]), {**merge, "receipt": data["initialization"]})
        if merge.get("conflicts"):
            raise StateConflict("A conflicted baseline cannot become a no-author recheck")
        self.verify_seal(ref, ref.seal)
        observation = self.artifacts.put({"version": 1, "kind": "controller_baseline_recheck",
            "candidate": ref.model_dump(), "spec_hash": digest(data["spec"]),
            "initialization": data["initialization"], "parent": data["parent"]}, "candidate_initialization_observation")
        data.update(status="INITIALIZED", initialization_observation=observation)
        self._save(ref, data)
        return observation

    def require_initialization_observation(self, ref, data):
        observation = self.artifacts.json(data.get("initialization_observation", {}))
        initial_ref = ref.model_copy(update={"seal": data["input_seal"]})
        if observation.get("kind") == "controller_delivery_continuation":
            from .delivery_design_reentry import require_final_source
            require_final_source(self, ref, data)
            return observation
        if observation.get("kind") == "controller_baseline_inspection":
            owner = self.store.get(ref.run, observation.get("owner", ""), {})
            if (observation.get("version") != 1 or observation.get("candidate") != initial_ref.model_dump()
                    or observation.get("spec_hash") != digest(data["spec"])
                    or observation.get("baseline") != ref.baseline or data.get("parent") or data.get("writer")
                    or data.get("initialization") or data["spec"]["purpose"] != "reuse_verification"
                    or owner.get("input") != observation.get("input")
                    or data["spec"]["contracts"].get("reuse_input") != digest(observation["input"])):
                raise StateConflict("Controller baseline inspection lost its exact accepted input owner")
            return observation
        if (observation.get("version") != 1 or observation.get("kind") != "controller_baseline_recheck"
                or observation.get("candidate") != initial_ref.model_dump()
                or observation.get("spec_hash") != digest(data["spec"])
                or observation.get("initialization") != data.get("initialization")
                or observation.get("parent") != data.get("parent") or data.get("writer")):
            raise StateConflict("Controller baseline observation changed; no author cleanup may be invented")
        return observation

    def initialize_baseline_inspection(self, ref, owner):
        data = self.record(ref)
        pending = self.store.get(ref.run, owner, {})
        if (data["status"] != "PREPARED" or data.get("writer") or data.get("parent") or data.get("initialization")
                or data["spec"]["stage"] != "readme" or data["spec"]["purpose"] != "reuse_verification"
                or data["spec"]["allowed_paths"] or pending.get("spec") != data["spec"]
                or pending.get("base") != data["baseline"]["commit"]
                or data["spec"]["contracts"].get("reuse_input") != digest(pending.get("input"))):
            raise StateConflict("Baseline inspection requires its exact no-author consumer reservation")
        self.verify_seal(ref, ref.seal)
        observation = self.artifacts.put({"version": 1, "kind": "controller_baseline_inspection",
            "candidate": ref.model_dump(), "spec_hash": digest(data["spec"]), "baseline": ref.baseline,
            "owner": owner, "input": pending["input"]}, "candidate_initialization_observation")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if (self.store.checkpoint_get_db(db, ref.run, self._key(ref.id)) != data
                    or self.store.checkpoint_get_db(db, ref.run, owner) != pending):
                raise StateConflict("Baseline inspection changed before initialization publication")
            self.store._put(db, ref.run, self._key(ref.id), {**data, "status": "INITIALIZED", "initialization_observation": observation})
        return observation

    def create(self, spec: CandidateSpec, commit: str, *, parent: CandidateRef | None = None, initialization=None,
               edit_authority=None, preparation=None, comparison=None, retry=None):
        """Materialize a baseline before dispatch. Never apply a response to a checkout."""
        from .candidate_environment_prerequisite import forbid_readiness_mutation
        forbid_readiness_mutation()
        from .skill_candidates import (
            INITIALIZATION_UNKNOWN,
            bind_candidate,
            policy_for,
            prepare_anchors,
            reserve_candidate,
        )
        from .workspace import CandidateGit
        skill_policy = policy_for(self, spec)
        if preparation is not None and (skill_policy is None or parent is not None or initialization is not None
                                        or edit_authority is not None):
            raise StateConflict("Scoped candidate preparation requires a fresh skill candidate")
        if spec.purpose == "delivery_continuation" or spec.contracts.get("delivery_final_reentry"):
            from .delivery_design_reentry import require_final_creation
            require_final_creation(self, spec, commit, parent, initialization)
        if spec.purpose in {"final_task_repair", "final_task_recheck"}:
            from .final_task_repair import require_author
            require_author(self, spec, commit, parent, initialization=initialization)
        development = None
        if edit_authority is not None:
            from .skill_development import require_authority
            if skill_policy is None:
                raise StateConflict("skill_development_requires_run_policy")
            development = require_authority(self, spec, skill_policy, edit_authority)
        if not spec.run or Path(spec.run).name != spec.run or spec.run in {".", ".."}:
            raise PolicyViolation("Invalid candidate run")
        if initialization is not None:
            if initialization.get('kind') == 'failed_initial_resolution_repair_input':
                from .candidate_initial_repair import require_creation
                require_creation(self, spec, commit, initialization)
            initial_tree = self.require_initialization(spec, commit, parent, initialization)
        accepted_parent = False
        if parent is not None and initialization is None:
            parent_record = self.record(parent)
            self.verify_seal(parent, parent.seal)
            if parent_record["spec"]["sensitive_paths"] != spec.sensitive_paths:
                raise StateConflict("Parent source admission policy changed before candidate initialization")
            if parent_record["baseline"]["commit"] != commit:
                self.execution_state(parent)
                controller = CandidateGit(self.store.root.parent, Path(parent.source),
                    self.store.root / "candidate-control" / parent.run / parent.id)
                if (parent_record.get("commit") != commit or not parent_record.get("acceptance")
                        or controller.tree(commit) != parent_record.get("commit_intent", {}).get("tree")):
                    raise StateConflict("Parent candidate requires exact accepted-commit or explicit merge reconciliation")
                accepted_parent = True
        cid = identifier("candidate")
        creation = None
        if skill_policy is not None:
            cid, new, creation = reserve_candidate(self, spec, commit, parent, initialization, cid, edit_authority,
                                         preparation=preparation, retry=retry)
            if not new:
                retained = self.store.get(spec.run, self._key(cid), {})
                if retained.get("status") != "PREPARED" or not retained.get("ref"):
                    raise StateConflict(INITIALIZATION_UNKNOWN)
                ref = CandidateRef.model_validate(retained["ref"])
                self.verify_seal(ref, ref.seal)
                return ref
        if comparison is None:
            ordinary = (spec.purpose in {"specification", "research", "research_recovery", "architecture",
                                         "prototype", "initial_plan", "implementation", "documentation",
                                         "task_repair", "merge_repair", "plan_amendment",
                                         "visual_nomination", "visual_compositions", "visual_direction", "visual_alternatives"}
                        and not ({"legacy_plan_document", "delivery_plan_reentry", "delivery_scope_successor"}
                                 & spec.contracts.keys())
                        and initialization is None and preparation is None and edit_authority is None
                        and (parent is None or parent.version == 2))
            comparison = 2 if ordinary else 1
        if comparison not in (1, 2):
            raise StateConflict("Unknown candidate source comparison version")
        base = self.store.root / "candidates" / spec.run / cid
        control = self.store.root / "candidate-control" / spec.run / cid
        # Registration precedes creation. A hold survives terminal-run GC too.
        resource = self.resources.register(base, "candidate", spec.run)
        control_resource = self.resources.register(control, "candidate_control", spec.run)
        holds = [self.resources.hold(path, "candidate lifecycle", spec.run) for path in (base, control)]
        key = self._key(cid)
        initial = {"version": 1, "protocol": PROTOCOL, "status": "RESERVED", "spec": spec.model_dump(),
                   "resources": [resource, control_resource], "holds": holds, "baseline_commit": commit,
                   "parent": parent.model_dump() if parent else None,
                   **({"legacy_origin": initialization["observation"]}
                      if initialization is not None and initialization.get("kind") == "legacy_source_initialization" else {}),
                   **({"initialization": initialization["receipt"]} if initialization is not None else {})}
        self.store.checkpoint(spec.run, key, initial)
        source = base / "source"
        if creation is not None:
            root_contract = creation.create_source(base)
        else:
            source.mkdir(parents=True)
            with directory_fd(source) as root:
                initial_root = os.fstat(root)
                root_contract = [initial_root.st_dev, initial_root.st_ino, stat.S_IMODE(initial_root.st_mode)]
        (source / ".git").mkdir()
        (base / "runtime").mkdir()
        control.mkdir(parents=True)
        git = CandidateGit(self.store.root.parent, source, control)
        entries = git.entries(commit)
        public, inherited = {}, {}
        from .workspace import EXCLUDED
        for path, entry in entries.items():
            canonical(path)
            if (sensitive(Path(path), spec.sensitive_paths) or set(Path(path).parts) & EXCLUDED
                    or entry["mode"] not in {"100644", "100755"}):
                inherited[path] = entry
            else:
                public[path] = entry
        accepted_entries = None
        if initialization is not None:
            if inherited != initialization["inherited"]:
                raise StateConflict("Incoming nonpublic entries changed before candidate initialization")
            accepted_entries = {}
            for path, entry in public.items():
                raw = git.blob(entry["oid"])
                obj = self.artifacts.put(raw, "candidate_file")
                accepted_entries[path] = {"kind": "file", "mode": 0o755 if entry["mode"] == "100755" else 0o644,
                    "git_mode": entry["mode"], "size": len(raw), "hash": obj["hash"], "object": obj}
                for directory in Path(path).parents:
                    if directory != Path('.'):
                        accepted_entries.setdefault(directory.as_posix(), {"kind": "directory", "mode": 0o755})
            initial_public = git.entries(initial_tree)
            for path, entry in initial_public.items():
                canonical(path)
                if (entry["mode"] not in {"100644", "100755"} or sensitive(Path(path), spec.sensitive_paths)
                        or any(path == p or path.startswith(p + "/") or p.startswith(path + "/") for p in inherited)):
                    raise StateConflict("Merged source conflicts with the candidate input boundary")
        else:
            initial_public = public
        if parent is None or initialization is not None or accepted_parent:
            for path, entry in initial_public.items():
                target = source / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(git.blob(entry["oid"]))
                target.chmod(0o755 if entry["mode"] == "100755" else 0o644)
        else:
            parent_record = self.record(parent)
            self.verify_seal(parent, parent.seal)
            if parent_record["baseline"]["commit"] != commit:
                raise StateConflict("Parent candidate baseline requires explicit Git reconciliation")
            for path, entry in self.artifacts.json(parent.seal)["entries"].items():
                if entry["kind"] == "directory":
                    (source / path).mkdir(parents=True, exist_ok=True)
                elif entry["kind"] == "file":
                    target = source / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(self.artifacts.bytes(entry["object"]))
                    target.chmod(entry["mode"])
                else:
                    raise PolicyViolation("Parent candidate contains unsupported entries; preserve it")
        if initialization is not None and initialization.get('kind') in {'failed_generator_repair_input', 'legacy_report_initialization', 'failed_initial_resolution_repair_input'}:
            materialize_directory_metadata(source, initialization['entries'], root_contract, initialization['root_mode'])
        capture = {"comparison": comparison, "private_root": self.store.root}
        initial_entries = collect(source, self.artifacts, sensitive_paths=spec.sensitive_paths, placeholders=[".git"],
                                  expected_root=root_contract, **capture)
        if initialization is not None and initialization.get('kind') in {'failed_generator_repair_input', 'legacy_report_initialization', 'failed_initial_resolution_repair_input'}:
            if _shape(initial_entries) != _shape(initialization['entries']):
                raise StateConflict('Repair input differs from its complete recorded entries')
            self.require_initialization(spec, commit, parent, initialization)
        if initialization is not None and initialization.get("kind") == "legacy_source_initialization":
            captured = self.artifacts.json(initialization["observation"])
            expected = initialization["entries"] if initialization.get("version") == 2 else captured["entries"]
            if (_shape(initial_entries) != _shape(expected)
                    or root_contract[2] != captured["root_identity"][2]):
                raise StateConflict("Historical candidate input differs from the complete captured source; no writer was issued")
            self.require_initialization(spec, commit, parent, initialization)
        anchors = []
        if skill_policy is not None:
            if accepted_entries is None and (parent is None or accepted_parent):
                accepted_entries = initial_entries
            anchors = prepare_anchors(self, spec, source, cid, skill_policy,
                directories=[row["path"] for row in development["targets"] if row["kind"] == "directory"] if development else (),
                parent_candidate=parent if parent and initialization is None and not accepted_parent else None)
            initial_entries = collect(source, self.artifacts, sensitive_paths=spec.sensitive_paths,
                placeholders=[".git"], expected_root=root_contract, **capture)
        baseline = {"version": 1, "commit": commit, "tree": git.tree(commit), "public": public,
                    "inherited": inherited, "contracts": spec.contracts,
                    "accepted_entries": (accepted_entries if accepted_entries is not None else
                                         parent_record["baseline"]["accepted_entries"] if parent and not accepted_parent else initial_entries)}
        baseline_ref = self.artifacts.put(baseline, "candidate_baseline")
        ref = CandidateRef(version=comparison, id=cid, run=spec.run, source=str(source), directory_identity=root_contract[:2],
                           directory_mode=root_contract[2],
                           baseline=baseline_ref)
        seal = SourceSeal(version=ref.version, candidate=cid, source=str(source), directory_identity=ref.directory_identity,
            root_mode=ref.directory_mode,
            origin="baseline", entries=initial_entries, delta=delta(baseline["accepted_entries"], initial_entries),
            author_delta=[], predecessor=parent.seal if parent else None)
        ref.seal = self.artifacts.put(seal.model_dump(), "source_seal")
        git.public_snapshot(base / "public-git", initial_entries, self.artifacts)
        data = {**initial, "status": "PREPARED", "ref": ref.model_dump(), "baseline": baseline,
                "input_seal": ref.seal, "seals": [ref.seal], "derivations": [],
                "placeholders": {".git": {"kind": "directory", "identity": directory_identity(source / ".git")}},
                "runtime_mounts": []}
        if skill_policy is not None:
            data.update(skill_policy_ref=skill_policy, mount_anchors=anchors,
                skill_binding=bind_candidate(self, spec, ref, skill_policy, anchors, initial_entries, edit_authority))
        if initialization is not None and initialization.get('kind') == 'failed_initial_resolution_repair_input':
            from .candidate_initial_repair import publish_creation
            publish_creation(self, ref, data)
        else:
            self._save(ref, data)
        return ref

    def verify_seal(self, ref, seal):
        data = self.record(ref)
        from .skill_candidates import require_binding
        require_binding(self, ref, data)
        if seal is None or seal not in data["seals"]:
            raise StateConflict("Candidate seal is not owned by this lifecycle")
        saved = SourceSeal.model_validate(self.artifacts.json(seal))
        if (saved.candidate != ref.id or saved.source != ref.source
                or saved.directory_identity != ref.directory_identity or saved.root_mode != ref.directory_mode):
            raise StateConflict("Candidate seal identity mismatch")
        current = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"], placeholders=data["placeholders"],
                          expected_root=[*ref.directory_identity, ref.directory_mode],
                          comparison=ref.version, private_root=self.store.root)
        if saved.version != ref.version:
            adoption = data.get("mode_adoption") or {}
            if not (ref.version == 2 and saved.version == 1 and adoption.get("version") == 2
                    and adoption.get("seal") == seal and adoption.get("precheck")
                    and adoption["precheck"] == data.get("precheck")):
                raise StateConflict("Unknown candidate comparison version")
            precheck = self.artifacts.json(adoption["precheck"])
            if (precheck.get("version"), precheck.get("candidate"), precheck.get("seal"), precheck.get("spec")) != (
                    2, ref.id, seal, digest(data["spec"])):
                raise StateConflict("Migrated source lost its bound precheck receipt")
            saved = self._public_seal(saved, data)
        if _shape(current) != _shape(saved.entries):
            raise StateConflict("Candidate bytes, membership or modes drifted from the sealed source")
        for entry in saved.entries.values():
            if entry["kind"] == "file":
                raw = self.artifacts.bytes(entry["object"])
                if len(raw) != entry["size"] or digest(raw) != entry["hash"]:
                    raise StateConflict("Candidate file archive is corrupt")
        return saved

    def _public_seal(self, seal, data):
        """Project an exactly verified v1 author seal, preserving the original artifact."""
        def entries(raw):
            result = {}
            for path, entry in raw.items():
                if entry["kind"] not in {"directory", "file"}:
                    raise PolicyViolation("Unsupported entry in public source migration")
                mode = public_mode(entry["mode"], directory=entry["kind"] == "directory", private=True)
                result[path] = {**entry, "mode": mode}
                if entry["kind"] == "file":
                    result[path]["git_mode"] = "100755" if mode == 0o755 else "100644"
            return result

        current = entries(seal.entries)
        base = entries(data["baseline"]["accepted_entries"])
        start = entries(self.artifacts.json(data["input_seal"])["entries"])
        return seal.model_copy(update={"version": 2, "entries": current, "delta": delta(base, current),
                                       "author_delta": delta(start, current)})

    def adopt_plan_precheck(self, ref, pending):
        """Bind new precheck semantics before any review, using the finished original writer."""
        data = self.record(ref)
        if (ref.version != 1 or data["status"] != "AUTHOR_SEALED" or data.get("initialization")
                or data.get("parent") or data.get("derivations") or data.get("precheck") or data.get("gates")
                or data.get("execution_gate") or data.get("acceptance") or data.get("commit_intent")
                or (data["spec"]["stage"], data["spec"]["purpose"], data["spec"]["operation"]) != ("plan", "initial_plan", "plan")
                or data["spec"]["allowed_paths"] != ["docs/aa2/plan.md"] or pending.get("integrated")
                or any(pending.get(field) for field in ("review", "admission", "review_artifact"))
                or pending.get("candidate") != ref.model_dump() or pending.get("spec") != data["spec"]
                or data.get("author_seal") != ref.seal or (data.get("cleanup") or {}).get("status") != "cleaned"):
            return ref
        original = self.verify_seal(ref, ref.seal)
        if not any(entry["kind"] == "file" and entry["mode"] not in {0o644, 0o755}
                   or entry["kind"] == "directory" and entry["mode"] != 0o755 for entry in original.entries.values()):
            return ref
        author_key = "authoring/" + digest([data["spec"]["operation"], data["spec"]["generation"]])
        writer = data.get("writer") or {}
        author = self.store.get(ref.run, author_key) or {}
        cleanup_key = "candidate-cleanup/" + str(writer.get("attempt"))
        cleanup = self.store.get(ref.run, cleanup_key)
        document = DocumentRef(path="docs/aa2/plan.md", seal=ref.seal,
                               object=original.entries["docs/aa2/plan.md"]["object"])
        if (writer.get("status") != "cleaned" or author.get("attempt") != writer.get("attempt")
                or author.get("status") != "sealed" or author.get("candidate") != ref.model_dump()
                or cleanup != data["cleanup"] or original.cleanup != cleanup
                or original.origin != "author" or original.predecessor != data["input_seal"]
                or cleanup.get("outcome", "success") != "success" or cleanup.get("attempt") != writer.get("attempt")
                or not cleanup.get("supervisor") or os.path.lexists(cleanup["supervisor"])
                or cleanup.get("lease") != writer.get("lease")
                or pending.get("author_metadata") != pending.get("metadata")
                or pending["metadata"].get("document_refs") != [document.model_dump()]
                or author.get("metadata") != {k: v for k, v in pending["metadata"].items()
                                              if k not in {"output_protocol", "document_refs"}}):
            raise StateConflict("Plan mode migration lost its sealed author or cleanup receipt")
        projected = self._public_seal(original, data)
        live = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"],
                       placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                       comparison=2, private_root=self.store.root)
        if _shape(live) != _shape(projected.entries):
            raise StateConflict("Plan source changed during public permission migration")
        body = self._precheck_observation(ref, data, seal=projected)
        receipt = self.artifacts.put(body, "candidate_precheck")
        updated = ref.model_copy(update={"version": 2})
        changed = {**data, "ref": updated.model_dump(), "status": "PRECHECKED", "precheck": receipt,
                   "mode_adoption": {"version": 2, "seal": ref.seal, "precheck": receipt}}
        key = self._key(ref.id)

        def publish(db, updates):
            if (self.store.checkpoint_get_db(db, ref.run, key) != data
                    or self.store.checkpoint_get_db(db, ref.run, "candidate/plan") != pending
                    or self.store.checkpoint_get_db(db, ref.run, author_key) != author
                    or self.store.checkpoint_get_db(db, ref.run, cleanup_key) != cleanup):
                raise StateConflict("Plan precheck migration lost its original candidate")
            self.verify_seal(ref, ref.seal)
            return {}

        self.store.checkpoints(ref.run, {key: changed, "candidate/plan": {**pending, "candidate": updated.model_dump()}},
                               publication=publish)
        return updated

    def begin_write(self, ref, *, attempt, retry_publication=None):
        from .candidate_environment_prerequisite import forbid_readiness_mutation
        forbid_readiness_mutation()
        data = self.record(ref)
        from .candidate_initial_resolution import refuse
        refuse(self, ref, data)
        immutable_contracts = self.artifacts.json(ref.baseline).get("contracts", {})
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data)
        if immutable_contracts.get("delivery_final_reentry"):
            raise StateConflict("Read-only final continuation cannot issue an author lease")
        if immutable_contracts.get("delivery_plan_reentry"):
            from .delivery_design_reentry import begin_plan_writer
            return begin_plan_writer(self, ref, attempt)
        if {"delivery_design_reentry", "delivery_design_input"} & immutable_contracts.keys():
            raise StateConflict("Read-only design initialization cannot issue an author lease")
        if (data['spec'].get('contracts', {}).get('delivery_scope_successor')
                or self.artifacts.json(ref.baseline).get('contracts', {}).get('delivery_scope_successor')):
            from .candidate_delivery_successor import begin_writer
            return begin_writer(self, ref, attempt)
        if data.get('initialization'):
            initialization = self.artifacts.json(data['initialization'])
            if initialization.get('kind') == 'legacy_report_initialization':
                from .legacy_report_author import begin_writer
                return begin_writer(self, ref, attempt)
            if initialization.get('kind') == 'failed_generator_repair_input':
                from .candidate_environment_repair import begin_writer
                return begin_writer(self, ref, attempt)
        if data.get("inspection_owner"):
            raise StateConflict("A same-source inspection cannot issue a new author lease")
        if data["spec"]["purpose"] == "final_task_repair":
            from .final_task_repair import initialization, require_author, require_merge_input
            require_author(self, CandidateSpec.model_validate(data["spec"]), data["baseline"]["commit"],
                           CandidateRef.model_validate(data["parent"]), initialization=initialization(self, data))
            if data["spec"]["contracts"].get("final_plan_transition"):
                owner = self.store.get(ref.run, data["spec"]["contracts"]["final_task_repair"])
                require_merge_input(self, ref, data, owner["input"])
        if data["spec"]["purpose"] == "prototype_admission_review":
            raise PolicyViolation("An admitted prototype review cannot issue an author lease")
        if data["spec"]["purpose"] in {"delivery_recheck", "reuse_verification", "final_task_recheck", "task_plan_recheck", "task_pending_baseline", "architecture_reassessment"}:
            raise StateConflict("Controller delivery inspection cannot issue an author lease")
        if data["status"] != "PREPARED":
            raise StateConflict("Candidate already dispatched; reconcile it without another writer")
        self.verify_seal(ref, ref.seal)
        if data.get("skill_binding"):
            from .skill_development import require_authority
            binding = self.artifacts.json(data["skill_binding"])
            if binding.get("edit_authority"):
                require_authority(self, CandidateSpec.model_validate(data["spec"]), data["skill_policy_ref"], binding["edit_authority"])
        lease = identifier("writer")
        data.update(status="WRITING", writer={"lease": lease, "attempt": attempt, "status": "reserved"})
        access = WorkspaceAccess(mode="candidate_write", purpose=data["spec"]["purpose"], candidate=ref,
                                 lease=lease, input_seal=ref.seal)
        if retry_publication is None:
            self._save(ref, data)
        else:
            self.store.checkpoints(ref.run, {self._key(ref.id): data},
                                   publication=lambda db, values: retry_publication(db, values, access))
        return access

    def quiesce(self, access, cleanup):
        self._save(access.candidate, self._quiescent_record(access, cleanup))

    def _quiescent_record(self, access, cleanup):
        ref = access.candidate
        data = self.record(ref)
        writer = data.get("writer", {})
        if writer.get("lease") != access.lease or data["status"] != "WRITING":
            raise StateConflict("Candidate writer lease mismatch")
        # Produced by the managed transport, never by model metadata. An absent
        # PID, a terminal response or chmod is not a cleanup acknowledgement.
        if (cleanup.get("version") != 1 or cleanup.get("attempt") != writer["attempt"]
                or cleanup.get("status") != "cleaned" or not cleanup.get("supervisor")
                or cleanup.get("lease") != access.lease):
            raise StateConflict("Candidate writer cleanup is unknown; retain the lease and source")
        data.update(status="QUIESCENT", cleanup=cleanup, writer={**writer, "status": "cleaned"})
        return data

    def seal_author(self, ref):
        updated, data = self._author_seal(ref, self.record(ref))
        self._save(updated, data)
        return updated

    def interrupted_document_seal(self, access, cleanup, tree):
        """Prepare the exact observed draft for atomic publication by its stage owner."""
        data = self._quiescent_record(access, cleanup)
        if cleanup.get("outcome") != "interrupted" or access.input_seal != data["input_seal"]:
            raise StateConflict("Interrupted document lost its writer cleanup or input")
        return self._author_seal(access.candidate, data, expected_tree=tree)

    def _author_seal(self, ref, data, *, expected_tree=None):
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data)
        if data["status"] != "QUIESCENT":
            raise StateConflict("Author seal requires confirmed writer cleanup")
        entries = collect(Path(ref.source), self.artifacts, sensitive_paths=data["spec"]["sensitive_paths"],
                          placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                          comparison=ref.version, private_root=self.store.root)
        if expected_tree is not None and digest(_shape(entries)) != expected_tree:
            raise StateConflict("Interrupted document changed during collection")
        start = self.artifacts.json(data["input_seal"])
        seal = SourceSeal(version=ref.version, candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
            root_mode=ref.directory_mode,
            origin="author", predecessor=data["input_seal"], entries=entries, cleanup=data["cleanup"],
            delta=delta(data["baseline"]["accepted_entries"], entries), author_delta=delta(start["entries"], entries))
        new_seal = self.artifacts.put(seal.model_dump(), "source_seal")
        updated = ref.model_copy(update={"seal": new_seal})
        data.update(status="AUTHOR_SEALED", ref=updated.model_dump(), author_seal=new_seal,
                    seals=[*data["seals"], new_seal])
        return updated, data

    def _completed_generated_paths(self, ref, data, seal, spec):
        """Only an owned, pre-reserved and completed generator can extend source scope."""
        if not data.get("derivations") and seal.origin != "controller":
            return set()
        if data.get("pending_derivation"):
            raise StateConflict("Incomplete derivation cannot authorize generated source")
        initialized = bool(data.get("initialization_observation"))
        if initialized:
            self.require_initialization_observation(ref, data)
        expected = data["input_seal"] if initialized else data.get("author_seal")
        if expected not in data["seals"]:
            raise StateConflict("Generated source lost its owned author seal")
        try:
            author = SourceSeal.model_validate(self.artifacts.json(expected))
            if (author.origin != ("baseline" if initialized else "author")
                    or author.candidate != ref.id or author.source != ref.source
                    or not initialized and author.predecessor != data["input_seal"]):
                raise StateConflict("Generated source has no matching original author observation")
            previous = author
            proven = {}
            for item in data.get("derivations", []):
                receipt = DerivationReceipt.model_validate(self.artifacts.json(item))
                current = SourceSeal.model_validate(self.artifacts.json(receipt.output_seal))
                changes = delta(previous.entries, current.entries)
                from .candidate_exports import output_proof
                from .environment_generation import output_proof as environment_output
                output_proofs = {path: output_proof(self, ref, data, receipt.generator, receipt.generator_version, path)
                                 for path in receipt.outputs}
                environment_proofs = {path: environment_output(self, ref, data, receipt.generator, path)
                                      for path in receipt.outputs if path not in spec.generated_paths}
                if (receipt.candidate != ref.id or receipt.input_seal != expected
                        or receipt.output_seal not in data["seals"] or current.predecessor != expected
                        or current.candidate != ref.id or current.source != ref.source
                        or current.directory_identity != ref.directory_identity or current.root_mode != ref.directory_mode
                        or current.origin != "controller" or current.author_delta != author.author_delta
                        or receipt.cleanup.get("status") != "cleaned" or not receipt.cleanup.get("identity")
                        or current.cleanup != receipt.cleanup or receipt.delta != changes
                        or not receipt.outputs or len(set(receipt.outputs)) != len(receipt.outputs)
                        or any(path not in spec.generated_paths and not (output_proofs[path] or environment_proofs.get(path))
                               for path in receipt.outputs)):
                    raise StateConflict("Generated source does not match its exact completed derivation chain")
                owned = False
                if receipt.intent is not None:
                    if receipt.intent not in data.get("derivation_intents", []):
                        raise StateConflict("Generated source refers to an unowned generator intent")
                    intent = self.artifacts.json(receipt.intent)
                    owned = (intent.get("version") == 1 and intent.get("candidate") == ref.id
                        and intent.get("input_seal") == expected and intent.get("outputs") == receipt.outputs
                        and intent.get("generator") == receipt.generator
                        and intent.get("generator_version") == receipt.generator_version)
                    if not owned:
                        raise StateConflict("Generated source differs from its reserved generator")
                    for path, proof in output_proofs.items():
                        if proof and (intent.get("output_reservation") != proof[0]
                                or current.entries.get(path, {}).get("hash") != proof[1]["hash"]):
                            raise StateConflict("Environment export differs from its exact reserved bytes")
                    if any(proof and intent.get("environment_output_reservation") != proof
                           for proof in environment_proofs.values()):
                        raise StateConflict("Generated environment source differs from its reserved output")
                elif any(output_proofs.values()) or any(environment_proofs.values()):
                    raise StateConflict("Environment source lacks its owned generator intent")
                for change in changes:
                    path, before, after = change["path"], change["before"], change["after"]
                    parent = (before is None and after and after["kind"] == "directory"
                              and any(output.startswith(path + "/") for output in receipt.outputs))
                    if path not in receipt.outputs and not parent:
                        raise StateConflict("Generator receipt contains an undeclared source delta")
                    # A later unproven write cannot inherit an earlier receipt's authority.
                    proven[path] = owned
                expected, previous = receipt.output_seal, current
            if expected != ref.seal or previous.model_dump() != seal.model_dump():
                raise StateConflict("Generated source chain does not reach the current seal")
            return {path for path, owned in proven.items() if owned}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StateConflict("Generated source evidence is missing or corrupt") from exc

    def _delivery_recheck_paths(self, ref, data, spec):
        if spec.purpose == "architecture_reassessment":
            from .delivery_design_reentry import require_design_source
            return require_design_source(self, ref, data)
        if spec.purpose not in {"delivery_recheck", "delivery_repair"}:
            return set()
        if spec.purpose == "delivery_recheck":
            if spec.stage != "readme" or data.get("writer"):
                raise StateConflict("Delivery recheck is a controller-only final source")
            self.require_initialization_observation(ref, data)
        else:
            if not data.get("initialization"):
                return set()
            author = SourceSeal.model_validate(self.artifacts.json(data.get("author_seal", {})))
            if (spec.stage != "implement" or author.origin != "author" or author.predecessor != data["input_seal"]
                    or author.candidate != ref.id or author.source != ref.source):
                raise StateConflict("Delivery repair lost its actual author's source observation")
        initial = self.artifacts.json(data["initialization"])
        if not initial.get("ancestry") or initial.get("conflicts") and spec.purpose == "delivery_recheck":
            raise StateConflict("Delivery source requires its accepted-history merge and correct repair purpose")
        self.require_initialization(spec, data["baseline"]["commit"], CandidateRef.model_validate(data["parent"]),
                                    {**initial, "receipt": data["initialization"]})
        seal = SourceSeal.model_validate(self.artifacts.json(data["input_seal"]))
        return {row["path"] for row in seal.delta}

    def _inherited_generated_paths(self, ref, data, seal, spec):
        """An ordinary repair can retain exact generated bytes from its sealed parent."""
        if spec.purpose != "task_repair" or not data.get("parent") or data.get("initialization"):
            return set()
        parent = CandidateRef.model_validate(data["parent"])
        parent_data = self.record(parent)
        parent_spec = CandidateSpec.model_validate(parent_data["spec"])
        if (parent.run != ref.run or parent_spec.stage != "implement"
                or parent_spec.purpose not in {"implementation", "task_repair"}
                or (parent_spec.task, parent_spec.origin) != (spec.task, spec.origin)
                or parent_spec.generation >= spec.generation
                or parent_data["baseline"]["commit"] != data["baseline"]["commit"]):
            return set()
        if not parent_data.get("derivations") and not parent_data.get("parent"):
            return set()
        base = SourceSeal.model_validate(self.artifacts.json(data["input_seal"]))
        if base.predecessor != parent.seal:
            raise StateConflict("Repair input lost its sealed generated-source predecessor")
        parent_seal = self.verify_seal(parent, parent.seal)
        paths = self._completed_generated_paths(parent, parent_data, parent_seal, parent_spec)
        paths |= self._inherited_generated_paths(parent, parent_data, parent_seal, parent_spec)
        return {path for path in paths if base.entries.get(path) == parent_seal.entries.get(path) == seal.entries.get(path)}

    def precheck(self, ref, *, publication=None):
        data = self.record(ref)
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data)
        body = self.precheck_observation(ref)
        if self.record(ref) != data:
            raise StateConflict('Candidate controls changed during precheck')
        receipt = self.artifacts.put(body, 'candidate_precheck')
        data.update(status='PRECHECKED', precheck=receipt)
        if publication is None:
            self._save(ref, data)
        else:
            publication(ref, data, receipt)
        return receipt

    def precheck_observation(self, ref):
        """Read the actual source contract without publishing a receipt or gate."""
        data = self.record(ref)
        if data["status"] not in {"AUTHOR_SEALED", "INITIALIZED", "PRECHECKED"}:
            raise StateConflict("Precheck requires an author seal")
        return self._precheck_observation(ref, data)

    def _precheck_observation(self, ref, data, *, seal=None):
        """Read scope/mode/protection from a caller-validated exact phase image."""
        from .stage_responsibilities import validate_stage_writes
        from .workspace import path_allowed, protected_change_path
        if data.get("initialization_observation"):
            self.require_initialization_observation(ref, data)
        seal = self.verify_seal(ref, ref.seal) if seal is None else seal
        spec = CandidateSpec.model_validate(data["spec"])
        from .nested_pytest_recovery import require_author_scope
        require_author_scope(self, ref, data, seal, spec)
        from .skill_candidates import require_binding, verify_anchors
        skill_binding = require_binding(self, ref, data)
        anchors = verify_anchors(self, ref, data)
        inherited = data["baseline"]["inherited"]
        for path, entry in seal.entries.items():
            if any(path == other or path.startswith(other + "/") or other.startswith(path + "/")
                   and entry["kind"] != "directory" for other in inherited):
                raise CandidatePathScopeViolation("Author path conflicts with an inherited nonpublic baseline entry")
            if entry["kind"] not in {"directory", "file"}:
                raise PolicyViolation("Candidate contains a link, hardlink or special file; preserve it")
            if entry["mode"] not in ({0o755} if entry["kind"] == "directory" else {0o644, 0o755}):
                raise PolicyViolation("Candidate mode cannot be faithfully delivered by Git")
            if entry["kind"] == "directory" and not any(p.startswith(path + "/") for p in seal.entries):
                if not (anchors.get(path, {}).get("created") or anchors.get(path, {}).get("inherited")):
                    raise PolicyViolation("Git cannot deliver an independent empty directory")
        skill_changes = []
        if skill_binding:
            for change in seal.delta:
                path = change["path"]
                if (path in anchors and (anchors[path]["created"] or anchors[path].get("inherited"))
                        and change["after"] == {"kind": "directory", "mode": 0o755}):
                    continue
                if any(path == root or path.startswith(root + "/") for root in skill_binding["discovery_roots"]):
                    from .skill_development import require_authority
                    authority = skill_binding.get("edit_authority")
                    if not authority:
                        raise CandidatePathScopeViolation("Skill source change requires an exact development authority; ordinary scope is insufficient")
                    grant = require_authority(self, spec, data["skill_policy_ref"], authority)
                    if not any(path == row["path"] or row["kind"] == "directory" and path.startswith(row["path"] + "/")
                               for row in grant["targets"]):
                        raise CandidatePathScopeViolation("Skill source delta exceeds its exact development authority")
                    skill_changes.append(path)
        generated = self._completed_generated_paths(ref, data, seal, spec)
        inherited_generated = self._inherited_generated_paths(ref, data, seal, spec)
        accepted_merge = self._delivery_recheck_paths(ref, data, spec)
        from .final_task_repair import inherited_paths
        final_inheritance = inherited_paths(self, ref, data, spec)
        admitted = generated | inherited_generated | accepted_merge | final_inheritance
        def author_scope(change):
            path = change["path"]
            entries = [item for item in (change["before"], change["after"]) if item]
            if all(item["kind"] == "directory" for item in entries):
                return  # Descendant membership and directory modes checked above.
            if not path_allowed(path, spec.allowed_paths):
                raise CandidatePathScopeViolation("Candidate changed a path outside its accepted scope: " + path)
            if spec.stage == "clarify":
                if path != f"docs/requirements/{spec.run}.md":
                    raise PolicyViolation("Clarification can only edit its requirement document")
            elif spec.stage == "provider_research":
                if path != "docs/aa2/provider_research.md":
                    raise PolicyViolation("Research can only edit its report")
            elif spec.stage == "plan":
                if path != "docs/aa2/plan.md":
                    raise PolicyViolation("Plan author can only edit its plan document")
            else:
                try:
                    validate_stage_writes(spec.stage, [change], spec.allowed_paths)
                except PolicyViolation as exc:
                    raise CandidatePathScopeViolation(str(exc)) from exc
        for change in seal.author_delta:
            author_scope(change)
        writes = []
        for change in seal.delta:
            entries = [item for item in (change["before"], change["after"]) if item]
            if all(item["kind"] == "directory" for item in entries):
                continue
            if change["path"] not in admitted:
                author_scope(change)
            writes.append(change)
        protected_paths = [c["path"] for c in writes if protected_change_path(c["path"])
                           or Path(c["path"]).name in {".gitignore", ".gitattributes"}]
        protected_paths = sorted(set(protected_paths) | set(skill_changes))
        return {"version": seal.version, "candidate": ref.id, "seal": ref.seal,
            "spec": digest(spec.model_dump()), "protected_paths": protected_paths,
            "delta": seal.delta, **({"inherited_generated": sorted(inherited_generated)} if inherited_generated else {}),
            **({"accepted_merge": data["initialization"]}
                if spec.purpose in {"delivery_recheck", "delivery_repair"} and data.get("initialization") else {}),
            **({"generated_scope": {"derivations": data["derivations"],
                "intents": [self.artifacts.json(item)["intent"] for item in data["derivations"]
                            if self.artifacts.json(item).get("intent") is not None]}} if generated else {})}

    def _require_generated_scope(self, ref, data, seal):
        precheck = self.artifacts.json(data["precheck"])
        if precheck.get("spec") != digest(data["spec"]):
            raise StateConflict("Candidate scope or contracts changed after precheck")
        if precheck.get("inherited_generated"):
            inherited = self._inherited_generated_paths(ref, data, seal, CandidateSpec.model_validate(data["spec"]))
            if precheck["inherited_generated"] != sorted(inherited):
                raise StateConflict("Repair lost its exact inherited generated source")
        if precheck.get("accepted_merge") is not None:
            if precheck["accepted_merge"] != data.get("initialization"):
                raise StateConflict("Accepted delivery merge changed after precheck")
            self._delivery_recheck_paths(ref, data, CandidateSpec.model_validate(data["spec"]))
        proof = precheck.get("generated_scope")
        if proof is None:
            return  # Old prechecks never granted an out-of-author-scope exception.
        if (precheck.get("spec") != digest(data["spec"])
                or proof.get("derivations") != data.get("derivations")
                or any(item not in data.get("derivation_intents", []) for item in proof.get("intents", []))):
            raise StateConflict("Generated source scope evidence changed after precheck")
        # A new pending generator cannot grant scope here. Validate only the
        # completed prefix underlying this exact input seal; its future outputs
        # still require finish_derivation and another precheck.
        completed = {key: value for key, value in data.items() if key != "pending_derivation"}
        self._completed_generated_paths(ref, completed, seal, CandidateSpec.model_validate(data["spec"]))

    def document(self, ref, path):
        canonical(path)
        seal = self.verify_seal(ref, ref.seal)
        entry = seal.entries.get(path)
        if not entry or entry["kind"] != "file":
            raise StateConflict("Required candidate document is missing")
        return DocumentRef(path=path, object=entry["object"], seal=ref.seal)

    def retain_gate(self, ref, name, evidence, *, passed, publication=None):
        """Retain a controller-validated stage observation, not a model assertion.

        Stage producers still own their semantic/authority checks. Every original
        evidence object is checked and pinned by this source-bound receipt.
        """
        from .candidate_environment_prerequisite import forbid_readiness_mutation
        forbid_readiness_mutation()
        data = self.record(ref)
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data, publication=publication, gate=name)
        if name in {"formal_checks", "final_review"}:
            from .delivery_design_reentry import require_final_acceptance_owner
            require_final_acceptance_owner(self, ref, publication=publication, gate=name)
        self.verify_seal(ref, ref.seal)
        if data["status"] in {"ACCEPTED", "COMMITTED", "INTEGRATED"}:
            raise StateConflict("An accepted candidate cannot acquire a replacement gate")
        allowed = {"coverage_review", "research_review", "prototype_review", "human_approval", "browser_checks",
                   "design_review", "plan_review", "formal_checks", "implementation_review", "final_checks", "final_review"}
        if name not in allowed or not evidence or type(passed) is not bool:
            raise PolicyViolation("Unknown or incomplete candidate gate observation")
        for item in evidence:
            self.artifacts.bytes(item)
        receipt = self.artifacts.put({"version": 1, "candidate": ref.id, "seal": ref.seal, "kind": name,
            "passed": passed, "evidence": evidence, "spec_hash": digest(data["spec"])}, "candidate_gate")
        data.setdefault("gate_history", []).append(receipt)
        if passed:
            data["gates"] = {**data.get("gates", {}), name: receipt}
        else:
            data.setdefault("gates", {}).pop(name, None)
        if publication is None:
            self._save(ref, data)
        else:
            publication(ref, data, receipt)
        return receipt

    def accept(self, ref, metadata, *, publication=None):
        data = self.record(ref)
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data, publication=publication)
        from .candidate_initial_resolution import refuse
        refuse(self, ref, data)
        from .candidate_environment_prerequisite import require_no_failure
        require_no_failure(self, ref, data, publication=publication)
        seal = self.verify_seal(ref, ref.seal)
        from .delivery_design_reentry import require_final_acceptance_owner
        require_final_acceptance_owner(self, ref, publication=publication)
        if data.get('initialization') and self.artifacts.json(data['initialization']).get('kind') == 'legacy_report_initialization':
            from .legacy_report_author import require_candidate_acceptance
            require_candidate_acceptance(self, ref, data)
        if (metadata.get("output_protocol") != PROTOCOL
                or {"document", "files", "changes", "content", "old_text"} & metadata.keys()):
            raise PolicyViolation("Candidate acceptance requires metadata and source references, not file bodies")
        for document in metadata.get("document_refs", []):
            parsed = DocumentRef.model_validate(document)
            entry = seal.entries.get(parsed.path)
            if not entry or parsed.seal != ref.seal or parsed.object != entry.get("object"):
                raise StateConflict("Accepted document reference does not match the final source seal")
        if data.get("pending_derivation") or data.get("pending_runtime") or data.get('failed_installation'):
            raise StateConflict("Unfinished controller operations block candidate acceptance")
        if data.get('generator_recheck'):
            from .candidate_generator_acceptance import require_acceptance
            require_acceptance(self, ref, data)
        required = {
            "clarify": {"coverage_review"}, "provider_research": {"research_review"},
            "prototype": {"prototype_review", "human_approval", "browser_checks"},
            "design": {"design_review"}, "plan": {"plan_review"},
            "implement": {"formal_checks", "implementation_review"},
            "readme": {"formal_checks", "final_review"},
        }.get(data["spec"]["stage"])
        if required is None:
            raise PolicyViolation("Unknown candidate acceptance stage")
        if data["spec"]["stage"] == "implement" and data["spec"]["purpose"] == "delivery_repair":
            required = {"formal_checks", "final_review"}
        if data["spec"]["purpose"] in {"task_plan_recheck", "task_pending_baseline"}:
            if data["spec"]["stage"] != "implement" or data.get("writer"):
                raise StateConflict("Plan task inspection cannot accept an author operation")
            self.require_initialization_observation(ref, data)
            owner = self.store.get(ref.run, data["spec"]["operation"], {})
            if (owner.get("spec") != data["spec"] or owner.get("parent") != data.get("parent")
                    or owner.get("merge", {}).get("receipt") != data.get("initialization")
                    or owner.get("candidate") != ref.model_copy(update={"seal": data["input_seal"]}).model_dump()):
                raise StateConflict("Plan task inspection lost its exact controller reservation")
        if data["spec"]["purpose"] in {"final_task_repair", "final_task_recheck"}:
            if data["spec"]["stage"] != "implement":
                raise StateConflict("Joint final task acceptance requires its implementation owner")
            from .final_task_repair import require_acceptance
            require_acceptance(self, ref, data)
            required = {"formal_checks", "implementation_review", "final_checks", "final_review"}
        if not data.get("precheck"):
            raise StateConflict("Candidate acceptance requires a complete precheck")
        precheck = self.artifacts.json(data["precheck"])
        if precheck["seal"] != ref.seal:
            raise StateConflict("Acceptance precheck is stale")
        self._require_generated_scope(ref, data, seal)
        gates = data.get("gates", {})
        for name in required:
            receipt = self.artifacts.json(gates[name]) if name in gates else {}
            if (receipt.get("candidate") != ref.id or receipt.get("seal") != ref.seal
                    or receipt.get("passed") is not True or receipt.get("spec_hash") != digest(data["spec"])):
                raise StateConflict("Candidate lacks a current gate: " + name)
            for evidence in receipt["evidence"]:
                self.artifacts.bytes(evidence)
        if required & {"formal_checks", "browser_checks"}:
            gate = data.get("execution_gate")
            if not gate or self.artifacts.json(gate).get("seal") != ref.seal:
                raise StateConflict("Acceptance lost its protection execution gate")
        if precheck["protected_paths"]:
            protection = gates.get("protection")
            if not protection or self.artifacts.json(protection).get("seal") != ref.seal:
                raise StateConflict("Acceptance lacks current independent protection evidence")
        metadata_ref = self.artifacts.put(metadata, "accepted_candidate_metadata")
        receipt = AcceptanceReceipt(candidate=ref.id, seal=ref.seal, spec_hash=digest(data["spec"]),
                                    metadata=metadata_ref, gates=gates, contracts=data["spec"]["contracts"])
        accepted = self.artifacts.put(receipt.model_dump(), "candidate_acceptance")
        if data.get("acceptance"):
            if data["acceptance"] != accepted:
                raise StateConflict("Candidate already has a different acceptance receipt")
            return accepted
        data.update(status="ACCEPTED", acceptance=accepted)
        if publication is None:
            self._save(ref, data)
        else:
            publication(ref, data, accepted)
        return accepted

    def authorize_execution(self, ref, *, publication=None):
        """A protection receipt authorizes execution only, never acceptance."""
        if ({"delivery_plan_reentry", "delivery_final_reentry"} & self.artifacts.json(ref.baseline).get("contracts", {}).keys()
                and publication is None):
            raise StateConflict("Design-impact plan execution requires its original precheck publication guard")
        data = self.record(ref)
        from .candidate_initial_repair import refuse_unadmitted
        refuse_unadmitted(self, ref, data)
        from .candidate_environment_prerequisite import require_no_failure
        require_no_failure(self, ref, data)
        if data["status"] not in {"PRECHECKED", "EXECUTION_AUTHORIZED"}:
            raise StateConflict("Execution requires candidate precheck")
        seal = self.verify_seal(ref, ref.seal)
        self._require_generated_scope(ref, data, seal)
        precheck = self.artifacts.json(data["precheck"])
        if precheck["seal"] != ref.seal:
            raise StateConflict("Protection precheck belongs to another source generation")
        if precheck["protected_paths"]:
            receipt = data.get("gates", {}).get("protection")
            if not receipt or self.artifacts.json(receipt).get("seal") != ref.seal:
                raise StateConflict("Protected candidate requires an independent protection review before execution")
        else:
            receipt = self.artifacts.put({"version": 1, "candidate": ref.id, "seal": ref.seal,
                "kind": "no_protected_delta", "precheck": data["precheck"]}, "execution_gate")
        data.update(status="EXECUTION_AUTHORIZED", execution_gate=receipt)
        if publication is None:
            self._save(ref, data)
        else:
            publication(ref, data, receipt)
        return receipt

    def prepare_runtime(self, ref, mounts):
        """Register exact empty mountpoints before use, without masking source."""
        data = self.record(ref)
        self.verify_seal(ref, ref.seal)
        if data["status"] not in {"EXECUTION_AUTHORIZED", "PRECHECKED"}:
            raise StateConflict("Runtime preparation requires a prechecked candidate")
        if data.get("pending_runtime"):
            raise StateConflict("Interrupted runtime registration requires exact reconciliation")
        source, runtime = Path(ref.source), Path(ref.source).parent / "runtime"
        entries = self.artifacts.json(ref.seal)["entries"]
        known = {row["path"]: row for row in data["runtime_mounts"]}
        prepared = []
        for row in mounts:
            path = canonical(row["path"])
            if path in known:
                if any(known[path].get(key) != value for key, value in row.items()):
                    raise StateConflict("Runtime mount changed its registered contract")
                continue
            if (path == ".git" or path in data["placeholders"] or sensitive(Path(path), data["spec"]["sensitive_paths"])
                    or any(name == path or name.startswith(path + "/") for name in entries)
                    or not (source / path).parent.is_dir() or (source / path).exists()
                    or row.get("kind", "directory") != "directory" or row.get("role") not in {"dependency", "output", "cache"}):
                raise PolicyViolation("Runtime mount masks source or has an unsupported contract")
            backing = runtime / path
            if backing.exists() or backing.is_symlink():
                raise StateConflict("Unregistered runtime backing already exists; preserve it")
            prepared.append({**row, "path": path, "backing": str(backing), "kind": "directory"})
        if not prepared:
            return data["runtime_mounts"]
        data["pending_runtime"] = prepared
        self._save(ref, data)
        for row in prepared:
            target, backing = source / row["path"], Path(row["backing"])
            backing.mkdir(parents=True)
            target.mkdir()
            data["placeholders"][row["path"]] = {"kind": "directory", "identity": directory_identity(target)}
        data["runtime_mounts"] += prepared
        data.pop("pending_runtime")
        self._save(ref, data)
        self.verify_seal(ref, ref.seal)
        return data["runtime_mounts"]

    def execution_state(self, ref):
        """Inspection may revisit accepted bytes; it cannot reopen source mutation."""
        data = self.record(ref)
        from .candidate_initial_resolution import refuse
        refuse(self, ref, data)
        from .candidate_environment_prerequisite import require_no_failure
        require_no_failure(self, ref, data, execution=True)
        if data.get('generator_recheck'):
            from .candidate_generator_recheck import require_execution
            require_execution(self, ref, data)
        if data.get('failed_installation'):
            raise StateConflict('Failed candidate installation needs an independently authorized continuation')
        if data["status"] in {"ACCEPTED", "COMMITTED", "INTEGRATED"}:
            receipt = AcceptanceReceipt.model_validate(self.artifacts.json(data.get("acceptance", {})))
            if (receipt.candidate != ref.id or receipt.seal != ref.seal
                    or receipt.spec_hash != digest(data["spec"]) or receipt.gates != data.get("gates")):
                raise StateConflict("Accepted candidate execution lost its exact immutable acceptance")
        elif data["status"] not in {"EXECUTION_AUTHORIZED", "VALIDATION_READY", "VERIFIED"}:
            raise StateConflict("Candidate is not authorized for formal execution")
        return data

    def execution_binding(self, ref, commands, *, mounts=None, environment=None, frontend_recovery=None):
        data = self.execution_state(ref)
        seal = self.verify_seal(ref, ref.seal)
        self._require_generated_scope(ref, data, seal)
        gate = data.get("execution_gate")
        if not gate or self.artifacts.json(gate).get("seal") != ref.seal:
            raise StateConflict("Execution gate is stale")
        destinations = []
        runtime = Path(ref.source).parent / "runtime"
        registered = data["runtime_mounts"]
        if frontend_recovery is not None:
            if (mounts is not None or frontend_recovery.get("status") != "started"
                    or self.store.frontend_recovery_attempt(ref.run, ref.id).reservation != frontend_recovery
                    or registered.count(frontend_recovery["old_mount"]) != 1):
                raise StateConflict("Staged frontend mount lost its exact candidate registration")
            registered = [frontend_recovery["mount"] if row == frontend_recovery["old_mount"] else row for row in registered]
        mounts = registered if mounts is None else mounts
        for mount in mounts:
            target = canonical(mount["path"])
            backing = Path(mount["backing"])
            if (backing.absolute() != backing.resolve() or not backing.is_relative_to(runtime)
                    or target == ".git" or sensitive(Path(target), data["spec"]["sensitive_paths"])
                    or any(path == target or path.startswith(target + "/") for path in seal.entries)
                    or any(target == old or target.startswith(old + "/") or old.startswith(target + "/")
                           for old in destinations)):
                raise PolicyViolation("Execution mount masks source or lacks an owned runtime backing")
            if mount not in registered:
                raise PolicyViolation("Execution mount has no durable candidate registration")
            destinations.append(target)
        result = ExecutionBinding(candidate=ref, seal=ref.seal, gate=gate,
            commands=[command.model_dump() if hasattr(command, "model_dump") else command for command in commands],
            mounts=list(mounts), environment=environment or {}, derivations=data["derivations"],
            input_identities=self.execution_inputs(ref, mounts))
        from .candidate_environment_prerequisite import require_readiness_binding
        require_readiness_binding(self, result)
        return result

    def execution_inputs(self, ref, mounts):
        inputs = self.runtime_inputs(mounts)
        data = self.record(ref)
        if data.get("skill_policy_ref"):
            from .skill_candidates import require_binding
            require_binding(self, ref, data)
            inputs.update(task_skill_policy=data["skill_policy_ref"]["hash"],
                          candidate_skill_binding=data["skill_binding"]["hash"])
        return inputs

    @staticmethod
    def runtime_inputs(mounts):
        from .evidence import RUNTIME_CACHES
        from .workspace import input_entry
        return {row["path"]: digest(input_entry(Path(row["backing"]), Path(row["backing"]), excluded=RUNTIME_CACHES))
                for row in mounts if row["role"] == "dependency"}

    def begin_derivation(self, ref, *, generator, version, outputs, execution=False):
        from .candidate_environment_prerequisite import forbid_readiness_mutation
        forbid_readiness_mutation()
        data = self.record(ref)
        if data.get("acceptance"):
            raise StateConflict("Accepted source is immutable; source generation requires a new candidate")
        self.verify_seal(ref, ref.seal)
        if data.get("pending_derivation"):
            raise StateConflict("An unfinished derivation must be reconciled before another generator")
        if execution:
            self.execution_binding(ref, [])
        elif data["status"] not in {"PRECHECKED", "EXECUTION_AUTHORIZED"}:
            raise StateConflict("Static derivation requires prechecked source")
        if not outputs or len(set(outputs)) != len(outputs):
            raise PolicyViolation("A derivation requires exact, unique output paths")
        from .candidate_exports import output_proof
        from .environment_generation import output_proof as environment_output
        reservations = []
        environment_reservation = None
        for output in outputs:
            canonical(output)
            proof = output_proof(self, ref, data, generator, version, output)
            if proof and proof[0] not in reservations:
                reservations.append(proof[0])
            if output not in data["spec"]["generated_paths"] and proof is None:
                environment_reservation = environment_output(self, ref, data, generator, output)
                if environment_reservation is None:
                    raise ControllerContractError("generator_output_registration")
        intent = {"version": 1, "candidate": ref.id, "generator": generator, "generator_version": version,
                  "input_seal": ref.seal, "outputs": sorted(outputs), "execution": execution}
        if reservations:
            if len(reservations) != 1:
                raise StateConflict("Static outputs belong to different controller reservations")
            intent["output_reservation"] = reservations[0]
        if environment_reservation is not None:
            intent["environment_output_reservation"] = environment_reservation
        data["pending_derivation"] = intent
        intent_ref = self.artifacts.put(intent, "candidate_derivation_intent")
        data["derivation_intents"] = [*data.get("derivation_intents", []), intent_ref]
        self._save(ref, data)
        return intent

    def derive_text(self, ref, *, generator, version, path, text):
        """Journal an exact nonexecuting controller edit in the same source directory."""
        from .safe_files import write_regular
        canonical(path)
        raw = text.encode("utf-8")
        key = "candidate-static/" + digest([ref.id, ref.seal, generator, version, path])
        expected = self.artifacts.put(raw, "controller_source_output")
        from .candidate_exports import output_proof
        proof = output_proof(self, ref, self.store.get(ref.run, self._key(ref.id), {}), generator, version, path)
        if proof and proof[1]["hash"] != expected["hash"]:
            raise StateConflict("Static export text differs from the completed environment output")
        saved = self.store.get(ref.run, key)
        if saved and (saved.get("version") != 1 or saved.get("input") != ref.model_dump()
                      or saved.get("output") != expected):
            raise StateConflict("Static generator request changed after reservation")
        current = self.store.get(ref.run, self._key(ref.id), {})
        if current.get("ref", {}).get("seal") != ref.seal:
            updated = self.derived_ref(ref)
            matches = [item for item in current.get("derivations", [])
                if self.artifacts.json(item).get("input_seal") == ref.seal
                and self.artifacts.json(item).get("output_seal") == updated.seal
                and self.artifacts.json(item).get("generator") == generator
                and self.artifacts.json(item).get("generator_version") == version
                and self.artifacts.json(item).get("outputs") == [path]]
            seal = self.verify_seal(updated, updated.seal)
            if not saved or len(matches) != 1 or seal.entries[path]["hash"] != expected["hash"]:
                raise StateConflict("Static generator successor lacks its exact output receipt")
            if current["status"] == "AUTHOR_SEALED":
                self.precheck(updated)
            self.store.checkpoint(ref.run, key, {**saved, "status": "completed", "candidate": updated.model_dump(), "receipt": matches[0]})
            return updated, matches[0]
        data = self.record(ref)
        if saved is None:
            self.verify_seal(ref, ref.seal)
            saved = {"version": 1, "status": "reserved", "input": ref.model_dump(), "output": expected,
                     "generator": generator, "generator_version": version, "path": path}
            self.store.checkpoint(ref.run, key, saved)
        old = SourceSeal.model_validate(self.artifacts.json(ref.seal))
        before = old.entries.get(path)
        if before and before["kind"] != "file":
            raise StateConflict("Static text derivation requires an absent or sealed regular document")
        mode = before["mode"] if before else 0o644
        intent = data.get("pending_derivation")
        wanted = {"version": 1, "candidate": ref.id, "generator": generator, "generator_version": version,
                  "input_seal": ref.seal, "outputs": [path], "execution": False}
        if proof:
            wanted["output_reservation"] = proof[0]
        if intent is None:
            intent = self.begin_derivation(ref, generator=generator, version=version, outputs=[path])
        if intent != wanted:
            raise StateConflict("Static derivation conflicts with another pending generator")
        actual = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"],
                         placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                          comparison=ref.version, private_root=self.store.root)
        changes = delta(old.entries, actual)
        def created_parent(row):
            return (row["before"] is None and row["after"] == {"kind": "directory", "mode": 0o755}
                    and path.startswith(row["path"] + "/"))
        if any(row["path"] != path and not created_parent(row) for row in changes):
            raise StateConflict("Static generator inputs contain an unrelated third postimage")
        entry = actual.get(path, {})
        allowed_hashes = {expected["hash"], *([before["hash"]] if before else [])}
        if ((entry or before) and (entry.get("kind") != "file" or entry.get("mode") != mode
                or entry.get("hash") not in allowed_hashes)):
            raise StateConflict("Static output has a third postimage; preserve the document")
        if entry.get("hash") != expected["hash"]:
            target = Path(ref.source) / path
            # Only missing ancestors of this exact declared output may be added.
            # Walk through descriptors: neither a leaf nor a parent link is followed.
            current = Path(ref.source)
            for part in PurePosixPath(path).parts[:-1]:
                with directory_fd(current) as parent:
                    try:
                        os.mkdir(part, mode=0o755, dir_fd=parent)
                    except FileExistsError:
                        pass
                    else:
                        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                        try:
                            os.fchmod(child, 0o755)
                            os.fsync(child)
                        finally:
                            os.close(child)
                        os.fsync(parent)
                current /= part
            with directory_fd(target.parent) as parent:
                write_regular(parent, target.name, raw, mode=mode)
        updated, receipt = self.finish_derivation(ref, intent,
            cleanup={"status": "cleaned", "identity": "controller-static/" + digest([key, expected])})
        self.store.checkpoint(ref.run, key, {**saved, "status": "completed", "candidate": updated.model_dump(), "receipt": receipt})
        return updated, receipt

    def finish_derivation(self, ref, intent, *, cleanup, runtime_artifacts=()):
        data = self.record(ref)
        if intent.get('inspection_episode') and data.get('generator_recheck') != intent['inspection_episode']:
            raise StateConflict('Generator inspection lost its reserved episode marker')
        if data.get("pending_derivation") != intent or intent["input_seal"] != ref.seal:
            raise StateConflict("Generator completion does not match its durable intent")
        if cleanup.get("status") != "cleaned" or not cleanup.get("identity"):
            raise StateConflict("Generator cleanup is unknown; preserve the derivation")
        entries = collect(Path(ref.source), self.artifacts, sensitive_paths=data["spec"]["sensitive_paths"],
                          placeholders=data["placeholders"], expected_root=[*ref.directory_identity, ref.directory_mode],
                          comparison=ref.version, private_root=self.store.root)
        old = SourceSeal.model_validate(self.artifacts.json(ref.seal))
        changed = delta(old.entries, entries)
        for change in changed:
            path, before, after = change["path"], change["before"], change["after"]
            # Creating parents for exact declared targets is structural, not an
            # open-ended permission to edit descendants or existing directories.
            parent = (before is None and after and after["kind"] == "directory"
                      and any(output.startswith(path + "/") for output in intent["outputs"]))
            if path not in intent["outputs"] and not parent:
                raise StateConflict("Generator changed undeclared source; preserve the third postimage")
        seal = SourceSeal(version=ref.version, candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
            root_mode=ref.directory_mode,
            origin="controller", predecessor=ref.seal, entries=entries,
            delta=delta(data["baseline"]["accepted_entries"], entries), author_delta=old.author_delta,
            cleanup=cleanup)
        output_seal = self.artifacts.put(seal.model_dump(), "source_seal")
        receipt = DerivationReceipt(candidate=ref.id, generator=intent["generator"],
            generator_version=intent["generator_version"], input_seal=ref.seal, output_seal=output_seal,
            outputs=intent["outputs"], delta=changed, runtime_artifacts=list(runtime_artifacts), cleanup=cleanup,
            intent=next((item for item in data.get("derivation_intents", [])
                         if self.artifacts.json(item) == intent), None))
        receipt_ref = self.artifacts.put(receipt.model_dump(), "candidate_derivation")
        updated = ref.model_copy(update={"seal": output_seal})
        data.update(ref=updated.model_dump(), seals=[*data["seals"], output_seal],
                    derivations=[*data["derivations"], receipt_ref], status="AUTHOR_SEALED")
        data.pop("pending_derivation")
        data.pop("execution_gate", None)
        data.pop("gates", None)
        if data.get("protection_request") is not None:
            data.setdefault("protection_history", []).append({
                "request": data.pop("protection_request"), "observation": data.pop("protection_observation", None)})
        if intent.get('inspection_episode'):
            from .candidate_generator_recheck import commit_completion
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                command = self.store.checkpoint_get_db(db, ref.run, data['generator_recheck'] + '/command')
                commit_completion(self, db, ref, command['candidate_ready'], data, receipt=receipt_ref)
                self.store._put(db, ref.run, self._key(ref.id), data)
            # This isolated command episode cannot grant formal execution or
            # acceptance. Its consumer must subsequently run normal precheck.
            return updated, receipt_ref
        self._save(updated, data)
        self.precheck(updated)  # Same scope/type/mode checks; new protection review if needed.
        return updated, receipt_ref
