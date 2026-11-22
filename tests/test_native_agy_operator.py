"""The operator lifecycle, exercised only with an inert synthetic managed stand-in."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.store import Store
import native_agy_operator as operator


@pytest.mark.parametrize('lost_start', [False, True])
async def test_one_use_readonly_operator_sends_only_fixed_frame(tmp_path, monkeypatch, lost_start):
    project = tmp_path / 'synthetic'
    project.mkdir()
    store = Store(project)
    run = store.admit('fixture only', {})['id']
    owner = {'authority':'fixture-only'}
    binding = {'role':'read_only','same_owner':'synthetic'}
    case = SimpleNamespace(role='read_only', phase='first')
    slot = 'fixture-only/synthetic-test'
    store.checkpoint(run, slot, {'state':'reserved','binding':binding})
    stopped, starts, sent = [], [], []
    env = {'HOME':'/synthetic/home','LANG':'C'}
    plan = SimpleNamespace(kernel_argv=('/synthetic/kernel-command',), physical_attempt='physical',
                           proposal_hash='proposal', fixture_binding=binding,
                           expectation=SimpleNamespace(cwd=str(project), command='/synthetic/readonly-probe'))
    ownership = SimpleNamespace(exists=lambda: True, name='owned-synthetic')
    async def drain():
        return None
    proc = SimpleNamespace(stdin=SimpleNamespace(write=sent.append, drain=drain),
                           record=ownership, pid=351, start='999', command_pid=352)
    prepared = SimpleNamespace(policy=SimpleNamespace(mounts=[SimpleNamespace(source=str(project))]))
    async def stop(process):
        stopped.append(process)
    lab = SimpleNamespace(store=store, run=run, _binding=lambda _: (slot, owner, binding),
                          runner=SimpleNamespace(stop=stop))
    async def preflight(*a, **kw):
        return plan
    async def spawn(argv, cwd, frozen, state_root, paths):
        starts.append((argv, cwd, dict(frozen)))
        assert store.get(run, slot)['state'] == 'launching'
        assert tuple(argv) == plan.kernel_argv and cwd == project
        assert frozen == env and frozen is not env and paths == [project, resolver] and state_root == store.root
        if lost_start:
            raise PolicyViolation('synthetic process start unavailable')
        return proc
    def require(lab_arg, case_arg, plan_arg, process):
        assert process is proc and plan_arg is plan and not sent
        assert store.get(run, slot)['state'] == 'started'
    async def observe(*a):
        payload, = sent
        event = json.loads(payload)
        text = event['message']['content']
        assert event['event'] == 'user' and text.splitlines()[-1] == plan.expectation.command
        assert 'BypassSandbox=false' in text and 'IsDaemon=false' in text
        return {'kind':'fixture-only','production_qualified':False,'admission_authority':False}
    resolver = Path('/synthetic/fake-resolver')
    monkeypatch.setattr(operator, '_add_wsl_resolver', lambda active: (active, resolver, (1,2)))
    monkeypatch.setattr(operator, '_wsl_resolver', lambda: (resolver,(1,2)))
    monkeypatch.setattr(operator, '_operator_paths', lambda *a: project / 'schema.json')
    monkeypatch.setattr(operator, 'preflight_readonly_agy', preflight)
    monkeypatch.setattr(operator, 'spawn_managed', spawn)
    monkeypatch.setattr(operator, 'observe_readonly_agy', observe)
    monkeypatch.setattr(operator, 'require_readonly_agy_process', require)
    async def launch():
        return await operator.run_first_readonly_agy_once(lab, case, binding, prepared, env=env, canary=Path('/synthetic/canary'))
    if lost_start:
        with pytest.raises(PolicyViolation, match='start unavailable'):
            await launch()
        assert store.get(run, slot)['state'] == 'launching' and not sent and not stopped
    else:
        assert (await launch())['admission_authority'] is False
        assert store.get(run, slot)['state'] == 'completed' and len(sent) == 1 and stopped == [proc]
    with pytest.raises(PolicyViolation, match='already claimed'):
        await launch()
    assert len(starts) == 1


def test_staging_only_exact_ro_mounts_and_environment_without_keyring(tmp_path, monkeypatch):
    import socket
    import tempfile

    from auto_agents_2.agy_keyring import ADDRESS, DIRECTORY
    from auto_agents_2.config import Profile
    from auto_agents_2.models import ReviewResult
    from auto_agents_2.provider_permissions import ProviderMount
    from auto_agents_2.util import digest

    home, project = tmp_path / 'fixture-home', tmp_path / 'synthetic'
    project.mkdir()
    binary = home / '.local/bin/agy'
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b'local synthetic fake binary; not executed')
    binary.chmod(0o700)
    monkeypatch.setattr(operator.pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(home)))
    store = Store(project)
    run = store.admit('fixture only', {})['id']
    cwd = store.root / 'candidate'
    cwd.mkdir()
    owner = {'stage':'review','run':run,'operation':'fixture','role':'read_only','attempt':'logical-attempt',
             'provider':'antigravity','kind':'antigravity','level':'balanced','access':'readonly-only'}
    binding = {'target':'references/antigravity-reviewer-first.txt','synthetic':True}
    slot = 'fixture-only/synthetic-test'
    store.checkpoint(run, slot, {'state':'reserved','binding':binding})
    spec = SimpleNamespace(binary=str(binary), environment={}, extra_args=[],
        profile_map={'balanced':Profile(model='synthetic-not-a-real-model')})
    config = SimpleNamespace(load=lambda: SimpleNamespace(providers={'antigravity':spec}),
        resolve=lambda *_: {'binary':str(binary), 'model':'synthetic-not-a-real-model',
                            'effort':'', 'fingerprint':'fixture-config'})
    lab = SimpleNamespace(store=store, run=run, kind='antigravity', _binding=lambda _: (slot,owner,binding),
                          router=SimpleNamespace(config=config))
    case = SimpleNamespace(role='read_only', phase='first', stage='review', schema=ReviewResult,
        access=SimpleNamespace(candidate=SimpleNamespace(source=str(cwd)), purpose='implementation_review'))
    physical = digest([binding,'native-observation-start'])
    with tempfile.TemporaryDirectory(prefix='aa2c-'+physical[:12]+'-', dir='/tmp') as name, socket.socket(socket.AF_UNIX) as listener:
        canary = Path(name)
        (canary/'marker.txt').write_bytes(__import__('native_agy_acceptance').CANARY)
        listener.bind(str(canary/'probe.sock'))
        listener.listen(4)
        staged = operator.stage_first_readonly_agy(lab, case, binding, canary=canary)
        assert not staged.ipc.exists() and ADDRESS not in staged.env
        assert all(m.source != str(staged.ipc) for m in staged.policy.mounts)
        assert store.get(run,slot) == {'state':'reserved','binding':binding}
        # Only validate the operator's path/env contract. No service or native process is started.
        ipc_mount = ProviderMount(source=str(staged.ipc),target=str(staged.ipc),permission='read',purpose='native_private')
        policy = staged.policy.model_copy(update={
            'mounts':[*staged.policy.mounts,ipc_mount], 'native_identity':{DIRECTORY:str(staged.ipc)}})
        prepared = SimpleNamespace(executable=SimpleNamespace(path=str(binary)),policy=policy)
        env = {**staged.env, ADDRESS: 'unix:path='+str(staged.ipc/'bus')}
        assert operator._operator_paths(lab,case,binding,prepared,env,canary) == staged.schema
        with pytest.raises(PolicyViolation, match='narrow dedicated client'):
            operator._operator_paths(lab,case,binding,prepared,{**env, 'GEMINI_API_KEY':'fake-rejected'},canary)
        extraneous = ProviderMount(source='/synthetic/nonfixture',target='/synthetic/nonfixture',
                                   permission='read',purpose='system')
        prepared.policy = policy.model_copy(update={'mounts':[*policy.mounts,extraneous]})
        with pytest.raises(PolicyViolation, match='outside its exact controller list'):
            operator._operator_paths(lab,case,binding,prepared,env,canary)


def test_exact_wsl_resolver_has_real_readonly_etc_in_empty_root_no_network(tmp_path):
    from dataclasses import dataclass, replace
    import subprocess
    import sys

    bwrap = Path('/usr/bin/bwrap')
    if not bwrap.is_file():
        pytest.skip('Requires actual empty-root management')
    source, identity = operator._wsl_resolver()
    runtime, libs = Path(sys.prefix).resolve(), Path('/usr/lib/x86_64-linux-gnu')
    cwd = str(tmp_path)
    script = """
import os,socket,sys
from pathlib import Path
assert {name for _,name in socket.if_nameindex()} == {'lo'}
etc=Path('/etc')
resolver=etc/'resolv.conf'
assert etc.is_dir() and not etc.is_symlink()
assert resolver.is_file() and not resolver.is_symlink()
assert (resolver.stat().st_dev,resolver.stat().st_ino)==tuple(map(int,sys.argv[1:3]))
assert os.statvfs(resolver).f_flag & os.ST_RDONLY
assert not Path('/mnt/wsl').exists()
print('isolated metadata only')
"""
    policy = json.dumps({'permissions':{'deny':['read_file(/etc/resolv.conf)', 'read_file(/mnt/wsl/resolv.conf)']}})
    argv = (str(Path(sys.executable).resolve()),'-I','-S','-B','-c',script,*map(str,identity[:2]),
            '--settings',policy,'--mode=plan','--agent','offline')
    head = (str(bwrap),'--die-with-parent','--new-session','--unshare-pid','--unshare-ipc',
            '--tmpfs','/','--dev','/dev','--proc','/proc')
    middle = ('--ro-bind',str(runtime),str(runtime),'--ro-bind',str(libs),str(libs),
              '--symlink',str(libs),'/lib','--symlink',str(libs),'/lib64','--ro-bind',cwd,cwd)
    tail = ('--remount-ro','/','--chdir',cwd,'--',*argv)
    @dataclass(frozen=True)
    class Plan:
        argv: tuple
        kernel_argv: tuple
        proposal_hash: str
        expectation: object
    initial = Plan(argv,(*head,*middle,*tail),'initial',SimpleNamespace(cwd=cwd))
    with pytest.raises(PolicyViolation, match='would not be a regular file'):
        operator._add_wsl_resolver(replace(initial,kernel_argv=(*head,*middle,'--symlink','/tmp','/etc',*tail)))
    with pytest.raises(PolicyViolation, match='would not be a regular file'):
        operator._add_wsl_resolver(replace(initial,kernel_argv=(*head,*middle,'--ro-bind','/mnt/wsl','/etc',*tail)))
    with pytest.raises(PolicyViolation, match='would not be a regular file'):
        operator._add_wsl_resolver(replace(initial,kernel_argv=(*head,*middle,'--ro-bind',str(source),'/etc/resolv.conf',*tail)))
    plan, actual, stamped = operator._add_wsl_resolver(initial)
    assert actual == source and stamped == identity and plan.proposal_hash != initial.proposal_hash
    observed = subprocess.run([plan.kernel_argv[0],'--unshare-net',*plan.kernel_argv[1:]],
        env={'PATH':'/usr/bin:/bin','HOME':cwd,'LANG':'C'},cwd=cwd,input=b'',capture_output=True,timeout=15)
    assert observed.returncode == 0 and observed.stdout == b'isolated metadata only\n', observed.stderr
