"""Journal the existing task merge; never replace the ordinary integration order."""
import hashlib
import os
import stat
from pathlib import Path

from .candidate_workspace import directory_identity
from .faults import StateConflict
from .readview import sensitive
from .safe_files import directory_fd, read_regular, regular_file
from .skill_origin import observe_git
from .source_permissions import directory_access, public_mode
from .util import digest
from .workspace import CandidateGit


def observer(engine, work):
    return CandidateGit(engine.project, work, engine.store.root / 'candidate-control' / 'handoff-observer', readonly=True)


def snapshot(engine, work, head, *, comparison=1):
    """Compare complete disk membership/bytes to Git without archiving file bodies."""
    with directory_fd(work) as root:
        return _source_modes(engine, _snapshot(engine, work, head, root, comparison), comparison)


def _source_modes(engine, value, comparison):
    if comparison == 1:
        return value
    if comparison != 2:
        raise StateConflict("Unknown task handoff comparison version")
    private = directory_access(Path(value["path"]), engine.store.root)
    excluded = engine.config.load().sensitive_paths
    modes = dict(value["modes"])
    for path, mode in modes.items():
        entry = value["entries"].get(path)
        if not sensitive(Path(path), excluded) and (entry is None or entry["mode"] in {"100644", "100755"}):
            modes[path] = public_mode(mode, directory=entry is None, private=private)
    return {**value, "modes": modes}


def _snapshot(engine, work, head, root, comparison):
    root_before = os.fstat(root)
    fields = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_nlink')
    if work != work.resolve() or observe_git(work, 'rev-parse', 'HEAD') != head:
        raise StateConflict('Task integration root or HEAD changed')
    git = observer(engine, work)
    git_dir = Path(observe_git(work, 'rev-parse', '--path-format=absolute', '--git-dir'))
    if (not git_dir.is_relative_to(git.git_dir / 'worktrees')
            or Path(read_regular(git_dir / 'gitdir', 4096).decode().strip()) != work / '.git'
            or observe_git(work, 'rev-parse', '--path-format=absolute', '--git-common-dir') != str(git.git_dir)
            or observe_git(work, 'status', '--porcelain', '--untracked-files=all', '--ignored=matching')
            or any(row[0] != 'H' for row in observe_git(work, 'ls-files', '-v', '-z').split('\0') if row)):
        raise StateConflict('Task integration Git ownership, index flags or source changed')
    if any(os.path.lexists(git_dir / name) for name in ('MERGE_HEAD', 'index.lock')):
        raise StateConflict('Task integration has an unresolved Git operation; preserve it without replay')
    entries = git.entries(head)
    directories = {parent.as_posix() for name in entries for parent in Path(name).parents if parent != Path('.')}
    modes = {}
    algorithm = hashlib.sha1 if len(head) == 40 else hashlib.sha256
    def scan(parent, prefix=''):
        for name in sorted(os.listdir(parent)):
            if not prefix and name == '.git':
                continue
            path = prefix + name
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            modes[path] = stat.S_IMODE(info.st_mode)
            if stat.S_ISDIR(info.st_mode) and path in directories:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if any(getattr(os.fstat(child), field) != getattr(info, field) for field in fields):
                        raise StateConflict('Task integration directory changed before observation')
                    scan(child, path + '/')
                    after_dir = os.fstat(child)
                    leaf_dir = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if any(getattr(after_dir, field) != getattr(info, field) or getattr(leaf_dir, field) != getattr(info, field) for field in fields):
                        raise StateConflict('Task integration directory changed during observation')
                finally:
                    os.close(child)
                continue
            expected = entries.get(path, {})
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and expected.get('mode') in {'100644', '100755'}:
                value = algorithm(b'blob ' + str(info.st_size).encode() + b'\0')
                with regular_file(parent, name) as stream:
                    before = os.fstat(stream.fileno())
                    while raw := stream.read(1024 * 1024):
                        value.update(raw)
                    after = os.fstat(stream.fileno())
                leaf_after = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (any(getattr(info, field) != getattr(before, field) or getattr(before, field) != getattr(after, field) for field in fields)
                        or any(getattr(leaf_after, field) != getattr(after, field) for field in fields)
                        or value.hexdigest() != expected['oid']
                        or bool(info.st_mode & (stat.S_IXUSR if comparison == 2 else 0o111)) != (expected['mode'] == '100755')):
                    raise StateConflict('Task integration bytes or mode differ from its Git tree')
            elif stat.S_ISLNK(info.st_mode) and expected.get('mode') == '120000':
                raw = os.fsencode(os.readlink(name, dir_fd=parent))
                if algorithm(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != expected['oid']:
                    raise StateConflict('Inherited integration link changed')
            else:
                raise StateConflict('Task integration has unowned or unsupported filesystem entries')
    identity = [root_before.st_dev, root_before.st_ino, stat.S_IMODE(root_before.st_mode)]
    scan(root)
    first_modes = dict(modes)
    modes.clear()
    scan(root)
    if modes != first_modes:
        raise StateConflict('Task integration changed between complete observations')
    marker = os.stat('.git', dir_fd=root, follow_symlinks=False)
    if not stat.S_ISREG(marker.st_mode) or marker.st_nlink != 1 or marker.st_size > 4096:
        raise StateConflict('Task integration Git marker changed type')
    with regular_file(root, '.git') as stream:
        before_marker = os.fstat(stream.fileno())
        marker_hash = digest(stream.read())
        after_marker = os.fstat(stream.fileno())
    current_marker = os.stat('.git', dir_fd=root, follow_symlinks=False)
    if any(getattr(marker, field) != getattr(before_marker, field) or getattr(marker, field) != getattr(after_marker, field)
           or getattr(marker, field) != getattr(current_marker, field) for field in fields):
        raise StateConflict('Task integration Git marker changed during observation')
    marker_identity = [marker.st_dev, marker.st_ino, stat.S_IMODE(marker.st_mode), marker.st_size]
    if set(modes) != set(entries) | directories or observe_git(work, 'rev-parse', 'HEAD') != head:
        raise StateConflict('Task integration membership changed during observation')
    current_root = work.lstat()
    if (not stat.S_ISDIR(current_root.st_mode) or any(getattr(current_root, field) != getattr(root_before, field)
            or getattr(os.fstat(root), field) != getattr(root_before, field) for field in fields)
            or directory_identity(work) != identity[:2]
            or any(getattr((work / '.git').lstat(), field) != getattr(marker, field) for field in fields)):
        raise StateConflict('Task integration path no longer names the observed root/marker')
    return {'path': str(work), 'head': head, 'root': identity, 'marker': marker_identity,
            'marker_hash': marker_hash, 'entries': entries, 'modes': modes}


def expected_entries(engine, work, before, commit, base):
    git = observer(engine, work)
    original, incoming = git.entries(base), git.entries(commit)
    result = dict(before['entries'])
    for path in original.keys() | incoming.keys():
        if original.get(path) == incoming.get(path):
            continue
        if result.get(path) not in (original.get(path), incoming.get(path)):
            raise StateConflict('Task integration overlaps a different accepted/user postimage')
        if path in incoming:
            result[path] = incoming[path]
        else:
            result.pop(path, None)
    return result


def expected_modes(engine, consumer, before, entries):
    from .candidate_workspace import CandidateRef
    ref = CandidateRef.model_validate(consumer['candidate'])
    seal = engine.authoring.candidates.verify_seal(ref, ref.seal)
    directories = {parent.as_posix() for name in entries for parent in Path(name).parents if parent != Path('.')}
    result = {}
    for path in set(entries) | directories:
        unchanged = (path in before['modes'] and (path in directories and path not in before['entries']
                      or path in entries and entries[path] == before['entries'].get(path)))
        if unchanged:
            result[path] = before['modes'][path]
        elif path in seal.entries:
            result[path] = seal.entries[path]['mode']
        else:
            raise StateConflict('Task handoff mode has no accepted source or retained preimage')
    return result


def verify_after(engine, record):
    work = Path(record['before']['path'])
    head = observe_git(work, 'rev-parse', 'HEAD')
    actual = snapshot(engine, work, head, comparison=record["version"])
    before = record['before']
    parents = observer(engine, work).run('rev-list', '--parents', '-n', '1', head).decode().split()[1:]
    if (actual['root'] != before['root'] or actual['marker'] != before['marker'] or actual['marker_hash'] != before['marker_hash']
            or actual['entries'] != record['expected_entries']
            or actual['modes'] != record['expected_modes']
            or head != record['commit'] and parents != [before['head'], record['commit']]):
        raise StateConflict('Task integration has no exact controlled merge postimage')
    if record['phase'] == 'completed' and actual != record['after']:
        raise StateConflict('Completed task integration was replaced')
    return actual


def integrate(engine, rid, task, consumer, work, before, *, observe_only=False, _owner=None):
    store = engine.store
    if _owner is None:
        from .candidate_generator_success import require_completed
        key = consumer['generator_inspection_success'] + '/integration'
        success = store.get(rid, consumer['generator_inspection_success'] + '/success')
    else:
        key, success, require_completed = _owner['key'], _owner['success'], _owner['require']
    proposal = None
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        commit = require_completed(engine, rid, task, consumer, transaction=db)
        existing = store.checkpoint_get_db(db, rid, key)
        if existing is None:
            frozen = store.checkpoint_get_db(db, rid, key + '/intent') if _owner is not None else None
            comparison = (engine.artifacts.json(frozen)['version'] if frozen else consumer['candidate'].get('version', 1))
            before = _source_modes(engine, before, comparison)
            if observe_only:
                raise StateConflict('Already-integrated recovery has no controller handoff intent')
            if snapshot(engine, work, before['head'], comparison=comparison) != before:
                raise StateConflict('Task integration changed while its batch was running')
            entries = expected_entries(engine, work, before, commit, consumer['base'])
            proposal = {'version': comparison, 'success': digest(success), 'consumer': consumer,
                        'before': before, 'commit': commit, 'expected_entries': entries,
                        'expected_modes': expected_modes(engine, consumer, before, entries)}
    if proposal is not None:
        reserved = store.get(rid, key + '/intent') if _owner is not None else None
        if reserved is not None and engine.artifacts.json(reserved) != proposal:
            raise StateConflict('Task handoff differs from its already frozen normal intent')
        intent = reserved or engine.artifacts.put(proposal, 'candidate_task_handoff_intent')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            require_completed(engine, rid, task, consumer, transaction=db)
            if (store.checkpoint_get_db(db, rid, key) is not None
                    or store.checkpoint_get_db(db, rid, key + '/intent') != reserved
                    or snapshot(engine, work, before['head'], comparison=comparison) != before):
                raise StateConflict('Task handoff changed before its immutable intent reservation')
            existing = {**proposal, 'phase': 'prepared', 'intent': intent}
            store._put(db, rid, key + '/intent', intent)
            store._put(db, rid, key, existing)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        require_completed(engine, rid, task, consumer, transaction=db)
        original = engine.artifacts.json(existing.get('intent', {}))
        if (store.checkpoint_get_db(db, rid, key + '/intent') != existing.get('intent')
                or {name: item for name, item in existing.items() if name not in {'phase', 'after', 'intent'}} != original
                or existing.get('phase') not in {'prepared', 'completed'}
                or existing['consumer'] != consumer or existing['success'] != digest(success)
                or existing['commit'] != commit or existing['before']['path'] != str(work)):
            raise StateConflict('Task handoff cannot refresh its original consumer or source')
        if store.checkpoint_get_db(db, rid, key) != existing:
            raise StateConflict('Task handoff intent changed')
        head = observe_git(work, 'rev-parse', 'HEAD')
        if existing['phase'] == 'prepared' and head == existing['before']['head']:
            if observe_only or snapshot(engine, work, head, comparison=existing['version']) != existing['before']:
                raise StateConflict('Task handoff has no matching completed Git result')
            engine.workspaces.integrate(work, commit)
        after = verify_after(engine, existing)
        require_completed(engine, rid, task, consumer, transaction=db)
        if store.checkpoint_get_db(db, rid, key) != existing:
            raise StateConflict('Task handoff journal changed after Git and before publication')
        completed = {**existing, 'phase': 'completed', 'after': after}
        updates = _owner['publication'](db, existing, completed) if _owner is not None else {}
        store._put(db, rid, key, completed)
        for name, value in updates.items():
            store._put(db, rid, name, value)
    return after


def accepted_task(engine, rid, task, saved, base, plan):
    if not saved.get('generator_inspection_success') or saved.get('phase') != 'accepted' or saved.get('base') == base:
        return None
    expected = {'task': digest(task.model_dump()), 'plan': digest(plan.model_dump()), 'authority': digest(engine.authority.identity(rid))}
    if policy := engine.store.get(rid, 'skills/policy'):
        expected['task_skill_policy'] = policy['hash']
    if saved.get('contracts') != expected:
        return None  # The existing plan-transition owner handles changed contracts.
    work = engine.store.root / 'worktrees' / rid / 'integration'
    if observe_git(work, 'rev-parse', 'HEAD') != base:
        raise StateConflict('Task integration baseline changed before recovery')
    integrate(engine, rid, task, saved, work, None, observe_only=True)
    return saved['commit']
