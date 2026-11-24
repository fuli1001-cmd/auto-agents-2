"""Exact companion images and namespace-local scratch for a selected Codex CLI."""

import os
import stat
from pathlib import Path

from .errors import PolicyViolation
from .native_executable import ExecutableObservation


def _companion(path, label):
    """The caller has already validated the package anchor and selected CLI."""
    try:
        parent = path.parent.lstat()
        info = path.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or not stat.S_ISREG(info.st_mode)
                or parent.st_uid != os.geteuid() or info.st_uid != os.geteuid()
                or parent.st_mode & 0o022 or info.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID)
                or info.st_nlink != 1):
            raise ValueError
        observed = ExecutableObservation.read(path)
        if observed.path != str(path) or observed.identity != ExecutableObservation._identity(info):
            raise ValueError
        return observed
    except (OSError, ValueError, PolicyViolation) as exc:
        raise PolicyViolation(f'Codex needs its exact protected bundled {label}') from exc


def packaged_bwrap(executable):
    return _companion(Path(executable.path).parents[1] / 'codex-resources/bwrap', 'bubblewrap')


def packaged_code_mode_host(executable):
    return _companion(Path(executable.path).with_name('codex-code-mode-host'), 'Code Mode host')


def registry_mount():
    # Fresh per invocation, before the outer root is remounted read-only.
    # This is a namespace target, never a host backing or a writable /tmp.
    # Codex protects this same registry when constructing its nested sandbox.
    target = Path('/tmp') / f'codex-bwrap-synthetic-mount-targets-{os.geteuid()}'
    return ('--perms', '0700', '--tmpfs', str(target))



def with_registry_mount(command, argv, cwd, registry):
    """Place only the private tmpfs before the immutable outer root remount."""
    tail = ['--remount-ro', '/', '--chdir', str(cwd), '--', *argv]
    split = len(command) - len(tail)
    if split < 1 or command[split:] != tail:
        raise PolicyViolation('Codex review runtime needs the immutable bubblewrap scaffold')
    return [*command[:split], *registry, *tail]

def code_mode_features(features):
    # Authoritative model metadata still chooses tool mode. Never force a
    # new mode or fall back to an unobserved in-process host.
    return {**features, 'code_mode_host': {'enabled': True, 'disable_in_process_fallback': True},
            'multi_agent_v2': {'enabled': False, 'disable_native_tools': True}}
