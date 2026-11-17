"""Freeze the existing normal task merge input; reservation performs no Git write."""
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_success import require_completed_db
from .candidate_task_handoff import expected_entries, expected_modes, snapshot
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .util import digest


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
