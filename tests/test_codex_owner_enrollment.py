import shlex
import tempfile
from pathlib import Path

import pytest

from auto_agents_2.config import default_config
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.native_executable import ExecutableObservation
from auto_agents_2.private_provider_backing import PrivateProviderBacking
from auto_agents_2.provider_login_readiness import codex_enrollment_ref, prepare_codex_enrollment


@pytest.fixture
def recipe(tmp_path):
    state = tmp_path / "controller's enrollment state"
    root = state / "native-private-backing"
    selected = root / "codex"
    root.mkdir(parents=True, mode=0o700)
    selected.mkdir(mode=0o700)
    project = tmp_path / "synthetic-project"
    project.mkdir()
    executable = tmp_path / "official codex stand-in"
    executable.write_text("this stand-in would be unable to execute")
    executable.chmod(0o700)
    configured = default_config()
    configured.active_provider = "antigravity"
    configured.providers["codex"].binary = str(executable)
    identity = ExecutableObservation.read(executable)
    with tempfile.TemporaryDirectory(prefix="aa2-codex-enrollment-test-", dir="/tmp") as name:
        cwd = Path(name)
        bound = PrivateProviderBacking.observe(provider="codex", kind="codex", approved_root=root,
            authorization_ref=codex_enrollment_ref("codex", configured.config_revision, identity, cwd), forbidden=(project,))
        yield configured, state, bound, identity, selected, cwd


def test_owner_receives_fixed_vendor_enrollment_and_status_without_running(recipe, monkeypatch):
    cfg, state, bound, exe, selected, cwd = recipe
    monkeypatch.setenv("CODEX_HOME", "/unused-daily-profile")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-env-must-not-get-copied")
    commands = prepare_codex_enrollment(cfg, "codex", state=state, backing=bound, executable=exe, cwd=cwd)
    assert set(commands) == {"sign_in", "check_local_status", "device_sign_in"}
    for key, tail in {"sign_in": [], "check_local_status": ["status"], "device_sign_in": ["--device-auth"]}.items():
        rendered = commands[key]
        prefix, _, command = rendered.partition(" && umask 077 && exec ")
        assert shlex.split(prefix.removeprefix("(")) == ["cd", "--", str(cwd)]
        args = shlex.split(command.removesuffix(")"))
        assert args[:2] == ["/usr/bin/env", "-i"]
        assert f"HOME={cwd}" in args and f"CODEX_HOME={selected}" in args
        assert "unused-daily-profile" not in rendered and "synthetic-env-must-not-get-copied" not in rendered
        assert args[args.index(exe.path):] == [exe.path, "login", "-c", 'cli_auth_credentials_store="file"', *tail]
    assert not list(cwd.iterdir()) and not list(selected.iterdir())


@pytest.mark.parametrize("drift", ["wrong_provider", "relative_binary", "executable", "revision",
                                   "backing_file", "non_empty_cwd", "cwd_alias", "wrong_state"])
def test_owner_enrollment_refuses_drift_or_preexisting_inputs(recipe, drift):
    cfg, state, bound, exe, selected, cwd = recipe
    explicit = "codex"
    expected = "exact selected executable"
    if drift == "wrong_provider":
        explicit = None
    elif drift == "relative_binary":
        cfg.providers["codex"].binary = "codex"
    elif drift == "executable":
        Path(exe.path).write_text("independent stand-in drift")
    elif drift == "revision":
        cfg.config_revision += 1
        expected = "exact approved selection"
    elif drift == "wrong_state":
        state = state.parent
        expected = "exact approved selection"
    elif drift == "cwd_alias":
        cwd.rmdir()
        cwd.symlink_to(selected, target_is_directory=True)
        expected = "free of aliases"
    elif drift == "backing_file":
        (selected / "unvetted-file").write_text("synthetic content that is never opened")
        expected = "fresh owner-only"
    else:
        (cwd / "unvetted-file").write_text("synthetic content that is never opened")
        expected = "fresh owner-only"
    try:
        with pytest.raises(PolicyViolation, match=expected):
            prepare_codex_enrollment(cfg, explicit, state=state, backing=bound, executable=exe, cwd=cwd)
    finally:
        if drift == "cwd_alias":
            cwd.unlink()
            cwd.mkdir(mode=0o700)


def test_owner_enrollment_rejects_workspace_cwd_even_if_suggested_by_controller(recipe):
    cfg, state, bound, exe, _, _ = recipe
    cwd = state / "not-a-clean-enrollment-context"
    cwd.mkdir(mode=0o700)
    bound_to_bad_context = PrivateProviderBacking.observe(provider="codex", kind="codex", approved_root=bound.root,
        authorization_ref=codex_enrollment_ref("codex", cfg.config_revision, exe, cwd), forbidden=bound.forbidden)
    with pytest.raises(PolicyViolation, match="disjoint private"):
        prepare_codex_enrollment(cfg, "codex", state=state, backing=bound_to_bad_context, executable=exe, cwd=cwd)
