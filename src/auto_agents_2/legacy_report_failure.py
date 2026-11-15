"""Atomic refusal of a historical-round native author; no new permission."""
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, execution_scope
from .faults import StateConflict
from .models import CheckResult, TaskSpec, parse_plan
from .recovery import FailureRecord, check_kind
from .util import digest

_publication = ContextVar('legacy_report_refusal', default=None)


def evidence(engine, rid, record, saved, failure):
    from .environment import Environment
    from .evidence import assess_observation
    from .legacy_report_author import validate_consumer
    store, candidates = engine.store, engine.authoring.candidates
    task = TaskSpec.model_validate(record['input']['inputs']['task'])
    plan = parse_plan(record['input']['inputs']['plan'])
    ref = CandidateRef.model_validate(saved['candidate'])
    data = candidates.record(ref)
    if (failure.task_id != task.id or failure.origin_id != (task.origin_id or task.id)
            or failure.evidence.get('task') != task.model_dump() or failure.evidence.get('checks') != saved.get('checks')
            or data.get('acceptance') or saved.get('commit')):
        raise StateConflict('Historical report refusal lost its actual task/source/check observation')
    with store.connect() as db:
        validate_consumer(engine, rid, record, saved, db)
    env_key = 'candidate-environment/' + ref.id
    env = store.get(rid, env_key, {})
    if env.get('status') != 'completed' or env.get('final_seal') != ref.seal or env.get('plan_hash') != digest(plan.model_dump()):
        raise StateConflict('Historical report refusal has no completed environment')
    raw = env['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    commands = engine._task_commands(rid, task, Path(ref.source), plan)
    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
    checks = [CheckResult.model_validate(c) for c in saved['checks']]
    with execution_scope(binding, candidates):
        assessments = [assess_observation(command, check, Path(ref.source), environment, engine.artifacts)
                       for command, check in zip(commands, checks)]
        identity = engine._verification_operation(rid, commands, Path(ref.source), environment, task)
    if len(checks) != len(commands) or any(not row.valid for row in assessments):
        raise StateConflict('Historical report refusal observation is incomplete; do not repeat it')
    producer_key = 'candidate-verification/' + digest([binding.model_dump(), identity])
    producer = store.get(rid, producer_key)
    if producer != {'version': 1, 'status': 'completed', 'binding': binding.model_dump(), 'checks': saved['checks']}:
        raise StateConflict('Historical report refusal lost its exact formal producer key/envelope')
    producers = {env_key: env, producer_key: producer}
    if failure.kind == 'review':
        if not all(row.passed for row in assessments) or saved.get('review', {}).get('approved') is not False:
            raise StateConflict('Historical report refusal is not a real independent review rejection')
        proof_key = saved['legacy_report_author'] + '/review/' + ref.seal['hash']
        proof_ref = store.get(rid, proof_key)
        proof = engine.artifacts.json(proof_ref)
        invocation_key = 'invocation/' + proof['operation']
        authority_key = 'authority/reviews/' + digest(saved['review'])
        if (proof['candidate'] != ref.model_dump() or proof['invocation'].get('result') != saved['review']
                or store.get(rid, invocation_key) != proof['invocation'] or store.get(rid, authority_key) != proof['authority']):
            raise StateConflict('Historical report refusal review producer changed')
        producers.update({proof_key: proof_ref, invocation_key: proof['invocation'], authority_key: proof['authority']})
    elif failure.kind != check_kind(saved['checks']) or all(row.passed for row in assessments):
        raise StateConflict('Historical report refusal classification differs from its actual checks')
    return {'consumer': saved, 'failure': failure.model_dump(), 'candidate': data, 'producers': producers}


def publication_updates(store, db, rid, context, progress):
    active = _publication.get()
    if active is None or active[:2] != (str(store.root), rid):
        raise StateConflict('Historical report failure has no owned observation publication')
    _, _, engine, key, value, archive = active
    from .legacy_report_author import require_consumer
    if store.checkpoint_get_db(db, rid, key + '/failure-archive') != archive:
        raise StateConflict('Historical report failure archive reference changed before publication')
    try:
        archived = engine.artifacts.json(archive)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise StateConflict('Historical report failure archive unavailable before publication') from exc
    if archived != value:
        raise StateConflict('Historical report failure archive differs from the frozen observation')
    record = require_consumer(engine, rid, value['consumer'], db=db)
    if (context != {'legacy_report_failure': key, 'failure': digest(value)}
            or store.checkpoint_get_db(db, rid, key + '/failure-input') != value
            or progress.get('approved') is not False or progress.get('token') != record['consumer']['observation_id']):
        raise StateConflict('Historical report failure observation lost its exact input')
    if evidence(engine, rid, record, value['consumer'], FailureRecord.model_validate(value['failure'])) != value:
        raise StateConflict('Historical report failure evidence changed before publication')
    origin = record['spec']['origin']
    before = record['origin_state']['budgets'][origin]
    if progress['budget_before'] != before or progress['budget_after'] != {**before, 'stalled': progress['state'].get('stalled', 0)}:
        raise StateConflict('Historical report failure changed cumulative budget')
    task_key = record['spec']['operation']
    state_key = 'task_state/' + record['spec']['task']
    consumer = {**value['consumer'], 'phase': 'rejected', 'legacy_report_failure': value['failure']}
    state = {**record['state'], 'evidence': 'failed'}
    terminal = {'consumer': consumer, 'state': state, 'input': value, 'progress': progress}
    return {task_key: consumer, state_key: state, key + '/failure-result': terminal}


def finish(engine, rid, saved, failure=None):
    from .legacy_report_author import require_consumer
    store = engine.store
    key = saved['legacy_report_author']
    record = store.get(rid, key)
    terminal = store.get(rid, key + '/failure-result')
    value = store.get(rid, key + '/failure-input')
    if terminal is not None:
        require_consumer(engine, rid, saved)
        if (terminal.get('input') != value or terminal.get('consumer') != saved
                or engine.artifacts.json(store.get(rid, key + '/failure-archive')) != value):
            raise StateConflict('Historical report completed refusal changed')
        if evidence(engine, rid, record, value['consumer'], FailureRecord.model_validate(value['failure'])) != value:
            raise StateConflict('Historical report completed refusal evidence changed')
        return FailureRecord.model_validate(value['failure'])
    if value is None and failure is None:
        return None
    if value is None:
        require_consumer(engine, rid, saved)
        value = evidence(engine, rid, record, saved, failure)
        archive = engine.artifacts.put(value, 'legacy_report_failure_observation')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require_consumer(engine, rid, saved, db=db)
            if store.checkpoint_get_db(db, rid, key + '/failure-input') is not None:
                raise StateConflict('Historical report refusal already has an input')
            store._put(db, rid, key + '/failure-input', value)
            store._put(db, rid, key + '/failure-archive', archive)
    archive = store.get(rid, key + '/failure-archive')
    if engine.artifacts.json(archive) != value:
        raise StateConflict('Historical report refusal archive changed')
    token = _publication.set((str(store.root), rid, engine, key, value, archive))
    try:
        origin = record['spec']['origin']
        engine.convergence.observe(rid, origin, record['consumer']['observation_id'],
            store.get(rid, 'replanning/evidence/task/' + origin), approved=False, phase='checks',
            budget=record['origin_state']['budgets'][origin],
            receipt_context={'legacy_report_failure': key, 'failure': digest(value)})
    finally:
        _publication.reset(token)
    return FailureRecord.model_validate(value['failure'])
