"""Ordered Codex root descriptors from explicit inputs; no native qualification.

This module does not read HOME, native configuration, plugins or credentials.
The input producer must still prove the actual invocation stack and inventories.
"""
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field

from .faults import StateConflict
from .models import Record
from .util import digest

SOURCE_COMMIT = "086ccc833bc9cf01024ad2dd6af7dbd421b6bf9a"
ADAPTER = "codex-root-descriptors-v1"
INVOCATION_ADAPTER = "codex-root-descriptors-v2"


class Layer(Record):
    kind: Literal["project", "user", "system", "packaged_defaults", "mdm", "enterprise_managed",
                  "session_flags", "legacy_managed_file", "legacy_managed_mdm"]
    config_folder: str | None
    identity: str = Field(min_length=1)


class Layers(Record):
    identity: str = Field(min_length=1)
    order: Literal["high_to_low"]
    layers: list[Layer]


class PluginRoot(Record):
    path: str
    plugin_id: str = Field(min_length=1)
    manifest_identity: str = Field(min_length=1)
    discovery_mode: Literal["recursive", "direct_children"]


class Plugins(Record):
    generation: int = Field(ge=0)
    inventory_identity: str = Field(min_length=1)
    roots: list[PluginRoot]


class ExtraRoots(Record):
    generation: int = Field(ge=0)
    inventory_identity: str = Field(min_length=1)
    roots: list[str]


class InvocationLayer(Layer):
    # Disabled project layers still participate in the native skill root scan.
    disabled: bool


class InvocationLayers(Layers):
    layers: list[InvocationLayer]


class Invocation(Record):
    mode: Literal["fresh_exec", "resume_exec", "fork_exec", "shared_service"]
    cwd: str
    config_cwd: str
    repo_root: str
    additional_dirs: list[str]
    home: str
    home_identity: str = Field(min_length=1)
    codex_home: str
    codex_home_identity: str = Field(min_length=1)
    native_identity: str | dict = Field(min_length=1)
    argv_identity: str = Field(min_length=1)
    configuration_identity: str = Field(min_length=1)
    configuration_observation: Literal["declared_exec_input", "live_config_read"]
    plugins_effective: Literal["enabled", "disabled", "unknown"]


def describe_invocation(*, invocation, layers, plugins, extra_roots, extra_roots_origin):
    """Bind explicit exec inputs without equating config/read to an exec snapshot."""
    selected = Invocation.model_validate(invocation)
    observed = InvocationLayers.model_validate(layers)
    for path in (selected.config_cwd, selected.codex_home):
        absolute(path)
    extras = ExtraRoots.model_validate(extra_roots)
    installed_plugins = Plugins.model_validate(plugins)
    if extra_roots_origin not in {"explicit_inventory", "fresh_default_empty"}:
        raise StateConflict("Codex extra roots need an explicit inventory origin")
    if extra_roots_origin == "fresh_default_empty" and (
            selected.mode != "fresh_exec" or extras.roots or extras.generation != 0):
        raise StateConflict("A resumed or mutated service cannot borrow fresh exec's empty extra roots")
    if selected.plugins_effective == "disabled" and installed_plugins.roots:
        raise StateConflict("Disabled effective plugins contradict the supplied plugin roots")
    legacy_layers = {**observed.model_dump(), "layers": [row.model_dump(exclude={"disabled"}) for row in observed.layers]}
    names = ("cwd", "repo_root", "additional_dirs", "home", "home_identity", "codex_home", "native_identity")
    value = describe(layers=legacy_layers, plugins=installed_plugins.model_dump(), extra_roots=extras.model_dump(),
                     **{name: getattr(selected, name) for name in names})
    binding = {"invocation": selected.model_dump(), "layers": observed.model_dump(),
               "extra_roots_origin": extra_roots_origin}
    return {**value, "version": 2, "adapter": INVOCATION_ADAPTER, "invocation_binding": binding,
            "input_identity": digest([value["input_identity"], binding]),
            "pending_proofs": [*value["pending_proofs"], "immutable_effective_exec_configuration",
                               "primary_environment_matches_bound_cwd", "effective_plugin_state",
                               "management_client_and_extraRoots_setter_closure"]}


def require_invocation(value, invocation):
    """Reject changed dispatch inputs before a caller reserves any native work."""
    require_descriptor(value)
    if (value.get("version") != 2
            or value["invocation_binding"]["invocation"] != Invocation.model_validate(invocation).model_dump()):
        raise StateConflict("Codex invocation differs from its frozen skill discovery inputs")
    return value


def absolute(value):
    path = PurePosixPath(value)
    if not path.is_absolute() or str(path) != value or ".." in path.parts or "\x00" in value or value.startswith("//"):
        raise StateConflict("Codex skill descriptor path is not an exact absolute native path")
    return path


def describe(*, layers, home, home_identity, codex_home, plugins, extra_roots,
             cwd, repo_root, native_identity, additional_dirs=()):
    """Describe supplied domains, retaining first root-path occurrence only.

    Empty inventories must be explicit with their generation/identity. The result
    always remains unqualified, even when every syntactic input is present.
    """
    layers, plugins, extras = Layers.model_validate(layers), Plugins.model_validate(plugins), ExtraRoots.model_validate(extra_roots)
    home, codex_home, cwd, root = map(absolute, (home, codex_home, cwd, repo_root))
    if not home_identity or not native_identity or not cwd.is_relative_to(root):
        raise StateConflict("Codex skill descriptor lacks its exact invocation identities")
    additional_dirs = [str(absolute(path)) for path in additional_dirs]
    roots, occurrences, seen = [], [], {}
    def add(path, scope, origin, identity, *, plugin=None):
        name = str(path)
        occurrence = {"path": name, "scope": scope, "origin": origin, "identity": identity}
        if plugin is not None:
            occurrence["plugin"] = plugin
        index = len(occurrences)
        occurrence["first_occurrence"] = seen.get(name, index)
        occurrences.append(occurrence)
        if name in seen:
            return
        seen[name] = index
        roots.append({**occurrence, "native_directory_symlinks": "ignore" if scope == "System" else "follow",
                      "controller_symlinks": "reject", "freeze_absence": True})
    for index, layer in enumerate(layers.layers):
        if layer.config_folder is None:
            continue
        folder = absolute(layer.config_folder)
        origin = f"layer/{index}/{layer.kind}"
        if layer.kind == "project":
            add(folder / "skills", "Repo", origin, layer.identity)
        elif layer.kind == "user":
            add(folder / "skills", "User", origin, layer.identity)
            add(home / ".agents/skills", "User", origin + "/home", home_identity)
            add(folder / "skills/.system", "System", origin + "/system", layer.identity)
        elif layer.kind == "system":
            add(folder / "skills", "Admin", origin, layer.identity)
    for index, plugin in enumerate(plugins.roots):
        add(absolute(plugin.path), "User", f"plugin/{index}", plugins.inventory_identity, plugin=plugin.model_dump())
    for index, path in enumerate(extras.roots):
        add(absolute(path), "User", f"extra/{index}", extras.inventory_identity)
    chain = [directory for directory in [cwd, *cwd.parents] if directory.is_relative_to(root)]
    for directory in reversed(chain):
        add(directory / ".agents/skills", "Repo", "repo_cwd", str(directory))
    return {"version": 1, "adapter": ADAPTER, "source_commit": SOURCE_COMMIT,
        "invocation": {"cwd": str(cwd), "repo_root": str(root), "additional_dirs": additional_dirs,
            "home": str(home), "home_identity": home_identity, "codex_home": str(codex_home), "native_identity": native_identity},
        "input_identity": digest([layers.model_dump(), plugins.model_dump(), extras.model_dump()]),
        "layers": layers.model_dump(), "plugins": plugins.model_dump(), "extra_roots": extras.model_dump(),
        "roots": roots, "occurrences": occurrences,
        "catalog_order": ["scope:Repo,User,System,Admin", "name", "native_absolute_manifest_path"],
        "manifest_deduplication": "canonical_SKILL.md_path; never general name-based selection",
        "system_installation": {"path": str(codex_home / "skills/.system"),
            "marker": ".codex-system-skills.marker", "host_writes_authorized": False,
            "status": "native_installation_lifecycle_unproven"},
        "qualification": "declared_domain_descriptors_only",
        "pending_proofs": ["actual_invocation_layer_stack_and_HOME", "complete_plugin_upstream_manifests",
            "extraRoots_mutation_closure", "all_root_content_and_absence_freeze", "native_discovery_and_cache",
            "system_installation_lifecycle", "native_permissions_and_tools"]}


def require_descriptor(value):
    invocation = value.get("invocation", {})
    try:
        if value.get("version") == 2:
            expected = describe_invocation(**value["invocation_binding"],
                plugins=value["plugins"], extra_roots=value["extra_roots"])
        else:
            expected = describe(layers=value["layers"], plugins=value["plugins"], extra_roots=value["extra_roots"], **invocation)
    except (KeyError, TypeError, ValueError) as exc:
        raise StateConflict("Codex skill descriptor is incomplete") from exc
    if value != expected:
        raise StateConflict("Codex skill descriptor differs from its explicit discovery inputs")
    return value
