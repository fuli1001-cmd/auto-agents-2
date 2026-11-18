"""Retain recognized dependency failures for the normal independent diagnosis path."""
from .candidate_environment_failure import diagnosis_binding, require_diagnosis_source, require_owner
from .faults import StateConflict
from .util import digest


def retain(engine, rid, task, plan, saved, error):
    """Bind the actual post-command scene; this does not authorize another action."""
    from .candidate_initial_resolution import PREFIX
    from .candidate_initial_resolution import diagnosis_binding as initial_binding
    from .errors import DependencyResolutionError
    from .review_authority import source_identity
    initial = engine.store.get(rid, PREFIX + saved.get('candidate', {}).get('id', ''))
    if (not isinstance(error, DependencyResolutionError)
            or error.evidence.get('classification') not in {'declared_resolution', 'solver_crash'}
            or not initial and not any(name in error.evidence for name in ('candidate_failed_generator', 'candidate_failed_installation'))):
        raise StateConflict('Recognized candidate resolution failure lacks a completed owned source observation')
    if saved.get('recovery_permit'):
        raise StateConflict('A repeated resolution failure needs its previous action terminal handoff; preserve both observations')
    state = engine.store.get(rid, 'task_state/' + task.id)
    identity = digest(['recognized_resolution', rid, task.id, saved['candidate'], error.evidence])
    pending = {'identity': identity, 'requirement': {'evidence': error.evidence}}
    binding = (initial_binding(engine, rid, identity, plan, task, saved, error) if initial is not None else
               diagnosis_binding(engine, rid, pending, plan, task, saved))
    binding = {**binding, 'admission_kind': 'recognized_resolution'}
    if not state or str(state.get('revision')) != binding['candidate_record']['spec']['revision']:
        raise StateConflict('Recognized resolution failure task revision differs from its authored source')
    failed = {**saved, 'phase': 'rejected', 'source_hash': binding['source_hash'],
        'candidate_environment_failure': binding, 'environment_error': str(error),
        'environment_failure': {**error.evidence, 'source_hash': binding['source_hash']}}
    failure = engine._task_failure(rid, task, failed, kind='environment', step='environment', record_outcome=False)
    failure = failure.model_copy(update={'evidence': {**failure.evidence, 'candidate_environment_failure': binding}})
    owner = {'version': 1, 'phase': 'retained', 'binding': binding, 'consumer': failed,
             'task_state': state, 'direct_failure': failure.model_dump()}
    archive_key = 'candidate/environment-failures/' + task.id + '/recognized-' + identity
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        def get(name):
            return (engine.store._submitted_answers(db, rid) if name == 'authority/submitted-answers'
                    else engine.store.checkpoint_get_db(db, rid, name))
        origins = {'origins': get('task_origins') or {}, 'budgets': {
            name.removeprefix('rounds/'): value for name, value in engine.store.checkpoint_rows_db(db, rid, prefix='rounds/')
            if name != 'rounds/delivery'}}
        if (get(binding['task_key']) != saved or get(binding['state_key']) != state
                or get('recovery/active') is not None or get(binding['owner']) is not None or get(archive_key) is not None
                or source_identity(get) != binding['authority_sources'] or origins != binding['origin_state']):
            raise StateConflict('Recognized resolution failure changed before its retained consumer publication')
        require_diagnosis_source(engine.authoring.candidates, binding)
        engine.store._put(db, rid, binding['task_key'], failed)
        engine.store._put(db, rid, binding['owner'], owner)
        engine.store._put(db, rid, archive_key, failed)
    return failed, failure


def observe(engine, rid, task, saved, failure):
    """No check ran: retain one progress observation without rewriting budgets."""
    binding = saved['candidate_environment_failure']
    with engine.store.connect() as db:
        require_owner(engine.store, db, rid, binding)
    origin = task.origin_id or task.id
    result = engine.convergence.observe(rid, origin, saved['observation_id'], approved=False, phase='environment',
        budget=binding['origin_state']['budgets'][origin], receipt_context={
            'recognized_resolution': binding, 'consumer': saved, 'failure': failure.model_dump()})
    with engine.store.connect() as db:
        require_owner(engine.store, db, rid, binding)
    return result


def validate_progress(store, db, rid, context, budget, token, approved, phase):
    binding = (context or {}).get('recognized_resolution')
    if binding is None:
        return
    owner = require_owner(store, db, rid, binding)
    consumer = context.get('consumer', {})
    origin = binding['candidate_record']['spec']['origin']
    if (owner.get('phase') != 'retained' or owner.get('direct_failure') != context.get('failure')
            or owner.get('consumer') != consumer or consumer.get('observation_id') != token
            or budget != binding['origin_state']['budgets'].get(origin) or approved or phase != 'environment'):
        raise StateConflict('Recognized resolution progress lost its exact retained owner and unchanged budget')


def reenter(engine, rid, task, base, plan, saved):
    from .recovery import FailureRecord
    binding = saved.get('candidate_environment_failure')
    if not binding:
        return None
    recognized = (binding.get('admission_kind') == 'recognized_resolution'
        or binding.get('capture_record', {}).get('input', {}).get('failure', {}).get('classification')
            in {'declared_resolution', 'solver_crash'})
    if not recognized:
        return None
    owner = engine.store.get(rid, binding['owner'], {})
    if not isinstance(owner, dict) or not owner.get('direct_failure'):
        raise StateConflict('Recognized resolution source lost its retained failure owner')
    if owner['phase'] == 'dispatched' and saved.get('recovery_permit'):
        return None  # Normal independently authorized repair entry validates it again.
    with engine.store.connect() as db:
        require_owner(engine.store, db, rid, binding)
        if (owner != engine.store.checkpoint_get_db(db, rid, binding['owner']) or owner['phase'] != 'retained'
                or saved.get('recovery_permit') or saved.get('base') != base
                or digest(task.model_dump()) != binding['candidate_record']['spec']['contracts']['task']
                or digest(plan.model_dump()) != binding['candidate_record']['spec']['contracts']['plan']):
            raise StateConflict('Retained resolution failure cannot reopen another task, plan or recovery action')
    failure = FailureRecord.model_validate(owner['direct_failure'])
    observe(engine, rid, task, saved, failure)
    return failure


def submit(engine, rid, failure):
    """The existing submit action atomically attaches this retained source owner."""
    binding = failure.evidence.get('candidate_environment_failure')
    if not binding:
        return False
    store = engine.store
    if failure.evidence.get('resolution_diagnosis'):
        from .resolution_diagnosis import _receipt
        record = _receipt(engine.recovery_policy, rid, failure)
        if not record or record.get('candidate_source') != binding:
            raise StateConflict('Unknown resolution admission lost its explicit source receipt')
        with store.connect() as db:
            require_owner(store, db, rid, binding)
        return False
    owner = store.get(rid, binding['owner'], {})
    if not isinstance(owner, dict) or not owner.get('direct_failure'):
        raise StateConflict('Recognized resolution submit lost its typed retained owner; legacy fallback is forbidden')
    def stable(raw):
        return {name: value for name, value in raw.items() if name not in {'version', 'observation_id'}}
    if stable(failure.model_dump()) != stable(owner['direct_failure']):
        raise StateConflict('Resolution submit does not match its retained failure')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = require_owner(store, db, rid, binding)
        active = store.checkpoint_get_db(db, rid, 'recovery/active')
        if current != owner:
            raise StateConflict('Resolution submit owner changed')
        if active:
            if stable(active['failure']) != stable(failure.model_dump()):
                raise StateConflict('Another resolution recovery is pending')
            return True
        if owner['phase'] != 'retained':
            raise StateConflict('This retained failure already handed off its action; do not reopen it')
        number = store.checkpoint_get_db(db, rid, 'recovery/count/' + failure.id, 0) + 1
        observed = failure.model_copy(update={'version': 2,
            'observation_id': failure.observation_id or digest([rid, failure.id, number])})
        history = f'recovery/failures/{failure.id}/{number}'
        if store.checkpoint_get_db(db, rid, history) is not None:
            raise StateConflict('Resolution failure history already exists')
        store._put(db, rid, 'recovery/active', {'version': 2, 'failure': observed.model_dump(), 'attempt': number})
        store._put(db, rid, history, observed.model_dump())
        store._put(db, rid, 'recovery/count/' + failure.id, number)
        store._put(db, rid, binding['owner'], {**owner, 'phase': 'admitted'})
        store._event(db, rid, 'recovery.requested', {'failure': failure.id, 'owner': failure.origin_id,
            'component': failure.component, 'kind': failure.kind, 'observation': observed.observation_id})
    from .faults import route_failure
    store.record_fault(rid, {'failure': failure.id, 'observation': observed.observation_id, **route_failure(failure).model_dump()})
    return True
