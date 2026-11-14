"""Exact inputs for a dispatched historical successor inspection, never an author."""
import re
import stat
from contextvars import ContextVar
from pathlib import Path

from .candidate_workspace import CandidateRef, collect, directory_identity
from .faults import StateConflict
from .models import parse_plan
from .plan_revision import descendants
from .review_authority import source_identity
from .safe_files import read_regular
from .skill_origin import observe_git
from .util import digest
from .workspace import CandidateGit, path_allowed, source_manifest, source_manifest_hash

_execution = ContextVar('legacy_successor_execution', default=None)


def inputs(engine, rid, task, base, plan, saved):
    store = engine.store
    old = saved.get('previous_evidence', {})
    old_commit = old.get('commit', '')
    if (saved.get('phase') != 'reverify' or any(saved.get(name) for name in
            ('output_protocol', 'candidate', 'workspace', 'source_hash', 'implementation', 'patch', 'commit'))
            or any(old.get(name) for name in ('output_protocol', 'candidate', 'workspace', 'patch'))
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', old_commit)
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', base)
            or store.get(rid, 'develop/task/' + task.id) != saved
            or parse_plan(store.get(rid, 'plan')) != plan
            or next((row for row in plan.tasks if row.id == task.id), None) != task):
        raise StateConflict('Historical successor inspection needs an exact commit-only retained acceptance')
    permit_key = saved.get('recovery_permit')
    permit = engine.recovery_policy.validate_consumption(rid, permit_key, expected={'repair'})
    if not permit:
        raise StateConflict('Historical successor inspection lacks its dispatched repair obligation')
    cycle_key = 'recovery/cycles/' + permit['cycle_id']
    cycle = store.get(rid, cycle_key, {})
    completed_key = f"recovery/completed/{cycle.get('failure_id')}/{cycle.get('observation')}"
    completed = store.get(rid, completed_key, {})
    selected = permit['action'].get('task_ids', [])
    task_key, state_key = 'develop/task/' + task.id, 'task_state/' + task.id
    state = store.get(rid, state_key, {})
    if (permit.get('phase') != 'started' or permit.get('plan_hash') != digest(plan.model_dump())
            or completed.get('phase') != 'dispatched' or completed.get('permit') != permit_key
            or completed.get('decision') != permit['action']
            or completed.get('previous_tasks', {}).get(task_key) != old
            or completed.get('failure') != permit.get('authority_failure')
            or saved.get('observation_id') != ['recheck', cycle.get('failure_id'), cycle.get('observation'), task.id]
            or task.id in selected or task.id not in descendants(plan, selected)
            or task.id not in permit.get('outcome', {}).get('expected_tasks', [])
            or task.id in permit.get('outcome', {}).get('tasks', {})
            or state.get('implementation') != 'accepted' or state.get('evidence') != 'stale'
            or saved.get('revision') != state.get('revision') or len(selected) != 1):
        raise StateConflict('Historical readonly obligation differs from its exact dependency invalidation receipt')
    target = selected[0]
    producer = store.get(rid, 'develop/task/' + target, {})
    result = permit.get('outcome', {}).get('tasks', {}).get(target, {})
    if (result.get('status') != 'verified' or result.get('commit') != producer.get('commit')
            or result.get('source_hash') != producer.get('source_hash')
            or producer.get('recovery_permit') != permit_key or producer.get('output_protocol') != 'workspace-files-v1'
            or producer.get('review', {}).get('approved') is not True or target not in store.get(rid, 'develop/done', [])):
        raise StateConflict('Historical inspection must follow the actual completed scoped repair')
    predecessor_ref = CandidateRef.model_validate(producer['candidate'])
    accepted = engine.authoring.candidates.execution_state(predecessor_ref)
    target_task = next(row for row in plan.tasks if row.id == target)
    target_state = store.get(rid, 'task_state/' + target, {})
    spec = accepted['spec']
    receipt = engine.authority.receipt(rid, producer['review'])
    review_key = 'develop/task/' + target + '/candidate-review/' + digest([
        predecessor_ref.seal, producer.get('observation_id'), permit_key])
    if (accepted.get('commit') != result['commit'] or not accepted.get('acceptance')
            or predecessor_ref.run != rid or accepted.get('ref') != predecessor_ref.model_dump()
            or target_state.get('implementation') != 'accepted' or target_state.get('evidence') != 'valid'
            or spec['run'] != rid or spec['task'] != target or spec['origin'] != (target_task.origin_id or target)
            or spec['allowed_paths'] != target_task.allowed_paths or permit['task_scopes'].get(target) != target_task.allowed_paths
            or spec['contracts'].get('task') != digest(target_task.model_dump())
            or spec['contracts'].get('plan') != digest(plan.model_dump()) or spec['contracts'] != producer.get('contracts')
            or not engine.authority.reusable(rid, producer['review']) or receipt.get('operation') != review_key
            or receipt.get('basis', {}).get('scope') != 'implementation'
            or receipt['basis'].get('source_hash') != producer['source_hash']
            or receipt['basis'].get('source_identity') != engine.authority.identity(rid)):
        raise StateConflict('Historical inspection predecessor lacks its real candidate acceptance')
    reviewed = engine.artifacts.json(engine.artifacts.json(accepted['gates']['implementation_review'])['evidence'][0])
    checked = engine.artifacts.json(engine.artifacts.json(accepted['gates']['formal_checks'])['evidence'][0])
    if (reviewed.get('result') != producer['review'] or checked.get('checks') != producer.get('checks')
            or checked.get('binding', {}).get('candidate') != producer['candidate']):
        raise StateConflict('Historical inspection predecessor evidence differs from its accepted gates')
    integration = store.root / 'worktrees' / rid / 'integration'
    if (integration != integration.resolve() or not integration.is_dir()
            or observe_git(integration, 'rev-parse', '--show-toplevel') != str(integration)):
        raise StateConflict('Historical inspection integration is not the exact clean controller baseline')
    controller = CandidateGit(engine.project, integration, store.root / 'candidate-control' / rid / 'legacy-inspection-observer', readonly=True)
    if (Path(observe_git(integration, 'rev-parse', '--path-format=absolute', '--git-common-dir')) != controller.git_dir
            or observe_git(integration, 'rev-parse', 'HEAD') != base
            or observe_git(integration, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching')
            or any(row[0] != 'H' for row in observe_git(integration, 'ls-files', '-v', '-z').split('\0') if row)):
        raise StateConflict('Historical integration Git identity, source or index flags changed')
    for ancestor in (old_commit, result['commit']):
        status, _ = controller.run('merge-base', '--is-ancestor', ancestor, base, return_status=True)
        if status != 0:
            raise StateConflict('Historical inspection lost accepted baseline ancestry')
    if controller.tree(base) != controller.tree(result['commit']):
        raise StateConflict('Historical inspection baseline contains changes beyond its single accepted repair')
    parents = controller.run('rev-list', '--parents', '-n', '1', base).decode().split()[1:]
    if base != result['commit'] and parents != [accepted['baseline']['commit'], result['commit']]:
        raise StateConflict('Historical inspection integration is not the accepted repair or its exact merge')
    old_entries, incoming = controller.entries(old_commit), controller.entries(base)
    if ({name: entry for name, entry in old_entries.items() if path_allowed(name, task.allowed_paths)}
            != {name: entry for name, entry in incoming.items() if path_allowed(name, task.allowed_paths)}):
        raise StateConflict('A historical readonly successor cannot adopt changes to its implementation scope')
    root = [*directory_identity(integration), stat.S_IMODE(integration.stat().st_mode)]
    marker = integration / '.git'
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict('Historical integration Git marker changed type')
    marker_binding = {'identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                      'hash': digest(read_regular(marker, 4096))}
    entries = collect(integration, sensitive_paths=engine.config.load().sensitive_paths,
                      expected_root=root, legacy_git_marker=marker_binding)
    if any(row['kind'] not in {'file', 'directory'} for row in entries.values()):
        raise StateConflict('Historical inspection input has an unsupported source entry')
    directories = {parent.as_posix() for name in incoming for parent in Path(name).parents if parent != Path('.')}
    if set(entries) != set(incoming) | directories:
        raise StateConflict('Historical inspection actual membership differs from the accepted Git tree')
    for name, entry in entries.items():
        if entry['kind'] == 'directory':
            if name not in directories or entry['mode'] != 0o755:
                raise StateConflict('Historical inspection directory mode differs from a Git materialized baseline')
        else:
            expected = incoming.get(name, {})
            if (expected.get('kind') != 'blob' or expected.get('mode') not in {'100644', '100755'}
                    or entry['mode'] != (0o755 if expected['mode'] == '100755' else 0o644)
                    or entry['hash'] != digest(controller.blob(expected['oid']))):
                raise StateConflict('Historical inspection actual bytes/modes differ from the accepted Git tree')
    if any((store.root / 'worktrees' / rid).glob(task.id + '-*')) or engine.resources.process_paths():
        raise StateConflict('Historical task has retained source or unresolved managed processes; do not reconstruct it')
    return {'version': 1, 'task': task.model_dump(), 'plan': plan.model_dump(), 'base': base,
        'consumer': saved, 'old_acceptance': old, 'state': state, 'permit_key': permit_key, 'permit': permit,
        'cycle_key': cycle_key, 'cycle': cycle, 'completed_key': completed_key, 'completed': completed,
        'predecessor_key': 'develop/task/' + target, 'predecessor': producer, 'predecessor_candidate': accepted,
        'predecessor_state_key': 'task_state/' + target, 'predecessor_state': target_state,
        'predecessor_review_key': 'authority/reviews/' + digest(producer['review']), 'predecessor_review': receipt,
        'done': store.get(rid, 'develop/done', []), 'authority_sources': engine.authority.identity(rid),
        'origin_state': store.task_origin_state(rid), 'integration': str(integration), 'root': root,
        'git_marker': marker_binding, 'entries': entries,
        'source_hash': source_manifest_hash(source_manifest(integration, git_observer=observe_git))}


def reserve(engine, rid, task, base, plan, saved):
    frozen = inputs(engine, rid, task, base, plan, saved)
    key = 'legacy-successor-inspection/' + digest([saved['recovery_permit'], task.id, saved['observation_id'], base])
    store = engine.store
    previous = store.get(rid, key)
    if previous is not None:
        if previous.get('phase') != 'reserved' or previous.get('input') != frozen:
            raise StateConflict('Historical successor inspection reservation changed')
        wire = engine.artifacts.bytes(previous['original_wire'])
        record = previous
    else:
        with store.connect() as db:
            wire = store.checkpoint_wire_bytes_db(db, rid, 'develop/task/' + task.id)
        original_wire = engine.artifacts.put(wire, 'legacy_successor_input_wire')
        record = {'version': 1, 'phase': 'reserved', 'input': frozen, 'original_wire': original_wire}
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        reservation_guard(engine, db, rid, key, record, previous)
        if previous is None:
            store._put(db, rid, key, record)
    return key, record


def reservation_guard(engine, db, rid, key, record, expected, *, progress=False):
    from .models import TaskSpec
    store, frozen = engine.store, record['input']
    task, plan, saved = TaskSpec.model_validate(frozen['task']), parse_plan(frozen['plan']), frozen['consumer']
    wire = engine.artifacts.bytes(record['original_wire'])
    def get(name):
        return store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else store.checkpoint_get_db(db, rid, name)
    origins = {'origins': get('task_origins') or {}, 'budgets': {
        name.removeprefix('rounds/'): value for name, value in store.checkpoint_rows_db(db, rid, prefix='rounds/')
        if name != 'rounds/delivery'}}
    expected_origins = progress_origins(engine, db, rid, key, record) if progress else frozen['origin_state']
    if (key != reservation_key(frozen) or get(key) != expected or get('develop/task/' + task.id) != saved
            or get('task_state/' + task.id) != frozen['state']
            or get(frozen['permit_key']) != frozen['permit'] or get(frozen['cycle_key']) != frozen['cycle']
            or get(frozen['completed_key']) != frozen['completed']
            or get(frozen['predecessor_key']) != frozen['predecessor'] or get('develop/done') != frozen['done']
            or get(frozen['predecessor_state_key']) != frozen['predecessor_state']
            or get(frozen['predecessor_review_key']) != frozen['predecessor_review']
            or get('workspace-candidate/' + frozen['predecessor']['candidate']['id']) != frozen['predecessor_candidate']
            or source_identity(get) != frozen['authority_sources'] or origins != expected_origins
            or store.checkpoint_wire_bytes_db(db, rid, 'develop/task/' + task.id) != wire):
        raise StateConflict('Historical successor inspection inputs changed before reservation')
    if inputs(engine, rid, task, frozen['base'], plan, saved) != {**frozen, 'origin_state': expected_origins}:
        raise StateConflict('Historical successor source changed before reservation')


def reservation_key(value):
    return 'legacy-successor-inspection/' + digest([
        value['permit_key'], value['task']['id'], value['consumer']['observation_id'], value['base']])


def source_path(engine, rid, value):
    return engine.store.root / 'worktrees' / rid / ('readonly-' + value['task']['id'] + '-' + digest(reservation_key(value))[:16])


def materialize(engine, rid, task, base, plan, saved):
    """Materialize only the reserved accepted tree; never replay a partial copy."""
    import os

    from .safe_files import directory_fd
    key = 'legacy-successor-inspection/' + digest([saved['recovery_permit'], task.id, saved['observation_id'], base])
    source_key = key + '/source'
    existing = engine.store.get(rid, source_key)
    if existing is None:
        key, reserved = reserve(engine, rid, task, base, plan, saved)
        work = source_path(engine, rid, reserved['input'])
        if work.exists() or work != work.resolve():
            raise StateConflict('Historical inspection reconstruction has an unowned source path')
        creating = {'version': 1, 'phase': 'creating', 'input': digest(reserved), 'workspace': str(work)}
        with engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if engine.store.checkpoint_get_db(db, rid, source_key) is not None:
                raise StateConflict('Historical inspection reconstruction is already owned')
            reservation_guard(engine, db, rid, key, reserved, reserved)
            engine.store._put(db, rid, source_key, creating)
        work.mkdir(mode=reserved['input']['root'][2])
        with directory_fd(work) as fd:
            os.fchmod(fd, reserved['input']['root'][2])
            root = [os.fstat(fd).st_dev, os.fstat(fd).st_ino, stat.S_IMODE(os.fstat(fd).st_mode)]
        building = {**creating, 'phase': 'building', 'root': root}
        with engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            reservation_guard(engine, db, rid, key, reserved, reserved)
            if (engine.store.checkpoint_get_db(db, rid, source_key) != creating
                    or engine.store.checkpoint_get_db(db, rid, key + '/root') is not None):
                raise StateConflict('Historical inspection root reservation changed')
            engine.store._put(db, rid, key + '/root', {'version': 1, 'input': digest(reserved),
                'workspace': str(work), 'root': root})
            engine.store._put(db, rid, source_key, building)
        engine.resources.register(work, 'worktree', rid)
        # Detached registration does not run checkout filters or hooks. Files
        # below are controller initialization from raw committed blobs.
        observe_git(engine.project, 'worktree', 'add', '--detach', '--no-checkout', str(work), base)
        controller = CandidateGit(engine.project, work, engine.store.root / 'candidate-control' / rid / 'legacy-inspection-observer', readonly=True)
        owned_git = Path(observe_git(work, 'rev-parse', '--path-format=absolute', '--git-dir'))
        if (owned_git != owned_git.resolve() or not owned_git.is_relative_to(controller.git_dir / 'worktrees')
                or observe_git(work, 'rev-parse', '--show-toplevel') != str(work)
                or observe_git(work, 'rev-parse', '--path-format=absolute', '--git-common-dir') != str(controller.git_dir)):
            raise StateConflict('Historical reconstruction lost its newly registered controller Git directory')
        entries = controller.entries(base)
        with directory_fd(work) as root_fd:
            if [os.fstat(root_fd).st_dev, os.fstat(root_fd).st_ino, stat.S_IMODE(os.fstat(root_fd).st_mode)] != root:
                raise StateConflict('Historical reconstruction root was replaced before population')
            for name, entry in sorted(entries.items()):
                _publish_blob(root_fd, name, controller.blob(entry['oid']), 0o755 if entry['mode'] == '100755' else 0o644)
        # Explicit per-worktree index; a replaced source .git file cannot redirect
        # this controller operation to another repository/index.
        # The observer remains incapable of writes. This separately verified
        # per-worktree directory owns the one materialization index operation.
        writer = CandidateGit(engine.project, work, owned_git)
        writer.run('read-tree', base, git_dir=owned_git, index=owned_git / 'index')
        existing = building
    else:
        reserved = engine.store.get(rid, key)
        if existing.get('phase') not in {'building', 'ready'} or existing.get('input') != digest(reserved):
            raise StateConflict('Historical inspection reconstruction outcome is unknown; do not repeat it')
        with engine.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            reservation_guard(engine, db, rid, key, reserved, reserved, progress=True)
            if engine.store.checkpoint_get_db(db, rid, source_key) != existing:
                raise StateConflict('Historical source producer changed before reentry')
        work = Path(existing['workspace'])
    observed = verify_materialization(engine, rid, reserved, existing)
    ready = {**existing, 'phase': 'ready', **observed}
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        reservation_guard(engine, db, rid, key, reserved, reserved, progress=True)
        if (engine.store.checkpoint_get_db(db, rid, source_key) != existing
                or verify_materialization(engine, rid, reserved, existing) != observed):
            raise StateConflict('Historical inspection changed before source completion publication')
        if ready != existing:
            engine.store._put(db, rid, source_key, ready)
    return key, ready


def _publish_blob(root, name, raw, mode):
    """Initialize a new leaf atomically, without overwriting a concurrent file."""
    import ctypes
    import os

    from .util import identifier
    parent = os.dup(root)
    try:
        parts = Path(name).parts
        if Path(name).is_absolute() or any(part in {'..', '.git'} for part in parts):
            raise StateConflict('Historical initialization has an unsafe committed path')
        for part in parts[:-1]:
            try:
                os.mkdir(part, mode=0o755, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
        temporary = identifier('.initializing')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(parent, os.fsencode(temporary), parent, os.fsencode(parts[-1]), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))  # Preserve both unknown/concurrent files; no overwrite/cleanup guess.
        os.fsync(parent)
    finally:
        os.close(parent)


def verify_materialization(engine, rid, reserved, source):
    work = Path(source['workspace'])
    root = source['root']
    value = reserved['input']
    original_root = engine.store.get(rid, reservation_key(value) + '/root')
    if (work != source_path(engine, rid, value) or work != work.resolve()
            or source.get('input') != digest(reserved)
            or original_root != {'version': 1, 'input': digest(reserved), 'workspace': str(work), 'root': root}
            or [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)] != root
            or root[2] != value['root'][2]
            or observe_git(work, 'rev-parse', '--show-toplevel') != str(work)
            or observe_git(work, 'rev-parse', '--path-format=absolute', '--git-common-dir')
                != observe_git(engine.project, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            or observe_git(work, 'rev-parse', 'HEAD') != value['base']
            or observe_git(work, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching')
            or any(row[0] != 'H' for row in observe_git(work, 'ls-files', '-v', '-z').split('\0') if row)):
        raise StateConflict('Historical inspection reconstruction lacks its exact root and accepted tree')
    marker = work / '.git'
    info = marker.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        raise StateConflict('Historical reconstructed Git marker is invalid')
    marker_binding = {'identity': [info.st_dev, info.st_ino, stat.S_IMODE(info.st_mode), info.st_size],
                      'hash': digest(read_regular(marker, 4096))}
    if source.get('git_marker') not in (None, marker_binding):
        raise StateConflict('Historical reconstruction Git marker was replaced')
    entries = collect(work, sensitive_paths=engine.config.load().sensitive_paths, expected_root=root,
                      legacy_git_marker=marker_binding)
    if entries != value['entries']:
        raise StateConflict('Historical reconstruction bytes, membership or modes differ from the frozen accepted input')
    return {'git_marker': marker_binding,
            'source_hash': source_manifest_hash(source_manifest(work, git_observer=observe_git))}


def eligible(saved):
    return bool(saved.get('legacy_successor_inspection') or (saved.get('phase') == 'reverify'
        and saved.get('recovery_permit') and saved.get('previous_evidence', {}).get('commit')
        and not any(saved.get(name) for name in ('output_protocol', 'candidate', 'workspace', 'source_hash'))))


def _advance(engine, rid, key, record, source, previous, value):
    with engine.store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        reservation_guard(engine, db, rid, key, record, record, progress=True)
        if (engine.store.checkpoint_get_db(db, rid, key + '/execution') != previous
                or engine.store.checkpoint_get_db(db, rid, key + '/source') != source):
            raise StateConflict('Historical inspection execution producer changed')
        verify_materialization(engine, rid, record, source)
        engine.store._put(db, rid, key + '/execution', value)


def progress_origins(engine, db, rid, key, record):
    from copy import deepcopy
    origins = deepcopy(record['input']['origin_state'])
    task = record['input']['task']
    origin = task.get('origin_id') or task['id']
    token = record['input']['consumer']['observation_id']
    observation = engine.store.checkpoint_get_db(db, rid, 'automation/observations/' + origin + '/' + digest(token))
    if observation is None:
        return origins
    before = origins['budgets'][origin]
    execution = engine.store.checkpoint_get_db(db, rid, key + '/execution', {})
    if (observation.get('token') != token or observation.get('phase') != 'checks'
            or observation.get('context') != {'legacy_successor_inspection': key, 'execution': digest(execution)}
            or observation.get('budget_before') != before
            or observation.get('budget_after') != {**before, 'stalled': observation.get('state', {}).get('stalled', 0)}
            or observation.get('state') != engine.store.checkpoint_get_db(db, rid, 'automation/progress/' + origin)):
        raise StateConflict('Historical inspection progress is not its exact owned budget observation')
    origins['budgets'][origin] = observation['budget_after']
    return origins


def validate_progress(store, db, rid, context, budget, token, approved, phase):
    key = (context or {}).get('legacy_successor_inspection')
    if not key:
        return
    scope = _execution.get()
    if not scope or scope[1:] != (rid, key) or scope[0].store.root != store.root:
        raise StateConflict('Historical inspection progress lacks its executing controller scope')
    engine = scope[0]
    record = store.checkpoint_get_db(db, rid, key)
    execution = store.checkpoint_get_db(db, rid, key + '/execution')
    task = record['input']['task']
    origin = task.get('origin_id') or task['id']
    if (context.get('execution') != digest(execution) or execution.get('phase') not in {'reviewed', 'rejected'}
            or budget != record['input']['origin_state']['budgets'][origin]
            or token != record['input']['consumer']['observation_id'] or phase != 'checks'
            or approved != (execution['phase'] == 'reviewed')):
        raise StateConflict('Historical inspection progress lacks completed checks/review')
    reservation_guard(engine, db, rid, key, record, record)
    verify_materialization(engine, rid, record, store.checkpoint_get_db(db, rid, key + '/source'))


def validate_publication(store, db, rid, updates):
    for result_key, terminal in updates.items():
        if not result_key.startswith('legacy-successor-inspection/') or not result_key.endswith('/result'):
            continue
        key = result_key.removesuffix('/result')
        scope = _execution.get()
        if not scope or scope[1:] != (rid, key) or scope[0].store.root != store.root:
            raise StateConflict('Historical inspection publication lacks its exact controller scope')
        engine = scope[0]
        record = store.checkpoint_get_db(db, rid, key)
        reservation_guard(engine, db, rid, key, record, record, progress=True)
        source = store.checkpoint_get_db(db, rid, key + '/source')
        verify_materialization(engine, rid, record, source)
        execution = store.checkpoint_get_db(db, rid, key + '/execution')
        if terminal.get('execution') != execution or terminal.get('source') != source:
            raise StateConflict('Historical inspection terminal lost its exact source and evidence producer')
        require_evidence(engine, rid, key, record, source, execution,
                         get=lambda name: store.checkpoint_get_db(db, rid, name))
        expected = terminal_updates(engine, rid, key, record, source, execution)
        if updates != expected:
            raise StateConflict('Historical inspection terminal postimages differ from its checked outcome')


def require_evidence(engine, rid, key, record, source, execution, *, get=None):
    """Recheck reviewed reports/inputs and the exact independent authority receipt."""
    from .check_production import observe
    from .environment import Environment
    from .evidence import reusable
    from .models import CheckResult, TaskSpec
    from .verification import passed
    from .workflow_authority import review_candidate
    from .workspace import manifest_observation
    get = get or (lambda name: engine.store.get(rid, name))
    task, plan = TaskSpec.model_validate(record['input']['task']), parse_plan(record['input']['plan'])
    raw = execution['environment']
    environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
    work = Path(source['workspace'])
    with manifest_observation([work], observe_git):
        if not engine.environments.valid(environment.prefix, environment.fingerprint):
            raise StateConflict('Historical inspection environment evidence changed')
        commands = engine._task_commands(rid, task, work, plan)
        checks = [CheckResult.model_validate(row) for row in execution['checks']]
        observation = get('develop/review-evidence/' + task.id) or {}
        if (observation.get('phase') not in {'pending', 'consumed'}
                or observation.get('observation') != digest(execution['checks'])
                or observation.get('phase') == 'pending' and observation.get('checks') != execution['checks']):
            raise StateConflict('Historical inspection lost its completed check producer')
        if passed(checks):
            if not reusable(commands, checks, work, environment, engine.artifacts).allowed:
                raise StateConflict('Historical inspection reviewed check evidence changed')
            production = observe(get, commands, checks, work, environment, engine.artifacts, task=task, phase='task')
            expected = execution.get('request', {}).get('verification_observation', {}).get('check_production')
            if production != expected:
                raise StateConflict('Historical inspection production report changed after review preparation')
        elif execution['phase'] != 'rejected':
            raise StateConflict('Historical inspection cannot accept unsuccessful checks')
        if execution.get('review'):
            review = execution['review']
            receipt = engine.authority.receipt(rid, review)
            request = execution['request']
            binding = execution.get('review_binding', {})
            from .preview_evidence import PreviewEvidence
            preview = PreviewEvidence(engine).context(rid, work, plan, environment, task_id=task.id)
            if (get('authority/reviews/' + digest(review)) != receipt or receipt.get('operation') != key + '/review'
                    or receipt['basis']['scope'] != 'implementation'
                    or receipt['basis']['source_hash'] != source['source_hash']
                    or receipt['basis']['source_identity'] != record['input']['authority_sources']
                    or review.get('approved') != (execution['phase'] == 'reviewed')
                    or request.get('task') != task.model_dump() or request.get('checks') != execution['checks']
                    or request.get('source_hash') != source['source_hash'] or request.get('review_kind') != 'implementation'
                    or request.get('implementation', {}).get('controller_inspection') != key
                    or receipt.get('owned_candidate') != review_candidate('implementation', request)
                    or binding != {'request': digest(request), 'review': digest(review), 'authority': receipt,
                        'invocation': get('invocation/' + key + '/review')}
                    or binding['invocation'].get('result') != review
                    or request.get('preview_evidence') != preview.get('preview_evidence')
                    or record['input']['consumer'].get('preview_permit') and not preview):
                raise StateConflict('Historical inspection lost its exact independent review')


def completed(engine, rid, task, base, plan, saved):
    key = saved['legacy_successor_inspection']
    record = engine.store.get(rid, key)
    terminal = engine.store.get(rid, key + '/result')
    source = engine.store.get(rid, key + '/source')
    execution = engine.store.get(rid, key + '/execution')
    if (not record or not terminal or base != record['input']['base']
            or task.model_dump() != record['input']['task'] or plan.model_dump() != record['input']['plan']
            or engine.authority.identity(rid) != record['input']['authority_sources']):
        raise StateConflict('Historical inspection completed consumer inputs changed')
    expected = terminal_updates(engine, rid, key, record, source, execution)
    with engine.store.connect() as db:
        import json
        db.execute('BEGIN IMMEDIATE')
        def get(name):
            return engine.store._submitted_answers(db, rid) if name == 'authority/submitted-answers' else engine.store.checkpoint_get_db(db, rid, name)
        frozen = record['input']
        origins = {'origins': get('task_origins') or {}, 'budgets': {
            name.removeprefix('rounds/'): value for name, value in engine.store.checkpoint_rows_db(db, rid, prefix='rounds/')
            if name != 'rounds/delivery'}}
        if (get(key) != record or get(key + '/source') != source or get(key + '/execution') != execution
                or saved != expected['develop/task/' + task.id] or terminal != expected[key + '/result']
                or any(get(name) != value for name, value in expected.items())
                or source_identity(get) != frozen['authority_sources']
                or origins != progress_origins(engine, db, rid, key, record)
                or get(frozen['predecessor_key']) != frozen['predecessor']
                or get(frozen['predecessor_state_key']) != frozen['predecessor_state']
                or get(frozen['predecessor_review_key']) != frozen['predecessor_review']
                or get('workspace-candidate/' + frozen['predecessor']['candidate']['id']) != frozen['predecessor_candidate']
                or get(frozen['completed_key']) != frozen['completed']
                or get('develop/done') not in (frozen['done'], sorted(set(frozen['done']) | {task.id}))
                or json.loads(engine.artifacts.bytes(record['original_wire'])) != frozen['consumer']):
            raise StateConflict('Historical completed inspection lost its full source/dispatch/budget postimage')
        verify_integration(engine, frozen)
        verify_materialization(engine, rid, record, source)
        require_evidence(engine, rid, key, record, source, execution, get=get)
        origin = task.origin_id or task.id
        expected_budget = progress_origins(engine, db, rid, key, record)['budgets'][origin]
        if engine.store.checkpoint_get_db(db, rid, 'rounds/' + origin) != expected_budget:
            raise StateConflict('Historical completed inspection budget changed')
    return execution


def verify_integration(engine, frozen):
    work = Path(frozen['integration'])
    root = frozen['root']
    if (work != work.resolve() or [*directory_identity(work), stat.S_IMODE(work.stat().st_mode)] != root
            or observe_git(work, 'rev-parse', '--show-toplevel') != str(work)
            or observe_git(work, 'rev-parse', '--path-format=absolute', '--git-common-dir')
                != observe_git(engine.project, 'rev-parse', '--path-format=absolute', '--git-common-dir')
            or observe_git(work, 'rev-parse', 'HEAD') != frozen['base']
            or observe_git(work, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching')
            or any(row[0] != 'H' for row in observe_git(work, 'ls-files', '-v', '-z').split('\0') if row)
            or collect(work, sensitive_paths=engine.config.load().sensitive_paths, expected_root=root,
                       legacy_git_marker=frozen['git_marker']) != frozen['entries']):
        raise StateConflict('Historical inspection integration changed after its accepted input was frozen')


def terminal_updates(engine, rid, key, record, source, execution):
    value = record['input']
    task_id = value['task']['id']
    success = execution['phase'] == 'reviewed' and execution['review']['approved']
    if execution['phase'] not in {'reviewed', 'rejected'}:
        raise StateConflict('Historical inspection has no completed outcome')
    consumer = {**value['consumer'], 'legacy_successor_inspection': key, 'workspace': source['workspace'],
        'source_hash': source['source_hash'], 'base': value['base'], 'checks': execution['checks'],
        'phase': 'tested' if success else 'rejected', 'authority_sources': value['authority_sources'],
        'controller_inspection': {'kind': 'historical_successor', 'input': digest(record), 'source': digest(source)},
        **({'review': execution['review']} if execution.get('review') else {})}
    if success:
        consumer['commit'] = value['base']  # Unchanged accepted tree; inspection creates no source commit.
        outcome = {'status': 'verified', 'commit': value['base'], 'source_hash': source['source_hash'],
                   'evidence': 'develop/task/' + task_id}
    else:
        failure = execution['failure']
        outcome = {'status': 'failed', 'kind': failure['kind'], 'evidence': 'develop/task/' + task_id,
                   'observation': digest(failure['evidence'])}
    permit = value['permit']
    outcomes = {**permit['outcome'], 'tasks': {**permit['outcome']['tasks'], task_id: outcome}}
    complete = set(outcomes['expected_tasks']) <= outcomes['tasks'].keys()
    result = {'version': 1, 'execution': execution, 'source': source, 'consumer': consumer, 'outcome': outcome}
    return {'develop/task/' + task_id: consumer,
        'task_state/' + task_id: {**value['state'], 'evidence': 'valid' if success else 'failed'},
        value['permit_key']: {**permit, 'phase': 'completed' if complete else 'started', 'outcome': outcomes,
                             'outcome_hash': digest(outcomes) if complete else ''},
        value['cycle_key']: {**value['cycle'], 'phase': 'completed' if complete else 'verifying', 'outcomes': outcomes},
        key + '/result': result}


async def execute(engine, rid, task, base, plan, context, saved):
    from .environment import Environment
    from .models import CheckResult, ReviewResult
    from .preview_evidence import PreviewEvidence
    from .recovery import FailureRecord, RecoveryNeeded, check_failure
    from .review_evidence import ReviewEvidence, consumer_key
    from .verification import passed
    from .workspace import manifest_observation
    if saved.get('legacy_successor_inspection'):
        execution = completed(engine, rid, task, base, plan, saved)
        if execution['phase'] == 'rejected':
            raise RecoveryNeeded(FailureRecord.model_validate(execution['failure']))
        return saved['commit']
    key, source = materialize(engine, rid, task, base, plan, saved)
    record = engine.store.get(rid, key)
    work = Path(source['workspace'])
    token = _execution.set((engine, rid, key))
    try:
        with manifest_observation([work, Path(record['input']['integration'])], observe_git):
            engine._task_approval_context(rid, work, context)
            engine._task_design_context(rid, work)
            commands = engine._task_commands(rid, task, work, plan)
            execution = engine.store.get(rid, key + '/execution')
            if execution is None:
                execution = {'version': 1, 'phase': 'environment_started', 'input': digest(record), 'source': digest(source)}
                _advance(engine, rid, key, record, source, None, execution)
                environment = await engine._environment(work, rid, plan)
                updated = {**execution, 'phase': 'environment_completed', 'environment': {
                    'prefix': str(environment.prefix), 'fingerprint': environment.fingerprint,
                    'resolution': environment.resolution, 'candidate_source': environment.candidate_source}}
                _advance(engine, rid, key, record, source, execution, updated)
                execution = updated
            elif execution['phase'] == 'environment_started':
                raise StateConflict('Historical inspection environment outcome is unknown; do not reinstall')
            raw = execution['environment']
            environment = Environment(Path(raw['prefix']), raw['fingerprint'], raw['resolution'], raw['candidate_source'])
            if not engine.environments.valid(environment.prefix, environment.fingerprint):
                raise StateConflict('Historical inspection environment changed')
            if execution['phase'] == 'environment_completed':
                checks = await engine._checks(rid, commands, work, environment, task)
                updated = {**execution, 'phase': 'checked', 'checks': [row.model_dump() for row in checks]}
                _advance(engine, rid, key, record, source, execution, updated)
                execution = updated
            checks = [CheckResult.model_validate(row) for row in execution['checks']]
            engine._replan_checks(rid, 'task/' + (task.origin_id or task.id), commands, checks, work, environment,
                                  defer_task_states=True)
            production = {}
            problem = (check_failure(commands, checks, task=task, evidence_ref=key + '/execution') if not passed(checks)
                       else engine._verification_problem(rid, commands, checks, work, environment, phase='task',
                           task=task, expected_source=source['source_hash'], production_out=production))
            if execution['phase'] == 'checked':
                if problem:
                    updated = {**execution, 'phase': 'rejected', 'failure': problem.model_dump()}
                else:
                    request = engine._candidate_task_request(rid, task, work, plan, context, record['input']['state'],
                        saved.get('feedback', {}), saved)
                    request.update(review_kind='implementation', implementation={
                        'summary': 'Controller inspection of retained historical implementation', 'controller_inspection': key},
                        checks=execution['checks'], source_hash=source['source_hash'],
                        verification_observation=engine._verification_observation(commands, checks, environment, production))
                    preview = PreviewEvidence(engine).context(rid, work, plan, environment, task_id=task.id)
                    if saved.get('preview_permit') and not preview:
                        raise StateConflict('Historical inspection lacks its required preview evidence')
                    request.update(preview)
                    updated = {**execution, 'phase': 'review_pending', 'request': request}
                _advance(engine, rid, key, record, source, execution, updated)
                execution = updated
            if execution['phase'] == 'review_pending':
                if problem:
                    raise RecoveryNeeded(problem)
                review = await engine._invoke('review', execution['request'], ReviewResult, work, rid, key + '/review',
                                             fresh=True, interactive_retry=False)
                raw_review = review.model_dump()
                updated = {**execution, 'phase': 'reviewed' if review.approved else 'rejected', 'review': raw_review,
                    'review_binding': {'request': digest(execution['request']), 'review': digest(raw_review),
                        'authority': engine.authority.receipt(rid, raw_review),
                        'invocation': engine.store.get(rid, 'invocation/' + key + '/review')}}
                if not review.approved:
                    updated['failure'] = FailureRecord.create(kind='review', component='implementation',
                        origin_id=task.origin_id or task.id, task_id=task.id, step='review', obligations=task.requirement_ids,
                        evidence_refs=[key + '/execution'], evidence={'review': review.model_dump(),
                            'checks': execution['checks'], 'task': task.model_dump(), 'source_hash': source['source_hash']}).model_dump()
                _advance(engine, rid, key, record, source, execution, updated)
                execution = updated
            if execution['phase'] == 'reviewed' and problem:
                raise RecoveryNeeded(problem)
            require_evidence(engine, rid, key, record, source, execution)
            if execution.get('review'):
                engine.authority.receipt(rid, execution['review'])
            engine._task_approval_context(rid, work, context)
            engine._task_design_context(rid, work)
            origin = task.origin_id or task.id
            counters = engine.store.get(rid, 'rounds/' + origin)
            engine.convergence.observe(rid, origin, saved['observation_id'],
                engine.store.get(rid, 'replanning/evidence/task/' + origin), approved=execution['phase'] == 'reviewed',
                phase='checks', budget=counters, receipt_context={'legacy_successor_inspection': key, 'execution': digest(execution)})
            updates = terminal_updates(engine, rid, key, record, source, execution)
            ReviewEvidence(engine.store).complete(rid, consumer_key(task), execution['checks'], updates=updates)
            if execution['phase'] == 'rejected':
                raise RecoveryNeeded(FailureRecord.model_validate(execution['failure']))
            return base
    finally:
        _execution.reset(token)
