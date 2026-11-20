"""Reserve one separately permitted successor after an entire delivery batch refusal."""
from contextlib import nullcontext
from contextvars import ContextVar
from pathlib import Path

from .candidate_delivery_refusal import require_authorized
from .candidate_task_handoff import snapshot
from .candidate_workspace import CandidateRef, CandidateSpec
from .faults import ResourceBoundary, StateConflict
from .util import digest
from .workspace import tree_hash

_execution = ContextVar("delivery_scope_successor_execution", default=None)


def require_parent(candidates, repair):
    """Reuse the original accepted parent and exact completed merge, never F."""
    parent = CandidateRef.model_validate(repair['parent'])
    data = candidates.execution_state(parent)
    candidates.verify_seal(parent, parent.seal)
    if not data.get('acceptance') or not data.get('commit'):
        raise StateConflict('Delivery scope successor lost its accepted parent')
    merge = repair.get('merge')
    if merge is None:
        if data['commit'] != repair['base']:
            raise StateConflict('Delivery scope successor parent is not its true accepted baseline')
    else:
        if merge.get('ancestry', {}).get('kind') != 'accepted_delivery_common_ancestor':
            raise StateConflict('Delivery scope successor lacks its original accepted delivery merge')
        candidates.require_initialization(CandidateSpec.model_validate(repair['spec']),
            repair['base'], parent, merge)
        failed = candidates.record(CandidateRef.model_validate(repair['candidate']))
        if failed.get('initialization') != merge['receipt'] or failed.get('parent') != parent.model_dump():
            raise StateConflict('Delivery scope successor merge differs from the refused source initialization')
    return parent


def reserve(service, rid, owner_key, owner, repair_key, repair, authorization_key, authorization):
    engine, store = service.engine, service.store
    key = repair_key + '/scope-successor/' + digest(authorization['permit'])
    existing = store.get(rid, key)
    if existing is not None:
        require_reserved(service, rid, key, existing)
        return key, existing
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        value = require_authorized(service, rid, authorization_key, authorization, repair_key, repair, db)
        before = store.checkpoint_get_db(db, rid, 'rounds/delivery')
        if (store.checkpoint_get_db(db, rid, owner_key) != owner or owner.get('repair') != repair_key
                or before != repair['reserved_budget']):
            raise StateConflict('Delivery scope successor lost its original owner/budget before reservation')
    if (value['guards']['delivery/journal'].get('publication_started')
            and before['round'] >= engine.config.load().execution.max_rounds):
        raise ResourceBoundary('Published delivery repair budget exhausted', action='Review the retained failure and explicitly authorize the existing delivery budget.',
            condition='The configured delivery repair budget permits another scoped author attempt.', phase='runtime')
    after = {**before, 'round': before['round'] + 1}
    parent = require_parent(service.candidates, repair)
    # The rejected author batch is retained in full. It grants no admitted changes
    # to the next candidate; the new permission starts from the verified accepted
    # parent and carries the rejected source as independent diagnostic evidence.
    contracts = {**repair['spec']['contracts'], 'permit': digest(authorization['permit_record']),
                 'delivery_scope_successor': key, 'scope_refusal': digest(repair['scope_refusal'])}
    spec = CandidateSpec.model_validate({**repair['spec'], 'operation': 'delivery-repair/' + str(after['round']),
        'generation': after['round'], 'permits': [authorization['permit']], 'contracts': contracts})
    request = {**repair['request'], 'feedback': {**authorization['feedback'],
        'prior_failure': repair['request'].get('feedback'),
        'controller_instruction': 'The previous complete author batch was refused for scope. Preserve the retained failure; '
            'edit only this independently authorized candidate within allowed_paths. Never weaken tests or acceptance.'}}
    target_name = 'delivery-scope-successor-' + digest(key)[:16]
    # allocate is the existing controller Git worktree allocator. No author can
    # run through this reservation while the target is still being prepared.
    preparing = {'version': 1, 'phase': 'preparing', 'authorization': authorization_key,
        'authorization_record': authorization, 'previous_owner': owner, 'owner_key': owner_key,
        'previous_repair_key': repair_key, 'previous_repair': repair, 'before': before, 'after': after,
        'parent': parent.model_dump(), 'spec': spec.model_dump(), 'target_name': target_name}
    preparation_key = key + '/preparation'
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_authorized(service, rid, authorization_key, authorization, repair_key, repair, db)
        require_parent(service.candidates, repair)
        if (store.checkpoint_get_db(db, rid, owner_key) != owner or store.checkpoint_get_db(db, rid, preparation_key) is not None):
            raise StateConflict('Delivery scope successor preparation is occupied or unknown; no second allocation')
        store._put(db, rid, preparation_key, preparing)
    target = engine.workspaces.allocate(rid, target_name, repair['base'])
    engine.resources.register(target, 'worktree', rid)
    target_scene = snapshot(engine, target, repair['base'])
    successor = {**repair, 'phase': 'reserved', 'spec': spec.model_dump(), 'base': repair['base'],
        'baseline_hash': tree_hash(target),
        'integration': str(target), 'request': request, 'permit': authorization['permit'],
        'permit_record': authorization['permit_record'], 'reserved_budget': after,
        'scope_successor': key + '/input',
        'review_operation': repair['review_operation'] + '/scope-successor/' + str(after['round'])}
    for name in ('candidate', 'metadata', 'scope_refusal', 'precheck_error'):
        successor.pop(name, None)
    new_owner = {**owner, 'repair': key}
    inputs = {**preparing, 'target_scene': target_scene, 'consumer': successor, 'owner': new_owner}
    intent = service.artifacts.put(inputs, 'delivery_scope_successor_reservation')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_authorized(service, rid, authorization_key, authorization, repair_key, repair, db)
        require_parent(service.candidates, repair)
        if (store.checkpoint_get_db(db, rid, preparation_key) != preparing
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, owner_key) != owner or snapshot(engine, target, repair['base']) != target_scene):
            raise StateConflict('Delivery scope successor target/owner changed before author reservation')
        store._put(db, rid, authorization_key + '/successor', {'key': key, 'input': intent, 'target_scene': target_scene})
        store._put(db, rid, key + '/input', intent)
        store._put(db, rid, key, successor)
        store._put(db, rid, owner_key, new_owner)
        store._put(db, rid, 'rounds/delivery', after)
        store._put(db, rid, preparation_key, {**preparing, 'phase': 'reserved', 'input': intent})
    return key, successor


def require_reserved(service, rid, key, record, *, db=None):
    from .candidate_delivery_refusal import require_source
    store, engine = service.store, service.engine
    ref = store.get(rid, key + '/input')
    if record.get('scope_successor') != key + '/input' or not ref:
        raise StateConflict('Delivery scope successor reservation lost its input owner')
    inputs = service.artifacts.json(ref)
    value = service.artifacts.json(inputs['previous_repair']['scope_refusal'])
    previous = inputs['previous_repair']
    expected_key = inputs['previous_repair_key'] + '/scope-successor/' + digest(inputs['authorization_record']['permit'])
    after = {**previous['reserved_budget'], 'round': previous['reserved_budget']['round'] + 1}
    expected_spec = {**previous['spec'], 'operation': 'delivery-repair/' + str(after['round']),
        'generation': after['round'], 'permits': [inputs['authorization_record']['permit']],
        'contracts': {**previous['spec']['contracts'], 'permit': digest(inputs['authorization_record']['permit_record']),
            'delivery_scope_successor': key, 'scope_refusal': digest(previous['scope_refusal'])}}
    if (key != expected_key or record['spec'] != expected_spec or record.get('parent') != previous['parent']
            or inputs['before'] != previous['reserved_budget'] or inputs['after'] != after
            or inputs['owner'] != {**inputs['previous_owner'], 'repair': key}
            or value['guards'].get(inputs['owner_key']) != inputs['previous_owner']
            or Path(record['integration']) != store.root / 'worktrees' / rid / ('delivery-scope-successor-' + digest(key)[:16])):
        raise StateConflict('Delivery scope successor reservation differs from its exact original scope/parent/round')
    with (store.connect() if db is None else nullcontext(db)) as db:
        if db.in_transaction is False:
            db.execute('BEGIN IMMEDIATE')
        def get(name):
            return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
        from .review_authority import source_identity
        authorization = inputs['authorization_record']
        expected_authorization_input = {
            'refusal': inputs['previous_repair']['scope_refusal'], 'repair_key': inputs['previous_repair_key'],
            'repair': inputs['previous_repair'], 'authority': inputs['previous_repair']['authority_sources'],
            'origin_state': inputs['previous_repair']['origin_state'], 'budget': inputs['before']}
        if (get(key + '/input') != ref or service.artifacts.json(ref) != inputs
                or get(inputs['authorization'] + '/input') != authorization['inputs']
                or service.artifacts.json(authorization['inputs']) != expected_authorization_input
                or get(inputs['previous_repair_key'] + '/scope-refusal') != inputs['previous_repair']['scope_refusal']
                or service.artifacts.json(inputs['previous_repair']['scope_refusal']) != value
                or digest(get('provider_research')) != inputs['previous_repair']['research']
                or get('verify/candidate') != record.get('publication_binding', inputs['previous_repair'].get('previous_verification_binding'))
                or get(inputs['authorization'] + '/successor') != {'key': key, 'input': ref, 'target_scene': inputs['target_scene']}
                or get(key) != record or get(inputs['owner_key']) != inputs['owner']
                or get(inputs['previous_repair_key']) != inputs['previous_repair']
                or get(inputs['authorization']) != inputs['authorization_record']
                or get('rounds/delivery') != inputs['after'] or inputs['after'] != {**inputs['before'], 'round': inputs['before']['round'] + 1}
                or source_identity(get) != record['authority_sources'] or store.task_origin_state(rid) != record['origin_state']):
            raise StateConflict('Delivery scope successor reservation source/owner/budget changed')
        expected_permit = inputs['authorization_record']['permit_record']
        expected_cycle = inputs['authorization_record']['cycle']
        if record.get('phase') == 'published':
            outcome = {'status': 'verified', 'commit': record['commit'],
                'source_hash': record['publication_binding']['source_hash'], 'evidence': key}
            expected_permit = {**expected_permit, 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}
            expected_cycle = {**expected_cycle, 'phase': 'completed', 'outcomes': outcome}
        if (get(record['permit']) != expected_permit
                or get(inputs['authorization_record']['cycle_key']) != expected_cycle
                or get('recovery/delivery-action') != record['permit']
                or get(inputs['authorization'] + '/issued') != inputs['authorization_record']['issued']):
            raise StateConflict('Delivery scope successor reservation permit/cycle producer changed')
        from .candidate_final import CandidateFinal
        prior = CandidateFinal(engine, key=inputs['previous_repair_key'])
        if require_source(prior, rid, inputs['previous_repair'])[1] != value['candidate_record']:
            raise StateConflict('Delivery scope successor original failed source changed')
        outcome = {'status': 'rejected', 'reason_code': 'candidate_scope', 'candidate': value['candidate'],
                   'evidence': inputs['previous_repair']['scope_refusal']}
        if (get(value['permit']) != {**value['permit_record'], 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}
                or get(value['cycle_key']) != {**value['cycle'], 'phase': 'completed', 'outcomes': outcome}
                ):
            raise StateConflict('Delivery scope successor original terminal changed')
        require_parent(service.candidates, previous)
        validate_consumer(service, rid, key, record, inputs, db)
        target = Path(record['integration'])
        if record.get('candidate'):
            current = service.candidates.derived_ref(CandidateRef.model_validate(record['candidate']))
            candidate_data = service.candidates.record(current)
            handoff = candidate_data.get('handoff_receipt')
        else:
            handoff = None
        intent = candidate_data.get('handoff_intent') if record.get('candidate') else None
        known_git_after = bool(intent and candidate_data.get('commit')
            and intent.get('target') == str(target) and intent.get('before') == record['base']
            and intent.get('commit') == candidate_data['commit'] and intent.get('seal') == current.seal
            and intent.get('acceptance') == candidate_data.get('acceptance'))
        if (handoff and handoff.get('status') == 'completed') or known_git_after:
            from .workspace import WorkspaceManager, git
            seal = service.candidates.verify_seal(current, current.seal)
            if git(target, 'rev-parse', 'HEAD') != candidate_data['commit']:
                if handoff:
                    raise StateConflict('Delivery scope successor completed handoff HEAD changed')
                if snapshot(engine, target, record['base']) != inputs['target_scene']:
                    raise StateConflict('Delivery scope successor prepared handoff lost its original target')
                return inputs
            WorkspaceManager.verify_stage_checkout(target, handoff or intent, seal)
            after_scene = snapshot(engine, target, candidate_data['commit'])
            if (after_scene['root'] != inputs['target_scene']['root']
                    or after_scene['marker'] != inputs['target_scene']['marker']
                    or after_scene['marker_hash'] != inputs['target_scene']['marker_hash']):
                raise StateConflict('Delivery scope successor handoff replaced its original target identity')
        elif snapshot(engine, target, record['base']) != inputs['target_scene']:
            raise StateConflict('Delivery scope successor target changed before its own handoff')
    return inputs


def _service(candidates):
    from types import SimpleNamespace

    from .config import ConfigStore
    from .recovery_policy import RecoveryPolicy
    from .workflow_authority import WorkflowAuthority
    from .workspace import WorkspaceManager
    engine = SimpleNamespace(store=candidates.store, project=candidates.store.root.parent,
        authoring=SimpleNamespace(candidates=candidates), artifacts=candidates.artifacts,
        config=ConfigStore(candidates.store.root.parent))
    engine.workspaces = WorkspaceManager(engine.project)
    engine.authority = WorkflowAuthority(engine)
    engine.recovery_policy = RecoveryPolicy(engine)
    return SimpleNamespace(engine=engine, store=candidates.store, candidates=candidates, artifacts=candidates.artifacts)


def begin_writer(candidates, ref, attempt):
    from .authoring import author_context
    from .candidate_workspace import WorkspaceAccess
    from .util import identifier
    service = _service(candidates)
    store, rid = candidates.store, ref.run
    data = candidates.record(ref)
    key = candidates.artifacts.json(ref.baseline).get('contracts', {}).get('delivery_scope_successor')
    if not key or data['spec']['contracts'].get('delivery_scope_successor') != key:
        raise StateConflict('Delivery scope successor lost its immutable writer owner')
    consumer = store.get(rid, key, {})
    inputs = require_reserved(service, rid, key, consumer)
    spec = CandidateSpec.model_validate(data['spec'])
    journal_key = 'authoring/' + digest([spec.operation, spec.generation])
    journal = store.get(rid, journal_key)
    context = author_context(spec, consumer['request'])
    wanted = [spec.model_dump(), consumer['base'], context, consumer['parent']]
    initialization = inputs['consumer'].get('merge', {}).get('receipt')
    if initialization is not None:
        wanted.append(initialization)
    if data.get('skill_binding'):
        edit = candidates.artifacts.json(data['skill_binding']).get('edit_authority')
        if edit:
            wanted.append(edit)
    expected = {'version': 1, 'request': digest(wanted), 'candidate': ref.model_dump(),
        'context': context, 'attempt': attempt, 'status': 'prepared',
        **({'initialization': initialization} if initialization is not None else {})}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_reserved(service, rid, key, consumer, db=db)
        if (data['status'] != 'PREPARED' or data.get('writer') or data['spec'] != inputs['spec']
                or data.get('parent') != inputs['parent'] or data.get('initialization') != initialization
                or journal != expected or store.checkpoint_get_db(db, rid, journal_key) != journal
                or store.checkpoint_get_db(db, rid, candidates._key(ref.id)) != data
                or store.checkpoint_get_db(db, rid, key + '/writer') is not None):
            raise StateConflict('Delivery scope successor writer lost its unique owner/source/producer')
        candidates.verify_seal(ref, ref.seal)
        lease = identifier('writer')
        access = WorkspaceAccess(mode='candidate_write', purpose=spec.purpose, candidate=ref, lease=lease, input_seal=ref.seal)
        updated = {**data, 'status': 'WRITING', 'writer': {'lease': lease, 'attempt': attempt,
            'status': 'reserved', 'scope_successor': key}}
        producer = {'version': 1, 'phase': 'lease_reserved', 'candidate': ref.model_dump(),
            'candidate_record': updated, 'consumer': consumer, 'access': access.model_dump(),
            'journal_key': journal_key, 'journal': journal, 'input': store.checkpoint_get_db(db, rid, key + '/input')}
        store._put(db, rid, key + '/writer', producer)
        store._put(db, rid, candidates._key(ref.id), updated)
    return access


def writer_record(candidates, access, db, phases):
    store, rid = candidates.store, access.candidate.run
    data = candidates.record(access.candidate)
    key = candidates.artifacts.json(access.candidate.baseline).get('contracts', {}).get('delivery_scope_successor')
    marker = data.get('writer', {}).get('scope_successor')
    if not key and not marker:
        return None
    if not key or marker != key or data['spec']['contracts'].get('delivery_scope_successor') != key:
        raise StateConflict('Delivery scope writer lost its required typed owner marker')
    saved = store.checkpoint_get_db(db, rid, key + '/writer', {})
    if (not saved or saved.get('phase') not in phases or saved.get('access') != access.model_dump()
            or saved.get('candidate_record') != data
            or store.checkpoint_get_db(db, rid, saved['journal_key']) != {
                **saved['journal'], 'status': 'dispatched', 'access': access.model_dump()}):
        raise StateConflict('Delivery scope writer lifecycle/reservation changed before dispatch')
    require_reserved(_service(candidates), rid, key, saved['consumer'], db=db)
    candidates.verify_seal(access.candidate, access.input_seal)
    return key, saved


def reserve_author_call(candidates, access, operation):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'lease_reserved'})
        if selected is None:
            raise StateConflict('Delivery scope logical call has no typed reservation')
        key, row = selected
        spec = row['candidate_record']['spec']
        if operation != spec['operation'] + '/workspace/' + str(spec['generation']):
            raise StateConflict('Delivery scope logical call belongs to another attempt')
        candidates.store._put(db, access.candidate.run, key + '/writer', {**row, 'phase': 'call_reserved', 'operation': operation})


def reserve_native_call(candidates, access, operation, native_key, native):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'call_reserved'})
        if selected is None:
            raise StateConflict('Delivery scope native call has no typed reservation')
        key, row = selected
        if row.get('operation') != operation or candidates.store.checkpoint_get_db(db, access.candidate.run, native_key) is not None:
            raise StateConflict('Delivery scope native call was already reserved or changed')
        candidates.store._put(db, access.candidate.run, native_key, native)
        candidates.store._put(db, access.candidate.run, key + '/writer', {**row, 'phase': 'native_reserved',
            'native_key': native_key, 'native': native})


def require_native_call(candidates, access, operation):
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        selected = writer_record(candidates, access, db, {'native_reserved'})
        if selected is None:
            return
        _, row = selected
        if row.get('operation') != operation or candidates.store.checkpoint_get_db(db, access.candidate.run, row['native_key']) != row['native']:
            raise StateConflict('Delivery scope native call changed before spawn')


def validate_consumer(service, rid, key, record, inputs, db):
    """Keep original request/spec fixed; admit only this native journal's source."""
    if record == inputs['consumer']:
        return
    store, candidates = service.store, service.candidates
    immutable = set(inputs['consumer']) - {'phase'}
    if any(record.get(name) != inputs['consumer'][name] for name in immutable):
        raise StateConflict('Delivery scope successor changed its original author/permission input')
    allowed = set(inputs['consumer']) | {'candidate', 'metadata', 'static', 'environment_completion', 'exports',
                                        'final', 'commit', 'publication_binding'}
    if set(record) - allowed or record.get('phase') not in {'sealed', 'published'}:
        raise StateConflict('Delivery scope successor has an unsupported consumer postimage')
    journal_key = 'authoring/' + digest([record['spec']['operation'], record['spec']['generation']])
    journal = store.checkpoint_get_db(db, rid, journal_key, {})
    if journal.get('status') != 'sealed' or not journal.get('candidate') or journal.get('context', {}).get('feedback') != record['request'].get('feedback'):
        raise StateConflict('Delivery scope successor has no completed original author journal')
    author = CandidateRef.model_validate(journal['candidate'])
    current = candidates.derived_ref(author)
    data = candidates.record(current)
    writer = store.checkpoint_get_db(db, rid, key + '/writer', {})
    if (data['spec'] != record['spec'] or data.get('parent') != inputs['parent']
            or data.get('author_seal') != author.seal or data.get('writer', {}).get('status') != 'cleaned'
            or writer.get('candidate') != current.model_copy(update={'seal': data['input_seal']}).model_dump()
            or writer.get('candidate_record', {}).get('writer', {}).get('attempt') != journal.get('attempt')
            or data.get('writer', {}).get('lease') != writer.get('access', {}).get('lease')
            or record['candidate'].get('id') != current.id or record['candidate'].get('source') != current.source
            or record['candidate'].get('seal') not in data['seals']):
        raise StateConflict('Delivery scope successor changed its unique author source or cleanup')
    candidates.verify_seal(current, current.seal)
    expected_metadata = {name: item for name, item in journal['metadata'].items() if name != 'document_refs'}
    if 'output_protocol' in record['metadata']:
        expected_metadata['output_protocol'] = 'workspace-files-v1'
    if {name: item for name, item in record['metadata'].items() if name != 'document_refs'} != expected_metadata:
        raise StateConflict('Delivery scope successor metadata differs from its native response')
    documents = record['metadata'].get('document_refs', [])
    if documents and documents != [candidates.document(current, 'README.md').model_dump()]:
        raise StateConflict('Delivery scope successor document reference differs from its final source')
    if data.get('acceptance'):
        candidates.execution_state(current)
        checked = service.artifacts.json(data['gates']['formal_checks'])
        reviewed = service.artifacts.json(data['gates']['final_review'])
        checks = service.artifacts.json(checked['evidence'][0])
        review = service.artifacts.json(reviewed['evidence'][0])
        final = record.get('final', {})
        if (checks.get('checks') != final.get('checks') or review.get('result') != final.get('review')
                or store.checkpoint_get_db(db, rid, 'invocation/' + record['review_operation']) != review
                or checked.get('seal') != current.seal or reviewed.get('seal') != current.seal):
            raise StateConflict('Delivery scope successor lost its exact accepted checks/final-review producers')
        require_formal_evidence(service, rid, record, current, data, checks, review, db)
        if record.get('phase') == 'published':
            binding = record['publication_binding']
            if (binding.get('candidate') != current.model_dump() or binding.get('acceptance') != data['acceptance']
                    or binding.get('commit') != data.get('commit') or record.get('commit') != data.get('commit')
                    or binding.get('handoff') != data.get('handoff_receipt')):
                raise StateConflict('Published delivery scope successor differs from its accepted Git handoff')


async def execute(service, rid, journal, owner_key, owner, key, record, plan):
    from .candidate_final import CandidateFinal
    from .models import parse_intake
    inputs = require_reserved(service, rid, key, record)
    engine, store = service.engine, service.store
    class SuccessorFinal(CandidateFinal):
        def require_inputs(self, run, integration, pending):
            current = self.store.get(run, self.key)
            require_reserved(service, run, self.key, current)
            if current.get('candidate'):
                ref = self.candidates.derived_ref(CandidateRef.model_validate(current['candidate']))
                data = self.candidates.record(ref)
                intent = data.get('handoff_intent')
                if intent and not data.get('handoff_receipt'):
                    from .workspace import git
                    if git(integration, 'rev-parse', 'HEAD') == data.get('commit'):
                        # require_reserved already proved the entire fixed Git
                        # afterimage and original root. Reconcile the ordinary
                        # receipt without another merge before the base check.
                        self.engine.workspaces.handoff_candidate(self.candidates, ref, integration)
            super().require_inputs(run, integration, pending)
        def consumer_guards(self, run, pending):
            return frozen_guards(service, run, self.key, pending)
    permit = store.get(rid, record['permit'])
    guards = {**frozen_guards(service, rid, key, record), owner_key: owner,
        'delivery/journal': journal, record['permit']: permit,
        inputs['authorization_record']['cycle_key']: store.get(rid, inputs['authorization_record']['cycle_key'])}
    token = _execution.set((service, rid))
    try:
        return await SuccessorFinal(engine, key=key).execute(rid, Path(record['integration']), plan,
            {**record['final_context'], 'delivery_repair': {'scope': record['spec']['allowed_paths'], 'feedback': record['request']['feedback']}},
            parse_intake(store.get(rid, 'clarify')), store.get(rid, 'clarify'), plan.mode == 'verification_only',
            deliver=False, publication_guards=guards, action_permit=record['permit'])
    finally:
        _execution.reset(token)


def frozen_guards(service, rid, key, record):
    inputs = require_reserved(service, rid, key, record)
    return {key + '/input': service.store.get(rid, key + '/input'),
        inputs['authorization']: inputs['authorization_record'],
        inputs['authorization'] + '/input': inputs['authorization_record']['inputs'],
        inputs['authorization'] + '/issued': inputs['authorization_record']['issued'],
        inputs['authorization'] + '/successor': {'key': key, 'input': service.store.get(rid, key + '/input'), 'target_scene': inputs['target_scene']},
        inputs['previous_repair_key']: inputs['previous_repair'],
        inputs['previous_repair_key'] + '/scope-refusal': inputs['previous_repair']['scope_refusal'],
        'rounds/delivery': inputs['after']}


def validate_publication(store, db, rid, updates):
    for key, pending in updates.items():
        if not isinstance(pending, dict) or not pending.get('scope_successor'):
            continue
        active = _execution.get()
        if active is None or active[1] != rid or active[0].store.root != store.root:
            raise StateConflict('Delivery scope successor publication has no bound controller episode')
        service = active[0]
        current = store.checkpoint_get_db(db, rid, key)
        inputs = require_reserved(service, rid, key, current, db=db)
        if (pending.get('phase') != 'published' or pending.get('spec') != current['spec']
                or pending.get('candidate') != current['candidate']):
            raise StateConflict('Delivery scope successor terminal consumer lost its current source')
        validate_consumer(service, rid, key, pending, inputs, db)
        outcome = {'status': 'verified', 'commit': pending['commit'],
            'source_hash': pending['publication_binding']['source_hash'], 'evidence': key}
        permit = inputs['authorization_record']['permit_record']
        cycle = inputs['authorization_record']['cycle']
        expected_permit = {**permit, 'phase': 'completed', 'outcome': outcome, 'outcome_hash': digest(outcome)}
        expected_cycle = {**cycle, 'phase': 'completed', 'outcomes': outcome}
        if current.get('phase') == 'published':
            if pending != current:
                raise StateConflict('Completed delivery scope successor cannot publish a replacement consumer')
            supplied_permit = updates.get(current['permit'], store.checkpoint_get_db(db, rid, current['permit']))
            supplied_cycle = updates.get(inputs['authorization_record']['cycle_key'], store.checkpoint_get_db(db, rid, inputs['authorization_record']['cycle_key']))
        else:
            supplied_permit = updates.get(current['permit'])
            supplied_cycle = updates.get(inputs['authorization_record']['cycle_key'])
        if supplied_permit != expected_permit or supplied_cycle != expected_cycle:
            raise StateConflict('Delivery scope successor terminal permit/cycle write set changed')


def require_formal_evidence(service, rid, record, ref, data, checked, reviewed, db):
    """Revalidate accepted final evidence readonly; never rerun an operation."""
    from .candidate_workspace import AcceptanceReceipt, WorkspaceAccess, execution_scope
    from .environment import Environment
    from .evidence import reusable
    from .models import CheckResult, parse_plan
    from .review_authority import validate_review
    store, engine, candidates = service.store, service.engine, service.candidates
    if not hasattr(engine, 'environments'):
        raise StateConflict('Accepted delivery scope evidence needs its bound readonly controller validator')
    completion = store.checkpoint_get_db(db, rid, 'candidate-environment/' + ref.id)
    if completion != record.get('environment_completion') or not completion or completion.get('status') != 'completed':
        raise StateConflict('Accepted delivery scope environment producer changed')
    raw = completion['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    if not engine.environments.valid(environment.prefix, environment.fingerprint):
        raise StateConflict('Accepted delivery scope installed environment changed')
    plan = parse_plan(store.checkpoint_get_db(db, rid, 'plan'))
    commands = engine._candidate_checks(plan, Path(ref.source))
    binding = candidates.execution_binding(ref, commands, environment=environment.execution_binding())
    if checked.get('binding') != binding.model_dump():
        raise StateConflict('Accepted delivery scope formal binding changed')
    with execution_scope(binding, candidates):
        decision = reusable(commands, [CheckResult.model_validate(row) for row in checked['checks']],
                            Path(ref.source), environment, service.artifacts)
        if not decision.allowed:
            raise StateConflict('Accepted delivery scope actual evidence changed: ' + decision.reason)
        # Match _verify_final -> _checks exactly: final, task=None, operation=None.
        identity = engine._verification_operation(rid, commands, Path(ref.source), environment)
    producer_key = 'candidate-verification/' + digest([binding.model_dump(), identity])
    if store.checkpoint_get_db(db, rid, producer_key) != {
            'version': 1, 'status': 'completed', 'binding': binding.model_dump(), 'checks': checked['checks']}:
        raise StateConflict('Accepted delivery scope exact final verifier producer changed')
    review = record['final']['review']
    authority = store.checkpoint_get_db(db, rid, 'authority/reviews/' + digest(review)) or {}
    access = WorkspaceAccess(mode='read_only', purpose='final_review', candidate=ref, input_seal=ref.seal)
    if (authority.get('review') != review or authority.get('review_hash') != digest(review)
            or authority.get('operation') != record['review_operation']
            or authority.get('basis', {}).get('source_identity') != record['authority_sources']
            or reviewed.get('candidate_seal') != ref.seal or reviewed.get('workspace_access') != digest(access.model_dump())):
        raise StateConflict('Accepted delivery scope independent authority receipt changed')
    validate_review(review, authority['basis'])
    acceptance = AcceptanceReceipt.model_validate(service.artifacts.json(data['acceptance']))
    if service.artifacts.json(acceptance.metadata) != record['metadata']:
        raise StateConflict('Accepted delivery scope metadata differs from its immutable acceptance')
