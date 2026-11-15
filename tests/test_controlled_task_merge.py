"""Installed Git private-task merge boundaries; no native model/provider calls."""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2 import workspace
from auto_agents_2.candidate_task_handoff import snapshot
from auto_agents_2.errors import AA2Error
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import WorkspaceManager, git


def prepared(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    git(project, "init", "-b", "main")
    (project / "code.py").write_text("VALUE = 1\n")
    git(project, "add", "code.py")
    git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
    base = git(project, "rev-parse", "HEAD")
    manager = WorkspaceManager(project)
    author = manager.allocate("fixture", "author", base)
    (author / "code.py").write_text("VALUE = 2\n")
    git(author, "add", "code.py")
    git(author, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "accepted fixture input")
    incoming = git(author, "rev-parse", "HEAD")
    target = manager.allocate("fixture", "integration", base)
    engine = SimpleNamespace(project=project, store=SimpleNamespace(root=manager.root))
    return project, manager, engine, target, base, incoming


def extensions(project, tmp_path):
    marker = tmp_path / "UNEXPECTED-EXECUTION"
    executable = tmp_path / "synthetic-git-extension"
    executable.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('unexpected execution')\nraise SystemExit(77)\n")
    executable.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in ("pre-merge-commit", "post-merge", "prepare-commit-msg", "commit-msg"):
        (hooks / name).write_bytes(executable.read_bytes())
        (hooks / name).chmod(0o755)
    for name, value in {"core.hooksPath": str(hooks), "core.fsmonitor": str(executable),
            "gpg.program": str(executable), "commit.gpgsign": "true", "merge.verifySignatures": "true",
            "maintenance.auto": "true", "gc.auto": "1"}.items():
        git(project, "config", "--local", name, value)
    return marker, executable


def test_controlled_private_merge_suppresses_local_execution_without_config_changes(tmp_path):
    project, manager, engine, target, base, incoming = prepared(tmp_path)
    marker, _ = extensions(project, tmp_path)
    config = project / ".git/config"
    original_config, original_index = config.read_bytes(), (project / ".git/index").read_bytes()
    manager.integrate(target, incoming)
    head = git(target, "rev-parse", "HEAD")
    assert git(target, "rev-list", "--parents", "-n", "1", head).split()[1:] == [base, incoming]
    assert snapshot(engine, target, head)["head"] == head
    assert (target / "code.py").read_text() == "VALUE = 2\n" and not marker.exists()
    assert config.read_bytes() == original_config and (project / ".git/index").read_bytes() == original_index
    assert git(project, "rev-parse", "HEAD") == base
    manager.integrate(target, incoming)
    assert git(target, "rev-parse", "HEAD") == head and not marker.exists()


@pytest.mark.parametrize("setting", ["merge.synthetic.driver", "filter.synthetic.smudge", "merge.default"])
def test_controlled_private_merge_rejects_executable_extensions_before_merge(tmp_path, setting):
    project, manager, engine, target, base, incoming = prepared(tmp_path)
    marker, executable = extensions(project, tmp_path)
    git(project, "config", "--local", setting, "synthetic" if setting == "merge.default" else str(executable))
    # A filter declaration is rejected by the existing read observer as well;
    # compare disk/index directly instead of requiring that observer to admit it.
    original_index = (project / ".git/index").read_bytes()
    original_config = (project / ".git/config").read_bytes()
    with pytest.raises(StateConflict, match="custom merge/filter|unsupported default"):
        manager.integrate(target, incoming)
    assert git(target, "rev-parse", "HEAD") == base and (target / "code.py").read_text() == "VALUE = 1\n"
    assert not marker.exists() and (project / ".git/index").read_bytes() == original_index
    assert (project / ".git/config").read_bytes() == original_config


def test_controlled_private_merge_exact_before_known_failure_retries_same_input(tmp_path, monkeypatch):
    project, manager, engine, target, base, incoming = prepared(tmp_path)
    marker, _ = extensions(project, tmp_path)
    before = snapshot(engine, target, base)
    native = workspace.subprocess.run
    exits = []
    def run(argv, *args, **kwargs):
        selected = isinstance(argv, list) and argv[:4] == ["git", "--literal-pathspecs", "-C", str(target)] and "merge" in argv and "--abort" not in argv
        if not selected:
            return native(argv, *args, **kwargs)
        if not exits:
            metadata = Path(git(target, "rev-parse", "--path-format=absolute", "--git-dir"))
            lock = metadata / "index.lock"
            with lock.open("xb") as stream:
                identity = os.fstat(stream.fileno())
                stream.write(b"synthetic lock contention\n")
            try:
                result = native(argv, *args, **kwargs)
                assert result.returncode != 0
            finally:
                actual = lock.lstat()
                assert (actual.st_dev, actual.st_ino) == (identity.st_dev, identity.st_ino)
                lock.unlink()
        else:
            result = native(argv, *args, **kwargs)
        exits.append(result.returncode)
        return result
    monkeypatch.setattr(workspace.subprocess, "run", run)
    with pytest.raises(AA2Error, match="[Ii]ndex"):
        manager.integrate(target, incoming)
    assert len(exits) == 1 and snapshot(engine, target, base) == before and not marker.exists()
    manager.integrate(target, incoming)
    assert len(exits) == 2 and exits[0] != 0 and exits[1] == 0 and not marker.exists()
    head = git(target, "rev-parse", "HEAD")
    manager.integrate(target, incoming)
    assert len(exits) == 2 and git(target, "rev-parse", "HEAD") == head


def test_controlled_private_merge_refuses_attached_user_branch(tmp_path):
    project, manager, _, target, base, incoming = prepared(tmp_path)
    git(target, "symbolic-ref", "HEAD", "refs/heads/main")
    with pytest.raises(StateConflict, match="owned detached"):
        manager.integrate(target, incoming)
    assert git(project, "rev-parse", "HEAD") == base and git(target, "symbolic-ref", "HEAD") == "refs/heads/main"


def test_readonly_commit_validators_keep_general_observer_write_denials(tmp_path):
    from auto_agents_2.artifacts import ArtifactStore
    from auto_agents_2.store import Store
    from auto_agents_2.util import digest
    from auto_agents_2.workspace import CandidateGit
    project, manager, _, _, base, incoming = prepared(tmp_path)
    Store(project)
    artifacts = ArtifactStore(manager.root)
    source = manager.root / "worktrees/fixture/author"
    raw = (source / "code.py").read_bytes()
    seal = SimpleNamespace(entries={"code.py": {"kind": "file", "mode": 0o644, "git_mode": "100644",
        "size": len(raw), "hash": digest(raw), "object": artifacts.put(raw, "source_blob")}})
    tree = git(project, "rev-parse", incoming + "^{tree}")
    date, message = "2026-01-01T00:00:00+00:00", "Fixed controller fixture\n"
    commit = git(project, "-c", "user.name=aa2", "-c", "user.email=aa2@localhost",
        "commit-tree", tree, "-p", base, input=message, env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
    intent = {"tree": tree, "parents": [base], "message": message, "date": date}
    control = manager.root / "candidate-control/readonly-proof"
    observer = CandidateGit(project, source, control, readonly=True)
    before = (project / ".git/index").read_bytes()
    observer.require_tree(tree, {"inherited": {}}, seal, artifacts)
    observer.require_checkout_bytes(tree, seal)
    observer.require_commit(intent, commit)
    for args in (("read-tree", "--empty"), ("update-ref", "refs/aa2/forbidden", commit),
                 ("check-attr", "-a", "--", "code.py"), ("cat-file", "--filters", tree + ":code.py")):
        with pytest.raises(StateConflict, match="Read-only"):
            observer.run(*args)
    with pytest.raises(StateConflict, match="Unsupported"):
        observer._validation_read("read-tree", "--empty")
    assert not control.exists() and (project / ".git/index").read_bytes() == before
