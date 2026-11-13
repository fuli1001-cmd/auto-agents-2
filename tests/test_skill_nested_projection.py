"""Nested local package layout is archived input, never a native qualification."""
import shutil
from pathlib import Path

import pytest
from test_skill_origin_observation import capture, observed
from test_skill_policy import source as source_fixture

from auto_agents_2.candidate_workspace import CandidateWorkspace
from auto_agents_2.config import Cleanup
from auto_agents_2.errors import AA2Error
from auto_agents_2.resources import ResourceManager
from auto_agents_2.skill_projection import materialize_snapshot, require_snapshot, snapshot_entries

source = source_fixture


@pytest.mark.parametrize("outer_skill", [False, True])
@pytest.mark.parametrize("readonly", [False, True])
def test_nested_and_overlapping_packages_keep_complete_layout_after_host_removal(source, outer_skill, readonly):
    if not outer_skill:
        (source.package / "SKILL.md").unlink()
    nested = source.package / "group/child"
    (nested / "templates/empty").mkdir(parents=True)
    (nested / "SKILL.md").write_text("# Nested input skill\n")
    (nested / "templates/binary.bin").write_bytes(b"\x00nested-resource\xff")
    if readonly:
        for path in (nested / "templates/empty", nested / "templates", nested, nested.parent, source.package):
            path.chmod(0o555)
    bound = observed(source)
    policy_ref = capture(source, bound)
    policy = source.service.require_policy(source.run, policy_ref)
    assert len(policy.packages) == (2 if outer_skill else 1)
    for path in source.package.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
    source.package.chmod(0o755)
    shutil.rmtree(source.package)
    candidates = CandidateWorkspace(source.store, ResourceManager(source.store, Cleanup(min_free_bytes=0)))
    receipt = materialize_snapshot(candidates, source.run, policy_ref)
    value = require_snapshot(candidates, source.run, policy_ref, receipt)
    root = Path(value["path"])
    assert (root / "demo/group/child/SKILL.md").read_text() == "# Nested input skill\n"
    assert (root / "demo/group/child/templates/binary.bin").read_bytes() == b"\x00nested-resource\xff"
    assert (root / "demo/group/child/templates/empty").is_dir()
    assert (root / "demo/group/child").stat().st_mode & 0o777 == (0o555 if readonly else 0o755)
    assert (root / "demo/group").stat().st_mode & 0o777 == (0o555 if readonly else 0o755)
    assert (root / "demo/SKILL.md").exists() == outer_skill
    assert materialize_snapshot(candidates, source.run, policy_ref) == receipt


def test_nested_container_without_exact_observation_cannot_be_invented(source):
    child = source.package / "nested"
    child.mkdir()
    (child / "SKILL.md").write_text("# Nested\n")
    bound = observed(source)
    policy = source.service.require_policy(source.run, capture(source, bound))
    with pytest.raises(AA2Error, match="container_observation_missing"):
        snapshot_entries(policy)


def test_conflicting_overlapping_package_records_cannot_overwrite_one_another(source):
    child = source.package / "nested"
    child.mkdir()
    (child / "SKILL.md").write_text("# Nested\n")
    bound = observed(source)
    policy = source.service.require_policy(source.run, capture(source, bound))
    inner = policy.packages[1]
    changed = {**inner.entries, "SKILL.md": {**inner.entries["SKILL.md"], "hash": "different-observation"}}
    altered = policy.model_copy(update={"packages": [policy.packages[0], inner.model_copy(update={"entries": changed})]})
    with pytest.raises(AA2Error, match="observations_disagree"):
        snapshot_entries(altered, bound[3])
