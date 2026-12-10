"""Controller-owned provider policy and capability admission.

Outer projection is not proof of native tool isolation. In particular the CLI
needs private inputs and transport networking; only separately observed native
capabilities may authorize tools inside that domain. No receipt is synthesized
from an exit code or a model's report.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Literal

from pydantic import Field

from .errors import ControllerContractError, PolicyViolation
from .models import Record
from .util import digest

READ_PURPOSES = {
    'coverage_review': {'coverage_review'},
    'review': {'visual_comparison', 'protection_review', 'prototype_review', 'coverage_review', 'design_review',
               'plan_review', 'implementation_review', 'research_review', 'preview_review'},
    'design': {'design_questions', 'architecture_reassessment'},
    'material_probe': {'material_probe'},
    'recovery_diagnosis': {'diagnosis'},
    'decision': {'decision'},
    'verify': {'final_review'},
}
PROOFS = frozenset({'outer_projection', 'native_settings', 'source_access', 'direct_file_tools',
    'command_sandbox', 'descendants', 'private_inputs', 'tool_environment', 'tool_network',
    'host_sockets', 'disabled_extensions', 'dynamic_configuration', 'explicit_denials', 'cleanup'})
SKILL_PROOFS = frozenset({'skill_discovery_closure', 'skill_frozen_inputs', 'skill_source_entries',
                        'skill_native_constraint_intersection', 'skill_no_promotion'})
TERMINAL_PRIVATE_OBSERVATIONS = frozenset({
    'client_private_read', 'terminal_project_read', 'terminal_private_read_denied',
    'terminal_descendant_private_read_denied',
})


class ProviderMount(Record):
    source: str
    target: str
    permission: Literal['read', 'write']
    purpose: Literal['source', 'public_git', 'material', 'runtime', 'system', 'scratch',
                     'native_private', 'native_settings', 'output', 'skill_snapshot', 'skill_anchor', 'skill_source']


class ProviderInvocationPolicy(Record):
    version: Literal[1, 2] = 1
    role: Literal['author', 'read_only']
    stage: str
    purpose: str
    run: str
    operation: str
    attempt: str
    access_hash: str
    provider: str
    kind: Literal['codex', 'antigravity']
    model: str
    effort: str
    # Base identity remains distinct from permission identity for corrections.
    base_config: str
    native_identity: dict[str, str]
    mounts: list[ProviderMount]
    runtime_links: dict[str, str] = Field(default_factory=dict)
    cli_environment_hash: str
    tool_environment_hash: str
    tools: list[str]
    tool_network: Literal['disabled'] = 'disabled'
    backend: str
    constraints_hash: str
    authorization_ref: str
    skill_projection: dict | None = None


class CapabilityReceipt(Record):
    version: Literal[1] = 1
    policy_hash: str
    roles: list[Literal['author', 'read_only']]
    observations: dict[str, Literal['passed', 'failed', 'not_run', 'unknown']]
    evidence: dict[str, dict] = Field(default_factory=dict)
    cleanup: Literal['cleaned', 'unknown', 'failed']
    # A controlled script cannot qualify the installed native provider.
    provider_observed: bool = False

    def require(self, policy: ProviderInvocationPolicy):
        required = PROOFS | SKILL_PROOFS if policy.version == 2 else PROOFS
        if (self.policy_hash != digest(policy.model_dump()) or policy.role not in self.roles
                or not self.provider_observed or self.cleanup != 'cleaned'
                or set(self.observations) != required or set(self.evidence) != required
                or any(self.observations[name] != 'passed' or not self.evidence[name] for name in required)):
            raise PolicyViolation('Provider capability unavailable or changed; preserve observations without dispatch')


    def require_terminal_binding(self, policy, argv, transport_attempt):
        # Binding only. Artifact names or hashes in a receipt are not authority
        # or proof that a native observer ran. The managed launch gate still
        # requires an independent trusted producer before any v2 dispatch.
        private = [row.model_dump() for row in policy.mounts
                   if row.purpose in {'native_private', 'native_settings'}]
        if (type(transport_attempt) is not str or not transport_attempt or not private
                or type(argv) not in (list, tuple) or not argv or any(type(arg) is not str for arg in argv)):
            raise PolicyViolation('Native terminal isolation needs its exact private projection and invocation')
        terminal = self.evidence.get('private_inputs', {}).get('terminal')
        expected = {'policy': digest(policy.model_dump()), 'argv': digest(list(argv)),
                    'attempt': policy.attempt, 'transport_attempt': transport_attempt,
                    'role': policy.role, 'provider': policy.provider,
                    'private_projection': digest(private), 'tool_environment': policy.tool_environment_hash}
        if (type(terminal) is not dict or set(terminal) != {'binding', 'artifacts'}
                or terminal['binding'] != expected or type(terminal['artifacts']) is not dict
                or set(terminal['artifacts']) != TERMINAL_PRIVATE_OBSERVATIONS
                or any(type(value) is not str or re.fullmatch(r'[0-9a-f]{64}', value) is None
                       for value in terminal['artifacts'].values())):
            raise PolicyViolation('Native terminal isolation observations are absent, incomplete or mismatched')


def invocation_role(stage, access, candidates, *, run, operation, attempt):
    """A writer lease is necessary but cannot turn an unregistered use into authoring."""
    if access is None:
        raise PolicyViolation('Provider policy requires an explicit registered workspace access')
    if access.mode == 'candidate_write':
        from .authoring import AUTHOR_SCHEMAS
        data = candidates.record(access.candidate)
        spec = data['spec']
        if ((stage, access.purpose) not in AUTHOR_SCHEMAS or spec['stage'] != stage
                or spec['purpose'] != access.purpose or spec['run'] != run
                or operation != spec['operation'] + '/workspace/' + str(spec['generation'])
                or data['status'] != 'WRITING' or data['writer']['lease'] != access.lease
                or data['writer']['attempt'] != attempt or data['input_seal'] != access.input_seal):
            raise PolicyViolation('Provider author policy does not match the exact registered writer')
        candidates.verify_seal(access.candidate, access.input_seal)
        return 'author'
    from .authoring import AUTHOR_SCHEMAS
    correction = access.purpose == 'metadata_correction' and stage in {key[0] for key in AUTHOR_SCHEMAS}
    if not correction and access.purpose not in READ_PURPOSES.get(stage, set()):
        raise ControllerContractError("read_only_role_registration")
    if access.lease:
        raise PolicyViolation('Read-only provider policy cannot inherit a writer lease')
    if access.candidate:
        if access.candidate.run != run or access.input_seal != access.candidate.seal:
            raise PolicyViolation('Read-only provider policy lost its candidate source binding')
        if correction and candidates.record(access.candidate)['spec']['stage'] != stage:
            raise PolicyViolation('Metadata correction must retain the original author stage')
        candidates.verify_seal(access.candidate, access.input_seal)
    elif correction:
        raise PolicyViolation('Metadata correction requires its exact original candidate')
    return 'read_only'


def canonical_path(value):
    path = Path(value)
    if (not path.is_absolute() or str(path) != value or '..' in path.parts
            or path.absolute() != path.resolve()):
        raise PolicyViolation('Provider projection paths must be absolute and free of aliases')
    return path


def validate_mounts(mounts, *, role, source, forbidden=(), skill_mounts=(), normal_resolver=False):
    """Validate final mounts, including intentional read-only child overlays."""
    source = canonical_path(str(source))
    prohibited = [canonical_path(str(p)) for p in forbidden]
    roots = []
    business = []
    selected = [row.model_dump() for row in mounts if row.purpose.startswith('skill_')]
    if selected != list(skill_mounts):
        raise PolicyViolation('Skill mounts require the exact verified controller projection')
    for row in mounts:
        resolver_alias = False
        if normal_resolver and row.target == "/etc/resolv.conf":
            from .ordinary_native_runtime import is_linux_resolver_mount
            resolver_alias = is_linux_resolver_mount(row)
        backing = canonical_path(row.source)
        target = Path(row.target) if resolver_alias else canonical_path(row.target)
        if backing in set(map(Path, ('/', '/home', '/tmp', '/var', '/etc', '/opt', '/usr', '/usr/local', '/root'))):
            raise PolicyViolation('Provider projection cannot expose a broad host directory')
        if target == Path('/') or any(target == p or target.is_relative_to(p)
                for p in map(Path, ('/proc', '/dev', '/sys', '/run', '/mnt'))):
            raise PolicyViolation('Provider projection cannot expose a host root or interface')
        if target.is_relative_to('/aa2-skill-data') and row.purpose != 'skill_source':
            raise PolicyViolation('Skill data namespace permits only exact registered entries')
        if any(backing == p or backing.is_relative_to(p) or p.is_relative_to(backing) for p in prohibited):
            raise PolicyViolation('Provider projection overlaps a protected input')
        if (source.is_relative_to(backing) and backing != source
                or backing.is_relative_to(source) and target != backing and row.purpose != 'skill_source'):
            raise PolicyViolation('Provider source aliases require exact skill source authority')
        info = backing.stat()
        if (not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
            raise PolicyViolation('Provider projection must use unlinked regular inputs')
        if row.purpose == 'source':
            business.append(row)
            if backing != source or target != source or row.permission != ('write' if role == 'author' else 'read'):
                raise PolicyViolation('Provider source mount differs from its role or candidate')
        elif row.permission == 'write' and row.purpose not in {'scratch', 'native_private', 'output', 'skill_anchor', 'skill_source'}:
            raise PolicyViolation('Only source and invocation-private runtime may be writable')
        if row.purpose.startswith('skill_'):
            if row.permission == 'write' and role != 'author':
                raise PolicyViolation('Read-only roles cannot inherit writable skill entries')
            if row.purpose == 'skill_snapshot' and row.permission != 'read':
                raise PolicyViolation('Frozen skills must remain read-only')
            if row.purpose == 'skill_anchor' and (backing != target or not backing.is_relative_to(source)):
                raise PolicyViolation('Skill anchors must be exact candidate self-bindings')
            if row.purpose == 'skill_source' and (not backing.is_relative_to(source)
                    or target.parent != Path('/aa2-skill-data')):
                raise PolicyViolation('Skill source alias must name its exact candidate object')
        for previous, old in roots:
            if target == old:
                raise PolicyViolation('Duplicate provider mount destination')
            if target.is_relative_to(old):
                if previous.purpose == 'skill_snapshot':
                    raise PolicyViolation('A later mount cannot obscure a frozen skill tree')
                if (row.purpose not in {'skill_anchor', 'skill_snapshot'}
                        and (row.permission != 'read' or row.purpose not in {'public_git', 'native_settings', 'material'})):
                    raise PolicyViolation('Provider child mount could reopen a parent capability')
            elif old.is_relative_to(target):
                raise PolicyViolation('Provider parent mount could obscure a frozen child')
            prior_backing = Path(previous.source)
            if backing == prior_backing and target != old and row.purpose != 'skill_source':
                raise PolicyViolation('Provider input has multiple destination aliases')
        roots.append((row, target))
    if len(business) != 1:
        raise PolicyViolation('Provider projection requires exactly one source mount')
    return mounts


def invocation_environment(inherited, *, path, home, temporary, native=None):
    """Separate CLI transport inputs from the tool environment, never copy os.environ."""
    directories = [canonical_path(str(p)) for p in path]
    home, temporary = canonical_path(str(home)), canonical_path(str(temporary))
    if not directories or any(p == Path('/') or p.is_relative_to('/mnt') for p in directories):
        raise PolicyViolation('Provider PATH must contain only selected Linux tool directories')
    base = {'PATH': os.pathsep.join(map(str, directories)), 'HOME': str(home), 'TMPDIR': str(temporary),
            'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}
    # Do not silently remove a configured proxy and reconnect directly. Values
    # remain CLI-private and must be excluded by proven native tool filtering.
    cli = {**base, **{key: inherited[key] for key in (
        'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
        'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy') if key in inherited}}
    native = native or {}
    if set(native) - {'CODEX_HOME'}:
        raise PolicyViolation('Unregistered native transport environment input')
    cli.update(native)
    return cli, dict(base)
