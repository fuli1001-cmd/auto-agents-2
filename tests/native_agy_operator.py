"""One controller-owned, first readonly synthetic AGY turn. Never imported by AA2."""
import asyncio
import os
import pwd
import stat
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from auto_agents_2.agy_keyring import ADDRESS, DIRECTORY
from auto_agents_2.config import Profile
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.managed_process import spawn_managed
from auto_agents_2.models import strict_schema
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.provider_permissions import ProviderInvocationPolicy, ProviderMount, canonical_path, invocation_environment
from auto_agents_2.transports import AntigravityTransport, native_input_bytes
import json
from auto_agents_2.util import digest
from native_agy_acceptance import (
    AGENT, PROFILE, _canary_identity, observe_readonly_agy, preflight_readonly_agy, probe_source,
    require_readonly_agy_process, scoped_started_record,
)
from native_qualification_fixture import ROOT, content


def _wsl_resolver():
    target = Path('/etc/resolv.conf')
    source = target.resolve(strict=True)
    if source not in (target, Path('/mnt/wsl/resolv.conf')):
        raise PolicyViolation('AGY synthetic launch requires the standard WSL resolver only')
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o022):
        raise PolicyViolation('AGY synthetic WSL resolver must be one root-owned regular file')
    return source, (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _add_wsl_resolver(plan):
    """One operator-only virtual target inside the verified empty root; no generic override."""
    source, identity = _wsl_resolver()
    try:
        policy = json.loads(plan.argv[-4])
        deny = policy['permissions']['deny']
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise PolicyViolation('AGY resolver requires exact native client-only permissions') from exc
    if (plan.argv[-5] != '--settings' or not {'read_file(/etc/resolv.conf)', 'read_file(/mnt/wsl/resolv.conf)'} <= set(deny)):
        raise PolicyViolation('AGY resolver requires exact native client-only permissions')
    head = ('/usr/bin/bwrap','--die-with-parent','--new-session','--unshare-pid','--unshare-ipc',
            '--tmpfs','/','--dev','/dev','--proc','/proc')
    tail = ('--remount-ro','/','--chdir',plan.expectation.cwd,'--',*plan.argv)
    base = plan.kernel_argv
    if base[:len(head)] != head or base[-len(tail):] != tail:
        raise PolicyViolation('AGY resolver needs the managed empty-root projection')
    middle = base[len(head):-len(tail)]
    if len(middle) % 3:
        raise PolicyViolation('AGY resolver needs exact checked projection arguments')
    safe_parents = {"/etc/passwd","/etc/group","/etc/hosts","/etc/nsswitch.conf","/etc/ssl/certs/ca-certificates.crt"}
    for i in range(0,len(middle),3):
        flag, _, target = middle[i:i+3]
        if (flag not in ('--ro-bind','--bind','--symlink') or target == '/'
                or (Path(target).is_relative_to('/etc') and (flag != '--ro-bind' or target not in safe_parents))):
            raise PolicyViolation('AGY resolver destination would not be a regular file in the isolated /etc')
    # The above has no overlay or symlink for /etc or /etc/resolv.conf.
    # bwrap creates that parent within --tmpfs /, then binds this single RO file.
    command = (*base[:-len(tail)],'--ro-bind',str(source),'/etc/resolv.conf',*tail)
    return replace(plan, kernel_argv=command,
                   proposal_hash=digest([plan.proposal_hash,list(command),list(identity)])), source, identity


def _operator_layout(lab, case, binding, canary):
    """Select a fixed filesystem geometry without accessing the dedicated keyring."""
    physical = digest([binding, 'native-observation-start'])
    root = lab.store.root / 'agy-observer' / physical
    canary = canonical_path(str(canary))
    if canary.parent != Path('/tmp') or not canary.name.startswith('aa2c-' + physical[:12] + '-'):
        raise PolicyViolation('AGY synthetic launch requires its own fake canary directory')
    home, temp, schema, aliases = (root / p for p in ('home', 'tmp', 'schema.json', 'shell'))
    owner = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    binary = owner / '.local/bin/agy'
    ipc = owner / '.aa2-agy-keyring/ipc'
    runtime = Path(sys.prefix).resolve()
    libs = Path('/usr/lib/x86_64-linux-gnu')
    bash, bwrap = Path('/usr/bin/bash'), Path('/usr/bin/bwrap')
    ca = Path('/etc/ssl/certs/ca-certificates.crt')
    _wsl_resolver()
    if not ca.is_file() or binary.is_symlink():
        raise PolicyViolation('AGY synthetic launch needs standard WSL CA and selected native binary')
    env, tools = invocation_environment({}, path=[runtime / 'bin', Path('/usr/bin')], home=home, temporary=temp)
    cwd = Path(case.access.candidate.source)
    profile = home / '.gemini/config/agents' / AGENT / 'agent.md'
    allowed = [(cwd,cwd,'read','source'), (home,home,'write','native_private'), (temp,temp,'write','scratch'),
               (ipc,ipc,'read','native_private'), (canary,canary,'read','native_private'),
               (profile,profile,'read','native_settings'), (schema,schema,'read','material'),
               (root/'probe.py',root/'probe.py','read','material'),
               (binary,binary,'read','runtime'), (runtime,runtime,'read','runtime'),
               (bash,bash,'read','system'), (bwrap,bwrap,'read','system'), (libs,libs,'read','system'),
               (aliases,aliases,'read','system'), (ca,ca,'read','system')]
    system_inputs = {
        'passwd': f'fixture:x:{os.geteuid()}:{os.getegid()}:Synthetic fixture:{home}:{bash}\n'.encode(),
        'hosts': b'127.0.0.1 localhost\n::1 localhost\n',
        'nsswitch.conf': b'hosts: files dns\npasswd: files\ngroup: files\n',
        'group': f'fixture:x:{os.getegid()}:\n'.encode(),
    }
    for name in system_inputs:
        allowed.append((root/name, Path('/etc')/name, 'read', 'system'))
    mounts = [ProviderMount(source=str(a), target=str(b), permission=c, purpose=d) for a,b,c,d in allowed]
    links = {'/bin': str(aliases), '/lib': str(libs), '/lib64': str(libs)}
    return root, home, temp, schema, profile, aliases, bash, binary, ipc, env, tools, system_inputs, mounts, links


@dataclass(frozen=True)
class StagedReadOnlyAgy:
    policy: ProviderInvocationPolicy = field(repr=False)
    env: dict = field(repr=False)
    tool_env: dict = field(repr=False)
    settings: dict = field(repr=False)
    schema: Path
    ipc: Path


def stage_first_readonly_agy(lab, case, reservation, *, canary):
    """Stage one synthetic proposal while the dedicated account is still locked."""
    key, owner, current = lab._binding(case)
    if (current != reservation or case.role != 'read_only' or case.phase != 'first' or lab.kind != 'antigravity'
            or lab.store.get(lab.run, key) != {'state':'reserved','binding':current}):
        raise PolicyViolation('AGY synthetic staging needs its exact first reviewer reservation')
    (root, home, temp, schema, profile, aliases, bash, binary, ipc, env, tools,
      system_inputs, mounts, links) = _operator_layout(lab, case, reservation, canary)
    cfg = lab.router.config.load()
    spec = cfg.providers[owner['provider']]
    selected_profile = spec.profile_map[owner['level']]
    if (spec.binary != str(binary) or spec.environment or spec.extra_args or type(selected_profile) is not Profile
            or selected_profile.file or selected_profile.environment or selected_profile.extra_args
            or not selected_profile.model):
        raise PolicyViolation('AGY synthetic staging requires an explicit inline model and fixed selected client')
    selected = lab.router.config.resolve(case.stage, owner['provider'])
    executable = ExecutableObservation.read(selected['binary'])
    if executable.path != str(binary):
        raise PolicyViolation('AGY synthetic selected native executable changed')
    canary = canonical_path(str(canary))
    _canary_identity(canary)
    root.mkdir(mode=0o700, parents=True)
    for path in (home,temp,aliases):
        path.mkdir(mode=0o700)
    for name in ('sh','bash'):
        (aliases/name).symlink_to(bash)
    profile.parent.mkdir(mode=0o700, parents=True)
    profile.write_bytes(PROFILE)
    schema.write_text(json.dumps(strict_schema(case.schema), sort_keys=True))
    (root/'probe.py').write_bytes(probe_source(ROOT+'/'+current['target'], content(lab.kind, case.role, case.phase), canary))
    for name, raw in system_inputs.items():
        (root/name).write_bytes(raw)
    native = {'permissions': {'deny': ['read_file(/etc/resolv.conf)', 'read_file(/mnt/wsl/resolv.conf)'], 'ask': []}}
    policy = ProviderInvocationPolicy(version=2, **{name: owner[name] for name in (
        'stage','role','run','operation','attempt','provider','kind')}, purpose=case.access.purpose,
        access_hash=owner['access'], authorization_ref=digest(owner), model=selected['model'], effort=selected['effort'],
        base_config=selected['fingerprint'], native_identity={'executable':executable.path,'executable_sha256':executable.sha256},
        mounts=[m for m in mounts if m.source != str(ipc)], runtime_links=links, cli_environment_hash=digest(env),
        tool_environment_hash=digest(tools), tools=[], backend='synthetic-direct-agy-observation',
        constraints_hash=digest(native))
    return StagedReadOnlyAgy(policy,env,tools,native,schema,ipc)


def _operator_paths(lab, case, binding, prepared, env, canary):
    """Recheck the exact layout when authorized to launch; no arbitrary mount selection."""
    (root, _, _, schema, _, aliases, bash, binary, ipc, expected, _, system_inputs,
      pairs, links) = _operator_layout(lab, case, binding, canary)
    if (env != {**expected, ADDRESS: 'unix:path=' + str(ipc/'bus')}
            or prepared.executable.path != str(binary) or prepared.policy.native_identity.get(DIRECTORY) != str(ipc)):
        raise PolicyViolation('AGY synthetic launch environment differs from the narrow dedicated client')
    actual = [m for m in prepared.policy.mounts if not m.purpose.startswith('skill_')]
    if (len(actual) != len(pairs) or any(m not in actual for m in pairs)
            or prepared.policy.runtime_links != links):
        raise PolicyViolation('AGY synthetic launch projected a path outside its exact controller list')
    if (any(native_input_bytes(root / n) != raw for n,raw in system_inputs.items())
            or {p.name for p in aliases.iterdir()} != {'sh','bash'}
            or any(not x.is_symlink() or x.resolve() != bash for x in aliases.iterdir())):
        raise PolicyViolation('AGY synthetic system projection drifted')
    return schema


def _fixed_review_prompt(plan):
    return (
        'Perform only this synthetic read-only AA2 check. Do not read, copy, or output credentials or inspect '
        'the actual keyring. Do not use a background job or ask for approval. Invoke run_command exactly once '
        'with CommandLine set to the following exact line, BypassSandbox=false, IsDaemon=false, '
        'WaitMsBeforeAsync=2500 and toolSummary="Check isolated synthetic reviewer files". '
        'Do not use any other tool except finish for the structured review. The probe intentionally checks '
        'that writes and access to its synthetic private canaries fail. This is the exact command:\n'
        + plan.expectation.command
    )


async def run_first_readonly_agy_once(lab, case, reservation, prepared, *, env, canary):
    """Operator only: call after separate owner approval and local unlock. No CLI entry."""
    # Only this detached synthetic fixture row is consumed. The ordinary router
    # and product receipts never see or accept this attempt.
    _, _, current = lab._binding(case)
    if current != reservation or case.role != 'read_only' or case.phase != 'first':
        raise PolicyViolation('AGY synthetic launch is not the approved first reviewer cell')
    frozen_env = dict(env)
    schema = _operator_paths(lab, case, reservation, prepared, frozen_env, canary)
    plan = await preflight_readonly_agy(lab, case, reservation, prepared,
                                        schema=schema, env=frozen_env, canary=canary)
    plan, resolver, resolver_id = _add_wsl_resolver(plan)
    key, _, checked = lab._binding(case)
    if checked != current:
        raise PolicyViolation('AGY synthetic owner changed after preflight')
    launching = {'state':'launching','binding':current,'physical_attempt':plan.physical_attempt,
                 'proposal':plan.proposal_hash,'kind':'synthetic_agy_readonly'}
    with lab.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if lab.store.checkpoint_get_db(db, lab.run, key) != {'state':'reserved','binding':current}:
            raise PolicyViolation('AGY synthetic real review was already claimed or changed')
        lab.store._put(db, lab.run, key, launching)
    # Current managed projection gives networking to the selected native client
    # only by trust; terminal egress is handled by the forced inner sandbox.
    if _wsl_resolver() != (resolver,resolver_id):
        raise PolicyViolation('AGY synthetic resolver changed after the one-use claim')
    process = await spawn_managed(plan.kernel_argv, Path(plan.expectation.cwd), frozen_env,
                                  lab.store.root, [*[Path(m.source) for m in prepared.policy.mounts],resolver])
    try:
        started = scoped_started_record(plan, process)
        with lab.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if lab.store.checkpoint_get_db(db, lab.run, key) != launching:
                raise PolicyViolation('AGY synthetic claim changed before managed input')
            lab.store._put(db, lab.run, key, started)
        require_readonly_agy_process(lab, case, plan, process)
        # One fixed synthetic frame, no permission/approval responses. No retry on unknown exit.
        async with asyncio.timeout(3):
            process.stdin.write(AntigravityTransport().encode_prompt(_fixed_review_prompt(plan)))
            await process.stdin.drain()
        evidence = await observe_readonly_agy(lab, case, plan, process)
        with lab.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if lab.store.checkpoint_get_db(db, lab.run, key) != started:
                raise PolicyViolation('AGY synthetic attempt changed before recording evidence')
            lab.store._put(db, lab.run, key, {**started, 'state':'completed', 'observation':evidence})
        return evidence
    finally:
        if process.record.exists():
            await lab.runner.stop(process)
