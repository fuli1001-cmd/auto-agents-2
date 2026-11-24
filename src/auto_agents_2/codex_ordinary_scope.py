"""Bind an already-owned ordinary Codex review, never general login readiness."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .candidate_workspace import CandidateRef, CandidateWorkspace
from .codex_local_status import _approved_executable, _leaf_stamp
from .errors import PolicyViolation
from .provider_login_readiness import (
    LoginState,
    _configured_codex_backing,
    configured_startup_report,
    StartupLoginBlocked,
)
from .private_provider_backing import require_backing_path
from .util import digest

_ACTIVE = ContextVar('aa2_ordinary_isolated_codex', default=None)


class ReviewRecorded(Exception):
    """Stop at the ordinary review result; do not authorize later workflow."""


@dataclass(frozen=True)
class PendingCodexReview:
    state: Path
    run: str
    task: str
    operation: str
    candidate: CandidateRef
    pending: dict
    config: str
    provider: str
    selection: str
    leaf_stamp: tuple
    executable: object

    def owns(self, get):
        return get('develop/review-evidence/'+self.task)==self.pending

    def require_call(self, router, run, operation, workspace, access):
        if (router.store.root != self.state or run != self.run or operation != self.operation
                or access is None or access.mode != 'read_only' or access.purpose != 'implementation_review'
                or access.lease or access.candidate != self.candidate or access.input_seal != self.candidate.seal
                or workspace != Path(self.candidate.source)
                or digest(router.config.load().model_dump()) != self.config
                or router.store.get(run,'control/cancel')
                or router.store.get(run,'develop/review-evidence/'+self.task) != self.pending):
            raise PolicyViolation('Configured isolated Codex is not authorized for this call')


@dataclass(frozen=True)
class CodexMaterialRead:
    """The existing text challenge, bound to one pending isolated caller."""
    parent: object  # The exact ordinary reviewer or owner-bound first-project action.
    state: Path
    run: str
    operation: str
    workspace: Path
    owner_workspace: Path
    owner_access: object
    context: dict
    expected: tuple
    key: str

    @property
    def provider(self):
        return self.parent.provider

    @property
    def selection(self):
        return self.parent.selection

    @property
    def leaf_stamp(self):
        return self.parent.leaf_stamp

    @property
    def executable(self):
        return self.parent.executable

    def owns(self, get):
        return self.parent.owns(get) and get(self.key) is None

    def require_call(self, router, run, operation, workspace, access):
        if (router.store.root != self.state or run != self.run or operation != self.operation
                or workspace != self.workspace or access is not None or self.workspace.is_symlink()
                or any(self.workspace.iterdir())):
            raise PolicyViolation('Isolated material probe lost its controller-owned empty source')
        self.parent.require_call(router,run,self.parent.operation,self.owner_workspace,self.owner_access)


def active(state):
    scope = _ACTIVE.get()
    return scope if scope is not None and state == scope.state else None


@contextmanager
def ordinary_codex_scope(scope):
    token = _ACTIVE.set(scope)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def existing_target(engine, cfg, existing, explicit):
    """Check the exact next ordinary reviewer before startup changes any state."""
    if (existing is None or (explicit is not None and explicit!=cfg.active_provider)
            or cfg.providers[cfg.active_provider].kind!='codex'
            or existing['status'] not in {'RUNNING','PAUSED'} or existing['stage'] not in {'develop','review'}):
        return None
    rid = existing['id']
    if any(engine.store.get(rid,key) for key in ('control/cancel','recovery/active','replanning/pending',
            'delivery/journal','plan_revision/pending-handoff','environment/prerequisite-wait','environment/prerequisite-queue')):
        return None
    from .output_limit_recovery import Incident
    if Incident(engine.store,rid).active():
        return None
    with engine.store.connect() as db:
        states = engine.store.checkpoint_rows_db(db,rid,prefix='develop/task/')
    choices = [(key,saved) for key,saved in states if isinstance(saved,dict) and saved.get('phase')=='tested']
    if len(choices)!=1:
        return None
    key, saved = choices[0]
    task = key.removeprefix('develop/task/')
    pending = engine.store.get(rid,'develop/review-evidence/'+task)
    checks = saved.get('checks')
    if (not task or '/' in task or not isinstance(checks,list) or not saved.get('candidate')
            or not saved.get('observation_id') or saved.get('recovery_permit')
            or pending!={'phase':'pending','checks':checks,'observation':digest(checks)}):
        return None
    try:
        ref = CandidateRef.model_validate(saved['candidate'],strict=True)
        candidates = CandidateWorkspace(engine.store,None)
        record = candidates.record(ref)
        if (ref.run != rid or record['status'] != 'EXECUTION_AUTHORIZED'
                or record['spec']['task'] != task or record['spec']['operation'] != key
                or not record.get('skill_policy_ref') or record['skill_policy_ref'] != engine.store.get(rid,'skills/policy')
                or any(record.get(field) for field in ('parent','initialization','inspection_owner'))):
            return None
        candidates.verify_seal(ref,ref.seal)
    except (ValueError,KeyError,PolicyViolation):
        return None
    op = key + '/candidate-review/' + digest([ref.seal,saved['observation_id'],None])
    if (not engine.store.get(rid,'invocation/'+op)
            and engine.store.get(rid,'infra/'+op+'/'+cfg.active_provider)):
        raise PolicyViolation('Prior isolated Codex review launch is occupied; retain it without redispatch')
    return rid,task,op,ref,pending


async def validate_local(engine,cfg,existing,explicit):
    target = existing_target(engine,cfg,existing,explicit)
    if target is None:
        return None
    provider = cfg.active_provider
    selection = digest(['ordinary-codex-local-review',str(engine.store.root),provider,cfg.config_revision,target[0],target[2]])
    def observe_inputs():
        try:
            controller, backing = _configured_codex_backing(provider,engine.store.root,selection)
            private = require_backing_path(backing,state=controller,provider=provider,kind='codex',authorization_ref=selection)
            return _leaf_stamp(private/'auth.json'), _approved_executable(controller,cfg.providers[provider].binary,engine.store.root)
        except (PolicyViolation,OSError,ValueError):
            return None,None

    before = observe_inputs()
    status,guidance = await configured_startup_report(cfg,explicit,project_state=engine.store.root)
    if status.state is not LoginState.LOCAL_RECOGNIZED:
        raise StartupLoginBlocked(status.message()+'未启动或恢复任务，也未尝试其他 provider。',guidance=guidance)
    stamp, image = after = observe_inputs()
    # Readiness is only local. No synthetic VERIFIED state or authorization to switch provider.
    if (stamp is None or image is None or before!=after or engine.config.load()!=cfg
            or existing_target(engine,cfg,existing,explicit)!=target):
        raise PolicyViolation('Dedicated login or ordinary review changed during local readiness')
    rid, task, operation, ref, pending = target
    return PendingCodexReview(engine.store.root,rid,task,operation,ref,pending,digest(cfg.model_dump()),provider,
                              selection,stamp,image)
