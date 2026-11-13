"""Complete exact-root synthetic capture, including system marker; no native calls."""
import copy
import os
import shutil
from pathlib import Path

import pytest

from auto_agents_2.artifacts import ArtifactStore
from auto_agents_2.codex_skill_domains import describe, describe_invocation, require_invocation
from auto_agents_2.errors import AA2Error
from auto_agents_2.skill_external_inputs import observe, require_objects, require_unchanged
from auto_agents_2.store import Store


@pytest.fixture
def roots(tmp_path):
    home = tmp_path / "home"
    native = home / ".codex"
    system = native / "skills/.system"
    package = system / "demo"
    for part in ("scripts", "templates", "empty/nested"):
        (package / part).mkdir(parents=True, exist_ok=True)
    (package / "SKILL.md").write_text("# Explicit fixture skill\n")
    (package / "scripts/helper").write_bytes(b"fixture\x00\xff")
    (package / "scripts/helper").chmod(0o755)
    (package / "templates/base.txt").write_text("complete fixture template")
    (system / ".codex-system-skills.marker").write_text("UNMISTAKABLE_FIXTURE_FINGERPRINT\n")
    (native / "auth.json").write_text("UNMISTAKABLE_PRIVATE_FIXTURE_SENTINEL")
    descriptor = describe(layers={"identity": "fixture-layers", "order": "high_to_low", "layers": [
        {"kind": "user", "config_folder": str(native), "identity": "fixture-user-layer"},
        {"kind": "system", "config_folder": str(tmp_path / "admin"), "identity": "fixture-admin-layer"}]},
        home=str(home), home_identity="fixture-home", codex_home=str(native),
        plugins={"generation": 0, "inventory_identity": "explicit-fixture-empty", "roots": []},
        extra_roots={"generation": 0, "inventory_identity": "explicit-fixture-empty", "roots": []},
        cwd=str(tmp_path / "project"), repo_root=str(tmp_path / "project"), native_identity={"core_sha256": "fixture-native"})
    store = Store(tmp_path / "controller")
    store.admit("synthetic external root capture", {})
    artifacts = ArtifactStore(store.root)
    selected = next(row for row in descriptor["roots"] if row["scope"] == "System")
    return descriptor, selected, artifacts, package


def test_complete_system_tree_and_marker_are_archived_without_private_siblings_or_host_refresh(roots):
    descriptor, root, artifacts, package = roots
    captured = observe(descriptor, root, artifacts=artifacts)
    require_unchanged(descriptor, captured)
    require_objects(artifacts, captured)
    assert captured["entries"]["demo/scripts/helper"]["mode"] == 0o755
    assert captured["entries"]["demo/empty/nested"] == {"kind": "directory", "mode": 0o755}
    assert artifacts.bytes(captured["system_marker"]["object"]) == b"UNMISTAKABLE_FIXTURE_FINGERPRINT\n"
    assert captured["native_fingerprint_match"] == "unproven"
    assert "auth.json" not in captured["entries"]
    assert (package.parents[2] / "auth.json").read_text() == "UNMISTAKABLE_PRIVATE_FIXTURE_SENTINEL"
    shutil.rmtree(Path(root["path"]))
    require_objects(artifacts, captured)  # Frozen content verification never rediscovers HOME.


def test_invocation_bound_descriptor_captures_exact_system_tree_without_claiming_qualification(roots):
    old, _, artifacts, package = roots
    layers = copy.deepcopy(old["layers"])
    for layer in layers["layers"]:
        layer["disabled"] = True
    invocation = {**old["invocation"], "mode": "fresh_exec", "config_cwd": old["invocation"]["cwd"],
        "codex_home_identity": "fixture-codex-home-object", "argv_identity": "fixture-argv",
        "configuration_identity": "fixture-config-read", "configuration_observation": "live_config_read",
        "plugins_effective": "unknown"}
    descriptor = describe_invocation(invocation=invocation, layers=layers, plugins=old["plugins"],
                                    extra_roots=old["extra_roots"], extra_roots_origin="explicit_inventory")
    require_invocation(descriptor, invocation)
    selected = next(row for row in descriptor["roots"] if row["scope"] == "System")
    captured = observe(descriptor, selected, artifacts=artifacts)
    require_objects(artifacts, captured)
    require_unchanged(descriptor, captured)
    assert artifacts.bytes(captured["entries"]["demo/scripts/helper"]["object"]) == b"fixture\x00\xff"
    assert captured["native_fingerprint_match"] == "unproven"
    assert descriptor["invocation_binding"]["invocation"]["plugins_effective"] == "unknown"
    assert "auth.json" not in captured["entries"]
    assert (package.parents[2] / "auth.json").read_text() == "UNMISTAKABLE_PRIVATE_FIXTURE_SENTINEL"
    with pytest.raises(AA2Error, match="differs"):
        require_invocation(descriptor, {**invocation, "configuration_identity": "later-config-read"})


@pytest.mark.parametrize("damage", ["member", "mode", "same_bytes_replacement", "marker", "root", "absent_ancestor"])
def test_complete_source_and_absence_drift_blocks_publication(roots, damage):
    descriptor, root, artifacts, package = roots
    if damage == "absent_ancestor":
        root = next(row for row in descriptor["roots"] if row["scope"] == "Admin")
    captured = observe(descriptor, root, artifacts=artifacts)
    if damage == "member":
        (package / "new/nested").mkdir(parents=True)
    elif damage == "mode":
        (package / "scripts/helper").chmod(0o644)
    elif damage == "same_bytes_replacement":
        target = package / "SKILL.md"
        data = target.read_bytes()
        target.rename(target.with_suffix(".retained"))
        target.write_bytes(data)
        target.with_suffix(".retained").unlink()
    elif damage == "marker":
        (package.parent / ".codex-system-skills.marker").write_text("changed fixture marker")
    elif damage == "root":
        package.parent.rename(package.parent.with_name("preserved-system"))
        package.parent.mkdir()
    else:
        Path(root["path"]).parent.mkdir()
    with pytest.raises(AA2Error):
        require_unchanged(descriptor, captured)
    require_objects(artifacts, captured)


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "secret", "private_root", "forged_descriptor", "extra_root"])
def test_unadmitted_types_paths_or_inventories_do_not_open_private_bytes(roots, monkeypatch, unsafe):
    descriptor, root, artifacts, package = roots
    if unsafe == "symlink":
        (package / "link").symlink_to(package.parents[2] / "auth.json")
    elif unsafe == "hardlink":
        os.link(package / "SKILL.md", package / "linked")
    elif unsafe == "secret":
        (package / ".env").write_text("UNMISTAKABLE_SECRET_PATH_PLACEHOLDER")
    elif unsafe == "private_root":
        root = {**root, "path": str(package.parents[2])}
    elif unsafe == "forged_descriptor":
        descriptor = copy.deepcopy(descriptor)
        descriptor["roots"][0]["scope"] = "Repo"
    else:
        descriptor = copy.deepcopy(descriptor)
        descriptor["extra_roots"]["roots"] = [str(package)]
        descriptor = describe(layers=descriptor["layers"], plugins=descriptor["plugins"],
                              extra_roots=descriptor["extra_roots"], **descriptor["invocation"])
        root = next(row for row in descriptor["roots"] if row["origin"] == "extra/0")
    monkeypatch.setattr(artifacts, "put_stream", lambda *a, **k: pytest.fail("unadmitted package bytes opened for archive"))
    with pytest.raises(AA2Error):
        observe(descriptor, root, artifacts=artifacts)
