"""Shared business dispatch, with no qualified native adapter by default."""
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from . import ordinary_managed_launch
from .candidate_workspace import CandidateWorkspace
from .errors import PolicyViolation
from .faults import StateConflict
from .managed_process import ManagedProcess, spawn_managed
from .ordinary_business_mounts import prepare_business_policy, require_adapter_outside_project
from .provider_admission import SharedProviderUnqualified
from .provider_cleanup import fact
from .provider_failure import NativeProtocolIncompatible
from .provider_permissions import ProviderInvocationPolicy
from .safe_files import read_regular
from .skill_projection import prepare_projection
from .util import digest


@dataclass(frozen=True)
class _NativeAdapterPlan:
    argv: tuple
    env: dict
    policy: ProviderInvocationPolicy
    pinned_fds: tuple = ()


def _verified_adapter(ticket, effective, policy, argv):
    """Only an independently qualified built-in adapter may produce this plan.

    The opaque application-state projection and effective native restrictions
    are not qualified. A supplied capability/shape or a test runner cannot
    enable this route.
    """
    raise SharedProviderUnqualified(
        f"normal_native_policy_dispatch_unqualified: {ticket.kind} needs verified ordinary native containment"
    )


async def prepare(router, ticket, effective, request, *, attempt, attempt_root, materials, argv, resources):
    stage, context, schema, workspace, run, operation, fresh, access = request
    if (ticket.selection != effective["fingerprint"]
            or (ticket.provider, ticket.kind) != (effective["provider"], effective["kind"])):
        raise PolicyViolation("Ordinary provider selection changed before native preparation")
    candidates = CandidateWorkspace(router.store, resources)
    scratch = attempt_root / "tmp"
    scratch.mkdir()
    draft = ProviderInvocationPolicy(
        version=2, role=ticket.role, stage=stage, purpose=ticket.purpose, run=run,
        operation=operation, attempt=ticket.logical_attempt, access_hash=ticket.access_hash,
        provider=ticket.provider, kind=ticket.kind, model=effective["model"], effort=effective["effort"],
        base_config=ticket.selection, native_identity={}, mounts=[], cli_environment_hash="",
        tool_environment_hash="", backend="", constraints_hash="", tools=[], authorization_ref=ticket.request_hash,
        skill_projection=prepare_projection(candidates, access))
    business = prepare_business_policy(candidates, draft, access, transport_attempt=attempt, materials=materials)
    native = _verified_adapter(ticket, effective, business.model_copy(deep=True), tuple(argv))
    if type(native) is not _NativeAdapterPlan:
        raise PolicyViolation("Ordinary dispatch lacks its built-in native adapter plan")
    if (any(getattr(native.policy, key) != getattr(business, key) for key in (
            "version", "role", "stage", "purpose", "run", "operation", "attempt", "access_hash",
            "provider", "kind", "model", "effort", "base_config", "authorization_ref", "skill_projection",
            "tool_network"))
            or native.policy.mounts[:len(business.mounts)] != business.mounts):
        raise PolicyViolation("Native adapter changed the owned ordinary business policy")
    require_adapter_outside_project(router.config.project, native.policy.mounts[len(business.mounts):])
    command = await router.sandbox._prepare_provider_projection(
        native.argv, workspace, native.env, native.policy)
    paths = tuple(dict.fromkeys(Path(row.source) for row in native.policy.mounts))
    return ordinary_managed_launch.prepare(
        router, ticket, stage=stage, context=context, schema=schema, workspace=workspace, run=run,
        operation=operation, fresh=fresh, access=access, transport_attempt=attempt, command=command,
        env=native.env, paths=paths, pinned_fds=native.pinned_fds, materials=materials)


async def spawn(launch):
    request = launch.request
    return await spawn_managed(launch.command, request[3], launch.environment, launch.ticket.state, launch.paths,
                               _ordinary_launch=launch, pinned_fds=tuple(row[0] for row in launch.pins))


def native_result(kind, decoder, facts, process, output):
    if type(process) is not ManagedProcess or not process.cleanup_confirmed:
        raise PolicyViolation("Ordinary provider result requires confirmed managed cleanup")
    if kind == "antigravity":
        _, parsed = decoder.require_agy_native_result(facts, returncode=process.returncode)
        return parsed
    facts.require_compatible_protocol(decoder, returncode=process.returncode,
                                     expected_session=decoder.session or None)
    try:
        parsed = json.loads(read_regular(output, 32 * 1024 * 1024))
        if (str(UUID(decoder.session)) != decoder.session or len(decoder.messages) != 1
                or json.loads(decoder.messages[0]) != parsed):
            raise ValueError
    except (OSError, TypeError, ValueError):
        raise NativeProtocolIncompatible("Native Codex result file and same-session terminal output must agree") from None
    return parsed


def publication(store, launch, process, *, transport_identity, engine_identity, materials):
    ticket = launch.ticket
    if type(process) is not ManagedProcess or not process.cleanup_confirmed:
        raise PolicyViolation("Ordinary provider completion requires confirmed managed cleanup")
    claim = launch.reservation(process.record)
    cleanup = fact(store, ticket.run, launch.transport_attempt, operation=ticket.operation,
                   stage=ticket.stage, provider=ticket.provider, config_hash=ticket.selection,
                   input_identity=transport_identity, process=process, outcome="success")
    receipt = {"version": 1, "kind": ticket.kind, "selection": ticket.selection, "owner": claim["owner"],
               "request": ticket.request_hash, "schema": ticket.schema_hash, "access": ticket.access_hash,
               "source_seal": ticket.source_seal, "logical_attempt": ticket.logical_attempt,
               "engine_identity": engine_identity}
    attempt_key = "infra/" + ticket.operation + "/" + ticket.provider
    cleanup_key = "provider-cleanup/" + launch.transport_attempt
    owned = {attempt_key: {**claim, "pending": False, "status": "completed"},
             cleanup_key: cleanup}
    if ticket.role == "author":
        access = launch.request[-1]
        owned["candidate-cleanup/" + ticket.logical_attempt] = {
            "version": 1, "attempt": ticket.logical_attempt, "transport_attempt": launch.transport_attempt,
            "status": "cleaned", "supervisor": str(process.record), "lease": access.lease, "outcome": "success"}

    def commit(db, _):
        get = lambda key: store.checkpoint_get_db(db, ticket.run, key)
        launch.require_current_owner()
        if (get("control/cancel") or not ticket.owns_db(store, db, claim=claim)
                or materials.record()["hash"] != launch.materials_hash
                or any(get(key) is not None for key in owned if key != attempt_key)):
            raise StateConflict("Ordinary shared result lost its managed attempt or exact controller owner")
        materials.verify()
        return owned
    return receipt, commit
