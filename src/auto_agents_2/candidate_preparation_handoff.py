"""Freeze the existing normal task merge input; reservation performs no Git write."""
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_success import require_completed_db
from .candidate_task_handoff import expected_entries, expected_modes, snapshot
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .util import digest


def anchor_proof(engine, db, rid, ref, value, journal, done):
    """Same fixed empty-old private integration anchor protocol as design reentry."""
    from .workspace import CandidateGit
    store, name = engine.store, PREFIX + ref.id + '/task-integration-anchor'
    pointer = store.checkpoint_get_db(db, rid, name + '/input')
    completed = store.checkpoint_get_db(db, rid, name)
    if pointer is None:
        if completed is not None:
            raise StateConflict('Preparation integration anchor lost its immutable input')
        return None
    try:
        scene = journal['after']
        body = {'version': 1, 'handoff': digest(journal), 'done': digest(done), 'scene': scene,
            'ref': f'refs/aa2/{rid}/preparation/{ref.id}/integration', 'commit': scene['head'], 'before': ''}
        if (journal['phase'] != 'completed' or done != done_value(engine, db, rid, PREFIX + ref.id, value, journal)
                or store.checkpoint_get_db(db, rid, 'develop/done') != done['after']
                or not _registered(engine, db, rid, pointer, body)):
            raise StateConflict('Preparation integration anchor changed its accepted source/done input')
        reader = CandidateGit(engine.project, Path(scene['path']), store.root / 'candidate-control/anchor-reader', readonly=True)
        actual = reader.run('for-each-ref', '--format=%(objectname)', body['ref']).decode().strip()
        result = {'version': 1, 'input': pointer, 'ref': body['ref'], 'commit': body['commit']}
        if (actual not in ({body['commit']} if completed is not None else {'', body['commit']})
                or completed not in (None, result)):
            raise StateConflict('Preparation integration anchor has no exact original Git postimage')
        return body
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation integration anchor evidence is missing or corrupt') from exc


def finish_anchor(engine, rid, task, plan, saved, context, integration):
    """Retain only the accepted handoff HEAD; never add/commit current files."""
    from .workspace import CandidateGit
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    name = key + '/task-integration-anchor'
    with store.connect() as db:
        db.execute('BEGIN')
        value = require_reserved(engine, db, rid, task, plan, saved, context, integration)
        journal = store.checkpoint_get_db(db, rid, key + '/task-integration')
        done = store.checkpoint_get_db(db, rid, key + '/task-integration-done')
        if done is None or done != done_value(engine, db, rid, key, value, journal):
            raise StateConflict('Task integration anchor requires its completed done consumer')
        scene = journal['after']
        body = {'version': 1, 'handoff': digest(journal), 'done': digest(done), 'scene': scene,
            'ref': f'refs/aa2/{rid}/preparation/{ref.id}/integration', 'commit': scene['head'], 'before': ''}
        pointer = store.checkpoint_get_db(db, rid, name + '/input')
        completed = store.checkpoint_get_db(db, rid, name)
        if pointer is not None:
            if anchor_proof(engine, db, rid, ref, value, journal, done) != body:
                raise StateConflict('Task anchor cannot refresh its accepted input')
            if completed is not None:
                return completed
        elif completed is not None:
            raise StateConflict('Completed task anchor lost its original input')
    if pointer is None:
        pointer = engine.artifacts.reference(body, 'accepted_task_integration_anchor')
        with store.connect() as db:
            db.execute('BEGIN')
            registered = _registered(engine, db, rid, pointer, body)
        if not registered and engine.artifacts.put(body, 'accepted_task_integration_anchor') != pointer:
            raise StateConflict('Task integration anchor changed its fixed artifact bytes')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (require_reserved(engine, db, rid, task, plan, saved, context, integration) != value
                    or store.checkpoint_get_db(db, rid, name + '/input') is not None
                    or store.checkpoint_get_db(db, rid, key + '/task-integration') != journal
                    or store.checkpoint_get_db(db, rid, key + '/task-integration-done') != done
                    or not _registered(engine, db, rid, pointer, body)):
                raise StateConflict('Task integration anchor input changed before reservation')
            reader = CandidateGit(engine.project, integration, store.root / 'candidate-control/anchor-reader', readonly=True)
            if reader.run('for-each-ref', '--format=%(objectname)', body['ref']).strip():
                raise StateConflict('An unowned preparation integration anchor already exists')
            store._put(db, rid, name + '/input', pointer)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (require_reserved(engine, db, rid, task, plan, saved, context, integration) != value
                or anchor_proof(engine, db, rid, ref, value, journal, done) != body):
            raise StateConflict('Task integration anchor changed before its fixed Git CAS')
        controller = CandidateGit(engine.project, integration, store.root / 'candidate-control' / rid / ref.id)
        actual = controller.run('for-each-ref', '--format=%(objectname)', body['ref']).decode().strip()
        if not actual:
            controller.run('update-ref', body['ref'], body['commit'], '0' * len(body['commit']))
        if (require_reserved(engine, db, rid, task, plan, saved, context, integration) != value
                or store.checkpoint_get_db(db, rid, name + '/input') != pointer
                or anchor_proof(engine, db, rid, ref, value, journal, done) != body
                or controller.run('for-each-ref', '--format=%(objectname)', body['ref']).decode().strip() != body['commit']):
            raise StateConflict('Task integration anchor disappeared or drifted before completion')
        result = {'version': 1, 'input': pointer, 'ref': body['ref'], 'commit': body['commit']}
        store._put(db, rid, name, result)
    return result


def require_reserved(engine, db, rid, task, plan, saved, context, integration):
    """Read the original reservation; never sample a new before after Git."""
    commit = require_completed_db(engine, db, rid, task, plan, saved, context)
    return require_body(engine, db, rid, task, plan, saved, integration, commit)


def require_body(engine, db, rid, task, plan, saved, integration, commit):
    """Original handoff proof, also used to derive this owner's control postimage."""
    from .candidate_task_handoff import verify_after
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    pointer = store.checkpoint_get_db(db, rid, key + '/task-integration-input')
    try:
        value = engine.artifacts.json(pointer)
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


def done_value(engine, db, rid, key, value, journal):
    failure = engine.store.checkpoint_get_db(db, rid, key + '/input')
    before = failure['input']['controls']['develop/done']
    task = value['task']['id']
    if (before is not None and (not isinstance(before, list) or len(before) != len(set(before)))
            or task in (before or []) or journal.get('phase') != 'completed'):
        raise StateConflict('Preparation task cannot replace its original done consumer')
    return {'version': 1, 'input': engine.store.checkpoint_get_db(db, rid, key + '/task-integration-input'),
        'journal': journal, 'before': before, 'after': sorted({*(before or []), task})}


def control_projection(engine, db, ref):
    """Fold only the independently proved completed handoff into original guards."""
    from .models import TaskSpec, parse_plan
    key, store = PREFIX + ref.id, engine.store
    result = store.checkpoint_get_db(db, ref.run, key + '/task-integration-done')
    if result is None:
        return {}
    try:
        value = engine.artifacts.json(store.checkpoint_get_db(db, ref.run, key + '/task-integration-input'))
        task = TaskSpec.model_validate(value['task'])
        plan = parse_plan(store.checkpoint_get_db(db, ref.run, 'plan'))
        from .candidate_environment_prerequisite import controller_input_read
        with controller_input_read(engine, ref, value['before']):
            current = require_body(engine, db, ref.run, task, plan, value['consumer'],
                Path(value['before']['path']), value['success']['consumer']['commit'])
        journal = store.checkpoint_get_db(db, ref.run, key + '/task-integration')
        if (current != value or value['candidate'] != ref.model_dump()
                or result != done_value(engine, db, ref.run, key, value, journal)
                or store.checkpoint_get_db(db, ref.run, 'develop/done') != result['after']):
            raise StateConflict('Preparation task lost its exact completed done/journal publication')
        with controller_input_read(engine, ref, value['before']):
            anchor_proof(engine, db, ref.run, ref, value, journal, result)
        return {'develop/done': (result['before'], result['after'])}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Completed preparation task handoff evidence is unavailable') from exc


def finish_done(engine, rid, task, plan, saved, context, integration, value, journal):
    """Reconcile only known completed Git/journal; no merge or fresh capture."""
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (require_reserved(engine, db, rid, task, plan, saved, context, integration) != value
                or store.checkpoint_get_db(db, rid, key + '/task-integration') != journal):
            raise StateConflict('Known task handoff changed before done reconciliation')
        expected = done_value(engine, db, rid, key, value, journal)
        if (store.checkpoint_get_db(db, rid, key + '/task-integration-done') is not None
                or store.checkpoint_get_db(db, rid, 'develop/done') != expected['before']):
            raise StateConflict('Task done consumer changed; preserve its newer value')
        store._put(db, rid, key + '/task-integration-done', expected)
        store._put(db, rid, 'develop/done', expected['after'])
    return journal['after']


def integrate(engine, rid, task, plan, saved, context, integration, *, before=None):
    """Use the existing controlled task merge and its exact Git/Store recovery."""
    from .candidate_task_handoff import integrate as normal_integrate
    integration = Path(integration)
    key, store = PREFIX + saved['candidate']['id'], engine.store
    completed = None
    if store.get(rid, key + '/task-integration-input') is None:
        if (store.get(rid, key + '/task-integration') is not None
                or store.get(rid, key + '/task-integration/intent') is not None):
            raise StateConflict('Existing task merge lost its original input; do not capture again')
        reserve(engine, rid, task, plan, saved, context, integration, before=before)
    with store.connect() as db:
        db.execute('BEGIN')
        value = require_reserved(engine, db, rid, task, plan, saved, context, integration)
        if before is not None and value['before'] != before:
            raise StateConflict('Task handoff changed its original pre-batch integration scene')
        current = store.checkpoint_get_db(db, rid, key + '/task-integration')
        if current is not None and current['phase'] == 'completed':
            # require_reserved already consumed the original intent, full task
            # evidence and exact completed checkout in this read snapshot.
            if store.checkpoint_get_db(db, rid, key + '/task-integration-done') is not None:
                control_projection(engine, db, CandidateRef.model_validate(saved['candidate']))
                return current['after']
            completed = current
    if completed is not None:
        return finish_done(engine, rid, task, plan, saved, context, integration, value, completed)
    def require(actual_engine, actual_run, actual_task, actual_saved, *, transaction):
        if (actual_engine is not engine or actual_run != rid or actual_task != task or actual_saved != saved
                or require_reserved(engine, transaction, rid, task, plan, saved, context, integration) != value):
            raise StateConflict('Task merge attempted a different preparation consumer')
        return value['commit']
    def publication(db, before, after):
        if require_reserved(engine, db, rid, task, plan, saved, context, integration) != value:
            raise StateConflict('Task merge evidence changed before journal completion')
        if store.checkpoint_get_db(db, rid, key + '/task-integration-done') is not None:
            raise StateConflict('Task done was already published by another handoff')
        result = done_value(engine, db, rid, key, value, after)
        if store.checkpoint_get_db(db, rid, 'develop/done') != result['before']:
            raise StateConflict('Task done consumer changed before merge completion')
        return {key + '/task-integration-done': result, 'develop/done': result['after']}
    return normal_integrate(engine, rid, task, saved, integration, value['before'], _owner={
        'key': key + '/task-integration', 'success': value['success'], 'require': require,
        'publication': publication})


def reserve(engine, rid, task, plan, saved, context, integration, *, before=None):
    ref = CandidateRef.model_validate(saved['candidate'])
    key, store = PREFIX + ref.id, engine.store
    integration = Path(integration)
    if integration != store.root / 'worktrees' / rid / 'integration':
        raise StateConflict('Preparation task handoff requires the original managed integration')
    observed = snapshot(engine, integration, saved['base'])
    if before is not None and before != observed:
        raise StateConflict('Preparation integration changed while its task batch was running')
    before = observed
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
