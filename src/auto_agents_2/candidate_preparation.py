"""Scoped creation modes for newly allocated candidate sources."""
import errno
import os
import stat
import struct
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .faults import HumanIntervention, StateConflict
from .safe_files import directory_fd
from .util import identifier

_DEFAULT = "system.posix_acl_default"
_ACCESS = "system.posix_acl_access"
# Linux POSIX ACL xattr v2: USER_OBJ rwx, GROUP_OBJ r-x, OTHER r-x.
_SOURCE_ACL = struct.pack("<IHHIHHIHHI", 2, 1, 7, 0xFFFFFFFF, 4, 5, 0xFFFFFFFF, 32, 5, 0xFFFFFFFF)
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class WorkspacePreparationError(StateConflict):
    code = "CANDIDATE_WORKSPACE_PREPARATION"

    def __init__(self, reason):
        super().__init__(reason, phase="candidate_preparation")


def _acl(fd, attribute):
    try:
        return os.getxattr(fd, attribute)
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
        return None


def _identity(info):
    return info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)


def _check(parent, name, fd, mode):
    found = os.fstat(fd)
    if (_identity(found) != _identity(os.stat(name, dir_fd=parent, follow_symlinks=False))
            or found.st_uid != os.geteuid() or stat.S_IMODE(found.st_mode) != mode):
        raise WorkspacePreparationError("Candidate creation changed ownership, identity or mode")
    return found


def _no_acl(fd):
    if _acl(fd, _ACCESS) is not None or _acl(fd, _DEFAULT) is not None:
        raise WorkspacePreparationError("Candidate preparation found a conflicting inherited ACL")


@contextmanager
def _new_dir(parent, name, mode, *, cleanup=False):
    os.mkdir(name, mode, dir_fd=parent)
    fd = os.open(name, _DIR, dir_fd=parent)
    try:
        yield fd
    finally:
        try:
            if cleanup:
                _check(parent, name, fd, stat.S_IMODE(os.fstat(fd).st_mode))
                os.rmdir(name, dir_fd=parent)
        finally:
            os.close(fd)


def _check_file(parent, name, requested, expected):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, requested, dir_fd=parent)
    try:
        try:
            _check(parent, name, fd, expected)
            if _acl(fd, _ACCESS) is not None:
                raise WorkspacePreparationError("Candidate file inherited an unexpected access ACL")
        finally:
            _check(parent, name, fd, stat.S_IMODE(os.fstat(fd).st_mode))
            os.unlink(name, dir_fd=parent)
    finally:
        os.close(fd)


def _source(parent, name, *, use_acl, cleanup):
    with _new_dir(parent, name, 0o755, cleanup=cleanup) as source:
        _no_acl(source)
        if use_acl:
            _check(parent, name, source, 0o700)
            os.fchmod(source, 0o755)
            os.setxattr(source, _DEFAULT, _SOURCE_ACL, os.XATTR_CREATE)
        info = _check(parent, name, source, 0o755)
        expected_acl = _SOURCE_ACL if use_acl else None
        if _acl(source, _ACCESS) is not None or _acl(source, _DEFAULT) != expected_acl:
            raise WorkspacePreparationError("Candidate source ACL readback does not match its creation strategy")
        nested = identifier(".mode")
        with _new_dir(source, nested, 0o777, cleanup=True) as child:
            _check(source, nested, child, 0o755)
            if _acl(child, _ACCESS) is not None or _acl(child, _DEFAULT) != expected_acl:
                raise WorkspacePreparationError("Candidate parent did not inherit the verified creation strategy")
            with _new_dir(child, "anchor", 0o755, cleanup=True) as anchor:
                _check(child, "anchor", anchor, 0o755)
                if _acl(anchor, _ACCESS) is not None or _acl(anchor, _DEFAULT) != expected_acl:
                    raise WorkspacePreparationError("Candidate anchor did not inherit the verified creation strategy")
            _check_file(child, "ordinary", 0o666, 0o644)
            _check_file(child, "explicit-private", 0o600, 0o600)
        os.fsync(source)
        os.fsync(parent)
        return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode)]


def _parent(fd):
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in {0o700, 0o755}:
        raise WorkspacePreparationError("Candidate run directory has an unexpected owner or mode")
    _no_acl(fd)
    return _identity(info)


def ordinary_source(state, run):
    """Probe inside the private run directory before reserving a new slot."""
    from .skill_candidates import require_fresh_candidate_umask

    if not require_fresh_candidate_umask():
        return None
    try:
        path = state
        for name in ("candidates", run):
            with directory_fd(path) as parent:
                _parent(parent)
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            path /= name
        return SourceCreation.probe(path, use_acl=True)
    except (OSError, WorkspacePreparationError) as exc:
        from .faults import HumanRequirement
        raise HumanIntervention(HumanRequirement(kind="external_input",
            reason="当前文件系统无法核实新候选目录的创建权限。",
            action="请暂停后用 (umask 022 && aa2 run --project 项目路径) 续跑。",
            resume_condition="候选源码目录和文件的创建权限已经核实。"),
            reason_code="skill_candidate_creation_mode_unavailable", phase="candidate_preparation") from exc


@dataclass(frozen=True)
class SourceCreation:
    path: Path
    parent: tuple
    use_acl: bool

    @classmethod
    def probe(cls, path, *, use_acl):
        try:
            with directory_fd(path) as parent:
                identity = _parent(parent)
                name = identifier(".preparation")
                with _new_dir(parent, name, 0o700, cleanup=True) as probe:
                    _check(parent, name, probe, 0o700)
                    _no_acl(probe)
                    _source(probe, "source", use_acl=use_acl, cleanup=True)
                os.fsync(parent)
            return cls(path, identity, use_acl)
        except OSError as exc:
            raise WorkspacePreparationError(
                f"Candidate workspace creation probe failed ({errno.errorcode.get(exc.errno, 'filesystem error')})"
            ) from None

    def create_source(self, base):
        try:
            with directory_fd(self.path) as parent:
                if base.parent != self.path or _parent(parent) != self.parent:
                    raise WorkspacePreparationError("Candidate parent changed before source creation")
                with _new_dir(parent, base.name, 0o700) as private:
                    _check(parent, base.name, private, 0o700)
                    _no_acl(private)
                    contract = _source(private, "source", use_acl=self.use_acl, cleanup=False)
                    os.fsync(parent)
                    return contract
        except OSError as exc:
            raise WorkspacePreparationError(
                f"Candidate source initialization failed ({errno.errorcode.get(exc.errno, 'filesystem error')})"
            ) from None


@dataclass(frozen=True)
class CandidatePreparation:
    source: SourceCreation
    generation: int
    authorization: str
    admit: Callable | None = field(default=None, repr=False)

    @classmethod
    def probe(cls, state, run, generation, authorization, *, admit=None):
        from .skill_candidates import require_fresh_candidate_umask
        try:
            source = SourceCreation.probe(state / "candidates" / run, use_acl=require_fresh_candidate_umask())
        except HumanIntervention as exc:
            raise WorkspacePreparationError(exc.requirement.reason) from None
        return cls(source, generation, authorization, admit)

    def require(self, store, spec):
        from .skill_candidates import require_fresh_candidate_umask
        if (self.source.path != store.root / "candidates" / spec.run
                or (spec.operation, spec.stage, spec.purpose, spec.generation) !=
                   ("design", "design", "architecture", self.generation)
                or spec.contracts.get("corrected_design_reentry") != self.authorization):
            raise WorkspacePreparationError("Candidate creation strategy belongs to another reservation")
        with directory_fd(self.source.path) as parent:
            if _parent(parent) != self.source.parent or require_fresh_candidate_umask() != self.source.use_acl:
                raise WorkspacePreparationError("Candidate parent or creation mode changed since the probe")

    def create_source(self, base):
        return self.source.create_source(base)
