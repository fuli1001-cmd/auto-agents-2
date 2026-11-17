"""Hand a proved preparation result to the original normal task consumer."""
from .candidate_environment_metadata import MetadataFrame, completed_environment, completion_value
from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .models import parse_plan
from .util import digest


def task_projection(candidates, db, ref, failure):
    store, key = candidates.store, PREFIX + ref.id
    pointer = store.checkpoint_get_db(db, ref.run, key + '/task-handoff')
    if pointer is None:
        return {}
    try:
        reservation = store.checkpoint_get_db(db, ref.run, key + '/revalidation-input')
        operation = failure['input']['candidate_record']['spec']['operation']
        before = reservation['controls'][operation]
        after = {**before, 'candidate': ref.model_dump(), 'phase': 'execution_ready'}
        expected = {'version': 1, 'candidate': ref.model_dump(), 'reservation': digest(reservation),
            'completion': store.checkpoint_get_db(db, ref.run, key + '/completion'),
            'operation': operation, 'before': before, 'after': after}
        kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (pointer['hash'],))}
        owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (pointer['hash'],))}
        if (pointer != candidates.artifacts.reference(expected, 'candidate_preparation_task_handoff')
                or pointer['kind'] not in kinds or ref.run not in owners
                or candidates.artifacts.json(pointer) != expected
                or before['candidate'] != ref.model_dump()
                or operation != 'develop/task/' + failure['input']['candidate_record']['spec']['task']
                or completed_environment(candidates, db, ref, failure)
                    != store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id)):
            raise StateConflict('Preparation task handover lost its exact normal consumer proof')
        return {operation: after}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation task handover evidence is missing or corrupt') from exc


def publish_ready(engine, rid, task, saved, environment, receipt):
    """Publish only the exact normal execution_ready image, with no new writer."""
    if not saved.get('candidate'):
        return False
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    if engine.store.get(rid, key + '/completion') is None:
        return False
    frame = MetadataFrame(engine, ref)
    frame.value = engine.store.get(rid, key + '/metadata-input')
    frame.published = True
    operation = 'develop/task/' + task.id
    with frame.active():
        with engine.store.connect() as db:
            db.execute('BEGIN')
            frame.guard(db)
            completion = completion_value(frame, db)
            before = frame.input['controls'][operation]
            after = {**before, 'candidate': ref.model_dump(), 'phase': 'execution_ready'}
            tasks = [t.model_dump() for t in parse_plan(frame.input['controls']['plan']).tasks if t.id == task.id]
            if (saved != after or tasks != [task.model_dump()]
                    or receipt != completion['after']
                    or {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                        'resolution': environment.resolution, 'candidate_source': environment.candidate_source} != receipt['environment']):
                raise StateConflict('Preparation cannot replace its original task, checks or environment')
            value = {'version': 1, 'candidate': ref.model_dump(), 'reservation': digest(frame.input),
                'completion': engine.store.checkpoint_get_db(db, rid, key + '/completion'),
                'operation': operation, 'before': before, 'after': after}
            pointer = engine.artifacts.reference(value, 'candidate_preparation_task_handoff')
            existing = engine.store.checkpoint_get_db(db, rid, key + '/task-handoff')
            if existing is not None:
                if (existing != pointer or task_projection(engine.authoring.candidates, db, ref,
                        engine.store.checkpoint_get_db(db, rid, key + '/input')) != {operation: after}):
                    raise StateConflict('Completed task handover changed its original producer')
                return True
            registered = _registered(engine, db, rid, pointer, value)
        if not registered and engine.artifacts.put(value, 'candidate_preparation_task_handoff') != pointer:
            raise StateConflict('Task handover changed its fixed output bytes')
        def publish(db, actual):
            frame.guard(db)
            if (actual != {operation: after} or completion_value(frame, db) != completion
                    or engine.store.checkpoint_get_db(db, rid, operation) != before
                    or engine.store.checkpoint_get_db(db, rid, key + '/task-handoff') is not None
                    or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                    or not _registered(engine, db, rid, pointer, value)):
                raise StateConflict('Task handover changed before its exact consumer transaction')
            return {key + '/task-handoff': pointer}
        engine.store.checkpoints(rid, {operation: after}, publication=publish)
    return True
