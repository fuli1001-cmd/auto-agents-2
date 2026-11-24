"""Ordinary provider selections do not inspect or fingerprint native accounts."""
import pytest

from auto_agents_2.config import Config, ConfigStore, Profile, ProviderConfig
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import ConfigurationError
from auto_agents_2.evidence import invocation_identity
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import DocumentResult
from auto_agents_2.providers import ORDINARY_EXECUTION_PROTOCOL, ProviderRouter
from auto_agents_2.util import digest, write_json


@pytest.fixture
def ordinary(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    user_home = tmp_path / "fake-normal-home"
    user_home.mkdir()
    executable_locations = tmp_path / "bin"
    executable_locations.mkdir()
    for name in ("codex", "agy"):
        real = tmp_path / f"{name}-target"
        real.write_text("#!/bin/sh\nexit 97\n")
        real.chmod(0o700)
        (executable_locations / name).symlink_to(real)
    monkeypatch.setenv("PATH", str(executable_locations))
    monkeypatch.setenv("CODEX_HOME", str(user_home))
    monkeypatch.setenv("HOME", str(user_home))
    store = ConfigStore(project)
    config = Config(active_provider="ordinary-code", providers={
        "ordinary-code": ProviderConfig(kind="codex", binary="codex",
            profile_map={"deep": "design", "balanced": Profile()}),
        "ordinary-agy": ProviderConfig(kind="antigravity", binary="agy",
            profile_map={"deep": "agy-profile.json", "balanced": Profile()},
            extra_args=["--effort=high", "--settings", '{"useG1Credits":false}']),
    })
    write_json(store.path, config.model_dump(mode="json"))
    profile = store.path.parent / "agy-profile.json"
    write_json(profile, {"model": "fixture-native-model", "effort": "low",
                         "environment": {"NONPUBLIC_TEST_VARIABLE": "synthetic-value-one"},
                         "extra_args": ["--model", "fixture-override-model"]})
    return WorkflowEngine(project), user_home, executable_locations, profile


def no_native_io(monkeypatch, native):
    from pathlib import Path

    def forbidden(*args, **kwargs):
        pytest.fail("ordinary selection consulted native login or settings")

    def checked(method):
        def run(path, *args, **kwargs):
            if path.is_relative_to(native):
                forbidden()
            return method(path, *args, **kwargs)
        return run

    for name in ("open", "read_bytes", "read_text", "stat", "lstat", "glob", "iterdir"):
        monkeypatch.setattr(Path, name, checked(getattr(Path, name)))
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", forbidden)
    monkeypatch.setattr(ProviderRouter, "_native_inputs", forbidden)
    monkeypatch.setattr(ConfigStore, "resolve", forbidden)


def test_router_uses_path_symlinks_and_public_fields_only(ordinary, monkeypatch):
    engine, native, bin_dir, profile = ordinary
    (native / "design.config.toml").write_text("this non-TOML fixture must never be opened")
    (native / "auth.json").write_text("synthetic old login")
    no_native_io(monkeypatch, native)
    active = engine.agent.effective("clarify")
    assert active["provider"] == "ordinary-code" and active["kind"] == "codex"
    assert active["binary"] == str(bin_dir / "codex")
    assert active["native_profile"] == "design"
    assert active["model"] == active["effort"] == ""
    other = engine.agent.effective("clarify", "ordinary-agy")
    assert other["kind"] == "antigravity" and other["binary"] == str(bin_dir / "agy")
    assert (other["native_profile"], other["model"], other["effort"]) == ("", "fixture-override-model", "high")
    assert other["args"][-2:] == ["--settings", '{"useG1Credits":false}']
    default = engine.agent.effective("not-a-stage")
    assert default["level"] == "balanced" and default["native_profile"] == ""
    assert "environment" not in active and "environment" not in other
    identity = engine.agent.execution_identity("clarify")
    assert identity == digest([ORDINARY_EXECUTION_PROTOCOL, "clarify", active["fingerprint"]])
    monkeypatch.setenv("TEST_INHERITED_ENVIRONMENT", "synthetic-different-value")
    monkeypatch.setenv("CODEX_HOME", "/this/unused/account/change/does/not/matter")
    assert engine.agent.execution_identity("clarify") == identity
    body = Profile.model_validate_json(profile.read_bytes()).model_dump()
    body["environment"]["NONPUBLIC_TEST_VARIABLE"] = "synthetic-value-two"
    write_json(profile, body)
    assert engine.agent.effective("clarify", "ordinary-agy")["fingerprint"] == other["fingerprint"]
    body["extra_args"] = ["--model=fixture-other-model"]
    write_json(profile, body)
    assert engine.agent.effective("clarify", "ordinary-agy")["fingerprint"] != other["fingerprint"]


def test_public_identity_does_not_pin_cli_bytes_at_selection(ordinary):
    engine, _, bin_dir, _ = ordinary
    identity = engine.agent.execution_identity("clarify")
    # Updating an ordinary installed executable is not a request for a new
    # login or a manual version approval. The launch owns physical evidence.
    (bin_dir / "codex").resolve().write_text("#!/bin/sh\\nexit 96\\n")
    assert engine.agent.execution_identity("clarify") == identity


@pytest.mark.parametrize("name, selector", [
    ("ordinary-code", "../profile"), ("ordinary-code", "back\\slash"),
    ("ordinary-code", "nul\x00selector"), ("ordinary-code", ""),
])
def test_bad_native_profile_is_rejected_without_native_reads(ordinary, monkeypatch, name, selector):
    engine, native, _, _ = ordinary
    no_native_io(monkeypatch, native)
    body = engine.config.load().model_dump(mode="json")
    body["providers"][name]["profile_map"]["deep"] = selector
    write_json(engine.config.path, body)
    with pytest.raises(ConfigurationError, match="single profile name"):
        engine.agent.effective("clarify", name)


@pytest.mark.parametrize("name, args, error", [
    ("ordinary-code", ["--dangerously-bypass-approvals-and-sandbox"], "Unsupported"),
    ("ordinary-code", ["-c", "sandbox_mode=unsafe"], "Unsupported"),
    ("ordinary-code", ["--model", "bad\x00value"], "Unsupported"),
    ("ordinary-agy", ["--settings", '{"useG1Credits":true,"toolPermission":"unsafe"}'], "Antigravity"),
    ("ordinary-agy", ["--settings", '{"useG1Credits":true}', "--settings",
                      '{"useG1Credits":false}'], "Unsupported"),
])
async def test_new_explicit_start_validates_selection_before_mutation(ordinary, monkeypatch, name, args, error):
    engine, native, _, _ = ordinary
    no_native_io(monkeypatch, native)
    body = engine.config.load().model_dump(mode="json")
    body["providers"][name]["extra_args"] = args
    write_json(engine.config.path, body)
    before = engine.config.path.read_bytes()
    # Only substitute the as-yet-unqualified admission boundary. The actual
    # startup must reach its own resolver and stop before changing state.
    monkeypatch.setattr("auto_agents_2.engine.require_shared_runtime", lambda *_, **__: None)

    def forbidden(*args, **kwargs):
        pytest.fail("invalid selection reached project migration, mutation or provider spawn")

    monkeypatch.setattr(engine.store, "migrate", forbidden)
    monkeypatch.setattr(engine.config, "activate", forbidden)
    monkeypatch.setattr(engine.sandbox, "spawn", forbidden)
    with pytest.raises(ConfigurationError, match=error):
        await engine.start(requirements_text="Write a local fixture.", provider=name)
    assert engine.config.path.read_bytes() == before and engine.store.current() is None


@pytest.mark.parametrize("shape", ["public-v1", "unknown-older", "unknown-protocol"])
async def test_retained_receipt_is_replayed_or_held_without_resolving_today(ordinary, monkeypatch, shape):
    engine, native, _, _ = ordinary
    no_native_io(monkeypatch, native)
    stage, operation = "readme", "readme-fixture"
    rid = engine.store.admit("synthetic-source", {})["id"]
    text = DocumentResult(summary="retained summary", document="retained result")
    cfg = engine.config.load()
    # Reproduce the shipped historical public identity, independently of new code.
    component = digest(["ordinary-public-provider-v1", "ordinary-code", "codex",
                        stage, cfg.efforts[stage], cfg.config_revision])
    old_identity = invocation_identity(stage, {}, DocumentResult, engine.project, cfg, execution=component)
    invocation = {"result": text.model_dump(mode="json"), "identity": old_identity}
    if shape == "unknown-older":
        invocation["identity"] = digest(["older-native-receipt"])
    if shape == "unknown-protocol":
        invocation["execution_protocol"] = ["malformed"]
    engine.store.checkpoint(rid, "invocation/" + operation, invocation)

    def forbidden(*args, **kwargs):
        pytest.fail("retained receipt was re-derived from today's executable or dispatched")

    monkeypatch.setattr(engine.agent, "execution_identity", forbidden)
    monkeypatch.setattr(engine.agent, "invoke", forbidden)
    if shape == "public-v1":
        assert await engine._invoke_once(stage, {}, DocumentResult, engine.project, rid, operation) == text
    else:
        with pytest.raises(StateConflict, match="receipt protocol|no redispatch"):
            await engine._invoke_once(stage, {}, DocumentResult, engine.project, rid, operation)
    assert engine.store.get(rid, "invocation/" + operation) == invocation


async def test_new_invocation_records_public_protocol_with_synthetic_agent(ordinary, monkeypatch):
    engine, native, _, _ = ordinary
    no_native_io(monkeypatch, native)
    stage, operation = "readme", "new-readme-fixture"
    rid = engine.store.admit("synthetic-source", {})["id"]
    expected = DocumentResult(summary="new summary", document="new result")

    async def fake_invoke(*args, **kwargs):
        return expected

    async def no_disk_gate(*args, **kwargs):
        pass

    monkeypatch.setattr(engine.agent, "invoke", fake_invoke)
    monkeypatch.setattr(engine, "_storage_boundary", no_disk_gate)
    assert await engine._invoke_once(stage, {}, DocumentResult, engine.project, rid, operation) == expected
    saved = engine.store.get(rid, "invocation/" + operation)
    assert saved["execution_protocol"] == ORDINARY_EXECUTION_PROTOCOL
    component = engine.agent.execution_identity(stage)
    assert saved["identity"] == invocation_identity(stage, {}, DocumentResult, engine.project,
                                                     engine.config.load(), execution=component)
