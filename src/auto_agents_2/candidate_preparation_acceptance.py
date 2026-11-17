"""Normal candidate acceptance after exact same-source preparation gates."""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_preparation_review import ReviewCall
from .candidate_workspace import AcceptanceReceipt, CandidateRef
from .faults import StateConflict
from .models import ImplementationMetadata, ReviewResult
from .util import digest

_scope = ContextVar('preparation_candidate_acceptance', default=None)


def require_protection(engine, db, ref, data):
    from .authoring import protection_context
    from .candidate_workspace import WorkspaceAccess, source_identity_scope
    from .delivery_design_reentry import DeliveryDesignReentry
    candidates, store = engine.authoring.candidates, engine.store
    cleanup, writer = data['cleanup'], data['writer']
    if (writer['status'] != 'cleaned' or cleanup.get('status') != 'cleaned'
            or cleanup.get('attempt') != writer['attempt'] or cleanup.get('lease') != writer['lease']
            or store.checkpoint_get_db(db, ref.run, 'candidate-cleanup/' + writer['attempt']) != cleanup
            or candidates.artifacts.json(data['author_seal'])['cleanup'] != cleanup):
        raise StateConflict('Preparation acceptance lost its original managed writer cleanup')
    precheck = candidates.artifacts.json(data['precheck'])
    if precheck['seal'] != ref.seal:
        raise StateConflict('Preparation acceptance lost its original precheck')
    if not precheck['protected_paths']:
        if candidates.artifacts.json(data['execution_gate']) != {'version': 1, 'candidate': ref.id,
                'seal': ref.seal, 'kind': 'no_protected_delta', 'precheck': data['precheck']}:
            raise StateConflict('Unprotected preparation changed its original execution receipt')
        return
    failure = store.checkpoint_get_db(db, ref.run, PREFIX + ref.id + '/input')
    saved = failure['input']['controls'][data['spec']['operation']]
    history = store.checkpoint_get_db(db, ref.run, 'candidate-protection-history/' + ref.id + '/' + ref.seal['hash'])
    if not history or history['candidate'] != ref.model_dump():
        raise StateConflict('Preparation acceptance lost its actual protection history')
    # The original in-memory author seal reference used ArtifactStore's normal
    # hash/kind/bytes order. Its canonical archived copy sorts those keys; the
    # old human-readable authority projection preserves value order. Rebuild
    # that exact producer encoding, without accepting an alternative basis.
    seal_ref = candidates.artifacts.reference(candidates.artifacts.json(ref.seal), ref.seal['kind'])
    if seal_ref != ref.seal:
        raise StateConflict('Protection source reference no longer names its original bytes')
    original_ref = ref.model_copy(update={'seal': seal_ref})
    request = protection_context(original_ref, {**saved['request'], 'source_history': history['history']},
                                 candidates.verify_seal(ref, ref.seal), data['precheck'])
    proof = candidates.artifacts.json(data['protection_observation'])
    if (data['protection_request'] != digest(request) or proof['request'] != digest(request)
            or proof['approved'] is not True or data['gates'].get('protection') != data['protection_observation']
            or data['execution_gate'] != data['protection_observation']):
        raise StateConflict('Preparation protection request or execution approval changed')
    invocation = store.checkpoint_get_db(db, ref.run, 'invocation/' + proof['operation'])
    if invocation != proof['invocation']:
        raise StateConflict('Preparation protection invocation changed')
    access = WorkspaceAccess(mode='read_only', purpose='protection_review', candidate=ref, input_seal=ref.seal)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        normalized, schema = engine._prepare_invocation_context('review', request, ReviewResult,
            Path(ref.source), ref.run, proof['operation'], access)
        if DeliveryDesignReentry(engine).invocation_receipt(ref.run, 'review', proof['operation'], ref, access, normalized, schema) != invocation:
            raise StateConflict('Preparation protection lost its full original response/authority/transport receipt')


def accepted_postimage(candidates, db, ref, before, *, commit=True):
    key, store = PREFIX + ref.id, candidates.store
    result = store.checkpoint_get_db(db, ref.run, key + '/candidate-acceptance')
    if result is None:
        return before
    try:
        inputs = store.checkpoint_get_db(db, ref.run, key + '/candidate-acceptance-input')
        failure = store.checkpoint_get_db(db, ref.run, key + '/input')
        saved = failure['input']['controls'][before['spec']['operation']]
        metadata = {**ImplementationMetadata.model_validate(saved['implementation']).model_dump(),
                    'output_protocol': 'workspace-files-v1'}
        metadata_ref = candidates.artifacts.reference(metadata, 'accepted_candidate_metadata')
        receipt = AcceptanceReceipt(candidate=ref.id, seal=ref.seal, spec_hash=digest(before['spec']),
            metadata=metadata_ref, gates=before['gates'], contracts=before['spec']['contracts']).model_dump()
        pointer = candidates.artifacts.reference(receipt, 'candidate_acceptance')
        after = {**before, 'status': 'ACCEPTED', 'acceptance': pointer}
        if (inputs['candidate'] != ref.model_dump() or inputs['before'] != before or inputs['metadata'] != metadata
                or inputs['checks'] != store.checkpoint_get_db(db, ref.run, key + '/task-checks')
                or inputs['review'] != store.checkpoint_get_db(db, ref.run, key + '/task-review')
                or inputs['reviewed'] != store.checkpoint_get_db(db, ref.run, key + '/task-reviewed')
                or result != {'version': 1, 'input': digest(inputs), 'candidate': ref.model_dump(),
                    'before': before, 'after': after, 'receipt': pointer}
                or candidates.artifacts.json(metadata_ref) != metadata
                or candidates.artifacts.json(pointer) != receipt):
            raise StateConflict('Preparation acceptance lost its exact normal metadata/gates/postimage')
        for gate in before['gates'].values():
            proof = candidates.artifacts.json(gate)
            for evidence in proof.get('evidence', []):
                candidates.artifacts.bytes(evidence)
        if commit:
            from .candidate_preparation_commit import expected
            after = expected(candidates, db, ref, after)
        return after
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation acceptance evidence is missing or corrupt') from exc


def permit(candidates, ref, data, *, execution):
    active = _scope.get()
    if active is None or execution:
        return False
    call, inputs = active
    if candidates.store.root != call.engine.store.root or ref != call.ref:
        raise StateConflict('Preparation acceptance cannot borrow another candidate')
    call.guard()
    from .candidate_preparation_gates import candidate_postimage
    with candidates.store.connect() as db:
        db.execute('BEGIN')
        expected = candidate_postimage(candidates, db, ref, call.frame.input['candidate_record'])
        if data != expected or candidates.store.checkpoint_get_db(db, ref.run, call.frame.key + '/candidate-acceptance-input') != inputs:
            raise StateConflict('Preparation acceptance lost its exact candidate reservation')
    return True


def accept(engine, rid, task, plan, saved, environment, context):
    from .candidate_preparation_gates import candidate_postimage
    ref = CandidateRef.model_validate(saved['candidate'])
    store, candidates, key = engine.store, engine.authoring.candidates, PREFIX + ref.id
    call = ReviewCall(engine, rid, task, plan, saved, environment, context, store.get(rid, key + '/task-review-input'))
    call.guard()
    metadata = {**ImplementationMetadata.model_validate(saved['implementation']).model_dump(),
                'output_protocol': 'workspace-files-v1'}
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        before = candidate_postimage(candidates, db, ref, call.frame.input['candidate_record'], acceptance=False)
        require_protection(engine, db, ref, before)
        reviewed = store.checkpoint_get_db(db, rid, key + '/task-review')
        checked = store.checkpoint_get_db(db, rid, key + '/task-checks')
        if checked['problem'] is not None or reviewed['review']['approved'] is not True:
            raise StateConflict('Preparation acceptance requires actual complete checks and independent approval')
        inputs = {'version': 1, 'candidate': ref.model_dump(), 'before': before, 'metadata': metadata,
            'checks': checked, 'review': reviewed, 'reviewed': store.checkpoint_get_db(db, rid, key + '/task-reviewed')}
        existing = store.checkpoint_get_db(db, rid, key + '/candidate-acceptance-input')
        if existing is not None and existing != inputs:
            raise StateConflict('Preparation acceptance cannot refresh its original input')
        completed = store.checkpoint_get_db(db, rid, key + '/candidate-acceptance')
        if completed is not None:
            after = accepted_postimage(candidates, db, ref, before)
            if store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != after:
                raise StateConflict('Completed preparation acceptance lost its actual candidate postimage')
            return completed['receipt']
    if existing is None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call.guard(db)
            if store.checkpoint_get_db(db, rid, key + '/candidate-acceptance-input') is not None:
                raise StateConflict('Preparation acceptance already has an original input')
            store._put(db, rid, key + '/candidate-acceptance-input', inputs)
    def publish(current_ref, after, receipt):
        metadata_ref = engine.artifacts.reference(metadata, 'accepted_candidate_metadata')
        body = AcceptanceReceipt(candidate=ref.id, seal=ref.seal, spec_hash=digest(before['spec']),
            metadata=metadata_ref, gates=before['gates'], contracts=before['spec']['contracts']).model_dump()
        expected = engine.artifacts.reference(body, 'candidate_acceptance')
        wanted = {**before, 'status': 'ACCEPTED', 'acceptance': expected}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            call.guard(db)
            require_protection(engine, db, ref, before)
            if (current_ref != ref or after != wanted or receipt != expected
                    or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != before
                    or store.checkpoint_get_db(db, rid, key + '/candidate-acceptance-input') != inputs
                    or store.checkpoint_get_db(db, rid, key + '/candidate-acceptance') is not None
                    or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                    or not _registered(engine, db, rid, metadata_ref, metadata)
                    or not _registered(engine, db, rid, receipt, body)):
                raise StateConflict('Normal preparation acceptance changed before its actual transaction')
            store._put(db, rid, key + '/candidate-acceptance', {'version': 1, 'input': digest(inputs),
                'candidate': ref.model_dump(), 'before': before, 'after': deepcopy(after), 'receipt': receipt})
            store._put(db, rid, candidates._key(ref.id), after)
    metadata_ref = engine.artifacts.reference(metadata, 'accepted_candidate_metadata')
    receipt_body = AcceptanceReceipt(candidate=ref.id, seal=ref.seal, spec_hash=digest(before['spec']),
        metadata=metadata_ref, gates=before['gates'], contracts=before['spec']['contracts']).model_dump()
    receipt_ref = engine.artifacts.reference(receipt_body, 'candidate_acceptance')
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        registered = (_registered(engine, db, rid, metadata_ref, metadata)
                      and _registered(engine, db, rid, receipt_ref, receipt_body))
    if registered:
        publish(ref, {**before, 'status': 'ACCEPTED', 'acceptance': receipt_ref}, receipt_ref)
        return receipt_ref
    token = _scope.set((call, inputs))
    try:
        return candidates.accept(ref, metadata, publication=publish)
    finally:
        _scope.reset(token)
