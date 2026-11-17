"""Hand proved preparation/check results to the original normal task consumer."""
from pathlib import Path

from .builds import verification_commands
from .candidate_environment_metadata import MetadataFrame, completed_environment, completion_value
from .candidate_environment_prerequisite import PREFIX, _registered
from .candidate_workspace import CandidateRef, ExecutionBinding, execution_scope, source_identity_scope
from .errors import AA2Error
from .faults import StateConflict
from .models import CheckResult, parse_plan
from .util import digest


def task_projection(candidates, db, ref, failure):
    store, key = candidates.store, PREFIX + ref.id
    pointer = store.checkpoint_get_db(db, ref.run, key + '/task-handoff')
    if pointer is None:
        return {}
    try:
        reservation = store.checkpoint_get_db(db, ref.run, key + '/revalidation-input')
        operation = failure['input']['candidate_record']['spec']['operation']
        before = reservation['controls'][operation]
        after = {**before, 'candidate': ref.model_dump(), 'phase': 'execution_ready'}
        expected = {'version': 1, 'candidate': ref.model_dump(), 'reservation': digest(reservation),
            'completion': store.checkpoint_get_db(db, ref.run, key + '/completion'),
            'operation': operation, 'before': before, 'after': after}
        kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (pointer['hash'],))}
        owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (pointer['hash'],))}
        if (pointer != candidates.artifacts.reference(expected, 'candidate_preparation_task_handoff')
                or pointer['kind'] not in kinds or ref.run not in owners
                or candidates.artifacts.json(pointer) != expected
                or before['candidate'] != ref.model_dump()
                or operation != 'develop/task/' + failure['input']['candidate_record']['spec']['task']
                or completed_environment(candidates, db, ref, failure)
                    != store.checkpoint_get_db(db, ref.run, 'candidate-environment/' + ref.id)):
            raise StateConflict('Preparation task handover lost its exact normal consumer proof')
        tested = store.checkpoint_get_db(db, ref.run, key + '/task-tested')
        if tested is not None:
            proof = candidates.artifacts.json(tested)
            after = validate_tested(candidates, db, ref, failure, pointer, after, proof)
            _require_artifact(candidates, db, ref.run, tested, proof, 'candidate_preparation_task_tested')
        reviewed = store.checkpoint_get_db(db, ref.run, key + '/task-reviewed')
        if reviewed is not None:
            if tested is None:
                raise StateConflict('Reviewed preparation lost its original tested producer')
            proof = candidates.artifacts.json(reviewed)
            after = validate_reviewed(candidates, db, ref, tested, after, proof)
            _require_artifact(candidates, db, ref.run, reviewed, proof, 'candidate_preparation_task_reviewed')
        return {operation: after}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Preparation task handover evidence is missing or corrupt') from exc


def publish_ready(engine, rid, task, saved, environment, receipt):
    """Publish only the exact normal execution_ready image, with no new writer."""
    if not saved.get('candidate'):
        return False
    ref = CandidateRef.model_validate(saved['candidate'])
    key = PREFIX + ref.id
    if engine.store.get(rid, key + '/completion') is None:
        return False
    frame = MetadataFrame(engine, ref)
    frame.value = engine.store.get(rid, key + '/metadata-input')
    frame.published = True
    operation = 'develop/task/' + task.id
    with frame.active():
        with engine.store.connect() as db:
            db.execute('BEGIN')
            frame.guard(db)
            completion = completion_value(frame, db)
            before = frame.input['controls'][operation]
            after = {**before, 'candidate': ref.model_dump(), 'phase': 'execution_ready'}
            tasks = [t.model_dump() for t in parse_plan(frame.input['controls']['plan']).tasks if t.id == task.id]
            if (saved != after or tasks != [task.model_dump()]
                    or receipt != completion['after']
                    or {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                        'resolution': environment.resolution, 'candidate_source': environment.candidate_source} != receipt['environment']):
                raise StateConflict('Preparation cannot replace its original task, checks or environment')
            value = {'version': 1, 'candidate': ref.model_dump(), 'reservation': digest(frame.input),
                'completion': engine.store.checkpoint_get_db(db, rid, key + '/completion'),
                'operation': operation, 'before': before, 'after': after}
            pointer = engine.artifacts.reference(value, 'candidate_preparation_task_handoff')
            existing = engine.store.checkpoint_get_db(db, rid, key + '/task-handoff')
            if existing is not None:
                if (existing != pointer or task_projection(engine.authoring.candidates, db, ref,
                        engine.store.checkpoint_get_db(db, rid, key + '/input')) != {operation: after}):
                    raise StateConflict('Completed task handover changed its original producer')
                return True
            registered = _registered(engine, db, rid, pointer, value)
        if not registered and engine.artifacts.put(value, 'candidate_preparation_task_handoff') != pointer:
            raise StateConflict('Task handover changed its fixed output bytes')
        def publish(db, actual):
            frame.guard(db)
            if (actual != {operation: after} or completion_value(frame, db) != completion
                    or engine.store.checkpoint_get_db(db, rid, operation) != before
                    or engine.store.checkpoint_get_db(db, rid, key + '/task-handoff') is not None
                    or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                    or not _registered(engine, db, rid, pointer, value)):
                raise StateConflict('Task handover changed before its exact consumer transaction')
            return {key + '/task-handoff': pointer}
        engine.store.checkpoints(rid, {operation: after}, publication=publish)
    return True


def _require_artifact(candidates, db, rid, pointer, value, kind):
    kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (pointer['hash'],))}
    owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (pointer['hash'],))}
    if (pointer != candidates.artifacts.reference(value, kind) or kind not in kinds or rid not in owners
            or candidates.artifacts.json(pointer) != value):
        raise StateConflict('Tested task consumer lost its exact immutable artifact')


def validate_tested(candidates, db, ref, failure, handoff, before, value):
    """Read the actual original checks and evidence; no command or producer write."""
    from .check_production import observe
    from .environment import Environment
    from .evidence import reusable
    from .workspace import tree_hash
    store, key = candidates.store, PREFIX + ref.id
    try:
        inputs, observed = value['checks_input'], value['observation']
        data = failure['input']['candidate_record']
        plan = parse_plan(failure['input']['controls']['plan'])
        tasks = [task for task in plan.tasks if task.id == data['spec']['task']]
        if len(tasks) != 1:
            raise StateConflict('Tested preparation lost its original task')
        task = tasks[0]
        commands = verification_commands(task.checks, Path(ref.source), plan.runtime_prepare)
        completion = completed_environment(candidates, db, ref, failure)
        raw = completion['environment']
        environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
        expected_binding = ExecutionBinding.model_validate(failure['input']['execution']).model_copy(update={
            'commands': [c.model_dump() for c in commands], 'environment': environment.execution_binding()})
        after = {**before, 'phase': 'tested', 'checks': observed['checks'], 'source_hash': inputs['source_hash']}
        if (value != {'version': 1, 'candidate': ref.model_dump(), 'handoff': handoff,
                    'checks_input': inputs, 'observation': observed, 'before': before, 'after': after}
                or inputs['candidate'] != ref.model_dump() or inputs['task'] != task.model_dump()
                or inputs['plan'] != plan.model_dump() or inputs['handoff'] != handoff
                or inputs['environment'] != completion or inputs['execution'] != expected_binding.model_dump()
                or store.checkpoint_get_db(db, ref.run, key + '/task-checks-input') != inputs
                or store.checkpoint_get_db(db, ref.run, key + '/task-checks') != observed
                or store.checkpoint_get_db(db, ref.run, inputs['producer']) != observed['producer']
                or store.checkpoint_get_db(db, ref.run, inputs['batch']) != observed['batch']
                or observed['input'] != digest(inputs) or observed['problem'] is not None
                or observed['producer'] != {'version': 1, 'status': 'completed',
                    'binding': inputs['execution'], 'checks': observed['checks']}
                or observed['batch'] != {'phase': 'completed', 'source_hash': inputs['source_hash'],
                    'environment_hash': environment.fingerprint, 'commands': [c.model_dump() for c in commands],
                    'checks': observed['checks']}):
            raise StateConflict('Tested task differs from its original verifier/command/environment chain')
        checks = [CheckResult.model_validate(row) for row in observed['checks']]
        candidates.verify_seal(ref, ref.seal)
        with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
            if tree_hash(Path(ref.source)) != inputs['source_hash'] or not reusable(
                    commands, checks, Path(ref.source), environment, candidates.artifacts).allowed:
                raise StateConflict('Tested task source or actual execution evidence changed')
            production = observe(lambda name: store.checkpoint_get_db(db, ref.run, name), commands, checks,
                Path(ref.source), environment, candidates.artifacts, task=task, phase='task')
            if observed['production'] != ({'check_production': production} if production is not None else {}):
                raise StateConflict('Tested task production evidence changed')
        return after
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Tested preparation evidence is missing, changed or incomplete') from exc


def retained_tested(engine, rid, ref):
    key = PREFIX + ref.id
    if engine.store.get(rid, key + '/task-tested') is None:
        return None
    frame = MetadataFrame(engine, ref)
    with frame.active(), engine.store.connect() as db:
        db.execute('BEGIN')
        frame.guard(db)
        projection = task_projection(engine.authoring.candidates, db, ref,
            engine.store.checkpoint_get_db(db, rid, key + '/input'))
        if len(projection) != 1:
            raise StateConflict('Tested preparation lost its unique original task consumer')
        return next(iter(projection.values()))


def publish_tested(engine, rid, task, plan, saved, environment, observed):
    from .candidate_preparation_checks import ChecksFrame, evidence
    if observed is None:
        return saved
    ref = CandidateRef.model_validate(saved['candidate'])
    frame = ChecksFrame(engine, ref, task, plan, environment)
    key, store, candidates = frame.key, engine.store, engine.authoring.candidates
    frame.check_input = store.get(rid, key + '/task-checks-input')
    with frame.active(), execution_scope(frame.binding, candidates):
        with store.connect() as db:
            db.execute('BEGIN')
            frame.guard(db)
            if evidence(frame, db, observed['checks']) != observed or observed['problem'] is not None:
                raise StateConflict('Task checks cannot advance without their complete successful observation')
            handoff = store.checkpoint_get_db(db, rid, key + '/task-handoff')
            before = candidates.artifacts.json(handoff)['after']
            after = {**before, 'phase': 'tested', 'checks': observed['checks'], 'source_hash': frame.check_input['source_hash']}
            value = {'version': 1, 'candidate': ref.model_dump(), 'handoff': handoff,
                'checks_input': frame.check_input, 'observation': observed, 'before': before, 'after': after}
            failure = store.checkpoint_get_db(db, rid, key + '/input')
            validate_tested(candidates, db, ref, failure, handoff, before, value)
            pointer = engine.artifacts.reference(value, 'candidate_preparation_task_tested')
            existing = store.checkpoint_get_db(db, rid, key + '/task-tested')
            if existing is not None:
                projection = task_projection(candidates, db, ref, failure)
                if existing != pointer or projection != {'develop/task/' + task.id: saved}:
                    raise StateConflict('Completed tested consumer changed its exact proof')
                return saved
            if saved != before:
                raise StateConflict('Tested consumer differs from its original preimage')
            registered = _registered(engine, db, rid, pointer, value)
        if not registered and engine.artifacts.put(value, 'candidate_preparation_task_tested') != pointer:
            raise StateConflict('Tested consumer changed its fixed publication artifact')
        operation = 'develop/task/' + task.id
        def publish(db, actual):
            frame.guard(db)
            if (actual != {operation: after} or evidence(frame, db, observed['checks']) != observed
                    or validate_tested(candidates, db, ref, failure, handoff, before, value) != after
                    or store.checkpoint_get_db(db, rid, operation) != before
                    or store.checkpoint_get_db(db, rid, key + '/task-tested') is not None
                    or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                    or not _registered(engine, db, rid, pointer, value)):
                raise StateConflict('Tested task consumer changed before its exact final transaction')
            return {key + '/task-tested': pointer}
        store.checkpoints(rid, {operation: after}, publication=publish)
        return after


def validate_reviewed(candidates, db, ref, tested, before, value):
    from .models import ReviewResult
    from .review_authority import validate_review
    store, key = candidates.store, PREFIX + ref.id
    try:
        review_input = store.checkpoint_get_db(db, ref.run, key + '/task-review-input')
        review = store.checkpoint_get_db(db, ref.run, key + '/task-review')
        raw = ReviewResult.model_validate(review['review']).model_dump(mode='json')
        operation = review_input['operation']
        after = {**before, 'review': raw}
        if (value != {'version': 1, 'candidate': ref.model_dump(), 'tested': tested,
                    'review': review, 'before': before, 'after': after}
                or review['candidate'] != ref.model_dump() or review['input'] != digest(review_input)
                or review_input['consumer'] != before or review['invocation']['result'] != raw
                or store.checkpoint_get_db(db, ref.run, 'invocation/' + operation) != review['invocation']
                or store.checkpoint_get_db(db, ref.run, 'authority/reviews/' + digest(raw)) != review['authority']
                or store.checkpoint_get_db(db, ref.run, 'provider-result/' + operation) != review['provider_result']
                or review['authority']['operation'] != operation
                or review['authority']['basis'] != review_input['normalized']['controller_review_basis']
                or candidates.artifacts.json(review['invocation']['artifact']) != raw):
            raise StateConflict('Reviewed task differs from its actual same-source independent verdict')
        validate_review(raw, review_input['normalized']['controller_review_basis'])
        return after
    except (AA2Error, KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Reviewed task evidence is missing, changed or incomplete') from exc


def publish_reviewed(engine, rid, task, plan, saved, environment, reviewed, context):
    from .candidate_preparation_review import ReviewCall, controlled_updates
    ref = CandidateRef.model_validate(saved['candidate'])
    store, candidates, key = engine.store, engine.authoring.candidates, PREFIX + ref.id
    review_input = store.get(rid, key + '/task-review-input')
    call = ReviewCall(engine, rid, task, plan, saved, environment, context, review_input)
    operation = 'develop/task/' + task.id
    with store.connect() as db:
        db.execute('BEGIN')
        call.guard(db)
        if (store.checkpoint_get_db(db, rid, key + '/task-review') != reviewed
                or not controlled_updates(engine, db, ref, store.checkpoint_get_db(db, rid, key + '/input'))):
            raise StateConflict('Reviewed task has no exact independent review producer')
        tested = store.checkpoint_get_db(db, rid, key + '/task-tested')
        before = candidates.artifacts.json(tested)['after']
        after = {**before, 'review': reviewed['review']}
        value = {'version': 1, 'candidate': ref.model_dump(), 'tested': tested,
                 'review': reviewed, 'before': before, 'after': after}
        validate_reviewed(candidates, db, ref, tested, before, value)
        pointer = engine.artifacts.reference(value, 'candidate_preparation_task_reviewed')
        current = store.checkpoint_get_db(db, rid, key + '/task-reviewed')
        if current is not None:
            if (current != pointer or saved != after
                    or task_projection(candidates, db, ref, store.checkpoint_get_db(db, rid, key + '/input')) != {operation: after}):
                raise StateConflict('Completed reviewed consumer lost its exact postimage')
            return after
        if saved != before:
            raise StateConflict('Reviewed task consumer changed before publication')
        registered = _registered(engine, db, rid, pointer, value)
    if not registered and engine.artifacts.put(value, 'candidate_preparation_task_reviewed') != pointer:
        raise StateConflict('Reviewed task artifact changed its exact bytes')
    def publish(db, actual):
        call.guard(db)
        if (actual != {operation: after} or validate_reviewed(candidates, db, ref, tested, before, value) != after
                or store.checkpoint_get_db(db, rid, operation) != before
                or store.checkpoint_get_db(db, rid, key + '/task-reviewed') is not None
                or db.execute('SELECT status FROM runs WHERE id=?', (rid,)).fetchone()[0] != 'RUNNING'
                or not _registered(engine, db, rid, pointer, value)):
            raise StateConflict('Reviewed task changed before its exact consumer transaction')
        return {key + '/task-reviewed': pointer}
    store.checkpoints(rid, {operation: after}, publication=publish)
    return after
