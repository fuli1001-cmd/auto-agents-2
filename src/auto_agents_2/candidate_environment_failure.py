"""Archive a completed generator failure without granting source execution.

The successful derivation chain, candidate ref and pending intent stay unchanged.
This observation is a prerequisite for later diagnosis, not retry authorization.
"""
from pathlib import Path, PurePosixPath

from .candidate_workspace import SourceSeal, _shape, collect, delta
from .faults import StateConflict
from .util import digest


def retain_lock_failure(candidates, ref, intent, evidence, cleanup, environment):
    store = candidates.store
    data = candidates.record(ref)
    source = Path(ref.source)
    outputs = intent.get('outputs', [])
    if (data.get('pending_derivation') != intent or intent.get('input_seal') != ref.seal
            or intent.get('generator') != 'npm-package-lock-only' or not intent.get('execution')
            or len(outputs) != 1 or PurePosixPath(outputs[0]).name != 'package-lock.json'):
        raise StateConflict('Failed lock observation lost its exact reserved generator')
    work = source / PurePosixPath(outputs[0]).parent
    if (evidence.get('version') != 2 or evidence.get('authority') != 'external_command_observation'
            or evidence.get('outcome') != 'nonzero_exit' or evidence.get('capture_status') != 'complete'
            or type(evidence.get('exit_code')) is not int or evidence['exit_code'] == 0
            or evidence.get('argv') != [str(environment.prefix / 'bin/npm'), 'install', '--package-lock-only', '--ignore-scripts']
            or evidence.get('cwd') != str(work) or evidence.get('runtime_identity') != environment.fingerprint
            or cleanup.get('status') != 'cleaned' or cleanup.get('returncode') != evidence['exit_code']
            or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
        raise StateConflict('Generator failure lacks a completed command and confirmed owned cleanup')
    key = 'candidate-failed-generator/' + ref.id + '/' + digest(intent)
    original = {k: v for k, v in data.items() if k != 'failed_derivation'}
    observation = {'version': 1, 'candidate': ref.model_dump(), 'intent': intent,
        'candidate_record': original, 'failure': evidence, 'cleanup': cleanup,
        'environment': {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                        'resolution': environment.resolution, 'candidate_source': environment.candidate_source}}
    existing = store.get(ref.run, key)
    if existing is not None:
        if existing.get('input') != observation or existing.get('phase') != 'captured':
            raise StateConflict('Failed generator capture is unknown or changed; do not collect a new scene')
        require_failure(candidates, ref, key)
        return {'key': key, 'receipt': existing['receipt']}
    if data.get('failed_derivation'):
        raise StateConflict('Candidate already owns another failed generator observation')
    started = {'version': 1, 'phase': 'capturing', 'input': observation}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) is not None
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data):
            raise StateConflict('Generator observation changed before source capture')
        store._put(db, ref.run, key, started)
    entries = collect(source, candidates.artifacts, sensitive_paths=data['spec']['sensitive_paths'],
        placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    changed = delta(before.entries, entries)
    unexpected = [row['path'] for row in changed if row['path'] not in outputs and not (
        row['before'] is None and row['after'] and row['after']['kind'] == 'directory'
        and any(path.startswith(row['path'] + '/') for path in outputs))]
    snapshot = SourceSeal(candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
        root_mode=ref.directory_mode, origin='controller', predecessor=ref.seal, entries=entries,
        delta=delta(data['baseline']['accepted_entries'], entries), author_delta=before.author_delta, cleanup=cleanup)
    receipt = candidates.artifacts.put({'version': 1, 'kind': 'failed_generator', 'input': observation,
        'source': candidates.artifacts.put(snapshot.model_dump(), 'failed_generator_source'),
        'delta': changed, 'unexpected_paths': unexpected}, 'failed_generator_observation')
    completed = {**started, 'phase': 'captured', 'receipt': receipt}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) != started
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data
                or _shape(collect(source, sensitive_paths=data['spec']['sensitive_paths'],
                    placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])) != _shape(entries)):
            raise StateConflict('Failed generator source changed before observation publication')
        store._put(db, ref.run, key, completed)
        store._put(db, ref.run, candidates._key(ref.id), {**data, 'failed_derivation': {'key': key, 'receipt': receipt}})
    return {'key': key, 'receipt': receipt}


def require_failure(candidates, ref, key):
    """Verify retained facts only; this cannot return an execution capability."""
    record = candidates.store.get(ref.run, key, {})
    if record.get('phase') != 'captured':
        raise StateConflict('Failed generator source capture has no known completion')
    receipt = candidates.artifacts.json(record['receipt'])
    data = candidates.record(ref)
    expected = record.get('input', {})
    if (receipt.get('version') != 1 or receipt.get('kind') != 'failed_generator'
            or receipt.get('input') != expected or expected.get('candidate') != ref.model_dump()
            or key != 'candidate-failed-generator/' + ref.id + '/' + digest(expected.get('intent'))
            or data.get('failed_derivation') != {'key': key, 'receipt': record['receipt']}
            or {k: v for k, v in data.items() if k != 'failed_derivation'} != expected.get('candidate_record')
            or data.get('pending_derivation') != expected.get('intent')):
        raise StateConflict('Failed generator observation lost its original owner and operation')
    snapshot = SourceSeal.model_validate(candidates.artifacts.json(receipt['source']))
    actual = collect(Path(ref.source), sensitive_paths=data['spec']['sensitive_paths'],
        placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    if (snapshot.candidate != ref.id or snapshot.source != ref.source or snapshot.predecessor != ref.seal
            or snapshot.directory_identity != ref.directory_identity or snapshot.root_mode != ref.directory_mode
            or snapshot.origin != 'controller' or snapshot.author_delta != before.author_delta
            or snapshot.delta != delta(data['baseline']['accepted_entries'], snapshot.entries)
            or snapshot.cleanup != expected['cleanup'] or _shape(snapshot.entries) != _shape(actual)
            or receipt['delta'] != delta(before.entries, snapshot.entries)):
        raise StateConflict('Failed generator source or complete delta changed')
    for entry in snapshot.entries.values():
        if entry['kind'] == 'file':
            raw = candidates.artifacts.bytes(entry['object'])
            if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                raise StateConflict('Failed generator file archive is corrupt')
    return receipt
