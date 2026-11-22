"""Publish the normal acceptance of one independently reviewed repaired task."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from .candidate_initial_repair import _registered_author_seal
from .candidate_initial_review import ReviewFrame
from .candidate_workspace import AcceptanceReceipt, source_identity_scope
from .delivery_design_reentry import DeliveryDesignReentry
from .faults import StateConflict
from .models import ImplementationMetadata
from .util import digest

GATES = ('formal_checks', 'implementation_review')
KINDS = {'formal_checks': 'candidate_formal_checks', 'implementation_review': 'candidate_implementation_review'}
_scope = ContextVar('initial_repair_acceptance', default=None)


def _key(record):
    return record['consumer']['initial_resolution_repair'] + '/acceptance'


def _inputs(store, db, rid, record, before):
    key = record['consumer']['initial_resolution_repair']
    def get(suffix):
        return store.checkpoint_get_db(db, rid, key + suffix)
    handoff, checks, review, review_input = (get(suffix) for suffix in
        ('/task-consumer', '/formal-checks/result', '/independent-review/result', '/independent-review/input'))
    binding = get('/formal-checks')['binding']
    if (checks['passed'] is not True or review['review']['approved'] is not True
            or review['input'] != digest(review_input) or review_input['checks'] != checks
            or handoff['after'] != review_input['consumer'] or before['ref'] != handoff['after']['candidate']
            or binding['candidate'] != before['ref'] or binding['gate'] != before['execution_gate']
            or review['review'] != review['invocation']['result']):
        raise StateConflict('Initial repair acceptance needs its original successful checks and independent approval')
    values = {'formal_checks': {'binding': binding, 'checks': checks['checks'],
        'observation': review_input['request']['verification_observation']},
        'implementation_review': review['invocation']}
    metadata = {**ImplementationMetadata.model_validate(handoff['after']['implementation']).model_dump(),
                'output_protocol': 'workspace-files-v1'}
    return {'version': 1, 'owner': digest(record), 'candidate': before['ref'], 'before': before,
            'handoff': digest(handoff), 'checks': digest(checks), 'review': digest(review),
            'metadata': metadata, 'evidence': values}


def _projection(candidates, inputs, before, step):
    artifacts, ref = candidates.artifacts, before['ref']
    after = deepcopy(before)
    if step in GATES:
        body = {'version': 1, 'candidate': ref['id'], 'seal': ref['seal'], 'kind': step, 'passed': True,
            'evidence': [artifacts.reference(inputs['evidence'][step], KINDS[step])],
            'spec_hash': digest(before['spec'])}
        receipt = artifacts.reference(body, 'candidate_gate')
        after.setdefault('gate_history', []).append(receipt)
        after['gates'] = {**after.get('gates', {}), step: receipt}
    else:
        if step != 'accepted' or any(name not in before.get('gates', {}) for name in GATES):
            raise StateConflict('Initial repair acceptance lost the required normal gate sequence')
        metadata = artifacts.reference(inputs['metadata'], 'accepted_candidate_metadata')
        body = AcceptanceReceipt(candidate=ref['id'], seal=ref['seal'], spec_hash=digest(before['spec']),
            metadata=metadata, gates=before['gates'], contracts=before['spec']['contracts']).model_dump()
        receipt = artifacts.reference(body, 'candidate_acceptance')
        after.update(status='ACCEPTED', acceptance=receipt)
    return body, {'version': 1, 'input': digest(inputs), 'before': before, 'after': after, 'receipt': receipt}


def _require_artifacts(candidates, db, rid, inputs, step, body, value):
    artifacts = candidates.artifacts
    if step in GATES:
        evidence, pointer = inputs['evidence'][step], body['evidence'][0]
    else:
        evidence, pointer = inputs['metadata'], body['metadata']
    if (not _registered_author_seal(artifacts, db, rid, pointer, evidence)
            or not _registered_author_seal(artifacts, db, rid, value['receipt'], body)):
        raise StateConflict('Initial repair acceptance evidence has no exact artifact registration')


def candidate_image(candidates, db, rid, record, before, *, include_git=True):
    """Reconstruct only this candidate's durable gate and acceptance images."""
    store, key = candidates.store, _key(record)
    inputs = store.checkpoint_get_db(db, rid, key + '/input')
    data, missing = before, False
    try:
        if inputs is not None and (before['status'] != 'EXECUTION_AUTHORIZED'
                or inputs != _inputs(store, db, rid, record, before)):
            raise StateConflict('Initial repair acceptance changed its input or prior proof')
        for step in (*GATES, 'accepted'):
            saved = store.checkpoint_get_db(db, rid, key + '/' + step)
            if saved is None:
                missing = True
                continue
            if missing or inputs is None:
                raise StateConflict('Initial repair acceptance lost a preceding receipt')
            body, value = _projection(candidates, inputs, data, step)
            if saved != value:
                raise StateConflict('Initial repair acceptance changed its exact candidate postimage')
            _require_artifacts(candidates, db, rid, inputs, step, body, value)
            data = value['after']
        if include_git:
            from .candidate_initial_commit import candidate_image as commit_image
            return commit_image(candidates, db, rid, record, data)
        return data
    except (AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial repair acceptance evidence is missing or corrupt') from exc


def permits(candidates, ref, data, publication, gate):
    """Only the exact controller-owned ordinary gate or acceptance operation."""
    selected = _scope.get()
    if selected is None:
        return False
    owner, before, step, callback = selected
    if (candidates.store.root != owner.store.root or ref != owner.ref or data != before
            or step != ('accepted' if gate is None else gate) or publication is not callback):
        raise StateConflict('Initial repair acceptance cannot borrow another gate, candidate or publisher')
    return True


@contextmanager
def reviewed_scope(engine, rid, record, environment, context, checks, reviewed):
    frame = ReviewFrame(engine, rid, record, environment, context, checks)
    store, candidates, ref = frame.store, engine.authoring.candidates, frame.ref
    candidate_key = candidates._key(ref.id)
    execution = store.get(rid, record['consumer']['initial_resolution_repair'] + '/execution-authorization')['after']
    data = candidates.record(ref)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        schema = frame.prepare()
        operation = frame.value['operation']
        invocation = DeliveryDesignReentry(engine).invocation_receipt(rid, 'review', operation, ref,
            frame.access, frame.value['normalized'], schema)
        if (not invocation or invocation != reviewed['invocation']
                or engine.authority.receipt(rid, reviewed['review']) != reviewed['authority']):
            raise StateConflict('Initial repair acceptance lost the full independent invocation or authority')

        def guard(db):
            frame.guard(db)
            if (store.checkpoint_get_db(db, rid, frame.key + '/result') != reviewed
                    or store.checkpoint_get_db(db, rid, frame.key + '/launch') != frame.launch()
                    or store.checkpoint_get_db(db, rid, 'invocation/' + operation) != invocation
                    or store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(reviewed['review'])) != reviewed['authority']):
                raise StateConflict('Initial repair acceptance lost its actual review producer')
            current = candidate_image(candidates, db, rid, record, execution)
            if store.checkpoint_get_db(db, rid, candidate_key) != current:
                raise StateConflict('Initial repair acceptance lost its exact current candidate')
            return current

        yield frame, guard


def retain(engine, rid, record, environment, context, checks, reviewed):
    with reviewed_scope(engine, rid, record, environment, context, checks, reviewed) as (frame, guard):
        store, candidates, ref, key = frame.store, engine.authoring.candidates, frame.ref, _key(record)
        candidate_key = candidates._key(ref.id)
        execution = store.get(rid, record['consumer']['initial_resolution_repair'] + '/execution-authorization')['after']
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            guard(db)
            inputs = _inputs(store, db, rid, record, execution)
            existing = store.checkpoint_get_db(db, rid, key + '/input')
            if existing is None:
                store._put(db, rid, key + '/input', inputs)
            elif existing != inputs:
                raise StateConflict('Initial repair acceptance cannot replace its original input')

        for step in (*GATES, 'accepted'):
            with store.connect() as db:
                db.execute('BEGIN')
                before = guard(db)
                if store.checkpoint_get_db(db, rid, key + '/' + step) is not None:
                    continue
            body, expected = _projection(candidates, inputs, before, step)

            def publish(current_ref, after, receipt):
                with store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if (guard(db) != before or current_ref != ref or after != expected['after']
                            or receipt != expected['receipt']
                            or store.checkpoint_get_db(db, rid, key + '/input') != inputs
                            or store.checkpoint_get_db(db, rid, key + '/' + step) is not None):
                        raise StateConflict('Initial repair normal gate or acceptance changed before publication')
                    _require_artifacts(candidates, db, rid, inputs, step, body, expected)
                    store._put(db, rid, key + '/' + step, expected)
                    store._put(db, rid, candidate_key, after)

            token = _scope.set((frame, before, step, publish))
            try:
                if step in GATES:
                    evidence = engine.artifacts.put(inputs['evidence'][step], KINDS[step])
                    candidates.retain_gate(ref, step, [evidence], passed=True, publication=publish)
                else:
                    candidates.accept(ref, inputs['metadata'], publication=publish)
            finally:
                _scope.reset(token)
        with store.connect() as db:
            db.execute('BEGIN')
            return guard(db)['acceptance']
