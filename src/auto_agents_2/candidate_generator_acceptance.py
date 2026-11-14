"""Accept the actual inspected source before its separate Git/consumer handoff."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_workspace import AcceptanceReceipt, CandidateRef, WorkspaceAccess
from .faults import StateConflict
from .util import digest

_scope = ContextVar('generator_inspection_acceptance', default=None)


def expected_candidate(candidates, rid, key, before, *, record=None):
    record = record if record is not None else candidates.store.get(rid, key + '/acceptance')
    if record is None:
        return before
    if record.get('version') != 1 or record.get('before') != before or record.get('phase') not in {'gated', 'accepted'}:
        raise StateConflict('Inspection acceptance changed its original candidate')
    ref = CandidateRef.model_validate(before['ref'])
    checked, review = record['checks'], record['review']
    if (checked != candidates.store.get(rid, key + '/checks') or checked.get('phase') != 'completed'
            or review != candidates.store.get(rid, key + '/review') or review.get('phase') != 'approved'
            or not review.get('review', {}).get('approved') or review['input']['checks'] != checked):
        raise StateConflict('Inspection acceptance lost its approved source-bound consumers')
    evidence = {'formal_checks': {'binding': checked['execution'], 'checks': checked['checks'],
                'observation': review['input']['request']['verification_observation']},
                'implementation_review': review['invocation']}
    gates = {}
    for name, value in evidence.items():
        proof = record['evidence'][name]
        if candidates.artifacts.json(proof) != value:
            raise StateConflict('Inspection acceptance gate substituted its producer evidence')
        receipt = record['gates'][name]
        if candidates.artifacts.json(receipt) != {'version': 1, 'candidate': ref.id, 'seal': ref.seal,
                'kind': name, 'passed': True, 'evidence': [proof], 'spec_hash': digest(before['spec'])}:
            raise StateConflict('Inspection acceptance gate changed its source or contract')
        gates[name] = receipt
    result = {**deepcopy(before), 'gate_history': [*before.get('gate_history', []), *gates.values()],
              'gates': {**before.get('gates', {}), **gates}}
    if record['phase'] == 'accepted':
        acceptance = AcceptanceReceipt.model_validate(candidates.artifacts.json(record['receipt']))
        if (acceptance.candidate != ref.id or acceptance.seal != ref.seal
                or acceptance.spec_hash != digest(before['spec']) or acceptance.gates != result['gates']
                or acceptance.contracts != before['spec']['contracts']
                or candidates.artifacts.json(acceptance.metadata) != record['metadata']):
            raise StateConflict('Inspection acceptance receipt belongs to another source or metadata')
        result.update(status='ACCEPTED', acceptance=record['receipt'])
    from .candidate_generator_commit import expected_candidate as committed_candidate
    return committed_candidate(candidates, rid, key, result)


def require_acceptance(candidates, ref, data):
    active = _scope.get()
    key = data['generator_recheck']
    if active != (str(candidates.store.root), ref.run, key):
        raise StateConflict('Generator inspection has no owned acceptance publication')
    record = candidates.store.get(ref.run, key + '/acceptance', {})
    if record.get('phase') not in {'gated', 'accepted'} or data != expected_candidate(candidates, ref.run, key, record['before']):
        raise StateConflict('Generator inspection acceptance source changed')


def accept(engine, rid, key, task, plan, context):
    from .candidate_generator_checks import inspection_scope, validate_completed
    from .candidate_generator_recheck import require
    from .candidate_generator_review import require_invocation, require_materials
    store, candidates = engine.store, engine.authoring.candidates
    ref, _, checked = validate_completed(engine, rid, key)
    value = store.get(rid, key)
    if task.model_dump() != value['task'] or plan.model_dump() != value['plan']:
        raise StateConflict('Candidate acceptance task/plan contract changed')
    review = store.get(rid, key + '/review', {})
    if review.get('phase') != 'approved' or not review.get('review', {}).get('approved'):
        raise StateConflict('Candidate acceptance needs independent implementation approval')
    access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
    with inspection_scope(engine, rid, key):
        engine._task_approval_context(rid, Path(ref.source), context)
        engine._task_design_context(rid, Path(ref.source))
        invocation, authority = require_invocation(engine, rid, review, access)
        if invocation != review['invocation'] or authority != review['authority']:
            raise StateConflict('Candidate acceptance lost its reviewed invocation')
        evidence = {'formal_checks': engine.artifacts.put({'binding': checked['execution'], 'checks': checked['checks'],
                    'observation': review['input']['request']['verification_observation']}, 'candidate_formal_checks'),
                    'implementation_review': engine.artifacts.put(invocation, 'candidate_implementation_review')}
        before = checked['candidate_record']
        gates = {name: engine.artifacts.put({'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'kind': name,
                    'passed': True, 'evidence': [proof], 'spec_hash': digest(before['spec'])}, 'candidate_gate')
                 for name, proof in evidence.items()}
        metadata = {**value['consumer']['implementation'], 'output_protocol': 'workspace-files-v1'}
        reserved = {'version': 1, 'phase': 'gated', 'before': before, 'checks': checked,
                    'review': review, 'evidence': evidence, 'gates': gates, 'metadata': metadata}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, key + '/review') != review:
                raise StateConflict('Independent review changed before formal gate publication or replay')
            require_materials(engine, db, rid, key, review['input'], task)
            if require_invocation(engine, rid, review, access) != (invocation, authority):
                raise StateConflict('Independent approval changed before gate publication or replay')
            old = store.checkpoint_get_db(db, rid, key + '/acceptance')
            if old is not None:
                if {name: item for name, item in old.items() if name not in {'phase', 'receipt'}} != {
                        name: item for name, item in reserved.items() if name != 'phase'}:
                    raise StateConflict('Candidate acceptance cannot refresh its original gate inputs')
                if old['phase'] == 'accepted':
                    return old['receipt']
            else:
                if candidates.record(ref) != before:
                    raise StateConflict('Candidate changed before formal gate publication')
                store._put(db, rid, key + '/acceptance', reserved)
                after = {**deepcopy(before), 'gate_history': [*before.get('gate_history', []), *gates.values()],
                         'gates': {**before.get('gates', {}), **gates}}
                store._put(db, rid, candidates._key(ref.id), after)
        def publish(current_ref, after, receipt):
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                require_materials(engine, db, rid, key, review['input'], task)
                current = store.checkpoint_get_db(db, rid, key + '/acceptance')
                if current != reserved or current_ref != ref:
                    raise StateConflict('Candidate acceptance reservation changed before publication')
                if require_invocation(engine, rid, review, access) != (invocation, authority):
                    raise StateConflict('Candidate approval changed before acceptance publication')
                completed = {**reserved, 'phase': 'accepted', 'receipt': receipt}
                store._put(db, rid, key + '/acceptance', completed)
                expected = expected_candidate(candidates, rid, key, before, record=completed)
                if after != expected:
                    raise StateConflict('Candidate acceptance attempted an unrelated postimage')
                store._put(db, rid, candidates._key(ref.id), after)
        token = _scope.set((str(store.root), rid, key))
        try:
            return candidates.accept(ref, metadata, publication=publish)
        finally:
            _scope.reset(token)
