"""Runtime reproductions of independent review findings, using isolated fixtures."""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.workspace import git_environment

candidate = candidate_fixture


def author_script(service, ref, project, program):
    source = Path(ref.source)
    sandbox = SandboxRunner(service.store.root)
    argv = sandbox.command([sys.executable, "-B", "-c", program], source, [source],
        hidden=[project], readonly_overlays=[(source.parent / "public-git", source / ".git")])
    result = subprocess.run(argv, capture_output=True, timeout=30, env=git_environment())
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_author_real_git_history_and_configuration_are_not_readable(candidate):
    service, ref, project = candidate
    facts = author_script(service, ref, project, "import json\nfrom pathlib import Path\n"
        f"root=Path({str(project / '.git')!r})\n"
        "def readable(path):\n"
        "    try:\n        path.read_bytes()\n        return True\n"
        "    except OSError:\n        return False\n"
        "def listable(path):\n"
        "    try:\n        list(path.iterdir())\n        return True\n"
        "    except OSError:\n        return False\n"
        "print(json.dumps({'config_readable': readable(root/'config'), "
        "'head_readable': readable(root/'HEAD'), 'objects_readable': listable(root/'objects')}))")
    assert facts == {"config_readable": False, "head_readable": False, "objects_readable": False}


def test_public_snapshot_starts_clean_and_plain_git_diff_observes_edit(candidate):
    service, ref, project = candidate
    facts = author_script(service, ref, project, "import json, subprocess; from pathlib import Path; "
        "before=subprocess.check_output(['git','status','--porcelain']).decode(); "
        "Path('app.py').write_text('value = 2\\n'); "
        "after=subprocess.check_output(['git','diff','--','app.py']).decode(); "
        "print(json.dumps({'before':before,'diff':after}))")
    assert facts["before"] == "", facts
    assert "-value = 1" in facts["diff"] and "+value = 2" in facts["diff"], facts


def test_writer_source_root_mode_change_cannot_seal_or_precheck(candidate):
    service, ref, _ = candidate
    with pytest.raises((PolicyViolation, StateConflict)):
        changed = sealed(service, ref, lambda source: source.chmod(0o777))
        service.precheck(changed)
    assert Path(ref.source).stat().st_mode & 0o777 == 0o777


def test_root_mode_is_bound_in_seal_and_checked_at_consumption(candidate):
    service, ref, _ = candidate
    ref = sealed(service, ref, lambda _: None)
    record = service.artifacts.json(ref.seal)
    assert record["root_mode"] == ref.directory_mode == Path(ref.source).stat().st_mode & 0o777
    Path(ref.source).chmod(0o700 if ref.directory_mode != 0o700 else 0o750)
    with pytest.raises(StateConflict, match="identity changed"):
        service.verify_seal(ref, ref.seal)
