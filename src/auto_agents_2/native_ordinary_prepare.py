"""Build a local ordinary v2 projection and private layer, never admission."""

import json
import os
import re
import tomllib
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from .agy_keyring import ADDRESS, MARKERS, require_keyring
from .candidate_workspace import CandidateWorkspace
from .codex_packaged_runtime import (
    code_mode_features,
    packaged_bwrap,
    packaged_code_mode_host,
    registry_mount,
    with_registry_mount,
)
from .errors import ConfigurationError, PolicyViolation
from .models import strict_schema
from .native_executable import ExecutableObservation
from .native_ordinary_owner import ordinary_owner
from .private_provider_backing import (
    CODEX_AUTH_STORE,
    CODEX_AUTH_STORE_KEY,
    INVOCATION_BACKING,
    PrivateProviderBacking,
    invocation_backing_ref,
    prepare_invocation_backing,
    require_backing_path,
    require_controller_backing_state,
)
from .provider_permissions import ProviderInvocationPolicy, ProviderMount, canonical_path, validate_mounts
from .resources import ResourceManager
from .safe_files import directory_fd, regular_file
from .skill_policy import SkillPolicyService
from .skill_projection import prepare_projection, require_projection
from .transports import AntigravityTransport, CodexTransport, native_input_bytes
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
    agy_schema: str | None = field(default=None, repr=False)
    agy_preparation: str | None = field(default=None, repr=False)
    codex_fixture_binding: str | None = field(default=None, repr=False)
    codex_fixture_schema: str | None = field(default=None, repr=False)
    controller_backing: tuple[Path, Path, PrivateProviderBacking] | None = field(default=None, repr=False)
    controller_binding: str | None = field(default=None, repr=False)


def _controller_binding(prepared):
    project_state, controller_state, backing = prepared.controller_backing
    exe = prepared.executable
    return digest([prepared.policy.model_dump(), prepared.logical_owner, prepared.transport_attempt,
                   str(project_state), str(controller_state), backing.identities, exe.path, exe.sha256, exe.identity])


def require_offline_backing(prepared, *, state, controller_state, argv, cwd, env):
    """Revalidate one controller-compiled external mount for the offline runner."""
    if (type(prepared) is not LocalNativeCompilation or prepared.controller_backing is None
            or prepared.controller_binding is None or prepared.controller_binding != _controller_binding(prepared)
            or prepared.controller_backing[:2] != (state, controller_state)):
        raise PolicyViolation("Offline provider projection needs its exact controller backing preparation")
    policy = prepared.policy
    bound = prepared.controller_backing[2]
    scope = require_controller_backing_state(controller_state, state)
    reference = invocation_backing_ref(prepared.logical_owner, prepared.transport_attempt)
    selected = require_backing_path(bound, state=scope, provider=policy.provider, kind=policy.kind,
                                    authorization_ref=reference)
    mount = ProviderMount(source=str(selected), target=str(selected), permission="write", purpose="native_private")
    private_env = "CODEX_HOME" if policy.kind == "codex" else "HOME"
    if (policy.version != 2 or policy.skill_projection is None or prepared.logical_owner != policy.authorization_ref
            or [row for row in policy.mounts if row.purpose == "native_private"] != [mount]
            or [row.target for row in policy.mounts if row.purpose == "source"] != [str(cwd)]
            or env.get(private_env) != str(selected) or digest(env) != policy.cli_environment_hash
            or not argv or argv[0] != prepared.executable.path or ExecutableObservation.read(argv[0]) != prepared.executable):
        raise PolicyViolation("Offline provider projection differs from its exact owner, executable, or environment")
    return mount


@dataclass(frozen=True)
class CodexFixtureLaunch:
    """A no-spawn recipe. Neither this record nor a fixture can authorize production."""

    argv: tuple[str, ...]
    config_sha256: str
    binding: str


@dataclass(frozen=True)
class AgyObservationLaunch:
    """An exact proposed invocation, not permission to execute or resume it."""

    argv: tuple[str, ...] = field(repr=False)
    boundary: str
    physical_attempt: str
    continuation: str | None = field(default=None, repr=False)


def _agy_preparation(prepared):
    exe = prepared.executable
    return digest([prepared.policy.model_dump(), prepared.logical_owner, prepared.transport_attempt,
                   [exe.path, exe.sha256, exe.identity], prepared.agy_arguments, prepared.agy_schema])


def agy_observation_launch(prepared, *, router, context, request_schema, access, cwd, schema,
                           cli_environment, logical_owner, role, transport_attempt, prior=None, conversation=None):
    """Build a closed AGY observation recipe using the existing ordinary adapter.

    A prior recipe only binds the shape of a proposed resume. It is not proof
    of a native session, cleanup, admission or permission to consume a turn.
    """
    if (type(prepared) is not LocalNativeCompilation or not prepared.agy_schema
            or type(prepared.transport_attempt) is not str or not prepared.transport_attempt
            or not prepared.agy_preparation or prepared.agy_preparation != _agy_preparation(prepared)):
        raise PolicyViolation('AGY observation requires its original dedicated ordinary compilation')
    policy = prepared.policy
    if (policy.kind != 'antigravity' or policy.version != 2 or not policy.skill_projection
            or (logical_owner, role, transport_attempt) !=
            (prepared.logical_owner, policy.role, prepared.transport_attempt)
            or logical_owner != policy.authorization_ref):
        raise PolicyViolation('AGY observation owner, role or physical attempt changed')
    cwd, schema = (canonical_path(str(path)) for path in (cwd, schema))
    current = ordinary_owner(router, policy.stage, context, request_schema, cwd, policy.run, policy.operation,
                             True, access, router.store.get(policy.run, 'skills/policy'))
    if not current or digest(current) != logical_owner:
        raise PolicyViolation('AGY observation ordinary owner changed after preparation')
    source = [row for row in policy.mounts if row.purpose == 'source']
    if source != [ProviderMount(source=str(cwd), target=str(cwd),
                                permission='write' if role == 'author' else 'read', purpose='source')]:
        raise PolicyViolation('AGY observation source differs from its exact role')
    if ProviderMount(source=str(schema), target=str(schema), permission='read',
                     purpose='material') not in policy.mounts:
        raise PolicyViolation('AGY observation schema has no exact read-only material projection')
    try:
        if digest(json.loads(native_input_bytes(schema))) != prepared.agy_schema:
            raise ValueError
    except (ConfigurationError, ValueError, UnicodeError, OSError) as exc:
        raise PolicyViolation('AGY observation schema changed from its exact ordinary owner') from exc
    selected = router.config.resolve(policy.stage, policy.provider)
    if any(selected[key] != value for key, value in (
            ('fingerprint', policy.base_config), ('kind', policy.kind), ('provider', policy.provider),
            ('model', policy.model), ('effort', policy.effort))):
        raise PolicyViolation('AGY observation selected configuration changed after preparation')
    exe = ExecutableObservation.read(selected['binary'])
    if exe != prepared.executable:
        raise PolicyViolation('AGY observation selected executable changed after preparation')
    require_projection(CandidateWorkspace(router.store, None), policy, cwd, cwd=cwd)
    require_keyring(policy, cli_environment)
    args = prepared.agy_arguments
    if not args or args[:-1] != ['--sandbox', '--disable-slash-commands', '--settings']:
        raise PolicyViolation('AGY observation does not accept extra native argument overrides')
    settings = json.loads(args[-1])
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}', policy.model)
            or settings.get('toolPermission') != 'proceed-in-sandbox' or settings.get('agentMode') != ''
            or settings.get('enableTerminalSandbox') is not True
            or settings.get('disableSlashCommands') is not True or settings.get('allowNonWorkspaceAccess') is not False
            or settings.get('model', policy.model) != policy.model or settings.get('effort', policy.effort) != policy.effort):
        raise PolicyViolation('AGY observation native settings differ from the protected role or model')
    boundary = digest([policy.model_dump(), logical_owner, [exe.path, exe.sha256, exe.identity],
                       str(cwd), str(schema), prepared.agy_schema, args])
    launch = {'binary': exe.path, 'model': policy.model, 'effort': policy.effort, 'args': args}
    transport = AntigravityTransport()
    start_argv = tuple(transport.argv(launch, cwd, schema, None, '', None, []))
    continuation = None
    if prior is not None or conversation is not None:
        if (type(prior) is not AgyObservationLaunch or prior.boundary != boundary
                or prior.continuation is not None or prior.argv != start_argv
                or type(prior.physical_attempt) is not str or not prior.physical_attempt
                or prior.physical_attempt == transport_attempt
                or type(conversation) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', conversation)):
            raise PolicyViolation('AGY observation resume requires its exact prior start and a separate attempt')
        continuation = digest([prior.physical_attempt, prior.argv, conversation])
    argv = transport.argv(launch, cwd, schema, None, '', conversation, []) if continuation else start_argv
    return AgyObservationLaunch(tuple(argv), boundary, transport_attempt, continuation)


def _fixture_binding(prepared):
    exe = prepared.executable
    return digest([prepared.policy.model_dump(), prepared.logical_owner, prepared.transport_attempt,
                   [exe.path, exe.sha256, exe.identity], prepared.codex_layer, prepared.codex_fixture_schema])


def _compact_fixture_private_denies(layer, policy, catalog):
    # The outer config/catalog read-only mounts remain exact. Codex's native
    # bubblewrap orders explicit deny masks parent-first; the directory hides
    # both files and is already remounted read-only before a child mask runs.
    # Emit the equivalent ancestor alone only for this exact private geometry.
    filesystem = layer['permissions']['aa2-invocation']['filesystem']
    private = catalog.parent
    key = str(private)
    parents = [row for row in policy.mounts if row.target == key]
    if (catalog.name != 'bundled-model.json' or len(parents) != 1
            or (parents[0].source, parents[0].permission, parents[0].purpose) != (key, 'write', 'native_private')
            or filesystem.get(key) != 'deny'
            or any(access != 'deny' and Path(path).is_relative_to(private)
                   for path, access in filesystem.items())):
        raise PolicyViolation('Codex fixture needs an exact fully denied native private directory')
    files = {str(private / 'config.toml'), str(catalog)}
    mounted = {row.target for row in policy.mounts
               if row.purpose == 'native_settings' and row.permission == 'read' and row.source == row.target}
    if not files <= mounted or any(filesystem.get(path) != 'deny' for path in files):
        raise PolicyViolation('Codex fixture needs exact protected private settings and catalog mounts')
    try:
        with directory_fd(private) as parent:
            for path in files:
                with regular_file(parent, Path(path).name) as stream:
                    if os.fstat(stream.fileno()).st_nlink != 1:
                        raise ValueError('linked fixture input')
    except (OSError, ValueError) as exc:
        raise PolicyViolation('Codex fixture private inputs are missing, linked or changed') from exc
    for path in files:
        del filesystem[path]


def codex_fixture_config(prepared):
    """Return only the projected, credential-free loopback test configuration."""
    if (type(prepared) is not LocalNativeCompilation or prepared.codex_layer is None
            or prepared.policy.kind != 'codex' or prepared.policy.version != 2
            or not prepared.policy.skill_projection or prepared.codex_fixture_binding is None
            or prepared.codex_fixture_binding != _fixture_binding(prepared)):
        raise PolicyViolation('Codex fixture needs the original typed compilation and owner')
    layer = deepcopy(prepared.codex_layer)
    providers = layer.get('model_providers')
    provider = providers.get('aa2_fixture') if isinstance(providers, dict) else None
    transport = dict(name='AA2 offline fixture', wire_api='responses', requires_openai_auth=False,
                     supports_websockets=False, request_max_retries=0, stream_max_retries=0)
    try:
        endpoint = urlsplit(provider['base_url'])
        loopback = (endpoint.scheme == 'http' and endpoint.netloc == f'127.0.0.1:{endpoint.port}'
                    and bool(endpoint.port) and endpoint.path == '/v1' and not endpoint.query
                    and not endpoint.fragment)
        exact_provider = digest(provider) == digest({**transport, 'base_url': provider['base_url']})
    except (AttributeError, KeyError, TypeError, ValueError):
        loopback = exact_provider = False
    policy = prepared.policy
    if (layer.get('model_provider') != 'aa2_fixture' or not isinstance(providers, dict) or set(providers) != {'aa2_fixture'}
            or not loopback or not exact_provider or layer.get('mcp_servers')
            or not policy.model or not policy.effort or layer.get('model', policy.model) != policy.model
            or layer.get('model_reasoning_effort', policy.effort) != policy.effort):
        raise PolicyViolation('Codex fixture requires its exact account-free loopback selection')
    catalog = canonical_path(policy.native_identity.get('fixture_catalog', ''))
    _compact_fixture_private_denies(layer, policy, catalog)
    layer.update(model=policy.model, model_reasoning_effort=policy.effort, approval_policy='never',
                 model_catalog_json=str(catalog))
    # Native model metadata can require Code Mode and pick V2 even with the
    # simple feature toggles off. Preserve the exact standalone host, without
    # fallback, and suppress the native V2 handlers rather than only their flag.
    layer['features'] = code_mode_features(layer['features'])
    return layer


def codex_fixture_launch(prepared, *, cwd, schema, output, cli_environment, logical_owner, role,
                         transport_attempt, prior_thread=None, prior_binding=None):
    """Construct exact local-only argv; only the synthetic test launcher may consume it."""
    settings = codex_fixture_config(prepared)
    policy = prepared.policy
    if ((logical_owner, role, transport_attempt) != (prepared.logical_owner, policy.role, prepared.transport_attempt)
            or logical_owner != policy.authorization_ref or digest(cli_environment) != policy.cli_environment_hash
            or set(cli_environment) - {'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'GIT_CONFIG_NOSYSTEM',
                                       'GIT_CONFIG_GLOBAL', 'CODEX_HOME'}):
        raise PolicyViolation('Codex fixture owner, role, attempt or private environment changed')
    cwd, schema, output = (canonical_path(str(path)) for path in (cwd, schema, output))
    projected = {(row.purpose, row.permission, row.target): row for row in policy.mounts}
    permission = 'write' if role == 'author' else 'read'
    sources = [row for row in policy.mounts if row.purpose == 'source']
    if (len(sources) != 1 or sources[0].source != str(cwd) or sources[0].target != str(cwd)
            or sources[0].permission != permission
            or settings['default_permissions'] != 'aa2-invocation'
            or settings['permissions']['aa2-invocation']['filesystem'].get(str(cwd)) != permission):
        raise PolicyViolation('Codex fixture named profile differs from the exact role and source')
    material = projected.get(('material', 'read', str(schema)))
    if (material is None or not any(
            kind == 'output' and access == 'write' and output.is_relative_to(target)
            and output != Path(target) for kind, access, target in projected)):
        raise PolicyViolation('Codex fixture schema and output must have exact private projections')

    try:
        private_home = canonical_path(cli_environment['CODEX_HOME'])
        config = projected[('native_settings', 'read', str(private_home / 'config.toml'))]
        catalog = private_home / 'bundled-model.json'
        if (str(catalog) != settings['model_catalog_json']
                or not policy.native_identity.get('fixture_catalog_sha256')):
            raise ValueError
        catalog_raw = native_input_bytes(Path(projected[('native_settings', 'read', str(catalog))].source))
        catalog_row, = json.loads(catalog_raw)['models']
        if (digest(catalog_raw) != policy.native_identity['fixture_catalog_sha256']
                or not isinstance(catalog_row, dict) or catalog_row.get('slug') != policy.model
                or catalog_row.get('tool_mode') != 'code_mode_only'
                or catalog_row.get('apply_patch_tool_type') != 'freeform'):
            raise PolicyViolation('Codex fixture selected Code Mode catalog drifted or lacks the required tools')
        if digest(json.loads(native_input_bytes(Path(material.source)))) != prepared.codex_fixture_schema:
            raise PolicyViolation('Codex fixture output schema changed from its exact owner')
        raw = native_input_bytes(Path(config.source))
        if digest(tomllib.loads(raw.decode())) != digest(settings):
            raise ValueError
    except (ConfigurationError, KeyError, TypeError, ValueError, OSError) as exc:
        raise PolicyViolation('Codex fixture projected configuration missing, malformed or changed') from exc
    exe = ExecutableObservation.read(prepared.executable.path)
    if exe != prepared.executable:
        raise PolicyViolation('Codex fixture executable changed after compilation')
    host_path = Path(exe.path).with_name('codex-code-mode-host')
    host_mount = projected.get(('runtime', 'read', str(host_path)))
    if (host_mount is None or host_mount.source != str(host_path)
            or policy.native_identity.get('code_mode_host') != str(host_path)
            or ExecutableObservation.read(host_path).sha256 != policy.native_identity.get('code_mode_host_sha256')):
        raise PolicyViolation('Codex fixture needs its exact observed Code Mode host')

    config_sha = digest(raw)
    binding = digest([prepared.codex_fixture_binding, config_sha, [str(cwd), str(schema), str(output)]])
    args = _codex_exec_args(exe.path, cwd, schema, output)
    if prior_thread is not None or prior_binding is not None:
        try:
            if prior_binding != binding or str(UUID(prior_thread)) != prior_thread:
                raise ValueError
        except (AttributeError, TypeError, ValueError) as exc:
            raise PolicyViolation('Codex fixture resume needs its original frozen launch binding') from exc
        args += ['resume', prior_thread]
    return CodexFixtureLaunch(tuple(args + ['-']), config_sha, binding)


def _codex_exec_args(executable, cwd, schema, output):
    return [executable, 'exec', '--skip-git-repo-check', '-C', str(cwd), '--json',
            '--output-schema', str(schema), '-o', str(output)]


@dataclass(frozen=True)
class CodexReviewPreparation:
    """A non-executable result, not a native observation or launch capability."""

    binding: str
    status: str = field(default='not_dispatched', init=False)
    reason: str = field(default='codex_readonly_transport_unavailable', init=False)


def prepare_codex_review(router, context, schema, workspace, run, operation, *, access, policy,
                         transport_attempt, native_settings, cli_environment, tool_environment,
                         private_backing, controller_state, forbidden=()):
    """Prepare one first ordinary isolated Codex review without admitting a turn.

    The caller must already own the invocation inputs. This does not enroll,
    start AA2, stage invocation I/O, reserve an attempt, or return a runnable command.
    """
    from .codex_local_status import _approved_executable
    from .provider_login_readiness import LoginState, observe_dedicated_file

    store = router.store
    policy_ref = store.get(run, 'skills/policy')

    def current_owner():
        return ordinary_owner(router, 'review', context, schema, workspace, run, operation,
                              True, access, policy_ref)

    owner = current_owner()
    cfg = router.config.load()
    if (not owner or owner['kind'] != 'codex' or not cfg.retired_dedicated_login
            or not isinstance(policy, ProviderInvocationPolicy)
            or (policy.version, policy.role, policy.kind, policy.authorization_ref) !=
               (2, 'read_only', 'codex', digest(owner))
            or policy.tools or type(transport_attempt) is not str
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', transport_attempt)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', run)):
        raise PolicyViolation('Codex review plan needs the exact first ordinary isolated reviewer')
    if (type(native_settings) is not dict or set(native_settings) != {'approval_policy', 'features'}
            or native_settings['approval_policy'] != 'never' or type(native_settings['features']) is not dict
            or set(native_settings['features']) != {'plugins'} or native_settings['features']['plugins'] is not False):
        raise PolicyViolation('Codex review plan does not accept native route, authentication or tool overrides')

    provider = owner['provider']

    def require_unused():
        if any(store.get(run, key) is not None for key in (
                f'invocation/{operation}', f'provider-result/{operation}', f'infra/{operation}/{provider}')):
            raise PolicyViolation('Codex review plan does not retry or resume a prior native attempt')

    require_unused()
    controller_state = require_controller_backing_state(controller_state, store.root)
    forbidden = tuple(forbidden)
    private, _ = prepare_invocation_backing(
        private_backing, policy, state=store.root, workspace=workspace, transport_attempt=transport_attempt,
        cli_environment=cli_environment, tool_environment=tool_environment, forbidden=forbidden,
        controller_state=controller_state)
    selected = Path(private.source)
    if observe_dedicated_file(selected, 'auth.json') is not LoginState.PRESENT_UNVALIDATED:
        raise PolicyViolation('Codex review plan needs the protected dedicated file metadata')
    executable = _approved_executable(controller_state, cfg.providers[provider].binary, store.root)
    if executable is None:
        raise PolicyViolation('Codex review plan needs the trusted selected executable')
    runtime = [row for row in policy.mounts if Path(executable.path).is_relative_to(row.target)]
    if (len(runtime) != 1 or runtime[0].source != executable.path or runtime[0].target != executable.path
            or runtime[0].permission != 'read' or runtime[0].purpose not in {'runtime', 'system'}):
        raise PolicyViolation('Codex review plan needs the exact trusted executable projection')

    def companions():
        return packaged_bwrap(executable), packaged_code_mode_host(executable)

    images = companions()
    registry = registry_mount()
    trusted_paths = tuple(Path(image.path) for image in images)
    protected = (*trusted_paths, Path(registry[-1]),
                 *(Path(directory) / 'bwrap' for directory in cli_environment['PATH'].split(os.pathsep)))

    def overlaps(path, roots):
        return any(path.is_relative_to(root) or root.is_relative_to(path) for root in roots)

    # Do not allow a caller's parent mount, alternate PATH helper, or
    # writable registry backing to replace these exact runtime inputs.
    if (any(overlaps(Path(row.target), protected) or overlaps(Path(row.source), trusted_paths)
            for row in policy.mounts)
            or any(overlaps(Path(target), protected) for target in policy.runtime_links)):
        raise PolicyViolation('Codex review runtime overlaps a caller-projected input')
    runtime_mounts = [ProviderMount(source=image.path, target=image.path, permission='read', purpose='runtime')
                      for image in images]
    policy = policy.model_copy(update={'mounts': [*policy.mounts, *runtime_mounts]})

    # Use only the existing controller staging layout, not caller-picked I/O,
    # and check its exact schema before the compiler builds the skill projection.
    attempt_dir = canonical_path(str(store.root / 'attempts' / run / transport_attempt))
    schema_file, out = attempt_dir / 'schema.json', canonical_path(str(attempt_dir / 'out'))
    output = out / 'result.json'
    if (ProviderMount(source=str(schema_file), target=str(schema_file), permission='read',
                      purpose='material') not in policy.mounts
            or [row for row in policy.mounts if row.purpose == 'output'] != [
                ProviderMount(source=str(out), target=str(out), permission='write', purpose='output')]):
        raise PolicyViolation('Codex review plan needs its exact staged schema and private output')

    def schema_bytes():
        expected = (json.dumps(strict_schema(schema), ensure_ascii=True, indent=2) + '\n').encode()
        try:
            canonical_path(str(schema_file))
            if (not out.is_dir() or output.exists() or output.is_symlink()
                    or native_input_bytes(schema_file) != expected):
                raise ValueError
        except (ConfigurationError, ValueError, OSError) as exc:
            raise PolicyViolation('Codex review plan needs the unchanged schema and an empty output slot') from exc
        return expected

    schema_hash = digest(schema_bytes())
    prepared = compile_local(router, 'review', context, schema, workspace, run, operation,
        fresh=True, access=access, policy=policy, cwd=workspace, transport_attempt=transport_attempt,
        native_settings=native_settings, cli_environment=cli_environment, tool_environment=tool_environment,
        forbidden=forbidden, private_backing=private_backing, controller_state=controller_state)
    if (prepared.executable != executable or current_owner() != owner
            or not router.config.load().retired_dedicated_login
            or _approved_executable(controller_state, executable.path, store.root) != executable
            or observe_dedicated_file(selected, 'auth.json') is not LoginState.PRESENT_UNVALIDATED):
        raise PolicyViolation('Codex review plan owner, executable or backing changed after preparation')
    require_unused()
    schema_bytes()

    # Keep a non-executable commitment to the exact first-party account
    # recipe. Effective native settings and terminal isolation are unobserved.
    argv = [*_codex_exec_args(executable.path, workspace, schema_file, output), '-']
    offline_kernel = router.sandbox.prepare_offline_backed_projection(
        argv, workspace, cli_environment, prepared, controller_state=controller_state, forbidden=forbidden)
    offline_kernel = with_registry_mount(offline_kernel, argv, workspace, registry)
    if companions() != images or registry_mount() != registry:
        raise PolicyViolation('Codex review runtime changed during preparation')
    layer = {**prepared.codex_layer, 'model': policy.model, 'model_reasoning_effort': policy.effort,
             'model_provider': 'openai', 'forced_login_method': 'chatgpt'}
    features = {key: value for key, value in layer['features'].items() if key != 'multi_agent'}
    layer.update(features=code_mode_features(features), agents={'enabled': False})
    # Include independent observations, not only path strings in the policy.
    # The no-network scaffold validates actual mount geometry, but is sealed
    # only here: callers receive neither an argv nor launch authority.
    runtime_inputs = [[image.path, image.sha256, image.identity] for image in images]
    return CodexReviewPreparation(digest(['codex-first-ordinary-review-v2', prepared.controller_binding,
                                         schema_hash, layer, argv, runtime_inputs, offline_kernel]))


def compile_local(router, stage, context, schema, workspace, run, operation, *, fresh, access,
                  policy, cwd, transport_attempt, native_settings, cli_environment,
                  tool_environment, forbidden=(), private_backing=None, controller_state=None, isolated_codex=False):
    """Compile verified local structure; native identity is a declared input only.

    There is deliberately no capability/observation producer or spawn here.
    The current ordinary router must continue to refuse until an independent
    authority supplies applicable, verified native evidence.
    """
    store = router.store
    forbidden = tuple(forbidden)
    policy_ref = store.get(run, 'skills/policy')
    from .codex_ordinary_scope import active
    from .codex_project_scope import ProjectAction
    action = active(store.root) if isolated_codex else None
    first_project = type(action) is ProjectAction

    def owner_now():
        if first_project:
            action.require_call(router,run,operation,workspace,access)
            if (stage!=action.stage or not fresh or action.owner['request']!=digest([context,strict_schema(schema)])):
                raise PolicyViolation('First isolated Codex compile changed its owner request')
            return action.owner
        return ordinary_owner(router, stage, context, schema, workspace, run, operation, fresh, access, policy_ref)

    owner = owner_now()
    if (not owner or not isinstance(policy, ProviderInvocationPolicy) or not transport_attempt
            or policy.version != 2 or policy.skill_projection is not None
            or any(row.purpose.startswith('skill_') for row in policy.mounts)):
        raise PolicyViolation('Local native compilation needs its normal owner and unprojected v2 policy')
    if isolated_codex and (private_backing is not None or owner['kind']!='codex'
            or not first_project and (owner['role'],owner['stage'])!=('read_only','review')
            or not router.config.load().retired_dedicated_login):
        raise PolicyViolation('Only the ordinary isolated Codex reviewer may use this selection')
    owner_hash = digest(owner)
    fields = {name: owner[name] for name in ('stage', 'run', 'operation', 'role', 'attempt', 'provider', 'kind')}
    fields.update(purpose=access.purpose, access_hash=owner['access'], authorization_ref=owner_hash)

    dedicated_keyring = ADDRESS in cli_environment or bool(MARKERS.intersection(policy.native_identity))
    if (INVOCATION_BACKING in policy.native_identity or (dedicated_keyring and private_backing is not None)
            or (controller_state is not None and private_backing is None)):
        raise PolicyViolation('Local native private scope needs one controller-owned binding')
    if dedicated_keyring:
        require_keyring(policy, cli_environment)

    def selection():
        # Neither the dedicated AGY route nor a backed preparation may inspect
        # or fingerprint legacy native inputs. The controller supplies settings.
        if private_backing is not None or isolated_codex:
            selected = router.config.resolve(stage, owner['provider'], isolated_native=True)
        elif policy.kind == 'antigravity':
            selected = router.config.resolve(stage, owner['provider'])
        else:
            selected = router._legacy_effective(stage, owner['provider'])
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
    def private_selection():
        return prepare_invocation_backing(private_backing, policy, state=store.root, workspace=workspace,
            transport_attempt=transport_attempt, cli_environment=cli_environment,
            tool_environment=tool_environment, forbidden=forbidden, controller_state=controller_state)

    base_mounts = list(policy.mounts)
    native_identity = dict(policy.native_identity)
    if private_backing is not None:
        if effective.get('args') or effective.get('native_profile'):
            raise PolicyViolation('Local native private scope cannot substitute selected native overrides')
        private_mount, scope_hash = private_selection()
        base_mounts.append(private_mount)
        native_identity[INVOCATION_BACKING] = scope_hash

    candidates = CandidateWorkspace(store, ResourceManager(store, router.config.load().cleanup))
    receipt = prepare_projection(candidates, access)
    projection = candidates.artifacts.json(receipt)
    value = policy.model_copy(update={'skill_projection': receipt,
        'native_identity': native_identity,
        'mounts': [*base_mounts, *[ProviderMount.model_validate(row) for row in projection['mounts']]]})
    verified = require_projection(candidates, value, workspace, cwd=cwd)
    validate_mounts(value.mounts, role=owner['role'], source=workspace, forbidden=forbidden, skill_mounts=verified)

    transport = router.transports.get(value.kind)
    codex_layer = agy_arguments = None
    if value.kind == 'codex' and type(transport) is CodexTransport:
        codex_layer = transport.policy_layer(native_settings, value, tool_environment)
        if private_backing is not None:
            # Match the owner-only enrollment recipe; never consult a daily keyring.
            codex_layer[CODEX_AUTH_STORE_KEY] = CODEX_AUTH_STORE
    elif value.kind == 'antigravity' and type(transport) is AntigravityTransport:
        agy_arguments = transport.policy_arguments(effective, native_settings, value,
            sandboxed_reviewer=dedicated_keyring and owner['role'] == 'read_only')
    else:
        raise PolicyViolation('Local native compilation has no exact selected adapter')
    current, current_effective = selection()
    if (owner_now() != owner or current != selected
            or (private_backing is not None and (current_effective.get('args') or current_effective.get('native_profile')
                                                 or private_selection() != (private_mount, scope_hash)))
            or ExecutableObservation.read(current_effective.get('binary')) != executable):
        raise PolicyViolation('Local native compilation owner, provider or executable changed before use')
    require_projection(candidates, value, workspace, cwd=cwd)
    if dedicated_keyring:
        require_keyring(value, cli_environment)
    prepared = LocalNativeCompilation(value, owner_hash, transport_attempt, executable, codex_layer, agy_arguments)
    if controller_state is not None:
        prepared = replace(prepared, controller_backing=(store.root, controller_state, private_backing))
        prepared = replace(prepared, controller_binding=_controller_binding(prepared))
    if dedicated_keyring:
        prepared = replace(prepared, agy_schema=digest(strict_schema(schema)))
        prepared = replace(prepared, agy_preparation=_agy_preparation(prepared))
    # The protected fixture cannot silently omit selection overrides or replace
    # an inherited explicit Code Mode denial. This does not admit any launch.
    if (private_backing is None and codex_layer is not None and native_settings.get('model_provider') == 'aa2_fixture'
            and isinstance(transport_attempt, str) and not effective.get('args')
            and not effective.get('native_profile')
            and all(native_settings.get('features', {}).get(key) is not False
                    for key in ('code_mode', 'code_mode_host'))):
        prepared = replace(prepared, codex_fixture_schema=digest(strict_schema(schema)))
        prepared = replace(prepared, codex_fixture_binding=_fixture_binding(prepared))
    return prepared
