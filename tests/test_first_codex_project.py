"""Product-entry regression at AA2's first author-to-review handoff."""
import json
import shlex
from pathlib import Path

import pytest

from test_codex_local_status import scope
from test_workflow import engine
from auto_agents_2 import codex_ordinary_runtime as runtime, codex_project_scope as scoped
from auto_agents_2.codex_packaged_runtime import packaged_bwrap, packaged_code_mode_host
from auto_agents_2.config import Profile
from auto_agents_2.faults import InternalWorkflowError
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.provider_login_readiness import LoginState, StartupLoginStatus
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.store import Store
from auto_agents_2.util import write_json


async def test_normal_fresh_start_records_writer_before_readonly_coverage(scope,monkeypatch):
    workflow=engine(scope.project.parent,None)
    cfg=workflow.config.load()
    cfg.isolated_provider_login=True
    cfg.providers['codex'].binary=str(scope.program)
    cfg.providers['codex'].environment={}
    cfg.providers['codex'].profile_map={level:Profile(model='gpt-6.2-sol',effort='low') for level in ('balanced','deep','max')}
    write_json(workflow.config.path,cfg.model_dump(mode='json'))
    scope.private.parent.chmod(0o700)
    for path in (scope.program.parents[1]/'codex-resources'/'bwrap',scope.program.with_name('codex-code-mode-host')):
        path.parent.mkdir(exist_ok=True)
        path.write_text('inert fixture helper; process creation is forbidden in this test')
        path.chmod(0o700)
    from auto_agents_2 import capabilities
    from auto_agents_2.managed_process import spawn_managed as real_spawn
    marker='isolated_material_fixture'
    artifact=workflow.artifacts.put(marker,'read_challenge')
    location=workflow.artifacts.root/artifact['hash'][:2]/artifact['hash']

    async def challenge(*args):
        assert args[-1] is False
        return {'context_files':[str(location)]},(marker,'')

    monkeypatch.setattr(capabilities,'challenge_files',challenge)
    from auto_agents_2.models import IntakeMetadata, Requirement, Coverage
    request=IntakeMetadata(summary='One local addition requirement',ui_changes=False,
        requirements=[Requirement(id='R1',description='Add two integers',acceptance=['2 + 3 = 5'])],
        coverage=[Coverage(requirement_id='R1',status='changed',rationale='No implementation yet')])

    def frames(response):
        result=[
            {'type':'thread.started','thread_id':'43d186cc-7e39-42ec-a8a4-464bbb10444b'},
            {'type':'turn.started'},
            {'type':'item.completed','item':{'type':'agent_message','text':response}},
            {'type':'turn.completed'},
        ]
        return ('printf "%s\\n" '+shlex.quote(response)+' > "$2"\n'
                'printf "%s\\n" '+' '.join(shlex.quote(json.dumps(x)) for x in result)+'\n')

    scope.program.write_text('#!/usr/bin/bash\nset -eu\n'
        'while [ "$1" != "-o" ]; do shift; done\n'
        'if [[ ! -e .git ]]; then\n'
        '[[ $(<'+shlex.quote(str(location))+') = '+shlex.quote(marker)+' ]]\n'
        +frames(json.dumps({'text_token':marker,'image_token':''}))
        +'else\n'
        'run_dir=${PWD%/*}; run_dir=${run_dir%/*}; run=${run_dir##*/}\n'
        '/usr/bin/mkdir -p docs/requirements\n'
        'printf "# Addition\\nAdd two integers.\\n" > "docs/requirements/$run.md"\n'
        +frames(request.model_dump_json())+'fi\n')
    exe=ExecutableObservation.read(scope.program)
    monkeypatch.setattr(runtime,'_RUNTIME_SHA256',(exe.sha256,packaged_bwrap(exe).sha256,packaged_code_mode_host(exe).sha256))
    monkeypatch.setattr('auto_agents_2.provider_login_readiness._installed_controller_state',lambda: scope.state)

    async def observe(*args,**kwargs):
        return StartupLoginStatus('codex',LoginState.LOCAL_RECOGNIZED),None

    monkeypatch.setattr(scoped,'configured_startup_report',observe)
    workflow.sandbox=workflow.agent.sandbox=SandboxRunner(workflow.store.root,binary='/usr/bin/bwrap')
    witnessed=[]

    class StopBeforeProcess(Exception):
        pass

    def forbidden(*args,**kwargs):
        pytest.fail('First isolated project inspected legacy native inputs or fell back to legacy spawn')

    monkeypatch.setattr('auto_agents_2.transports.native_input_bytes',forbidden)
    monkeypatch.setattr(workflow.sandbox,'spawn',forbidden)

    async def inspect_launch(command,cwd,env,state,paths,*,pinned_fds):
        readonly=Store(workflow.project,readonly=True)
        current=readonly.current()
        rid=current['id']
        from auto_agents_2.codex_ordinary_scope import active
        action=active(state)
        from auto_agents_2.codex_ordinary_scope import CodexMaterialRead
        if type(action) is CodexMaterialRead:
            assert action.parent.stage in {'clarify','coverage_review'}
            assert action.parent.workspace != cwd and action.parent.workspace not in paths
            assert any(command[i:i+3]==['--ro-bind',str(cwd),str(cwd)] for i in range(len(command)-2))
            return await real_spawn(command,cwd,env,state,paths,pinned_fds=pinned_fds)
        assert readonly.get(rid,'skills/startup')['phase']=='completed'
        assert current['stage']==action.stage
        candidate=readonly.get(rid,'workspace-candidate/'+action.access.candidate.id)
        assert candidate['spec']['allowed_paths']==[f'docs/requirements/{rid}.md']
        assert action.workspace==cwd
        assert all(str(scope.leaf)!=str(path) for path in paths)
        assert '--remount-ro' in command and env['CODEX_REFRESH_TOKEN_URL_OVERRIDE']==''
        assert len(pinned_fds)==6
        key='infra/'+action.operation+'/codex'
        claim=readonly.get(rid,key)
        assert claim['pending'] and claim['owner']
        witnessed.append((rid,action.operation,claim))
        if action.stage=='clarify':
            assert action.access.mode=='candidate_write' and action.access.purpose=='specification'
            assert action.operation=='clarify/workspace/1'
            assert any(command[i:i+3]==['--bind',str(cwd),str(cwd)] for i in range(len(command)-2))
            return await real_spawn(command,cwd,env,state,paths,pinned_fds=pinned_fds)
        assert action.stage=='coverage_review' and action.operation=='coverage-review/0'
        assert action.access.mode=='read_only' and not action.access.lease
        assert any(command[i:i+3]==['--ro-bind',str(cwd),str(cwd)] for i in range(len(command)-2))
        assert not any(command[i:i+3]==['--bind',str(cwd),str(cwd)] for i in range(len(command)-2))
        result=readonly.get(rid,'invocation/clarify/workspace/1')
        cleanup=readonly.get(rid,'candidate-cleanup/'+candidate['writer']['attempt'])
        assert cleanup['transport_attempt']==result['provider_receipt']['attempt']
        assert cleanup['status']=='cleaned' and cleanup['outcome']=='success'
        assert not Path(cleanup['supervisor']).exists()
        raise StopBeforeProcess()

    monkeypatch.setattr('auto_agents_2.managed_process.spawn_managed',inspect_launch)
    with pytest.raises(InternalWorkflowError,match="StopBeforeProcess"):
        await workflow.start(requirements_text='Implement a Python standard-library addition function; no UI or dependencies.')
    (_,writer,_),(rid,operation,claim)=witnessed
    assert workflow.store.get(rid,'provider-result/'+writer)
    assert workflow.store.get(rid,'infra/'+operation+'/codex')==claim
    assert workflow.store.get(rid,'provider-result/'+operation) is None
    assert workflow.store.run(rid)['status']=='PAUSED'
    assert not workflow.store.get(rid,'delivery/journal')
    assert not list((workflow.store.root/'processes').glob('*.json'))


@pytest.mark.parametrize('unexpected_completion',[False,True])
async def test_first_project_batch_never_integrates_after_review(scope,monkeypatch,unexpected_completion):
    from types import SimpleNamespace
    from auto_agents_2.codex_ordinary_scope import ReviewRecorded
    from auto_agents_2.errors import PolicyViolation
    from auto_agents_2.workspace import git

    workflow=engine(scope.project.parent,None)
    git(workflow.project,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid',
        'commit','--allow-empty','-m','test baseline')
    before=git(workflow.project,'rev-parse','HEAD')
    run=workflow.store.admit('unused-local-fixture',{},original_project=workflow.project)['id']
    active=scoped.FirstProject(workflow.store.root,run,workflow.config.load(),'not-used',(),None)

    def forbidden(*args,**kwargs):
        pytest.fail('Scoped first review reached an integration write')

    async def review_boundary(*args,**kwargs):
        if unexpected_completion:
            return 'candidate-commit-not-allowed-to-integrate'
        raise ReviewRecorded()

    monkeypatch.setattr(workflow,'_observed_task',review_boundary)
    monkeypatch.setattr(workflow.workspaces,'integrate',forbidden)
    monkeypatch.setattr(workflow.workspaces,'checkpoint',forbidden)
    witness=PolicyViolation if unexpected_completion else ReviewRecorded
    with scoped.project_scope(active),pytest.raises(witness):
        await workflow._develop(run,workflow.project,SimpleNamespace(tasks=[
            SimpleNamespace(id='T1',title='local one-task fixture',depends_on=[])]),{})
    assert git(workflow.project,'rev-parse','HEAD')==before
    assert workflow.store.get(run,'develop/done') is None
