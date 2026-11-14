"""A completed npm-ci failure on an unchanged sealed source, not a derivation."""
from pathlib import Path

from .candidate_environment_failure import _privacy
from .candidate_workspace import ExecutionBinding, SourceSeal
from .faults import StateConflict
from .util import digest


def authored_lock(candidates, ref, directory):
    data = candidates.record(ref)
    author = SourceSeal.model_validate(candidates.artifacts.json(data['author_seal']))
    current = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    name = (Path(directory) / 'package-lock.json').as_posix()
    entry = author.entries.get(name)
    return bool(entry and entry.get('kind') == 'file' and entry == current.entries.get(name))


def _validate(candidates, ref, record, receipt=None):
    data = candidates.record(ref)
    _privacy(candidates.store, data)
    inputs = record['input']
    binding = ExecutionBinding.model_validate(inputs['execution'])
    failure, cleanup = inputs['failure'], inputs['cleanup']
    environment = inputs['environment']
    directory = inputs['directory']
    source = Path(ref.source)
    work = source / directory
    if (directory != '.' and (Path(directory).is_absolute() or '..' in Path(directory).parts)
            or binding.candidate != ref or binding.seal != ref.seal
            or binding.environment != environment['execution']
            or binding.gate != data.get('execution_gate') or binding.derivations != data.get('derivations')
            or any(mount not in data.get('runtime_mounts', []) for mount in binding.mounts)
            or data.get('pending_derivation') or data.get('acceptance')
            or {k: v for k, v in data.items() if k != 'failed_installation'} != inputs['candidate_record']
            or not authored_lock(candidates, ref, directory)
            or failure.get('version') != 2 or failure.get('authority') != 'external_command_observation'
            or failure.get('capture_status') != 'complete' or failure.get('outcome') != 'nonzero_exit'
            or type(failure.get('exit_code')) is not int or failure['exit_code'] == 0
            or failure.get('argv') != [str(Path(environment['prefix']) / 'bin/npm'), 'ci']
            or failure.get('cwd') != str(work) or failure.get('runtime_identity') != environment['fingerprint']
            or cleanup.get('status') != 'cleaned' or cleanup.get('returncode') != failure['exit_code']
            or Path(cleanup.get('identity', '')).parent != candidates.store.root / 'processes'):
        raise StateConflict('Candidate npm-ci failure lost its exact source, execution gate or completed command')
    candidates.verify_seal(ref, ref.seal)  # Includes every archived source object, not just live bytes.
    gate = candidates.artifacts.json(binding.gate)
    if gate.get('seal') != ref.seal or gate.get('candidate') != ref.id:
        raise StateConflict('Candidate npm-ci failure execution gate changed')
    if receipt is not None and receipt != {'version': 1, 'kind': 'failed_npm_ci', 'input': inputs,
                                          'source': ref.seal, 'unexpected_paths': []}:
        raise StateConflict('Candidate npm-ci receipt changed')
    return data


def retain_ci_failure(candidates, binding, directory, evidence, cleanup, environment):
    ref, store = binding.candidate, candidates.store
    data = candidates.record(ref)
    inputs = {'candidate': ref.model_dump(), 'execution': binding.model_dump(), 'directory': directory,
        'candidate_record': {k: v for k, v in data.items() if k != 'failed_installation'},
        'failure': evidence, 'cleanup': cleanup,
        'environment': {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                        'execution': environment.execution_binding()}}
    key = 'candidate-failed-installation/' + ref.id + '/' + digest([binding.model_dump(), directory])
    started = {'version': 1, 'phase': 'capturing', 'input': inputs}
    _validate(candidates, ref, started)
    existing = store.get(ref.run, key)
    if existing is not None:
        if existing.get('phase') != 'captured' or existing.get('input') != inputs:
            raise StateConflict('Candidate npm-ci observation is unknown or changed; never reconstruct it')
        require_ci_failure(candidates, ref, key)
        return {'key': key, 'receipt': existing['receipt']}
    if data.get('failed_installation'):
        raise StateConflict('Candidate already owns an installation failure')
    capturing = {**data, 'failed_installation': {'key': key, 'phase': 'capturing', 'input': digest(inputs)}}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) is not None
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data):
            raise StateConflict('Candidate npm-ci capture owner changed')
        store._put(db, ref.run, key, started)
        store._put(db, ref.run, candidates._key(ref.id), capturing)
    receipt = candidates.artifacts.put({'version': 1, 'kind': 'failed_npm_ci', 'input': inputs,
        'source': ref.seal, 'unexpected_paths': []}, 'failed_installation_observation')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) != started
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != capturing):
            raise StateConflict('Candidate npm-ci source changed during capture')
        _validate(candidates, ref, started)
        store._put(db, ref.run, key, {**started, 'phase': 'captured', 'receipt': receipt})
        store._put(db, ref.run, candidates._key(ref.id), {**data, 'failed_installation': {'key': key, 'receipt': receipt}})
    return {'key': key, 'receipt': receipt}


def require_ci_failure(candidates, ref, key):
    record = candidates.store.get(ref.run, key, {})
    if record.get('phase') != 'captured':
        raise StateConflict('Candidate npm-ci observation lacks a completed capture')
    inputs = record['input']
    if (key != 'candidate-failed-installation/' + ref.id + '/' + digest([inputs['execution'], inputs['directory']])
            or candidates.record(ref).get('failed_installation') != {'key': key, 'receipt': record['receipt']}):
        raise StateConflict('Candidate npm-ci observation owner changed')
    receipt = candidates.artifacts.json(record['receipt'])
    _validate(candidates, ref, record, receipt)
    return receipt
