"""Ordinary task entry and immutable initial-repair consumer publication."""
from pathlib import Path

from . import candidate_initial_execution as execution
from . import candidate_initial_protection as protection
from . import candidate_initial_repair as repair
from .candidate_workspace import CandidateRef, CandidateSpec, CandidateWorkspace, source_identity_scope
from .faults import StateConflict
from .models import ImplementationMetadata
from .recovery import request_from
from .util import digest
from .workspace import tree_hash


def eligible(saved):
    return bool(saved.get('initial_resolution_repair') or (
        saved.get('phase') == 'rejected' and saved.get('recovery_permit')
        and (saved.get('candidate_environment_failure') or {}).get('failure_kind') == 'initial_resolution'
    ))


def _key(record):
    return record['consumer']['initial_resolution_repair'] + '/task-consumer'


def _value(store, db, rid, record, data):
    try:
        key = record['consumer']['initial_resolution_repair']
        author = store.checkpoint_get_db(db, rid, key + '/author-result')
        gate = store.checkpoint_get_db(db, rid, key + '/execution-authorization')
        from .candidate_initial_acceptance import candidate_image
        ref = CandidateRef.model_validate(data['ref'])
        if (gate['after']['status'] != 'EXECUTION_AUTHORIZED'
                or candidate_image(CandidateWorkspace(store, None), db, rid, record, gate['after']) != data
                or gate['artifact'] != data['execution_gate'] or author['after']['candidate'] != ref.model_dump()):
            raise StateConflict('Initial repair task consumer lost its exact completed author and execution images')
        metadata = ImplementationMetadata.model_validate(author['proposal']['metadata'])
        if metadata.model_dump() != author['after']['metadata'] or request_from(metadata):
            raise StateConflict('Initial repair task consumer cannot replace the actual author proposal')
        with source_identity_scope(ref, record['spec']['sensitive_paths'], data['placeholders']):
            source_hash = tree_hash(Path(ref.source))
        before = record['consumer']
        after = {**before, 'phase': 'sealed', 'candidate': ref.model_dump(), 'workspace': ref.source,
            'implementation': metadata.model_dump(), 'source_hash': source_hash}
        return {'version': 1, 'input_hash': digest(record), 'author': digest(author), 'execution': digest(gate),
            'before': before, 'after': after}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair task consumer proof is missing or corrupt') from exc


def consumer_image(store, db, rid, record, data):
    completed = store.checkpoint_get_db(db, rid, _key(record))
    if completed is None:
        return record['consumer']
    expected = _value(store, db, rid, record, data)
    if expected != completed:
        raise StateConflict('Initial repair task consumer lost its exact immutable afterimage')
    return expected['after']


def publish(engine, rid, record, ref):
    """Bind the normal sealed-task consumer without changing any task outcome."""
    store, candidates = engine.store, engine.authoring.candidates
    expected = repair.author_response_inputs(engine, record)
    key, task_key = _key(record), record['inputs']['source']['task_key']
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
            raise StateConflict('Initial repair task consumer requires the current running controller')
        repair.require_author_response(engine, rid, record, expected, db=db)
        data = store.checkpoint_get_db(db, rid, candidates._key(ref.id))
        candidates.verify_seal(ref, ref.seal)
        value = _value(store, db, rid, record, data)
        current = store.checkpoint_get_db(db, rid, task_key)
        complete = store.checkpoint_get_db(db, rid, key)
        if complete is not None:
            if complete != value or current != value['after']:
                raise StateConflict('Completed initial repair task consumer changed')
            return current
        if current != value['before']:
            raise StateConflict('Initial repair task changed before its exact source handoff')
        store._put(db, rid, task_key, value['after'])
        store._put(db, rid, key, value)
        return value['after']


async def prepare(engine, rid, task, base, plan, saved, context):
    """Use the existing source-bound author, protection and execution stages."""
    reserved = repair.reserve_author(engine, rid, task, base, plan, saved, context)
    record = engine.store.get(rid, reserved['initial_resolution_repair'])
    if (record['consumer'] != reserved or record['inputs']['task'] != task.model_dump()
            or record['inputs']['base'] != base or record['inputs']['plan_hash'] != digest(plan.model_dump())):
        raise StateConflict('Initial repair task entry differs from its original plan, task or admitted source')
    complete = engine.store.get(rid, _key(record))
    if complete is not None:
        return publish(engine, rid, record, CandidateRef.model_validate(complete['after']['candidate']))

    outcome = await engine.authoring.generate(CandidateSpec.model_validate(record['spec']), base,
        reserved['request'], initialization=reserved['baseline_initialization'])
    if request_from(outcome.metadata):
        raise StateConflict('Initial repair author requested recovery; preserve its response for the normal recovery handover')
    ref = outcome.candidate_ref
    candidates = engine.authoring.candidates
    precheck = repair.precheck_author_output(engine, rid, record)
    data = candidates.record(ref)
    with source_identity_scope(ref, record['spec']['sensitive_paths'], data['placeholders']):
        engine._task_approval_context(rid, Path(ref.source), context)
        engine._task_design_context(rid, Path(ref.source))
    if candidates.artifacts.json(precheck)['protected_paths']:
        await protection.publish(engine, rid, record)
    execution.authorize(engine, rid, record)
    return publish(engine, rid, record, ref)
