"""Historical first-project ownership; never a normal provider entry point."""
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from .artifacts import ArtifactStore
from .authoring import registered_author_schema
from .candidate_workspace import CandidateWorkspace
from .codex_local_status import _approved_executable, _leaf_stamp
from .errors import PolicyViolation
from .models import EvidencePlanReview, ReviewResult, strict_schema
from .native_ordinary_owner import ordinary_owner
from .private_provider_backing import require_backing_path
from .provider_login_readiness import (
    LoginState, StartupLoginBlocked, _configured_codex_backing, configured_startup_report,
)
from .provider_permissions import invocation_role
from .util import digest
from .workflow_authority import WorkflowAuthority

_ACTIVE = ContextVar('aa2_first_codex_project', default=None)
_WRITERS = {'clarify':'specification','provider_research':'research','design':'architecture','plan':'initial_plan'}
_REVIEWERS = {
    ('coverage_review','coverage_review'): ('clarify', 'assessment', ReviewResult),
    ('review','research_review'): ('provider_research', 'research', ReviewResult),
    ('review','design_review'): ('design', 'design', ReviewResult),
    ('review','plan_review'): ('plan', 'plan', EvidencePlanReview),
}


def active(store, run):
    selected = _ACTIVE.get()
    if selected is not None and (selected.state, selected.run) == (store.root,run):
        return selected


@contextmanager
def project_scope(selected):
    token = _ACTIVE.set(selected)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def _login_inputs(engine, cfg, selection):
    try:
        state, backing = _configured_codex_backing(cfg.active_provider,engine.store.root,selection)
        private = require_backing_path(backing,state=state,provider=cfg.active_provider,kind='codex',
                                      authorization_ref=selection)
        exe = _approved_executable(state,cfg.providers[cfg.active_provider].binary,engine.store.root)
        return _leaf_stamp(private/'auth.json'), exe
    except (PolicyViolation,OSError,ValueError):
        return None,None


async def recognize(engine,cfg,provider,source):
    if (not cfg.retired_dedicated_login or cfg.providers[cfg.active_provider].kind!='codex'
            or provider not in (None,cfg.active_provider) or source and source.startswith(('http://','https://'))
            or engine.store.current() is not None):
        return None
    selection=digest(['first-codex-project',str(engine.store.root),cfg.active_provider,cfg.config_revision])
    before = _login_inputs(engine,cfg,selection)
    if None in before:
        return None  # Use existing readiness refusal and login guidance.
    status,guidance = await configured_startup_report(cfg,provider,project_state=engine.store.root)
    if status.state is not LoginState.LOCAL_RECOGNIZED:
        raise StartupLoginBlocked(status.message()+'未启动迭代，也未尝试其他 provider。',guidance=guidance)
    after = _login_inputs(engine,cfg,selection)
    if before!=after or None in after or engine.config.load()!=cfg:
        raise PolicyViolation('Selected dedicated Codex login changed during local readiness')
    for stage in (*_WRITERS,'coverage_review','implement','review'):
        engine.config.resolve(stage,cfg.active_provider,isolated_native=True)
    return cfg,selection,*after


@dataclass(frozen=True)
class FirstProject:
    state: Path
    run: str
    config: object
    selection: str
    leaf_stamp: tuple
    executable: object

    @property
    def provider(self):
        return self.config.active_provider

    def require(self, router):
        cfg = router.config.load()
        if cfg == self.config:
            return
        # Normal bootstrap can select and persist the sole existing target,
        # recording it on the run. No provider/profile change is admitted.
        run = router.store.run(self.run)
        delivery = self.config.delivery.model_copy(update={'target_branch':cfg.delivery.target_branch})
        if (self.config.delivery.target_branch or not cfg.delivery.target_branch
                or run['data'].get('target_branch')!=cfg.delivery.target_branch
                or cfg!=self.config.model_copy(update={'delivery':delivery,
                    'config_revision':self.config.config_revision+1})):
            raise PolicyViolation('First isolated Codex project configuration changed')


@dataclass(frozen=True)
class ProjectAction:
    project: FirstProject
    stage: str
    operation: str
    access: object
    workspace: Path
    owner: dict
    rows: dict

    @property
    def state(self):
        return self.project.state

    @property
    def run(self):
        return self.project.run

    @property
    def provider(self):
        return self.project.provider

    @property
    def selection(self):
        return self.project.selection

    @property
    def leaf_stamp(self):
        return self.project.leaf_stamp

    @property
    def executable(self):
        return self.project.executable

    def owns(self,get):
        return all(get(key)==value for key,value in self.rows.items())

    def owns_launch(self,get):
        if not self.owns(get):
            return False
        if self.owner['role']!='author':
            return True
        reservation=get('candidate-dispatch/'+self.access.lease) or {}
        return (reservation.get('attempt')==self.owner['attempt']
                and reservation.get('status')=='reserved'
                and reservation.get('provider')==self.provider)

    def require_call(self,router,run,operation,workspace,access):
        self.project.require(router)
        if ((router.store.root,run,operation,workspace,access)
                !=(self.state,self.run,self.operation,self.workspace,self.access)
                or router.store.run(run)['status']!='RUNNING'
                or not self.owns(lambda key:router.store.get(run,key))):
            raise PolicyViolation('First isolated Codex action lost its original controller consumer')


def bind_action(project,router,stage,context,schema,workspace,run,operation,fresh,access):
    project.require(router)
    if not fresh or access is None or access.candidate is None:
        raise PolicyViolation('First isolated Codex project requires an existing exact candidate action')
    ref=access.candidate
    candidates=CandidateWorkspace(router.store,None)
    data=candidates.record(ref)
    spec=data['spec']
    key=candidates._key(ref.id)
    purpose=access.purpose
    policy=router.store.get(run,'skills/policy')
    if (run!=project.run or ref.run!=run or not policy or workspace!=Path(ref.source)
            or data.get('skill_policy_ref')!=policy or any(data.get(name) for name in
                ('parent','initialization','inspection_owner','pending_derivation'))):
        raise PolicyViolation('First isolated Codex action cannot borrow another candidate or recovery scope')
    rows={key:data,'skills/policy':policy,'control/cancel':None}
    if router.store.get(run,'control/cancel') is False:
        rows['control/cancel']=False
    if (stage,purpose) in {('implement','implementation'),('review','implementation_review')}:
        owner=ordinary_owner(router,stage,context,schema,workspace,run,operation,fresh,access,policy)
        task_key='develop/task/'+spec['task']
        rows[task_key]=router.store.get(run,task_key)
        if not owner:
            raise PolicyViolation('First isolated project lost the ordinary implementation task owner')
        rows[owner['producer']]=router.store.get(run,owner['producer'])
    else:
        author=access.mode=='candidate_write'
        if author:
            source_stage=stage
            source_purpose=_WRITERS.get(stage)
            if source_purpose!=purpose or registered_author_schema(stage,purpose,spec) is not schema:
                raise PolicyViolation('First isolated Codex writer purpose is not registered for this project')
        else:
            review=_REVIEWERS.get((stage,purpose))
            if review is None:
                raise PolicyViolation('First isolated Codex independent review purpose is not registered for this project')
            source_stage, field, wire=review
            source_purpose=_WRITERS[source_stage]
        stage_key='candidate/'+source_stage
        consumer=router.store.get(run,stage_key,{})
        if (spec['stage']!=source_stage or spec['purpose']!=source_purpose or spec['operation']!=source_stage
                or consumer.get('spec')!=spec or consumer.get('integrated')):
            raise PolicyViolation('First isolated Codex action lost its original stage owner')
        rows[stage_key]=consumer
        if author:
            producer='authoring/'+digest([spec['operation'],spec['generation']])
            retained=router.store.get(run,producer,{})
            if (retained.get('status')!='dispatched' or retained.get('candidate')!=ref.model_dump()
                    or retained.get('access')!=access.model_dump()
                    or any(context.get(k)!=v for k,v in retained.get('context',{}).items())):
                raise PolicyViolation('First isolated Codex writer lost its staged request or lease')
            attempt=retained['attempt']
            rows[producer]=retained
        else:
            expected_op={'provider_research':'research-review','design':'design/review/'+ref.seal['hash'],
                         'plan':'plan-review'}.get(source_stage)
            if (data['status']!='EXECUTION_AUTHORIZED' or consumer.get('candidate')!=ref.model_dump()
                    or (not re.fullmatch(r'coverage-review/[0-9]+', operation) if source_stage=='clarify'
                        else operation!=expected_op)
                    or context.get(field)!=consumer.get('document' if source_stage=='provider_research' else 'metadata')
                    or consumer.get('review')):
                raise PolicyViolation('First isolated Codex reviewer lost its staged candidate or request')
            authority=WorkflowAuthority(SimpleNamespace(store=router.store,config=router.config,
                                                       artifacts=ArtifactStore(router.store.root)))
            expected, exact=authority.prepare(run,stage,context,wire,workspace,operation)
            if (schema is not exact or any(context.get(name)!=expected.get(name)
                    for name in ('controller_review_basis','controller_review_reading'))):
                raise PolicyViolation('First isolated Codex reviewer requires its exact controller schema and basis')
            if source_stage=='provider_research' and (context['research'].get('sources') or context.get('retrieved_sources')):
                raise PolicyViolation('First isolated Codex project cannot acquire external research sources')
            attempt=digest([operation,ref.seal])
        role=invocation_role(stage,access,candidates,run=run,operation=operation,attempt=attempt)
        cfg=router.config.load()
        owner={'version':1,'run':run,'operation':operation,'stage':stage,'role':role,'attempt':attempt,
               'provider':project.provider,'kind':'codex','level':cfg.efforts.get(stage,cfg.efforts.get('review','balanced')),
               'policy':policy,'access':digest(access.model_dump()),'source_seal':access.input_seal,
               'request':digest([context,strict_schema(schema)]),'candidate':digest(data),
               'stage_owner':digest(consumer)}
    action=ProjectAction(project,stage,operation,access,workspace,owner,rows)
    action.require_call(router,run,operation,workspace,access)
    return action
