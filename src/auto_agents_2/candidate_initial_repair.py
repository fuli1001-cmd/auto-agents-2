"""Prepare an unchanged failed resolver source for a distinct scoped successor.

This input receipt grants no writer, installation retry, gate or acceptance.
"""
import os
from copy import deepcopy
from pathlib import Path

from .candidate_environment_failure import require_owner
from .candidate_workspace import CandidateRef, directory_identity
from .faults import StateConflict
from .models import parse_plan
from .private_merge import public_tree
from .safe_files import directory_fd
from .util import digest
from .workspace import CandidateGit

PREFIX = 'candidate-initial-repair-input/'
KIND = 'failed_initial_resolution_repair_input'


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
