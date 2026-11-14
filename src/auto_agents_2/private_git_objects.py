"""Quarantine objects for Git commands which must also mutate a private index."""
import hashlib
import json
import os
import stat
import zlib
from copy import deepcopy

from .candidate_workspace import _shape, collect, directory_identity
from .faults import StateConflict
from .safe_files import directory_fd, regular_file
from .util import digest, identifier


def scene(controller, index):
    from .config import ConfigStore
    with directory_fd(index.parent) as parent, regular_file(parent, index.name) as stream:
        before = os.fstat(stream.fileno())
        index_hash = digest(stream.read())
        after = os.fstat(stream.fileno())
        fields = ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_nlink')
        leaf = os.stat(index.name, dir_fd=parent, follow_symlinks=False)
        if (any(getattr(before, field) != getattr(after, field) for field in fields)
                or any(getattr(leaf, field) != getattr(after, field) for field in fields)):
            raise StateConflict('Private index changed during observation')
    entries = collect(controller.source, sensitive_paths=ConfigStore(controller.project).load().sensitive_paths)
    if any(item['kind'] not in {'file', 'directory'} for item in entries.values()):
        raise StateConflict('Private merge source contains unsupported entries')
    return {'index': index_hash, 'source': digest(_shape(entries)), 'root': directory_identity(controller.source)}


class ObjectQuarantine:
    def __init__(self, controller, args, index, common_fd):
        if (controller.source != controller.control / 'source' or index != controller.index
                or controller.control.absolute() != controller.control.resolve()):
            raise StateConflict('Combined Git writes require the owned private merge workspace')
        self.controller, self.index = controller, index
        self.common_fd = common_fd
        self.path = controller.control / ('objects-operation-' + digest(list(args))[:24])
        with regular_file(common_fd, 'config') as stream:
            configuration = digest(stream.read())
        binding = {'version': 1, 'argv': list(args), 'source': str(controller.source), 'index': str(index),
                   'repository': [os.fstat(common_fd).st_dev, os.fstat(common_fd).st_ino],
                   'control': directory_identity(controller.control), 'configuration': configuration}
        with directory_fd(controller.control) as parent:
            try:
                os.mkdir(self.path.name, mode=0o700, dir_fd=parent)
                os.fsync(parent)
                new = True
            except FileExistsError:
                new = False
        with directory_fd(self.path) as folder:
            if new:
                os.mkdir('objects', mode=0o700, dir_fd=folder)
                info = os.stat('objects', dir_fd=folder, follow_symlinks=False)
                self.record = {'phase': 'reserved', 'binding': binding, 'before': scene(controller, index),
                               'root': [os.fstat(folder).st_dev, os.fstat(folder).st_ino],
                               'objects_root': [info.st_dev, info.st_ino]}
                fd = os.open('record.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(json.dumps(self.record).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fsync(folder)
            else:
                with regular_file(folder, 'record.json') as stream:
                    self.record = json.loads(stream.read())
                if self.record.get('binding') != binding:
                    raise StateConflict('Private Git quarantine lost its original command or repository')
                if self.record.get('phase') not in {'observed', 'completed'}:
                    raise StateConflict('Private Git command outcome is unknown; never execute it again')
                if self.record.get('after') != scene(controller, index):
                    raise StateConflict('Private Git result inputs changed; preserve the quarantine')
            if [os.fstat(folder).st_dev, os.fstat(folder).st_ino] != self.record['root']:
                raise StateConflict('Private Git operation directory was replaced')
        self.replay = not new

    def __enter__(self):
        self._stage = directory_fd(self.path)
        self.folder = self._stage.__enter__()
        try:
            self.objects_fd = os.open('objects', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.folder)
            self.check(self.record)
        except BaseException:
            if hasattr(self, 'objects_fd'):
                os.close(self.objects_fd)
            self._stage.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *error):
        os.close(self.objects_fd)
        self._stage.__exit__(*error)

    def check(self, expected):
        with directory_fd(self.controller.control) as parent:
            root = os.stat(self.path.name, dir_fd=parent, follow_symlinks=False)
            control = os.fstat(parent)
            objects = os.stat('objects', dir_fd=self.folder, follow_symlinks=False)
            if ([control.st_dev, control.st_ino] != expected['binding']['control']
                    or not stat.S_ISDIR(root.st_mode) or [root.st_dev, root.st_ino] != expected['root']
                    or [os.fstat(self.folder).st_dev, os.fstat(self.folder).st_ino] != expected['root']
                    or not stat.S_ISDIR(objects.st_mode) or [objects.st_dev, objects.st_ino] != expected['objects_root']
                    or [os.fstat(self.objects_fd).st_dev, os.fstat(self.objects_fd).st_ino] != expected['objects_root']):
                raise StateConflict('Private Git stage or object directory identity changed')
        with regular_file(self.folder, 'record.json') as stream:
            if json.loads(stream.read()) != expected:
                raise StateConflict('Private Git result record changed from its frozen phase')

    def publish(self, expected, updated):
        from .candidate_generator_recheck import _move
        self.check(expected)
        with regular_file(self.folder, 'record.json') as stream:
            original, identity = stream.read(), os.fstat(stream.fileno())
        staged, previous = identifier('record-next'), identifier('record-before')
        self.new_file(staged, json.dumps(updated).encode())
        self.check(expected)
        _move(self.folder, 'record.json', self.folder, previous)
        try:
            with regular_file(self.folder, previous) as stream:
                actual = os.fstat(stream.fileno())
                if (actual.st_dev, actual.st_ino) != (identity.st_dev, identity.st_ino) or stream.read() != original:
                    raise StateConflict('Private Git record was replaced at publication')
            _move(self.folder, staged, self.folder, 'record.json')
        except BaseException:
            try:
                _move(self.folder, previous, self.folder, 'record.json')
            except OSError:
                pass  # Preserve both the newer destination and displaced record.
            raise
        self.record = updated
        self.check(updated)

    def new_file(self, name, raw):
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.folder)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(self.folder)

    def launched(self):
        self.check(self.record)
        if self.record['phase'] != 'reserved' or self.record['before'] != scene(self.controller, self.index):
            raise StateConflict('Private Git source/index changed before command dispatch')
        with regular_file(self.common_fd, 'config') as stream:
            if digest(stream.read()) != self.record['binding']['configuration']:
                raise StateConflict('Private Git configuration changed before dispatch')
        self.publish(self.record, {**self.record, 'phase': 'launched'})

    def observed(self, result):
        # Raw results precede postimage collection; an interrupted collection is
        # retained as unknown, never an excuse for another merge command.
        expected = deepcopy(self.record)
        if expected['phase'] != 'launched':
            raise StateConflict('Private Git observation has no exact launched producer')
        stdout, stderr = identifier('native-stdout'), identifier('native-stderr')
        # Preserve the returned bytes through the retained stage FD, even if
        # the pathname/record CAS subsequently refuses publication.
        self.new_file(stdout, result.stdout)
        self.new_file(stderr, result.stderr)
        self.publish(expected, {**expected, 'phase': 'returned', 'returncode': result.returncode,
            'stdout': digest(result.stdout), 'stderr': digest(result.stderr), 'stdout_file': stdout, 'stderr_file': stderr})
        expected = deepcopy(self.record)
        after, objects = scene(self.controller, self.index), self.object_manifest()
        self.publish(expected, {**expected, 'phase': 'observed', 'after': after, 'objects': objects})

    def object_manifest(self):
        self.check(self.record)
        root = self.path / 'objects'
        if directory_identity(root) != self.record['objects_root']:
            raise StateConflict('Private Git object directory was replaced')
        return _shape(collect(root))

    def finish(self):
        import subprocess
        expected = deepcopy(self.record)
        self.check(expected)
        if self.record.get('phase') not in {'observed', 'completed'} or self.record['after'] != scene(self.controller, self.index):
            raise StateConflict('Private Git object promotion has no complete matching command result')
        with regular_file(self.common_fd, 'config') as stream:
            if digest(stream.read()) != self.record['binding']['configuration']:
                raise StateConflict('Private Git configuration changed after its native result')
        if self.object_manifest() != self.record['objects']:
            raise StateConflict('Private Git object producer postimage changed')
        with regular_file(self.folder, self.record['stdout_file']) as stream:
            stdout = stream.read()
        with regular_file(self.folder, self.record['stderr_file']) as stream:
            stderr = stream.read()
        if digest(stdout) != self.record['stdout'] or digest(stderr) != self.record['stderr']:
            raise StateConflict('Private Git native result archive changed')
        objects = self.path / 'objects'
        needed = set()
        if self.record['returncode'] in {0, 1}:
            for row in self.controller.run('ls-files', '--stage', '-z').split(b'\0'):
                if row:
                    needed.add(row.split(b'\t', 1)[0].split()[1].decode())
        if self.record['returncode'] in {0, 1}:
            for prefix in sorted(objects.iterdir()):
                if prefix.is_symlink() or not prefix.is_dir() or len(prefix.name) != 2 or any(c not in '0123456789abcdef' for c in prefix.name):
                    raise StateConflict('Private Git object quarantine contains an unknown entry')
                with directory_fd(prefix) as directory:
                    for name in sorted(os.listdir(directory)):
                        oid = prefix.name + name
                        if len(oid) not in {40, 64} or any(c not in '0123456789abcdef' for c in oid):
                            raise StateConflict('Private Git object has an unknown identity')
                        with regular_file(directory, name) as stream:
                            if os.fstat(stream.fileno()).st_nlink != 1:
                                raise StateConflict('Private Git object is linked outside its owner')
                            compressed = stream.read()
                        decoder = zlib.decompressobj()
                        raw = decoder.decompress(compressed) + decoder.flush()
                        if not decoder.eof or decoder.unused_data:
                            raise StateConflict('Private Git object is incomplete')
                        header, body = raw.split(b'\0', 1)
                        kind, length = header.split(b' ', 1)
                        algorithm = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
                        if kind not in {b'blob', b'tree'} or int(length) != len(body) or algorithm(raw).hexdigest() != oid:
                            raise StateConflict('Private Git object bytes differ from their identity')
                        if oid not in needed:
                            continue  # Keep unused native objects private; no implicit publication.
                        if self.record['phase'] != 'completed':
                            actual = self.controller.run('hash-object', '-t', kind.decode(), '-w', '--stdin', raw=body).decode().strip()
                            if actual != oid:
                                raise StateConflict('Private Git object promotion changed its identity')
                        if self.controller.run('cat-file', kind.decode(), oid) != body:
                            raise StateConflict('Shared Git object differs from the retained quarantine')
        self.check(expected)
        if scene(self.controller, self.index) != expected['after'] or self.object_manifest() != expected['objects']:
            raise StateConflict('Private Git source/index/object postimage changed during imports')
        if expected['phase'] != 'completed':
            self.publish(expected, {**expected, 'phase': 'completed'})
        self.check(self.record)
        if scene(self.controller, self.index) != self.record['after'] or self.object_manifest() != self.record['objects']:
            raise StateConflict('Private Git completed result changed before consumption')
        return subprocess.CompletedProcess(self.record['binding']['argv'], self.record['returncode'], stdout, stderr)
