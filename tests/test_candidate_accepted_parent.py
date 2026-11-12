"""A new authorized writer can start at its exact accepted parent's Git tree."""
from pathlib import Path

import pytest
from test_candidate_acceptance import accepted_fixture
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.faults import StateConflict
from auto_agents_2.workspace import WorkspaceManager, git

candidate = candidate_fixture


@pytest.mark.parametrize("damage", [None, "source", "commit", "policy"])
def test_new_generation_retains_accepted_parent_and_uses_accepted_tree_as_baseline(candidate, damage):
    service, ref, project = candidate
    ref, _, acceptance = accepted_fixture(service, ref)
    manager = WorkspaceManager(project)
    commit = manager.accept_candidate(service, ref, acceptance, "accepted source fixture")
    parent = service.record(ref)
    spec = CandidateSpec(run=ref.run, operation="runtime-repair/1", stage="implement", purpose="delivery_repair",
                         generation=1, allowed_paths=["app.py"])
    if damage == "source":
        Path(ref.source, "operator.txt").write_text("Preserve the concurrent source\n")
    elif damage == "commit":
        commit = "0" * 40
    elif damage == "policy":
        spec.sensitive_paths = ["changed-policy.ini"]
    before = (project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"), git(project, "show-ref")
    if damage:
        with pytest.raises(StateConflict):
            service.create(spec, commit, parent=ref)
        assert service.record(ref) == parent
        assert before == ((project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"), git(project, "show-ref"))
        return
    child = service.create(spec, commit, parent=ref)
    assert child.source != ref.source and Path(child.source, "retained.bin").read_bytes() == b"\x00\xff"
    data = service.record(child)
    assert data["parent"] == ref.model_dump() and data["baseline"]["commit"] == commit
    assert service.artifacts.json(child.seal)["delta"] == []
    child = sealed(service, child, lambda work: (work / "app.py").write_text("value = 2\n"))
    service.precheck(child)
    assert {row["path"] for row in service.artifacts.json(child.seal)["delta"]} == {"app.py"}
    assert Path(ref.source, "app.py").read_text() == "value = 1\n" and service.record(ref) == parent
    assert before == ((project / ".git/index").read_bytes(), git(project, "rev-parse", "HEAD"), git(project, "show-ref"))
