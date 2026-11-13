"""Source-contract descriptors from explicit synthetic inputs; no host scan or native proof."""
import copy

import pytest
from pydantic import ValidationError

from auto_agents_2.codex_skill_domains import describe
from auto_agents_2.errors import AA2Error
from auto_agents_2.util import digest


def inputs():
    return dict(layers={"identity": "synthetic-stack", "order": "high_to_low", "layers": [
        {"kind": "session_flags", "config_folder": None, "identity": "flags"},
        {"kind": "project", "config_folder": "/fixture/project/app/.codex", "identity": "project-inner"},
        {"kind": "project", "config_folder": "/fixture/project/.codex", "identity": "project-outer"},
        {"kind": "user", "config_folder": "/fixture/native", "identity": "user"},
        {"kind": "system", "config_folder": "/fixture/admin", "identity": "admin"}]},
        home="/fixture/home", home_identity="synthetic-home", codex_home="/fixture/native",
        plugins={"generation": 3, "inventory_identity": "synthetic-plugins", "roots": [
            {"path": "/fixture/plugins/one/skills", "plugin_id": "same-name", "manifest_identity": "plugin-one", "discovery_mode": "recursive"},
            {"path": "/fixture/plugins/two/skills", "plugin_id": "same-name", "manifest_identity": "plugin-two", "discovery_mode": "direct_children"}]},
        extra_roots={"generation": 4, "inventory_identity": "synthetic-extras", "roots": [
            "/fixture/project/.agents/skills", "/fixture/extra/skills", "/fixture/native/skills"]},
        cwd="/fixture/project/app/sub", repo_root="/fixture/project", native_identity="synthetic-native",
        additional_dirs=["/fixture/unrelated-add-dir"])


def test_layer_plugin_extra_and_repo_order_has_first_path_identity_without_name_winners():
    value = describe(**inputs())
    assert [(row["path"], row["scope"]) for row in value["roots"]] == [
        ("/fixture/project/app/.codex/skills", "Repo"), ("/fixture/project/.codex/skills", "Repo"),
        ("/fixture/native/skills", "User"), ("/fixture/home/.agents/skills", "User"),
        ("/fixture/native/skills/.system", "System"), ("/fixture/admin/skills", "Admin"),
        ("/fixture/plugins/one/skills", "User"), ("/fixture/plugins/two/skills", "User"),
        ("/fixture/project/.agents/skills", "User"), ("/fixture/extra/skills", "User"),
        ("/fixture/project/app/.agents/skills", "Repo"), ("/fixture/project/app/sub/.agents/skills", "Repo")]
    duplicate = [row for index, row in enumerate(value["occurrences"]) if row["first_occurrence"] != index]
    assert [row["path"] for row in duplicate] == ["/fixture/native/skills", "/fixture/project/.agents/skills"]
    assert len([row for row in value["roots"] if row.get("plugin", {}).get("plugin_id") == "same-name"]) == 2
    assert all(row["freeze_absence"] and row["controller_symlinks"] == "reject" for row in value["roots"])
    assert value["system_installation"]["path"] == "/fixture/native/skills/.system"
    assert not value["system_installation"]["host_writes_authorized"]
    assert not any("unrelated-add-dir" in row["path"] for row in value["roots"])
    assert value["qualification"] == "declared_domain_descriptors_only" and value["pending_proofs"]


@pytest.mark.parametrize("missing", ["layers", "plugins", "extra_roots", "home_identity", "native_identity"])
def test_missing_inventory_or_identity_never_becomes_an_empty_domain(missing):
    args = inputs()
    args[missing] = None
    with pytest.raises((AA2Error, ValidationError)):
        describe(**args)


@pytest.mark.parametrize("field", ["layers", "home", "codex_home", "plugins", "extra_roots", "cwd", "additional_dirs", "native_identity"])
def test_each_invocation_discovery_input_changes_the_descriptor_identity(field):
    args = inputs()
    original = describe(**args)
    changed = copy.deepcopy(args)
    if field == "layers":
        changed[field]["layers"].reverse()
    elif field in {"plugins", "extra_roots"}:
        changed[field]["generation"] += 1
    elif field == "additional_dirs":
        changed[field].append("/fixture/another-add-dir")
    elif field == "cwd":
        changed[field] = "/fixture/project/app"
    else:
        changed[field] += "-changed"
    assert digest(describe(**changed)) != digest(original)


def test_explicit_empty_inventories_keep_absent_root_obligations_and_system_lifecycle():
    args = inputs()
    args["plugins"]["roots"] = []
    args["extra_roots"]["roots"] = []
    value = describe(**args)
    assert value["plugins"]["generation"] == 3 and value["extra_roots"]["generation"] == 4
    assert [row["path"] for row in value["roots"] if row["origin"] == "repo_cwd"] == [
        "/fixture/project/.agents/skills", "/fixture/project/app/.agents/skills", "/fixture/project/app/sub/.agents/skills"]
    assert all(row["freeze_absence"] for row in value["roots"])
    assert "system_installation_lifecycle" in value["pending_proofs"]
