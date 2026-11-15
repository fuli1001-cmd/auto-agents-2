"""Continue a cleaned, unfinished author operation after accepted dependencies move.

This owner carries no repair permission. Its original input is immutable; unknown
merge/materialization outcomes remain retained rather than being retried.
"""
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_task_handoff import snapshot
from .candidate_workspace import CandidateRef, WorkspaceAccess, source_identity_scope
from .faults import StateConflict
from .review_authority import source_identity
from .util import digest
from .workspace import tree_hash

_failure_publication = ContextVar("pending_baseline_failure", default=None)


def require_inputs(engine, rid, key, record, db, *, consumer=None, terminal=None):
    store, candidates = engine.store, engine.authoring.candidates
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    frozen = engine.artifacts.json(record['intent'])
    guards, origins = deepcopy(frozen['guards']), deepcopy(frozen['origins'])
    if terminal is not None:
        task_id = frozen['task']['id']
        guards['task_state/' + task_id] = terminal['state']
        origin = frozen['task'].get('origin_id') or task_id
        token = ['pending-baseline', key]
        observed = get('automation/observations/' + origin + '/' + digest(token))
        failed = terminal.get('status') == 'failed'
        if failed and (observed is None or observed != terminal.get('progress')):
            raise StateConflict('Pending baseline refusal lost its atomic progress receipt')
        if observed is not None:
            before = origins['budgets'][origin]
            after = {**before, 'stalled': observed.get('state', {}).get('stalled', 0)}
            expected_context = ({'pending_baseline_failure': key, 'failure': digest(terminal['input'])} if failed
                                else {'consumer': terminal['consumer'], 'pending_baseline': key})
            if (observed.get('token') != token or observed.get('budget_before') != before
                    or observed.get('budget_after') != after or observed.get('approved') is not (not failed)
                    or observed.get('context') != expected_context
                    or get('automation/progress/' + origin) != observed.get('state')):
                raise StateConflict('Pending baseline completion lost its exact progress/budget receipt')
            origins['budgets'][origin] = after
    if (record.get('inputs') != frozen or get(key + '/intent') != record['intent']
            or get(key) != record or source_identity(get) != frozen['authority']
            or store.task_origin_state(rid) != origins
            or any(get(name) != value for name, value in guards.items())
            or get('develop/task/' + frozen['task']['id']) != (frozen['previous'] if consumer is None else consumer)):
        raise StateConflict('Pending task baseline inputs, consumer or cumulative budgets changed')
    parent = CandidateRef.model_validate(frozen['previous']['candidate'])
    if candidates.record(parent) != frozen['parent_record']:
        raise StateConflict('Pending task baseline original candidate lifecycle changed')
    candidates.verify_seal(parent, parent.seal)
    with source_identity_scope(parent, frozen['parent_record']['spec']['sensitive_paths'], frozen['parent_record']['placeholders']):
        if tree_hash(Path(parent.source)) != frozen['previous']['source_hash']:
            raise StateConflict('Pending task baseline original source changed')
    current = snapshot(engine, Path(frozen['integration']['path']), frozen['base'])
    if current != frozen['integration']:
        raise StateConflict('Pending task baseline integration changed')
    return frozen


def reserve(engine, rid, task, base, plan, saved, contracts):
    from .authoring import author_context
    from .candidate_workspace import CandidateSpec
    store, candidates = engine.store, engine.authoring.candidates
    parent = CandidateRef.model_validate(saved['candidate'])
    key = 'candidate-pending-baseline/' + digest([parent.model_dump(), base])
    with store.connect() as db:
        record = store.checkpoint_get_db(db, rid, key)
        if record is not None:
            frozen = require_inputs(engine, rid, key, record, db)
            if (frozen['previous'] != saved or frozen['task'] != task.model_dump()
                    or frozen['plan'] != plan.model_dump() or frozen['contracts'] != contracts or frozen['base'] != base):
                raise StateConflict('Pending task baseline reservation belongs to different inputs')
            return key, record
        data = candidates.record(parent)
        spec = data['spec']
        state = store.checkpoint_get_db(db, rid, 'task_state/' + task.id)
        author_key = 'authoring/' + digest([spec['operation'], spec['generation']])
        author = store.checkpoint_get_db(db, rid, author_key)
        env_key = 'candidate-environment/' + parent.id
        if (saved.get('output_protocol') != 'workspace-files-v1' or saved.get('phase') != 'sealed'
                or any(saved.get(name) for name in ('commit', 'recovery_permit', 'checks', 'review', 'previous_evidence',
                    'candidate_recheck', 'plan_recheck', 'failed_generator_repair', 'baseline_recheck'))
                or data.get('status') != 'EXECUTION_AUTHORIZED'
                or data.get('acceptance') or data.get('pending_derivation') or data.get('pending_runtime')
                or data.get('failed_installation') or data.get('failed_generator') or data.get('derivations')
                or data.get('writer', {}).get('status') != 'cleaned' or data.get('cleanup', {}).get('status') != 'cleaned'
                or data.get('author_seal') != parent.seal or parent.run != rid or saved.get('workspace') != parent.source
                or data['baseline']['commit'] != saved.get('base') or base == saved.get('base')
                or spec['purpose'] != 'implementation' or spec['stage'] != 'implement' or spec['permits']
                or spec['task'] != task.id or spec['origin'] != (task.origin_id or task.id)
                or spec['allowed_paths'] != task.allowed_paths or spec['contracts'] != contracts
                or saved.get('contracts') != contracts or spec['generation'] != saved.get('generation')
                or not state or spec['revision'] != str(state['revision'])
                or spec['sensitive_paths'] != engine.config.load().sensitive_paths
                or not author or author.get('status') != 'sealed' or author.get('candidate') != parent.model_dump()
                or author.get('metadata') != saved.get('implementation')
                or author.get('context') != author_context(CandidateSpec.model_validate(spec), saved['request'])
                or store.checkpoint_get_db(db, rid, env_key) is not None
                or not engine.workspaces.is_ancestor(saved['base'], base)):
            raise StateConflict('Pending baseline continuation needs the exact cleaned unfinished original operation')
        candidates.execution_binding(parent, [])
        integration = store.root / 'worktrees' / rid / 'integration'
        frozen = {'version': 1, 'previous': deepcopy(saved), 'parent_record': data, 'task': task.model_dump(),
            'plan': plan.model_dump(), 'contracts': contracts, 'base': base,
            'integration': snapshot(engine, integration, base), 'authority': engine.authority.identity(rid),
            'origins': store.task_origin_state(rid), 'guards': {
                'plan': plan.model_dump(), 'task_state/' + task.id: state, author_key: author, env_key: None,
                'skills/policy': store.checkpoint_get_db(db, rid, 'skills/policy'),
                'provider_research': store.checkpoint_get_db(db, rid, 'provider_research'),
                'recovery/active': store.checkpoint_get_db(db, rid, 'recovery/active')}}
    ref = engine.artifacts.put(frozen, 'pending_task_baseline_input')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if store.checkpoint_get_db(db, rid, key) is not None or store.checkpoint_get_db(db, rid, key + '/intent') is not None:
            raise StateConflict('Pending task baseline was concurrently reserved; preserve both inputs')
        record = {'version': 1, 'phase': 'reserved', 'inputs': frozen, 'intent': ref}
        store._put(db, rid, key + '/intent', ref)
        store._put(db, rid, key, record)
        require_inputs(engine, rid, key, record, db)
    return key, record


def advance(engine, rid, key, record, **changes):
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_inputs(engine, rid, key, record, db)
        updated = {**record, **changes}
        engine.store._put(db, rid, key, updated)
    return updated


def prepare(engine, rid, task, base, plan, saved, contracts, context):
    from .candidate_workspace import CandidateSpec
    from .models import ImplementationMetadata
    key, record = reserve(engine, rid, task, base, plan, saved, contracts)
    candidates, store = engine.authoring.candidates, engine.store
    parent = CandidateRef.model_validate(saved['candidate'])
    if 'snapshot' not in record:
        starting = record['phase'] == 'reserved'
        if starting:
            record = advance(engine, rid, key, record, phase='snapshotting')
            retained = engine.workspaces.snapshot_candidate(candidates, parent)
        else:
            retained = store.get(rid, 'candidate-recovery-snapshot/' + parent.id + '/' + parent.seal['hash'], {})
            if retained.get('phase') != 'completed' or retained.get('candidate') != parent.model_dump():
                raise StateConflict('Pending baseline snapshot outcome unknown; do not repeat it')
        record = advance(engine, rid, key, record, snapshot=retained, phase='snapshotted')
    if 'merge' not in record:
        starting = record['phase'] == 'snapshotted'
        if starting:
            record = advance(engine, rid, key, record, phase='merging')
            merged = engine.workspaces.merge_candidate_trees(candidates, parent, record['snapshot'], base)
        else:
            with store.connect() as db:
                rows = store.checkpoint_rows_db(db, rid, prefix='candidate-baseline-merge/')
            matches = [row for _, row in rows if row.get('candidate') == parent.model_dump()
                       and row.get('incoming') == base and row.get('snapshot') == record['snapshot']['commit']]
            if len(matches) != 1:
                raise StateConflict('Pending baseline merge outcome unknown; do not repeat it')
            merged = {**engine.artifacts.json(matches[0]['receipt']), 'receipt': matches[0]['receipt']}
        record = advance(engine, rid, key, record, merge=merged, phase='merged')
    if record['merge']['conflicts']:
        raise StateConflict('Pending baseline merge conflict requires separately scoped repair; no author granted')
    expected_spec = {**record['inputs']['parent_record']['spec'],
        'operation': key, 'purpose': 'task_pending_baseline', 'permits': []}
    if 'spec' in record and record['spec'] != expected_spec:
        raise StateConflict('Pending baseline initialization specification changed')
    starting = 'spec' not in record
    if starting:
        spec = CandidateSpec.model_validate({**record['inputs']['parent_record']['spec'],
            'operation': key, 'purpose': 'task_pending_baseline', 'permits': []})
        record = advance(engine, rid, key, record, spec=spec.model_dump(), parent=parent.model_dump(), phase='creating')
    if 'candidate' not in record:
        if starting:
            ref = candidates.create(CandidateSpec.model_validate(record['spec']), base, parent=parent, initialization=record['merge'])
        else:
            with store.connect() as db:
                rows = store.checkpoint_rows_db(db, rid, prefix='workspace-candidate/')
            matches = [row for _, row in rows if row.get('spec') == record['spec'] and row.get('parent') == parent.model_dump()
                       and row.get('initialization') == record['merge']['receipt']]
            if (len(matches) != 1 or matches[0].get('status') not in {'PREPARED', 'INITIALIZED'}
                    or not matches[0].get('ref')):
                raise StateConflict('Pending baseline creation outcome unknown; no replacement candidate')
            ref = CandidateRef.model_validate(matches[0]['ref'])
        if candidates.record(ref)['status'] == 'PREPARED':
            candidates.initialize_recheck(ref)
        candidates.require_initialization_observation(ref, candidates.record(ref))
        record = advance(engine, rid, key, record, candidate=ref.model_dump(), phase='initialized')
    ref = CandidateRef.model_validate(record['candidate'])
    data = candidates.record(ref)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        request = engine._candidate_task_request(rid, task, Path(ref.source), plan, context,
            record['inputs']['guards']['task_state/' + task.id], saved.get('feedback', {}), saved)
        source = tree_hash(Path(ref.source))
    updated = {**saved, 'candidate': ref.model_dump(), 'workspace': ref.source, 'base': base, 'source_hash': source,
        'request': request, 'previous_evidence': saved, 'pending_baseline': key, 'observation_id': ['pending-baseline', key],
        'implementation': ImplementationMetadata(summary='Controller inspection after accepted dependency advance').model_dump()}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_inputs(engine, rid, key, record, db)
        store._put(db, rid, key, {**record, 'consumer': updated})
        store._put(db, rid, 'develop/task/' + task.id, updated)
    return updated


def require_current(engine, rid, saved, db=None):
    if db is None:
        with engine.store.connect() as connection:
            return require_current(engine, rid, saved, connection)
    key = saved['pending_baseline']
    record = engine.store.checkpoint_get_db(db, rid, key)
    if not record or not record.get('consumer'):
        raise StateConflict('Pending baseline continuation lost its consumer owner')
    frozen = require_inputs(engine, rid, key, record, db, consumer=saved)
    original = record['consumer']
    mutable = {'phase', 'candidate', 'source_hash', 'checks', 'review', 'commit', 'candidate_error'}
    if {k: v for k, v in saved.items() if k not in mutable} != {k: v for k, v in original.items() if k not in mutable}:
        raise StateConflict('Pending baseline continuation changed its original operation contract')
    ref = engine.authoring.candidates.derived_ref(CandidateRef.model_validate(record['candidate']))
    data = engine.authoring.candidates.record(ref)
    if (record['spec'] != {**frozen['parent_record']['spec'], 'operation': key, 'purpose': 'task_pending_baseline', 'permits': []}
            or saved['candidate'] != ref.model_dump() or data['spec'] != record['spec'] or data.get('writer')
            or data.get('parent') != record['parent'] or data.get('initialization') != record['merge']['receipt']):
        raise StateConflict('Pending baseline continuation changed its initialized source')
    engine.authoring.candidates.require_initialization_observation(ref, data)
    engine.authoring.candidates.verify_seal(ref, ref.seal)
    with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
        if saved.get('source_hash') != tree_hash(Path(ref.source)):
            raise StateConflict('Pending baseline consumer source hash differs from its complete seal')
    if ref.model_dump() != record['candidate']:
        env = engine.store.checkpoint_get_db(db, rid, 'candidate-environment/' + ref.id) or {}
        if data.get('pending_derivation') or env.get('status') != 'completed' or env.get('final_seal') != ref.seal:
            raise StateConflict('Pending baseline derivation requires its completed same-source environment')
    return record, frozen


def validate_publication(store, db, rid, updates):
    """Run inside the actual evidence/consumer publication transaction."""
    from types import SimpleNamespace

    from .artifacts import ArtifactStore
    from .candidate_workspace import CandidateWorkspace
    for name, updated in updates.items():
        if not name.startswith('develop/task/') or not isinstance(updated, dict) or not updated.get('pending_baseline'):
            continue
        current = store.checkpoint_get_db(db, rid, name)
        engine = SimpleNamespace(store=store, project=store.root.parent, artifacts=ArtifactStore(store.root),
                                 authoring=SimpleNamespace(candidates=CandidateWorkspace(store, None)))
        record, _ = require_current(engine, rid, current, db)
        allowed = {**current, 'phase': 'accepted', 'commit': updated.get('commit')}
        if updated != allowed:
            raise StateConflict('Pending baseline publication is not the exact accepted consumer')
        ref = CandidateRef.model_validate(current['candidate'])
        data = engine.authoring.candidates.execution_state(ref)
        if not data.get('acceptance') or data.get('commit') != updated.get('commit'):
            raise StateConflict('Pending baseline publication lacks its own accepted commit')
        state_key = 'task_state/' + record['inputs']['task']['id']
        if updates.get(state_key) != {**record['inputs']['guards'][state_key], 'implementation': 'accepted', 'evidence': 'valid'}:
            raise StateConflict('Pending baseline publication changed task state outside acceptance')
        check_gate = engine.artifacts.json(data['gates']['formal_checks'])
        review_gate = engine.artifacts.json(data['gates']['implementation_review'])
        checked = engine.artifacts.json(check_gate['evidence'][0])
        reviewed = engine.artifacts.json(review_gate['evidence'][0])
        review_key = name + '/candidate-review/' + digest([ref.seal, current.get('observation_id'), current.get('recovery_permit')])
        invocation = store.checkpoint_get_db(db, rid, 'invocation/' + review_key)
        authority_key = 'authority/reviews/' + digest(current.get('review'))
        authority = store.checkpoint_get_db(db, rid, authority_key) or {}
        if (checked.get('checks') != current.get('checks') or checked.get('binding', {}).get('candidate') != ref.model_dump()
                or reviewed != invocation or reviewed.get('result') != current.get('review')
                or current.get('review', {}).get('approved') is not True
                or authority.get('review') != current['review'] or authority.get('basis', {}).get('source_identity') != record['inputs']['authority']):
            raise StateConflict('Pending baseline publication lost its exact checks and independent review')
        producers = {'invocation/' + review_key: invocation, authority_key: authority,
            'candidate-environment/' + ref.id: store.checkpoint_get_db(db, rid, 'candidate-environment/' + ref.id)}
        result = {'consumer': updated, 'state': updates[state_key], 'candidate': data, 'producers': producers}
        previous = store.checkpoint_get_db(db, rid, current['pending_baseline'] + '/result')
        if previous is not None and previous != result:
            raise StateConflict('Pending baseline terminal result cannot be replaced')
        store._put(db, rid, current['pending_baseline'] + '/result', result)


def require_completed(engine, rid, task, saved):
    key = saved['pending_baseline']
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        record = engine.store.checkpoint_get_db(db, rid, key)
        result = engine.store.checkpoint_get_db(db, rid, key + '/result')
        if (not result or result.get('consumer') != saved or saved.get('phase') != 'accepted'
                or record['inputs']['task'] != task.model_dump()):
            raise StateConflict('Pending baseline completed consumer changed')
        require_inputs(engine, rid, key, record, db, consumer=saved, terminal=result)
        ref = CandidateRef.model_validate(saved['candidate'])
        data = engine.authoring.candidates.execution_state(ref)
        engine.authoring.candidates.verify_seal(ref, ref.seal)
        if data != result['candidate'] or data.get('commit') != saved.get('commit'):
            raise StateConflict('Pending baseline completed acceptance changed')
        for name, expected in result['producers'].items():
            if engine.store.checkpoint_get_db(db, rid, name) != expected:
                raise StateConflict('Pending baseline completed evidence producer changed')
        return saved['commit']


def failure_producers(engine, rid, saved, failure):
    from .models import CheckResult
    from .verification import passed
    key = saved['pending_baseline']
    record = engine.store.get(rid, key)
    task = record['inputs']['task']
    origin = task.get('origin_id') or task['id']
    if (failure.task_id != task['id'] or failure.origin_id != origin or failure.evidence.get('task') != task
            or failure.evidence.get('checks') != saved.get('checks') or saved.get('commit')):
        raise StateConflict('Pending baseline failure lost its exact task and check observations')
    consumer_key = 'develop/review-evidence/' + task['id']
    evidence = engine.store.get(rid, consumer_key, {})
    if evidence.get('observation') != digest(saved['checks']) or evidence.get('checks') != saved['checks']:
        raise StateConflict('Pending baseline failure differs from the verifier consumer')
    producers = {consumer_key: evidence,
        'replanning/evidence/task/' + origin: engine.store.get(rid, 'replanning/evidence/task/' + origin),
        'recovery/observations/' + origin: engine.store.get(rid, 'recovery/observations/' + origin)}
    if failure.kind == 'review':
        if saved.get('review', {}).get('approved') is not False or not passed([CheckResult.model_validate(c) for c in saved['checks']]):
            raise StateConflict('Pending baseline review failure has no actual independent refusal')
        ref = CandidateRef.model_validate(saved['candidate'])
        operation = 'develop/task/' + task['id'] + '/candidate-review/' + digest([ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
        invocation = engine.store.get(rid, 'invocation/' + operation)
        authority = engine.authority.receipt(rid, saved['review'])
        if (not invocation or invocation.get('result') != saved['review']
                or invocation.get('workspace_access') != digest(WorkspaceAccess(mode='read_only',
                    purpose='implementation_review', candidate=ref, input_seal=ref.seal).model_dump())
                or invocation.get('candidate_seal') != ref.seal or authority.get('operation') != operation
                or authority['basis']['source_identity'] != record['inputs']['authority']):
            raise StateConflict('Pending baseline rejected review belongs to different source or authority')
        producers.update({'invocation/' + operation: invocation, 'authority/reviews/' + digest(saved['review']): authority})
    elif passed([CheckResult.model_validate(c) for c in saved['checks']]):
        raise StateConflict('Pending baseline check failure has no failed formal result')
    return producers


def failure_updates(store, db, rid, context, progress):
    active = _failure_publication.get()
    if active is None or active[0].store.root != store.root or active[1] != rid:
        raise StateConflict('Pending baseline failure has no owned publication')
    engine, _, key, value = active
    if (context != {'pending_baseline_failure': key, 'failure': digest(value)}
            or store.checkpoint_get_db(db, rid, key + '/failure-input') != value):
        raise StateConflict('Pending baseline failure input changed')
    from .recovery import FailureRecord
    record, frozen = require_current(engine, rid, value['previous'], db)
    failure = FailureRecord.model_validate(value['failure'])
    if failure_producers(engine, rid, value['previous'], failure) != value['producers']:
        raise StateConflict('Pending baseline failure producer changed before publication')
    task = frozen['task']['id']
    origin = frozen['task'].get('origin_id') or task
    before = frozen['origins']['budgets'][origin]
    if (progress['token'] != ['pending-baseline', key] or progress['approved'] is not False
            or progress['budget_before'] != before
            or progress['budget_after'] != {**before, 'stalled': progress['state'].get('stalled', 0)}):
        raise StateConflict('Pending baseline refusal changed its cumulative budget')
    consumer = {**value['previous'], 'phase': 'rejected', 'pending_baseline_failure': value['failure']}
    state = {**frozen['guards']['task_state/' + task], 'evidence': 'failed'}
    result = {'status': 'failed', 'consumer': consumer, 'state': state, 'input': value, 'progress': progress}
    return {'develop/task/' + task: consumer, 'task_state/' + task: state, key + '/failure-result': result}


def finish_failure(engine, rid, saved, failure=None):
    from .recovery import FailureRecord
    key = saved['pending_baseline']
    value = engine.store.get(rid, key + '/failure-input')
    terminal = engine.store.get(rid, key + '/failure-result')
    if terminal is not None:
        with engine.store.connect() as db:
            record = engine.store.checkpoint_get_db(db, rid, key)
            if terminal['consumer'] != saved or terminal.get('input') != value:
                raise StateConflict('Pending baseline completed refusal changed')
            require_inputs(engine, rid, key, record, db, consumer=saved, terminal=terminal)
            ref = CandidateRef.model_validate(saved['candidate'])
            engine.authoring.candidates.verify_seal(ref, ref.seal)
            if engine.authoring.candidates.record(ref) != value['candidate']:
                raise StateConflict('Pending baseline failed source lifecycle changed')
            if failure_producers(engine, rid, value['previous'], FailureRecord.model_validate(value['failure'])) != value['producers']:
                raise StateConflict('Pending baseline completed refusal evidence changed')
        return FailureRecord.model_validate(value['failure'])
    if value is None and failure is None:
        return None
    if value is None:
        record, frozen = require_current(engine, rid, saved)
        ref = CandidateRef.model_validate(saved['candidate'])
        value = {'previous': saved, 'failure': failure.model_dump(), 'producers': failure_producers(engine, rid, saved, failure),
                 'candidate': engine.authoring.candidates.record(ref)}
        with engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require_current(engine, rid, saved, db)
            if engine.store.checkpoint_get_db(db, rid, key + '/failure-input') is not None:
                raise StateConflict('Pending baseline failure was concurrently recorded')
            engine.store._put(db, rid, key + '/failure-input', value)
    else:
        record, frozen = require_current(engine, rid, value['previous'])
    task = frozen['task']['id']
    origin = frozen['task'].get('origin_id') or task
    token = _failure_publication.set((engine, rid, key, value))
    try:
        engine.convergence.observe(rid, origin, ['pending-baseline', key],
            value['producers']['replanning/evidence/task/' + origin], approved=False, phase='checks',
            budget=frozen['origins']['budgets'][origin],
            receipt_context={'pending_baseline_failure': key, 'failure': digest(value)})
    finally:
        _failure_publication.reset(token)
    return FailureRecord.model_validate(value['failure'])
