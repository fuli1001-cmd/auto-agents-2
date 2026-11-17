"""Normal source-bound gates after the exact independent preparation review."""
from copy import deepcopy

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_review import ReviewCall
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .models import CheckResult
from .util import digest

NAMES = ('formal_checks', 'implementation_review')


def candidate_postimage(candidates, db, ref, before, *, acceptance=True):
    store, key = candidates.store, PREFIX + ref.id
    inputs = store.checkpoint_get_db(db, ref.run, key + '/candidate-gates-input')
    data = deepcopy(before)
    if inputs is None:
        if any(store.checkpoint_get_db(db, ref.run, key + '/candidate-gate/' + name) is not None for name in NAMES):
            raise StateConflict('Preparation candidate gate lost its original input')
        return data
    if inputs['candidate'] != ref.model_dump() or inputs['candidate_record'] != before:
        raise StateConflict('Preparation gate input changed its original candidate')
    checked = store.checkpoint_get_db(db, ref.run, key + '/task-checks')
    reviewed = store.checkpoint_get_db(db, ref.run, key + '/task-review')
    if inputs['checks'] != checked or inputs['review'] != reviewed or not reviewed['review']['approved']:
        raise StateConflict('Preparation gate lost its exact successful checks and independent review')
    missing = False
    for name in NAMES:
        produced = store.checkpoint_get_db(db, ref.run, key + '/candidate-gate/' + name)
        if produced is None:
            missing = True
            continue
        if missing:
            raise StateConflict('Preparation gates cannot skip their fixed predecessor')
        item = inputs['evidence'][name]
        kind = 'candidate_formal_checks' if name == 'formal_checks' else 'candidate_implementation_review'
        if item['ref']['kind'] != kind or candidates.artifacts.reference(item['value'], kind) != item['ref'] or candidates.artifacts.json(item['ref']) != item['value']:
            raise StateConflict('Preparation gate lost its original evidence artifact')
        if name == 'formal_checks':
            if item['value']['binding'] != store.checkpoint_get_db(db, ref.run, key + '/task-checks-input')['execution'] or item['value']['checks'] != checked['checks']:
                raise StateConflict('Formal gate differs from its original verifier')
        elif item['value'] != reviewed['invocation']:
            raise StateConflict('Implementation gate differs from its independent invocation')
        gate = {'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'kind': name,
                'passed': True, 'evidence': [item['ref']], 'spec_hash': digest(data['spec'])}
        receipt = candidates.artifacts.reference(gate, 'candidate_gate')
        after = deepcopy(data)
        after.setdefault('gate_history', []).append(receipt)
        after['gates'] = {**after.get('gates', {}), name: receipt}
        if (produced != {'version': 1, 'input': digest(inputs), 'before': data, 'after': after, 'receipt': receipt}
                or candidates.artifacts.json(receipt) != gate):
            raise StateConflict('Preparation gate changed its exact normal candidate postimage')
        data = after
    if acceptance:
        from .candidate_preparation_acceptance import accepted_postimage
        data = accepted_postimage(candidates, db, ref, data)
    return data


def retain(engine, rid, task, plan, saved, environment, context):
    ref = CandidateRef.model_validate(saved['candidate'])
    store, candidates, key = engine.store, engine.authoring.candidates, PREFIX + ref.id
    review_input = store.get(rid, key + '/task-review-input')
    call = ReviewCall(engine, rid, task, plan, saved, environment, context, review_input)
    call.guard()
    checked, reviewed = store.get(rid, key + '/task-checks'), store.get(rid, key + '/task-review')
    if checked['problem'] is not None or reviewed['review']['approved'] is not True:
        raise StateConflict('Candidate gates require successful checks and the actual independent approval')
    observation = engine._verification_observation(call.frame.commands,
        [CheckResult.model_validate(row) for row in checked['checks']], environment, checked['production'])
    values = {'formal_checks': {'binding': call.frame.binding.model_dump(), 'checks': checked['checks'], 'observation': observation},
              'implementation_review': reviewed['invocation']}
    kinds = {'formal_checks': 'candidate_formal_checks', 'implementation_review': 'candidate_implementation_review'}
    inputs = {'version': 1, 'candidate': ref.model_dump(), 'candidate_record': call.frame.input['candidate_record'],
              'checks': checked, 'review': reviewed,
              'evidence': {name: {'value': value, 'ref': engine.artifacts.reference(value, kinds[name])} for name, value in values.items()}}
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        existing = store.checkpoint_get_db(db, rid, key + '/candidate-gates-input')
        if existing is not None and existing != inputs:
            raise StateConflict('Candidate gates cannot refresh their original reviewed input')
        if existing is not None and all(store.checkpoint_get_db(db, rid, key + '/candidate-gate/' + name) is not None for name in NAMES):
            after = candidate_postimage(candidates, db, ref, inputs['candidate_record'])
            if store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != after:
                raise StateConflict('Completed candidate gates lost their actual postimage')
            return after
    if existing is None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call.guard(db)
            if store.checkpoint_get_db(db, rid, key + '/candidate-gates-input') is not None:
                raise StateConflict('Candidate gates already have an original input')
            store._put(db, rid, key + '/candidate-gates-input', inputs)
    for name in NAMES:
        with store.connect() as db:
            db.execute('BEGIN')
            call.guard(db)
            before = candidate_postimage(candidates, db, ref, inputs['candidate_record'])
            if store.checkpoint_get_db(db, rid, key + '/candidate-gate/' + name) is not None:
                continue
            item = inputs['evidence'][name]
            registered = _registered(engine, db, rid, item['ref'], item['value'])
            gate = {'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'kind': name,
                    'passed': True, 'evidence': [item['ref']], 'spec_hash': digest(before['spec'])}
            gate_ref = engine.artifacts.reference(gate, 'candidate_gate')
            gate_registered = _registered(engine, db, rid, gate_ref, gate)
        if not registered and engine.artifacts.put(item['value'], kinds[name]) != item['ref']:
            raise StateConflict('Candidate gate evidence changed during record production')
        def publish(current_ref, after, receipt):
            gate = {'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'kind': name, 'passed': True,
                    'evidence': [item['ref']], 'spec_hash': digest(before['spec'])}
            expected_receipt = engine.artifacts.reference(gate, 'candidate_gate')
            expected_after = deepcopy(before)
            expected_after.setdefault('gate_history', []).append(expected_receipt)
            expected_after['gates'] = {**expected_after.get('gates', {}), name: expected_receipt}
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                call.guard(db)
                if (current_ref != ref or after != expected_after or receipt != expected_receipt
                        or candidates.artifacts.json(receipt) != gate
                        or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != before
                        or store.checkpoint_get_db(db, rid, key + '/candidate-gates-input') != inputs
                        or store.checkpoint_get_db(db, rid, key + '/candidate-gate/' + name) is not None
                        or not _registered(engine, db, rid, item['ref'], item['value'])):
                    raise StateConflict('Normal candidate gate changed before its guarded publication')
                store._put(db, rid, key + '/candidate-gate/' + name,
                    {'version': 1, 'input': digest(inputs), 'before': before, 'after': after, 'receipt': receipt})
                store._put(db, rid, candidates._key(ref.id), after)
        if gate_registered:
            after = deepcopy(before)
            after.setdefault('gate_history', []).append(gate_ref)
            after['gates'] = {**after.get('gates', {}), name: gate_ref}
            publish(ref, after, gate_ref)
        else:
            candidates.retain_gate(ref, name, [item['ref']], passed=True, publication=publish)
    return candidates.record(ref)
