"""Targeted tests of normal scope and immutable preparation. No model or real login."""
from pathlib import Path

import pytest

from test_product_codex_review_preparation import review, scope, source
from auto_agents_2 import codex_ordinary_runtime as runtime, codex_ordinary_scope as scoped
from auto_agents_2.codex_packaged_runtime import packaged_bwrap, packaged_code_mode_host
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.managed_process import spawn_managed as real_spawn_managed
from auto_agents_2.models import ReviewResult, strict_schema
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.provider_login_readiness import LoginState, StartupLoginStatus
from auto_agents_2.util import write_json


def existing(review):
    lab, _, case, _, _, fake, schema, output, _ = review
    engine = WorkflowEngine(lab.project,sandbox=lab.runner)
    lab.store.update(lab.run,stage='develop')
    cfg = engine.config.load()
    captured = engine.artifacts.put('fixture reviewed requirement','original-input')
    lab.store.checkpoint(lab.run,'capture',{'artifact':captured,'hash':captured['hash']})
    case.context['project'] = engine.contexts.build(Path(case.access.candidate.source))
    return lab,case,fake,schema,output,engine,cfg


def test_startup_selects_the_exact_existing_pending_reviewer_only(review):
    lab,case,_,_,_,engine,cfg=existing(review)
    run=lab.store.run(lab.run)
    target=scoped.existing_target(engine,cfg,run,None)
    assert target[:4]==(lab.run,'T1',case.operation,case.access.candidate)
    assert scoped.existing_target(engine,cfg,run,'antigravity') is None
    assert scoped.existing_target(engine,cfg,{**run,'stage':'design'},None) is None
    assert scoped.existing_target(engine,cfg,None,None) is None
    lab.store.checkpoint(lab.run,'infra/'+case.operation+'/codex',{'pending':True})
    with pytest.raises(PolicyViolation,match='without redispatch'):
        scoped.existing_target(engine,cfg,run,None)


@pytest.mark.parametrize('changes',['unchanged','changed','unvalidated'])
async def test_local_recognition_cannot_promote_readiness_share_or_switch(review,monkeypatch,changes):
    lab,case,fake,_,_,engine,cfg=existing(review)
    from auto_agents_2 import provider_login_readiness as readiness
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)

    async def observe(*args,**kwargs):
        if changes=='changed':
            replacement=fake.leaf.with_suffix('.swap')
            replacement.write_bytes(b'other purely synthetic leaf')
            replacement.chmod(0o600)
            replacement.replace(fake.leaf)
        return StartupLoginStatus('codex',LoginState.PRESENT_UNVALIDATED if changes=='unvalidated'
                                  else LoginState.LOCAL_RECOGNIZED), {'test_only':'guidance'}
    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    if changes!='unchanged':
        expect=readiness.StartupLoginBlocked if changes=='unvalidated' else PolicyViolation
        with pytest.raises(expect):
            await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
        return
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    assert binding.executable==ExecutableObservation.read(fake.program)
    assert binding.candidate==case.access.candidate
    assert cfg==engine.config.load()
    binding.require_call(engine.agent,lab.run,case.operation,Path(case.access.candidate.source),case.access)
    with pytest.raises(PolicyViolation,match='not authorized'):
        binding.require_call(engine.agent,lab.run,case.operation+'/response-retry/1',
                             Path(case.access.candidate.source),case.access)
    assert scoped.active(engine.store.root) is None
    assert not list((engine.store.root/'processes').glob('*.json'))


async def test_preparation_contains_readonly_source_auth_leaf_pinned_inputs_and_not_host_home(review,monkeypatch):
    lab,case,fake,schema_path,output,engine,cfg=existing(review)
    from auto_agents_2 import provider_login_readiness as readiness
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)
    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None
    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    work=Path(case.access.candidate.source)
    context,schema=engine._prepare_invocation_context('review',case.context,ReviewResult,work,lab.run,case.operation,case.access)
    write_json(schema_path,strict_schema(schema))
    eff=engine.config.resolve('review','codex',isolated_native=True)
    argv=(engine.agent,binding,context,schema,work,lab.run,case.operation,case.access,'physical-first',
          output.parent,output,schema_path,[schema_path],[],[],eff)
    with pytest.raises(PolicyViolation,match='protected authentication behavior'):
        runtime.prepare(*argv)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(binding.executable.sha256,
        packaged_bwrap(binding.executable).sha256,packaged_code_mode_host(binding.executable).sha256))
    launch=runtime.prepare(*argv)
    assert launch.leaf==fake.leaf
    assert [m for m in launch.policy.mounts if m.source==str(fake.leaf)][0].permission=='read'
    assert not any(m.source==str(fake.private) for m in launch.policy.mounts)
    assert [m for m in launch.policy.mounts if m.purpose=='source'][0].permission=='read'
    assert launch.env['CODEX_REFRESH_TOKEN_URL_OVERRIDE']==''
    assert '/usr/bin/bwrap' not in launch.command[1:]
    config, config_target, raw = launch.frozen_files[0]
    assert config.name==config_target.name=='config.toml'
    import tomllib
    settings=tomllib.loads(raw.decode())
    profile=settings['permissions']['aa2-invocation']
    assert profile['filesystem'][str(launch.leaf_target.parent)]=='deny'
    assert profile['filesystem'][str(work)]=='read'
    assert profile['network']=={'enabled':False}
    assert settings['approval_policy']=='never' and settings['model_provider']=='openai'
    assert settings['forced_login_method']=='chatgpt'
    assert not list((engine.store.root/'processes').glob('*.json'))
    from auto_agents_2.sandbox import SandboxRunner
    runner=SandboxRunner(engine.store.root,binary='/usr/bin/bwrap')
    with pytest.raises(PolicyViolation,match='locally recognized'):
        await runner.spawn_provider(launch.argv,work,launch.env,launch.policy,None,
                                            ordinary_codex=launch,transport_attempt=launch.attempt)
    from auto_agents_2.store import Store
    import auto_agents_2.managed_process as managed

    class CutBeforeSpawn(Exception):
        pass

    calls = []
    key='infra/'+case.operation+'/codex'

    async def stop_at_start(command,cwd,env,state,paths,*,pinned_fds):
        # Assert the durable real normal transport slot, using another connection.
        claimed=Store(lab.project,readonly=True).get(lab.run,key)
        assert claimed['pending'] and claimed['attempt']==launch.attempt
        assert len(pinned_fds)==6 and command.count('--ro-bind-data')==5
        calls.append(claimed)
        raise CutBeforeSpawn()

    monkeypatch.setattr(managed,'spawn_managed',stop_at_start)
    with scoped.ordinary_codex_scope(binding):
        assert engine.agent._require_skill_dispatch('review',lab.run,case.operation,case.access,
            request=(context,schema,work,True)) is binding
        with pytest.raises(PolicyViolation):
            await runner.spawn_provider((*launch.argv,'unexpected'),work,launch.env,launch.policy,None,
                                                ordinary_codex=launch,transport_attempt=launch.attempt)
        assert not calls and lab.store.get(lab.run,key) is None
        with pytest.raises(CutBeforeSpawn):
            await runner.spawn_provider(launch.argv,work,launch.env,launch.policy,None,
                                                ordinary_codex=launch,transport_attempt=launch.attempt)
        with pytest.raises(PolicyViolation,match='occupied'):
            await runner.spawn_provider(launch.argv,work,launch.env,launch.policy,None,
                                                ordinary_codex=launch,transport_attempt=launch.attempt)
    assert len(calls)==1 and lab.store.get(lab.run,'provider-result/'+case.operation) is None
    assert scoped.active(engine.store.root) is None


async def test_interrupted_standard_receipt_replays_normal_review_publication_without_dispatch(review,monkeypatch):
    lab,case,fake,_,_,engine,cfg=existing(review)
    from auto_agents_2 import provider_login_readiness as readiness
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)
    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None
    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    work=Path(case.access.candidate.source)
    context,schema=engine._prepare_invocation_context('review',case.context,ReviewResult,work,lab.run,case.operation,case.access)
    from authority_review_fixtures import authority_review
    response=authority_review(context,approved=False,summary='A retained fixture verdict',
      findings=[{'severity':'blocking','location':'fixture-result.txt:2','description':'wrong minimum',
                 'evidence':'strict comparison','resolution':'fix boundary'}]).model_dump(mode='json')
    artifact=engine.artifacts.put(response,'review')
    from auto_agents_2.evidence import invocation_identity
    from auto_agents_2.workspace import tree_hash
    from auto_agents_2.faults import StateConflict
    inv_key='invocation/'+case.operation
    attempt='retained-fixture-attempt'
    cleanup_path=str(lab.store.root/'processes'/'fixture.json')
    identity=invocation_identity('review',context,schema,work,cfg,tree_hash(work),engine.agent.execution_identity('review'))
    retained={'attempt':attempt,'provider':'codex','identity':identity,'result':response,'artifact':artifact,
              'cleanup_record':cleanup_path}
    lab.store.checkpoints(lab.run,{inv_key:retained,'provider-result/'+case.operation:{'attempt':attempt,'artifact':artifact},
      'infra/'+case.operation+'/codex':{'pending':False,'attempt':attempt,'kind':'ordinary_isolated_codex'}})
    async def forbidden(*args,**kwargs):
        pytest.fail('Cached review replay dispatched another provider turn')
    monkeypatch.setattr(engine.agent,'invoke',forbidden)
    with scoped.ordinary_codex_scope(binding):
        with pytest.raises(StateConflict,match='cleanup_unproven'):
            await engine._invoke_once('review',context,schema,work,lab.run,case.operation,True,
                                      interactive_retry=False,workspace_access=case.access)
        assert lab.store.get(lab.run,'issues') is None and lab.store.get(lab.run,inv_key)==retained
        lab.store.checkpoint(lab.run,'provider-cleanup/'+attempt,{'version':1,'run':lab.run,'attempt':attempt,
          'operation':case.operation,'stage':'review','provider':'codex','input_identity':identity,
          'config_hash':engine.config.resolve('review','codex',isolated_native=True)['fingerprint'],
          'status':'cleaned','supervisor':cleanup_path,'supervisor_pid':99999,'command_pid':99998,
          'process_start':'fixture','outcome':'success'})
        result=await engine._invoke_once('review',context,schema,work,lab.run,case.operation,True,
                                         interactive_retry=False,workspace_access=case.access)
    assert not result.approved and len(lab.store.get(lab.run,'issues'))==1
    final=lab.store.get(lab.run,inv_key)
    assert final['provider_receipt']['attempt']==attempt and final['candidate_seal']==case.access.input_seal


async def test_existing_material_gate_needs_exact_retained_read_observation(review,monkeypatch):
    lab,_,fake,_,_,engine,cfg=existing(review)
    from auto_agents_2 import provider_login_readiness as readiness
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)
    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None
    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    from auto_agents_2.prompts import PROMPT_VERSION
    from auto_agents_2.readview import VIEW_VERSION
    from auto_agents_2.util import digest
    eff=engine.config.resolve('review','codex',isolated_native=True)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(binding.executable.sha256,'fixture','fixture'))
    key=digest([eff['fingerprint'],binding.executable.sha256,digest(b'codex-cli 0.171.0\n'),
                VIEW_VERSION,PROMPT_VERSION,cfg.sensitive_paths,False])
    with pytest.raises(PolicyViolation,match='retained|on-demand'):
        runtime.require_retained_material(engine.agent,binding,eff,lab.run,False)
    lab.store.checkpoint(lab.run,'material-capability/'+key,{'status':'observed_read'})
    runtime.require_retained_material(engine.agent,binding,eff,lab.run,False)
    with pytest.raises(PolicyViolation,match='retained|on-demand'):
        runtime.require_retained_material(engine.agent,binding,eff,lab.run,True)


async def test_normal_managed_bootstrap_closes_handles_before_native_exec_and_child(review,monkeypatch):
    """Run the exact launcher, with only a harmless local executable in place of Codex."""
    import asyncio
    from auto_agents_2 import provider_login_readiness as readiness
    from auto_agents_2.sandbox import SandboxRunner
    lab,case,fake,schema_path,output,engine,cfg=existing(review)
    synth_app = r'''#!/usr/bin/bash
set -eu
# The only additional descriptor allowed in a shebang Bash is that script's
# own non-secret input. The separately exec'd child inherits only stdio.
for descriptor in /proc/self/fd/*; do
    num=${descriptor##*/}
    [ -e "$descriptor" ] || continue
    if [ "$num" -gt 2 ]; then
        [ "$num" = 255 ] && [ "$0" -ef "$descriptor" ] || exit 73
    fi
done
/usr/bin/bash --noprofile --norc -c '
for descriptor in /proc/self/fd/*; do
    num=${descriptor##*/}
    [ -e "$descriptor" ] || continue
    [ "$num" -le 2 ] || exit 74
done
printf "%s\n" CHILD_STDIO_ONLY
'
IFS= read -r row < "$CODEX_HOME/auth.json" || [ -n "$row" ]
[ "$row" = "strictly synthetic noncredential marker" ]
printf "%s\n" SYNTHETIC_READONLY_LEAF_ONLY
'''
    fake.program.write_text(synth_app)
    fake.program.chmod(0o700)
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)
    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None
    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(binding.executable.sha256,
        packaged_bwrap(binding.executable).sha256,packaged_code_mode_host(binding.executable).sha256))
    work=Path(case.access.candidate.source)
    context,schema=engine._prepare_invocation_context('review',case.context,ReviewResult,work,lab.run,case.operation,case.access)
    write_json(schema_path,strict_schema(schema))
    launch=runtime.prepare(engine.agent,binding,context,schema,work,lab.run,case.operation,case.access,'physical-first',
          output.parent,output,schema_path,[schema_path],[],[],engine.config.resolve('review','codex',isolated_native=True))
    runner=SandboxRunner(engine.store.root,binary='/usr/bin/bwrap')
    import auto_agents_2.managed_process as managed
    monkeypatch.setattr(managed,'spawn_managed',real_spawn_managed)
    with scoped.ordinary_codex_scope(binding):
        proc=await runner.spawn_provider(launch.argv,work,launch.env,launch.policy,None,
                                         ordinary_codex=launch,transport_attempt=launch.attempt)
        try:
            from auto_agents_2.process_records import read_record
            assert str(fake.leaf) not in read_record(proc.record)['paths']
            proc.stdin.close()
            stdout,stderr,exit_status=await asyncio.gather(proc.stdout.read(),proc.stderr.read(),proc.wait())
            assert exit_status==0 and not stderr
            assert stdout.splitlines()==[b'CHILD_STDIO_ONLY',b'SYNTHETIC_READONLY_LEAF_ONLY']
        finally:
            await runner.stop(proc)
    assert proc.cleanup_confirmed and not proc.record.exists()
    assert not lab.store.get(lab.run,'provider-result/'+case.operation)


async def test_review_only_develop_leaves_pending_sibling_integration_untouched(review,monkeypatch):
    from types import SimpleNamespace
    from auto_agents_2 import candidate_preparation_handoff as handoff
    from auto_agents_2 import provider_login_readiness as readiness
    lab,case,fake,_,_,engine,cfg=existing(review)
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)

    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None

    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    key='candidate-environment-prerequisite/synthetic-sibling/task-integration'
    lab.store.checkpoints(lab.run,{
      'develop/task/T2':{'candidate':{'id':'synthetic-sibling'},'phase':'accepted'},
      key:{'phase':'prepared'},
      key.replace('task-integration','task-review-input'):{'context':{}}})
    def forbidden(*args,**kwargs):
        pytest.fail('Pending sibling reached Git mutation or authority re-audit')
    monkeypatch.setattr(handoff,'integrate',forbidden)
    monkeypatch.setattr(handoff,'finish_anchor',forbidden)
    monkeypatch.setattr(engine.authority,'retain_task',forbidden)
    with scoped.ordinary_codex_scope(binding):
        with pytest.raises(PolicyViolation,match='pending task integration'):
            await engine._develop(lab.run,lab.project,SimpleNamespace(tasks=[
                SimpleNamespace(id='T1'),SimpleNamespace(id='T2')]),{})
    assert lab.store.get(lab.run,key)=={'phase':'prepared'}
    assert lab.store.get(lab.run,'develop/done') is None
    assert lab.store.get(lab.run,'invocation/'+case.operation) is None


async def test_cancelled_ordinary_completion_reports_conflict_and_retains_cleanup(review,monkeypatch):
    """Cancellation lands after managed cleanup, immediately before result publication."""
    import json
    import shlex
    from authority_review_fixtures import authority_review
    from auto_agents_2 import provider_login_readiness as readiness
    from auto_agents_2.faults import StateConflict
    from auto_agents_2.prompts import PROMPT_VERSION
    from auto_agents_2.readview import VIEW_VERSION
    from auto_agents_2.sandbox import SandboxRunner
    from auto_agents_2.util import digest

    lab,case,fake,_,_,engine,cfg=existing(review)
    work=Path(case.access.candidate.source)
    context,schema=engine._prepare_invocation_context('review',case.context,ReviewResult,work,
                                                       lab.run,case.operation,case.access)
    response=authority_review(context).model_dump_json()
    frames=[
        {'type':'thread.started','thread_id':'43d186cc-7e39-42ec-a8a4-464bbb10444b'},
        {'type':'turn.started'},
        {'type':'item.completed','item':{'type':'agent_message','text':response}},
        {'type':'turn.completed'},
    ]
    # Bash-only deterministic process, with no external program, account or connection.
    fake.program.write_text('#!/usr/bin/bash\nset -eu\n'
        'while [ "$1" != "-o" ]; do shift; done\n'
        'printf "%s\\n" '+shlex.quote(response)+' > "$2"\n'
        'printf "%s\\n" '+' '.join(shlex.quote(json.dumps(x)) for x in frames)+'\n')
    fake.program.chmod(0o700)
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)

    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None

    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(binding.executable.sha256,
        packaged_bwrap(binding.executable).sha256,packaged_code_mode_host(binding.executable).sha256))
    eff=engine.config.resolve('review','codex',isolated_native=True)
    material_key=digest([eff['fingerprint'],binding.executable.sha256,digest(b'codex-cli 0.171.0\n'),
                         VIEW_VERSION,PROMPT_VERSION,cfg.sensitive_paths,False])
    lab.store.checkpoint(lab.run,'material-capability/'+material_key,{'status':'observed_read'})
    monkeypatch.setattr('auto_agents_2.managed_process.spawn_managed',real_spawn_managed)
    monkeypatch.setattr(engine.agent,'sandbox',SandboxRunner(engine.store.root,binary='/usr/bin/bwrap'))

    infra='infra/'+case.operation+'/codex'
    publication_cut=[]
    checkpoints=engine.agent.store.checkpoints

    def cancel_at_publication(rid,values,**kwargs):
        if kwargs.get('publication') is not None:
            publication_cut.append(engine.agent.store.get(rid,infra))
            engine.agent.store.checkpoint(rid,'control/cancel',True)
        return checkpoints(rid,values,**kwargs)

    monkeypatch.setattr(engine.agent.store,'checkpoints',cancel_at_publication)
    with scoped.ordinary_codex_scope(binding):
        with pytest.raises(StateConflict,match='completion lost its managed attempt'):
            await engine.agent.invoke('review',context,schema,work,lab.run,case.operation,True,
                                      access=case.access)
    claim,=publication_cut
    assert claim['pending'] and lab.store.get(lab.run,infra)==claim
    receipt=lab.store.get(lab.run,'provider-cleanup/'+claim['attempt'])
    assert receipt['status']=='cleaned' and receipt['outcome']=='error'
    assert not Path(receipt['supervisor']).exists()
    assert lab.store.get(lab.run,'provider-result/'+case.operation) is None
    assert lab.store.get(lab.run,'invocation/'+case.operation) is None


@pytest.mark.parametrize('answers_correctly',[True,False])
async def test_required_material_uses_one_managed_isolated_read(review,monkeypatch,answers_correctly):
    import json
    import shlex
    from auto_agents_2 import capabilities, provider_login_readiness as readiness
    from auto_agents_2.errors import ProviderError
    from auto_agents_2.sandbox import SandboxRunner

    lab,case,fake,_,_,engine,cfg=existing(review)
    work=Path(case.access.candidate.source)
    marker='aa2_harmless_material'
    ref=engine.artifacts.put(marker,'read_challenge')
    material=engine.artifacts.root/ref['hash'][:2]/ref['hash']

    async def challenge(artifacts, directory, image_required):
        assert not image_required
        return {'context_files':[str(material)]},(marker,'')

    response='{"text_token":"%s","image_token":""}'
    frames=[
        {'type':'thread.started','thread_id':'43d186cc-7e39-42ec-a8a4-464bbb10444b'},
        {'type':'turn.started'},
        {'type':'turn.completed'},
    ]
    fake.program.write_text('#!/usr/bin/bash\nset -eu\n'
        'while [ "$1" != "-o" ]; do shift; done\n'
        '[[ ! -e .git ]]\n'
        'token=$(<'+shlex.quote(str(material))+')\n'
        +('token=wrong\n' if not answers_correctly else '')
        +'printf -v response '+shlex.quote(response)+' "$token"\n'
        'printf "%s\\n" "$response" > "$2"\n'
        'printf "%s\\n" '+' '.join(shlex.quote(json.dumps(x)) for x in frames[:2])+'\n'
        'printf \'{"type":"item.completed","item":{"type":"agent_message","text":%s}}\\n\' '
        '"$(printf %s "$response" | sed \'s/"/\\\\"/g;s/^/"/;s/$/"/\')"\n'
        'printf "%s\\n" '+shlex.quote(json.dumps(frames[2]))+'\n')
    fake.program.chmod(0o700)
    monkeypatch.setattr(capabilities,'challenge_files',challenge)
    monkeypatch.setattr(readiness,'_installed_controller_state',lambda: fake.state)

    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None

    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    binding=await scoped.validate_local(engine,cfg,lab.store.run(lab.run),None)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(binding.executable.sha256,
        packaged_bwrap(binding.executable).sha256,packaged_code_mode_host(binding.executable).sha256))
    eff=engine.config.resolve('review','codex',isolated_native=True)
    expected_args={'cmd':"/usr/bin/cat -- '"+str(material)+"'",'shell':'/usr/bin/bash','login':False}
    ordinary_prompt,_=engine.agent.compiler.compile('material_probe',{'context_files':[str(material)]},eff['model'])
    assert json.dumps(expected_args) not in ordinary_prompt
    observed=[]

    async def check_prompt(command,cwd,env,state,paths,*,pinned_fds):
        out=Path(command[command.index('-o')+1])
        prompt=(out.parent.parent/'prompt.txt').read_text()
        context=prompt.split('<context>\n',1)[1].split('\n</context>',1)[0]
        assert json.loads(context)['context_files']==[str(material)]
        assert 'If the native terminal tool exec_command is available, use exactly these arguments: ' + json.dumps(expected_args) in prompt
        assert 'image_token must be an empty string' in prompt and 'Do not infer or guess a token' in prompt
        artifact_root=engine.artifacts.root
        overlay,= [Path(command[i+1]) for i in range(len(command)-2)
                   if command[i]=='--ro-bind' and command[i+2]==str(artifact_root)]
        assert (overlay/material.relative_to(artifact_root)).samefile(material)
        observed.append(True)
        return await real_spawn_managed(command,cwd,env,state,paths,pinned_fds=pinned_fds)

    monkeypatch.setattr('auto_agents_2.managed_process.spawn_managed',check_prompt)
    monkeypatch.setattr(engine.agent,'sandbox',SandboxRunner(engine.store.root,binary='/usr/bin/bwrap'))
    key=runtime._material_key(engine.agent,binding,eff,False)
    operation='material-probe/'+key.split('/')[-1]
    observe_args=(engine.agent,binding,eff,lab.run,work,case.access,False)
    with scoped.ordinary_codex_scope(binding):
        if answers_correctly:
            await runtime.observe_material(*observe_args)
            ref=lab.store.get(lab.run,key)
            assert ref['status']=='observed_read'
            await runtime.observe_material(*observe_args)
            assert lab.store.get(lab.run,key)==ref
        else:
            with pytest.raises(ProviderError,match='material read challenge failed'):
                await runtime.observe_material(*observe_args)
            assert lab.store.get(lab.run,key) is None
            with pytest.raises(PolicyViolation,match='occupied'):
                await runtime.observe_material(*observe_args)
    assert observed==[True]
    with pytest.raises(ProviderError,match='material read challenge failed'):
        capabilities.confirm_read(capabilities.ReadChallengeResult(text_token=marker,image_token='unexpected'),(marker,''))
    claimed=lab.store.get(lab.run,'infra/'+operation+'/codex')
    cleanup=lab.store.get(lab.run,'provider-cleanup/'+claimed['attempt'])
    assert cleanup['outcome']==('success' if answers_correctly else 'error')
    assert not Path(cleanup['supervisor']).exists()
    assert claimed['pending'] is not answers_correctly
    assert lab.store.get(lab.run,'provider-result/'+case.operation) is None
