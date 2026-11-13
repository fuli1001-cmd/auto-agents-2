"""Exact original-worktree Git admission; controlled capture boundary only."""
import os

import pytest
from test_skill_policy import freeze
from test_skill_policy import source as source_fixture

from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_origin import original_entry, prepare_clean_admission
from auto_agents_2.workspace import WorkspaceManager, git

source = source_fixture


def admission(source):
    branch = git(source.project, "symbolic-ref", "--short", "HEAD")
    entry = original_entry(source.store, source.run, source.project, selected_head=source.base, sensitive_paths=[])
    policy = freeze(source, guards={"skills/original-entry": entry})
    receipt = prepare_clean_admission(source.store, source.run, source.project, branch, policy)
    return branch, entry, policy, receipt


def test_exact_frozen_untracked_and_ignored_members_leave_source_and_index_untouched(source):
    branch, entry, _, receipt = admission(source)
    manager = WorkspaceManager(source.project)
    index = (source.project / ".git/index").read_bytes()
    before = {p.relative_to(source.package).as_posix(): p.read_bytes() for p in source.package.rglob("*") if p.is_file()}
    with pytest.raises(AA2Error):
        manager.clean_target(branch)
    assert manager.committed_baseline(source.run, branch, skill_admission=(source.run, receipt)) == source.base
    assert original_entry(source.store, source.run, source.project, selected_head=source.base, sensitive_paths=[]) == entry
    assert (source.project / ".git/index").read_bytes() == index
    assert git(source.project, "rev-parse", "HEAD") == source.base
    assert before == {p.relative_to(source.package).as_posix(): p.read_bytes() for p in source.package.rglob("*") if p.is_file()}
    assert "?? .agents/skills/demo/SKILL.md" in git(source.project, "status", "--porcelain", "--untracked-files=all")
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


@pytest.mark.parametrize("boundary", ["before_ref", "after_ref", "third_ref"])
def test_baseline_ref_interruption_reuses_frozen_input_without_rewriting_other_ref(source, monkeypatch, boundary):
    from auto_agents_2 import skill_origin
    branch, entry, policy, receipt = admission(source)
    manager = WorkspaceManager(source.project)
    baseline_ref = "refs/aa2/" + source.run + "/baseline"
    original_git = skill_origin.observe_git
    once = []
    def interrupted(project, *args, **kwargs):
        if args[:2] == ("update-ref", baseline_ref) and not once:
            once.append(True)
            if boundary != "before_ref":
                original_git(project, *args, **kwargs)
            raise OSError("controlled baseline ref interruption")
        return original_git(project, *args, **kwargs)
    monkeypatch.setattr(skill_origin, "observe_git", interrupted)
    with pytest.raises(OSError, match="ref interruption"):
        manager.committed_baseline(source.run, branch, skill_admission=(source.run, receipt))
    monkeypatch.setattr(skill_origin, "observe_git", original_git)
    monkeypatch.setattr("auto_agents_2.skill_policy.SkillPolicyService._capture", lambda *a, **k: pytest.fail("recovery recaptured host"))
    if boundary == "third_ref":
        tree = git(source.project, "rev-parse", source.base + "^{tree}")
        third = git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                    "commit-tree", tree, "-p", source.base, input="independent fixture ref postimage\n")
        git(source.project, "update-ref", baseline_ref, third, source.base)
        with pytest.raises(AA2Error, match="third postimage"):
            manager.committed_baseline(source.run, branch, skill_admission=(source.run, receipt))
        assert git(source.project, "rev-parse", baseline_ref) == third
    else:
        assert manager.committed_baseline(source.run, branch, skill_admission=(source.run, receipt)) == source.base
        assert git(source.project, "rev-parse", baseline_ref) == source.base
    assert source.store.get(source.run, "skills/policy") == policy
    assert source.store.get(source.run, "skills/original-entry") == entry
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


def test_clean_receipt_interruption_rederives_only_the_same_frozen_preimage(source, monkeypatch):
    from auto_agents_2.artifacts import ArtifactStore
    branch = git(source.project, "symbolic-ref", "--short", "HEAD")
    entry = original_entry(source.store, source.run, source.project, selected_head=source.base, sensitive_paths=[])
    policy = freeze(source, guards={"skills/original-entry": entry})
    put = ArtifactStore.put
    def interrupted(self, value, kind="document"):
        result = put(self, value, kind)
        if kind == "skill_clean_admission":
            raise OSError("controlled clean receipt interruption")
        return result
    with monkeypatch.context() as patch:
        patch.setattr(ArtifactStore, "put", interrupted)
        with pytest.raises(OSError, match="receipt interruption"):
            prepare_clean_admission(source.store, source.run, source.project, branch, policy)
    monkeypatch.setattr("auto_agents_2.skill_policy.SkillPolicyService._capture", lambda *a, **k: pytest.fail("host recapture"))
    receipt = prepare_clean_admission(source.store, source.run, source.project, branch, policy)
    assert WorkspaceManager(source.project).committed_baseline(source.run, branch,
        skill_admission=(source.run, receipt)) == source.base
    assert source.store.get(source.run, "rounds/T1") == {"round": 7}


def test_index_conflict_cannot_be_admitted_as_untracked_skill_input(source):
    branch, _, _, receipt = admission(source)
    oid = git(source.project, "rev-parse", source.base + ":README.md")
    git(source.project, "update-index", "--index-info", input=(
        "0 " + "0" * 40 + "\tREADME.md\n"
        + "".join(f"100644 {oid} {stage}\tREADME.md\n" for stage in (1, 2, 3))))
    conflicted = git(source.project, "ls-files", "--stage", "-z")
    with pytest.raises(AA2Error):
        WorkspaceManager(source.project).committed_baseline(source.run, branch, skill_admission=(source.run, receipt))
    assert git(source.project, "ls-files", "--stage", "-z") == conflicted


def test_root_replaced_after_clean_cannot_initialize_state_in_the_user_postimage(source, monkeypatch):
    branch, _, _, receipt = admission(source)
    manager = WorkspaceManager(source.project)
    clean = manager.clean_target
    def replaced(*args, **kwargs):
        clean(*args, **kwargs)
        source.project.rename(source.project.with_name("retained-original-project"))
        source.project.mkdir()
        (source.project / "user.txt").write_text("untouched replacement root")
    monkeypatch.setattr(manager, "clean_target", replaced)
    with pytest.raises(AA2Error, match="state database does not exist"):
        manager.committed_baseline(source.run, branch, skill_admission=(source.run, receipt))
    assert not (source.project / ".aa2").exists()
    assert (source.project / "user.txt").read_text() == "untouched replacement root"


@pytest.mark.parametrize("damage", ["ordinary_untracked", "staged", "tracked_dirty", "member", "empty_directory",
                                   "mode", "index_identity", "head", "branch", "root", "process"])
def test_origin_drift_or_nonmember_dirt_never_receives_the_skill_exception(source, damage):
    branch, entry, policy, receipt = admission(source)
    if damage == "ordinary_untracked":
        (source.project / "user.txt").write_text("preserve unrelated user file")
    elif damage == "staged":
        git(source.project, "add", ".agents/skills/demo/SKILL.md")
    elif damage == "tracked_dirty":
        (source.project / "README.md").write_text("preserve tracked user change")
    elif damage == "member":
        (source.package / "assets/new.bin").write_bytes(b"preserve ignored new member")
    elif damage == "empty_directory":
        (source.package / "new/nested").mkdir(parents=True)
    elif damage == "mode":
        (source.package / "scripts/run.py").chmod(0o644)
    elif damage == "index_identity":
        path = source.project / ".git/index"
        replacement = path.with_name("replacement-index")
        replacement.write_bytes(path.read_bytes())
        os.replace(replacement, path)
    elif damage == "head":
        git(source.project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "concurrent user commit")
    elif damage == "branch":
        git(source.project, "switch", "-c", "concurrent-user-branch")
    elif damage == "root":
        source.project.rename(source.project.with_name("retained-original-project"))
        source.project.mkdir()
        (source.project / "user.txt").write_text("preserve replacement root")
    else:
        directory = source.store.root / "processes"
        directory.mkdir()
        (directory / "unknown.json").write_text('{"status":"starting","pid":2147483647}\n')
    before = {p.relative_to(source.project).as_posix(): p.read_bytes() for p in source.project.rglob("*")
              if p.is_file() and ".aa2" not in p.relative_to(source.project).parts}
    with pytest.raises(AA2Error):
        WorkspaceManager(source.project).committed_baseline(source.run, branch, skill_admission=(source.run, receipt))
    assert before == {p.relative_to(source.project).as_posix(): p.read_bytes() for p in source.project.rglob("*")
                      if p.is_file() and ".aa2" not in p.relative_to(source.project).parts}
    if damage == "root":
        assert not (source.project / ".aa2").exists()
    else:
        assert source.store.get(source.run, "skills/original-entry") == entry
        assert source.store.get(source.run, "skills/policy") == policy
        assert source.store.get(source.run, "rounds/T1") == {"round": 7}
