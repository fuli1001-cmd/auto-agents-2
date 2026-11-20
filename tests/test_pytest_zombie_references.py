"""A dead Linux task is different from an exited multithreaded leader."""
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import pytest_support as support


def wait_for_zombie(process):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        fields = (Path('/proc') / str(process.pid) / 'stat').read_bytes().rsplit(b')', 1)[1].split()
        if fields[0] == b'Z':
            return fields
        time.sleep(.01)
    pytest.fail('The owned child did not reach its declared exit boundary')


@pytest.mark.parametrize('kind', ['zombie', 'live', 'leader'])
def test_unreadable_fd_directory_requires_a_complete_exited_thread_group(tmp_path, monkeypatch, kind):
    root = tmp_path / 'owned'
    root.mkdir()
    payload = root / 'payload'
    payload.write_text('Preserve live references')
    stop = tmp_path / 'stop'
    program = textwrap.dedent('''
        import ctypes, os, pathlib, sys, threading, time
        root, stop, kind = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
        os.chdir(root)
        def worker():
            with (root / 'payload').open('rb'):
                print('ready', flush=True)
                until = time.monotonic() + 10
                while not stop.exists() and time.monotonic() < until:
                    time.sleep(.01)
            os._exit(0)
        if kind == 'leader':
            threading.Thread(target=worker).start()
            libc = ctypes.CDLL(None)
            libc.pthread_exit.argtypes = [ctypes.c_void_p]
            libc.pthread_exit(None)
        elif kind == 'live':
            worker()
        else:
            held = (root / 'payload').open('rb')
            print('ready', flush=True)
            os._exit(0)
    ''')
    child = subprocess.Popen([sys.executable, '-c', program, str(root), str(stop), kind],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert child.stdout.readline().strip() == 'ready'
        process = Path('/proc') / str(child.pid)
        if kind != 'live':
            fields = wait_for_zombie(child)
            assert int(fields[17]) == (1 if kind == 'zombie' else 2)
        original = Path.iterdir

        def denied(path):
            if path == process / 'fd':
                raise PermissionError('Declared unreadable FD interface')
            return original(path)

        monkeypatch.setattr(Path, 'iterdir', denied)
        assert support.exited_single_thread(process) is (kind == 'zombie')
        refusal = support.references(root)
        if kind == 'zombie':
            assert refusal is None
        else:
            assert refusal and 'cannot verify' in refusal and 'PermissionError' in refusal
        assert payload.read_text() == 'Preserve live references'
    finally:
        stop.touch()
        child.wait(timeout=15)
        child.stdout.close()


def fake_process(path, start=12345):
    path.mkdir()
    (path / 'task').mkdir()
    (path / 'task' / path.name).mkdir()
    fields = [b'Z', *([b'0'] * 49)]
    fields[17], fields[19] = b'1', str(start).encode()
    (path / 'stat').write_bytes(path.name.encode() + b' (name with ) spaces) ' + b' '.join(fields))


@pytest.mark.parametrize('damage', ['starttime', 'thread', 'process', 'task_directory', 'unreadable', 'malformed'])
def test_exited_proof_refuses_identity_membership_or_observation_drift(tmp_path, monkeypatch, damage):
    process = tmp_path / '1234'
    fake_process(process)
    original = os.open
    reads = []

    def changed(name, flags, *args, **kwargs):
        if name == 'stat':
            reads.append(True)
            if len(reads) == 2:
                if damage == 'starttime':
                    (process / 'stat').write_bytes((process / 'stat').read_bytes().replace(b'12345', b'12346'))
                elif damage == 'thread':
                    (process / 'task' / '5678').mkdir()
                elif damage == 'process':
                    process.rename(tmp_path / 'original-process')
                    fake_process(process)
                elif damage == 'task_directory':
                    (process / 'task').rename(process / 'original-task')
                    (process / 'task').mkdir()
                    (process / 'task' / process.name).mkdir()
                elif damage == 'unreadable':
                    raise PermissionError('No second observation')
                else:
                    (process / 'stat').write_bytes(b'Incomplete observation')
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', changed)
    assert support.exited_single_thread(process) is False
    assert len(reads) == 2
    assert process.is_dir()
