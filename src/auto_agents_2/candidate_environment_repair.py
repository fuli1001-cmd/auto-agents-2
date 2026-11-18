"""Prepare a new repair input without accepting an unsuccessful generator output."""
from pathlib import Path

from .candidate_environment_failure import require_diagnosis_source, require_owner
from .candidate_workspace import SourceSeal
from .faults import StateConflict
from .models import parse_plan
from .private_merge import public_tree
from .util import digest
from .workspace import CandidateGit


def _inputs(engine, rid, task, base, plan, saved):
    store = engine.store
    binding = saved.get('candidate_environment_failure')
    if binding and binding.get('failure_kind') == 'initial_resolution':
        raise StateConflict('Initial resolver repair requires its own sealed-source initialization; no writer was reserved')
    if binding and binding.get('failure_kind') == 'npm_ci':
        raise StateConflict('Retained npm-ci failure needs its own repair input handoff; no writer or install retry was reserved')
    if (not binding or saved.get('phase') != 'rejected' or saved.get('output_protocol') != 'workspace-files-v1'
            or saved.get('commit') or saved.get('base') != base or store.get(rid, 'develop/task/' + task.id) != saved
            or parse_plan(store.get(rid, 'plan')) != plan or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict('Failed generator repair requires its exact current task and unchanged accepted baseline')
    permit = engine.recovery_policy.validate_consumption(rid, saved.get('recovery_permit'), expected={'repair'})
    if (not permit or permit.get('phase') != 'started' or permit.get('outcome') != {'expected_tasks': [task.id], 'tasks': {}}
            or permit.get('source_hash') != binding['source_hash'] or permit.get('plan_hash') != digest(plan.model_dump())
            or permit.get('task_scopes', {}).get(task.id) != task.allowed_paths
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding):
        raise StateConflict('Failed generator repair lost its unused scoped permission')
    ref = require_diagnosis_source(engine.authoring.candidates, binding)
    data = engine.authoring.candidates.record(ref)
    if saved.get('candidate') != ref.model_dump() or data['baseline']['commit'] != base:
        raise StateConflict('Failed generator repair needs separate reconciliation for another candidate or baseline')
    for path in engine.resources.process_paths():
        source = Path(ref.source)
        if path == source or path.is_relative_to(source) or source.is_relative_to(path):
            raise StateConflict('Failed source repair awaits explicit managed-process cleanup reconciliation')
    return {'version': 1, 'run': rid, 'task': task.model_dump(), 'base': base,
            'plan_hash': digest(plan.model_dump()), 'consumer': saved,
            'state': store.get(rid, 'task_state/' + task.id), 'origin_state': store.task_origin_state(rid),
            'permit_key': saved['recovery_permit'], 'permit': permit, 'source': binding}, ref, data


def prepare(engine, rid, task, base, plan, saved):
    inputs, ref, data = _inputs(engine, rid, task, base, plan, saved)
    candidates, store = engine.authoring.candidates, engine.store
    failure = candidates.artifacts.json(data['failed_derivation']['receipt'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    failed = SourceSeal.model_validate(candidates.artifacts.json(failure['source']))
    outputs = failure['input']['intent']['outputs']
    if (failure['unexpected_paths'] or failure['input']['intent']['generator'] != 'npm-package-lock-only'
            or any(path in before.entries for path in outputs)
            or any(row['path'] not in outputs or row['before'] is not None for row in failure['delta'])
            or any(failed.entries.get(path, {}).get('kind') != 'file' for path in outputs)):
        raise StateConflict('Failed output restoration needs exact absent preimages and only the reserved lock delta')
    key = 'candidate-failed-repair-input/' + digest([inputs['permit_key'], inputs['source']['observation'], task.id, base])
    old = store.get(rid, key)
    if old is not None:
        if old.get('phase') != 'completed' or old.get('inputs') != inputs:
            raise StateConflict('Failed repair input preparation is unknown or changed; do not rebuild it')
        value = candidates.artifacts.json(old['receipt'])
        if value.get('inputs') != inputs or value.get('entries') != before.entries:
            raise StateConflict('Failed repair input receipt lost its exact preserved author source')
        controller = CandidateGit(engine.project, Path(ref.source), Path(old['control']))
        controller.require_checkout_bytes(value['tree'], before)
        return {**value, 'receipt': old['receipt']}
    control = store.root / 'candidate-control' / rid / ('failed_repair_' + key.rsplit('/', 1)[-1])
    if control.exists() or control != control.resolve():
        raise StateConflict('Failed repair private index has an unowned preimage')
    resource = engine.resources.register(control, 'candidate_control', rid)
    hold = engine.resources.hold(control, 'failed generator repair input', rid)
    started = {'version': 1, 'phase': 'started', 'inputs': inputs, 'control': str(control),
               'resource': resource, 'hold': hold}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, inputs['source'])
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict('Failed repair input already has an owner')
        store._put(db, rid, key, started)
    control.mkdir(parents=True)
    controller = CandidateGit(engine.project, Path(ref.source), control)
    public = data['baseline']['public']
    tree = controller.build_tree({'tree': public_tree(controller, public), 'public': public, 'inherited': {}},
                                 before, candidates.artifacts)
    value = {'version': 1, 'kind': 'failed_generator_repair_input', 'run': rid, 'incoming': base,
        'tree': tree, 'inherited': data['baseline']['inherited'], 'entries': before.entries, 'root_mode': before.root_mode,
        'inputs': inputs, 'failed_source': failure['source'],
        'restored_output_preimages': {path: before.entries.get(path) for path in outputs},
        'retained_failed_outputs': {path: failed.entries[path] for path in outputs}}
    receipt = candidates.artifacts.put(value, 'failed_generator_repair_input')
    if _inputs(engine, rid, task, base, plan, saved)[0] != inputs:
        raise StateConflict('Failed repair source or authorization changed while building the private tree')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, inputs['source'])
        if (store.checkpoint_get_db(db, rid, key) != started
                or store.checkpoint_get_db(db, rid, inputs['permit_key']) != inputs['permit']
                or store.checkpoint_get_db(db, rid, 'develop/task/' + task.id) != saved):
            raise StateConflict('Failed repair inputs changed before private-tree publication')
        store._put(db, rid, key, {**started, 'phase': 'completed', 'receipt': receipt})
    return {**value, 'receipt': receipt}


def require_initialization(candidates, spec, commit, initialization, *, writing=False, ref=None, attempt=None):
    """Validate the prepared input independently of Git's directory omissions."""
    inputs = initialization.get('inputs', {})
    task = inputs.get('task', {})
    origin = task.get('origin_id') or task.get('id')
    counter = inputs.get('origin_state', {}).get('budgets', {}).get(origin, {})
    key = 'candidate-failed-repair-input/' + digest([
        inputs.get('permit_key'), inputs.get('source', {}).get('observation'), task.get('id'), commit])
    owned = candidates.store.get(spec.run, key, {})
    if (initialization.get('version') != 1 or initialization.get('kind') != 'failed_generator_repair_input'
            or initialization.get('run') != spec.run or initialization.get('incoming') != commit
            or inputs.get('base') != commit or spec.stage != 'implement' or spec.purpose != 'task_repair'
            or spec.operation != 'develop/task/' + task.get('id', '') or spec.task != task.get('id')
            or spec.origin != origin or spec.allowed_paths != task.get('allowed_paths')
            or spec.revision != str(inputs.get('state', {}).get('revision', 1))
            or spec.generation != counter.get('round', 0) + 1 or spec.permits != [inputs.get('permit_key')]
            or spec.contracts != inputs.get('consumer', {}).get('contracts')
            or owned.get('phase') != 'completed' or owned.get('inputs') != inputs
            or owned.get('receipt') != initialization.get('receipt')
            or candidates.artifacts.json(initialization['receipt']) != {k: v for k, v in initialization.items() if k != 'receipt'}):
        raise StateConflict('Failed generator input lacks its exact scope/receipt or durable author reservation')
    binding = inputs['source']
    failed_ref = require_diagnosis_source(candidates, binding)
    data = candidates.record(failed_ref)
    before = SourceSeal.model_validate(candidates.artifacts.json(failed_ref.seal))
    if (spec.sensitive_paths != data['spec']['sensitive_paths']
            or spec.generated_paths != data['spec']['generated_paths']
            or initialization.get('entries') != before.entries
            or initialization.get('root_mode') != before.root_mode
            or initialization.get('inherited') != data['baseline']['inherited']):
        raise StateConflict('Failed generator input no longer preserves the complete original source boundary')
    with candidates.store.connect() as db:
        require_owner(candidates.store, db, spec.run, binding)
        author_key = 'candidate-failed-repair-author/' + initialization['receipt']['hash']
        author = candidates.store.checkpoint_get_db(db, spec.run, author_key)
        if author:
            if author.get('spec') != spec.model_dump() or author.get('initialization') != initialization['receipt']:
                raise StateConflict('Failed generator author reservation differs from its exact input spec')
        elif writing:
            raise StateConflict('Failed generator input has no durable author reservation')
        elif (candidates.store.checkpoint_get_db(db, spec.run, inputs['permit_key']) != inputs['permit']
                or candidates.store.checkpoint_get_db(db, spec.run, binding['task_key']) != inputs['consumer']):
            raise StateConflict('Failed generator input consumer or permission changed')
    if writing:
        from .authoring import author_context
        current_permit = candidates.store.get(spec.run, inputs['permit_key'], {})
        if current_permit.get('phase') != 'started' or current_permit.get('outcome') != inputs['permit']['outcome']:
            raise StateConflict('A new repair writer requires the exact unused original permit')
        data = candidates.record(ref)
        journal = candidates.store.get(spec.run, 'authoring/' + digest([spec.operation, spec.generation]), {})
        context = author_context(spec, author['consumer']['request'])
        request = [spec.model_dump(), commit, context, None, initialization['receipt']]
        if data.get('skill_binding'):
            edit = candidates.artifacts.json(data['skill_binding']).get('edit_authority')
            if edit:
                request.append(edit)
        if (journal.get('candidate') != ref.model_dump() or journal.get('attempt') != attempt
                or journal.get('status') != 'prepared' or journal.get('context') != context
                or journal.get('request') != digest(request) or journal.get('initialization') != initialization['receipt']):
            raise StateConflict('Failed generator writer has no exact prepared authoring producer')
    controller = CandidateGit(candidates.store.root.parent, Path(failed_ref.source), Path(owned['control']))
    controller.require_checkout_bytes(initialization['tree'], before)
    return initialization['tree']


def reserve_author(engine, rid, task, base, plan, saved, context):
    """Reserve exactly one existing repair action and its next implementation round."""
    from .candidate_workspace import CandidateSpec, _shape
    from .task_feedback import author_input, selected_feedback
    from .workspace import git, source_manifest_hash
    value = prepare(engine, rid, task, base, plan, saved)
    inputs = value['inputs']
    binding = inputs['source']
    store = engine.store
    owner = store.get(rid, binding['owner'])
    if owner.get('phase') != 'dispatched':
        raise StateConflict('Failed generator repair has no unconsumed dispatched owner')
    origin = task.origin_id or task.id
    counters = inputs['origin_state']['budgets'][origin]
    after = {**counters, 'round': counters['round'] + 1}
    state = {**inputs['state'], 'implementation': 'in_progress'}
    old = binding['candidate_record']['spec']
    spec = CandidateSpec.model_validate({**old, 'purpose': 'task_repair', 'generation': after['round'],
        'revision': str(state['revision']), 'permits': [inputs['permit_key']]})
    baseline_work = engine.workspaces.allocate(rid, 'task-input-' + task.id + '-' + base[:12], base)
    if git(baseline_work, 'rev-parse', 'HEAD') != base or git(baseline_work, 'status', '--porcelain', '--untracked-files=all'):
        raise StateConflict('Accepted repair context changed; preserve the baseline worktree')
    engine.resources.register(baseline_work, 'worktree', rid)
    feedback = {**selected_feedback(saved), **{name: saved[name] for name in
        ('checks', 'review', 'environment_error', 'environment_failure', 'candidate_error') if name in saved}}
    key = 'candidate-failed-repair-author/' + value['receipt']['hash']
    request = engine._candidate_task_request(rid, task, baseline_work, plan, context, state, feedback, saved)
    updated = {'output_protocol': 'workspace-files-v1', 'phase': 'authoring', 'base': base,
        'contracts': saved['contracts'], 'authority_sources': engine.authority.identity(rid),
        'generation': after['round'], 'request': request, 'previous_evidence': saved,
        'baseline_initialization': value, 'failed_generator_repair': key, 'feedback': feedback,
        'recovery_permit': inputs['permit_key'], 'preview_permit': saved.get('preview_permit'),
        'source_hash': source_manifest_hash({'': {'kind': 'root', 'mode': value['root_mode']}, **_shape(value['entries'])}),
        'observation_id': ['implementation', origin, after['round']]}
    updated['author_input'] = author_input(engine, rid, task, updated, feedback, capture='author_invocation')
    budgets = {**inputs['origin_state']['budgets'], origin: after}
    record = {'version': 1, 'phase': 'reserved', 'initialization': value['receipt'], 'inputs': inputs,
        'spec': spec.model_dump(), 'consumer': updated, 'state': state, 'previous_owner': owner,
        'origin_state': {'origins': inputs['origin_state']['origins'], 'budgets': budgets}}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, binding)
        if (store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, binding['task_key']) != saved
                or store.checkpoint_get_db(db, rid, binding['state_key']) != inputs['state']
                or store.checkpoint_get_db(db, rid, inputs['permit_key']) != inputs['permit']):
            raise StateConflict('Failed generator author reservation changed before publication')
        store._put(db, rid, key, record)
        store._put(db, rid, 'candidate/task-history/' + task.id + '/' + digest(saved), saved)
        store._put(db, rid, binding['task_key'], updated)
        store._put(db, rid, binding['state_key'], state)
        store._put(db, rid, 'rounds/' + origin, after)
        store._put(db, rid, binding['owner'], {**owner, 'phase': 'author_reserved', 'handoff': key})
    return updated


def require_author_owner(store, db, rid, binding, owner):
    """After the atomic handoff, validate the bound writer rather than the old consumer."""
    from .candidate_workspace import CandidateRef, CandidateWorkspace
    from .review_authority import source_identity
    key = owner.get('handoff', '')
    record = store.checkpoint_get_db(db, rid, key, {})
    inputs = record.get('inputs', {})
    if (record.get('version') != 1 or record.get('phase') != 'reserved'
            or key != 'candidate-failed-repair-author/' + record.get('initialization', {}).get('hash', '')
            or inputs.get('source') != binding or owner != {**record.get('previous_owner', {}),
                'phase': 'author_reserved', 'handoff': key}):
        raise StateConflict('Failed generator writer lost its exact diagnostic handoff')
    permit = store.checkpoint_get_db(db, rid, inputs['permit_key'], {})
    mutable = {'phase', 'outcome', 'outcome_hash'}
    if ({k: v for k, v in permit.items() if k not in mutable}
            != {k: v for k, v in inputs['permit'].items() if k not in mutable}):
        raise StateConflict('Failed generator writer permission changed')
    candidates = CandidateWorkspace(store, None)
    require_diagnosis_source(candidates, binding)
    if permit.get('phase') == 'completed':
        terminal = store.checkpoint_get_db(db, rid, key + '/result', {})
        if (not terminal or terminal.get('version') != 1 or terminal.get('handoff') != key
                or terminal.get('permit') != permit or terminal.get('initialization') != record['initialization']
                or terminal.get('consumer', {}).get('failed_generator_repair') != key
                or permit.get('outcome_hash') != digest(permit.get('outcome'))
                or permit.get('outcome', {}).get('tasks', {}).get(record['spec']['task']) != terminal.get('outcome')
                or store.checkpoint_get_db(db, rid, terminal.get('cycle_key', '')) != terminal.get('cycle')):
            raise StateConflict('Completed failed-source repair lacks its exact consumer terminal receipt')
        candidate = terminal.get('candidate_record', {})
        consumer = terminal['consumer']
        if (candidate.get('spec') != record['spec'] or candidate.get('initialization') != record['initialization']
                or consumer.get('generation') != record['spec']['generation']
                or consumer.get('candidate') != candidate.get('ref')):
            raise StateConflict('Repair terminal receipt belongs to another consumer or candidate')
        if terminal['outcome']['status'] == 'verified':
            from .candidate_workspace import AcceptanceReceipt, _shape
            from .workspace import source_manifest_hash
            accepted = AcceptanceReceipt.model_validate(candidates.artifacts.json(candidate.get('acceptance', {})))
            seal = SourceSeal.model_validate(candidates.artifacts.json(accepted.seal))
            checks_gate = candidates.artifacts.json(accepted.gates['formal_checks'])
            review_gate = candidates.artifacts.json(accepted.gates['implementation_review'])
            checks = candidates.artifacts.json(checks_gate['evidence'][0])
            review = candidates.artifacts.json(review_gate['evidence'][0])
            if (accepted.seal != consumer['candidate']['seal'] or accepted.spec_hash != digest(record['spec'])
                    or accepted.gates != candidate.get('gates') or consumer.get('phase') != 'accepted'
                    or candidate.get('commit') != consumer.get('commit')
                    or terminal['outcome'].get('commit') != consumer.get('commit')
                    or terminal['outcome'].get('source_hash') != consumer.get('source_hash')
                    or consumer.get('source_hash') != source_manifest_hash(
                        {'': {'kind': 'root', 'mode': seal.root_mode}, **_shape(seal.entries)})
                    or checks.get('binding', {}).get('candidate') != consumer['candidate']
                    or checks.get('checks') != consumer.get('checks') or review.get('result') != consumer.get('review')):
                raise StateConflict('Verified repair terminal receipt lacks its exact independent acceptance')
        return record
    if any(store.checkpoint_get_db(db, rid, name) != value for name, value in owner.get('controls', {}).items()):
        raise StateConflict('Running repair permit or cycle changed from its dispatched postimage')
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    rounds = store.checkpoint_rows_db(db, rid, prefix='rounds/')
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in rounds if name != 'rounds/delivery'}}
    consumer = get(binding['task_key']) or {}
    state = get(binding['state_key']) or {}
    variable = {'phase', 'source_hash'}
    if (permit.get('phase') != 'started' or permit.get('outcome') != inputs['permit']['outcome']
            or source_identity(get) != binding['authority_sources'] or origins != progress_origins(store, db, rid, record)
            or any(consumer.get(name) != value for name, value in record['consumer'].items() if name not in variable)):
        raise StateConflict('Reserved failed-source author input, state, authority or budget changed')
    journal = get('authoring/' + digest([record['spec']['operation'], record['spec']['generation']]))
    if consumer.get('candidate'):
        if not journal or not journal.get('candidate'):
            raise StateConflict('Repair consumer has no matching author producer')
        ref = CandidateRef.model_validate(consumer['candidate'])
        original = CandidateRef.model_validate(journal['candidate'])
        data = get(candidates._key(ref.id)) or {}
        if (ref.model_copy(update={'seal': original.seal}) != original or data.get('spec') != record['spec']
                or data.get('initialization') != record['initialization'] or data.get('baseline', {}).get('commit') != inputs['base']
                or journal.get('status') != 'sealed' or journal.get('metadata') != consumer.get('implementation')):
            raise StateConflict('Repair consumer candidate differs from its authorized initialization')
        expected_state = record['state']
        if consumer.get('checks'):
            evidence = get('develop/review-evidence/' + record['spec']['task']) or {}
            if (evidence.get('observation') != digest(consumer['checks'])
                    or evidence.get('phase') not in {'pending', 'consumed'}
                    or evidence.get('phase') == 'pending' and evidence.get('checks') != consumer['checks']):
                raise StateConflict('Repair state has no matching completed check producer')
            expected_state = {**expected_state, 'evidence':
                'failed' if any(row.get('exit_code') for row in consumer['checks']) else 'valid'}
        if state != expected_state:
            raise StateConflict('Repair state differs from its actual author/check stage')
    elif consumer != record['consumer'] or state != record['state']:
        raise StateConflict('Unissued repair author consumer changed')
    return record


def progress_context(record, current, context, approved):
    """Only this completed check/review observation can explain a budget postimage."""
    from .recovery import FailureRecord, check_kind
    consumer = (context or {}).get('consumer', {})
    ignored = {'phase', 'failed_repair_failure'}
    if (consumer.get('observation_id') != record['consumer'].get('observation_id')
            or {k: v for k, v in consumer.items() if k not in ignored}
                != {k: v for k, v in current.items() if k not in ignored}):
        raise StateConflict('Repair progress lost its exact checked consumer')
    if approved:
        if consumer.get('phase') != 'accepted' or not consumer.get('commit') or context.get('failure'):
            raise StateConflict('Repair approved progress needs its published acceptance')
        return None
    failure = FailureRecord.model_validate(context.get('failure'))
    if (consumer.get('phase') != 'rejected' or consumer.get('commit')
            or consumer.get('failed_repair_failure') != failure.model_dump()
            or failure.task_id != record['spec']['task'] or failure.origin_id != record['spec']['origin']
            or failure.evidence.get('task') != record['inputs']['task']
            or failure.evidence.get('checks') != consumer.get('checks')
            or failure.kind not in {'checks', 'build', 'review'}
            or failure.kind == 'review' and consumer.get('review', {}).get('approved') is not False
            or failure.kind != 'review' and (failure.kind != check_kind(consumer.get('checks', []))
                or not any(row.get('exit_code') for row in consumer.get('checks', [])))):
        raise StateConflict('Repair failed progress lacks its actual check or review refusal')
    return failure


def progress_origins(store, db, rid, record):
    from copy import deepcopy
    origins = deepcopy(record['origin_state'])
    origin = record['spec']['origin']
    token = record['consumer']['observation_id']
    observation = store.checkpoint_get_db(db, rid, 'automation/observations/' + origin + '/' + digest(token))
    if observation is None:
        return origins
    before = origins['budgets'][origin]
    if (observation.get('token') != token or observation.get('phase') != 'checks'
            or observation.get('budget_before') != before
            or observation.get('budget_after') != {**before, 'stalled': observation.get('state', {}).get('stalled', 0)}
            or observation.get('state') != store.checkpoint_get_db(db, rid, 'automation/progress/' + origin)):
        raise StateConflict('Repair progress budget receipt changed')
    current = store.checkpoint_get_db(db, rid, record['inputs']['source']['task_key'])
    progress_context(record, current, observation.get('context'), observation.get('approved'))
    origins['budgets'][origin] = observation['budget_after']
    return origins


def validate_progress(store, db, rid, context, approved):
    from .review_authority import source_identity
    consumer = (context or {}).get('consumer', {})
    key = consumer.get('failed_generator_repair')
    if not key:
        return
    record = store.checkpoint_get_db(db, rid, key, {})
    binding = record['inputs']['source']
    require_owner(store, db, rid, binding)
    current = store.checkpoint_get_db(db, rid, binding['task_key'])
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    if source_identity(get) != binding['authority_sources'] or origins != progress_origins(store, db, rid, record):
        raise StateConflict('Repair progress authority or cumulative budget changed')
    progress_context(record, current, context, approved)


def finish_failure(engine, rid, task, saved):
    """Finish only a durable failed observation; no checks, review or author replay."""
    from .candidate_workspace import CandidateRef
    from .review_evidence import ReviewEvidence, consumer_key
    record = engine.store.get(rid, saved['failed_generator_repair'])
    token = record['consumer']['observation_id']
    observation = engine.store.get(rid, 'automation/observations/' + record['spec']['origin'] + '/' + digest(token))
    if observation is None or observation.get('approved'):
        return None
    failure = progress_context(record, saved, observation.get('context'), False)
    consumer = observation['context']['consumer']
    terminal = engine.store.get(rid, saved['failed_generator_repair'] + '/result')
    if terminal:
        if terminal['consumer'] != consumer or saved != consumer:
            raise StateConflict('Repair failed observation differs from its terminal consumer')
        return failure
    permit_key = record['inputs']['permit_key']
    permit = engine.store.get(rid, permit_key)
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = engine.store.get(rid, cycle_key)
    state_key = record['inputs']['source']['state_key']
    state = engine.store.get(rid, state_key)
    outcome = {'status': 'failed', 'kind': failure.kind, 'evidence': record['inputs']['source']['task_key'],
               'observation': digest(failure.evidence)}
    updates = {record['inputs']['source']['task_key']: consumer, state_key: state,
        **engine.recovery_policy.task_outcome_updates(rid, consumer, task.id, outcome, cycle_snapshot=(cycle_key, cycle))}
    with engine.store.connect() as db:
        origins = progress_origins(engine.store, db, rid, record)
    ReviewEvidence(engine.store).complete(rid, consumer_key(task), consumer['checks'], updates=updates,
        guards={permit_key: permit, cycle_key: cycle, state_key: state,
                record['inputs']['source']['task_key']: saved},
        authority_sources=record['inputs']['source']['authority_sources'], origin_state=origins,
        source_candidate=CandidateRef.model_validate(consumer['candidate']).model_dump())
    return failure


def terminal_updates(engine, rid, saved, task, outcome, updates):
    key = saved.get('failed_generator_repair')
    if not key:
        return {}
    from .candidate_workspace import CandidateRef
    record = engine.store.get(rid, key, {})
    if (record.get('spec', {}).get('task') != task or saved.get('recovery_permit') != record.get('inputs', {}).get('permit_key')
            or saved.get('generation') != record.get('spec', {}).get('generation')):
        raise StateConflict('Repair result has no matching author handoff')
    ref = CandidateRef.model_validate(saved['candidate'])
    data = engine.authoring.candidates.record(ref)
    if data['spec'] != record['spec'] or data.get('initialization') != record['initialization']:
        raise StateConflict('Repair result candidate differs from its reserved input')
    if outcome.get('status') == 'verified':
        engine.authoring.candidates.execution_state(ref)
        engine.authoring.candidates.verify_seal(ref, ref.seal)
        if (not data.get('acceptance') or data.get('commit') != outcome.get('commit')
                or saved.get('commit') != outcome['commit'] or outcome.get('source_hash') != saved.get('source_hash')
                or outcome.get('evidence') != 'develop/task/' + task):
            raise StateConflict('Verified repair result lost its independent acceptance or consumer')
    elif outcome.get('status') != 'failed':
        raise StateConflict('Unknown failed-source repair terminal outcome')
    permit = updates.get(saved['recovery_permit'])
    if not permit or permit.get('phase') != 'completed':
        raise StateConflict('Repair terminal receipt cannot precede its complete task outcome')
    return {key + '/result': {'version': 1, 'handoff': key, 'initialization': record['initialization'],
        'permit': permit, 'outcome': outcome, 'consumer': saved, 'candidate_record': data,
        'cycle_key': 'recovery/cycles/' + permit['cycle_id'],
        'cycle': updates.get('recovery/cycles/' + permit['cycle_id'])}}


def begin_writer(candidates, ref, attempt):
    """Atomically issue this initialization's one lease under its complete owner CAS."""
    from .candidate_workspace import CandidateSpec, WorkspaceAccess
    from .util import identifier
    data = candidates.record(ref)
    initialization = candidates.artifacts.json(data['initialization'])
    initialization = {**initialization, 'receipt': data['initialization']}
    spec = CandidateSpec.model_validate(data['spec'])
    journal_key = 'authoring/' + digest([spec.operation, spec.generation])
    journal = candidates.store.get(ref.run, journal_key)
    require_initialization(candidates, spec, data['baseline']['commit'], initialization,
                           writing=True, ref=ref, attempt=attempt)
    if candidates.store.get(ref.run, journal_key) != journal:
        raise StateConflict('Prepared repair producer changed during its validation')
    candidates.verify_seal(ref, ref.seal)
    key = 'candidate-failed-repair-writer/' + ref.id
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        binding = initialization['inputs']['source']
        owner = candidates.store.checkpoint_get_db(db, ref.run, binding['owner'])
        author = require_author_owner(candidates.store, db, ref.run, binding, owner)
        from .authoring import author_context
        context = author_context(spec, author['consumer']['request'])
        request = [spec.model_dump(), data['baseline']['commit'], context, None, data['initialization']]
        if data.get('skill_binding'):
            edit = candidates.artifacts.json(data['skill_binding']).get('edit_authority')
            if edit:
                request.append(edit)
        expected_journal = {'version': 1, 'request': digest(request), 'candidate': ref.model_dump(),
            'context': context, 'attempt': attempt, 'status': 'prepared', 'initialization': data['initialization']}
        permit = candidates.store.checkpoint_get_db(db, ref.run, initialization['inputs']['permit_key'])
        if (permit != initialization['inputs']['permit'] or data['status'] != 'PREPARED' or journal != expected_journal
                or candidates.store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data
                or candidates.store.checkpoint_get_db(db, ref.run, journal_key) != journal
                or candidates.store.checkpoint_get_db(db, ref.run, key) is not None):
            raise StateConflict('Repair writer inputs changed before atomic lease reservation')
        candidates.verify_seal(ref, ref.seal)
        lease = identifier('writer')
        access = WorkspaceAccess(mode='candidate_write', purpose=spec.purpose, candidate=ref,
                                 lease=lease, input_seal=ref.seal)
        updated = {**data, 'status': 'WRITING', 'writer': {'lease': lease, 'attempt': attempt,
            'status': 'reserved', 'failed_repair_reservation': key}}
        reservation = {'version': 1, 'phase': 'lease_reserved', 'candidate': ref.model_dump(),
            'initialization': data['initialization'], 'binding': binding, 'lease': lease, 'attempt': attempt,
            'journal_key': journal_key, 'journal': journal, 'candidate_record': updated,
            'permit_key': initialization['inputs']['permit_key'], 'permit': permit}
        candidates.store._put(db, ref.run, candidates._key(ref.id), updated)
        candidates.store._put(db, ref.run, key, reservation)
    return access


def writer_record(candidates, access, db, *, phases):
    data = candidates.store.checkpoint_get_db(db, access.candidate.run, candidates._key(access.candidate.id), {})
    key = 'candidate-failed-repair-writer/' + access.candidate.id
    record = candidates.store.checkpoint_get_db(db, access.candidate.run, key)
    typed = bool(record) or (data.get('initialization') and candidates.artifacts.json(
        data['initialization']).get('kind') == 'failed_generator_repair_input')
    if not typed:
        return None
    if not record or data.get('writer', {}).get('failed_repair_reservation') != key:
        raise StateConflict('Typed repair writer lost its required reservation marker')
    rid = access.candidate.run
    binding = record.get('binding', {})
    owner = candidates.store.checkpoint_get_db(db, rid, binding.get('owner', ''))
    require_author_owner(candidates.store, db, rid, binding, owner)
    current_journal = candidates.store.checkpoint_get_db(db, rid, record['journal_key'])
    expected_journal = {**record['journal'], 'access': access.model_dump(), 'status': 'dispatched'}
    if (record.get('version') != 1 or record.get('phase') not in phases
            or record.get('candidate') != access.candidate.model_dump() or record.get('lease') != access.lease
            or data != record.get('candidate_record') or current_journal != expected_journal
            or candidates.store.checkpoint_get_db(db, rid, record['permit_key']) != record['permit']
            or record['permit'].get('phase') != 'started'):
        raise StateConflict('Repair dispatch lost its exact lease, prepared producer or unused permit')
    candidates.verify_seal(access.candidate, access.input_seal)
    return key, record


def reserve_author_call(candidates, access, operation):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, phases={'lease_reserved'})
        if selected is None:
            raise StateConflict('Typed repair author call lost its required writer reservation')
        key, record = selected
        spec = record['candidate_record']['spec']
        if operation != spec['operation'] + '/workspace/' + str(spec['generation']):
            raise StateConflict('Repair logical call belongs to another operation')
        candidates.store._put(db, access.candidate.run, key, {**record, 'phase': 'call_reserved', 'operation': operation})


def reserve_native_call(candidates, access, operation, native_key, native):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, phases={'call_reserved'})
        if selected is None:
            return False
        key, record = selected
        if record.get('operation') != operation or candidates.store.checkpoint_get_db(db, access.candidate.run, native_key) is not None:
            raise StateConflict('Repair native call already reserved or rebound')
        candidates.store._put(db, access.candidate.run, native_key, native)
        candidates.store._put(db, access.candidate.run, key, {**record, 'phase': 'native_reserved',
            'native_key': native_key, 'native': native})
    return True


def require_native_call(candidates, access, operation, *, required=False):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, phases={'native_reserved'})
        if selected is None:
            if required:
                raise StateConflict('Typed repair native dispatch lost its required reservation')
            return
        _, record = selected
        if (record.get('operation') != operation
                or candidates.store.checkpoint_get_db(db, access.candidate.run, record['native_key']) != record['native']):
            raise StateConflict('Repair native reservation changed before launch')


def validate_terminal_publication(store, db, rid, updates):
    """The verified task, action outcome and terminal record publish under one CAS."""
    from .candidate_workspace import CandidateRef, CandidateWorkspace
    from .review_authority import source_identity
    for key, terminal in updates.items():
        if not key.startswith('candidate-failed-repair-author/') or not key.endswith('/result'):
            continue
        handoff = key.removesuffix('/result')
        record = store.checkpoint_get_db(db, rid, handoff, {})
        binding = record.get('inputs', {}).get('source', {})
        owner = store.checkpoint_get_db(db, rid, binding.get('owner', ''))
        require_author_owner(store, db, rid, binding, owner)
        def get(name):
            return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
        rounds = store.checkpoint_rows_db(db, rid, prefix='rounds/')
        origins = {'origins': get('task_origins') or {}, 'budgets': {
            name.removeprefix('rounds/'): value for name, value in rounds if name != 'rounds/delivery'}}
        if source_identity(get) != binding['authority_sources'] or origins != progress_origins(store, db, rid, record):
            raise StateConflict('Repair authority, submitted answers or budget changed before terminal publication')
        if (terminal.get('handoff') != handoff or terminal.get('initialization') != record['initialization']
                or updates.get(record['inputs']['permit_key']) != terminal.get('permit')
                or updates.get(terminal.get('cycle_key')) != terminal.get('cycle')
                or terminal.get('cycle', {}).get('phase') != 'completed'
                or terminal['cycle'].get('outcomes') != terminal['permit'].get('outcome')):
            raise StateConflict('Repair terminal action and cycle postimages differ')
        previous = get(key)
        if previous is not None:
            if previous != terminal or any(get(name) != value for name, value in updates.items()):
                raise StateConflict('Repeated repair publication must be an exact no-op, not a historical read')
            continue
        consumer = terminal['consumer']
        task_key, state_key = binding['task_key'], binding['state_key']
        current = get(task_key)
        permit_key = record['inputs']['permit_key']
        permit = get(permit_key)
        task = record['spec']['task']
        cycle_key = 'recovery/cycles/' + permit['cycle_id']
        cycle = get(cycle_key)
        if (permit.get('phase') != 'started' or permit.get('outcome') != {'expected_tasks': [task], 'tasks': {}}
                or permit.get('action', {}).get('action') != 'repair' or task not in permit['action'].get('task_ids', [])
                or permit.get('task_scopes', {}).get(task) != record['spec']['allowed_paths']
                or terminal['cycle_key'] != cycle_key or not cycle):
            raise StateConflict('Repair terminal publication lacks its exact unused action scope')
        if (not current or consumer.get('candidate') != current.get('candidate')
                or consumer.get('workspace') != current.get('workspace')
                or consumer.get('source_hash') != current.get('source_hash')):
            raise StateConflict('Repair terminal publication cannot replace the checked candidate')
        ref = CandidateRef.model_validate(current['candidate'])
        candidates = CandidateWorkspace(store, None)
        data = candidates.record(ref)
        if data != terminal['candidate_record'] or data.get('initialization') != record['initialization']:
            raise StateConflict('Repair terminal source differs from its actual initialization')
        if terminal['outcome'].get('status') == 'verified':
            from .candidate_workspace import _shape
            from .workspace import source_manifest_hash
            candidates.execution_state(ref)
            seal = candidates.verify_seal(ref, ref.seal)
            source = source_manifest_hash({'': {'kind': 'root', 'mode': seal.root_mode}, **_shape(seal.entries)})
            checks_gate = candidates.artifacts.json(data['gates']['formal_checks'])
            review_gate = candidates.artifacts.json(data['gates']['implementation_review'])
            checks = candidates.artifacts.json(checks_gate['evidence'][0])
            review = candidates.artifacts.json(review_gate['evidence'][0])['result']
            expected = {**current, 'review': review, 'commit': data['commit'], 'phase': 'accepted'}
            outcome = {'status': 'verified', 'commit': data['commit'], 'source_hash': source, 'evidence': task_key}
            if (updates.get(task_key) != expected or consumer != expected or checks.get('checks') != current.get('checks')
                    or current.get('source_hash') != source
                    or checks.get('binding', {}).get('candidate') != current['candidate']
                    or updates.get(state_key) != {**record['state'], 'implementation': 'accepted', 'evidence': 'valid'}
                    or not data.get('acceptance')):
                raise StateConflict('Repair task terminal publication lost its exact checked consumer and acceptance')
        else:
            outcome = terminal['outcome']
            evidence = get('develop/review-evidence/' + task) or {}
            checks = current.get('checks', [])
            check_refusal = bool(checks and evidence.get('observation') == digest(checks)
                and (any(row.get('exit_code') for row in checks) or current.get('review', {}).get('approved') is False))
            producer = get('authoring/' + digest([record['spec']['operation'], record['spec']['generation']])) or {}
            author_request = bool(producer.get('status') == 'sealed' and producer.get('metadata') == current.get('implementation')
                                  and current.get('implementation', {}).get('recovery_request'))
            protection = (candidates.artifacts.json(data['protection_observation'])
                          if data.get('protection_observation') else {})
            failure_receipt = get('automation/observations/' + record['spec']['origin'] + '/'
                                  + digest(record['consumer']['observation_id']))
            observed_failure = (progress_context(record, current, failure_receipt.get('context'), False)
                                if failure_receipt and failure_receipt.get('approved') is False else None)
            expected_consumer = failure_receipt['context']['consumer'] if observed_failure else current
            if (outcome.get('status') != 'failed' or outcome.get('evidence') != task_key or consumer != expected_consumer
                    or current.get('commit') or data.get('acceptance') or current.get('phase') == 'accepted'
                    or updates.get(task_key, current) != expected_consumer or updates.get(state_key, get(state_key)) != get(state_key)
                    or get(state_key).get('implementation') == 'accepted'
                    or not (check_refusal or author_request or protection.get('approved') is False)):
                raise StateConflict('Failed repair terminal must retain an actual refusal, never an accepted task postimage')
            if observed_failure and outcome != {'status': 'failed', 'kind': observed_failure.kind, 'evidence': task_key,
                                               'observation': digest(observed_failure.evidence)}:
                raise StateConflict('Repair terminal failure differs from its completed observation')
        result = {**permit['outcome'], 'tasks': {task: outcome}}
        expected_permit = {**permit, 'phase': 'completed', 'outcome': result, 'outcome_hash': digest(result)}
        expected_cycle = {**cycle, 'phase': 'completed', 'outcomes': result}
        if terminal['outcome'] != outcome or terminal['permit'] != expected_permit or terminal['cycle'] != expected_cycle:
            raise StateConflict('Repair terminal changed immutable permit or cycle fields')
