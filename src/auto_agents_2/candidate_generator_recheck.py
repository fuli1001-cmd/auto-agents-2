"""One explicitly permitted inspection episode on the original failed directory."""
from .candidate_environment_failure import require_diagnosis_source
from .candidate_workspace import CandidateRef, SourceSeal, _shape, collect
from .faults import StateConflict
from .models import parse_plan
from .review_authority import source_identity
from .util import digest

INPUT_FIELDS = ('version', 'binding', 'previous_owner', 'consumer', 'state', 'task', 'plan', 'base',
                'candidate', 'candidate_record', 'permit_key', 'permit', 'cycle_key', 'cycle',
                'origin_state', 'output_preimages')


def input_hash(value):
    if any(name not in value for name in INPUT_FIELDS):
        raise StateConflict('Generator inspection reservation is incomplete')
    return digest({name: value[name] for name in INPUT_FIELDS})


def reserve(engine, rid, task, base, plan, saved):
    from .candidate_environment_failure import require_owner
    binding = saved.get('candidate_environment_failure')
    if (not binding or binding.get('failure_kind') or saved.get('phase') != 'reverify'
            or saved.get('output_protocol') != 'workspace-files-v1' or saved.get('base') != base
            or engine.store.get(rid, 'develop/task/' + task.id) != saved or parse_plan(engine.store.get(rid, 'plan')) != plan
            or next((row for row in plan.tasks if row.id == task.id), None) != task
            or engine.store.get(rid, 'recovery/active') is not None):
        raise StateConflict('Generator recheck needs its exact dispatched unchanged-plan source and task')
    permit_key = saved.get('recovery_permit')
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={'recheck'})
    if (not permit or permit.get('phase') != 'started'
            or permit.get('outcome') != {'expected_tasks': [task.id], 'tasks': {}}
            or permit.get('source_hash') != binding['source_hash'] or permit.get('plan_hash') != digest(plan.model_dump())
            or permit.get('task_scopes', {}).get(task.id) != task.allowed_paths
            or permit.get('authority_failure', {}).get('evidence', {}).get('candidate_environment_failure') != binding):
        raise StateConflict('Generator recheck lost its exact unused readonly permit')
    candidates, store = engine.authoring.candidates, engine.store
    key = 'candidate-generator-recheck/' + digest([permit_key, binding['observation'], task.id])
    old = store.get(rid, key)
    if old is not None:
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, binding, store.checkpoint_get_db(db, rid, binding['owner']))
        return key, old
    ref = require_diagnosis_source(candidates, binding)
    data = candidates.record(ref)
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    receipt = candidates.artifacts.json(binding['observation']['receipt'])
    intent = receipt['input']['intent']
    if (data['spec']['contracts']['task'] != digest(task.model_dump())
            or data['spec']['contracts']['plan'] != digest(plan.model_dump())
            or intent['generator'] != 'npm-package-lock-only' or len(intent['outputs']) != 1
            or any(name in before.entries for name in intent['outputs']) or receipt['unexpected_paths']
            or data.get('writer', {}).get('status') != 'cleaned' or data.get('acceptance')
            or engine.resources.process_paths()):
        raise StateConflict('Generator recheck lacks exact output preimages or confirmed source cleanup')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    owner = store.get(rid, binding['owner'])
    value = {'version': 1, 'phase': 'reserved', 'binding': binding, 'previous_owner': owner,
        'consumer': saved, 'state': store.get(rid, binding['state_key']), 'task': task.model_dump(),
        'plan': plan.model_dump(), 'base': base, 'candidate': ref.model_dump(), 'candidate_record': data,
        'permit_key': permit_key, 'permit': permit, 'cycle_key': cycle_key, 'cycle': store.get(rid, cycle_key),
        'origin_state': store.task_origin_state(rid), 'output_preimages': {name: None for name in intent['outputs']}}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = require_owner(store, db, rid, binding)
        if (current != owner or owner.get('phase') != 'dispatched'
                or store.checkpoint_get_db(db, rid, key) is not None
                or store.checkpoint_get_db(db, rid, permit_key) != permit
                or store.checkpoint_get_db(db, rid, cycle_key) != value['cycle']
                or store.checkpoint_get_db(db, rid, binding['task_key']) != saved
                or store.checkpoint_get_db(db, rid, binding['state_key']) != value['state']):
            raise StateConflict('Generator inspection owner changed before reservation')
        store._put(db, rid, key, value)
        store._put(db, rid, binding['owner'], {**owner, 'phase': 'generator_recheck', 'inspection': key,
                                            'inspection_input': input_hash(value)})
        store._put(db, rid, candidates._key(ref.id), {**data, 'generator_recheck': key})
    return key, value


def require(store, db, rid, binding, owner):
    from .candidate_workspace import CandidateWorkspace
    if not isinstance(owner, dict):
        raise StateConflict('Generator recheck owner is missing')
    key = owner.get('inspection', '')
    value = store.checkpoint_get_db(db, rid, key, {})
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): data for name, data in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    if (value.get('version') != 1 or value.get('phase') != 'reserved' or value.get('binding') != binding
            or key != 'candidate-generator-recheck/' + digest([value.get('permit_key'), binding['observation'], value.get('task', {}).get('id')])
            or owner != {**value.get('previous_owner', {}), 'phase': 'generator_recheck', 'inspection': key,
                         'inspection_input': input_hash(value)}
            or any(get(name) != data for name, data in value.get('previous_owner', {}).get('controls', {}).items())
            or get(binding['task_key']) != value.get('consumer') or get(binding['state_key']) != value.get('state')
            or get(value.get('permit_key', '')) != value.get('permit') or get(value.get('cycle_key', '')) != value.get('cycle')
            or get('plan') != value.get('plan') or get('recovery/active') is not None
            or source_identity(get) != binding['authority_sources'] or origins != value.get('origin_state')):
        raise StateConflict('Generator recheck lost its frozen task/source/permit/cycle/budget inputs')
    candidates = CandidateWorkspace(store, None)
    require_scene(candidates, rid, key, value)
    return value


def require_scene(candidates, rid, key, value):
    from pathlib import Path

    from .candidate_environment_failure import failure_archive
    binding = value['binding']
    ref = CandidateRef.model_validate(value['candidate'])
    if (value['candidate'] != binding['candidate'] or value['candidate_record'] != binding['candidate_record']
            or value['base'] != binding['candidate_record']['baseline']['commit']
            or value['consumer'] != value['previous_owner']['consumer']
            or value['state'] != value['previous_owner']['task_state']
            or value['origin_state'] != binding['origin_state']
            or value['permit_key'] != value['previous_owner']['permit']
            or value['candidate_record']['spec']['contracts']['task'] != digest(value['task'])
            or value['candidate_record']['spec']['contracts']['plan'] != digest(value['plan'])
            or candidates.record(ref) != {**value['candidate_record'], 'generator_recheck': key}
            or candidates.store.get(rid, binding['observation']['key']) != binding['capture_record']
            or candidates.store.get(rid, 'candidate-environment/' + ref.id) != binding['environment']):
        raise StateConflict('Generator inspection changed its candidate or original failure/environment history')
    receipt, failed = failure_archive(candidates, ref, binding['capture_record'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    outputs = receipt['input']['intent']['outputs']
    if (receipt['source'] != binding['source'] or receipt['unexpected_paths']
            or receipt['input']['intent']['generator'] != 'npm-package-lock-only' or len(outputs) != 1
            or any(name in before.entries for name in outputs)
            or value['output_preimages'] != {name: None for name in outputs}):
        raise StateConflict('Generator inspection original archive changed')
    restoration = candidates.store.get(rid, key + '/restore')
    if restoration:
        return restoration_scene(candidates, rid, key, value, restoration, before, failed)
    expected = failed
    actual = collect(Path(ref.source), sensitive_paths=value['candidate_record']['spec']['sensitive_paths'],
        placeholders=value['candidate_record']['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    if _shape(actual) != _shape(expected.entries):
        raise StateConflict('Generator inspection source changed outside its exact restoration receipt')


def require_execution(candidates, ref, data):
    raise StateConflict('Generator inspection has no single-command execution reservation yet')


def _identity(info):
    import stat
    return [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size, info.st_mtime_ns, info.st_nlink]


def _control(candidates, rid, key, value):
    return candidates.store.root / 'candidate-control' / rid / value['candidate']['id'] / ('recheck-' + digest(key)[:20])


def restoration_scene(candidates, rid, key, value, restoration, before, failed):
    import os
    import stat
    from pathlib import Path

    from .safe_files import directory_fd, regular_file
    ref = CandidateRef.model_validate(value['candidate'])
    output = next(iter(value['output_preimages']))
    control = _control(candidates, rid, key, value)
    if (restoration.get('version') != 1 or restoration.get('input') != input_hash(value)
            or restoration.get('output') != output or restoration.get('quarantine') != str(control / 'failed-output')
            or restoration.get('failed_entry') != failed.entries[output]
            or restoration.get('phase') not in {'prepared', 'completed'}
            or control != control.resolve()):
        raise StateConflict('Generator output restoration lost its exact declared input')
    with directory_fd(control) as folder:
        if [os.fstat(folder).st_dev, os.fstat(folder).st_ino] != restoration['control_identity']:
            raise StateConflict('Generator output quarantine directory was replaced')
        archived = (control / 'failed-output').exists()
        if archived:
            with regular_file(folder, 'failed-output') as stream:
                raw = stream.read()
                if (_identity(os.fstat(stream.fileno())) != restoration['leaf_identity']
                        or len(raw) != failed.entries[output]['size'] or digest(raw) != failed.entries[output]['hash']):
                    raise StateConflict('Generator output quarantine differs from the retained failure postimage')
    actual = collect(Path(ref.source), sensitive_paths=value['candidate_record']['spec']['sensitive_paths'],
        placeholders=value['candidate_record']['placeholders'], expected_root=[*ref.directory_identity, ref.directory_mode])
    if archived and _shape(actual) == _shape(before.entries):
        return 'restored'
    if not archived and restoration['phase'] == 'prepared' and _shape(actual) == _shape(failed.entries):
        path = Path(ref.source) / output
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream:
            info = os.fstat(parent)
            parent_identity = [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_ctime_ns]
            if parent_identity == restoration['parent_identity'] and _identity(os.fstat(stream.fileno())) == restoration['leaf_identity']:
                return 'not_moved'
    raise StateConflict('Generator output restoration has an unknown or changed filesystem outcome')


def _move(src, source, dst, target):
    import ctypes
    import os
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src, os.fsencode(source), dst, os.fsencode(target), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.fsync(src)
    os.fsync(dst)


def restore_outputs(engine, rid, task, base, plan, saved):
    import os
    import stat
    from pathlib import Path

    from .candidate_environment_failure import failure_archive
    from .safe_files import directory_fd, regular_file
    key, value = reserve(engine, rid, task, base, plan, saved)
    candidates, store = engine.authoring.candidates, engine.store
    ref = CandidateRef.model_validate(value['candidate'])
    _, failed = failure_archive(candidates, ref, value['binding']['capture_record'])
    before = SourceSeal.model_validate(candidates.artifacts.json(ref.seal))
    output = next(iter(value['output_preimages']))
    path, control = Path(ref.source) / output, _control(candidates, rid, key, value)
    restore_key = key + '/restore'
    restoration = store.get(rid, restore_key)
    if restoration is None:
        if control.exists() or control != control.resolve():
            raise StateConflict('Generator restoration has an unowned quarantine preimage')
        control.mkdir(mode=0o700)
        resource = engine.resources.register(control, 'candidate_control', rid)
        hold = engine.resources.hold(control, 'retained failed generator output', rid)
        with directory_fd(path.parent) as parent, regular_file(parent, path.name) as stream, directory_fd(control) as folder:
            info = os.fstat(parent)
            raw = stream.read()
            leaf = os.fstat(stream.fileno())
            if leaf.st_nlink != 1 or len(raw) != failed.entries[output]['size'] or digest(raw) != failed.entries[output]['hash']:
                raise StateConflict('Generator output changed before its exact restoration intent')
            restoration = {'version': 1, 'phase': 'prepared', 'input': input_hash(value), 'output': output,
                'quarantine': str(control / 'failed-output'), 'failed_entry': failed.entries[output],
                'leaf_identity': _identity(leaf),
                'parent_identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_ctime_ns],
                'control_identity': [os.fstat(folder).st_dev, os.fstat(folder).st_ino], 'resource': resource, 'hold': hold}
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
            if store.checkpoint_get_db(db, rid, restore_key) is not None:
                raise StateConflict('Generator output already has a restoration owner')
            store._put(db, rid, restore_key, restoration)
    scene = restoration_scene(candidates, rid, key, value, restoration, before, failed)
    if scene == 'not_moved':
        with directory_fd(path.parent) as parent, directory_fd(control) as folder:
            with store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
                if (store.checkpoint_get_db(db, rid, restore_key) != restoration
                        or restoration_scene(candidates, rid, key, value, restoration, before, failed) != 'not_moved'):
                    raise StateConflict('Generator restoration owner or receipt changed before the move')
                parent_info, control_info = os.fstat(parent), os.fstat(folder)
                if ([parent_info.st_dev, parent_info.st_ino, stat.S_IMODE(parent_info.st_mode),
                     parent_info.st_mtime_ns, parent_info.st_ctime_ns] != restoration['parent_identity']
                        or [control_info.st_dev, control_info.st_ino] != restoration['control_identity']):
                    raise StateConflict('Actual restoration parent/control descriptors changed')
                with regular_file(parent, path.name) as stream:
                    if _identity(os.fstat(stream.fileno())) != restoration['leaf_identity']:
                        raise StateConflict('Generator output identity changed before restoration')
                    _move(parent, path.name, folder, 'failed-output')
                    try:
                        moved_info = os.stat('failed-output', dir_fd=folder, follow_symlinks=False)
                        if not stat.S_ISREG(moved_info.st_mode) or _identity(moved_info) != restoration['leaf_identity']:
                            raise StateConflict('Moved output is a concurrent replacement')
                        with regular_file(folder, 'failed-output') as moved:
                            if _identity(os.fstat(moved.fileno())) != restoration['leaf_identity']:
                                raise StateConflict('Moved output changed while opening')
                    except (OSError, ValueError, StateConflict) as exc:
                        try:
                            _move(folder, 'failed-output', parent, path.name)
                        except OSError:
                            # Atomic NOREPLACE itself checks the FD-relative name.
                            # Keep the quarantine and any new original-name entry.
                            pass
                        raise StateConflict('Concurrent output replacement was preserved; restoration cannot continue') from exc
    if restoration_scene(candidates, rid, key, value, restoration, before, failed) != 'restored':
        raise StateConflict('Generator output restoration has not reached its exact preimage')
    complete = {**restoration, 'phase': 'completed'}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require(store, db, rid, value['binding'], store.checkpoint_get_db(db, rid, value['binding']['owner']))
        if store.checkpoint_get_db(db, rid, restore_key) != restoration:
            raise StateConflict('Generator restoration producer changed before completion')
        if complete != restoration:
            store._put(db, rid, restore_key, complete)
    return key, complete
