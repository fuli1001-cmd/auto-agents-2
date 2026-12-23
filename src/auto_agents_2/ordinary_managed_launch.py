"""One controller-owned managed claim for an exact built-in native projection."""
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .errors import AA2Error, PolicyViolation
from .ordinary_provider_ticket import OrdinaryTicket
from .provider_admission import reserve_owned_attempt
from .util import digest, file_lock, identifier


@dataclass
class _ControllerLease:
    state: Path
    epoch: str
    active: bool = True


_CONTROLLER = ContextVar("aa2_ordinary_controller", default=None)


@contextmanager
def controller_lock(state):
    """Bind the lifetime of this lock acquisition, even across inherited tasks."""
    with file_lock(state / "controller.lock", blocking=False):
        lease = _ControllerLease(state, identifier("controller"))
        token = _CONTROLLER.set(lease)
        try:
            yield
        finally:
            lease.active = False
            _CONTROLLER.reset(token)


def _owner(lease, state):
    if lease is None or _CONTROLLER.get() is not lease or not lease.active or lease.state != state:
        raise PolicyViolation("Ordinary managed launch lost its controller lock acquisition")
    # Reuse the actual Linux FLOCK/PID identity observation; a ContextVar alone
    # is not evidence that this process really owns controller.lock.
    from .output_limit_runtime import controller_identity
    try:
        return {**controller_identity(state), "epoch": lease.epoch}
    except (AA2Error, OSError, ValueError, IndexError):
        raise PolicyViolation("Ordinary managed launch no longer owns controller.lock") from None


def require_controller_lock(state):
    return _owner(_CONTROLLER.get(), state)


def _fd_identity(pins):
    try:
        return tuple((fd, row.st_dev, row.st_ino, row.st_mode) for fd in pins if (row := os.fstat(fd)))
    except OSError:
        raise PolicyViolation("Ordinary managed launch lost a pinned descriptor") from None


def _require_projection(projection, runner, command, paths):
    from .ordinary_native_runtime import NativeProjectionBinding

    if type(projection) is not NativeProjectionBinding:
        raise PolicyViolation("Ordinary provider launch requires a trusted built-in native projection")
    projection.require(runner, command, paths)


@dataclass(frozen=True)
class OrdinaryManagedLaunch:
    router: object
    ticket: OrdinaryTicket
    request: tuple = field(repr=False)
    transport_attempt: str
    command: tuple[str, ...] = field(repr=False)
    environment: MappingProxyType = field(repr=False)
    paths: tuple[Path, ...]
    pins: tuple
    lease: _ControllerLease
    controller: MappingProxyType
    materials: object = field(repr=False, default=None)
    materials_hash: str = ""
    projection: object = field(repr=False, default=None)

    def claim(self, command, cwd, env, state, paths, pinned_fds, record):
        from .design_rejection import require_corrected_claim

        ticket, store = self.ticket, self.router.store
        if (state != store.root or state != ticket.state or cwd != ticket.workspace
                or record.parent != state / "processes" or tuple(command) != self.command
                or env != self.environment or tuple(paths) != self.paths or _fd_identity(pinned_fds) != self.pins):
            raise PolicyViolation("Ordinary managed launch inputs or controller changed before spawn")
        self.require_current_owner()
        # A controller ticket alone is not enough. The exact built-in launch
        # plan and admitted materials must still hold at the actual spawn.
        ticket.require(self.router, *self.request)
        if self.materials is not None:
            if self.materials.record()["hash"] != self.materials_hash:
                raise PolicyViolation("Ordinary managed admitted materials changed before spawn")
            self.materials.verify()
        _require_projection(self.projection, self.router.sandbox, self.command, self.paths)
        frozen_policy = store.get(ticket.run, "skills/policy")
        from .provider_recovery import current
        recovery = current(store, ticket.run, ticket.operation)
        prior = recovery.previous["claim"] if recovery and recovery.previous else None
        reserve_owned_attempt(store, ticket.run, ticket.operation, ticket.provider, self.reservation(record),
                              frozen_policy=frozen_policy, launch=self,
                              owns_db=lambda db: ticket.owns_db(store, db, claim=prior)
                              and require_corrected_claim(self, db, record))

    def require_current_owner(self):
        if _owner(self.lease, self.ticket.state) != self.controller:
            raise PolicyViolation("Ordinary managed launch controller identity changed")

    def reservation(self, record):
        from .provider_recovery import current
        ticket = self.ticket
        recovery = current(self.router.store, ticket.run, ticket.operation)
        parent = recovery.previous if recovery else None
        issuance = ticket.issuance
        return {"version": 1, "kind": "ordinary_shared_provider", "status": "reserved", "pending": True,
                 "run": ticket.run, "stage": ticket.stage, "operation": ticket.operation,
                 "provider": ticket.provider, "role": ticket.role, "attempt": self.transport_attempt,
                 "logical_attempt": ticket.logical_attempt, "owner": digest(ticket.public_record()),
                 "process_record": str(record), "command_hash": digest(list(self.command)),
                 "controller": dict(self.controller),
                 **({"retry_of": parent["claim"]["attempt"]} if parent else {}),
                 **({"issuance": {"revision": issuance[0], "selection": ticket.selection,
                                  "engine_identity": issuance[1], "transport_identity": issuance[2]}}
                    if issuance is not None else {})}


def prepare(router, ticket, *, stage, context, schema, workspace, run, operation, fresh, access,
            transport_attempt, command, env, paths, pinned_fds=(), materials=None, projection=None):
    """Quote already-prepared managed inputs, without opening an adapter or committing a slot."""
    if (type(ticket) is not OrdinaryTicket or type(transport_attempt) is not str
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", transport_attempt) is None):
        raise PolicyViolation("Ordinary managed launch requires a controller ticket and physical attempt")
    lease = _CONTROLLER.get()
    owner = _owner(lease, router.store.root)
    request = (stage, context, schema, workspace, run, operation, fresh, access)
    ticket.require(router, *request)
    command, paths, pinned_fds = tuple(command), tuple(paths), tuple(pinned_fds)
    if (not command or any(type(item) is not str or "\x00" in item for item in command)
            or not paths or workspace not in paths
            or any(type(fd) is not int or fd < 3 for fd in pinned_fds)
            or len(pinned_fds) > 12 or len(set(pinned_fds)) != len(pinned_fds)):
        raise PolicyViolation("Ordinary managed launch has invalid prepared inputs")
    # Compare the supplied child environment only in memory. Do not discover or
    # persist an ambient shell snapshot, credential identity, or env fingerprint.
    return OrdinaryManagedLaunch(router, ticket, request, transport_attempt, command,
                                 MappingProxyType(dict(env)), paths, _fd_identity(pinned_fds),
                                 lease, MappingProxyType(owner), materials,
                                 materials.record()["hash"] if materials is not None else "", projection)
