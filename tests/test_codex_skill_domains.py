"""Source-contract descriptors from explicit synthetic inputs; no host scan or native proof."""
import copy

import pytest
from pydantic import ValidationError

from auto_agents_2.codex_skill_domains import (
    describe,
    describe_invocation,
    require_descriptor,
    require_invocation,
)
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


def invocation_inputs():
    args = inputs()
    layers = copy.deepcopy(args["layers"])
    for row in layers["layers"]:
        row["disabled"] = row["kind"] == "project"
    names = ("cwd", "repo_root", "additional_dirs", "home", "home_identity", "codex_home", "native_identity")
    invocation = {name: args[name] for name in names}
    invocation.update(mode="fresh_exec", config_cwd="/fixture/config-selection", codex_home_identity="native-root-object",
        argv_identity="exact-argv-hash", configuration_identity="all-effective-inputs-hash",
        configuration_observation="live_config_read", plugins_effective="enabled")
    return dict(invocation=invocation, layers=layers, plugins=args["plugins"], extra_roots=args["extra_roots"],
                extra_roots_origin="explicit_inventory")


def test_disabled_layers_and_primary_cwd_remain_complete_without_falsifying_native_proof():
    args = invocation_inputs()
    value = describe_invocation(**args)
    assert require_invocation(value, args["invocation"]) == value
    assert value["roots"] == describe(**inputs())["roots"]
    assert value["invocation_binding"]["layers"] == args["layers"]
    assert value["invocation"]["home"] != value["invocation"]["codex_home"]
    assert not any("config-selection" in row["path"] for row in value["roots"])
    assert value["plugins"]["roots"] == args["plugins"]["roots"]
    assert value["invocation_binding"]["invocation"]["plugins_effective"] == "enabled"
    assert value["qualification"] == "declared_domain_descriptors_only"
    assert "immutable_effective_exec_configuration" in value["pending_proofs"]
    assert "management_client_and_extraRoots_setter_closure" in value["pending_proofs"]


@pytest.mark.parametrize("field", ["mode", "cwd", "config_cwd", "home", "home_identity", "codex_home",
                                   "codex_home_identity", "native_identity", "argv_identity", "configuration_identity",
                                   "configuration_observation", "plugins_effective", "additional_dirs"])
def test_invocation_drift_cannot_reuse_a_frozen_descriptor(field):
    args = invocation_inputs()
    value = describe_invocation(**args)
    changed = copy.deepcopy(args["invocation"])
    if field == "mode":
        changed[field] = "resume_exec"
    elif field == "configuration_observation":
        changed[field] = "declared_exec_input"
    elif field == "plugins_effective":
        changed[field] = "unknown"
    elif field == "additional_dirs":
        changed[field].append("/fixture/another")
    else:
        changed[field] += "-changed"
    with pytest.raises(AA2Error, match="differs"):
        require_invocation(value, changed)


@pytest.mark.parametrize("mode", ["resume_exec", "fork_exec", "shared_service"])
def test_fresh_empty_extra_roots_are_not_a_resume_or_shared_service_contract(mode):
    args = invocation_inputs()
    args.update(extra_roots={"generation": 0, "inventory_identity": "explicit-fresh-shape", "roots": []},
                extra_roots_origin="fresh_default_empty")
    declared = describe_invocation(**args)
    assert "extraRoots_mutation_closure" in declared["pending_proofs"]
    args["invocation"]["mode"] = mode
    with pytest.raises(AA2Error, match="fresh exec"):
        describe_invocation(**args)


@pytest.mark.parametrize("change", ["disabled", "drop_layer", "feature_override"])
def test_layer_or_effective_feature_change_cannot_relabel_existing_inputs(change):
    value = describe_invocation(**invocation_inputs())
    if change == "disabled":
        value["invocation_binding"]["layers"]["layers"][1]["disabled"] = False
    elif change == "drop_layer":
        value["invocation_binding"]["layers"]["layers"].pop(1)
    else:
        value["invocation_binding"]["invocation"]["plugins_effective"] = "disabled"
    with pytest.raises(AA2Error):
        require_descriptor(value)


def test_legacy_descriptor_bytes_are_not_upgraded_to_an_invocation_observation():
    value = describe(**inputs())
    original = copy.deepcopy(value)
    assert require_descriptor(value) == original
    with pytest.raises(AA2Error, match="differs"):
        require_invocation(value, invocation_inputs()["invocation"])
    assert value == original
