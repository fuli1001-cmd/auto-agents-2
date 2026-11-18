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


def require_source(candidates, ref, record):
    """Read historical source facts; the typed diagnosis owner guards consumers."""
    from types import SimpleNamespace

    from .candidate_workspace import SourceSeal
    from .config import ConfigStore
    store = candidates.store
    namespace = SimpleNamespace(store=store, artifacts=candidates.artifacts)
    try:
        value = record['input']
        # Check the current privacy/configuration before reading archived source.
        if digest(ConfigStore(store.root.parent).load().model_dump(mode='json')) != value['input']['controls']['config']:
            raise StateConflict('Initial resolver configuration changed before diagnosis')
        pointer = candidates.artifacts.reference(value, KIND)
        marker = {'key': PREFIX + ref.id, 'input_hash': digest(value)}
        with store.connect() as db:
            db.execute('BEGIN')
            if (record != {'version': 1, 'phase': 'completed', 'input': value, 'receipt': pointer}
                    or store.checkpoint_get_db(db, ref.run, PREFIX + ref.id) != record
                    or not _registered(namespace, db, ref, pointer)):
                raise StateConflict('Initial resolver lost its exact completed source producer')
        if (CandidateRef.model_validate(value['input']['candidate']) != ref
                or _observed(namespace, value) != ref or candidates.artifacts.json(pointer) != value
                or candidates.record(ref) != {**value['input']['candidate_record'], 'failed_initial_resolution': marker}
                or store.get(ref.run, 'candidate-environment/' + ref.id) != value['input']['environment']):
            raise StateConflict('Initial resolver source or command receipt changed')
        candidates.verify_seal(ref, ref.seal)
        return SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise StateConflict('Initial resolver historical source proof is missing or corrupt') from exc


def diagnosis_binding(engine, rid, identity, plan, task, saved, error):
    from .candidate_workspace import _shape
    from .review_authority import source_identity
    from .workspace import source_manifest_hash
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    finish(engine, key, rid)  # Initial handover still consumes the entire original input.
    record = engine.store.get(rid, key)
    snapshot = require_source(engine.authoring.candidates, ref, record)
    frozen = record['input']['input']
    data = engine.authoring.candidates.record(ref)
    task_key, state_key = 'develop/task/' + task.id, 'task_state/' + task.id
    authority = saved.get('authority_sources')
    origins = {'origins': frozen['controls'].get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in frozen['controls'].items()
        if name.startswith('rounds/') and name != 'rounds/delivery'}}
    source = source_manifest_hash({'': {'kind': 'root', 'mode': ref.directory_mode}, **_shape(snapshot.entries)})
    if (ref.run != rid or error.evidence != record['input']['failure']
            or getattr(error, 'command_completion', None) != record['input']['completion']
            or saved != frozen['controls'].get(task_key) or saved.get('phase') != 'sealed'
            or saved.get('workspace') != ref.source or saved.get('source_hash') != source or saved.get('commit')
            or data['spec']['task'] != task.id or data['spec']['origin'] != (task.origin_id or task.id)
            or data['spec']['allowed_paths'] != task.allowed_paths
            or data['spec']['contracts'] != saved.get('contracts')
            or data['spec']['contracts'].get('task') != digest(task.model_dump())
            or data['spec']['contracts'].get('plan') != digest(plan.model_dump())
            or data['spec']['contracts'].get('authority') != digest(authority)
            or authority != source_identity(lambda name: engine.store.authority_get(rid, name))
            or origins != engine.store.task_origin_state(rid)
            or engine.store.get(rid, state_key) != frozen['controls'].get(state_key)):
        raise StateConflict('Initial resolver diagnosis lost its original task, source, authority or budget input')
    return deepcopy({'version': 1, 'failure_kind': 'initial_resolution', 'candidate': ref.model_dump(),
        'observation': {'key': key, 'receipt': record['receipt']}, 'source': ref.seal,
        'owner': 'candidate-failed-diagnosis/' + identity, 'task_key': task_key, 'state_key': state_key,
        'source_hash': source, 'authority_sources': authority, 'origin_state': origins,
        'environment': frozen['environment'], 'candidate_record': data, 'capture_record': record,
        'initial_consumer': saved, 'initial_state': frozen['controls'][state_key]})


def require_diagnosis_source(candidates, binding):
    try:
        return _require_diagnosis_source(candidates, binding)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver diagnostic proof is missing or malformed') from exc


def _require_diagnosis_source(candidates, binding):
    from .candidate_workspace import _shape
    from .workspace import source_manifest_hash
    ref = CandidateRef.model_validate(binding['candidate'])
    record = binding['capture_record']
    snapshot = require_source(candidates, ref, record)
    frozen = record['input']['input']
    spec = frozen['candidate_record']['spec']
    consumer = frozen['controls']['develop/task/' + spec['task']]
    if (binding.get('version') != 1 or binding.get('failure_kind') != 'initial_resolution'
            or binding['observation'] != {'key': PREFIX + ref.id, 'receipt': record['receipt']}
            or binding['source'] != ref.seal or binding['candidate_record'] != candidates.record(ref)
            or binding['environment'] != frozen['environment']
            or binding['task_key'] != 'develop/task/' + spec['task']
            or binding['state_key'] != 'task_state/' + spec['task']
            or binding['initial_consumer'] != consumer
            or binding['initial_state'] != frozen['controls'][binding['state_key']]
            or binding['authority_sources'] != consumer.get('authority_sources')
            or spec['contracts'].get('authority') != digest(binding['authority_sources'])
            or binding['origin_state'] != {'origins': frozen['controls'].get('task_origins') or {}, 'budgets': {
                name.removeprefix('rounds/'): value for name, value in frozen['controls'].items()
                if name.startswith('rounds/') and name != 'rounds/delivery'}}
            or binding['source_hash'] != source_manifest_hash(
                {'': {'kind': 'root', 'mode': ref.directory_mode}, **_shape(snapshot.entries)})):
        raise StateConflict('Initial resolver diagnostic binding changed its historical source facts')
    return ref
