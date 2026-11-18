"""Retain a completed initial resolver failure; grant no retry or writer."""
import os
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import controls
from .candidate_workspace import CandidateRef, ExecutionBinding
from .errors import DependencyResolutionError
from .faults import StateConflict
from .installation_failure import CommandFailureObservation
from .models import parse_plan
from .util import digest

PREFIX = 'candidate-initial-resolution/'
KIND = 'candidate_initial_resolution_failure'


def refuse(candidates, ref, data):
    # The independent producer remains a blocker if the mutable marker is lost.
    if data.get('failed_initial_resolution') or candidates.store.get(ref.run, PREFIX + ref.id) is not None:
        raise StateConflict('Initial resolver failure requires a separately authorized source continuation')


def _observed(engine, value):
    try:
        original = value['input']
        ref = CandidateRef.model_validate(original['candidate'])
        observation = CommandFailureObservation.model_validate(value['failure']).model_dump()
        completion = value['completion']
        execution = ExecutionBinding.model_validate(original['execution'])
        candidate = original['candidate_record']
        environment = original['environment']
        if (value['version'] != 1 or observation != value['failure']
                or observation['classification'] != 'declared_resolution'
                or observation['outcome'] != 'nonzero_exit' or observation['capture_status'] != 'complete'
                or type(observation['exit_code']) is not int or observation['exit_code'] == 0
                or observation['cwd'] != ref.source or execution.candidate != ref or execution.seal != ref.seal
                or original['version'] != 1 or candidate['ref'] != ref.model_dump()
                or candidate['spec']['run'] != ref.run or candidate['spec']['purpose'] != 'implementation'
                or candidate['status'] != 'EXECUTION_AUTHORIZED' or candidate['writer']['status'] != 'cleaned'
                or candidate.get('parent') or candidate.get('initialization') or candidate.get('inspection_owner')
                or any(candidate.get(name) for name in ('pending_derivation', 'pending_runtime',
                    'failed_installation', 'failed_preparation', 'failed_initial_resolution', 'generator_recheck'))
                or execution.gate != candidate.get('execution_gate') or execution.environment
                or environment != {'version': 1, 'status': 'started', 'input_seal': ref.seal,
                    'plan_hash': digest(parse_plan(original['controls']['plan']).model_dump())}
                or completion != {'version': 1, 'observation': observation,
                    'cleanup_record': completion['cleanup_record'], 'cleanup_confirmed': True,
                    'returncode': observation['exit_code']}
                or Path(completion['cleanup_record']).parent != engine.store.root / 'processes'
                or os.path.lexists(completion['cleanup_record'])
                or not observation['logs']):
            raise StateConflict('Initial resolver failure lacks exact completed command/cleanup evidence')
        for pointer in observation['logs']:
            engine.artifacts.bytes(pointer)
        return ref
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise StateConflict('Initial resolver command evidence is missing or corrupt') from exc


def _current(engine, db, key, value, record):
    ref = _observed(engine, value)
    store, candidates = engine.store, engine.authoring.candidates
    original = value['input']
    marker = {'key': key, 'input_hash': digest(value)}
    expected = {**original['candidate_record'], 'failed_initial_resolution': marker}
    if (key != PREFIX + ref.id or store.checkpoint_get_db(db, ref.run, key) != record
            or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != expected
            or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != original['environment']
            or controls(engine, db, ref.run) != original['controls']
            or expected['spec']['sensitive_paths'] != engine.config.load().sensitive_paths):
        raise StateConflict('Initial resolver source, producer, authority or budgets changed')
    try:
        candidates.verify_seal(ref, ref.seal)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Original initial resolver source archive is missing or corrupt') from exc
    return ref


def _registered(engine, db, ref, pointer):
    kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (pointer['hash'],))}
    owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (pointer['hash'],))}
    if (kinds or owners) and (pointer['kind'] not in kinds or ref.run not in owners):
        raise StateConflict('Initial resolver receipt registration is incomplete or foreign')
    return bool(kinds or owners)


def finish(engine, key, rid):
    """Finish deterministic record production from the original durable facts."""
    store = engine.store
    with store.connect() as db:
        db.execute('BEGIN')
        record = store.checkpoint_get_db(db, rid, key)
        if not record or record.get('phase') not in {'recording', 'completed'}:
            raise StateConflict('Initial resolver failure lost its known observation')
        value = record['input']
        if value['input']['candidate']['run'] != rid:
            raise StateConflict('Initial resolver receipt belongs to another run')
        ref = _current(engine, db, key, value, record)
        pointer = engine.artifacts.reference(value, KIND)
        registered = _registered(engine, db, ref, pointer)
        if record['phase'] == 'completed' and (record.get('receipt') != pointer or not registered):
            raise StateConflict('Completed initial resolver receipt lost its exact registration')
        if registered:
            try:
                if engine.artifacts.json(pointer) != value:
                    raise StateConflict('Initial resolver receipt differs from its original observation')
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict('Registered initial resolver receipt is missing or corrupt; do not regenerate it') from exc
        _current(engine, db, key, value, record)
    if record['phase'] == 'completed':
        return pointer
    if not registered and engine.artifacts.put(value, KIND) != pointer:
        raise StateConflict('Initial resolver observation publication changed its fixed bytes')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _current(engine, db, key, value, record)
        if not _registered(engine, db, ref, pointer) or engine.artifacts.json(pointer) != value:
            raise StateConflict('Initial resolver receipt changed before completed publication')
        _current(engine, db, key, value, record)
        store._put(db, rid, key, {**record, 'phase': 'completed', 'receipt': pointer})
    return pointer


def retain(engine, frozen, error):
    """Bind a real completed command to its unchanged original sealed source."""
    if frozen is None or not isinstance(error, DependencyResolutionError):
        return None
    completion = getattr(error, 'command_completion', None)
    if completion is None or error.evidence.get('classification') != 'declared_resolution':
        return None
    value = deepcopy({'version': 1, 'input': frozen, 'failure': error.evidence, 'completion': completion})
    ref = _observed(engine, value)
    key = PREFIX + ref.id
    store, candidates = engine.store, engine.authoring.candidates
    marker = {'key': key, 'input_hash': digest(value)}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = store.checkpoint_get_db(db, ref.run, key)
        if existing is not None:
            if existing.get('input') != value:
                raise StateConflict('Initial resolver already owns another failure observation')
            _current(engine, db, key, value, existing)
        else:
            if (store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != frozen['candidate_record']
                    or store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id) != frozen['environment']
                    or controls(engine, db, ref.run) != frozen['controls']
                    or frozen['candidate_record']['spec']['sensitive_paths'] != engine.config.load().sensitive_paths):
                raise StateConflict('Initial resolver failure changed before its original source reservation')
            try:
                candidates.verify_seal(ref, ref.seal)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise StateConflict('Original initial resolver source archive is missing or corrupt') from exc
            store._put(db, ref.run, key, {'version': 1, 'phase': 'recording', 'input': value})
            store._put(db, ref.run, candidates._key(ref.id), {
                **frozen['candidate_record'], 'failed_initial_resolution': marker})
    return finish(engine, key, ref.run)
