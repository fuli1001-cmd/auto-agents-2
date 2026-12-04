import sys
from pathlib import Path

import pytest
from test_candidate_workspace import candidate, sealed  # noqa: F401
from test_runtime import configured

from auto_agents_2.environment import Environment
from auto_agents_2.errors import VerificationPreparationError
from auto_agents_2.evidence import CHECKER_VERSION, reusable
from auto_agents_2.models import Command
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.test_reports import python_module, read_junit, report_command
from auto_agents_2.test_reports import test_runner as runner_for
from auto_agents_2.util import write_json
from auto_agents_2.verification import VerificationService, passed


@pytest.mark.parametrize("options", [
    ["-B", "-m", "pytest"], ["-Bu", "-W", "error", "-X", "dev", "-m", "pytest"],
    ["-I", "-Wignore", "-Xdev", "-mpytest"], ["-Bmpytest"],
    ["--check-hash-based-pycs", "never", "-m", "pytest"],
])
def test_python_options_are_parsed_before_the_module(options):
    assert python_module(["/env/bin/python3.12", *options, "-q"]) == "pytest"


@pytest.mark.parametrize("argv", [
    ["python", "script.py", "-m", "pytest"], ["python", "-c", "pass", "-m", "pytest"],
    ["python", "--", "-m", "pytest"], ["python", "-W", "-m", "pytest"],
    ["node", "-m", "pytest"], ["python", "-X"], ["python", "-m"],
])
def test_python_script_arguments_cannot_impersonate_pytest(argv):
    assert python_module(argv) == ""


@pytest.mark.parametrize("script,runner", [
    ("vitest run", "vitest"), ("playwright test", "playwright"),
    ("vitest run && echo complete", ""), ("echo vitest", ""), ("node runner.js", ""),
])
def test_npm_runner_is_read_from_the_actual_script(tmp_path, script, runner):
    write_json(tmp_path / "package.json", {"scripts": {"test": script, "test:e2e": script}})
    for argv in (["npm", "test"], ["npm", "run", "test:e2e", "--", "selected.spec.ts"]):
        assert runner_for(argv, tmp_path) == runner
        effective, variables = report_command(argv, runner, tmp_path / "junit.xml", cwd=tmp_path)
        if runner:
            assert effective[effective.index("--") + 1:]
            assert "--reporter=line,junit" in effective if runner == "playwright" else "--reporter=junit" in effective
            if runner == "playwright":
                assert variables["PLAYWRIGHT_JUNIT_OUTPUT_FILE"] == str(tmp_path / "junit.xml")


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [
    ["python", "-B", "-m", "pytest"], ["python3.11", "-W", "ignore", "-X", "dev", "-m", "pytest"],
    [sys.executable, "-I", "-m", "pytest"], ["python", "-Bmpytest"], ["pytest"],
])
async def test_flagged_pytest_captures_cases_in_the_selected_environment(tmp_path, argv):
    _, store = configured(tmp_path)
    (tmp_path / "test_sample.py").write_text("def test_pass(): assert 2 + 3 == 5\n")
    environment = Environment(Path(sys.prefix), "selected-env")
    service = VerificationService(store.root, SandboxRunner(store.root))
    command = Command(argv=[*argv, "-q", "--", "test_sample.py"], expected_tests=1)
    result = (await service.run([command], tmp_path, environment))[0]
    assert passed([result]) and result.process_exit_code == 0 and result.tests == 1
    assert result.report_status == "valid" and result.test_ids == ["test_sample::test_pass"]
    assert result.effective_argv[0] == str(environment.prefix / "bin/python")
    assert result.checker_version == CHECKER_VERSION and result.report
    assert reusable([command], [result], tmp_path, environment, service.artifacts).allowed
    obsolete = result.model_copy(update={"checker_version": "verification-v2"})
    assert not reusable([command], [obsolete], tmp_path, environment, service.artifacts).allowed
    missing = result.model_copy(update={"report": {}})
    assert not reusable([command], [missing], tmp_path, environment, service.artifacts).allowed
    damaged_attachment = result.model_copy(update={"attachments": [{"path": "trace.zip", "artifact": {}}]})
    assert not reusable([command], [damaged_attachment], tmp_path, environment, service.artifacts).allowed


@pytest.mark.parametrize("body", [
    b"<testsuite/>", b"<report><testcase name='invented'/></report>",
    b"<testsuite tests='2'><testcase name='only-one'/></testsuite>",
    b"<testsuite><testcase name='same'/><testcase name='same'/></testsuite>",
    b"<testsuite errors='-1'><testcase name='a'/></testsuite>",
])
def test_incomplete_or_inconsistent_reports_are_not_passing_evidence(body):
    with pytest.raises(ValueError):
        read_junit(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("report,raw_code,reason,status", [
    (None, 0, "test_report_missing", "missing"),
    ("<testsuite", 0, "test_report_invalid", "invalid"),
    ("<testsuite><testcase name='a'><skipped/></testcase></testsuite>", 0, "insufficient_test_cases", "valid"),
    ("<testsuite errors='1'><testcase name='a'/></testsuite>", 0, "test_report_failed", "valid"),
    ("<testsuite><testcase name='a'/></testsuite>", 7, "process_failed", "valid"),
])
async def test_raw_process_status_is_preserved_when_evidence_gate_rejects(tmp_path, report, raw_code, reason, status):
    _, store = configured(tmp_path)
    executable = tmp_path / "pytest"
    executable.write_text(f"#!{sys.executable}\nimport pathlib,sys\n"
                          "path=next(arg.split('=',1)[1] for arg in sys.argv if arg.startswith('--junitxml='))\n"
                          f"body={report!r}\n"
                          "if body is not None: pathlib.Path(path).write_text(body)\n"
                          f"print('171 passed')\nsys.exit({raw_code})\n")
    executable.chmod(0o755)
    service = VerificationService(store.root, SandboxRunner(store.root))
    result = (await service.run([Command(argv=[str(executable)], expected_tests=1)], tmp_path))[0]
    assert result.process_exit_code == raw_code and result.exit_code != 0
    assert result.report_status == status and reason in result.failure_reasons
    assert reason in result.output and not passed([result])
    if report is not None:
        assert service.artifacts.read(result.report) == report


async def test_unsupported_test_wrapper_stops_the_batch_before_any_process(tmp_path):
    _, store = configured(tmp_path)
    service = VerificationService(store.root, SandboxRunner(store.root))
    marker = tmp_path / "ran"
    first = Command(argv=[sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"])
    counted = Command(argv=[sys.executable, "-c", "print('171 passed')"], expected_tests=1)
    with pytest.raises(VerificationPreparationError, match="declared test count"):
        await service.run([first, counted], tmp_path)
    assert not marker.exists()


@pytest.mark.parametrize("launcher", [["npx", "--no-install"], ["npx", "--no-install", "--"], ["npm", "exec", "--no", "--"]])
@pytest.mark.parametrize("runner,subcommand,entry", [
    ("playwright", "test", "playwright/cli.js"), ("vitest", "run", "vitest/vitest.mjs"),
])
async def test_local_launcher_runs_only_the_instrumented_installed_runner(tmp_path, launcher, runner, subcommand, entry):
    _, store = configured(tmp_path)
    modules = tmp_path / "node_modules"
    binary = modules / ".bin" / runner
    binary.parent.mkdir(parents=True)
    target = modules / entry
    target.parent.mkdir()
    target.write_text(f"#!{sys.executable}\nimport os, pathlib, sys\n"
        "assert sys.argv[1] in {'test', 'run'} and sys.argv[-2:] == ['--', 'one-case']\n"
        "if sys.argv[1] == 'test':\n"
        "    output = pathlib.Path(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output=')))\n"
        "    assert output.name == 'playwright-results' and not output.is_relative_to(pathlib.Path.cwd() / 'playwright-results')\n"
        "    report = os.environ['PLAYWRIGHT_JUNIT_OUTPUT_FILE']\n"
        "else:\n"
        "    report = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--outputFile.junit='))\n"
        "pathlib.Path(report).write_text(\"<testsuite><testcase name='observed'/></testsuite>\")\n")
    target.chmod(0o755)
    binary.symlink_to(target)
    command = Command(argv=[*launcher, runner, subcommand, "--", "one-case"], expected_tests=1)
    service = VerificationService(store.root, SandboxRunner(store.root))
    result, = await service.run([command], tmp_path, Environment(Path(sys.prefix), "runtime"))
    assert result.argv == command.argv and result.effective_argv[0] == str(binary)
    assert result.test_runner == runner and result.tests == 1 and passed([result])


@pytest.mark.parametrize("launcher", [["npx"], ["npx", "--yes"], ["npm", "exec", "--"], ["pnpm", "exec"]])
async def test_unqualified_package_launcher_cannot_spawn(tmp_path, launcher):
    _, store = configured(tmp_path)
    service = VerificationService(store.root, SandboxRunner(store.root))
    with pytest.raises(VerificationPreparationError, match="Unsupported Node test launcher"):
        await service.run([Command(argv=[*launcher, "playwright", "test"])], tmp_path)


async def test_local_launcher_refuses_a_binary_outside_its_installed_package(tmp_path):
    _, store = configured(tmp_path)
    binary = tmp_path / "node_modules/.bin/playwright"
    binary.parent.mkdir(parents=True)
    binary.symlink_to(sys.executable)
    service = VerificationService(store.root, SandboxRunner(store.root))
    with pytest.raises(VerificationPreparationError, match="installed Playwright/Vitest entry point"):
        await service.run([Command(argv=["npx", "--no-install", "playwright", "test"], expected_tests=1)], tmp_path)


async def test_local_playwright_launcher_runs_through_the_candidate_mount(candidate):
    from test_candidate_runtime import protect

    candidates, ref, _ = candidate
    ref = sealed(candidates, ref, lambda work: None)
    await protect(candidates, ref)
    mounts = candidates.prepare_runtime(ref, [{"path": "node_modules", "role": "dependency"}])
    modules = Path(mounts[0]["backing"])
    target = modules / "playwright/cli.js"
    target.parent.mkdir()
    executable = modules / ".bin/playwright"
    executable.parent.mkdir()
    executable.symlink_to("../playwright/cli.js")
    target.write_text(f"#!{sys.executable}\nimport os,pathlib,sys\n"
        "assert pathlib.Path(__file__).resolve() == pathlib.Path('node_modules/playwright/cli.js').resolve()\n"
        "out = pathlib.Path(next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--output=')))\n"
        "out.mkdir()\n(out/'observation.json').write_text('{}')\n"
        "pathlib.Path(os.environ['PLAYWRIGHT_JUNIT_OUTPUT_FILE']).write_text("
        "\"<testsuite><testcase name='observed'/></testsuite>\")\n")
    target.chmod(0o755)
    command = Command(argv=["npx", "--no-install", "playwright", "test"], expected_tests=1)
    environment = Environment(Path(sys.prefix), "runtime")
    binding = candidates.execution_binding(ref, [command], environment=environment.execution_binding())
    service = VerificationService(candidates.store.root, SandboxRunner(candidates.store.root), candidates.resources)
    result, = await service.run_candidate(binding, environment)
    assert result.tests == 1 and passed([result])
    assert result.effective_argv[0] == str(Path(ref.source) / "node_modules/.bin/playwright")
    assert [row["path"] for row in result.attachments] == ["observation.json"]
    assert not (Path(ref.source) / "playwright-results").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("executable", ["vitest", "./node_modules/.bin/vitest"])
async def test_direct_node_runner_uses_workspace_binary_and_generated_cache_only(tmp_path, executable):
    _, store = configured(tmp_path)
    work = tmp_path / "frontend"
    binary = work / "node_modules/.bin/vitest"
    binary.parent.mkdir(parents=True)
    binary.write_text(f"#!{sys.executable}\nimport pathlib,sys\n"
                      "cache=pathlib.Path('node_modules/.vite-temp')\n"
                      "cache.mkdir(exist_ok=True)\n(cache/'config.mjs').write_text('generated')\n"
                      "path=next(arg.split('=',1)[1] for arg in sys.argv if arg.startswith('--outputFile.junit='))\n"
                      "pathlib.Path(path).write_text(\"<testsuite><testcase name='observed'/></testsuite>\")\n")
    binary.chmod(0o755)
    write_json(work / "package.json", {"name": "fixture"})
    service = VerificationService(store.root, SandboxRunner(store.root))
    environment = Environment(Path(sys.prefix), "runtime")
    command = Command(argv=[executable, "run"], cwd="frontend", expected_tests=1)
    result = (await service.run([command], tmp_path, environment))[0]
    assert result.exit_code == 0 and result.tests == 1
    assert (work / "node_modules/.vite-temp/config.mjs").is_file()
    assert reusable([command], [result], tmp_path, environment, service.artifacts).allowed


async def test_playwright_can_recreate_output_and_attachments_survive_scratch_cleanup(tmp_path):
    _, store = configured(tmp_path)
    binary = tmp_path / "node_modules/.bin/playwright"
    binary.parent.mkdir(parents=True)
    binary.write_text(f"#!{sys.executable}\nimport os,pathlib,shutil,sys\n"
                      "out=pathlib.Path(next(a.split('=',1)[1] for a in sys.argv if a.startswith('--output=')))\n"
                      "out.mkdir()\nshutil.rmtree(out)\nout.mkdir()\n"
                      "(out/'trace.zip').write_bytes(b'captured failure trace')\n"
                      "pathlib.Path(os.environ['PLAYWRIGHT_JUNIT_OUTPUT_FILE']).write_text(\""
                      "<testsuite><testcase name='failure'><failure/></testcase></testsuite>\")\n"
                      "sys.exit(1)\n")
    binary.chmod(0o755)
    service = VerificationService(store.root, SandboxRunner(store.root))
    result = (await service.run([Command(argv=["playwright", "test"], expected_tests=1)], tmp_path,
                                Environment(Path(sys.prefix), "runtime")))[0]
    assert result.process_exit_code == 1 and "test_report_failed" in result.failure_reasons
    assert result.attachments[0]["path"] == "trace.zip"
    assert service.artifacts.bytes(result.attachments[0]["artifact"]) == b"captured failure trace"
    assert not list((store.root / "tmp").glob("check_*"))
