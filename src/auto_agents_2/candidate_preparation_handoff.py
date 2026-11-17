"""Freeze the existing normal task merge input; reservation performs no Git write."""
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_success import require_completed_db
from .candidate_task_handoff import expected_entries, expected_modes, snapshot
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .util import digest


def require_reserved(engine, db, rid, task, plan, saved, context, integration):
    """Read the original reservation; never sample a new before after Git."""
    from .candidate_task_handoff import verify_after
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    pointer = store.checkpoint_get_db(db, rid, key + '/task-integration-input')
    try:
        value = engine.artifacts.json(pointer)
        commit = require_completed_db(engine, db, rid, task, plan, saved, context)
        entries = expected_entries(engine, integration, value['before'], commit, saved['base'])
        if (value != {'version': 1, 'candidate': ref.model_dump(), 'consumer': saved,
                'task': task.model_dump(), 'plan': digest(plan.model_dump()),
                'success_input': store.checkpoint_get_db(db, rid, key + '/task-success-input'),
                'success': store.checkpoint_get_db(db, rid, key + '/task-success'),
                'before': value['before'], 'commit': commit, 'expected_entries': entries,
                'expected_modes': expected_modes(engine, saved, value['before'], entries)}
                or integration != store.root / 'worktrees' / rid / 'integration'
                or value['before']['path'] != str(integration) or value['before']['head'] != saved['base']
                or not _registered(engine, db, rid, pointer, value)):
            raise StateConflict('Preparation task handoff lost its exact original accepted input')
        proposal = {'version': 1, 'success': digest(value['success']), 'consumer': saved,
            'before': value['before'], 'commit': commit, 'expected_entries': entries,
            'expected_modes': value['expected_modes']}
        record = store.checkpoint_get_db(db, rid, key + '/task-integration')
        intent = store.checkpoint_get_db(db, rid, key + '/task-integration/intent')
        if intent is not None and engine.artifacts.json(intent) != proposal:
            raise StateConflict('Preparation task merge replaced its normal fixed intent')
        if record is None:
            if snapshot(engine, integration, saved['base']) != value['before']:
                raise StateConflict('Preparation task integration changed before its first merge')
        else:
            phase = record.get('phase')
            if (phase not in {'prepared', 'completed'} or intent is None
                    or record != {**proposal, 'phase': phase, 'intent': intent,
                                  **({'after': record.get('after')} if phase == 'completed' else {})}):
                raise StateConflict('Preparation task handoff journal changed its original intent')
            from .skill_origin import observe_git
            if phase == 'prepared' and observe_git(integration, 'rev-parse', 'HEAD') == saved['base']:
                if snapshot(engine, integration, saved['base']) != value['before']:
                    raise StateConflict('Preparation task merge cannot overwrite a changed preimage')
            else:
                verify_after(engine, record)
        return value
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation task handoff evidence is missing or corrupt; do not recreate it') from exc


def integrate(engine, rid, task, plan, saved, context, integration):
    """Use the existing controlled task merge and its exact Git/Store recovery."""
    from .candidate_task_handoff import integrate as normal_integrate
    integration = Path(integration)
    key, store = PREFIX + saved['candidate']['id'], engine.store
    if store.get(rid, key + '/task-integration-input') is None:
        if (store.get(rid, key + '/task-integration') is not None
                or store.get(rid, key + '/task-integration/intent') is not None):
            raise StateConflict('Existing task merge lost its original input; do not capture again')
        reserve(engine, rid, task, plan, saved, context, integration)
    with store.connect() as db:
        db.execute('BEGIN')
        value = require_reserved(engine, db, rid, task, plan, saved, context, integration)
        current = store.checkpoint_get_db(db, rid, key + '/task-integration')
        if current is not None and current['phase'] == 'completed':
            # require_reserved already consumed the original intent, full task
            # evidence and exact completed checkout in this read snapshot.
            return current['after']
    def require(actual_engine, actual_run, actual_task, actual_saved, *, transaction):
        if (actual_engine is not engine or actual_run != rid or actual_task != task or actual_saved != saved
                or require_reserved(engine, transaction, rid, task, plan, saved, context, integration) != value):
            raise StateConflict('Task merge attempted a different preparation consumer')
        return value['commit']
    def publication(db, before, after):
        if require_reserved(engine, db, rid, task, plan, saved, context, integration) != value:
            raise StateConflict('Task merge evidence changed before journal completion')
        return {}  # done/ref publication remains a separate bounded step.
    return normal_integrate(engine, rid, task, saved, integration, value['before'], _owner={
        'key': key + '/task-integration', 'success': value['success'], 'require': require,
        'publication': publication})


def reserve(engine, rid, task, plan, saved, context, integration):
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    integration = Path(integration)
    if integration != store.root / 'worktrees' / rid / 'integration':
        raise StateConflict('Preparation task handoff requires the original managed integration')
    before = snapshot(engine, integration, saved['base'])
    with store.connect() as db:
        db.execute('BEGIN')
        commit = require_completed_db(engine, db, rid, task, plan, saved, context)
        entries = expected_entries(engine, integration, before, commit, saved['base'])
        value = {'version': 1, 'candidate': ref.model_dump(), 'consumer': saved,
            'task': task.model_dump(), 'plan': digest(plan.model_dump()),
            'success_input': store.checkpoint_get_db(db, rid, key + '/task-success-input'),
            'success': store.checkpoint_get_db(db, rid, key + '/task-success'),
            'before': before, 'commit': commit, 'expected_entries': entries,
            'expected_modes': expected_modes(engine, saved, before, entries)}
        pointer = engine.artifacts.reference(value, 'candidate_preparation_task_integration_input')
        existing = store.checkpoint_get_db(db, rid, key + '/task-integration-input')
        if existing is not None:
            if existing != pointer or not _registered(engine, db, rid, pointer, value):
                raise StateConflict('Preparation task handoff cannot refresh its original reservation')
            return value
        registered = _registered(engine, db, rid, pointer, value)
    if not registered and engine.artifacts.put(value, 'candidate_preparation_task_integration_input') != pointer:
        raise StateConflict('Preparation task handoff input changed its fixed bytes')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (require_completed_db(engine, db, rid, task, plan, saved, context) != commit
                or store.checkpoint_get_db(db, rid, key + '/task-success-input') != value['success_input']
                or store.checkpoint_get_db(db, rid, key + '/task-success') != value['success']
                or store.checkpoint_get_db(db, rid, key + '/task-integration-input') is not None
                or snapshot(engine, integration, before['head']) != before
                or not _registered(engine, db, rid, pointer, value)
                or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'):
            raise StateConflict('Preparation task handoff source/evidence/budget changed before reservation')
        store._put(db, rid, key + '/task-integration-input', pointer)
    return value
