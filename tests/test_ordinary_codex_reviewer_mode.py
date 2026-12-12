import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_agents_2.config import Config, ConfigStore, ProviderConfig
from auto_agents_2.ordinary_native_runtime import _codex_review_argv
from auto_agents_2.transports import CodexTransport


@pytest.mark.parametrize(
    ("kind", "role", "profile", "args", "config", "repo_config", "changes"),
    [
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"', False, True),
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"\napprovals_reviewer = "auto_review"\n[sandbox_workspace_write]\nnetwork_access = true', False, True),
        ("codex", "author", "", [], 'sandbox_mode = "workspace-write"', False, False),
        ("antigravity", "read_only", "", [], 'sandbox_mode = "workspace-write"', False, False),
        ("codex", "read_only", "work", [], 'sandbox_mode = "workspace-write"', False, False),
        ("codex", "read_only", "", ["--approve-for-me"], 'sandbox_mode = "workspace-write"', False, False),
        ("codex", "read_only", "", ["-m", "example", "-c", "sandbox_mode=read-only"],
         'sandbox_mode = "workspace-write"', False, False),
        ("codex", "read_only", "", ["-m", "--sandbox"], 'sandbox_mode = "workspace-write"', False, False),
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"', True, False),
        ("codex", "read_only", "", [], 'sandbox_mode = "read-only"', False, False),
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"\ndefault_permissions = "narrow"', False, False),
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"\n[permissions.narrow]', False, False),
        ("codex", "read_only", "", [], 'sandbox_mode = "workspace-write"\n[sandbox_read_only]', False, False),
        ("codex", "read_only", "", [], None, False, False),
        ("codex", "read_only", "", [], "invalid [", False, False),
    ],
)
def test_known_codex_workspace_write_is_narrowed_only_for_review(
    tmp_path: Path, kind, role, profile, args, config, repo_config, changes
):
    app = tmp_path / "native-home"
    app.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    if config is not None:
        (app / "config.toml").write_text(config)
    if repo_config:
        (work / ".codex").mkdir()
        (work / ".codex" / "config.toml").touch()
    ticket = SimpleNamespace(kind=kind, role=role, workspace=work)
    effective = {"native_profile": profile, "args": args}
    argv = ("/native/bin", "exec", "-m", "synthetic", "-C", str(work), *args, "--json", "-")
    expected = (*argv[:2], "-s", "read-only", *argv[2:]) if changes else argv
    assert _codex_review_argv(ticket, effective, app, argv) == expected
    if config is not None:
        assert (app / "config.toml").read_text() == config


@pytest.mark.parametrize("extra_args, narrowed", [
    (["-m", "example-model"], True),
    (["--model=example-model", "-c", 'model_reasoning_effort="high"'], True),
    (["--config", "model='example-model'", "--effort=high"], True),
    (["-c", "model_reasoning_effort=high"], True),
    (["-m", "example-model", "--print-timeout", "10"], False),
    (["--config", "model_provider=other"], False),
    (["-c", "service_tier=default"], False),
])
def test_review_with_native_profile_and_extra_args(tmp_path, extra_args, narrowed):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.toml").write_text('sandbox_mode = "workspace-write"')
    (app / "balanced.config.toml").write_text('model = "original"\nmodel_reasoning_effort = "medium"')
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    provider = ProviderConfig(kind="codex", binary=sys.executable, profile_map={"balanced": "balanced"},
                              extra_args=extra_args)
    config = Config(providers={"codex": provider})
    effective = ConfigStore(workspace).resolve_ordinary("review", config=config)
    argv = tuple(CodexTransport().ordinary_argv(effective, workspace, "schema", "output", []))
    ticket = SimpleNamespace(kind="codex", role="read_only", workspace=workspace)
    assert argv[2:4] == ("-p", "balanced")
    assert argv[6:argv.index("--json")] == tuple(extra_args)
    expected = (*argv[:2], "-s", "read-only", *argv[2:]) if narrowed else argv
    assert _codex_review_argv(ticket, effective, app, argv) == expected


@pytest.mark.parametrize("settings, legacy, narrowed", [
    ('model = "EXAMPLE_MODEL"\nmodel_reasoning_effort = "medium"', "", True),
    ('sandbox_mode = "read-only"', "", False),
    ('default_permissions = "custom"', "", False),
    ('approval_policy = "never"', "", False),
    ('invalid [', "", False),
    ('model = "EXAMPLE_MODEL"', '\n[profiles.review]\nsandbox_mode = "workspace-write"', False),
])
def test_codex_preserves_profile_selection_when_narrowing_model_only_review(tmp_path, settings, legacy, narrowed):
    app = tmp_path / "app"
    app.mkdir()
    (app / "config.toml").write_text('sandbox_mode = "workspace-write"' + legacy)
    profile = app / "review.config.toml"
    profile.write_text(settings)
    workspace = tmp_path / "candidate"
    workspace.mkdir()
    ticket = SimpleNamespace(kind="codex", role="read_only", workspace=workspace)
    effective = {"native_profile": "review", "args": []}
    argv = ("/native/bin", "exec", "-p", "review", "-C", str(workspace), "-")
    expected = (*argv[:2], "-s", "read-only", *argv[2:]) if narrowed else argv
    assert _codex_review_argv(ticket, effective, app, argv) == expected
    assert profile.read_text() == settings
    assert not (workspace / ".codex").exists()
