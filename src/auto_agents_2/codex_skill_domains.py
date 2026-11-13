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
        expected = describe(layers=value["layers"], plugins=value["plugins"], extra_roots=value["extra_roots"], **invocation)
    except (KeyError, TypeError, ValueError) as exc:
        raise StateConflict("Codex skill descriptor is incomplete") from exc
    if value != expected:
        raise StateConflict("Codex skill descriptor differs from its explicit discovery inputs")
    return value
