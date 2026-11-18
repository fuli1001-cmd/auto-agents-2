"""Archive a completed generator failure without granting source execution.

The successful derivation chain, candidate ref and pending intent stay unchanged.
This observation is a prerequisite for later diagnosis, not retry authorization.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from .candidate_workspace import SourceSeal, _shape, collect, delta
from .faults import StateConflict
from .util import digest


def _privacy(store, data):
    from .config import ConfigStore
    if ConfigStore(store.root.parent).load().sensitive_paths != data['spec']['sensitive_paths']:
        raise StateConflict('Failed source privacy policy changed; preserve the snapshot without reading source bodies')


def retain_lock_failure(candidates, ref, intent, evidence, cleanup, environment):
    store = candidates.store
    data = candidates.record(ref)
    if intent.get('inspection_episode') and data.get('generator_recheck') != intent['inspection_episode']:
        raise StateConflict('Generator inspection lost its reserved episode marker')
    _privacy(store, data)
    source = Path(ref.source)
    outputs = intent.get('outputs', [])
    if (data.get('pending_derivation') != intent or intent.get('input_seal') != ref.seal
            or intent.get('generator') != 'npm-package-lock-only' or not intent.get('execution')
            or len(outputs) != 1 or PurePosixPath(outputs[0]).name != 'package-lock.json'):
        raise StateConflict('Failed lock observation lost its exact reserved generator')
    work = source / PurePosixPath(outputs[0]).parent
    if (evidence.get('version') != 2 or evidence.get('authority') != 'external_command_observation'
            or evidence.get('outcome') != 'nonzero_exit' or evidence.get('capture_status') != 'complete'
            or type(evidence.get('exit_code')) is not int or evidence['exit_code'] == 0
            or evidence.get('argv') != [str(environment.prefix / 'bin/npm'), 'install', '--package-lock-only', '--ignore-scripts']
            or evidence.get('cwd') != str(work) or evidence.get('runtime_identity') != environment.fingerprint
            or cleanup.get('status') != 'cleaned' or cleanup.get('returncode') != evidence['exit_code']
            or Path(cleanup.get('identity', '')).parent != store.root / 'processes'):
        raise StateConflict('Generator failure lacks a completed command and confirmed owned cleanup')
    key = 'candidate-failed-generator/' + ref.id + '/' + digest(intent)
    original = {k: v for k, v in data.items() if k != 'failed_derivation'}
    observation = {'version': 1, 'candidate': ref.model_dump(), 'intent': intent,
        'candidate_record': original, 'failure': evidence, 'cleanup': cleanup,
        'environment': {'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                        'resolution': environment.resolution, 'candidate_source': environment.candidate_source}}
    existing = store.get(ref.run, key)
    if existing is not None:
        if existing.get('input') != observation or existing.get('phase') != 'captured':
            raise StateConflict('Failed generator capture is unknown or changed; do not collect a new scene')
        require_failure(candidates, ref, key)
        return {'key': key, 'receipt': existing['receipt']}
    if data.get('failed_derivation'):
        raise StateConflict('Candidate already owns another failed generator observation')
    started = {'version': 1, 'phase': 'capturing', 'input': observation}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) is not None
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data):
            raise StateConflict('Generator observation changed before source capture')
        if intent.get('inspection_episode'):
            from .candidate_generator_recheck import publication_input
            publication_input(candidates, db, ref, data)
        store._put(db, ref.run, key, started)
    entries = collect(source, candidates.artifacts, sensitive_paths=data['spec']['sensitive_paths'],
        placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    changed = delta(before.entries, entries)
    unexpected = [row['path'] for row in changed if row['path'] not in outputs and not (
        row['before'] is None and row['after'] and row['after']['kind'] == 'directory'
        and any(path.startswith(row['path'] + '/') for path in outputs))]
    snapshot = SourceSeal(candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
        root_mode=ref.directory_mode, origin='controller', predecessor=ref.seal, entries=entries,
        delta=delta(data['baseline']['accepted_entries'], entries), author_delta=before.author_delta, cleanup=cleanup)
    receipt = candidates.artifacts.put({'version': 1, 'kind': 'failed_generator', 'input': observation,
        'source': candidates.artifacts.put(snapshot.model_dump(), 'failed_generator_source'),
        'delta': changed, 'unexpected_paths': unexpected}, 'failed_generator_observation')
    completed = {**started, 'phase': 'captured', 'receipt': receipt}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, ref.run, key) != started
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data
                or _shape(collect(source, sensitive_paths=data['spec']['sensitive_paths'],
                    placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])) != _shape(entries)):
            raise StateConflict('Failed generator source changed before observation publication')
        if intent.get('inspection_episode'):
            from .candidate_generator_recheck import commit_completion
            commit_completion(candidates, db, ref, data,
                {**data, 'failed_derivation': {'key': key, 'receipt': receipt}},
                marker={'key': key, 'receipt': receipt})
        store._put(db, ref.run, key, completed)
        store._put(db, ref.run, candidates._key(ref.id), {**data, 'failed_derivation': {'key': key, 'receipt': receipt}})
    return {'key': key, 'receipt': receipt}


def require_failure(candidates, ref, key):
    """Verify retained facts only; this cannot return an execution capability."""
    record = candidates.store.get(ref.run, key, {})
    if record.get('phase') != 'captured':
        raise StateConflict('Failed generator source capture has no known completion')
    receipt = candidates.artifacts.json(record['receipt'])
    data = candidates.record(ref)
    _privacy(candidates.store, data)
    expected = record.get('input', {})
    if (receipt.get('version') != 1 or receipt.get('kind') != 'failed_generator'
            or receipt.get('input') != expected or expected.get('candidate') != ref.model_dump()
            or key != 'candidate-failed-generator/' + ref.id + '/' + digest(expected.get('intent'))
            or data.get('failed_derivation') != {'key': key, 'receipt': record['receipt']}
            or {k: v for k, v in data.items() if k != 'failed_derivation'} != expected.get('candidate_record')
            or data.get('pending_derivation') != expected.get('intent')):
        raise StateConflict('Failed generator observation lost its original owner and operation')
    receipt, snapshot = failure_archive(candidates, ref, record)
    actual = collect(Path(ref.source), sensitive_paths=data['spec']['sensitive_paths'],
        placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    if _shape(snapshot.entries) != _shape(actual):
        raise StateConflict('Failed generator source or complete delta changed')
    return receipt


def failure_archive(candidates, ref, record):
    """Validate immutable failure objects; this is not a live execution/source capability."""
    if record.get('phase') != 'captured':
        raise StateConflict('Failed generator archive has no completed capture')
    expected = record['input']
    original = expected['candidate_record']
    _privacy(candidates.store, original)
    receipt = candidates.artifacts.json(record['receipt'])
    if (receipt.get('kind') != 'failed_generator' or receipt.get('version') != 1
            or receipt.get('input') != expected or expected.get('candidate') != ref.model_dump()
            or original.get('ref') != ref.model_dump() or original.get('pending_derivation') != expected.get('intent')):
        raise StateConflict('Failed generator archive lost its original input identity')
    snapshot = SourceSeal.model_validate(candidates.artifacts.json(receipt['source']))
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    if (snapshot.candidate != ref.id or snapshot.source != ref.source or snapshot.predecessor != ref.seal
            or snapshot.directory_identity != ref.directory_identity or snapshot.root_mode != ref.directory_mode
            or snapshot.origin != 'controller' or snapshot.author_delta != before.author_delta
            or snapshot.delta != delta(original['baseline']['accepted_entries'], snapshot.entries)
            or snapshot.cleanup != expected['cleanup']
            or receipt['delta'] != delta(before.entries, snapshot.entries)):
        raise StateConflict('Failed generator source or complete delta changed')
    for entry in snapshot.entries.values():
        if entry['kind'] == 'file':
            raw = candidates.artifacts.bytes(entry['object'])
            if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                raise StateConflict('Failed generator file archive is corrupt')
    return receipt, snapshot


def diagnosis_binding(engine, rid, pending, plan, task, saved):
    """Bind an original native failure to a retained task; no execution grant."""
    from .candidate_workspace import CandidateRef
    from .workspace import source_manifest_hash
    installation = 'candidate_failed_installation' in pending['requirement']['evidence']
    marker_name = 'candidate_failed_installation' if installation else 'candidate_failed_generator'
    marker = pending['requirement']['evidence'].get(marker_name)
    if not isinstance(marker, dict) or set(marker) != {'key', 'receipt'}:
        raise StateConflict('Candidate environment failure lacks its exact captured source')
    ref = CandidateRef.model_validate(saved['candidate'])
    candidates = engine.authoring.candidates
    if installation:
        from .candidate_install_failure import require_ci_failure
        receipt = require_ci_failure(candidates, ref, marker['key'])
    else:
        receipt = require_failure(candidates, ref, marker['key'])
    data = candidates.record(ref)
    environment = engine.store.get(rid, 'candidate-environment/' + ref.id)
    native = {k: v for k, v in pending['requirement']['evidence'].items()
              if k not in {marker_name, 'controller_task'}}
    if (ref.run != rid or saved.get('phase') != 'sealed' or saved.get('commit')
            or data.get('failed_installation' if installation else 'failed_derivation') != marker or receipt['unexpected_paths']
            or receipt['input']['failure'] != native or data.get('acceptance')
            or saved.get('workspace') != ref.source or data['spec']['task'] != task.id
            or data['spec']['origin'] != (task.origin_id or task.id)
            or data['spec']['allowed_paths'] != task.allowed_paths
            or data['spec']['contracts'].get('task') != digest(task.model_dump())
            or data['spec']['contracts'].get('plan') != digest(plan.model_dump())
            or data['spec']['contracts'] != saved.get('contracts')
            or saved.get('authority_sources') != engine.authority.identity(rid)
            or data['baseline']['commit'] != saved.get('base')
            or not environment or environment.get('status') != 'started'
            or environment.get('input_seal') != ref.seal or environment.get('plan_hash') != digest(plan.model_dump())):
        raise StateConflict('Failed generator no longer belongs to this task, environment or authority')
    snapshot = SourceSeal.model_validate(engine.artifacts.json(receipt['source']))
    if any(entry['kind'] not in {'file', 'directory'} for entry in snapshot.entries.values()):
        raise StateConflict('Failed generator source contains an inadmissible entry type')
    return {'version': 1, 'candidate': ref.model_dump(), 'observation': marker, 'source': receipt['source'],
        **({'failure_kind': 'npm_ci'} if installation else {}),
        'owner': 'candidate-failed-diagnosis/' + pending['identity'],
        'task_key': 'develop/task/' + task.id, 'state_key': 'task_state/' + task.id,
        'source_hash': source_manifest_hash({'': {'kind': 'root', 'mode': ref.directory_mode}, **_shape(snapshot.entries)}),
        'authority_sources': engine.authority.identity(rid), 'origin_state': engine.store.task_origin_state(rid),
        'environment': environment, 'candidate_record': data,
        'capture_record': engine.store.get(rid, marker['key'])}


def require_diagnosis_source(candidates, binding):
    if binding.get('failure_kind') == 'initial_resolution':
        from .candidate_initial_resolution import require_diagnosis_source as require_initial_source
        return require_initial_source(candidates, binding)
    from .candidate_workspace import CandidateRef
    from .workspace import source_manifest_hash
    ref = CandidateRef.model_validate(binding['candidate'])
    if binding.get('failure_kind') == 'npm_ci':
        from .candidate_install_failure import require_ci_failure
        receipt = require_ci_failure(candidates, ref, binding['observation']['key'])
    else:
        receipt = require_failure(candidates, ref, binding['observation']['key'])
    snapshot = SourceSeal.model_validate(candidates.artifacts.json(receipt['source']))
    if (binding.get('version') != 1 or receipt['source'] != binding['source']
            or receipt['unexpected_paths'] or candidates.record(ref) != binding['candidate_record']
            or candidates.store.get(ref.run, binding['observation']['key']) != binding['capture_record']
            or candidates.store.get(ref.run, 'candidate-environment/' + ref.id) != binding['environment']
            or binding['source_hash'] != source_manifest_hash(
                {'': {'kind': 'root', 'mode': ref.directory_mode}, **_shape(snapshot.entries)})):
        raise StateConflict('Failed diagnostic source or its frozen owner changed')
    return ref


_diagnostic_source = ContextVar('failed_environment_diagnostic_source', default=None)
_plan_author_source = ContextVar('failed_environment_plan_author_source', default=None)
_plan_material_probe = ContextVar('failed_environment_plan_material_probe', default=None)


def _require_plan_author(engine, rid, frozen, access=None, *, stage=None, work=None, readonly=False):
    binding, pending, key, permit_key, permit = frozen
    store = engine.store
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_owner(store, db, rid, binding)
        active = store.checkpoint_get_db(db, rid, 'recovery/active', {})
        if (store.checkpoint_get_db(db, rid, key) != pending
                or store.checkpoint_get_db(db, rid, permit_key) != permit
                or active.get('permit') != permit_key
                or active.get('failure') != pending['context'].get('failure')
                or active.get('failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding
                or permit.get('phase') != 'started' or permit.get('action', {}).get('action') != 'plan_patch'
                or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding
                or pending['spec'].get('permits') != [permit_key]
                or pending['spec'].get('purpose') != 'plan_amendment'
                or pending['spec'].get('allowed_paths') != ['docs/aa2/plan.md']):
            raise StateConflict('Failed-source plan author lost its separate scoped action and reservation')
        if access is not None:
            ref = access.candidate
            data = engine.authoring.candidates.record(ref) if ref else {}
            if readonly:
                if (stage != 'review' or access.mode != 'read_only' or access.purpose != 'plan_review' or access.lease
                        or not ref or ref.model_dump() != pending.get('candidate') or ref.run != rid
                        or str(work) != ref.source or data.get('ref') != ref.model_dump()
                        or data.get('spec') != pending['spec'] or access.input_seal != ref.seal
                        or not pending.get('review_binding')):
                    raise StateConflict('Failed-source plan review lost its separate sealed readonly candidate')
                engine.authoring.candidates.execution_state(ref)
                engine.authoring.candidates.verify_seal(ref, ref.seal)
            elif (stage != 'plan' or not ref or ref.run != rid or str(work) != ref.source
                    or ref.id == binding['candidate']['id'] or data.get('spec') != pending['spec']
                    or access.mode != 'candidate_write' or not access.lease
                    or data.get('status') != 'WRITING' or data.get('ref') != ref.model_dump()
                    or data.get('writer', {}).get('status') != 'reserved'
                    or data.get('writer', {}).get('lease') != access.lease
                    or data.get('input_seal') != access.input_seal or ref.seal != access.input_seal):
                raise StateConflict('Plan author must use its own exact candidate write lease, never failed source access')
            if not readonly:
                producer = store.checkpoint_get_db(db, rid,
                    'authoring/' + digest([data['spec']['operation'], data['spec']['generation']]), {})
                if (producer.get('status') != 'dispatched' or producer.get('access') != access.model_dump()
                        or producer.get('candidate') != ref.model_dump()
                        or producer.get('attempt') != data['writer']['attempt']):
                    raise StateConflict('Plan author writer producer changed before dispatch')
                engine.authoring.candidates.verify_seal(ref, access.input_seal)
    from .plan_candidates import PlanCandidates
    PlanCandidates(engine).require_inputs(rid, Path(pending['integration']), pending)


@contextmanager
def plan_author_scope(engine, rid, key, pending, permit_key):
    """An already authorized plan author has its own candidate, not diagnosis access."""
    binding = _diagnostic_source.get()
    if binding is None:
        yield
        return
    frozen = (binding, pending, key, permit_key, engine.store.get(rid, permit_key, {}))
    _require_plan_author(engine, rid, frozen)
    source_token = _diagnostic_source.set(None)
    author_token = _plan_author_source.set((engine, rid, frozen, False))
    try:
        yield
        _require_plan_author(engine, rid, frozen)
    finally:
        _plan_author_source.reset(author_token)
        _diagnostic_source.reset(source_token)


def require_plan_author_dispatch(stage, work, rid, access, *, operation=None):
    selected = _plan_author_source.get()
    if selected is None:
        return
    engine, run, frozen, readonly = selected
    if stage == 'material_probe' and _plan_material_probe.get() == (selected, rid, str(work), operation):
        _require_plan_author(engine, rid, frozen, readonly=readonly)
        return
    if run != rid or access is None:
        raise StateConflict('Failed-source plan author lost its bound invocation access')
    _require_plan_author(engine, rid, frozen, access, stage=stage, work=work, readonly=readonly)


@contextmanager
def plan_material_probe_scope(rid, work, operation):
    selected = _plan_author_source.get()
    token = _plan_material_probe.set((selected, rid, str(work), operation) if selected else None)
    try:
        yield
    finally:
        _plan_material_probe.reset(token)


@contextmanager
def plan_review_scope(engine, rid, key, pending):
    binding = _diagnostic_source.get()
    if binding is None:
        yield
        return
    from .candidate_workspace import CandidateRef, WorkspaceAccess
    permit_key = pending['spec']['permits'][0]
    ref = CandidateRef.model_validate(pending['candidate'])
    access = WorkspaceAccess(mode='read_only', purpose='plan_review', candidate=ref, input_seal=ref.seal)
    frozen = (binding, pending, key, permit_key, engine.store.get(rid, permit_key, {}))
    _require_plan_author(engine, rid, frozen, access, stage='review', work=ref.source, readonly=True)
    source_token = _diagnostic_source.set(None)
    role_token = _plan_author_source.set((engine, rid, frozen, True))
    try:
        yield
        _require_plan_author(engine, rid, frozen, access, stage='review', work=ref.source, readonly=True)
    finally:
        _plan_author_source.reset(role_token)
        _diagnostic_source.reset(source_token)


@contextmanager
def diagnosis_scope(engine, rid, binding):
    from .candidate_workspace import source_identity_scope
    candidates = engine.authoring.candidates
    ref = require_diagnosis_source(candidates, binding)
    owner = engine.store.get(rid, binding['owner'], {})
    advanced = owner.get('phase') == 'plan_activated'
    if (ref.run != rid or not advanced and (engine.authority.identity(rid) != binding['authority_sources']
            or engine.store.task_origin_state(rid) != binding['origin_state'])):
        raise StateConflict('Failed diagnostic source authority or budgets changed')
    data = candidates.record(ref)
    with engine.store.connect() as db:
        require_owner(engine.store, db, rid, binding)
    token = _diagnostic_source.set(binding)
    try:
        with source_identity_scope(ref, data['spec']['sensitive_paths'], data['placeholders']):
            yield
            require_diagnosis_source(candidates, binding)
            with engine.store.connect() as db:
                require_owner(engine.store, db, rid, binding)
            advanced = engine.store.get(rid, binding['owner'], {}).get('phase') == 'plan_activated'
            if not advanced and (engine.authority.identity(rid) != binding['authority_sources']
                    or engine.store.task_origin_state(rid) != binding['origin_state']):
                raise StateConflict('Failed source inputs changed during readonly recovery')
    finally:
        _diagnostic_source.reset(token)


def diagnosis_access(stage, work, rid):
    from .candidate_workspace import CandidateRef, WorkspaceAccess
    binding = _diagnostic_source.get()
    if binding is None:
        return None
    ref = binding['candidate']
    if stage not in {'decision', 'recovery_diagnosis'} or rid != ref['run'] or str(work) != ref['source']:
        raise StateConflict('A failed environment observation grants only its exact readonly diagnosis/decision view')
    if binding.get('failure_kind') == 'initial_resolution':
        # This command changed no source: its original complete author seal is
        # still the real readonly input, unlike a failed generator's postimage.
        candidate = CandidateRef.model_validate(ref)
        return WorkspaceAccess(mode='read_only', purpose='decision' if stage == 'decision' else 'diagnosis',
                               candidate=candidate, input_seal=candidate.seal)
    # The failed snapshot is not the candidate's successful execution seal.
    # Keep it as an explicitly bound readonly input, never mint a candidate
    # execution reference or writer lease from the incomplete derivation.
    return WorkspaceAccess(mode='read_only', purpose='decision' if stage == 'decision' else 'diagnosis',
                           input_seal=binding['source'])


def provider_read_binding(store, stage, work, rid, access):
    binding = _diagnostic_source.get()
    if binding is None:
        return None
    if access != diagnosis_access(stage, work, rid) or access.mode != 'read_only' or access.lease:
        raise StateConflict('Failed source transport lost its explicit readonly access')
    with store.connect() as db:
        require_owner(store, db, rid, binding)
    return binding


@contextmanager
def material_preparation_scope():
    """A controlled material probe has its own empty view, not diagnostic roles."""
    token = _diagnostic_source.set(None)
    try:
        yield
    finally:
        _diagnostic_source.reset(token)


def require_owner(store, db, rid, binding):
    """Check the retained consumer and complete source facts in the caller's transaction."""
    from .candidate_workspace import CandidateWorkspace
    from .review_authority import source_identity
    def get(name):
        return (store._submitted_answers(db, rid) if name == 'authority/submitted-answers'
                else store.checkpoint_get_db(db, rid, name))
    owner = get(binding['owner'])
    if owner and owner.get('phase') == 'initial_author_reserved':
        from .candidate_initial_repair import require_author_owner as require_initial_author
        require_initial_author(store, db, rid, binding, owner)
        return owner
    if owner and owner.get('phase') == 'generator_recheck':
        from .candidate_generator_recheck import require as require_generator_recheck
        require_generator_recheck(store, db, rid, binding, owner)
        return owner
    if owner and owner.get('phase') == 'plan_activated':
        from .failed_environment_plan import require_owner as require_plan_owner
        return require_plan_owner(store, db, rid, binding, owner)
    if owner and owner.get('phase') == 'author_reserved':
        from .candidate_environment_repair import require_author_owner
        require_author_owner(store, db, rid, binding, owner)
        return owner
    active = get('recovery/active') or {}
    rounds = store.checkpoint_rows_db(db, rid, prefix='rounds/')
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        key.removeprefix('rounds/'): value for key, value in rounds if key != 'rounds/delivery'}}
    if (not owner or owner.get('version') != 1 or owner.get('phase') not in {'retained', 'admitted', 'dispatched'}
            or owner.get('binding') != binding or binding['candidate']['run'] != rid
            or binding.get('failure_kind') == 'initial_resolution' and owner.get('phase') in {'retained', 'admitted'}
                and owner.get('task_state') != binding.get('initial_state')
            or get(binding['task_key']) != owner.get('consumer')
            or get(binding['state_key']) != owner.get('task_state')
            or any(get(key) != value for key, value in owner.get('controls', {}).items())
            or owner.get('phase') == 'retained' and (active or not owner.get('direct_failure'))
            or owner.get('phase') == 'admitted' and active.get('failure', {}).get('evidence', {}).get(
                'candidate_environment_failure') != binding
            or source_identity(get) != binding['authority_sources'] or origins != binding['origin_state']):
        raise StateConflict('Failed diagnostic consumer, authority, answers or full budget map changed')
    require_diagnosis_source(CandidateWorkspace(store, None), binding)
    return owner


def recovery_transaction_guard(store, db, rid, updates, *, dispatch=False):
    """Guard only this typed failure's recovery writes, not unrelated user input."""
    relevant = any(name == 'recovery/active' or name.startswith((
        'recovery/permits/', 'recovery/cycles/', 'recovery/diagnosis-progress-enrollment/',
        'recovery/no-progress/')) for name in updates)
    if not relevant and not dispatch:
        return None
    bindings = []
    for name, value in updates.items():
        raw = value.get('authority_failure', {}) if name.startswith('recovery/permits/') and isinstance(value, dict) else {}
        if source := raw.get('evidence', {}).get('candidate_environment_failure'):
            bindings.append(source)
    active = store.checkpoint_get_db(db, rid, 'recovery/active', {}) or {}
    if source := active.get('failure', {}).get('evidence', {}).get('candidate_environment_failure'):
        bindings.append(source)
    if not bindings:
        return None
    binding = bindings[0]
    if any(row != binding for row in bindings):
        raise StateConflict('Recovery transaction mixed different failed source owners')
    owner = require_owner(store, db, rid, binding)
    if owner.get('phase') == 'plan_activated':
        from .failed_environment_plan import validate_updates
        validate_updates(store, db, rid, binding, owner, updates, dispatch)
        return binding, owner
    if owner.get('phase') in {'author_reserved', 'initial_author_reserved'}:
        if dispatch or 'recovery/active' in updates:
            raise StateConflict('A reserved repair author cannot reopen its earlier diagnostic dispatcher')
        return binding, owner
    if ('recovery/active' in updates or dispatch) and active.get('failure', {}).get('evidence', {}).get(
            'candidate_environment_failure') != binding:
        raise StateConflict('Failed source recovery active owner was replaced')
    if not dispatch:
        if binding['task_key'] in updates or binding['state_key'] in updates:
            raise StateConflict('Failed diagnostic consumers advance only with their dispatched action')
        return binding, owner
    consumer = updates.get(binding['task_key'])
    state = updates.get(binding['state_key'])
    if consumer is None and state is None:
        return binding, owner  # A terminal refusal can retain the unchanged task.
    if consumer is None or state is None:
        raise StateConflict('Failed diagnostic dispatch lacks its exact task and state postimages')
    permit_key = consumer.get('recovery_permit')
    permit = updates.get(permit_key, store.checkpoint_get_db(db, rid, permit_key or '', {}))
    action = permit.get('action', {}).get('action')
    task = binding['task_key'].removeprefix('develop/task/')
    mutable = {'phase', 'feedback', 'recovery_permit', 'revision'}
    if action == 'recheck':
        if consumer.get('observation_id') != ['recheck', active['failure']['id'], active['attempt'], task]:
            raise StateConflict('Failed diagnostic recheck lost its exact independent observation identity')
        mutable.add('observation_id')
    if ({k: v for k, v in consumer.items() if k not in mutable}
            != {k: v for k, v in owner['consumer'].items() if k not in mutable}):
        raise StateConflict('Failed diagnostic dispatch would replace its retained source or author input')
    if (action not in {'repair', 'recheck'} or permit.get('phase') != 'started'
            or permit.get('outcome') != {'expected_tasks': [task], 'tasks': {}}
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding
            or consumer['phase'] != ('rejected' if action == 'repair' else 'reverify')
            or state.get('evidence') != 'stale' or state.get('revision') != owner['task_state'].get('revision')):
        raise StateConflict('Failed diagnostic dispatch lost its exact authorized action')
    return binding, {**owner, 'phase': 'dispatched', 'consumer': consumer, 'task_state': state,
                     'permit': permit_key}


def publish_recovery_owner(store, db, rid, owned, updates):
    if owned is None:
        return
    binding, owner = owned
    if owner.get('phase') == 'plan_activated':
        from .failed_environment_plan import publish_controls
        return publish_controls(store, db, rid, binding, owner, updates)
    if owner.get('phase') in {'author_reserved', 'initial_author_reserved'}:
        return  # The immutable author handoff owns its distinct terminal receipt.
    controls = {**owner.get('controls', {})}
    for key in updates:
        if key.startswith(('recovery/permits/', 'recovery/cycles/')):
            controls[key] = store.checkpoint_get_db(db, rid, key)
    store._put(db, rid, binding['owner'], {**owner, 'controls': controls})
