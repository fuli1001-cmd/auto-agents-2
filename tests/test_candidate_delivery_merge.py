"""An advanced target forks before staged work, not at the final author's base."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import CandidateGit, WorkspaceManager, git

candidate = candidate_fixture


def accepted_fork(candidate, tmp_path, conflict=False):
    service, initial, project = candidate
    fork = git(project, "rev-parse", "HEAD")
    (project / "task.py").write_text("accepted_task = 7\n")
    (project / "task.py").chmod(0o755)
    (project / "accepted.bin").write_bytes(b"\x00\xffaccepted")
    (project / "README.md").write_text("# Before final documentation\n")
    git(project, "add", "task.py", "README.md")
    git(project, "add", "-f", "accepted.bin")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "accepted staged work")
    base = git(project, "rev-parse", "HEAD")
    spec = CandidateSpec(run=initial.run, operation="readme", stage="readme", purpose="documentation",
                         generation=1, allowed_paths=["README.md"])
    ref = service.create(spec, base)
    ref = sealed(service, ref, lambda source: (source / "README.md").write_text("# Accepted final documentation\n"))
    service.precheck(ref)
    service.authorize_execution(ref)
    fixture_evidence = service.artifacts.put({"controlled": "tree-merge fixture, not a production verification"})
    for gate in ("formal_checks", "final_review"):
        service.retain_gate(ref, gate, [fixture_evidence], passed=True)
    acceptance = service.accept(ref, {"output_protocol": "workspace-files-v1", "summary": "Controlled accepted merge input"})
    manager = WorkspaceManager(project)
    accepted = manager.accept_candidate(service, ref, acceptance, "accepted final fixture")
    snapshot = manager.snapshot_candidate(service, ref)
    incoming_work = tmp_path / "advanced-target"
    git(project, "worktree", "add", "--detach", str(incoming_work), fork)
    (incoming_work / "dependency.py").write_text("accepted_dependency = 20\n")
    if conflict:
        (incoming_work / "README.md").write_text("# Concurrent target documentation\n")
    git(incoming_work, "add", "--all")
    git(incoming_work, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "target advanced")
    incoming = git(incoming_work, "rev-parse", "HEAD")
    return service, ref, project, manager, snapshot, incoming, fork, accepted, acceptance


@pytest.mark.parametrize("conflict", [False, True])
def test_private_delivery_merge_preserves_accepted_work_since_real_fork(candidate, tmp_path, conflict):
    service, ref, project, manager, snapshot, incoming, fork, accepted, acceptance = accepted_fork(candidate, tmp_path, conflict)
    before = ((project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"), git(project, "show-ref"))
    state = service.record(ref)
    source = {p.relative_to(ref.source).as_posix(): p.read_bytes() for p in Path(ref.source).rglob("*") if p.is_file()}
    merged = manager.merge_candidate_trees(service, ref, snapshot, incoming, common_ancestor=True)
    assert merged["ancestry"] == {"kind": "accepted_delivery_common_ancestor", "commit": fork,
                                   "acceptance": acceptance, "accepted_commit": accepted}
    assert bool(merged["conflicts"]) is conflict
    work = Path(merged["workspace"])
    assert (work / "task.py").read_text() == "accepted_task = 7\n" and (work / "task.py").stat().st_mode & 0o777 == 0o755
    assert (work / "accepted.bin").read_bytes() == b"\x00\xffaccepted"
    assert (work / "dependency.py").read_text() == "accepted_dependency = 20\n"
    assert not (work / ".env").exists()
    if conflict:
        assert {row["path"] for row in merged["conflicts"]} == {"README.md"}
        assert "<<<<<<<" in (work / "README.md").read_text()
        assert CandidateGit(project, work, work.parent).run("ls-files", "-u", "-z")
    else:
        assert (work / "README.md").read_text() == "# Accepted final documentation\n"
    assert before == ((project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"), git(project, "show-ref"))
    assert service.record(ref) == state
    assert source == {p.relative_to(ref.source).as_posix(): p.read_bytes() for p in Path(ref.source).rglob("*") if p.is_file()}


@pytest.mark.parametrize("damage", [None, "author_scope", "receipt", "scope"])
def test_accepted_delivery_merge_can_only_initialize_closed_readonly_validation(candidate, tmp_path, damage):
    service, parent, project, manager, snapshot, incoming, *_ = accepted_fork(candidate, tmp_path)
    merged = manager.merge_candidate_trees(service, parent, snapshot, incoming, common_ancestor=True)
    spec = CandidateSpec(run=parent.run, operation="delivery/recheck/1", stage="readme",
        purpose="documentation" if damage == "author_scope" else "delivery_recheck",
        generation=1, allowed_paths=["README.md", "docs", ".env.example"])
    ref = service.create(spec, incoming, parent=parent, initialization=merged)
    if damage != "author_scope":
        with pytest.raises(StateConflict, match="author lease"):
            service.begin_write(ref, attempt="must-not-dispatch")
    service.initialize_recheck(ref)
    if damage == "author_scope":
        with pytest.raises(PolicyViolation, match="scope|product source"):
            service.precheck(ref)
        assert not service.record(ref).get("writer") and not service.record(ref).get("execution_gate")
        return
    service.precheck(ref)
    service.authorize_execution(ref)
    state = service.record(ref)
    assert not state.get("writer") and not state.get("cleanup")
    assert service.artifacts.json(state["precheck"])["accepted_merge"] == merged["receipt"]
    if damage in {"receipt", "scope"}:
        if damage == "receipt":
            state["initialization"] = service.artifacts.put({**merged, "ancestry": {}}, "candidate_baseline_merge")
        else:
            state["spec"]["purpose"] = "documentation"
        service._save(ref, state)
        with pytest.raises(StateConflict):
            service.execution_binding(ref, [])
    else:
        assert service.execution_binding(ref, []).candidate == ref
        assert Path(ref.source, "task.py").read_text() == "accepted_task = 7\n"
    assert git(project, "rev-parse", "HEAD") == service.record(parent)["baseline"]["commit"]
    assert not service.record(ref).get("acceptance")
    if damage is None:
        fixture_evidence = service.artifacts.put({"controlled": "private commit ancestry fixture"})
        for gate in ("formal_checks", "final_review"):
            service.retain_gate(ref, gate, [fixture_evidence], passed=True)
        acceptance = service.accept(ref, {"output_protocol": "workspace-files-v1", "summary": "Controlled merge check"})
        before = (project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD")
        commit = manager.accept_candidate(service, ref, acceptance, "verified delivery merge")
        assert git(project, "rev-list", "--parents", "-n", "1", commit).split()[1:] == [
            incoming, service.record(parent)["commit"]]
        assert manager.accept_candidate(service, ref, acceptance, "verified delivery merge") == commit
        assert before == ((project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"))
