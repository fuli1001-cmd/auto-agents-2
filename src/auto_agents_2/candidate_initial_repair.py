"""Prepare an unchanged failed resolver source for a distinct scoped successor.

This input receipt grants no writer, installation retry, gate or acceptance.
"""
import os
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path

from .candidate_environment_failure import require_owner
from .candidate_workspace import CandidateRef, CandidateSpec, SourceSeal, _shape, collect, directory_identity
from .faults import StateConflict
from .models import parse_plan
from .private_merge import public_tree
from .safe_files import directory_fd
from .util import digest
from .workspace import CandidateGit

PREFIX = 'candidate-initial-repair-input/'
KIND = 'failed_initial_resolution_repair_input'
ANCHOR = 'initial_resolution_repair_input'
_creation = ContextVar('initial_resolution_repair_creation', default=None)
_dispatch = ContextVar('initial_resolution_repair_dispatch', default=None)


def inputs(engine, rid, task, base, plan, saved, *, db=None):
    if db is None:
        with engine.store.connect() as connection:
            connection.execute('BEGIN')
            return inputs(engine, rid, task, base, plan, saved, db=connection)
    store = engine.store
    def get(name):
        return store.checkpoint_get_db(db, rid, name)
    binding = saved.get('candidate_environment_failure') or {}
    if (binding.get('failure_kind') != 'initial_resolution' or saved.get('phase') != 'rejected'
            or saved.get('output_protocol') != 'workspace-files-v1' or saved.get('commit')
            or saved.get('base') != base or get('develop/task/' + task.id) != saved
            or parse_plan(get('plan')) != plan or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict('Initial resolver repair needs its exact current rejected task/plan/source')
    owner = require_owner(store, db, rid, binding)
    permit = engine.recovery_policy.validate_consumption(rid, saved.get('recovery_permit'), expected={'repair'}, db=db)
    ref = CandidateRef.model_validate(binding['candidate'])
    data = engine.authoring.candidates.record(ref)
    state = get('task_state/' + task.id)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    if (owner.get('phase') != 'dispatched' or not permit or permit.get('phase') != 'started'
            or permit.get('outcome') != {'expected_tasks': [task.id], 'tasks': {}}
            or permit.get('task_scopes') != {task.id: task.allowed_paths}
            or permit.get('source_hash') != binding['source_hash'] or permit.get('plan_hash') != digest(plan.model_dump())
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding
            or saved.get('candidate') != ref.model_dump() or data['baseline']['commit'] != base
            or data['spec']['contracts'].get('plan') != digest(plan.model_dump())
            or data['spec']['contracts'].get('task') != digest(task.model_dump())
            or not state or state.get('revision') != binding['initial_state']['revision']):
        raise StateConflict('Initial resolver repair lost its unused scoped permit or requires a baseline/plan transition')
    for path in engine.resources.process_paths():
        source = Path(ref.source)
        if path == source or path.is_relative_to(source) or source.is_relative_to(path):
            raise StateConflict('Initial resolver repair awaits actual managed-process cleanup')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    return deepcopy({'version': 1, 'run': rid, 'task': task.model_dump(), 'base': base,
        'plan_hash': digest(plan.model_dump()), 'consumer': saved, 'state': state, 'origin_state': origins,
        'permit_key': saved['recovery_permit'], 'permit': permit, 'cycle_key': cycle_key, 'cycle': get(cycle_key),
        'source': binding, 'previous_owner': owner})


def _repository(engine, ref, control):
    controller = CandidateGit(engine.project, Path(ref.source), control, readonly=True)
    return {'project': str(engine.project), 'project_identity': directory_identity(engine.project),
        'git': str(controller.git_dir), 'git_identity': directory_identity(controller.git_dir)}


def _require(engine, rid, task, base, plan, saved, key, record, *, db):
    expected = inputs(engine, rid, task, base, plan, saved, db=db)
    ref = CandidateRef.model_validate(expected['source']['candidate'])
    control = engine.store.root / 'candidate-control' / rid / ('initial_repair_' + key.rsplit('/', 1)[-1])
    if (record.get('version') != 1 or record.get('phase') not in {'started', 'completed'}
            or engine.store.checkpoint_get_db(db, rid, key) != record or record.get('inputs') != expected
            or record.get('control') != str(control) or control != control.resolve()
            or record.get('repository') != _repository(engine, ref, control)
            or record.get('control_parent_identity') != directory_identity(control.parent)
            or record.get('control_identity') is not None and record['control_identity'] != directory_identity(control)):
        raise StateConflict('Initial resolver repair input or repository changed')
    return expected, ref, control


def _receipt(candidates, db, rid, pointer):
    try:
        value = candidates.artifacts.json(pointer)
        if (not isinstance(value, dict) or candidates.artifacts.reference(value, KIND) != pointer
                or not db.execute('SELECT 1 FROM artifact_kinds WHERE hash=? AND kind=?',
                    (pointer['hash'], KIND)).fetchone()
                or not db.execute('SELECT 1 FROM artifact_owners WHERE hash=? AND run_id=?',
                    (pointer['hash'], rid)).fetchone()):
            raise StateConflict('Initial resolver repair receipt lost its exact bytes/type/registration')
        return value
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver repair receipt is missing or corrupt; do not rebuild it') from exc


def prepare(engine, rid, task, base, plan, saved):
    store, candidates = engine.store, engine.authoring.candidates
    frozen = inputs(engine, rid, task, base, plan, saved)
    ref = CandidateRef.model_validate(frozen['source']['candidate'])
    seal = candidates.verify_seal(ref, ref.seal)
    key = PREFIX + digest([frozen['permit_key'], frozen['source']['observation'], task.id, base])
    old = store.get(rid, key)
    if old is not None:
        if not isinstance(old, dict) or old.get('phase') != 'completed':
            raise StateConflict('Initial resolver private tree outcome is unknown; do not rebuild it')
        with store.connect() as db:
            db.execute('BEGIN')
            _, _, control = _require(engine, rid, task, base, plan, saved, key, old, db=db)
            value = _receipt(candidates, db, rid, old['receipt'])
            if (set(value) != {'version', 'kind', 'run', 'incoming', 'tree', 'source', 'entries',
                    'root_mode', 'inherited', 'inputs', 'control_identity'}
                    or value.get('version') != 1 or value.get('kind') != KIND or value.get('inputs') != frozen
                    or value.get('run') != rid or value.get('incoming') != base or value.get('source') != ref.seal
                    or value.get('entries') != seal.entries or value.get('root_mode') != seal.root_mode
                    or value.get('inherited') != frozen['source']['candidate_record']['baseline']['inherited']
                    or value.get('control_identity') != old.get('control_identity')
                    or value.get('control_identity') != directory_identity(control)):
                raise StateConflict('Initial resolver repair receipt lost its complete sealed input')
            controller = CandidateGit(engine.project, Path(ref.source), control, readonly=True)
            controller.require_tree(value['tree'], {'inherited': {}}, seal, candidates.artifacts)
            controller.require_checkout_bytes(value['tree'], seal)
            _require(engine, rid, task, base, plan, saved, key, old, db=db)
        return {**value, 'receipt': old['receipt']}
    control = store.root / 'candidate-control' / rid / ('initial_repair_' + key.rsplit('/', 1)[-1])
    if control.exists() or control != control.resolve():
        raise StateConflict('Initial resolver repair control has an unknown preimage')
    repository = _repository(engine, ref, control)
    resource = engine.resources.register(control, 'candidate_control', rid)
    hold = engine.resources.hold(control, 'initial resolver repair input', rid)
    started = {'version': 1, 'phase': 'started', 'inputs': frozen, 'control': str(control),
        'repository': repository, 'resource': resource, 'hold': hold,
        'control_parent_identity': directory_identity(control.parent)}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if store.checkpoint_get_db(db, rid, key) is not None or inputs(engine, rid, task, base, plan, saved, db=db) != frozen:
            raise StateConflict('Initial resolver repair changed before private input reservation')
        store._put(db, rid, key, started)
    with directory_fd(control.parent) as parent:
        info = os.fstat(parent)
        if [info.st_dev, info.st_ino] != started['control_parent_identity']:
            raise StateConflict('Initial resolver private control parent changed')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            _require(engine, rid, task, base, plan, saved, key, started, db=db)
            try:
                os.mkdir(control.name, mode=0o700, dir_fd=parent)
            except FileExistsError as exc:
                raise StateConflict('Initial resolver private control already has an owner') from exc
            os.fsync(parent)
            child = os.open(control.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                child_info = os.fstat(child)
                identity = [child_info.st_dev, child_info.st_ino]
                if (directory_identity(control.parent) != started['control_parent_identity']
                        or directory_identity(control) != identity or list(os.scandir(child))):
                    raise StateConflict('Initial resolver control changed before its empty owned identity was recorded')
            finally:
                os.close(child)
            ready = {**started, 'control_identity': identity}
            store._put(db, rid, key, ready)
    started = ready
    controller = CandidateGit(engine.project, Path(ref.source), control)
    if _repository(engine, ref, control) != repository or directory_identity(control) != identity:
        raise StateConflict('Initial resolver private Git target changed before writing')
    public = frozen['source']['candidate_record']['baseline']['public']
    tree = controller.build_tree({'tree': public_tree(controller, public), 'public': public, 'inherited': {}},
                                 seal, candidates.artifacts)
    value = {'version': 1, 'kind': KIND, 'run': rid, 'incoming': base, 'tree': tree,
        'source': ref.seal, 'entries': seal.entries, 'root_mode': seal.root_mode,
        'inherited': frozen['source']['candidate_record']['baseline']['inherited'],
        'inputs': frozen, 'control_identity': identity}
    receipt = candidates.artifacts.put(value, KIND)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _require(engine, rid, task, base, plan, saved, key, started, db=db)
        if directory_identity(control) != identity or _receipt(candidates, db, rid, receipt) != value:
            raise StateConflict('Initial resolver private input changed before completed publication')
        controller.require_tree(tree, {'inherited': {}}, seal, candidates.artifacts)
        controller.require_checkout_bytes(tree, seal)
        _require(engine, rid, task, base, plan, saved, key, started, db=db)
        store._put(db, rid, key, {**started, 'phase': 'completed', 'receipt': receipt})
    return {**value, 'receipt': receipt}


def _spec(engine, value):
    frozen = value['inputs']
    task = frozen['task']
    original = frozen['source']['candidate_record']['spec']
    origin = task.get('origin_id') or task['id']
    return CandidateSpec.for_run(engine.store, run=frozen['run'], operation='develop/task/' + task['id'],
        stage='implement', purpose='task_repair', task=task['id'], origin=origin,
        generation=frozen['origin_state']['budgets'][origin]['round'] + 1,
        revision=str(frozen['state']['revision']), allowed_paths=task['allowed_paths'],
        generated_paths=original['generated_paths'], sensitive_paths=original['sensitive_paths'],
        permits=[frozen['permit_key']], contracts={**original['contracts'],
            ANCHOR: value['receipt']['hash'], 'permit': digest(frozen['permit'])})


def require_initialization(candidates, spec, commit, initialization):
    selected = _creation.get()
    if selected is None:
        raise StateConflict('Initial resolver initialization requires its owned materialization context')
    engine, rid, task, base, plan, saved, key, owner, value, expected, _ = selected
    if (engine.authoring.candidates is not candidates or spec != expected or commit != base
            or initialization != value or initialization.get('kind') != KIND):
        raise StateConflict('Initial resolver initialization lost its exact scope, source or specification')
    actual = prepare(engine, rid, task, base, plan, saved)
    if actual != value:
        raise StateConflict('Initial resolver initialization lost its original private input')
    with candidates.store.connect() as db:
        db.execute('BEGIN')
        if candidates.store.checkpoint_get_db(db, rid, key) != owner:
            raise StateConflict('Initial resolver materialization owner changed')
    return value['tree']


def require_creation(candidates, spec, commit, initialization):
    selected = _creation.get()
    if selected is None or selected[-1].get('claimed') or not selected[-1].get('allow_create'):
        raise StateConflict('Initial resolver source allocation has no unused controller reservation')
    require_initialization(candidates, spec, commit, initialization)
    selected[-1]['claimed'] = True


def require_author_initialization(candidates, ref, spec, commit, initialization, journal):
    """Consume the existing author reservation, not another creation context."""
    try:
        store, rid = candidates.store, ref.run
        anchor = candidates.artifacts.json(ref.baseline).get('contracts', {}).get(ANCHOR)
        with store.connect() as db:
            db.execute('BEGIN')
            record = store.checkpoint_get_db(db, rid, 'candidate-initial-repair-author/' + (anchor or ''))
            if not record:
                raise StateConflict('Initial resolver author has no original input reservation')
            binding = record['inputs']['source']
            owner = store.checkpoint_get_db(db, rid, binding['owner'])
            if not isinstance(owner, dict) or require_author_owner(store, db, rid, binding, owner) != record:
                raise StateConflict('Initial resolver author lost its current source owner')
            original = candidates.artifacts.json(record['initialization'])
            if (record['candidate'] != ref.model_dump() or record['spec'] != spec.model_dump()
                    or record['inputs']['base'] != commit or spec.run != rid
                    or anchor != record['initialization']['hash']
                    or initialization != {**original, 'receipt': record['initialization']}
                    or original.get('kind') != KIND
                    or store.checkpoint_get_db(db, rid, record['authoring_key']) != journal):
                raise StateConflict('Initial resolver author initialization/producer differs from its frozen input')
        return record
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver author initialization evidence is missing or corrupt') from exc


def refuse_unadmitted(candidates, ref, data, *, publication=None, gate=None):
    try:
        baseline = candidates.artifacts.json(ref.baseline)
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise StateConflict('Candidate baseline evidence is unavailable before writer admission') from exc
    if (baseline.get('contracts', {}).get(ANCHOR)
            or candidates.store.get(ref.run, 'candidate-initial-repair-candidate/' + ref.id) is not None):
        if publication is not None:
            from .candidate_initial_acceptance import permits
            if permits(candidates, ref, data, publication, gate):
                return
        raise StateConflict('Initial resolver repair writer admission is not yet connected; preserve the prepared source')


def _materialized(candidates, ref, spec, value, *, proposed=None):
    if proposed is None:
        data = candidates.record(ref)
        seal = candidates.verify_seal(ref, ref.seal)
    else:
        data = proposed
        seal = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
        actual = collect(Path(ref.source), sensitive_paths=spec.sensitive_paths, placeholders=data['placeholders'],
            expected_root=[*ref.directory_identity, ref.directory_mode])
        if (seal.candidate != ref.id or seal.source != ref.source or seal.directory_identity != ref.directory_identity
                or seal.root_mode != ref.directory_mode or _shape(actual) != _shape(seal.entries)):
            raise StateConflict('Initial resolver creation changed its original collected source')
        for entry in seal.entries.values():
            if entry['kind'] == 'file':
                raw = candidates.artifacts.bytes(entry['object'])
                if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                    raise StateConflict('Initial resolver created source archive changed')
    if (data.get('status') != 'PREPARED' or data.get('spec') != spec.model_dump()
            or data.get('initialization') != value['receipt'] or data.get('parent')
            or any(data.get(name) for name in ('writer', 'author_seal', 'execution_gate', 'acceptance', 'gates',
                'pending_derivation', 'pending_runtime'))
            or data['baseline'] != candidates.artifacts.json(ref.baseline)
            or data['baseline']['commit'] != value['incoming'] or data['baseline']['contracts'] != spec.contracts
            or _shape(seal.entries) != _shape(value['entries']) or seal.root_mode != value['root_mode']):
        raise StateConflict('Initial resolver prepared source differs from its complete owned input')
    return data


def publish_creation(candidates, ref, data):
    selected = _creation.get()
    if selected is None:
        raise StateConflict('Initial resolver creation has no owning publication context')
    engine, rid, task, base, plan, saved, key, owner, value, spec, claim = selected
    if engine.authoring.candidates is not candidates or not claim.get('claimed') or owner['phase'] != 'creating':
        raise StateConflict('Initial resolver creation publication lost its actual allocation')
    expected = deepcopy(data)
    with candidates.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        previous = candidates.store.checkpoint_get_db(db, rid, candidates._key(ref.id))
        if (not previous or previous.get('status') != 'RESERVED'
                or any(expected.get(name) != value for name, value in previous.items() if name != 'status')
                or candidates.store.checkpoint_get_db(db, rid, key) != owner
                or candidates.store.checkpoint_get_db(db, rid, key + '/created') is not None
                or inputs(engine, rid, task, base, plan, saved, db=db) != value['inputs']):
            raise StateConflict('Initial resolver creation changed before its exact prepared transaction')
        _materialized(candidates, ref, spec, value, proposed=expected)
        proof = {'version': 1, 'owner': digest(owner), 'input': value['receipt'],
            'candidate': ref.model_dump(), 'candidate_record': expected}
        candidates.store._put(db, rid, candidates._key(ref.id), expected)
        candidates.store._put(db, rid, key + '/created', proof)


def materialize(engine, rid, task, base, plan, saved):
    """One controller-created source; no implementation round or writer lease."""
    candidates, store = engine.authoring.candidates, engine.store
    value = prepare(engine, rid, task, base, plan, saved)
    spec = _spec(engine, value)
    key = 'candidate-initial-repair-materialization/' + value['receipt']['hash']
    owner = store.get(rid, key)
    if owner is None:
        owner = {'version': 1, 'phase': 'creating', 'input': value['receipt'], 'spec': spec.model_dump()}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if store.checkpoint_get_db(db, rid, key) is not None or inputs(engine, rid, task, base, plan, saved, db=db) != value['inputs']:
                raise StateConflict('Initial resolver materialization inputs changed before reservation')
            store._put(db, rid, key, owner)
        new = True
    else:
        new = False
        expected = {'version': 1, 'phase': owner.get('phase'), 'input': value['receipt'], 'spec': spec.model_dump()}
        if owner.get('phase') == 'prepared':
            expected.update(candidate=owner.get('candidate'), candidate_record=owner.get('candidate_record'))
        if owner != expected or owner.get('phase') not in {'creating', 'prepared'}:
            raise StateConflict('Initial resolver materialization changed its unique source reservation')
    token = _creation.set((engine, rid, task, base, plan, saved, key, owner, value, spec,
                           {'allow_create': new, 'claimed': False}))
    try:
        created = store.get(rid, key + '/created')
        if owner['phase'] == 'prepared':
            ref = CandidateRef.model_validate(owner['candidate'])
            if _materialized(candidates, ref, spec, value) != owner['candidate_record']:
                raise StateConflict('Completed initial resolver materialization changed its source record')
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if (store.checkpoint_get_db(db, rid, key) != owner
                        or store.checkpoint_get_db(db, rid, key + '/created') != created
                        or store.checkpoint_get_db(db, rid, 'candidate-initial-repair-candidate/' + ref.id) != {
                            'version': 1, 'owner': key, 'candidate': ref.model_dump(), 'initialization': value['receipt']}
                        or inputs(engine, rid, task, base, plan, saved, db=db) != value['inputs']
                        or _materialized(candidates, ref, spec, value) != owner['candidate_record']):
                    raise StateConflict('Completed initial resolver materialization lost its exact owned afterimage')
                if created != {'version': 1, 'owner': digest({k: v for k, v in owner.items()
                        if k not in {'candidate', 'candidate_record'} and k != 'phase'} | {'phase': 'creating'}),
                        'input': value['receipt'], 'candidate': ref.model_dump(), 'candidate_record': owner['candidate_record']}:
                    raise StateConflict('Completed initial resolver source lost its original creation producer')
            return ref
        if new:
            ref = candidates.create(spec, base, initialization=value)
        else:
            if (not created or created.get('version') != 1 or created.get('owner') != digest(owner)
                    or created.get('input') != value['receipt']):
                raise StateConflict('Initial resolver source allocation is unknown or ambiguous; do not recreate it')
            ref = CandidateRef.model_validate(created['candidate'])
        data = _materialized(candidates, ref, spec, value)
        created = store.get(rid, key + '/created')
        if created != {'version': 1, 'owner': digest(owner), 'input': value['receipt'],
                'candidate': ref.model_dump(), 'candidate_record': data}:
            raise StateConflict('Initial resolver candidate changed after its actual creation')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if (store.checkpoint_get_db(db, rid, key) != owner
                    or store.checkpoint_get_db(db, rid, key + '/created') != created
                    or inputs(engine, rid, task, base, plan, saved, db=db) != value['inputs']
                    or _materialized(candidates, ref, spec, value) != data):
                raise StateConflict('Initial resolver source changed before its prepared publication')
            store._put(db, rid, key, {**owner, 'phase': 'prepared', 'candidate': ref.model_dump(), 'candidate_record': data})
            store._put(db, rid, 'candidate-initial-repair-candidate/' + ref.id, {
                'version': 1, 'owner': key, 'candidate': ref.model_dump(), 'initialization': value['receipt']})
        return ref
    finally:
        _creation.reset(token)


def require_author_owner(store, db, rid, binding, owner):
    try:
        record = _require_author_owner(store, db, rid, binding, owner)
        from .candidate_workspace import CandidateWorkspace
        candidates = CandidateWorkspace(store, None)
        ref = CandidateRef.model_validate(record['candidate'])
        candidates.verify_seal(ref, ref.seal)
        return record
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver reserved author proof is missing or corrupt') from exc


def _quiescent_image(store, db, rid, key, record, writer, before):
    value = store.checkpoint_get_db(db, rid, key + '/quiescence')
    if value is None:
        return before
    if not isinstance(value, dict) or not isinstance(value.get('proof'), dict):
        raise StateConflict('Initial resolver quiescence producer is missing or corrupt')
    cleanup = value['proof'].get('cleanup')
    if (not isinstance(cleanup, dict) or cleanup.get('status') != 'cleaned'
            or cleanup.get('attempt') != record['authoring']['attempt']
            or cleanup.get('lease') != before['writer']['lease']):
        raise StateConflict('Initial resolver quiescence has no exact controlled cleanup')
    after = {**before, 'status': 'QUIESCENT', 'cleanup': cleanup,
        'writer': {**before['writer'], 'status': 'cleaned'}}
    expected = {'version': 1, 'input_hash': digest(record), 'writer': writer,
        'before': before, 'after': after, 'proof': value['proof']}
    if value != expected:
        raise StateConflict('Initial resolver quiescence changed its exact before/after image')
    return after


def _author_candidate_image(store, db, rid, key, record, writer, before):
    quiescent = _quiescent_image(store, db, rid, key, record, writer, before)
    completed = store.checkpoint_get_db(db, rid, key + '/source-seal')
    if completed is None:
        return quiescent
    from .candidate_workspace import CandidateWorkspace
    candidates = CandidateWorkspace(store, None)
    capture = store.checkpoint_get_db(db, rid, key + '/output-capture/observation')
    frozen, value, ref = _author_seal_value(candidates, db, rid, record, capture)
    if (store.checkpoint_get_db(db, rid, key + '/source-seal/input') != frozen
            or completed != value or value['before'] != quiescent
            or not _registered_author_seal(candidates.artifacts, db, rid, value['seal'], frozen['body'])):
        raise StateConflict('Initial resolver author seal lost its exact immutable producer')
    _require_output_entries(candidates, record, capture['entries'])
    return _prechecked_author_image(candidates, db, rid, record, value['after'])


def _author_result_value(store, db, rid, record, writer):
    from .models import ImplementationMetadata
    key = record['consumer']['initial_resolution_repair']
    sealed = store.checkpoint_get_db(db, rid, key + '/source-seal')
    quiescence = store.checkpoint_get_db(db, rid, key + '/quiescence')
    if not sealed or not quiescence:
        raise StateConflict('Initial resolver author result lacks its original seal/cleanup producers')
    metadata = ImplementationMetadata.model_validate(quiescence['proof']['proposal']['invocation']['result']).model_dump()
    before = {**record['authoring'], 'status': 'dispatched', 'access': writer['access']}
    after = {**before, 'status': 'sealed', 'candidate': sealed['after']['ref'], 'metadata': metadata}
    return {'version': 1, 'input_hash': digest(record), 'seal_hash': digest(sealed),
        'response_hash': digest(quiescence['proof']), 'before': before, 'after': after,
        'proposal': {'metadata': metadata}}


def _precheck_value(candidates, db, rid, record, before):
    key = record['consumer']['initial_resolution_repair']
    author = candidates.store.checkpoint_get_db(db, rid, key + '/author-result')
    if not author or author.get('after', {}).get('candidate') != before['ref']:
        raise StateConflict('Initial resolver precheck requires its original completed author journal')
    ref = CandidateRef.model_validate(before['ref'])
    body = candidates._precheck_observation(ref, before)
    pointer = candidates.artifacts.reference(body, 'candidate_precheck')
    frozen = {'version': 1, 'input_hash': digest(record), 'author_result_hash': digest(author),
        'before': before, 'body': body, 'artifact': pointer}
    return frozen, {**frozen, 'after': {**before, 'status': 'PRECHECKED', 'precheck': pointer}}


def _prechecked_author_image(candidates, db, rid, record, before):
    key = record['consumer']['initial_resolution_repair'] + '/precheck'
    completed = candidates.store.checkpoint_get_db(db, rid, key)
    if completed is None:
        return before
    frozen, value = _precheck_value(candidates, db, rid, record, before)
    if (completed != value or candidates.store.checkpoint_get_db(db, rid, key + '/input') != frozen
            or not _registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
        raise StateConflict('Initial resolver precheck lost its exact source/input/artifact producer')
    from .candidate_initial_acceptance import candidate_image as acceptance_image
    from .candidate_initial_execution import candidate_image as execution_image
    from .candidate_initial_protection import candidate_image as protection_image
    protected = protection_image(candidates, db, rid, record, value['after'])
    executed = execution_image(candidates, db, rid, record, value['after'], protected)
    return acceptance_image(candidates, db, rid, record, executed)


def _author_journal_image(store, db, rid, record, writer):
    key = record['consumer']['initial_resolution_repair']
    completed = store.checkpoint_get_db(db, rid, key + '/author-result')
    if completed is None:
        return {**record['authoring'], 'status': 'dispatched', 'access': writer['access']}
    value = _author_result_value(store, db, rid, record, writer)
    if completed != value:
        raise StateConflict('Initial resolver completed author journal lost its exact immutable producer')
    return value['after']


def _require_author_owner(store, db, rid, binding, owner):
    """Validate only this reservation's exact controlled round/consumer afterimage."""
    from .candidate_initial_resolution import require_diagnosis_source
    from .candidate_workspace import CandidateWorkspace
    from .review_authority import source_identity
    key = owner.get('handoff', '')
    record = store.checkpoint_get_db(db, rid, key)
    if not record or record.get('version') != 1 or record.get('phase') != 'reserved':
        raise StateConflict('Initial resolver author reservation is missing or unknown')
    frozen = record['inputs']
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    raw_get = get
    ref = CandidateRef.model_validate(record['candidate'])
    writer_key = 'candidate-initial-repair-writer/' + ref.id
    writer = raw_get(writer_key)
    actual_candidate = record['candidate_record']
    first_writer = raw_get(key + '/writer-reservation')
    if writer is None and (first_writer is not None or any(raw_get(key + suffix) is not None for suffix in (
            '/call-preparation', '/agent-start', '/quiescence', '/output-capture/input', '/source-seal', '/author-result'))):
        raise StateConflict('Initial resolver original writer record is missing; do not issue another lease')
    if writer is not None:
        from .candidate_workspace import WorkspaceAccess
        access = WorkspaceAccess.model_validate(writer.get('access'))
        expected_candidate = {**record['candidate_record'], 'status': 'WRITING', 'writer': {
            'lease': access.lease, 'attempt': record['authoring']['attempt'], 'status': 'reserved',
            'initial_repair_reservation': writer_key}}
        expected_writer = {'version': 1, 'phase': writer.get('phase'), 'author': key,
            'candidate': ref.model_dump(), 'before': record['candidate_record'],
            'candidate_record': expected_candidate, 'attempt': record['authoring']['attempt'],
            'lease': access.lease, 'access': access.model_dump(), 'authoring_key': record['authoring_key'],
            'authoring': record['authoring']}
        operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
        if writer.get('phase') == 'call_reserved':
            expected_writer['operation'] = operation
        original_writer = {name: value for name, value in expected_writer.items() if name != 'operation'} | {
            'phase': 'lease_reserved'}
        dispatched = {**record['authoring'], 'status': 'dispatched', 'access': access.model_dump()}
        journal = _author_journal_image(store, db, rid, record, writer)
        allowed_journals = (record['authoring'], dispatched) if journal == dispatched else (journal,)
        actual_candidate = _author_candidate_image(store, db, rid, key, record, writer, expected_candidate)
        if (writer.get('phase') not in {'lease_reserved', 'call_reserved'} or writer != expected_writer
                or first_writer != original_writer
                or access.candidate != ref or access.mode != 'candidate_write'
                or access.purpose != 'task_repair' or access.input_seal != ref.seal or not access.lease
                or raw_get('workspace-candidate/' + ref.id) != actual_candidate
                or raw_get(record['authoring_key']) not in allowed_journals):
            raise StateConflict('Initial resolver writer lost its exact controlled lease afterimage')
        def get(name):
            if name == 'workspace-candidate/' + ref.id:
                return record['candidate_record']
            if name == record['authoring_key']:
                return record['authoring']
            return raw_get(name)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    origin = record['spec']['origin']
    budget_before = frozen['origin_state']['budgets'][origin]
    budget_after = {**budget_before, 'round': budget_before['round'] + 1}
    materialization = record['materialization']
    creating = {name: value for name, value in materialization.items()
        if name not in {'candidate', 'candidate_record', 'phase'}} | {'phase': 'creating'}
    from .candidate_initial_task import consumer_image
    consumer = consumer_image(store, db, rid, record, actual_candidate)
    if (key != 'candidate-initial-repair-author/' + record['initialization']['hash']
            or frozen['source'] != binding or binding['candidate']['run'] != rid
            or record['spec'] != materialization['spec'] or materialization.get('phase') != 'prepared'
            or record['candidate'] != materialization['candidate']
            or record['candidate_record'] != materialization['candidate_record']
            or record['initialization'] != materialization['input']
            or record['candidate_owner'] != {'version': 1,
                'owner': 'candidate-initial-repair-materialization/' + record['initialization']['hash'],
                'candidate': ref.model_dump(), 'initialization': record['initialization']}
            or record['state'] != {**frozen['state'], 'implementation': 'in_progress'}
            or record['origin_state'] != {'origins': frozen['origin_state']['origins'],
                'budgets': {**frozen['origin_state']['budgets'], origin: budget_after}}
            or record['spec']['generation'] != budget_after['round']
            or record['consumer'].get('generation') != budget_after['round']
            or record['consumer'].get('initial_resolution_repair') != key
            or record['consumer'].get('previous_evidence') != frozen['consumer']
            or owner != {**frozen['previous_owner'], 'phase': 'initial_author_reserved', 'handoff': key}
            or get(binding['task_key']) != consumer or get(binding['state_key']) != record['state']
            or get(frozen['permit_key']) != frozen['permit'] or get(frozen['cycle_key']) != frozen['cycle']
            or any(get(name) != value for name, value in frozen['previous_owner'].get('controls', {}).items())
            or source_identity(get) != binding['authority_sources'] or origins != record['origin_state']
            or get('candidate-initial-repair-candidate/' + ref.id) != record['candidate_owner']
            or get('candidate-initial-repair-materialization/' + record['initialization']['hash']) != record['materialization']
            or get('candidate-initial-repair-materialization/' + record['initialization']['hash'] + '/created') != {
                'version': 1, 'owner': digest(creating), 'input': record['initialization'],
                'candidate': ref.model_dump(), 'candidate_record': record['candidate_record']}
            or get('workspace-candidate/' + ref.id) != record['candidate_record']):
        raise StateConflict('Initial resolver author source, history, permit, authority or round afterimage changed')
    from .authoring import author_context
    spec = CandidateSpec.model_validate(record['spec'])
    normalized = author_context(spec, record['consumer']['request'])
    request = [spec.model_dump(), frozen['base'], normalized, None, record['initialization']]
    if record['candidate_record'].get('skill_binding'):
        from .artifacts import ArtifactStore
        edit = ArtifactStore(store.root).json(record['candidate_record']['skill_binding']).get('edit_authority')
        if edit:
            request.append(edit)
    expected_journal = {'version': 1, 'request': digest(request), 'candidate': ref.model_dump(),
        'context': normalized, 'attempt': record['authoring']['attempt'], 'status': 'prepared',
        'initialization': record['initialization']}
    if (record['authoring'] != expected_journal
            or record['authoring_key'] != 'authoring/' + digest([spec.operation, spec.generation])
            or get(record['authoring_key']) != expected_journal):
        raise StateConflict('Initial resolver authoring producer differs from its exact reserved request')
    candidates = CandidateWorkspace(store, None)
    require_diagnosis_source(candidates, binding)
    initialization = candidates.artifacts.json(record['initialization'])
    if initialization.get('kind') != KIND or initialization.get('source') != binding['candidate']['seal']:
        raise StateConflict('Initial resolver author initialization archive changed')
    if candidates.artifacts.json(ref.baseline) != record['candidate_record']['baseline']:
        raise StateConflict('Initial resolver reserved candidate baseline archive changed')
    if record['candidate_record'].get('skill_binding'):
        candidates.artifacts.json(record['candidate_record']['skill_binding'])
        policy = record['candidate_record']['skill_policy_ref']
        if get('skills/policy') != policy or policy['hash'] != record['spec']['contracts'].get('task_skill_policy'):
            raise StateConflict('Initial resolver author frozen skill input changed')
        candidates.artifacts.json(policy)
    return record


def require_post_call_controls(store, db, rid, binding, owner):
    """Control-only proof after permitted writes; no result/cleanup authority.

    The dispatch validator above still requires the physical input seal. Here
    only the new writer's file bytes can differ: all controls, original inputs,
    root identity and archived input evidence remain exact. This grants no gate.
    """
    try:
        record = _require_author_owner(store, db, rid, binding, owner)
        from .candidate_workspace import CandidateWorkspace
        candidates = CandidateWorkspace(store, None)
        ref = CandidateRef.model_validate(record['candidate'])
        data = store.checkpoint_get_db(db, rid, 'workspace-candidate/' + ref.id)
        writer = store.checkpoint_get_db(db, rid, 'candidate-initial-repair-writer/' + ref.id)
        if (not writer or writer.get('phase') != 'call_reserved'
                or data != _author_candidate_image(store, db, rid, writer['author'], record, writer, writer['candidate_record'])
                or store.checkpoint_get_db(db, rid, record['authoring_key'])
                    != _author_journal_image(store, db, rid, record, writer)):
            raise StateConflict('Initial resolver post-call controls lost their exact reserved call')
        candidates.record(CandidateRef.model_validate(data['ref']))
        original = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
        if (original.candidate != ref.id or original.source != ref.source
                or original.directory_identity != ref.directory_identity or original.root_mode != ref.directory_mode):
            raise StateConflict('Initial resolver post-call input archive has a different source identity')
        for entry in original.entries.values():
            if entry['kind'] == 'file':
                body = candidates.artifacts.bytes(entry['object'])
                if len(body) != entry['size'] or digest(body) != entry['hash']:
                    raise StateConflict('Initial resolver post-call input archive changed')
        return record
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver post-call control evidence is missing or corrupt') from exc


def reserve_author(engine, rid, task, base, plan, saved, context):
    """One next round, one materialized candidate; no lease or native dispatch."""
    from .task_feedback import author_input, selected_feedback
    existing = saved.get('initial_resolution_repair')
    if existing:
        binding = saved['previous_evidence']['candidate_environment_failure']
        with engine.store.connect() as db:
            db.execute('BEGIN')
            store = engine.store
            owner = store.checkpoint_get_db(db, rid, binding['owner'])
            if not isinstance(owner, dict) or existing != owner.get('handoff'):
                raise StateConflict('Initial resolver consumer points to another author reservation')
            reservation = store.checkpoint_get_db(db, rid, existing)
            if not isinstance(reservation, dict) or not isinstance(reservation.get('candidate'), dict):
                raise StateConflict('Initial resolver consumer lost its original author reservation')
            ref = CandidateRef.model_validate(reservation['candidate'])
            writer = store.checkpoint_get_db(db, rid, 'candidate-initial-repair-writer/' + ref.id)
            if isinstance(writer, dict) and writer.get('phase') == 'call_reserved':
                # A known reservation may already have changed its physical
                # output. Revalidate archived input and exact controlled phase;
                # AuthoringService still needs the actual response to finish.
                record = require_post_call_controls(store, db, rid, binding, owner)
            else:
                record = require_author_owner(store, db, rid, binding, owner)
        return record['consumer']
    ref = materialize(engine, rid, task, base, plan, saved)
    frozen = inputs(engine, rid, task, base, plan, saved)
    data = engine.authoring.candidates.record(ref)
    initialization = data['initialization']
    materialization_key = 'candidate-initial-repair-materialization/' + initialization['hash']
    materialization = engine.store.get(rid, materialization_key)
    candidate_owner = engine.store.get(rid, 'candidate-initial-repair-candidate/' + ref.id)
    origin = task.origin_id or task.id
    before = frozen['origin_state']['budgets'][origin]
    after = {**before, 'round': before['round'] + 1}
    state = {**frozen['state'], 'implementation': 'in_progress'}
    key = 'candidate-initial-repair-author/' + initialization['hash']
    feedback = {**selected_feedback(saved), **{name: saved[name] for name in
        ('checks', 'review', 'environment_error', 'environment_failure', 'candidate_error') if name in saved}}
    request = engine._candidate_task_request(rid, task, Path(ref.source), plan, context, state, feedback, saved)
    updated = {'output_protocol': 'workspace-files-v1', 'phase': 'authoring', 'base': base,
        'contracts': saved['contracts'], 'authority_sources': frozen['source']['authority_sources'],
        'generation': after['round'], 'request': request, 'previous_evidence': saved,
        'baseline_initialization': {**engine.authoring.candidates.artifacts.json(initialization), 'receipt': initialization},
        'initial_resolution_repair': key, 'feedback': feedback, 'recovery_permit': frozen['permit_key'],
        'preview_permit': saved.get('preview_permit'), 'source_hash': saved['source_hash'],
        'observation_id': ['implementation', origin, after['round']]}
    updated['author_input'] = author_input(engine, rid, task, updated, feedback, capture='author_invocation')
    from .authoring import author_context
    from .util import identifier
    spec = CandidateSpec.model_validate(data['spec'])
    normalized = author_context(spec, request)
    identity = [spec.model_dump(), base, normalized, None, initialization]
    if data.get('skill_binding'):
        edit = engine.authoring.candidates.artifacts.json(data['skill_binding']).get('edit_authority')
        if edit:
            identity.append(edit)
    authoring_key = 'authoring/' + digest([spec.operation, spec.generation])
    authoring = {'version': 1, 'request': digest(identity), 'candidate': ref.model_dump(),
        'context': normalized, 'attempt': identifier('author'), 'status': 'prepared', 'initialization': initialization}
    origin_after = {'origins': frozen['origin_state']['origins'],
        'budgets': {**frozen['origin_state']['budgets'], origin: after}}
    record = {'version': 1, 'phase': 'reserved', 'inputs': frozen, 'initialization': initialization,
        'spec': data['spec'], 'candidate': ref.model_dump(), 'candidate_record': data,
        'materialization': materialization, 'candidate_owner': candidate_owner,
        'consumer': updated, 'state': state, 'origin_state': origin_after,
        'authoring_key': authoring_key, 'authoring': authoring}
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (inputs(engine, rid, task, base, plan, saved, db=db) != frozen
                or engine.store.checkpoint_get_db(db, rid, key) is not None
                or engine.store.checkpoint_get_db(db, rid, authoring_key) is not None
                or engine.store.checkpoint_get_db(db, rid, materialization_key) != materialization
                or engine.store.checkpoint_get_db(db, rid, 'candidate-initial-repair-candidate/' + ref.id) != candidate_owner
                or engine.store.checkpoint_get_db(db, rid, 'workspace-candidate/' + ref.id) != data):
            raise StateConflict('Initial resolver author reservation changed before its atomic round publication')
        engine.authoring.candidates.verify_seal(ref, ref.seal)
        engine.store._put(db, rid, key, record)
        engine.store._put(db, rid, authoring_key, authoring)
        engine.store._put(db, rid, 'candidate/task-history/' + task.id + '/' + digest(saved), saved)
        engine.store._put(db, rid, frozen['source']['task_key'], updated)
        engine.store._put(db, rid, frozen['source']['state_key'], state)
        engine.store._put(db, rid, 'rounds/' + origin, after)
        engine.store._put(db, rid, frozen['source']['owner'], {
            **frozen['previous_owner'], 'phase': 'initial_author_reserved', 'handoff': key})
    return updated


def reserve_writer(candidates, ref, *, attempt, publish_authoring=False):
    """Issue one exact lease; this primitive does not authorize a model call."""
    from .candidate_workspace import WorkspaceAccess
    from .util import identifier
    store = candidates.store
    contracts = candidates.artifacts.json(ref.baseline).get('contracts', {})
    if (not contracts.get(ANCHOR) or any(name in contracts for name in (
            'delivery_final_reentry', 'delivery_design_reentry', 'delivery_design_input', 'delivery_plan_reentry'))):
        raise StateConflict('Initial resolver writer cannot replace an immutable source owner')
    association = store.get(ref.run, 'candidate-initial-repair-candidate/' + ref.id)
    if not association or association.get('candidate') != ref.model_dump():
        raise StateConflict('Initial resolver writer lost its immutable candidate association')
    materialization = store.get(ref.run, association['owner'])
    initialization = association['initialization']
    author_key = 'candidate-initial-repair-author/' + initialization['hash']
    record = store.get(ref.run, author_key)
    if not record or record.get('candidate') != ref.model_dump() or record.get('materialization') != materialization:
        raise StateConflict('Initial resolver writer requires the single originally reserved candidate')
    key = 'candidate-initial-repair-writer/' + ref.id
    candidates.verify_seal(ref, ref.seal)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        binding = record['inputs']['source']
        owner = store.checkpoint_get_db(db, ref.run, binding['owner'])
        current = require_author_owner(store, db, ref.run, binding, owner)
        data = store.checkpoint_get_db(db, ref.run, candidates._key(ref.id))
        if (current != record or data != record['candidate_record'] or data.get('status') != 'PREPARED'
                or data.get('writer') or attempt != record['authoring']['attempt']
                or store.checkpoint_get_db(db, ref.run, record['authoring_key']) != record['authoring']
                or store.checkpoint_get_db(db, ref.run, key) is not None):
            raise StateConflict('Initial resolver writer lease inputs changed before reservation')
        candidates.verify_seal(ref, ref.seal)
        if (require_author_owner(store, db, ref.run, binding, owner) != record
                or store.checkpoint_get_db(db, ref.run, record['authoring_key']) != record['authoring']
                or store.checkpoint_get_db(db, ref.run, candidates._key(ref.id)) != data):
            raise StateConflict('Initial resolver writer input changed during final source validation')
        lease = identifier('writer')
        access = WorkspaceAccess(mode='candidate_write', purpose='task_repair', candidate=ref,
            lease=lease, input_seal=ref.seal)
        updated = {**data, 'status': 'WRITING', 'writer': {'lease': lease, 'attempt': attempt,
            'status': 'reserved', 'initial_repair_reservation': key}}
        reservation = {'version': 1, 'phase': 'lease_reserved', 'author': author_key,
            'candidate': ref.model_dump(), 'before': data, 'candidate_record': updated,
            'attempt': attempt, 'lease': lease, 'access': access.model_dump(),
            'authoring_key': record['authoring_key'], 'authoring': record['authoring']}
        store._put(db, ref.run, candidates._key(ref.id), updated)
        store._put(db, ref.run, key, reservation)
        store._put(db, ref.run, author_key + '/writer-reservation', reservation)
        if publish_authoring:
            store._put(db, ref.run, record['authoring_key'], {
                **record['authoring'], 'status': 'dispatched', 'access': access.model_dump()})
    return access


def reserve_author_call(candidates, access, operation):
    """One logical call reservation, not permission to launch an unqualified CLI."""
    ref, store = access.candidate, candidates.store
    if ref is None:
        raise StateConflict('Initial resolver call lost its actual candidate')
    key = 'candidate-initial-repair-writer/' + ref.id
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        writer = store.checkpoint_get_db(db, ref.run, key)
        if not writer or writer.get('phase') != 'lease_reserved' or writer.get('access') != access.model_dump():
            raise StateConflict('Initial resolver author call already reserved or lost its lease; do not repeat it')
        record = store.checkpoint_get_db(db, ref.run, writer['author'])
        binding = record['inputs']['source']
        owner = store.checkpoint_get_db(db, ref.run, binding['owner'])
        require_author_owner(store, db, ref.run, binding, owner)
        expected = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
        dispatched = {**record['authoring'], 'status': 'dispatched', 'access': access.model_dump()}
        if operation != expected or store.checkpoint_get_db(db, ref.run, record['authoring_key']) != dispatched:
            raise StateConflict('Initial resolver call differs from its actual dispatched source/request producer')
        candidates.verify_seal(ref, access.input_seal)
        require_author_owner(store, db, ref.run, binding, owner)
        preparation = record['consumer']['initial_resolution_repair'] + '/call-preparation'
        if store.checkpoint_get_db(db, ref.run, preparation) is not None:
            raise StateConflict('Initial resolver call preparation already exists; do not recreate its boundary')
        store._put(db, ref.run, preparation, {'version': 1, 'input_hash': digest(record),
            'writer': writer, 'operation': operation})
        store._put(db, ref.run, key, {**writer, 'phase': 'call_reserved', 'operation': operation})


def require_author_call(candidates, access, operation):
    ref = access.candidate
    if ref is None:
        raise StateConflict('Initial resolver call has no source binding')
    store = candidates.store
    with store.connect() as db:
        db.execute('BEGIN')
        writer = store.checkpoint_get_db(db, ref.run, 'candidate-initial-repair-writer/' + ref.id)
        if (not writer or writer.get('phase') != 'call_reserved' or writer.get('operation') != operation
                or writer.get('access') != access.model_dump()):
            raise StateConflict('Initial resolver call lost its single reserved operation/access')
        record = store.checkpoint_get_db(db, ref.run, writer['author'])
        binding = record['inputs']['source']
        require_author_owner(store, db, ref.run, binding, store.checkpoint_get_db(db, ref.run, binding['owner']))


def validate_author_dispatch(engine, stage, context, schema, work, rid, operation, access):
    """Validate actual semantic inputs; this does not qualify native capabilities."""
    from .authoring import AUTHOR_SCHEMAS
    ref = access.candidate if access is not None else None
    if ref is None or ref.run != rid or Path(ref.source) != Path(work):
        raise StateConflict('Initial resolver dispatch lost its exact candidate cwd/run')
    require_author_call(engine.authoring.candidates, access, operation)
    writer = engine.store.get(rid, 'candidate-initial-repair-writer/' + ref.id)
    record = engine.store.get(rid, writer['author'])
    spec = record['spec']
    response = AUTHOR_SCHEMAS.get((spec['stage'], spec['purpose']))
    if stage != spec['stage'] or response is None:
        raise StateConflict('Initial resolver dispatch changed its registered stage/purpose')
    expected_context, expected_schema = engine._prepare_invocation_context(stage, record['authoring']['context'],
        response, Path(ref.source), rid, operation, access)
    if context != expected_context or schema.model_json_schema() != expected_schema.model_json_schema():
        raise StateConflict('Initial resolver dispatch changed its actual outgoing request/schema')
    require_author_call(engine.authoring.candidates, access, operation)


def record_agent_start(engine, stage, context, schema, work, rid, operation, access, identity):
    """Freeze the actual final Engine input before its one agent entry.

    No old call_reserved record is inferred to be unstarted. Only the new,
    independently published preparation can create this immutable boundary.
    """
    from .evidence import invocation_identity
    from .providers import ProviderRouter
    if _dispatch.get() != (engine, access, operation):
        raise StateConflict('Initial resolver agent start has no exact owning scope')
    validate_author_dispatch(engine, stage, context, schema, work, rid, operation, access)
    store = engine.store
    writer_key = 'candidate-initial-repair-writer/' + access.candidate.id
    writer = store.get(rid, writer_key)
    if not isinstance(writer, dict) or writer.get('phase') != 'call_reserved':
        raise StateConflict('Initial resolver agent start lost its reserved call')
    record = store.get(rid, writer['author'])
    if not isinstance(record, dict):
        raise StateConflict('Initial resolver agent start lost its author reservation')
    preparation_key = writer['author'] + '/call-preparation'
    before = {key: value for key, value in writer.items() if key != 'operation'} | {'phase': 'lease_reserved'}
    preparation = {'version': 1, 'input_hash': digest(record), 'writer': before, 'operation': operation}
    cfg = engine.config.load()
    native = isinstance(engine.agent, ProviderRouter)
    execution = engine.agent.execution_identity(stage) if native else None
    source = digest(access.input_seal)
    if identity != invocation_identity(stage, context, schema, Path(work), cfg, source, execution):
        raise StateConflict('Initial resolver final Engine identity changed during preparation')
    transport = None
    if native:
        effective = engine.agent.effective(stage, cfg.active_provider)
        transport = invocation_identity(stage, context, schema, Path(work), cfg, source,
            digest(['selected-provider-v1', effective['provider'], effective['fingerprint']]))
    start_key = writer['author'] + '/agent-start'
    value = {'version': 1, 'input_hash': digest(record), 'preparation': digest(preparation),
        'operation': operation, 'stage': stage, 'access': access.model_dump(),
        'request': deepcopy(context), 'schema': schema.model_json_schema(), 'identity': identity,
        'source_hash': source, 'provider': cfg.active_provider, 'execution_identity': execution,
        'transport_identity': transport}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        binding = record['inputs']['source']
        owner = store.checkpoint_get_db(db, rid, binding['owner'])
        if (not isinstance(owner, dict) or require_author_owner(store, db, rid, binding, owner) != record
                or store.checkpoint_get_db(db, rid, writer_key) != writer
                or store.checkpoint_get_db(db, rid, preparation_key) != preparation
                or store.checkpoint_get_db(db, rid, start_key) is not None
                or context != value['request'] or schema.model_json_schema() != value['schema']):
            raise StateConflict('Initial resolver agent start lost its original preparation or already started; do not replay')
        current_cfg = engine.config.load()
        current_execution = engine.agent.execution_identity(stage) if native else None
        if identity != invocation_identity(stage, context, schema, Path(work), current_cfg, source, current_execution):
            raise StateConflict('Initial resolver agent profile changed before its start publication')
        store._put(db, rid, start_key, value)
    return value


def author_response_inputs(engine, record):
    """Prepare normalization outside any response-publication transaction."""
    from .authoring import AUTHOR_SCHEMAS
    from .candidate_workspace import WorkspaceAccess, source_identity_scope
    from .evidence import invocation_identity
    from .providers import ProviderRouter
    ref = CandidateRef.model_validate(record['candidate'])
    writer = engine.store.get(ref.run, 'candidate-initial-repair-writer/' + ref.id)
    if not writer or writer.get('phase') != 'call_reserved':
        raise StateConflict('Initial resolver response has no reserved author call')
    access = WorkspaceAccess.model_validate(writer['access'])
    schema = AUTHOR_SCHEMAS[(record['spec']['stage'], record['spec']['purpose'])]
    operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
    with source_identity_scope(ref, record['spec']['sensitive_paths'], record['candidate_record']['placeholders']):
        request, actual_schema = engine._prepare_invocation_context(record['spec']['stage'],
            record['authoring']['context'], schema, Path(ref.source), ref.run, operation, access)
    cfg = engine.config.load()
    native = isinstance(engine.agent, ProviderRouter)
    execution = engine.agent.execution_identity(record['spec']['stage']) if native else None
    source = digest(access.input_seal)
    effective = engine.agent.effective(record['spec']['stage'], cfg.active_provider) if native else None
    return {'request': request, 'schema': actual_schema.model_json_schema(),
        'identity': invocation_identity(record['spec']['stage'], request, actual_schema, Path(ref.source), cfg, source, execution),
        'source_hash': source, 'provider': cfg.active_provider, 'execution_identity': execution,
        'transport_identity': invocation_identity(record['spec']['stage'], request, actual_schema, Path(ref.source),
            cfg, source, digest(['selected-provider-v1', effective['provider'], effective['fingerprint']])) if native else None,
        'config_hash': digest(cfg.model_dump(mode='json')), 'effective': {
            name: effective[name] for name in ('provider', 'model', 'effort', 'fingerprint')} if effective else None,
        'access': access.model_dump()}


def require_author_response(engine, rid, record, expected, *, db):
    """Read a bound response and cleanup; this reader publishes no source state."""
    from .models import ImplementationMetadata
    from .provider_cleanup import require as require_cleanup
    from .providers import ProviderRouter
    store, artifacts = engine.store, engine.artifacts
    try:
        binding = record['inputs']['source']
        owner = store.checkpoint_get_db(db, rid, binding['owner'])
        if not isinstance(owner, dict) or require_post_call_controls(store, db, rid, binding, owner) != record:
            raise StateConflict('Initial resolver response control owner changed')
        key = record['consumer']['initial_resolution_repair']
        ref = CandidateRef.model_validate(record['candidate'])
        writer = store.checkpoint_get_db(db, rid, 'candidate-initial-repair-writer/' + ref.id)
        operation = record['spec']['operation'] + '/workspace/' + str(record['spec']['generation'])
        before = {name: value for name, value in writer.items() if name != 'operation'} | {'phase': 'lease_reserved'}
        preparation = {'version': 1, 'input_hash': digest(record), 'writer': before, 'operation': operation}
        start = {name: expected[name] for name in ('request', 'schema', 'identity', 'source_hash', 'provider',
            'execution_identity', 'transport_identity', 'access')} | {
            'version': 1, 'input_hash': digest(record), 'preparation': digest(preparation),
            'operation': operation, 'stage': record['spec']['stage']}
        current = store.checkpoint_get_db(db, rid, 'invocation/' + operation)
        if not isinstance(current, dict):
            raise StateConflict('Initial resolver author call already reserved; response is unknown, do not repeat it')
        if (digest(engine.config.load().model_dump(mode='json')) != expected['config_hash']
                or store.checkpoint_get_db(db, rid, key + '/call-preparation') != preparation
                or store.checkpoint_get_db(db, rid, key + '/agent-start') != start
                or current.get('identity') != start['identity']
                or current.get('workspace_access') != digest(expected['access'])
                or current.get('execution_provider', current.get('provider', expected['provider'])) != expected['provider']):
            raise StateConflict('Initial resolver response differs from its original request/schema/source/provider')
        metadata = ImplementationMetadata.model_validate(current['result']).model_dump(mode='json')
        if metadata != current['result'] or artifacts.json(current['artifact']) != metadata:
            raise StateConflict('Initial resolver response artifact differs from its metadata')
        cleanup = store.checkpoint_get_db(db, rid, 'candidate-cleanup/' + record['authoring']['attempt'])
        provider_result = store.checkpoint_get_db(db, rid, 'provider-result/' + operation)
        receipt = current.get('provider_receipt')
        native_cleanup = None
        if isinstance(engine.agent, ProviderRouter):
            if (not isinstance(receipt, dict) or receipt.get('version') != 1
                    or not receipt.get('attempt') or not receipt.get('cleanup_record')
                    or receipt.get('identity') != expected['transport_identity']
                    or receipt.get('artifact') != current['artifact'] or not isinstance(provider_result, dict)
                    or provider_result.get('attempt') != receipt['attempt']
                    or provider_result.get('artifact') != current['artifact']):
                raise StateConflict('Initial resolver response lost its native transport completion')
            native_cleanup = require_cleanup(store, rid, {'attempt': receipt['attempt'], 'operation': operation,
                'stage': record['spec']['stage'], 'provider': expected['provider'],
                'config_hash': expected['effective']['fingerprint']}, db=db)
            if (native_cleanup['input_identity'] != expected['transport_identity']
                    or native_cleanup['supervisor'] != receipt['cleanup_record']
                    or native_cleanup['outcome'] != 'success'):
                raise StateConflict('Initial resolver response native cleanup belongs to another call')
            process_record = Path(native_cleanup['supervisor'])
            if process_record.exists():
                from .process_records import read_record
                if read_record(process_record).get('status') != 'cleaned':
                    raise StateConflict('Initial resolver response still awaits managed cleanup')
            wanted = {'version': 1, 'attempt': record['authoring']['attempt'], 'transport_attempt': receipt['attempt'],
                'status': 'cleaned', 'supervisor': native_cleanup['supervisor'],
                'lease': expected['access']['lease'], 'outcome': 'success'}
            mode = 'native_transport'
        else:
            if receipt is not None or provider_result is not None:
                raise StateConflict('Synthetic initial author cannot borrow a native completion')
            wanted = {'version': 1, 'status': 'cleaned', 'attempt': record['authoring']['attempt'],
                'supervisor': 'controlled-workflow-author', 'lease': expected['access']['lease']}
            mode = 'synthetic_shared_adapter'
        if cleanup != wanted:
            raise StateConflict('Initial resolver response has no exact managed author cleanup')
        return {'version': 1, 'input_hash': digest(record), 'operation': operation, 'mode': mode,
            'start_key': key + '/agent-start', 'start_hash': digest(start),
            'proposal': {'invocation': current, 'provider_result': provider_result},
            'cleanup': cleanup, 'provider_cleanup': native_cleanup}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver response/cleanup evidence is missing or corrupt') from exc


def quiesce_author(engine, rid, record):
    """Publish only a proven stopped-writer image, with its own immutable proof."""
    store = engine.store
    expected = author_response_inputs(engine, record)
    key = record['consumer']['initial_resolution_repair'] + '/quiescence'
    candidate_key = 'workspace-candidate/' + record['candidate']['id']
    writer_key = 'candidate-initial-repair-writer/' + record['candidate']['id']
    with store.connect() as db:
        db.execute('BEGIN')
        proof = require_author_response(engine, rid, record, expected, db=db)
        writer = store.checkpoint_get_db(db, rid, writer_key)
        before = writer['candidate_record']
        after = {**before, 'status': 'QUIESCENT', 'cleanup': proof['cleanup'],
            'writer': {**before['writer'], 'status': 'cleaned'}}
        value = {'version': 1, 'input_hash': digest(record), 'writer': writer,
            'before': before, 'after': after, 'proof': proof}
        completed = store.checkpoint_get_db(db, rid, key)
        if completed is not None:
            current = _author_candidate_image(store, db, rid, key.removesuffix('/quiescence'), record, writer, before)
            if completed != value or store.checkpoint_get_db(db, rid, candidate_key) != current:
                raise StateConflict('Initial resolver completed quiescence changed; do not repair its state')
            return value
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, writer_key) != writer
                or store.checkpoint_get_db(db, rid, candidate_key) != before
                or require_author_response(engine, rid, record, expected, db=db) != proof):
            raise StateConflict('Initial resolver response changed before quiescence publication')
        store._put(db, rid, candidate_key, after)
        store._put(db, rid, key, value)
    return value


def _output_capture_current(engine, db, rid, record, expected, frozen):
    key = record['consumer']['initial_resolution_repair']
    proof = require_author_response(engine, rid, record, expected, db=db)
    quiescence = engine.store.checkpoint_get_db(db, rid, key + '/quiescence')
    if (not quiescence or quiescence['proof'] != proof
            or frozen != {'version': 1, 'input_hash': digest(record), 'quiescence': quiescence,
                'candidate': quiescence['after']}
            or frozen['candidate'] != quiescence['after']):
        raise StateConflict('Initial resolver output capture lost its stopped-author beforeimage')


def _require_output_entries(candidates, record, entries):
    ref = CandidateRef.model_validate(record['candidate'])
    data = record['candidate_record']
    try:
        current = collect(Path(ref.source), sensitive_paths=data['spec']['sensitive_paths'],
            placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
        if _shape(current) != _shape(entries):
            raise StateConflict('Initial resolver captured output bytes, members or modes changed')
        for entry in entries.values():
            if entry['kind'] == 'file':
                raw = candidates.artifacts.bytes(entry['object'])
                if len(raw) != entry['size'] or digest(raw) != entry['hash']:
                    raise StateConflict('Initial resolver captured output archive changed')
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver captured output evidence is missing or corrupt') from exc


def capture_author_output(engine, rid, record):
    """Capture once after real cleanup; unknown captures cannot refresh source."""
    store, artifacts = engine.store, engine.artifacts
    quiescence = quiesce_author(engine, rid, record)
    expected = author_response_inputs(engine, record)
    key = record['consumer']['initial_resolution_repair'] + '/output-capture'
    frozen = {'version': 1, 'input_hash': digest(record), 'quiescence': quiescence,
        'candidate': quiescence['after']}
    with store.connect() as db:
        db.execute('BEGIN')
        _output_capture_current(engine, db, rid, record, expected, frozen)
        reserved = store.checkpoint_get_db(db, rid, key + '/input')
        completed = store.checkpoint_get_db(db, rid, key + '/observation')
        if reserved is not None or completed is not None:
            if (reserved != frozen or not isinstance(completed, dict)
                    or not isinstance(completed.get('entries'), dict)
                    or completed != {'version': 1, 'input': frozen, 'entries': completed.get('entries')}):
                raise StateConflict('Initial resolver output capture is unknown or changed; do not recapture')
            _require_output_entries(engine.authoring.candidates, record, completed['entries'])
            _output_capture_current(engine, db, rid, record, expected, frozen)
            return completed
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _output_capture_current(engine, db, rid, record, expected, frozen)
        if any(store.checkpoint_get_db(db, rid, key + suffix) is not None for suffix in ('/input', '/observation')):
            raise StateConflict('Initial resolver output capture was already reserved')
        store._put(db, rid, key + '/input', frozen)
    ref = CandidateRef.model_validate(record['candidate'])
    data = frozen['candidate']
    entries = collect(Path(ref.source), artifacts, sensitive_paths=data['spec']['sensitive_paths'],
        placeholders=data['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    value = {'version': 1, 'input': frozen, 'entries': entries}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _output_capture_current(engine, db, rid, record, expected, frozen)
        if (store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or store.checkpoint_get_db(db, rid, key + '/observation') is not None):
            raise StateConflict('Initial resolver output capture reservation changed before publication')
        _require_output_entries(engine.authoring.candidates, record, entries)
        _output_capture_current(engine, db, rid, record, expected, frozen)
        store._put(db, rid, key + '/observation', value)
    return value


def _author_seal_value(candidates, db, rid, record, capture):
    from .candidate_workspace import delta
    key = record['consumer']['initial_resolution_repair']
    quiescence = candidates.store.checkpoint_get_db(db, rid, key + '/quiescence')
    frozen_capture = {'version': 1, 'input_hash': digest(record), 'quiescence': quiescence,
        'candidate': quiescence['after'] if quiescence else None}
    if (not quiescence or not isinstance(capture, dict) or not isinstance(capture.get('entries'), dict)
            or capture != {'version': 1, 'input': frozen_capture, 'entries': capture['entries']}
            or candidates.store.checkpoint_get_db(db, rid, key + '/output-capture/input') != frozen_capture
            or candidates.store.checkpoint_get_db(db, rid, key + '/output-capture/observation') != capture):
        raise StateConflict('Initial resolver author seal requires its exact completed output capture')
    ref = CandidateRef.model_validate(record['candidate'])
    before = quiescence['after']
    original = SourceSeal.model_validate(candidates.artifacts.json(before['input_seal']))
    body = SourceSeal(candidate=ref.id, source=ref.source, directory_identity=ref.directory_identity,
        root_mode=ref.directory_mode, origin='author', predecessor=before['input_seal'], entries=capture['entries'],
        cleanup=before['cleanup'], delta=delta(before['baseline']['accepted_entries'], capture['entries']),
        author_delta=delta(original.entries, capture['entries'])).model_dump()
    pointer = candidates.artifacts.reference(body, 'source_seal')
    updated = ref.model_copy(update={'seal': pointer})
    after = {**before, 'status': 'AUTHOR_SEALED', 'ref': updated.model_dump(), 'author_seal': pointer,
        'seals': [*before['seals'], pointer]}
    frozen = {'version': 1, 'input_hash': digest(record), 'capture_hash': digest(capture),
        'before': before, 'body': body, 'seal': pointer}
    return frozen, {**frozen, 'after': after}, updated


def _registered_author_seal(artifacts, db, rid, pointer, body):
    kinds = {row[0] for row in db.execute('SELECT kind FROM artifact_kinds WHERE hash=?', (pointer['hash'],))}
    owners = {row[0] for row in db.execute('SELECT run_id FROM artifact_owners WHERE hash=?', (pointer['hash'],))}
    if not kinds and not owners:
        return False
    try:
        if pointer['kind'] not in kinds or rid not in owners or artifacts.json(pointer) != body:
            raise StateConflict('Initial resolver author seal lost its exact registration/body')
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Registered initial resolver author seal is missing or corrupt; do not regenerate') from exc
    return True


def seal_author_output(engine, rid, record):
    """Publish a fixed seal from the original capture, never recapturing output."""
    capture = capture_author_output(engine, rid, record)
    expected = author_response_inputs(engine, record)
    candidates, store = engine.authoring.candidates, engine.store
    key = record['consumer']['initial_resolution_repair'] + '/source-seal'
    with store.connect() as db:
        db.execute('BEGIN')
        frozen, value, updated = _author_seal_value(candidates, db, rid, record, capture)
        _output_capture_current(engine, db, rid, record, expected, capture['input'])
        _require_output_entries(candidates, record, capture['entries'])
        started = store.checkpoint_get_db(db, rid, key + '/input')
        completed = store.checkpoint_get_db(db, rid, key)
        if completed is not None:
            actual = _prechecked_author_image(candidates, db, rid, record, value['after'])
            if (started != frozen or completed != value or candidates.record(updated) != actual
                    or not _registered_author_seal(candidates.artifacts, db, rid, value['seal'], frozen['body'])):
                raise StateConflict('Completed initial resolver author seal changed')
            return updated
        if started is not None and started != frozen:
            raise StateConflict('Initial resolver author seal input changed')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _output_capture_current(engine, db, rid, record, expected, capture['input'])
        _require_output_entries(candidates, record, capture['entries'])
        if (store.checkpoint_get_db(db, rid, key + '/input') != started
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, candidates._key(updated.id)) != value['before']):
            raise StateConflict('Initial resolver author seal input changed before reservation')
        if started is None:
            store._put(db, rid, key + '/input', frozen)
        registered = _registered_author_seal(candidates.artifacts, db, rid, value['seal'], frozen['body'])
    if not registered and candidates.artifacts.put(frozen['body'], 'source_seal') != value['seal']:
        raise StateConflict('Initial resolver author seal differs from its fixed body')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _output_capture_current(engine, db, rid, record, expected, capture['input'])
        _require_output_entries(candidates, record, capture['entries'])
        if (store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, candidates._key(updated.id)) != value['before']
                or not _registered_author_seal(candidates.artifacts, db, rid, value['seal'], frozen['body'])):
            raise StateConflict('Initial resolver author seal changed before atomic publication')
        store._put(db, rid, candidates._key(updated.id), value['after'])
        store._put(db, rid, key, value)
    return updated


def complete_author_result(engine, rid, record):
    """Finish only the existing author journal, from its original real response."""
    from .authoring import AuthoringOutcome
    from .models import ImplementationMetadata
    updated = seal_author_output(engine, rid, record)
    store, candidates = engine.store, engine.authoring.candidates
    expected = author_response_inputs(engine, record)
    key = record['consumer']['initial_resolution_repair'] + '/author-result'
    writer_key = 'candidate-initial-repair-writer/' + updated.id
    with store.connect() as db:
        db.execute('BEGIN')
        proof = require_author_response(engine, rid, record, expected, db=db)
        writer = store.checkpoint_get_db(db, rid, writer_key)
        value = _author_result_value(store, db, rid, record, writer)
        candidates.verify_seal(updated, updated.seal)
        completed = store.checkpoint_get_db(db, rid, key)
        if completed is not None:
            if completed != value or store.checkpoint_get_db(db, rid, record['authoring_key']) != value['after']:
                raise StateConflict('Completed initial resolver author result changed')
            return AuthoringOutcome(ImplementationMetadata.model_validate(value['proposal']['metadata']), updated)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, record['authoring_key']) != value['before']
                or store.checkpoint_get_db(db, rid, writer_key) != writer
                or _author_result_value(store, db, rid, record, writer) != value
                or require_author_response(engine, rid, record, expected, db=db) != proof):
            raise StateConflict('Initial resolver author result changed before journal publication')
        candidates.verify_seal(updated, updated.seal)
        store._put(db, rid, record['authoring_key'], value['after'])
        store._put(db, rid, key, value)
    return AuthoringOutcome(ImplementationMetadata.model_validate(value['proposal']['metadata']), updated)


def precheck_author_output(engine, rid, record):
    """Publish existing normal precheck semantics, without execution authority."""
    outcome = complete_author_result(engine, rid, record)
    store, candidates = engine.store, engine.authoring.candidates
    expected = author_response_inputs(engine, record)
    key = record['consumer']['initial_resolution_repair'] + '/precheck'
    with store.connect() as db:
        db.execute('BEGIN')
        proof = require_author_response(engine, rid, record, expected, db=db)
        sealed = store.checkpoint_get_db(db, rid, record['consumer']['initial_resolution_repair'] + '/source-seal')
        frozen, value = _precheck_value(candidates, db, rid, record, sealed['after'])
        started, completed = (store.checkpoint_get_db(db, rid, key + suffix) for suffix in ('/input', ''))
        if completed is not None:
            actual = _prechecked_author_image(candidates, db, rid, record, value['before'])
            if (started != frozen or completed != value or candidates.record(outcome.candidate_ref) != actual
                    or not _registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
                raise StateConflict('Completed initial resolver precheck changed')
            return frozen['artifact']
        if started is not None and started != frozen:
            raise StateConflict('Initial resolver precheck changed its original input')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (require_author_response(engine, rid, record, expected, db=db) != proof
                or store.checkpoint_get_db(db, rid, key + '/input') != started
                or store.checkpoint_get_db(db, rid, key) is not None
                or candidates.record(outcome.candidate_ref) != value['before']
                or _precheck_value(candidates, db, rid, record, value['before']) != (frozen, value)):
            raise StateConflict('Initial resolver precheck source or owner changed before reservation')
        if started is None:
            store._put(db, rid, key + '/input', frozen)
        registered = _registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])
    if not registered and candidates.artifacts.put(frozen['body'], 'candidate_precheck') != frozen['artifact']:
        raise StateConflict('Initial resolver precheck artifact differs from its fixed observation')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if (require_author_response(engine, rid, record, expected, db=db) != proof
                or store.checkpoint_get_db(db, rid, key + '/input') != frozen
                or store.checkpoint_get_db(db, rid, key) is not None
                or candidates.record(outcome.candidate_ref) != value['before']
                or _precheck_value(candidates, db, rid, record, value['before']) != (frozen, value)
                or not _registered_author_seal(candidates.artifacts, db, rid, frozen['artifact'], frozen['body'])):
            raise StateConflict('Initial resolver precheck changed before atomic publication')
        store._put(db, rid, candidates._key(outcome.candidate_ref.id), value['after'])
        store._put(db, rid, key, value)
    return frozen['artifact']


def resume_author_result(engine, spec, commit, context, parent, initialization):
    """Known reserved calls cannot fall back to a fresh generic writer on resume."""
    try:
        anchor = spec.contracts.get(ANCHOR)
        record = engine.store.get(spec.run, 'candidate-initial-repair-author/' + (anchor or ''))
        if not record:
            raise StateConflict('Initial resolver author request has no original reservation')
        writer = engine.store.get(spec.run, 'candidate-initial-repair-writer/' + record['candidate']['id'])
        if not writer or writer.get('phase') != 'call_reserved':
            return None
        original = engine.artifacts.json(record['initialization'])
        if (parent is not None or record['spec'] != spec.model_dump() or record['inputs']['base'] != commit
                or context != record['authoring']['context']
                or initialization != {**original, 'receipt': record['initialization']}):
            raise StateConflict('Initial resolver resumed author request differs from its frozen original')
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise StateConflict('Initial resolver author completion evidence is missing or corrupt') from exc
    return complete_author_result(engine, spec.run, record)


@contextmanager
def dispatch_scope(engine, access, operation):
    require_author_call(engine.authoring.candidates, access, operation)
    token = _dispatch.set((engine, access, operation))
    try:
        yield
    finally:
        _dispatch.reset(token)


def require_dispatch(store, stage, context, schema, work, rid, operation, access, *, boundary='entry', identity=None):
    from .candidate_initial_protection import require_dispatch as require_protection_dispatch
    require_protection_dispatch(store, stage, context, schema, work, rid, operation, access, boundary=boundary)
    if access is None or access.mode != 'candidate_write':
        return
    ref = access.candidate if access is not None else None
    if ref is None:
        return
    registered = store.get(ref.run, 'candidate-initial-repair-candidate/' + ref.id)
    if registered is None:
        # The immutable baseline also protects a lost mutable association.
        from .artifacts import ArtifactStore
        if not ArtifactStore(store.root).json(ref.baseline).get('contracts', {}).get(ANCHOR):
            return
    selected = _dispatch.get()
    if selected is None or selected[1:] != (access, operation) or selected[0].store.root != store.root:
        raise StateConflict('Initial resolver author dispatch has no exact owning call scope')
    engine = selected[0]
    validate_author_dispatch(engine, stage, context, schema, work, rid, operation, access)
    if boundary == 'agent':
        record_agent_start(engine, stage, context, schema, work, rid, operation, access, identity)
