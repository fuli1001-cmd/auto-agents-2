"""Repo topology/source observations only; no full provider closure is claimed."""
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture
from test_candidate_workspace import sealed

from auto_agents_2.candidate_workspace import CandidateSpec, WorkspaceAccess
from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_repo_domain import ADAPTER, LEGACY_ADAPTER, bind, require
from auto_agents_2.util import digest
from auto_agents_2.workspace import git

candidate = candidate_fixture


def domain(candidate):
    service, original, project = candidate
    for prefix in ("", "app", "app/sub", "extra"):
        package = project / prefix / ".agents/skills/same"
        (package / "templates").mkdir(parents=True)
        (package / "SKILL.md").write_text("# Distinct same-name package: " + (prefix or "root"))
        (package / "templates/asset.bin").write_bytes(b"\x00" + prefix.encode() + b"\xff")
    (project / "empty/child").mkdir(parents=True)
    (project / "empty/child/ordinary.txt").write_text("ordinary source")
    git(project, "add", "-f", ".agents", "app", "extra", "empty")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "repo domain fixture")
    spec = CandidateSpec.model_validate(service.record(original)["spec"]).model_copy(update={"operation": "repo-domain", "generation": 2})
    ref = service.create(spec, git(project, "rev-parse", "HEAD"))
    def empty_root(work):
        (work / "empty/.agents/skills").mkdir(parents=True)
        (work / "app/.agents/ordinary.txt").write_text("ordinary sibling remains source")
    ref = sealed(service, ref, empty_root)
    access = WorkspaceAccess(mode="read_only", purpose="research_review", candidate=ref, input_seal=ref.seal)
    inputs = {"cwd": Path(ref.source) / "app/sub", "repo_root": Path(ref.source),
              "additional_dirs": [Path(ref.source) / "empty/child", Path(ref.source) / "extra"],
              "adapter": LEGACY_ADAPTER,
              "native_identity": {"core_sha256": digest("controlled installed-identity placeholder")}}
    return service, ref, access, inputs


def test_v2_repo_order_is_root_to_cwd_without_invented_extra_roots(candidate):
    service, ref, access, inputs = domain(candidate)
    old = bind(service, access, **inputs)
    inputs["adapter"] = ADAPTER
    current = bind(service, access, **inputs)
    value = require(service, access, current, **inputs)
    assert [row["relative"] for row in value["roots"]] == [".agents/skills", "app/.agents/skills", "app/sub/.agents/skills"]
    assert len(value["locations"]) == 3 and len(value["roots"]) == 3
    assert len({row["packages"][0]["manifest"]["hash"] for row in value["roots"]}) == 3
    assert current != old and value["qualification"] == "repo_domain_observation_only"
    legacy = require(service, access, old, **{k: v for k, v in inputs.items() if k != "adapter"})
    assert legacy["adapter"] == LEGACY_ADAPTER and len(legacy["roots"]) == 8
    with pytest.raises(AA2Error):
        require(service, access, old, **inputs)
    assert not service.store.get(ref.run, "skills/policy")


def test_all_repo_ancestor_roots_are_ordered_without_name_deduplication(candidate):
    service, ref, access, inputs = domain(candidate)
    receipt = bind(service, access, **inputs)
    value = require(service, access, receipt, **inputs)
    assert [row["relative"] for row in value["roots"]] == [
        "app/sub/.agents/skills", "app/.agents/skills", ".agents/skills",
        "empty/child/.agents/skills", "empty/.agents/skills", ".agents/skills",
        "extra/.agents/skills", ".agents/skills"]
    assert not value["roots"][3]["present"] and value["roots"][3]["missing"] == "empty/child/.agents"
    assert value["roots"][4]["present"] and value["roots"][4]["packages"] == []
    roots = value["roots"][:3]
    assert len({root["packages"][0]["manifest"]["hash"] for root in roots}) == 3
    assert all("templates/asset.bin" in row["packages"][0]["members"] for row in roots)
    assert value["qualification"] == "repo_domain_observation_only"
    assert value["source_role"] == "candidate_data_not_frozen_skill_rules"
    assert (Path(ref.source) / "app/.agents/ordinary.txt").read_text() == "ordinary sibling remains source"
    assert bind(service, access, **inputs) == receipt


@pytest.mark.parametrize("drift", ["cwd", "root", "candidate", "add_dir", "native", "absent_root", "member"])
def test_repo_domain_invocation_or_source_drift_never_reuses_its_observation(candidate, drift):
    service, ref, access, inputs = domain(candidate)
    receipt = bind(service, access, **inputs)
    if drift == "cwd":
        inputs["cwd"] = Path(ref.source) / "app"
    elif drift == "root":
        inputs["repo_root"] = Path(ref.source) / "app"
    elif drift == "candidate":
        access = access.model_copy(update={"candidate": ref.model_copy(update={"id": "unrelated"})})
    elif drift == "add_dir":
        inputs["additional_dirs"] = list(reversed(inputs["additional_dirs"]))
    elif drift == "native":
        inputs["native_identity"] = {"core_sha256": digest("different installed identity")}
    elif drift == "absent_root":
        (Path(ref.source) / "empty/child/.agents/skills").mkdir(parents=True)
    else:
        (Path(ref.source) / "app/.agents/skills/same/new.txt").write_text("preserve unclassified source")
    with pytest.raises((AA2Error, KeyError)):
        require(service, access, receipt, **inputs)
    assert service.store.get(ref.run, "skills/policy") is None
    assert not service.record(ref).get("acceptance")


@pytest.mark.parametrize("change", ["source", "lease"])
def test_domain_publication_cannot_hide_a_late_source_or_candidate_state_change(candidate, monkeypatch, change):
    service, ref, access, inputs = domain(candidate)
    put = service.artifacts.put
    def changed(value, kind="document"):
        result = put(value, kind)
        if kind == "skill_repo_domain":
            if change == "source":
                (Path(ref.source) / "app/.agents/skills/same/SKILL.md").write_text("preserve changed source")
            else:
                data = service.record(ref)
                data["unclassified_state_change"] = True
                service._save(ref, data)
        return result
    monkeypatch.setattr(service.artifacts, "put", changed)
    with pytest.raises(AA2Error):
        bind(service, access, **inputs)
    with service.store.connect() as db:
        assert not service.store.checkpoint_rows_db(db, ref.run, prefix="skills/repo-domain/")
