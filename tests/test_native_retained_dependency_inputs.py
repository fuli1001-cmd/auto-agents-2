"""Pure existing environment-input resolution; no installer/provider qualification."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2.config import EnvironmentConfig
from auto_agents_2.errors import AA2Error
from auto_agents_2.task_plan_continuity import _native_dependency_inputs


def inputs(root):
    bodies = {".npmrc": "audit=false\n", "package.json": json.dumps({"name": "fixture", "dependencies": {"local": "file:./node-local"}}),
        "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {"node_modules/local": {"link": True, "resolved": "node-local"}}}),
        "node-local/package.json": json.dumps({"name": "local", "version": "1.0.0"}), "node-local/data/nested.txt": "old node input\n",
        "cfg/custom.yml": "dependencies:\n  - python=3.11\n  - pip:\n      - packaging==24.0\n",
        "deps/selected.txt": "-r nested.txt\n-e ./python-local\n", "deps/nested.txt": "packaging==24.0\n",
        "python-local/pyproject.toml": '[project]\nname="fixture-python"\nversion="0.0.0"\n',
        "python-local/package/data.txt": "old Python local input\n"}
    for name, body in bodies.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    return bodies


def engine_and_plan():
    config = SimpleNamespace(environment=EnvironmentConfig(environment_file="cfg/custom.yml", requirements_file="deps/selected.txt"), sensitive_paths=[])
    return SimpleNamespace(config=SimpleNamespace(load=lambda: config)), SimpleNamespace(environment_file="", requirements_file="")


@pytest.mark.parametrize("change", [".npmrc", "node-local/data/nested.txt", "python-local/package/data.txt", "cfg/custom.yml", "deps/nested.txt"])
def test_retained_input_resolution_detects_existing_contract_inputs_outside_task_scope(tmp_path, change):
    old, current = tmp_path / "old", tmp_path / "current"
    paths = inputs(old)
    inputs(current)
    engine, plan = engine_and_plan()
    original = _native_dependency_inputs(engine, old, plan, paths)
    assert _native_dependency_inputs(engine, current, plan, paths) == original
    path = current / change
    path.write_text(path.read_text().replace("24.0", "24.1") if change.endswith(("yml", "nested.txt")) and "24.0" in path.read_text()
                    else path.read_text() + "\nchanged input\n")
    assert _native_dependency_inputs(engine, current, plan, paths) != original


def test_retained_input_resolution_refuses_external_file_dependency_without_reading_it(tmp_path, monkeypatch):
    root = tmp_path / "current"
    paths = inputs(root)
    external = tmp_path / "outside"
    external.mkdir()
    (external / "private-placeholder.txt").write_text("SYNTHETIC_PRIVATE_PLACEHOLDER\n")
    (root / "package.json").write_text(json.dumps({"dependencies": {"outside": "file:../outside"}}))
    read = Path.read_bytes
    def denied(path):
        if path.is_relative_to(external):
            pytest.fail("An external dependency must be refused before body reads")
        return read(path)
    monkeypatch.setattr(Path, "read_bytes", denied)
    engine, plan = engine_and_plan()
    with pytest.raises(AA2Error, match="inside the execution workspace"):
        _native_dependency_inputs(engine, root, plan, paths)
