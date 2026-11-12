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

from pydantic import Field, model_validator

from .artifacts import ArtifactStore
from .errors import PolicyViolation
from .faults import StateConflict
from .models import Record
from .readview import sensitive
from .safe_files import directory_fd, regular_file
from .util import digest, identifier

PROTOCOL = "workspace-files-v1"
_source_scope = ContextVar("candidate_source_identity", default=None)


@contextmanager
def source_identity_scope(ref, sensitive_paths=()):
    """Explicit identity adapter for existing checkers; never discover public Git."""
    token = _source_scope.set((ref, tuple(sensitive_paths)))
    try:
        yield
    finally:
        _source_scope.reset(token)


def scoped_source_manifest(root):
    value = _source_scope.get()
    if value is None or Path(value[0].source) != root:
        return None
    ref, sensitive_paths = value
    if directory_identity(root) != ref.directory_identity:
        raise StateConflict("Execution candidate directory was replaced")
    return _shape(collect(root, sensitive_paths=sensitive_paths, placeholders=[".git"]))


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
    allowed_paths: list[str] = Field(min_length=1)
    task: str = ""
    origin: str = ""
    revision: str = ""
    permits: list[str] = []
    generated_paths: list[str] = []
    sensitive_paths: list[str] = []
    contracts: dict[str, str] = {}


class CandidateRef(Record):
    version: Literal[1] = 1
    id: str
    run: str
    source: str
    directory_identity: list[int]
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
    version: Literal[1] = 1
    candidate: str
    source: str
    directory_identity: list[int]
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


class ExecutionBinding(Record):
    version: Literal[1] = 1
    candidate: CandidateRef
    seal: dict
    gate: dict
    commands: list[dict]
    mounts: list[dict] = []
    environment: dict = {}
    derivations: list[dict] = []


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


def collect(source: Path, artifacts: ArtifactStore | None = None, *, sensitive_paths=(), placeholders=()):
    """Enumerate every entry without following links or consulting Git/ignore rules.

    Unsafe types are observations, never read targets. Sensitive path conflicts
    stop before opening bytes. Two complete descriptor-relative traversals bind
    the member set and stat identities; each file's hash and archive use one fd.
    This does NOT establish writer quiescence; the caller must prove cleanup.
    """
    placeholders = frozenset(canonical(p) for p in placeholders)
    entries, observations = {}, {}

    def scan(parent, prefix, *, archive):
        names = sorted(os.listdir(parent))
        result = {}
        for name in names:
            path = canonical((prefix / name).as_posix())
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            result[path] = _stat_identity(info)
            mode = stat.S_IMODE(info.st_mode)
            if path in placeholders:
                if not stat.S_ISDIR(info.st_mode):
                    raise StateConflict("Candidate mount placeholder changed type")
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if os.listdir(child) or _stat_identity(os.fstat(child)) != _stat_identity(info):
                        raise StateConflict("Candidate mount placeholder contains unclassified writes")
                finally:
                    os.close(child)
                continue
            if sensitive(Path(path), sensitive_paths):
                raise PolicyViolation("Candidate contains a protected material path; bytes were not archived")
            if ".git" in PurePosixPath(path).parts or ".aa2" in PurePosixPath(path).parts:
                raise PolicyViolation("Candidate contains unregistered Git or controller metadata")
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
                        ref = artifacts.put_stream(stream, "candidate_file")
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
            identity = _stat_identity(os.fstat(root))
            observations = scan(root, PurePosixPath(), archive=True)
            if scan(root, PurePosixPath(), archive=False) != observations or _stat_identity(os.fstat(root)) != identity:
                raise StateConflict("Candidate changed during complete collection")
    except (OSError, ValueError, KeyError) as error:
        raise StateConflict("Candidate enumeration incomplete; preserve the source and retry only after reconciliation") from error
    return entries


class CandidateWorkspace:
    def __init__(self, store, resources):
        self.store, self.resources = store, resources
        self.artifacts = ArtifactStore(store.root)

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
                or directory_identity(expected) != ref.directory_identity):
            raise StateConflict("Candidate identity changed; preserve its directory")
        return data

    def _save(self, ref, data):
        self.store.checkpoint(ref.run, self._key(ref.id), data)

    def create(self, spec: CandidateSpec, commit: str, *, parent: CandidateRef | None = None):
        """Materialize a baseline before dispatch. Never apply a response to a checkout."""
        from .workspace import CandidateGit
        if not spec.run or Path(spec.run).name != spec.run or spec.run in {".", ".."}:
            raise PolicyViolation("Invalid candidate run")
        cid = identifier("candidate")
        base = self.store.root / "candidates" / spec.run / cid
        control = self.store.root / "candidate-control" / spec.run / cid
        # Registration precedes creation. A hold survives terminal-run GC too.
        resource = self.resources.register(base, "candidate", spec.run)
        control_resource = self.resources.register(control, "candidate_control", spec.run)
        holds = [self.resources.hold(path, "candidate lifecycle", spec.run) for path in (base, control)]
        key = self._key(cid)
        initial = {"version": 1, "protocol": PROTOCOL, "status": "RESERVED", "spec": spec.model_dump(),
                   "resources": [resource, control_resource], "holds": holds, "commit": commit,
                   "parent": parent.model_dump() if parent else None}
        self.store.checkpoint(spec.run, key, initial)
        source = base / "source"
        source.mkdir(parents=True)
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
        if parent is None:
            for path, entry in public.items():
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
        initial_entries = collect(source, self.artifacts, sensitive_paths=spec.sensitive_paths, placeholders=[".git"])
        baseline = {"version": 1, "commit": commit, "tree": git.tree(commit), "public": public,
                    "inherited": inherited, "contracts": spec.contracts,
                    "accepted_entries": (parent_record["baseline"]["accepted_entries"] if parent else initial_entries)}
        baseline_ref = self.artifacts.put(baseline, "candidate_baseline")
        ref = CandidateRef(id=cid, run=spec.run, source=str(source), directory_identity=directory_identity(source),
                           baseline=baseline_ref)
        seal = SourceSeal(candidate=cid, source=str(source), directory_identity=ref.directory_identity,
            origin="baseline", entries=initial_entries, delta=delta(baseline["accepted_entries"], initial_entries),
            author_delta=[], predecessor=parent.seal if parent else None)
        ref.seal = self.artifacts.put(seal.model_dump(), "source_seal")
        git.public_snapshot(base / "public-git", initial_entries, self.artifacts)
        data = {**initial, "status": "PREPARED", "ref": ref.model_dump(), "baseline": baseline,
                "input_seal": ref.seal, "seals": [ref.seal], "derivations": []}
        self._save(ref, data)
        return ref

    def verify_seal(self, ref, seal):
        data = self.record(ref)
        if seal is None or seal not in data["seals"]:
            raise StateConflict("Candidate seal is not owned by this lifecycle")
        saved = SourceSeal.model_validate(self.artifacts.json(seal))
        if (saved.candidate != ref.id or saved.source != ref.source
                or saved.directory_identity != ref.directory_identity):
            raise StateConflict("Candidate seal identity mismatch")
        current = collect(Path(ref.source), sensitive_paths=data["spec"]["sensitive_paths"], placeholders=[".git"])
        if _shape(current) != _shape(saved.entries):
            raise StateConflict("Candidate bytes, membership or modes drifted from the sealed source")
        for entry in saved.entries.values():
            if entry["kind"] == "file":
                raw = self.artifacts.bytes(entry["object"])
                if len(raw) != entry["size"] or digest(raw) != entry["hash"]:
                    raise StateConflict("Candidate file archive is corrupt")
        return saved

    def begin_write(self, ref, *, attempt):
        data = self.record(ref)
        if data["status"] != "PREPARED":
            raise StateConflict("Candidate already dispatched; reconcile it without another writer")
        self.verify_seal(ref, ref.seal)
        lease = identifier("writer")
        data.update(status="WRITING", writer={"lease": lease, "attempt": attempt, "status": "reserved"})
        self._save(ref, data)
        return WorkspaceAccess(mode="candidate_write", purpose=data["spec"]["purpose"], candidate=ref,
                               lease=lease, input_seal=ref.seal)

    def quiesce(self, access, cleanup):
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
        self._save(ref, data)

    def seal_author(self, ref):
        data = self.record(ref)
        if data["status"] != "QUIESCENT":
            raise StateConflict("Author seal requires confirmed writer cleanup")
        entries = collect(Path(ref.source), self.artifacts, sensitive_paths=data["spec"]["sensitive_paths"],
                          placeholders=[".git"])
        start = self.artifacts.json(data["input_seal"])
        seal = SourceSeal(candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
            origin="author", predecessor=data["input_seal"], entries=entries, cleanup=data["cleanup"],
            delta=delta(data["baseline"]["accepted_entries"], entries), author_delta=delta(start["entries"], entries))
        new_seal = self.artifacts.put(seal.model_dump(), "source_seal")
        updated = ref.model_copy(update={"seal": new_seal})
        data.update(status="AUTHOR_SEALED", ref=updated.model_dump(), author_seal=new_seal,
                    seals=[*data["seals"], new_seal])
        self._save(updated, data)
        return updated

    def precheck(self, ref):
        from .stage_responsibilities import validate_stage_writes
        from .workspace import path_allowed, protected_change_path
        data = self.record(ref)
        if data["status"] not in {"AUTHOR_SEALED", "PRECHECKED"}:
            raise StateConflict("Precheck requires an author seal")
        seal = self.verify_seal(ref, ref.seal)
        spec = CandidateSpec.model_validate(data["spec"])
        inherited = data["baseline"]["inherited"]
        for path, entry in seal.entries.items():
            if any(path == other or path.startswith(other + "/") or other.startswith(path + "/")
                   and entry["kind"] != "directory" for other in inherited):
                raise PolicyViolation("Author path conflicts with an inherited nonpublic baseline entry")
            if entry["kind"] not in {"directory", "file"}:
                raise PolicyViolation("Candidate contains a link, hardlink or special file; preserve it")
            if entry["mode"] not in ({0o755} if entry["kind"] == "directory" else {0o644, 0o755}):
                raise PolicyViolation("Candidate mode cannot be faithfully delivered by Git")
            if entry["kind"] == "directory" and not any(p.startswith(path + "/") for p in seal.entries):
                raise PolicyViolation("Git cannot deliver an independent empty directory")
        writes = []
        for change in seal.delta:
            path = change["path"]
            entries = [item for item in (change["before"], change["after"]) if item]
            if all(item["kind"] == "directory" for item in entries):
                continue  # Descendant membership and directory modes checked above.
            if not path_allowed(path, spec.allowed_paths):
                raise PolicyViolation("Candidate changed a path outside its accepted scope: " + path)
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
                validate_stage_writes(spec.stage, [change], spec.allowed_paths)
            writes.append(change)
        protected_paths = [c["path"] for c in writes if protected_change_path(c["path"])
                           or Path(c["path"]).name in {".gitignore", ".gitattributes"}]
        receipt = self.artifacts.put({"version": 1, "candidate": ref.id, "seal": ref.seal,
            "spec": digest(spec.model_dump()), "protected_paths": protected_paths,
            "delta": seal.delta}, "candidate_precheck")
        data.update(status="PRECHECKED", precheck=receipt)
        self._save(ref, data)
        return receipt

    def document(self, ref, path):
        canonical(path)
        seal = self.verify_seal(ref, ref.seal)
        entry = seal.entries.get(path)
        if not entry or entry["kind"] != "file":
            raise StateConflict("Required candidate document is missing")
        return DocumentRef(path=path, object=entry["object"], seal=ref.seal)

    def authorize_execution(self, ref):
        """A protection receipt authorizes execution only, never acceptance."""
        data = self.record(ref)
        if data["status"] not in {"PRECHECKED", "EXECUTION_AUTHORIZED"}:
            raise StateConflict("Execution requires candidate precheck")
        self.verify_seal(ref, ref.seal)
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
        self._save(ref, data)
        return receipt

    def execution_binding(self, ref, commands, *, mounts=(), environment=None):
        data = self.record(ref)
        if data["status"] not in {"EXECUTION_AUTHORIZED", "VALIDATION_READY", "VERIFIED"}:
            raise StateConflict("Candidate is not authorized for formal execution")
        seal = self.verify_seal(ref, ref.seal)
        gate = data.get("execution_gate")
        if not gate or self.artifacts.json(gate).get("seal") != ref.seal:
            raise StateConflict("Execution gate is stale")
        destinations = []
        runtime = Path(ref.source).parent / "runtime"
        for mount in mounts:
            target = canonical(mount["path"])
            backing = Path(mount["backing"])
            if (backing.absolute() != backing.resolve() or not backing.is_relative_to(runtime)
                    or target == ".git" or sensitive(Path(target), data["spec"]["sensitive_paths"])
                    or any(path == target or path.startswith(target + "/") for path in seal.entries)
                    or any(target == old or target.startswith(old + "/") or old.startswith(target + "/")
                           for old in destinations)):
                raise PolicyViolation("Execution mount masks source or lacks an owned runtime backing")
            destinations.append(target)
        return ExecutionBinding(candidate=ref, seal=ref.seal, gate=gate,
            commands=[command.model_dump() if hasattr(command, "model_dump") else command for command in commands],
            mounts=list(mounts), environment=environment or {}, derivations=data["derivations"])

    def begin_derivation(self, ref, *, generator, version, outputs, execution=False):
        data = self.record(ref)
        self.verify_seal(ref, ref.seal)
        if data.get("pending_derivation"):
            raise StateConflict("An unfinished derivation must be reconciled before another generator")
        if execution:
            self.execution_binding(ref, [])
        elif data["status"] not in {"PRECHECKED", "EXECUTION_AUTHORIZED"}:
            raise StateConflict("Static derivation requires prechecked source")
        if not outputs or len(set(outputs)) != len(outputs):
            raise PolicyViolation("A derivation requires exact, unique output paths")
        for output in outputs:
            canonical(output)
            if output not in data["spec"]["generated_paths"]:
                raise PolicyViolation("Generator output was not declared before authoring")
        intent = {"version": 1, "candidate": ref.id, "generator": generator, "generator_version": version,
                  "input_seal": ref.seal, "outputs": sorted(outputs), "execution": execution}
        data["pending_derivation"] = intent
        self._save(ref, data)
        return intent

    def finish_derivation(self, ref, intent, *, cleanup, runtime_artifacts=()):
        data = self.record(ref)
        if data.get("pending_derivation") != intent or intent["input_seal"] != ref.seal:
            raise StateConflict("Generator completion does not match its durable intent")
        if cleanup.get("status") != "cleaned" or not cleanup.get("identity"):
            raise StateConflict("Generator cleanup is unknown; preserve the derivation")
        entries = collect(Path(ref.source), self.artifacts, sensitive_paths=data["spec"]["sensitive_paths"],
                          placeholders=[".git"])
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
        seal = SourceSeal(candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
            origin="controller", predecessor=ref.seal, entries=entries,
            delta=delta(data["baseline"]["accepted_entries"], entries), author_delta=old.author_delta,
            cleanup=cleanup)
        output_seal = self.artifacts.put(seal.model_dump(), "source_seal")
        receipt = DerivationReceipt(candidate=ref.id, generator=intent["generator"],
            generator_version=intent["generator_version"], input_seal=ref.seal, output_seal=output_seal,
            outputs=intent["outputs"], delta=changed, runtime_artifacts=list(runtime_artifacts), cleanup=cleanup)
        receipt_ref = self.artifacts.put(receipt.model_dump(), "candidate_derivation")
        updated = ref.model_copy(update={"seal": output_seal})
        data.update(ref=updated.model_dump(), seals=[*data["seals"], output_seal],
                    derivations=[*data["derivations"], receipt_ref], status="AUTHOR_SEALED")
        data.pop("pending_derivation")
        data.pop("execution_gate", None)
        data.pop("gates", None)
        self._save(updated, data)
        self.precheck(updated)  # Same scope/type/mode checks; new protection review if needed.
        return updated, receipt_ref
