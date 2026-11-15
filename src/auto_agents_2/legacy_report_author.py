"""Bind an already reserved historical report-recovery round to direct authoring."""
from contextvars import ContextVar
from pathlib import Path

from .faults import StateConflict
from .util import digest

_publication = ContextVar("legacy_report_publication", default=None)


def controlled_preimages(engine, rid, input_key, input_record, db):
    store = engine.store
    initialization = store.checkpoint_get_db(db, rid, input_key + '/initialization', {})
    receipt = initialization.get('receipt')
    if not receipt:
        return {}
    key = 'legacy-report-author/' + receipt['hash']
    record = store.checkpoint_get_db(db, rid, key)
    if record is None:
        return {}
    body = engine.artifacts.json(record['intent'])
    inputs = input_record['inputs']
    task_key = 'develop/task/' + inputs['task']['id']
    state_key = 'task_state/' + inputs['task']['id']
    if (record != {**body, 'intent': record['intent']} or body.get('input_key') != input_key
            or body.get('input') != input_record or body.get('initialization') != receipt
            or body.get('previous') != inputs['guards'][task_key]
            or body.get('previous_state') != inputs['guards'][state_key]
            or body.get('origin_state') != inputs['origins']
            or body.get('spec', {}).get('task') != inputs['task']['id']):
        raise StateConflict('Historical report author reservation lost its exact controlled postimage')
    current = store.checkpoint_get_db(db, rid, task_key)
    terminal = store.checkpoint_get_db(db, rid, key + '/result') or store.checkpoint_get_db(db, rid, key + '/failure-result')
    if terminal:
        if current != terminal['consumer'] or store.checkpoint_get_db(db, rid, state_key) != terminal['state']:
            raise StateConflict('Historical report terminal consumer/state changed')
    else:
        validate_consumer(engine, rid, body, current, db)
        if store.checkpoint_get_db(db, rid, state_key) != body['state']:
            raise StateConflict('Historical report task state changed before terminal publication')
    return {task_key: body['previous'], state_key: body['previous_state']}


def reserve(engine, rid, task, base, plan, saved, context):
    from .candidate_workspace import CandidateSpec
    from .legacy_report_reassessment import prepare_initialization, require
    from .task_feedback import author_input, selected_feedback
    store = engine.store
    value = prepare_initialization(engine, rid, task, base, plan, saved)
    input_key = value['input_owner']
    captured = store.get(rid, input_key)
    inputs = captured['inputs']
    origin = task.origin_id or task.id
    counter = inputs['origins']['budgets'].get(origin, {})
    state_key = 'task_state/' + task.id
    previous_state = inputs['guards'][state_key]
    state = {**(previous_state or {'version': 1, 'revision': 1}), 'implementation': 'in_progress', 'evidence': 'absent'}
    contracts = {'task': digest(task.model_dump()), 'plan': digest(plan.model_dump()), 'authority': digest(inputs['authority'])}
    if policy := inputs['guards'].get('skills/policy'):
        contracts['task_skill_policy'] = policy['hash']
    spec = CandidateSpec.for_run(store, run=rid, operation='develop/task/' + task.id, stage='implement', purpose='implementation',
        task=task.id, origin=origin, generation=counter.get('round', 0), revision=str(state['revision']),
        allowed_paths=task.allowed_paths, generated_paths=[p for p in task.allowed_paths if p.endswith(('package-lock.json', 'next-env.d.ts'))],
        sensitive_paths=inputs['sensitive_paths'], contracts=contracts)
    key = 'legacy-report-author/' + value['receipt']['hash']
    existing = store.get(rid, key)
    if existing is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(engine, rid, input_key, captured, db)
        if existing['spec'] != spec.model_dump():
            raise StateConflict('Historical report reserved author scope changed')
        return existing['consumer']
    feedback = selected_feedback(saved)
    request = engine._candidate_task_request(rid, task, Path(inputs['workspace']), plan, context, state, feedback, saved)
    consumer = {'output_protocol': 'workspace-files-v1', 'phase': 'authoring', 'base': base, 'contracts': contracts,
        'authority_sources': inputs['authority'], 'generation': counter['round'], 'request': request,
        'source_hash': inputs['source_hash'], 'observation_id': ['implementation', origin, counter['round']],
        'previous_evidence': saved, 'feedback': feedback, 'baseline_initialization': value, 'legacy_report_author': key}
    consumer['author_input'] = author_input(engine, rid, task, consumer, feedback, capture='author_invocation')
    body = {'version': 1, 'phase': 'reserved', 'input_key': input_key, 'input': captured,
        'initialization': value['receipt'], 'spec': spec.model_dump(), 'previous': saved, 'previous_state': previous_state,
        'consumer': consumer, 'state': state, 'origin_state': inputs['origins']}
    intent = engine.artifacts.put(body, 'legacy_report_author_reservation')
    record = {**body, 'intent': intent}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(engine, rid, input_key, captured, db)
        if store.checkpoint_get_db(db, rid, key) is not None:
            raise StateConflict('Historical report author was concurrently reserved')
        store._put(db, rid, key, record)
        store._put(db, rid, 'develop/task/' + task.id, consumer)
        store._put(db, rid, state_key, state)
        require(engine, rid, input_key, captured, db)
    return consumer


def _engine(candidates):
    from types import SimpleNamespace

    from .config import ConfigStore
    return SimpleNamespace(store=candidates.store, artifacts=candidates.artifacts,
        project=candidates.store.root.parent, config=ConfigStore(candidates.store.root.parent),
        authoring=SimpleNamespace(candidates=candidates))


def begin_writer(candidates, ref, attempt):
    from .authoring import author_context
    from .candidate_workspace import CandidateSpec, WorkspaceAccess
    from .legacy_report_reassessment import require
    from .util import identifier
    store, rid = candidates.store, ref.run
    data = candidates.record(ref)
    initialization = candidates.artifacts.json(data['initialization'])
    author_key = 'legacy-report-author/' + data['initialization']['hash']
    author = store.get(rid, author_key, {})
    journal_key = 'authoring/' + digest([data['spec']['operation'], data['spec']['generation']])
    journal = store.get(rid, journal_key)
    if not author:
        raise StateConflict('Historical report input needs its exact reserved author handoff before a writer lease')
    spec = CandidateSpec.model_validate(data['spec'])
    candidates.require_initialization(spec, data['baseline']['commit'], None, {**initialization, 'receipt': data['initialization']})
    context = author_context(spec, author['consumer']['request'])
    inputs = [spec.model_dump(), data['baseline']['commit'], context, None, data['initialization']]
    if data.get('skill_binding'):
        edit = candidates.artifacts.json(data['skill_binding']).get('edit_authority')
        if edit:
            inputs.append(edit)
    expected_journal = {'version': 1, 'request': digest(inputs), 'candidate': ref.model_dump(),
        'context': context, 'attempt': attempt, 'status': 'prepared', 'initialization': data['initialization']}
    key = 'legacy-report-writer/' + ref.id
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(_engine(candidates), rid, author['input_key'], author['input'], db)
        if (data['status'] != 'PREPARED' or data.get('writer') or author['spec'] != data['spec']
                or author['initialization'] != data['initialization'] or journal != expected_journal
                or store.checkpoint_get_db(db, rid, journal_key) != journal
                or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != data
                or store.checkpoint_get_db(db, rid, author_key) != author
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, author_key + '/writer-binding') is not None):
            raise StateConflict('Historical report writer inputs changed before lease reservation')
        candidates.verify_seal(ref, ref.seal)
        lease = identifier('writer')
        access = WorkspaceAccess(mode='candidate_write', purpose=spec.purpose, candidate=ref, lease=lease, input_seal=ref.seal)
        updated = {**data, 'status': 'WRITING', 'writer': {'lease': lease, 'attempt': attempt,
            'status': 'reserved', 'legacy_report_reservation': key}}
        reservation = {'version': 1, 'phase': 'lease_reserved', 'candidate': ref.model_dump(),
            'candidate_record': updated, 'author_key': author_key, 'author': author,
            'journal_key': journal_key, 'journal': journal, 'access': access.model_dump()}
        binding = {'version': 1, 'author': author['intent'], 'candidate': ref.model_dump(),
            'attempt': attempt, 'lease': lease, 'writer': key}
        store._put(db, rid, author_key + '/writer-binding', binding)
        store._put(db, rid, candidates._key(ref.id), updated)
        store._put(db, rid, key, reservation)
    return access


def writer_record(candidates, access, db, phases):
    from .legacy_report_reassessment import require
    store, rid = candidates.store, access.candidate.run
    data = store.checkpoint_get_db(db, rid, candidates._key(access.candidate.id), {})
    key = 'legacy-report-writer/' + access.candidate.id
    record = store.checkpoint_get_db(db, rid, key)
    typed = bool(record) or (data.get('initialization') and candidates.artifacts.json(data['initialization']).get('kind') == 'legacy_report_initialization')
    if not typed:
        return None
    if not record or data.get('writer', {}).get('legacy_report_reservation') != key:
        raise StateConflict('Historical report writer lost its exact reservation marker')
    author = record['author']
    require(_engine(candidates), rid, author['input_key'], author['input'], db)
    expected_journal = {**record['journal'], 'access': access.model_dump(), 'status': 'dispatched'}
    binding = {'version': 1, 'author': author['intent'], 'candidate': access.candidate.model_dump(),
        'attempt': data.get('writer', {}).get('attempt'), 'lease': access.lease, 'writer': key}
    if (store.checkpoint_get_db(db, rid, record['author_key'] + '/writer-binding') != binding
            or record.get('phase') not in phases or record.get('access') != access.model_dump()
            or data != record.get('candidate_record')
            or store.checkpoint_get_db(db, rid, record['author_key']) != author
            or store.checkpoint_get_db(db, rid, record['journal_key']) != expected_journal):
        raise StateConflict('Historical report writer lifecycle or author producer changed before dispatch')
    candidates.verify_seal(access.candidate, access.input_seal)
    return key, record


def reserve_author_call(candidates, access, operation):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'lease_reserved'})
        if selected is None:
            raise StateConflict('Historical report logical call lost its typed reservation')
        key, record = selected
        spec = record['author']['spec']
        if operation != spec['operation'] + '/workspace/' + str(spec['generation']):
            raise StateConflict('Historical report logical call belongs to another operation')
        candidates.store._put(db, access.candidate.run, key, {**record, 'phase': 'call_reserved', 'operation': operation})


def reserve_native_call(candidates, access, operation, native_key, native):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'call_reserved'})
        if selected is None:
            raise StateConflict('Historical report native call lost its typed reservation')
        key, record = selected
        if record.get('operation') != operation or candidates.store.checkpoint_get_db(db, access.candidate.run, native_key) is not None:
            raise StateConflict('Historical report native call already reserved or replaced')
        candidates.store._put(db, access.candidate.run, native_key, native)
        candidates.store._put(db, access.candidate.run, key, {**record, 'phase': 'native_reserved', 'native_key': native_key, 'native': native})


def require_native_call(candidates, access, operation):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'native_reserved'})
        if selected is None:
            return
        _, record = selected
        if (record.get('operation') != operation
                or candidates.store.checkpoint_get_db(db, access.candidate.run, record['native_key']) != record['native']):
            raise StateConflict('Historical report native call changed before spawn')


def validate_consumer(engine, rid, body, current, db):
    """Only the original consumer or an exact completed native-author postimage."""
    from .candidate_workspace import CandidateRef, CandidateWorkspace, source_identity_scope
    from .workspace import tree_hash
    if current == body['consumer']:
        return
    candidates = CandidateWorkspace(engine.store, None)
    spec = body['spec']
    journal = engine.store.checkpoint_get_db(db, rid, 'authoring/' + digest([spec['operation'], spec['generation']]), {})
    if journal.get('status') != 'sealed' or journal.get('context') is None or journal.get('initialization') != body['initialization']:
        raise StateConflict('Historical report consumer has no completed native author')
    ref = candidates.derived_ref(CandidateRef.model_validate(journal['candidate']))
    data = candidates.record(ref)
    owner_key = 'legacy-report-author/' + body['initialization']['hash']
    owner = engine.store.checkpoint_get_db(db, rid, owner_key, {})
    writer_binding = engine.store.checkpoint_get_db(db, rid, owner_key + '/writer-binding')
    expected_binding = {'version': 1, 'author': owner.get('intent'),
        'candidate': ref.model_copy(update={'seal': data['input_seal']}).model_dump(),
        'attempt': journal.get('attempt'), 'lease': data.get('writer', {}).get('lease'),
        'writer': 'legacy-report-writer/' + ref.id}
    if (writer_binding != expected_binding or data['spec'] != spec or data.get('initialization') != body['initialization']
            or data.get('author_seal') != journal['candidate']['seal']
            or data.get('writer', {}).get('status') != 'cleaned'):
        raise StateConflict('Historical report consumer lost its native author seal/cleanup')
    with source_identity_scope(ref, spec['sensitive_paths'], data['placeholders']):
        source_hash = tree_hash(Path(ref.source))
    canonical = {**body['consumer'], 'phase': current.get('phase'), 'candidate': ref.model_dump(), 'workspace': ref.source,
                 'source_hash': source_hash, 'implementation': journal['metadata']}
    phase = current.get('phase')
    if phase not in {'sealed', 'execution_ready', 'tested'}:
        raise StateConflict('Historical report consumer has an unsupported unfinished phase')
    if phase == 'tested':
        canonical['checks'] = current.get('checks')
        matches = [value for _, value in engine.store.checkpoint_rows_db(db, rid, prefix='candidate-verification/')
            if value.get('status') == 'completed' and value.get('binding', {}).get('candidate') == ref.model_dump()
            and value.get('checks') == current.get('checks')]
        if len(matches) != 1:
            raise StateConflict('Historical report consumer checks lost their independent verifier')
        if current.get('review'):
            operation = spec['operation'] + '/candidate-review/' + digest([ref.seal, current.get('observation_id'), current.get('recovery_permit')])
            invocation = engine.store.checkpoint_get_db(db, rid, 'invocation/' + operation, {})
            if invocation.get('result') != current['review']:
                raise StateConflict('Historical report consumer review lost its exact invocation')
            canonical['review'] = current['review']
    if current != canonical:
        raise StateConflict('Historical report consumer differs from its exact author/evidence postimage')
    candidates.verify_seal(ref, ref.seal)


def require_consumer(engine, rid, saved, *, db=None):
    from contextlib import nullcontext

    from .legacy_report_reassessment import require
    with (engine.store.connect() if db is None else nullcontext(db)) as connection:
        if db is None:
            connection.execute('BEGIN IMMEDIATE')
        record = engine.store.checkpoint_get_db(connection, rid, saved['legacy_report_author'], {})
        if not record or engine.store.checkpoint_get_db(connection, rid, record['spec']['operation']) != saved:
            raise StateConflict('Historical report author consumer changed')
        require(engine, rid, record['input_key'], record['input'], connection)
        return record


def require_result(engine, rid, task, plan, saved, db):
    from .candidate_workspace import CandidateRef, execution_scope, source_identity_scope
    from .environment import Environment
    from .evidence import reusable
    from .models import CheckResult, Command
    from .review_authority import validate_review
    from .workspace import tree_hash
    candidates = engine.authoring.candidates
    ref = CandidateRef.model_validate(saved['candidate'])
    data = candidates.execution_state(ref)
    env_key = 'candidate-environment/' + ref.id
    env = engine.store.checkpoint_get_db(db, rid, env_key, {})
    if env.get('status') != 'completed' or env.get('plan_hash') != digest(plan.model_dump()) or env.get('final_seal') != ref.seal:
        raise StateConflict('Historical report result lost its completed same-candidate environment')
    raw = env['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    commands = engine._task_commands(rid, task, Path(ref.source), plan)
    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
    with execution_scope(binding, candidates):
        if not reusable(commands, [CheckResult.model_validate(c) for c in saved['checks']], Path(ref.source), environment, engine.artifacts).allowed:
            raise StateConflict('Historical report result formal evidence is no longer current')
        with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
            if tree_hash(Path(ref.source)) != saved['source_hash']:
                raise StateConflict('Historical report result source changed')
        operation_identity = engine._verification_operation(rid, commands, Path(ref.source), environment, task)
    formal = engine.artifacts.json(data['gates']['formal_checks'])
    reviewed = engine.artifacts.json(data['gates']['implementation_review'])
    checked = engine.artifacts.json(formal['evidence'][0])
    invocation = engine.artifacts.json(reviewed['evidence'][0])
    operation = 'develop/task/' + task.id + '/candidate-review/' + digest([ref.seal, saved.get('observation_id'), saved.get('recovery_permit')])
    authority_key = 'authority/reviews/' + digest(saved['review'])
    authority = engine.store.checkpoint_get_db(db, rid, authority_key) or {}
    if (formal.get('seal') != ref.seal or reviewed.get('seal') != ref.seal or checked.get('checks') != saved['checks']
            or checked.get('binding') != binding.model_dump() or invocation.get('result') != saved['review']
            or engine.store.checkpoint_get_db(db, rid, 'invocation/' + operation) != invocation
            or saved['review'].get('approved') is not True or authority.get('operation') != operation
            or authority.get('review') != saved['review'] or authority.get('basis', {}).get('source_identity') != engine.authority.identity(rid)):
        raise StateConflict('Historical report result lost its exact checks and independent acceptance')
    validate_review(saved['review'], authority['basis'])
    proof_key = saved['legacy_report_author'] + '/review/' + ref.seal['hash']
    proof_ref = engine.store.checkpoint_get_db(db, rid, proof_key)
    if not proof_ref or engine.artifacts.json(proof_ref) != {
            'operation': operation, 'candidate': ref.model_dump(), 'invocation': invocation, 'authority': authority}:
        raise StateConflict('Historical report result lost its validated independent review producer')
    producer_key = 'candidate-verification/' + digest([binding.model_dump(), operation_identity])
    producer = engine.store.checkpoint_get_db(db, rid, producer_key)
    expected = {'version': 1, 'status': 'completed', 'binding': binding.model_dump(), 'checks': saved['checks']}
    if producer != expected or [Command.model_validate(c) for c in producer['binding']['commands']] != commands:
        raise StateConflict('Historical report result lost its exact formal producer key/envelope')
    return {env_key: env, 'invocation/' + operation: invocation, authority_key: authority,
            proof_key: proof_ref, producer_key: producer}


def complete_success(engine, rid, task, plan, saved, state):
    """Publish only this accepted native candidate under the frozen old input."""
    from .candidate_workspace import CandidateRef
    from .review_evidence import ReviewEvidence, consumer_key
    current = engine.store.get(rid, 'develop/task/' + task.id)
    record = require_consumer(engine, rid, current)
    ref = CandidateRef.model_validate(saved['candidate'])
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_consumer(engine, rid, current, db=db)
        producers = require_result(engine, rid, task, plan, current, db)
        data = engine.authoring.candidates.record(ref)
        if (saved != {**current, 'phase': 'accepted', 'commit': saved.get('commit')}
                or data.get('commit') != saved.get('commit') or not data.get('acceptance')):
            raise StateConflict('Historical report success is not its exact privately accepted candidate')
    key = saved['legacy_report_author']
    terminal = {'version': 1, 'consumer': saved, 'state': {**state, 'implementation': 'accepted', 'evidence': 'valid'},
        'candidate': data, 'producers': producers}
    guards = {key: record, 'develop/task/' + task.id: current, 'task_state/' + task.id: record['state'], **producers,
              key + '/result': None}
    # The ordinary transaction still checks original raw wires/source via require_consumer.
    from contextlib import contextmanager
    @contextmanager
    def publication():
        token = _publication.set((engine, rid, task, plan))
        try:
            yield
        finally:
            _publication.reset(token)
    with publication():
        ReviewEvidence(engine.store).complete(rid, consumer_key(task), saved['checks'],
            updates={'develop/task/' + task.id: saved, 'task_state/' + task.id: terminal['state'], key + '/result': terminal},
            guards=guards, authority_sources=record['input']['inputs']['authority'], origin_state=record['origin_state'],
            source_candidate=ref.model_dump())
    engine._task_progress(rid, task, saved, checked=True, approved=True)
    return saved['commit']


def validate_publication(store, db, rid, updates):
    from .candidate_workspace import CandidateRef, CandidateWorkspace
    for name, saved in updates.items():
        if not name.startswith('develop/task/') or not isinstance(saved, dict):
            continue
        if not require_task_binding(_publication.get()[0] if _publication.get() else _engine(CandidateWorkspace(store, None)), rid, saved):
            continue
        active = _publication.get()
        if active is None or active[0].store.root != store.root or active[1] != rid:
            raise StateConflict('Historical report result needs its typed terminal publication')
        engine, _, task, plan = active
        current = store.checkpoint_get_db(db, rid, name)
        record = require_consumer(engine, rid, current, db=db)
        producers = require_result(engine, rid, task, plan, current, db)
        key = saved['legacy_report_author']
        expected = {'version': 1, 'consumer': saved,
            'state': {**record['state'], 'implementation': 'accepted', 'evidence': 'valid'},
            'candidate': engine.authoring.candidates.record(CandidateRef.model_validate(saved['candidate'])),
            'producers': producers}
        if (saved != {**current, 'phase': 'accepted', 'commit': expected['candidate'].get('commit')}
                or not expected['candidate'].get('acceptance') or updates.get(key + '/result') != expected
                or updates.get('task_state/' + task.id) != expected['state']):
            raise StateConflict('Historical report terminal write set changed')


def require_completed(engine, rid, task, plan, saved):
    from .candidate_workspace import CandidateRef
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        record = require_consumer(engine, rid, saved, db=db)
        terminal = engine.store.checkpoint_get_db(db, rid, saved['legacy_report_author'] + '/result')
        if (not terminal or terminal['consumer'] != saved or terminal['candidate'] != engine.authoring.candidates.record(CandidateRef.model_validate(saved['candidate']))
                or terminal['producers'] != require_result(engine, rid, task, plan, saved, db)):
            raise StateConflict('Historical report completed result changed')
        if record['spec']['task'] != task.id:
            raise StateConflict('Historical report result belongs to another task')
    # The consumer may have committed before its success measurement. Reconcile
    # this fixed token under Convergence's full typed CAS, without executing work.
    engine._task_progress(rid, task, saved, checked=True, approved=True)
    return saved['commit']


def origin_state(engine, rid, input_record, db):
    from copy import deepcopy
    inputs = input_record['inputs']
    origins = deepcopy(inputs['origins'])
    task = inputs['task']
    origin = task.get('origin_id') or task['id']
    token = ['implementation', origin, origins['budgets'][origin]['round']]
    observation = engine.store.checkpoint_get_db(db, rid, 'automation/observations/' + origin + '/' + digest(token))
    if observation is None:
        current = engine.store.checkpoint_get_db(db, rid, 'develop/task/' + task['id'], {})
        if current.get('legacy_report_author') and engine.store.checkpoint_get_db(db, rid, current['legacy_report_author'] + '/failure-result'):
            raise StateConflict('Historical report failure lost its atomic progress receipt')
        return origins
    consumer = engine.store.checkpoint_get_db(db, rid, 'develop/task/' + task['id'], {})
    key = consumer.get('legacy_report_author')
    terminal = (engine.store.checkpoint_get_db(db, rid, key + '/result')
                or engine.store.checkpoint_get_db(db, rid, key + '/failure-result')) if key else None
    before = origins['budgets'][origin]
    failed = bool(terminal and terminal.get('input'))
    if failed and observation != terminal.get('progress'):
        raise StateConflict('Historical report failure lost its atomic progress receipt')
    expected_context = ({'legacy_report_failure': key, 'failure': digest(terminal['input'])} if failed
                        else {'legacy_report_author': key, 'consumer': consumer})
    if (not terminal or terminal.get('consumer') != consumer or observation.get('token') != token
            or observation.get('budget_before') != before or observation.get('approved') is not (not failed)
            or observation.get('context') != expected_context
            or observation.get('budget_after') != {**before, 'stalled': observation.get('state', {}).get('stalled', 0)}
            or engine.store.checkpoint_get_db(db, rid, 'automation/progress/' + origin) != observation.get('state')):
        raise StateConflict('Historical report progress lacks its exact budget/consumer postimage')
    origins['budgets'][origin] = observation['budget_after']
    return origins


def validate_progress(store, db, rid, context, approved):
    consumer = (context or {}).get('consumer', {})
    key = (context or {}).get('legacy_report_author')
    if not key:
        return
    from .candidate_workspace import CandidateWorkspace
    engine = _engine(CandidateWorkspace(store, None))
    if not approved or context != {'legacy_report_author': key, 'consumer': consumer}:
        raise StateConflict('Historical report progress needs its exact successful terminal consumer')
    require_consumer(engine, rid, consumer, db=db)


def retain_review(engine, rid, saved, ref, operation, request, result):
    from .candidate_generator_review import require_invocation
    from .candidate_workspace import WorkspaceAccess
    access = WorkspaceAccess(mode='read_only', purpose='implementation_review', candidate=ref, input_seal=ref.seal)
    check = {'input': {'operation': operation, 'request': request}}
    invocation, authority = require_invocation(engine, rid, check, access)
    if invocation.get('result') != result.model_dump():
        raise StateConflict('Historical report review result differs from its exact independent invocation')
    key = saved['legacy_report_author'] + '/review/' + ref.seal['hash']
    body = {'operation': operation, 'candidate': ref.model_dump(), 'invocation': invocation, 'authority': authority}
    proof = engine.artifacts.put(body, 'legacy_report_review_producer')
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_consumer(engine, rid, saved, db=db)
        old = engine.store.checkpoint_get_db(db, rid, key)
        if (old is not None and old != proof
                or engine.store.checkpoint_get_db(db, rid, 'invocation/' + operation) != invocation
                or engine.store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(result.model_dump())) != authority):
            raise StateConflict('Historical report review changed before its independent producer publication')
        engine.store._put(db, rid, key, proof)
    return proof


def require_task_binding(engine, rid, saved):
    """A deleted consumer marker cannot turn this initialization into ordinary work."""
    initialization = saved.get('baseline_initialization', {})
    if saved.get('candidate'):
        from .candidate_workspace import CandidateRef
        ref = CandidateRef.model_validate(saved['candidate'])
        # Discovery may precede the environment consumer's seal reconciliation.
        # Follow only its already completed contiguous controller derivations;
        # the original consumer and its wire remain the environment gate's input.
        candidates = engine.authoring.candidates
        current = candidates.store.get(ref.run, candidates._key(ref.id), {})
        if current.get('ref') is not None and CandidateRef.model_validate(current['ref']) != ref:
            ref = candidates.derived_ref(ref)
        # An unchanged reference can describe an independently archived failed
        # generator scene. Its own owner, not discovery, validates that scene.
        data = candidates.record(ref)
        if data.get('initialization'):
            initialization = {**engine.artifacts.json(data['initialization']), 'receipt': data['initialization']}
    if initialization.get('kind') == 'legacy_report_initialization':
        if saved.get('legacy_report_author') != 'legacy-report-author/' + initialization['receipt']['hash']:
            raise StateConflict('Historical report task lost its immutable initialization owner')
        return True
    if saved.get('legacy_report_author'):
        raise StateConflict('Historical report task lost its typed initialization')
    return False


def require_candidate_acceptance(candidates, ref, data):
    from .models import TaskSpec
    engine = _engine(candidates)
    initialization = candidates.artifacts.json(data['initialization'])
    key = 'legacy-report-author/' + data['initialization']['hash']
    task = TaskSpec.model_validate(candidates.store.get(ref.run, key, {})['input']['inputs']['task'])
    current = candidates.store.get(ref.run, 'develop/task/' + task.id, {})
    if current.get('legacy_report_author') != key or current.get('candidate') != ref.model_dump():
        raise StateConflict('Historical report candidate has no exact task consumer owner')
    if initialization.get('kind') != 'legacy_report_initialization':
        raise StateConflict('Historical report candidate initialization changed')
    require_consumer(engine, ref.run, current)
