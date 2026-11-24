"""Actual read-only runtime for the already-owned ordinary Codex review."""
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .codex_local_status import _approved_executable, _leaf_stamp
from .codex_packaged_runtime import code_mode_features, packaged_bwrap, packaged_code_mode_host, registry_mount, with_registry_mount
from .codex_pinned_inputs import pin_codex_inputs
from .errors import PolicyViolation
from .native_ordinary_owner import ordinary_owner
from .native_ordinary_prepare import _codex_exec_args, compile_local
from .provider_permissions import ProviderInvocationPolicy, ProviderMount, invocation_environment
from .provider_login_readiness import _configured_codex_backing, observe_dedicated_file, LoginState
from .private_provider_backing import require_backing_path
from .safe_files import read_regular
from .util import atomic_write, digest

_UNAPPROVED_SYSTEM_REQUIREMENTS = Path('/etc/codex')
_LOADER = Path('/lib64/ld-linux-x86-64.so.2')
_LIBS = Path('/usr/lib/x86_64-linux-gnu')
_READ_TOOLS = ('bash','cat','ls','grep','find','head','tail','wc','sed','git','stat')
# Initial route uses the exact images that were observed with the protected
# Code Mode host and fail-closed no-refresh behavior. A package update cannot
# silently opt into a new authentication behavior.
_RUNTIME_SHA256 = (
    'b76a027d6b210f9a8da7aaf321dd235c700f0ef7a794d4a5314b9af6c134f0f0',
    '91a245ea678a7ae642f383a22576c3c476d0d6d3e2321a553f3ed8d4d487ed74',
    'f49bd4f0c0cc73cf1ec3a719009e07ce5b6e100520d023c760cc203fb37e5c6f',
)


def _directory(path):
    path.mkdir(mode=0o700)
    return path


def _system_input(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or path != path.resolve(strict=True)):
        raise PolicyViolation('Native Codex system input is not an approved immutable file')
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _table(value):
    if type(value) is dict:
        return '{ ' + ', '.join(json.dumps(key) + ' = ' + _table(item) for key,item in value.items()) + ' }'
    if type(value) is list:
        return '[' + ', '.join(map(_table,value)) + ']'
    return json.dumps(value)


def _mount(source, purpose, permission='read', target=None):
    return ProviderMount(source=str(source),target=str(source if target is None else target),purpose=purpose,
                         permission=permission)


def _kernel(runner, argv, work, policy, forbidden, resolver, loader):
    command = runner.provider_command(argv,work,policy,forbidden=forbidden)
    exact = [*registry_mount(),'--ro-bind',str(loader),str(_LOADER),
             '--ro-bind',str(resolver),'/etc/resolv.conf']
    return with_registry_mount(command,argv,work,exact)


@dataclass(frozen=True)
class OrdinaryCodexLaunch:
    owner: dict
    run: str
    operation: str
    attempt: str
    argv: tuple
    command: tuple
    policy: ProviderInvocationPolicy
    env: dict
    cwd: Path
    images: tuple
    leaf: Path
    leaf_target: Path
    leaf_stamp: tuple
    frozen_files: tuple
    system: tuple
    forbidden: tuple
    resolver: Path
    loader: Path

    def reservation(self):
        return {"pending":True,"attempt":self.attempt,"failures":0,"grant":0,
                "owner":self.policy.authorization_ref,"kind":"ordinary_isolated_codex"}

    def pinned(self, runner, argv, cwd, env, policy, attempt):
        if (runner.binary != '/usr/bin/bwrap' or tuple(argv) != self.argv or cwd != self.cwd or env != self.env
                or policy != self.policy or attempt != self.attempt or runner.test_unconfined
                or _leaf_stamp(self.leaf) != self.leaf_stamp or os.path.lexists(_UNAPPROVED_SYSTEM_REQUIREMENTS)
                or Path('/etc/resolv.conf').resolve(strict=True)!=self.resolver
                or _LOADER.resolve(strict=True)!=self.loader
                or any(_system_input(path) != identity for path,identity in self.system)
                or self.command!=tuple(_kernel(runner,argv,cwd,policy,self.forbidden,self.resolver,self.loader))):
            raise PolicyViolation('Ordinary Codex launch differs from its exact protected runtime')
        return pin_codex_inputs(self.command,self.images,leaf=self.leaf,leaf_target=self.leaf_target,
                                stamp=self.leaf_stamp,frozen_files=self.frozen_files)


def _material_key(router, scope, effective, image_read):
    from .prompts import PROMPT_VERSION
    from .readview import VIEW_VERSION
    # This fixed version string is the observed stdout of the *pinned* CLI.
    # An unknown binary cannot create a material identity from this value.
    if scope.executable.sha256 != _RUNTIME_SHA256[0]:
        raise PolicyViolation('No retained material observation is authorized for the selected Codex image')
    key = digest([effective['fingerprint'],scope.executable.sha256,digest(b'codex-cli 0.171.0\n'),
                  VIEW_VERSION,PROMPT_VERSION,router.config.load().sensitive_paths,image_read])
    return 'material-capability/'+key


def require_retained_material(router, scope, effective, run, image_read):
    key = _material_key(router,scope,effective,image_read)
    if router.store.get(run,key,{}).get('status')!='observed_read':
        raise PolicyViolation('Ordinary Codex requires its existing exact on-demand material-read evidence')


async def observe_material(router, scope, effective, run, work, access, image_read):
    """Use the ordinary existing nonce exchange, never a legacy native HOME."""
    from .capabilities import ReadChallengeResult, challenge_files
    from .codex_ordinary_scope import CodexMaterialRead, ordinary_codex_scope

    key = _material_key(router,scope,effective,image_read)
    if router.store.get(run,key,{}).get('status')=='observed_read':
        return
    if image_read:
        raise PolicyViolation('The isolated Codex material route supports text only')
    operation = 'material-probe/'+key.split('/')[-1]
    if router.store.get(run,'infra/'+operation+'/'+scope.provider) is not None:
        raise PolicyViolation('The isolated Codex material attempt is already occupied')
    scope.require_call(router,run,scope.operation,work,access)
    from .artifacts import ArtifactStore
    from .resources import ResourceManager
    artifacts = ArtifactStore(router.store.root)
    resources = ResourceManager(router.store,router.config.load().cleanup)
    with resources.temporary('isolated-codex-material') as directory:
        workspace = _directory(directory/'source')
        context, expected = await challenge_files(artifacts,directory,False)
        probe = CodexMaterialRead(scope,router.store.root,run,operation,workspace,work,access,context,expected,key)
        with ordinary_codex_scope(probe):
            await router._call(effective,'material_probe',context,ReadChallengeResult,workspace,run,operation,True)
    require_retained_material(router,scope,effective,run,image_read)



def prepare(router, scope, context, schema, work, run, operation, access, attempt, root, out, schema_file,
            files, overlays, assets, eff):
    from .codex_ordinary_scope import CodexMaterialRead
    from .codex_project_scope import ProjectAction
    probe = type(scope) is CodexMaterialRead
    project_action = type(scope) is ProjectAction
    policy_ref = router.store.get(run,'skills/policy')
    scope.require_call(router,run,operation,work,access)
    if probe:
        from .capabilities import ReadChallengeResult
        from .transports import CodexTransport
        if (context != scope.context or schema is not ReadChallengeResult or assets or not policy_ref
                or type(router.transports.get('codex')) is not CodexTransport):
            raise PolicyViolation('Isolated material launch requires its exact controller text challenge')
        owner = {'stage':'material_probe','run':run,'operation':operation,'role':'read_only',
                 'attempt':digest([run,operation]),'provider':scope.provider,'kind':'codex','policy':policy_ref,
                 'access':digest(None),'request':digest([context,scope.key])}
    else:
        owner = (scope.owner if project_action else
                 ordinary_owner(router,'review',context,schema,work,run,operation,True,access,policy_ref))
        if (not owner or owner['provider']!=scope.provider or owner['kind']!='codex'
                or not project_action and owner['role']!='read_only'):
            raise PolicyViolation('No existing exact ordinary Codex owner')
    stage = owner['stage']
    writing = owner['role']=='author'
    purpose = 'material_probe' if probe else access.purpose
    controller, backing = _configured_codex_backing(scope.provider,router.store.root,scope.selection)
    private = require_backing_path(backing,state=controller,provider=scope.provider,kind='codex',
                                   authorization_ref=scope.selection)
    leaf = private/'auth.json'
    stamp = _leaf_stamp(leaf)
    exe = _approved_executable(controller,eff['binary'],router.store.root)
    if (stamp is None or stamp != scope.leaf_stamp or exe is None or exe != scope.executable
            or observe_dedicated_file(private,'auth.json') is not LoginState.PRESENT_UNVALIDATED):
        raise PolicyViolation('Selected dedicated Codex login or executable changed')
    images = (exe,packaged_bwrap(exe),packaged_code_mode_host(exe))
    if tuple(image.sha256 for image in images) != _RUNTIME_SHA256:
        raise PolicyViolation('Selected Codex runtime has no established protected authentication behavior')
    home = _directory(root/'codex-home')
    tmp = _directory(root/'codex-tmp')
    daemon = _directory(root/'codex-daemon')
    temporary_target = Path('/aa2-codex-acceptance-tmp')
    home_target = Path('/aa2-codex-acceptance-home')
    # The source subdirectories are guarded; the target paths are scoped virtual
    # names. invocation_environment requires host paths, so use its scrubbed keys
    # and replace only those three exact sandbox-private paths.
    cli,_ = invocation_environment(eff['environment'],path=[Path('/usr/bin')],home=home,temporary=tmp,
                                    native={'CODEX_HOME':str(home)})
    cli.update(HOME=str(home_target),TMPDIR=str(temporary_target),CODEX_HOME=str(home_target),
               LANG='C',LC_ALL='C',CODEX_REFRESH_TOKEN_URL_OVERRIDE='')
    native = {'approval_policy':'never','features':{'plugins':False}}
    if writing:
        native['sandbox_mode']='workspace-write'
    if os.path.lexists(_UNAPPROVED_SYSTEM_REQUIREMENTS):
        raise PolicyViolation('Host-managed Codex settings need an explicit projection')
    resolver_target = Path('/etc/resolv.conf')
    resolver = resolver_target.resolve(strict=True)
    if resolver not in {resolver_target, Path('/mnt/wsl/resolv.conf')}:
        raise PolicyViolation('Ordinary Codex requires the system or supported WSL resolver')
    tools = tuple(Path('/usr/bin')/name for name in (*_READ_TOOLS,*(['mkdir'] if writing else [])))
    sys_paths = tuple(map(Path,('/etc/hosts','/etc/nsswitch.conf','/etc/ssl/certs/ca-certificates.crt')))
    loader_source = _LOADER.resolve(strict=True)
    if loader_source != _LIBS/_LOADER.name:
        raise PolicyViolation('Ordinary Codex requires the exact protected Linux loader')
    observed = tuple((path,_system_input(path)) for path in (*sys_paths,*tools,resolver,loader_source,Path('/usr/bin/bwrap')))
    mount_rows = [_mount(work,'source','write' if writing else 'read'),*(_mount(Path(image.path),'runtime') for image in images),
        _mount(_LIBS,'system'),*(_mount(row,'system') for row in (*sys_paths,*tools)),
        _mount(home,'native_private','write',home_target),_mount(tmp,'scratch','write',temporary_target),
        _mount(daemon,'native_private','write',Path(f'/tmp/codex-daemon-{os.geteuid()}')),_mount(out,'output','write')]
    for path in dict.fromkeys(files):
        if any(path.is_relative_to(destination) for _,destination in overlays):
            continue
        mount_rows.append(_mount(path,'material'))
    for source,dest in overlays:
        mount_rows.append(_mount(source,'public_git' if dest==work/'.git' else 'material',target=dest))
    fields={key:owner[key] for key in ('stage','run','operation','role','attempt','provider','kind')}
    policy = ProviderInvocationPolicy(version=2, **fields, purpose=purpose,
        access_hash=owner['access'],authorization_ref=digest(owner),base_config=eff['fingerprint'],
        model=eff['model'],effort=eff['effort'],native_identity={'executable':exe.path,'executable_sha256':exe.sha256},
        mounts=mount_rows,cli_environment_hash=digest(cli),tool_environment_hash=digest({}),tools=[],
        backend='ordinary-isolated-codex',constraints_hash=digest(native))
    protected = (router.config.project/'.git',router.config.project/'.agents',router.config.project/'README.md')
    if probe:
        layer = router.transports['codex'].policy_layer(native,policy,{})
    else:
        compiled = compile_local(router,stage,context,schema,work,run,operation,fresh=True,access=access,
            policy=policy,cwd=work,transport_attempt=attempt,native_settings=native,cli_environment=cli,
            tool_environment={},forbidden=tuple(p for p in protected if p.exists()),isolated_codex=True)
        layer, policy = compiled.codex_layer, compiled.policy
    layer.update(model=eff['model'],model_reasoning_effort=eff['effort'],model_provider='openai',
        forced_login_method='chatgpt',cli_auth_credentials_store='file',check_for_update_on_startup=False,agents={'enabled':False})
    layer['features'] = code_mode_features({k:v for k,v in layer['features'].items() if k!='multi_agent'})
    if (layer['permissions']['aa2-invocation']['filesystem'].get(str(home_target))!='deny'
            or layer['permissions']['aa2-invocation']['filesystem'].get(str(work))!=('write' if writing else 'read')
            or layer['permissions']['aa2-invocation']['network']!={'enabled':False}):
        raise PolicyViolation('Ordinary Codex native child profile differs from its exact owner permissions')
    config = home/'config.toml'
    raw_config = ''.join(json.dumps(k)+' = '+_table(v)+'\n' for k,v in layer.items()).encode()
    atomic_write(config,raw_config.decode())
    target = home_target/'auth.json'
    config_target = home_target/'config.toml'
    # The covering deny on the native HOME is intentionally sufficient for the
    # two nested immutable inputs. A child deny cannot remount its masked parent.
    outer = policy.model_copy(update={'mounts':[*policy.mounts,
        _mount(leaf,'native_settings',target=target),_mount(config,'native_settings',target=config_target)]})
    args = _codex_exec_args(exe.path,work,schema_file,out/'result.json')
    for asset in assets:
        args.extend(('-i',str(asset)))
    args.append('-')
    blocked = tuple(p for p in protected if p.exists())
    cmd = _kernel(router.sandbox,args,work,outer,blocked,resolver,loader_source)
    scope.require_call(router,run,operation,work,access)
    return OrdinaryCodexLaunch(owner,run,operation,attempt,tuple(args),tuple(cmd),outer,cli,work,images,
        leaf,target,stamp,((config,config_target,raw_config),(schema_file,schema_file,read_regular(schema_file,32*1024*1024))),
        observed,blocked,resolver,loader_source)
