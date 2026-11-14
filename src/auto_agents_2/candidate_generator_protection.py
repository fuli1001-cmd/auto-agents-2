"""Independent protection observation for one completed generator inspection."""
from .authoring import (
    ProtectionRejected,
    protection_context,
    protection_request,
    validate_protection_authority,
)
from .candidate_workspace import CandidateRef
from .faults import StateConflict
from .util import digest


def expected_candidate(candidates, rid, key, value, prechecked, record):
    ref = CandidateRef.model_validate(prechecked['ref'])
    seal = candidates.verify_seal(ref, ref.seal)
    precheck = candidates.artifacts.json(prechecked['precheck'])
    request = protection_context(ref, value['consumer']['request'], seal, prechecked['precheck'])
    operation = 'candidate-protection/' + ref.id + '/' + ref.seal['hash']
    if (not precheck['protected_paths'] or record.get('version') != 1
            or record.get('input') != prechecked or record.get('request') != request
            or record.get('operation') != operation or record.get('candidate') != ref.model_dump()):
        raise StateConflict('Generator protection review lost its exact prechecked source and request')
    expected = {**prechecked, 'protection_request': digest(request)}
    if record['phase'] == 'launched':
        return expected
    if record['phase'] not in {'approved', 'rejected'}:
        raise StateConflict('Generator protection review has an unknown result')
    proof = candidates.artifacts.json(record['receipt'])
    invocation = candidates.store.get(rid, 'invocation/' + operation)
    validate_protection_authority(candidates, ref, request, operation, invocation)
    approved = record['phase'] == 'approved'
    if (proof != {'version': 1, 'candidate': ref.id, 'seal': ref.seal, 'request': digest(request),
                 'operation': operation, 'invocation': invocation, 'approved': approved}
            or not invocation or invocation.get('result', {}).get('approved') is not approved):
        raise StateConflict('Generator protection receipt lost its exact independent invocation')
    expected['protection_observation'] = record['receipt']
    if approved:
        expected['gates'] = {**expected.get('gates', {}), 'protection': record['receipt']}
    return expected


async def protect(engine, rid, key):
    from .candidate_generator_recheck import require
    store, candidates = engine.store, engine.authoring.candidates
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = store.checkpoint_get_db(db, rid, key)
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        precheck = store.checkpoint_get_db(db, rid, key + '/precheck')
        if precheck is None:
            raise StateConflict('Generator protection requires its completed precheck')
        ref = CandidateRef.model_validate(precheck['candidate'])
        old = store.checkpoint_get_db(db, rid, key + '/protection')
        if old and old['phase'] in {'approved', 'rejected'}:
            if old['phase'] == 'rejected':
                raise ProtectionRejected('Independent generator protection rejected execution; retain the candidate')
            return old['receipt']
        if old:
            invocation = store.checkpoint_get_db(db, rid, 'invocation/' + old['operation'], {})
            if not invocation.get('result'):
                raise StateConflict('Generator protection launch outcome is unknown; do not repeat its invocation')
            record = old
        else:
            _, _, request = protection_request(candidates, ref, value['consumer']['request'])
            record = {'version': 1, 'phase': 'launched', 'candidate': ref.model_dump(),
                      'input': precheck['postimage'], 'request': request,
                      'operation': 'candidate-protection/' + ref.id + '/' + ref.seal['hash']}
            postimage = expected_candidate(candidates, rid, key, value, precheck['postimage'], record)
            store._put(db, rid, key + '/protection', record)
            store._put(db, rid, candidates._key(ref.id), postimage)
    receipt, proof, _, _ = await engine.authoring.protection_observation(ref, record['request'])
    completed = {**record, 'phase': 'approved' if proof['approved'] else 'rejected', 'receipt': receipt}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, key + '/protection') != record:
            raise StateConflict('Generator protection observation owner changed before publication')
        postimage = expected_candidate(candidates, rid, key, value, precheck['postimage'], completed)
        store._put(db, rid, key + '/protection', completed)
        store._put(db, rid, candidates._key(ref.id), postimage)
    if not proof['approved']:
        raise ProtectionRejected('Independent generator protection rejected execution; retain the candidate')
    return receipt
