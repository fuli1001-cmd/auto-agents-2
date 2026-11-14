"""Publish a completed generator refusal into the existing diagnosis consumer."""
from .faults import StateConflict
from .util import digest


def failure_consumer(candidates, value, key, result):
    from .candidate_workspace import SourceSeal, _shape
    from .workspace import source_manifest_hash
    if result.get('phase') != 'failed' or result['failure']['code'] != 'ENVIRONMENT_COMMAND_ERROR':
        raise StateConflict('Generator handoff requires an observed unknown command refusal')
    evidence = result['failure']['evidence']
    if evidence.get('classification') != 'unknown':
        raise StateConflict('Recognized generator failure needs its own terminal recovery handoff')
    marker = evidence['candidate_failed_generator']
    capture = candidates.artifacts.json(marker['receipt'])
    seal = SourceSeal.model_validate(candidates.artifacts.json(capture['source']))
    source_hash = source_manifest_hash({'': {'kind': 'root', 'mode': seal.root_mode}, **_shape(seal.entries)})
    consumer = {name: item for name, item in value['consumer'].items() if name != 'candidate_environment_failure'}
    consumer.update(phase='sealed', generator_recheck_episode=key, source_hash=source_hash,
                    environment_error=result['failure']['message'], environment_failure=evidence)
    return {'version': 1, 'input': digest(value), 'command': digest(result),
            'source': capture['source'], 'consumer': consumer}


def pending_consumer(candidates, rid, key, value):
    pending = candidates.store.get(rid, key + '/failure-consumer')
    if pending is None:
        return value['consumer']
    result = candidates.store.get(rid, key + '/command')
    if pending != failure_consumer(candidates, value, key, result):
        raise StateConflict('Generator failure consumer lost its exact completed observation')
    return pending['consumer']


def prepare_failure(engine, rid, key):
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        result = store.checkpoint_get_db(db, rid, key + '/command')
        pending = failure_consumer(candidates, value, key, result)
        old = store.checkpoint_get_db(db, rid, key + '/failure-consumer')
        if old not in (None, pending):
            raise StateConflict('Generator refusal already has another consumer')
        store._put(db, rid, key + '/failure-consumer', pending)
        store._put(db, rid, value['binding']['task_key'], pending['consumer'])
    return pending['consumer']


def rethrow(engine, rid, saved):
    from .candidate_generator_recheck import require
    from .errors import EnvironmentCommandError
    key = saved['generator_recheck_episode']
    store = engine.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        pending = store.checkpoint_get_db(db, rid, key + '/failure-consumer')
        if pending is None or pending['consumer'] != saved:
            raise StateConflict('Generator failure reentry changed its consumer')
        result = store.checkpoint_get_db(db, rid, key + '/command')
    raise EnvironmentCommandError(result['failure']['message'], evidence=result['failure']['evidence'])


def admission_updates(store, db, rid, record, updates):
    """Runs inside the normal diagnosis admission transaction before any writes."""
    from .candidate_generator_recheck import require
    previous = record.get('previous_task', {})
    key = previous.get('generator_recheck_episode')
    if not key:
        return {}
    value = store.checkpoint_get_db(db, rid, key)
    owner_key = value['binding']['owner']
    owner = store.checkpoint_get_db(db, rid, owner_key)
    require(store, db, rid, value['binding'], owner)
    pending = store.checkpoint_get_db(db, rid, key + '/failure-consumer')
    command = store.checkpoint_get_db(db, rid, key + '/command')
    source = record.get('candidate_source', {})
    if (pending is None or previous != pending['consumer'] or source.get('source') != pending['source']
            or source.get('candidate_record') != command['candidate_after']
            or source.get('observation') != command['failure']['evidence']['candidate_failed_generator']
            or source.get('owner') == owner_key or record.get('previous_permit') != value['permit_key']
            or store.checkpoint_get_db(db, rid, key + '/handoff') is not None):
        raise StateConflict('Generator diagnosis handoff changed source or original operation')
    task_id = value['task']['id']
    outcome = {'expected_tasks': [task_id], 'tasks': {task_id: {
        'status': 'failed', 'kind': 'environment', 'evidence': value['binding']['task_key'],
        'observation': digest(record['failure']['evidence'])}}}
    permit = {**value['permit'], 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}
    cycle = {**value['cycle'], 'phase': 'completed', 'outcomes': outcome}
    if updates.get(value['permit_key']) != permit or updates.get(value['cycle_key']) != cycle:
        raise StateConflict('Generator failure must complete exactly its original permit and cycle')
    terminal = {'version': 1, 'input': digest(value), 'command': digest(command), 'consumer': pending,
                'admission': record, 'permit': permit, 'cycle': cycle}
    finished_owner = {**owner, 'phase': 'completed', 'handoff': key + '/handoff'}
    new_owner = updates.get(source['owner'])
    if (not new_owner or new_owner.get('phase') != 'admitted' or new_owner.get('binding') != source
            or new_owner.get('consumer') != updates.get(value['binding']['task_key'])):
        raise StateConflict('Generator handoff lost its new diagnostic owner')
    updates[source['owner']] = {**new_owner, 'controls': {
        **value['previous_owner'].get('controls', {}), value['permit_key']: permit,
        value['cycle_key']: cycle, owner_key: finished_owner, key + '/handoff': terminal}}
    return {key + '/handoff': terminal, owner_key: finished_owner}
