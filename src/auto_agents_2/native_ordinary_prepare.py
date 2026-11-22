"""Build a local ordinary v2 projection and private layer, never admission."""

from dataclasses import dataclass, field

from .candidate_workspace import CandidateWorkspace
from .errors import PolicyViolation
from .native_executable import ExecutableObservation
from .native_ordinary_owner import ordinary_owner
from .provider_permissions import ProviderInvocationPolicy, ProviderMount, validate_mounts
from .resources import ResourceManager
from .skill_policy import SkillPolicyService
from .skill_projection import prepare_projection, require_projection
from .transports import AntigravityTransport, CodexTransport
from .util import digest


@dataclass(frozen=True)
class LocalNativeCompilation:
    """Controller preparation only. No result of this type can qualify a launch."""

    policy: ProviderInvocationPolicy
    logical_owner: str
    transport_attempt: str
    executable: ExecutableObservation
    # The private layer/argument values must not enter diagnostics or artifacts.
    codex_layer: dict | None = field(default=None, repr=False)
    agy_arguments: list[str] | None = field(default=None, repr=False)


def compile_local(router, stage, context, schema, workspace, run, operation, *, fresh, access,
                  policy, cwd, transport_attempt, native_settings, cli_environment,
                  tool_environment, forbidden=()):
    """Compile verified local structure; native identity is a declared input only.

    There is deliberately no capability/observation producer or spawn here.
    The current ordinary router must continue to refuse until an independent
    authority supplies applicable, verified native evidence.
    """
    store = router.store
    policy_ref = store.get(run, 'skills/policy')

    def owner_now():
        return ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access, policy_ref)

    owner = owner_now()
    if (not owner or not isinstance(policy, ProviderInvocationPolicy) or not transport_attempt
            or policy.version != 2 or policy.skill_projection is not None
            or any(row.purpose.startswith('skill_') for row in policy.mounts)):
        raise PolicyViolation('Local native compilation needs its normal owner and unprojected v2 policy')
    owner_hash = digest(owner)
    fields = {name: owner[name] for name in ('stage', 'run', 'operation', 'role', 'attempt', 'provider', 'kind')}
    fields.update(purpose=access.purpose, access_hash=owner['access'], authorization_ref=owner_hash)

    def selection():
        selected = router.effective(stage, owner['provider'])
        return {name: selected[name] for name in ('provider', 'kind', 'level', 'model', 'effort', 'fingerprint')}, selected

    selected, effective = selection()
    if (any(getattr(policy, name) != value for name, value in fields.items())
            or selected != {'provider': policy.provider, 'kind': policy.kind, 'level': owner['level'],
                            'model': policy.model, 'effort': policy.effort, 'fingerprint': policy.base_config}
            or policy.cli_environment_hash != digest(cli_environment)
            or policy.tool_environment_hash != digest(tool_environment)
            or policy.constraints_hash != digest(native_settings)):
        raise PolicyViolation('Local native compilation inputs differ from the exact selected provider and owner')
    executable = ExecutableObservation.read(effective.get('binary'))
    executable.require(policy.native_identity)
    frozen = SkillPolicyService(store).require_policy(run, policy_ref)
    if frozen.provider_bindings.get(policy.provider, {}).get('kind') != policy.kind:
        raise PolicyViolation('Local native compilation needs the original selected provider binding')
    candidates = CandidateWorkspace(store, ResourceManager(store, router.config.load().cleanup))
    receipt = prepare_projection(candidates, access)
    projection = candidates.artifacts.json(receipt)
    value = policy.model_copy(update={'skill_projection': receipt,
        'mounts': [*policy.mounts, *[ProviderMount.model_validate(row) for row in projection['mounts']]]})
    verified = require_projection(candidates, value, workspace, cwd=cwd)
    validate_mounts(value.mounts, role=owner['role'], source=workspace, forbidden=forbidden, skill_mounts=verified)

    transport = router.transports.get(value.kind)
    codex_layer = agy_arguments = None
    if value.kind == 'codex' and type(transport) is CodexTransport:
        codex_layer = transport.policy_layer(native_settings, value, tool_environment)
    elif value.kind == 'antigravity' and type(transport) is AntigravityTransport:
        agy_arguments = transport.policy_arguments(effective, native_settings, value)
    else:
        raise PolicyViolation('Local native compilation has no exact selected adapter')
    current, current_effective = selection()
    if (owner_now() != owner or current != selected
            or ExecutableObservation.read(current_effective.get('binary')) != executable):
        raise PolicyViolation('Local native compilation owner, provider or executable changed before use')
    require_projection(candidates, value, workspace, cwd=cwd)
    return LocalNativeCompilation(value, owner_hash, transport_attempt, executable, codex_layer, agy_arguments)
