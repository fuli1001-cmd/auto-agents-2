"""Freeze normal implementation-review materials without dispatch or acceptance."""
from copy import deepcopy
from pathlib import Path

from .candidate_environment_prerequisite import PREFIX
from .candidate_preparation_checks import ChecksFrame, evidence
from .candidate_workspace import CandidateRef, WorkspaceAccess, execution_scope
from .diagnostics import references
from .errors import AA2Error
from .faults import StateConflict
from .models import CheckResult, ReviewResult
from .review_authority import review_schema, source_identity
from .util import digest


def require_input(frame, db, value):
    from .delivery_design_reentry import DeliveryDesignReentry
    from .skill_origin import observe_git
    store, rid, key = frame.engine.store, frame.ref.run, frame.key
    frame.guard(db)
    try:
        saved = store.checkpoint_get_db(db, rid, 'develop/task/' + frame.task.id)
        checked = store.checkpoint_get_db(db, rid, key + '/task-checks')
        operation = 'develop/task/' + frame.task.id + '/candidate-review/' + digest([
            frame.ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
        access = WorkspaceAccess(mode='read_only', purpose='implementation_review',
                                 candidate=frame.ref, input_seal=frame.ref.seal)
        history = value['history']
        normalized, schema = frame.engine._prepare_invocation_context('review', value['request'], ReviewResult,
            Path(frame.ref.source), rid, operation, access)
        if (value['version'] != 1 or value['candidate'] != frame.ref.model_dump()
                or value['context'] != frame.review_context
                or value['consumer'] != saved or value['checks'] != evidence(frame, db, checked['checks'])
                or value['operation'] != operation or value['access'] != access.model_dump()
                or value['schema'] != review_schema(ReviewResult).model_json_schema()
                or normalized != value['normalized'] or schema.model_json_schema() != value['schema']
                or value['authority'] != source_identity(lambda name: store._submitted_answers(db, rid)
                    if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name))
                or value['history']['record'] != value['request']['source_history']
                or store.checkpoint_get_db(db, rid, history['producer']) != history['record']
                or frame.engine.artifacts.json(history['record']['artifact']) != history['manifest']
                or history['objects'] != sorted({digest(ref): ref for ref in references(history['manifest'])}.values(), key=digest)
                or history['manifest']['source_hash'] != frame.check_input['source_hash']
                or history['inputs'] != DeliveryDesignReentry(frame.engine).final_history_inputs(rid)
                or history['manifest']['scope'] != frame.task.allowed_paths):
            raise StateConflict('Preparation review lost its original normal request/history/checks input')
        for pointer in [*references(value['request']), *history['objects']]:
            frame.engine.artifacts.bytes(pointer)
        for label, commit in history['record']['anchors'].items():
            selected = history['inputs']['baseline'] if label == 'baseline' else label
            if observe_git(frame.engine.project, 'rev-parse', '--verify', selected + '^{commit}') != commit:
                raise StateConflict('Implementation review history Git anchor changed')
        frame.guard(db)
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Original implementation-review materials are missing or corrupt') from exc
    return value


def prepare(engine, rid, task, plan, saved, environment, context):
    from .delivery_design_reentry import DeliveryDesignReentry
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    frame = ChecksFrame(engine, ref, task, plan, environment)
    frame.review_context = deepcopy(context)
    frame.check_input = engine.store.get(rid, key + '/task-checks-input')
    with frame.active(), execution_scope(frame.binding, engine.authoring.candidates):
        existing = engine.store.get(rid, key + '/task-review-input')
        if existing is not None:
            with engine.store.connect() as db:
                db.execute('BEGIN')
                return require_input(frame, db, existing)
        checked = engine.store.get(rid, key + '/task-checks')
        with engine.store.connect() as db:
            db.execute('BEGIN')
            if checked != evidence(frame, db, checked['checks']) or checked['problem'] is not None:
                raise StateConflict('Review input needs the original successful task checks')
        observation = engine._verification_observation(frame.commands,
            [CheckResult.model_validate(row) for row in checked['checks']], environment, checked['production'])
        producer = {}
        history_inputs = DeliveryDesignReentry(engine).final_history_inputs(rid)
        # Normal history/context construction stays outside every writer TX.
        request = engine._implementation_review_context(rid, task, saved, plan, context,
            saved['implementation'], ref, observation, environment, record_outcome=False, history_out=producer)
        operation = 'develop/task/' + task.id + '/candidate-review/' + digest([
            ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
        access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
        normalized, schema = engine._prepare_invocation_context('review', request, ReviewResult,
            Path(ref.source), rid, operation, access)
        if not issubclass(schema, ReviewResult) or schema.model_json_schema() != review_schema(ReviewResult).model_json_schema():
            raise StateConflict('Preparation review requires the normal implementation-review schema')
        history = request['source_history']
        manifest = engine.artifacts.json(history['artifact'])
        value = {'version': 1, 'candidate': ref.model_dump(), 'consumer': saved, 'checks': checked,
            'context': frame.review_context,
            'operation': operation, 'access': access.model_dump(), 'request': request,
            'normalized': normalized, 'schema': schema.model_json_schema(), 'authority': engine.authority.identity(rid),
            'history': {'inputs': history_inputs, 'producer': producer['key'], 'record': history, 'manifest': manifest,
                'objects': sorted({digest(ref): ref for ref in references(manifest)}.values(), key=digest)}}
        name = key + '/task-review-input'
        def publish(db, actual):
            require_input(frame, db, value)
            if actual != {name: value} or engine.store.checkpoint_get_db(db, rid, name) is not None:
                raise StateConflict('Implementation-review input already has an original producer')
            return {}
        engine.store.checkpoints(rid, {name: value}, publication=publish)
        return value
