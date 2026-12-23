"""Public model overrides and historical verification share one option grammar."""
import json
import sys

import pytest

from auto_agents_2.config import Config, ConfigStore, Profile, ProviderConfig, fixed_arguments
from auto_agents_2.faults import StateConflict
from auto_agents_2.model_selection import choices, fixed_config, restore
from auto_agents_2.transports import BUILTIN_TRANSPORTS, ordinary_cli_options


@pytest.mark.parametrize("args", [
    ["--model", "second", "--effort=high"],
    ["--model=second", "-c", "model_reasoning_effort=high"],
    ["-m", "second", "--effort", "high"],
    ["--config", 'model="second"', "--config", "model_reasoning_effort='high'"],
])
@pytest.mark.parametrize("kind,native", [("codex", False), ("codex", True), ("antigravity", False)])
def test_ordinary_command_uses_final_choice_once(tmp_path, kind, native, args):
    profile = "balanced" if native else Profile(model="initial", effort="low", extra_args=["-m", "first"])
    billing = ["-c", "service_tier=flex"] if kind == "codex" else ["--settings", '{"useG1Credits":false}']
    cfg = Config(active_provider=kind, providers={kind: ProviderConfig(kind=kind, binary=sys.executable,
        profile_map={"balanced": profile}, extra_args=[*billing, *args])})
    selected = ConfigStore(tmp_path).resolve_ordinary("review", config=cfg)
    before = selected.copy()
    transport = BUILTIN_TRANSPORTS[kind]
    options = ordinary_cli_options(selected)
    if kind == "codex":
        argv = transport.ordinary_argv(options, tmp_path, "schema", "result", [])
        assert ("-p" in argv) == native
        assert "--effort" not in argv and argv.count("model_reasoning_effort=high") == 1
    else:
        argv = transport.ordinary_argv(options, tmp_path, "schema", "prompt", [], [])
        assert argv.count("--effort") == 1 and argv[argv.index("--effort") + 1] == "high"
    assert argv.count("-m") + argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == "second"
    assert all(argv.count(arg) == billing.count(arg) for arg in billing if arg != "-c")
    assert selected == before and selected["args"][-len(args):] == args


def test_reconstruct_only_model_choices_across_stages_and_profiles():
    cfg = Config(providers={"codex": ProviderConfig(kind="codex", binary=sys.executable,
        profile_map={"balanced": Profile(model="old", effort="medium", extra_args=["--model=next"]),
                     "deep": "native-profile-name"},
        environment={"EXAMPLE": "not-model-material"},
        extra_args=["-c", "service_tier=flex", "-m", "issued", "-c", "model_provider=fixture", "--effort=high"])})
    saved = choices(cfg)
    assert all(v not in json.dumps(saved) for v in (
        "not-model-material", "native-profile-name", "service_tier", "model_provider"))
    current = cfg.model_copy(deep=True)
    current.efforts.update(review="deep", implement="balanced")
    current.providers["codex"].profile_map["balanced"] = Profile(model="changed")
    current.providers["codex"].extra_args = ["--model", "latest", "-c", "service_tier=flex",
                                            "-c", "model_provider=fixture"]
    assert fixed_config(current) == fixed_config(cfg)
    assert restore(current, saved) == cfg
    assert current.efforts["review"] == "deep" and current.providers["codex"].extra_args[1] == "latest"
    current.sensitive_paths.append("protected.txt")
    current.providers["codex"].extra_args[-1] = "model_provider=changed"
    assert fixed_config(current) != fixed_config(cfg)
    rebuilt = restore(current, saved)
    assert rebuilt.sensitive_paths == ["protected.txt"]
    assert fixed_arguments(rebuilt.providers["codex"].extra_args)[-1] == "model_provider=changed"
    saved["providers"]["codex"]["args"] = [[0, ["-c", "service_tier=default"]]]
    with pytest.raises(StateConflict):
        restore(current, saved)
