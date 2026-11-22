"""Execution authorization for one exact initial resolver repair source."""
from . import candidate_initial_protection as protection
from . import candidate_initial_repair as repair
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .models import ImplementationMetadata, parse_plan
from .recording_recovery import OWNER as RECORDING_OWNER
from .recovery import request_from
from .util import digest

KIND = 'execution_gate'


def _key(record):
    return record['consumer']['initial_resolution_repair'] + '/execution-authorization'


def _value(candidates, db, rid, record, prechecked, before):
    store = candidates.store
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    try:
        key = record['consumer']['initial_resolution_repair']
        source = CandidateRef.model_validate(prechecked['ref'])
        task = record['inputs']['task']['id']
        plan = parse_plan(get('plan'))
        if digest(plan.model_dump()) != record['inputs']['plan_hash']:
            raise StateConflict('Initial repair execution lost the accepted plan')
        if get(RECORDING_OWNER + task) is not None or record['inputs']['permit'].get('recording'):
            raise StateConflict('Initial repair execution requires the separate RecordingReview preservation contract')
        if (plan.preview is not None or record['consumer'].get('preview_permit') is not None
                or 'preview_contracts' in record['consumer']['request']):
            raise StateConflict('Initial repair execution requires the original typed preview obligations')
        author = get(key + '/author-result')
        if request_from(ImplementationMetadata.model_validate(author['proposal']['metadata'])):
            raise StateConflict('Initial repair author requested recovery; execution requires the normal recovery handover')
        precheck = get(key + '/precheck')
        if (precheck['after'] != prechecked or precheck['artifact'] != prechecked['precheck']
                or precheck['body']['seal'] != source.seal or precheck['body']['candidate'] != source.id
                or not repair._registered_author_seal(candidates.artifacts, db, rid,
                    precheck['artifact'], precheck['body'])):
            raise StateConflict('Initial repair execution lost the exact precheck')
        basis = None
        if precheck['body']['protected_paths']:
            publication = get(key + '/protection/publication')
            if (not publication or publication['after'] != before or publication['body']['approved'] is not True
                    or before.get('gates', {}).get('protection') != publication['artifact']):
                raise StateConflict('Initial repair execution requires its independently approved protection publication')
            basis = publication['artifact']
        elif before != prechecked or any(get(key + '/protection' + suffix) is not None for suffix in
                ('/input', '/launch', '/result', '/publication/input', '/publication')):
            raise StateConflict('Initial repair no-protected-delta authorization cannot discard retained review state')
        body = {'version': 1, 'kind': 'protected_delta' if basis else 'no_protected_delta',
            'candidate': source.id, 'seal': source.seal, 'precheck': precheck['artifact'],
            'protection': basis, 'spec_hash': digest(record['spec']), 'owner': digest(record)}
        frozen = {'version': 1, 'input_hash': digest(record), 'author_result_hash': digest(author),
            'precheck_hash': digest(precheck), 'before': before, 'body': body,
            'artifact': candidates.artifacts.reference(body, KIND)}
        return frozen, {**frozen, 'after': {
            **before, 'status': 'EXECUTION_AUTHORIZED', 'execution_gate': frozen['artifact']}}
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair execution authorization evidence is missing or corrupt') from exc


def candidate_image(candidates, db, rid, record, prechecked, before):
    """Observe the exact known execution transition, without permitting a spawn."""
    store, key = candidates.store, _key(record)
    completed = store.checkpoint_get_db(db, rid, key)
    if completed is None:
        return before
    frozen, value = _value(candidates, db, rid, record, prechecked, before)
    if (completed != value or store.checkpoint_get_db(db, rid, key + '/input') != frozen
            or not repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
        raise StateConflict('Initial repair execution authorization changed its immutable candidate image')
    return value['after']


def authorize(engine, rid, record):
    """Publish an execution gate under the stopped original owner; never spawn."""
    repair.precheck_author_output(engine, rid, record)
    store, candidates = engine.store, engine.authoring.candidates
    expected = repair.author_response_inputs(engine, record)
    key = _key(record)
    base_key = record['consumer']['initial_resolution_repair']

    def guarded_value(db):
        if db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING':
            raise StateConflict('Initial repair execution requires the current running controller')
        repair.require_author_response(engine, rid, record, expected, db=db)
        prechecked = store.checkpoint_get_db(db, rid, base_key + '/precheck')['after']
        before = protection.candidate_image(candidates, db, rid, record, prechecked)
        return _value(candidates, db, rid, record, prechecked, before)

    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        frozen, value = guarded_value(db)
        source = CandidateRef.model_validate(value['before']['ref'])
        started, completed = (store.checkpoint_get_db(db, rid, key + suffix) for suffix in ('/input', ''))
        if completed is not None:
            if started != frozen or completed != value or candidates.record(source) != value['after']:
                raise StateConflict('Completed initial repair execution authorization changed')
            return frozen['artifact']
        if candidates.record(source) != value['before'] or started not in (None, frozen):
            raise StateConflict('Initial repair execution changed before reservation')
        if started is None:
            store._put(db, rid, key + '/input', frozen)
        registered = repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])
    if not registered and candidates.artifacts.put(frozen['body'], KIND) != frozen['artifact']:
        raise StateConflict('Initial repair execution artifact differs from its frozen body')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or store.checkpoint_get_db(db, rid, key) is not None
                or guarded_value(db) != (frozen, value)
                or not repair._registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])
                or candidates.record(source) != value['before']):
            raise StateConflict('Initial repair execution changed before atomic authorization')
        store._put(db, rid, candidates._key(source.id), value['after'])
        store._put(db, rid, key, value)
    return frozen['artifact']
