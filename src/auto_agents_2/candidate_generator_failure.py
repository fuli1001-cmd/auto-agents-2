"""Freeze a real inspection refusal before its separate permit/cycle handoff."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_generator_checks import inspection_scope, validate_completed
from .candidate_generator_recheck import require
from .candidate_workspace import WorkspaceAccess
from .faults import StateConflict
from .models import CheckResult, Command, TaskSpec
from .util import digest
from .workspace import tree_hash

_publication = ContextVar('generator_inspection_failure_publication', default=None)


def progress_token(key):
    return ['generator-inspection', key]


def verify_failure_archive(store, db, failure):
    from .artifacts import ArtifactStore
    from .diagnostics import references
    artifacts = ArtifactStore(store.root)
    for reference in references(failure):
        registered = db.execute('SELECT 1 FROM artifact_kinds WHERE hash=?', (reference['hash'],)).fetchone()
        edges = db.execute('SELECT 1 FROM artifact_edges WHERE parent=?', (reference['hash'],)).fetchone()
        if registered or edges or 'kind' in reference and 'bytes' in reference:
            artifacts.bytes(reference)


def require_rejected_review(engine, db, rid, key, value, failure, ref):
    if failure['review'] is None:
        return
    from .candidate_generator_review import require_invocation, require_materials
    access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
    with inspection_scope(engine, rid, key):
        require_materials(engine, db, rid, key, failure['review']['input'], TaskSpec.model_validate(value['task']))
        invocation, authority = require_invocation(engine, rid, failure['review'], access)
    if invocation != failure['review']['invocation'] or authority != failure['review']['authority']:
        raise StateConflict('Rejected independent invocation changed before publication or terminal replay')


def terminal_record(value, key, failure, progress):
    from .candidate_generator_recheck import input_hash
    task = value['task']['id']
    outcome = {'expected_tasks': [task], 'tasks': {task: {'status': 'failed',
        'kind': failure['failure']['kind'], 'evidence': value['binding']['task_key'],
        'observation': digest(failure['failure']['evidence'])}}}
    return {'version': 1, 'input': digest(value), 'failure': failure,
            'consumer': failure['consumer'], 'state': {**value['state'], 'evidence': 'failed'},
            'permit': {**value['permit'], 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)},
            'cycle': {**value['cycle'], 'phase': 'completed', 'outcomes': outcome}, 'progress': progress,
            'owner': {**value['previous_owner'], 'phase': 'completed', 'inspection': key,
                      'inspection_input': input_hash(value),
                      'terminal': key + '/terminal'}}


def terminal_preimages(store, db, rid, key, value, owner):
    """Allow only this terminal's exact controlled postimages when reading history."""
    terminal = store.checkpoint_get_db(db, rid, key + '/terminal')
    if terminal is None:
        return {}, owner
    from .candidate_generator_recheck import input_hash
    failure = store.checkpoint_get_db(db, rid, key + '/failure')
    origin = value['task'].get('origin_id') or value['task']['id']
    receipt_key = 'automation/observations/' + origin + '/' + digest(progress_token(key))
    progress = store.checkpoint_get_db(db, rid, receipt_key, {})
    before = value['origin_state']['budgets'][origin]
    after = {**before, 'stalled': progress.get('state', {}).get('stalled', 0)}
    if (failure is None or failure.get('episode') != digest(value)
            or failure.get('checks') != store.checkpoint_get_db(db, rid, key + '/checks')
            or failure.get('review') is not None and failure['review'] != store.checkpoint_get_db(db, rid, key + '/review')
            or progress.get('token') != progress_token(key) or progress.get('budget_before') != before
            or progress.get('budget_after') != after or progress.get('approved') is not False
            or progress.get('phase') != 'checks' or progress.get('context') != {
                'generator_inspection': key, 'failure': digest(failure)}
            or store.checkpoint_get_db(db, rid, 'automation/progress/' + origin) != progress.get('state')
            or store.checkpoint_get_db(db, rid, 'rounds/' + origin) != after):
        raise StateConflict('Completed inspection lost its unique progress/budget postimage')
    expected = terminal_record(value, key, failure, progress)
    expected['owner']['inspection_input'] = input_hash(value)
    if terminal != expected or owner != expected['owner']:
        raise StateConflict('Completed inspection terminal receipt changed')
    verify_failure_archive(store, db, failure)
    replacements = {value['binding']['task_key']: (expected['consumer'], value['consumer']),
                    value['binding']['state_key']: (expected['state'], value['state']),
                    value['permit_key']: (expected['permit'], value['permit']),
                    value['cycle_key']: (expected['cycle'], value['cycle']),
                    'rounds/' + origin: (after, before)}
    if any(store.checkpoint_get_db(db, rid, name) != pair[0] for name, pair in replacements.items()):
        raise StateConflict('Completed inspection consumer/permit/cycle changed')
    original_owner = {**value['previous_owner'], 'phase': 'generator_recheck', 'inspection': key,
                      'inspection_input': input_hash(value)}
    return {name: pair[1] for name, pair in replacements.items()}, original_owner


def publication_updates(store, db, rid, context, progress):
    active = _publication.get()
    if active is None or active[:2] != (str(store.root), rid):
        raise StateConflict('Inspection failure has no owned terminal publication')
    _, _, engine, key, failure = active
    if context != {'generator_inspection': key, 'failure': digest(failure)}:
        raise StateConflict('Inspection progress belongs to another failure')
    value = store.checkpoint_get_db(db, rid, key)
    require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
    ref, _, checked = validate_completed(engine, rid, key, db=db)
    origin = value['task'].get('origin_id') or value['task']['id']
    before = value['origin_state']['budgets'][origin]
    if (progress.get('token') != progress_token(key) or progress.get('approved') is not False
            or progress.get('phase') != 'checks' or progress.get('context') != context
            or progress.get('budget_before') != before
            or progress.get('budget_after') != {**before, 'stalled': progress.get('state', {}).get('stalled', 0)}):
        raise StateConflict('Inspection refusal progress changed its exact observation or round budget')
    if (checked != failure['checks'] or store.checkpoint_get_db(db, rid, key + '/failure') != failure
            or store.checkpoint_get_db(db, rid, key + '/terminal') is not None
            or failure['review'] is not None and store.checkpoint_get_db(db, rid, key + '/review') != failure['review']):
        raise StateConflict('Inspection refusal changed before terminal publication')
    verify_failure_archive(store, db, failure)
    require_rejected_review(engine, db, rid, key, value, failure, ref)
    from .candidate_generator_recheck import input_hash
    terminal = terminal_record(value, key, failure, progress)
    terminal['owner']['inspection_input'] = input_hash(value)
    return {key + '/terminal': terminal, value['binding']['owner']: terminal['owner'],
            value['binding']['task_key']: terminal['consumer'], value['binding']['state_key']: terminal['state'],
            value['permit_key']: terminal['permit'], value['cycle_key']: terminal['cycle']}


def finish(engine, rid, key, task, plan, context):
    """One progress transaction owns the refusal, task, original permit and cycle."""
    from .recovery import FailureRecord
    store = engine.store
    value = store.get(rid, key)
    if task.model_dump() != value['task'] or plan.model_dump() != value['plan']:
        raise StateConflict('Inspection failure continuation changed its task or plan contract')
    terminal = store.get(rid, key + '/terminal')
    if terminal is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            ref, _, _ = validate_completed(engine, rid, key, db=db)
            require_rejected_review(engine, db, rid, key, value, terminal['failure'], ref)
        return FailureRecord.model_validate(terminal['failure']['failure'])
    failure = retain(engine, rid, key, task, plan, context)
    ref, environment, checked = validate_completed(engine, rid, key)
    commands = [Command.model_validate(row) for row in checked['commands']]
    checks = [CheckResult.model_validate(row) for row in checked['checks']]
    origin = task.origin_id or task.id
    with inspection_scope(engine, rid, key):
        engine._replan_checks(rid, 'task/' + origin, commands, checks, Path(ref.source), environment, defer_task_states=True)
    observation = store.get(rid, 'replanning/evidence/task/' + origin)
    token = _publication.set((str(store.root), rid, engine, key, failure))
    try:
        engine.convergence.observe(rid, origin, progress_token(key), observation, approved=False, phase='checks',
            budget=value['origin_state']['budgets'][origin],
            receipt_context={'generator_inspection': key, 'failure': digest(failure)})
    finally:
        _publication.reset(token)
    return FailureRecord.model_validate(failure['failure'])


def retain(engine, rid, key, task, plan, context):
    store = engine.store
    ref, environment, checked = validate_completed(engine, rid, key)
    value = store.get(rid, key)
    if value['task'] != task.model_dump() or value['plan'] != plan.model_dump():
        raise StateConflict('Inspection refusal changed its authorized task contract')
    with inspection_scope(engine, rid, key):
        checks = [CheckResult.model_validate(row) for row in checked['checks']]
        commands = [Command.model_validate(row) for row in checked['commands']]
        source = tree_hash(Path(ref.source))
        failure = engine._verification_problem(rid, commands, checks, Path(ref.source), environment,
            phase='task', task=task, expected_source=source)
        review = None
        consumer = {name: deepcopy(item) for name, item in value['consumer'].items()
                    if name not in {'candidate_environment_failure', 'environment_error', 'environment_failure'}}
        consumer.update(candidate=ref.model_dump(), workspace=ref.source, source_hash=source,
                        checks=checked['checks'], phase='rejected', generator_inspection_failure=key)
        if failure is None:
            from .candidate_generator_review import materials, require_invocation
            review = store.get(rid, key + '/review', {})
            if review.get('phase') != 'rejected' or review.get('input') != materials(engine, rid, key, task, plan, context):
                raise StateConflict('Inspection refusal has neither failed checks nor an exact rejected review')
            access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
            invocation, authority = require_invocation(engine, rid, review, access)
            if review.get('invocation') != invocation or review.get('authority') != authority or review['review']['approved']:
                raise StateConflict('Rejected review no longer matches its independent invocation')
            consumer['review'] = review['review']
            failure = engine._task_failure(rid, task, consumer, kind='review', step='review', record_outcome=False)
        result = {'version': 1, 'phase': 'retained', 'episode': digest(value), 'candidate': ref.model_dump(),
                  'source_hash': source, 'checks': checked, 'review': review, 'consumer': consumer,
                  'failure': failure.model_dump()}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            _, _, current = validate_completed(engine, rid, key, db=db)
            if current != checked or review is not None and store.checkpoint_get_db(db, rid, key + '/review') != review:
                raise StateConflict('Inspection refusal evidence changed before retention')
            old = store.checkpoint_get_db(db, rid, key + '/failure')
            if old not in (None, result):
                raise StateConflict('Inspection already retained another refusal; never overwrite it')
            store._put(db, rid, key + '/failure', result)
        return result
