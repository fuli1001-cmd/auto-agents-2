"""Real bwrap/script transports. These are NOT live-provider smoke results."""
import subprocess
import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate as candidate_fixture

from auto_agents_2.authoring import AuthoringService
from auto_agents_2.candidate_workspace import CandidateSpec
from auto_agents_2.config import ConfigStore
from auto_agents_2.errors import PolicyViolation, ProviderError
from auto_agents_2.faults import StateConflict
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.transports import AntigravityTransport
from auto_agents_2.util import write_json

candidate = candidate_fixture


def router_fixture(service, project, kind, *, fail=""):
    config = ConfigStore(project)
    binary = project.parent / "script-provider"
    native = project.parent / "native-fixture"
    native.mkdir()
    binary.write_text(f"#!{sys.executable}\nKIND={kind!r}\nFAIL={fail!r}\n" + '''
import json, os, pathlib, subprocess, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("controlled-fixture 1")
    sys.exit(0)
wire = sys.stdin.read()
if KIND == "antigravity":
    wire = json.loads(wire)["message"]["content"]
context = json.loads(wire.split("<context>\\n", 1)[1].split("\\n</context>", 1)[0])
root = pathlib.Path.cwd()
if KIND == "codex":
    assert args[args.index("-s") + 1] == "workspace-write"
    assert pathlib.Path(args[args.index("-C") + 1]) == root
assert not {"--full-auto", "--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox"} & set(args)
assert "--skip-git-repo-check" not in args
for target in context["blocked"]:
    try:
        pathlib.Path(target).write_text("forbidden")
    except OSError:
        pass
    else:
        raise AssertionError("a protected path became writable")
for target in context.get("unreadable", []):
    try:
        pathlib.Path(target).read_bytes()
    except OSError:
        pass
    else:
        raise AssertionError("real controller Git became readable")
for name in ["config", "index"]:
    try:
        (root / ".git" / name).write_text("forbidden")
    except OSError:
        pass
    else:
        raise AssertionError("public Git became writable")
assert (root / ".git/HEAD").read_text().strip() == "ref: refs/heads/main"
if context.get("check_public_git"):
    assert subprocess.check_output(["git", "status", "--porcelain"]) == b""
(root / "app.py").write_text("value = 2\\n")
if context.get("check_public_git"):
    assert b"+value = 2" in subprocess.check_output(["git", "diff", "--", "app.py"])
(root / "result.bin").write_bytes(bytes(range(256)))
if FAIL == "after_write":
    sys.exit(17)
response = {"summary": str(root), "recovery_request": None}
if KIND == "codex":
    pathlib.Path(args[args.index("-o")+1]).write_text("invalid" if FAIL == "metadata" else json.dumps(response))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}))
else:
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "structured_output": response,
        "usage": {"input_tokens": 3, "output_tokens": 2},
        "denied_actions": [{"action": "command", "display_name": "EXAMPLE_PLACEHOLDER"}] if FAIL == "denied" else []}}))
''')
    binary.chmod(0o755)
    body = config.load().model_dump(mode="json")
    body["active_provider"] = kind
    body["providers"][kind].update(binary=str(binary), environment={"CODEX_HOME": str(native)})
    body["execution"]["infra_retries"] = 2
    write_json(config.path, body)
    transports = {}
    if kind == "antigravity":
        transport = AntigravityTransport()
        transport.native_home = lambda _: native
        transports[kind] = transport
    sandbox = SandboxRunner(service.store.root)
    router = ProviderRouter(config, service.store, sandbox, transports=transports)
    return router, sandbox


@pytest.mark.parametrize("kind", ["codex", "antigravity"])
async def test_native_script_edits_same_candidate_under_real_bwrap(candidate, kind):
    service, original, project = candidate
    router, _ = router_fixture(service, project, kind)
    author = AuthoringService(service.store, service.resources, router)
    old = service.record(original)
    spec = CandidateSpec.model_validate(old["spec"])
    blocked = [str(project / "app.py"), str(Path(original.source) / "app.py"),
               str(service.store.root / "state.sqlite"), str(project / ".git/config"),
               str(Path(sys.executable).parent / "forbidden-fixture-write")]
    context = {"blocked": blocked, "unreadable": [str(project / ".git/config"), str(project / ".git/HEAD")],
               "check_public_git": True}
    result = await author.generate(spec, old["baseline"]["commit"], context)
    ref = result.candidate_ref
    assert result.metadata.summary == ref.source
    assert (Path(ref.source) / "app.py").read_text() == "value = 2\n"
    assert (Path(ref.source) / "result.bin").read_bytes() == bytes(range(256))
    assert (project / "app.py").read_text() == "value = 1\n"
    service.verify_seal(ref, ref.seal)
    replay = await author.generate(spec, old["baseline"]["commit"], context)
    assert replay == result
    assert service.store.usage_summary(ref.run)["total_tokens"] == 5
    started = [e for e in service.store.events(ref.run) if e["kind"] == "agent.started"]
    assert len(started) == 1
    assert service.record(ref)["cleanup"]["status"] == "cleaned"
    assert ConfigStore(project).load().active_provider == kind


@pytest.mark.parametrize("kind,fail", [("codex", "after_write"), ("codex", "metadata"),
                                       ("antigravity", "denied")])
async def test_partial_or_denied_writer_is_retained_without_retry_or_failover(candidate, kind, fail):
    service, original, project = candidate
    router, _ = router_fixture(service, project, kind, fail=fail)
    author = AuthoringService(service.store, service.resources, router)
    old = service.record(original)
    spec = CandidateSpec.model_validate(old["spec"])
    with pytest.raises(ProviderError):
        await author.generate(spec, old["baseline"]["commit"], {"blocked": []})
    with pytest.raises(StateConflict, match="already reserved or failed"):
        await author.generate(spec, old["baseline"]["commit"], {"blocked": []})
    outputs = list((service.store.root / "candidates" / spec.run).glob("*/source/result.bin"))
    assert len(outputs) == 1 and outputs[0].read_bytes() == bytes(range(256))
    assert ConfigStore(project).load().active_provider == kind
    assert len([e for e in service.store.events(spec.run) if e["kind"] == "agent.started"]) == 1


def test_final_readonly_file_and_directory_mounts_win_over_writer_ancestor(candidate):
    service, ref, project = candidate
    root = Path(ref.source)
    protected = root / "protected"
    protected.mkdir()
    (protected / "value").write_text("visible")
    external = root.parent / "immutable-file"
    external.write_text("exact")
    placeholder = root / "input.txt"
    placeholder.write_text("")
    sandbox = SandboxRunner(service.store.root)
    command = sandbox.command(["/bin/sh", "-c",
        'test "$(cat protected/value)" = visible && test "$(cat input.txt)" = exact '
        '&& ! (echo changed > protected/value) && ! (echo changed > input.txt) && echo valid > writer.txt'],
        root, [root], hidden=[project], readonly_overlays=[(protected, protected), (external, placeholder)])
    result = subprocess.run(command, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert (root / "writer.txt").read_text() == "valid\n"
    assert (protected / "value").read_text() == "visible"
    assert placeholder.read_text() == ""


def test_codex_stricter_native_policy_is_not_overridden(candidate):
    service, original, project = candidate
    router, _ = router_fixture(service, project, "codex")
    (project.parent / "native-fixture/config.toml").write_text('sandbox_mode = "read-only"\n')
    transport = router.transports["codex"]
    with pytest.raises(PolicyViolation, match="forbids candidate writes"):
        transport.require_candidate_capability(router.effective("implement", "codex"))
