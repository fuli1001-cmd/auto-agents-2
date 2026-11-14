"""Independent implementation observation for a same-source generator recheck."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_generator_checks import inspection_scope, validate_completed
from .candidate_workspace import CandidateRef, WorkspaceAccess
from .faults import StateConflict
from .models import CheckResult, Command, ReviewResult
from .util import digest
from .workspace import tree_hash

_dispatch = ContextVar('generator_implementation_review', default=None)


def require_dispatch(stage, workspace, rid, operation):
    active = _dispatch.get()
    if active is None or stage == 'material_probe':
        return
    engine, expected_run, key, record, task = active
    inputs = record['input']
    if (rid != expected_run or stage != 'review' or operation != inputs['operation']
            or str(workspace) != inputs['candidate']['source'] or record['phase'] != 'launched'):
        raise StateConflict('Implementation review dispatch differs from its exact episode')
    from .candidate_generator_recheck import require
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = engine.store.checkpoint_get_db(db, rid, key)
        require(engine.store, db, rid, value['binding'], engine.store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if engine.store.checkpoint_get_db(db, rid, key + '/review') != record:
            raise StateConflict('Implementation review dispatch reservation changed')
        require_materials(engine, db, rid, key, inputs, task)


def materials(engine, rid, key, task, plan, context):
    from .candidate_generator_recheck import require
    from .preview_evidence import PreviewEvidence
    store = engine.store
    ref, environment, checked = validate_completed(engine, rid, key)
    with store.connect() as db:
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if (store.checkpoint_get_db(db, rid, key + '/checks') != checked or task.model_dump() != value['task']
                or plan.model_dump() != value['plan']
                or store.checkpoint_get_db(db, rid, checked['producer']) != checked['observation']):
            raise StateConflict('Implementation review requires this episode completed formal checks')
        environment_record = store.checkpoint_get_db(db, rid, key + '/environment')
        if environment_record != checked['environment']:
            raise StateConflict('Implementation review environment changed')
    work = Path(ref.source)
    with inspection_scope(engine, rid, key):
        checks = [CheckResult.model_validate(row) for row in checked['checks']]
        commands = [Command.model_validate(row) for row in checked['commands']]
        production = {}
        problem = engine._verification_problem(rid, commands, checks, work, environment, phase='task', task=task,
            expected_source=tree_hash(work), production_out=production)
        if problem:
            # The exact failed evidence is retained; terminal recovery is a separate gate.
            store.checkpoint(rid, key + '/verification-problem', problem.model_dump())
            from .candidate_generator_failure import finish
            from .recovery import RecoveryNeeded
            raise RecoveryNeeded(finish(engine, rid, key, task, plan, context))
        observation = engine._verification_observation(commands, checks, environment, production)
        consumer = {**deepcopy(value['consumer']), 'candidate': ref.model_dump(), 'workspace': ref.source,
                    'source_hash': tree_hash(work), 'checks': checked['checks']}
        request = engine._implementation_review_context(rid, task, consumer, plan, context,
            consumer['implementation'], ref, observation, environment, record_outcome=False)
        preview = PreviewEvidence(engine).context(rid, work, plan, environment, task_id=task.id)
    return {'candidate': ref.model_dump(), 'checks': checked, 'request': request,
            'preview': preview, 'operation': key + '/implementation-review'}


def require_invocation(engine, rid, record, access):
    from .providers import ProviderRouter
    operation = record['input']['operation']
    invocation = engine.store.get(rid, 'invocation/' + operation, {})
    if (not invocation.get('result') or invocation.get('candidate_seal') != access.input_seal
            or invocation.get('workspace_access') != digest(access.model_dump())):
        raise StateConflict('Implementation review lost its exact readonly candidate invocation')
    if invocation.get('cleanup_record'):
        engine.sandbox.confirm_record(invocation['cleanup_record'])
    authority = engine.authority.receipt(rid, invocation['result'])
    ref = access.candidate
    request, schema = engine._prepare_invocation_context('review', record['input']['request'], ReviewResult,
        Path(ref.source), rid, operation, access)
    config = engine.config.load()
    execution = engine.agent.execution_identity('review') if isinstance(engine.agent, ProviderRouter) else None
    identities = engine.authority.invocation_identities('review', request, schema, Path(ref.source),
        config, tree_hash(Path(ref.source)), execution, invocation)
    if (authority['operation'] != operation or authority['basis'] != request['controller_review_basis']
            or authority['basis']['scope'] != 'implementation'
            or invocation.get('identity') not in identities
            or invocation.get('execution_provider', invocation.get('provider', config.active_provider)) != config.active_provider):
        raise StateConflict('Implementation review belongs to another operation or authority input')
    return invocation, authority


def require_materials(engine, db, rid, key, inputs, task):
    """Read-only final CAS: never rebuild an environment or refresh reviewed checks."""
    from .check_production import ProductionGap, observe
    from .environment import Environment
    from .evidence import reusable
    from .models import parse_plan
    from .preview_evidence import PreviewEvidence
    store = engine.store
    checked = inputs['checks']
    _, _, verified = validate_completed(engine, rid, key, db=db)
    if verified != checked:
        raise StateConflict('Reviewed completed check envelope changed')
    environment_record = checked['environment']
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    observation = environment_record['observation']
    expected = {key + '/checks': checked, checked['producer']: checked['observation'],
                key + '/environment': environment_record,
                key + '/environment-observation': observation, key + '/environment-raw': observation['native'],
                key + '/environment-result': observation['result_producer'],
                key + '/node-ci': environment_record['input']['node'],
                key + '/browser': environment_record['input']['browser']}
    if any(get(name) != value for name, value in expected.items()):
        raise StateConflict('Reviewed check/environment producer changed before publication')
    raw = environment_record['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    commands = [Command.model_validate(row) for row in checked['commands']]
    checks = [CheckResult.model_validate(row) for row in checked['checks']]
    work = Path(inputs['candidate']['source'])
    if not reusable(commands, checks, work, environment, engine.artifacts).allowed:
        raise StateConflict('Reviewed formal evidence is no longer valid')
    try:
        production = observe(get, commands, checks, work, environment, engine.artifacts, task=task, phase='task')
    except ProductionGap as exc:
        raise StateConflict('Reviewed production evidence changed') from exc
    observed = engine._verification_observation(commands, checks, environment,
        {'check_production': production} if production is not None else {})
    if observed != inputs['request']['verification_observation'] or tree_hash(work) != inputs['request']['source_hash']:
        raise StateConflict('Reviewed task source or production observation changed')
    preview = PreviewEvidence(engine).context(rid, work, parse_plan(get('plan')), environment, task_id=task.id)
    if preview != inputs['preview']:
        raise StateConflict('Reviewed task preview evidence changed')


async def review(engine, rid, key, task, plan, context):
    from .candidate_generator_recheck import require
    store = engine.store
    inputs = materials(engine, rid, key, task, plan, context)
    ref = CandidateRef.model_validate(inputs['candidate'])
    access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        _, _, checked = validate_completed(engine, rid, key, db=db)
        if checked != inputs['checks']:
            raise StateConflict('Review reservation lost its validated formal check envelope')
        if (store.checkpoint_get_db(db, rid, key + '/checks') != inputs['checks']
                or store.checkpoint_get_db(db, rid, key + '/environment') != inputs['checks']['environment']):
            raise StateConflict('Review reservation cannot replace its previously validated check/environment inputs')
        old = store.checkpoint_get_db(db, rid, key + '/review')
        if old is not None:
            if old.get('input') != inputs:
                raise StateConflict('Independent review cannot refresh its original request')
            if not store.checkpoint_get_db(db, rid, 'invocation/' + inputs['operation'], {}).get('result'):
                raise StateConflict('Independent review outcome is unknown; do not dispatch again')
            record = old
        else:
            record = {'version': 1, 'phase': 'launched', 'input': inputs}
            store._put(db, rid, key + '/review', record)
    with inspection_scope(engine, rid, key):
        if old is not None:
            require_invocation(engine, rid, record, access)
        token = _dispatch.set((engine, rid, key, record, task))
        try:
            result = await engine._invoke('review', inputs['request'], ReviewResult, Path(ref.source), rid,
                inputs['operation'], fresh=True, interactive_retry=False, workspace_access=access,
                _persisted_only=old is not None)
        finally:
            _dispatch.reset(token)
        invocation, authority = require_invocation(engine, rid, record, access)
        if invocation['result'] != result.model_dump():
            raise StateConflict('Independent review returned another result than its durable invocation')
        if materials(engine, rid, key, task, plan, context) != inputs:
            raise StateConflict('Independent review inputs changed after the invocation')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            require_materials(engine, db, rid, key, inputs, task)
            if (store.checkpoint_get_db(db, rid, key + '/review') != record
                    or store.checkpoint_get_db(db, rid, 'invocation/' + inputs['operation']) != invocation
                    or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(result.model_dump())) != authority):
                raise StateConflict('Independent review inputs changed before observation publication')
            completed = {'version': 1, 'phase': 'approved' if result.approved else 'rejected', 'input': inputs,
                         'invocation': invocation, 'authority': authority, 'review': result.model_dump()}
            if old is not None and old['phase'] != 'launched' and old != completed:
                raise StateConflict('Completed independent review observation changed')
            store._put(db, rid, key + '/review', completed)
    return result
