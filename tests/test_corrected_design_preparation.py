"""Offline CLI launches against a single disposable native-dispatch project."""
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
from functools import partial
from pathlib import Path

import pytest
from test_design_rejection import corrected_coverage_history as corrected_coverage_history
from test_design_rejection import design_review_attempts, retained_design_defect
from test_design_rejection import workflow as workflow

from auto_agents_2 import design_rejection
from auto_agents_2.errors import PolicyViolation
from auto_agents_2.state_codec import checkpoint_wire_bytes_db
from auto_agents_2.util import digest

REPO = Path(__file__).resolve().parents[1]
BASELINE = "dfc0b0d"
CUT = 86

LAUNCHER = '''
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
from auto_agents_2 import design_rejection as owner_module
from auto_agents_2 import ordinary_managed_launch, ordinary_native_runtime
from auto_agents_2.cli import app
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.store import Store
from auto_agents_2.util import digest

fault, source = sys.argv[1:3]
del sys.argv[1:3]
assert Path(owner_module.__file__).resolve().is_relative_to(Path(source))
project = Path(sys.argv[sys.argv.index("--project") + 1])
run = sys.argv[sys.argv.index("--run") + 1]
home = project.parent / "synthetic-linux-home"
ordinary_native_runtime._linux_login = lambda: (os.getuid(), home)

async def forbidden(*args, **kwargs):
    raise AssertionError("Offline fixture attempted a network request or question")

async def no_storage_change(*args, **kwargs):
    pass

httpx.AsyncClient.send = forbidden
WorkflowEngine._ask = forbidden
WorkflowEngine._storage_boundary = no_storage_change
root = project / ".aa2/candidates" / run
mount = subprocess.check_output(["findmnt", "-J", "-T", str(root), "-o", "FSTYPE,OPTIONS"], text=True)
observation = {
    "umask": next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                   if line.startswith("Umask:")),
    "mount": json.loads(mount)["filesystems"][0],
    "parent_identity": [root.stat().st_dev, root.stat().st_ino],
}
print(json.dumps(observation), flush=True)

def cut():
    os._exit(86)

if fault == "unsupported":
    setxattr = os.setxattr
    def unsupported(fd, name, *args, **kwargs):
        if name == "system.posix_acl_default":
            raise OSError(errno.ENOTSUP, "synthetic ACL failure")
        return setxattr(fd, name, *args, **kwargs)
    os.setxattr = unsupported
elif fault == "readback":
    open_fd = os.open
    def wrong_mode(path, flags, mode=0o777, **kwargs):
        return open_fd(path, flags, 0o600 if path == "ordinary" else mode, **kwargs)
    os.open = wrong_mode
elif fault in {"before-admission", "after-admission"}:
    from auto_agents_2 import skill_candidates
    reserve = skill_candidates.reserve_candidate
    def reserve_candidate(*args, **kwargs):
        if fault == "before-admission":
            cut()
        reserve(*args, **kwargs)
        cut()
    skill_candidates.reserve_candidate = reserve_candidate
elif fault in {"before-claim", "after-claim"}:
    reserve = ordinary_managed_launch.reserve_owned_attempt
    def claim(*args, **kwargs):
        if fault == "before-claim":
            cut()
        reserve(*args, **kwargs)
        cut()
    ordinary_managed_launch.reserve_owned_attempt = claim
elif fault in {"during-admission", "before-review-slot", "before-stop"}:
    put = Store._put
    def write(self, db, rid, key, value, **kwargs):
        if fault == "during-admission" and key.startswith(owner_module.CORRECTED) and key.endswith("/preparation-resume"):
            put(self, db, rid, key, value, **kwargs)
            cut()
        suffix = "/review" if fault == "before-review-slot" else "/preparation-resume/finished"
        if key.startswith(owner_module.CORRECTED) and key.endswith(suffix):
            cut()
        return put(self, db, rid, key, value, **kwargs)
    Store._put = write
elif fault == "after-review-slot":
    invoke = WorkflowEngine._invoke_once
    async def invoke_once(self, stage, *args, **kwargs):
        if stage == "review":
            cut()
        return await invoke(self, stage, *args, **kwargs)
    WorkflowEngine._invoke_once = invoke_once
elif fault == "after-reset":
    complete = Store.complete_replan
    def complete_replan(*args, **kwargs):
        complete(*args, **kwargs)
        cut()
    Store.complete_replan = complete_replan
elif fault == "after-stop":
    finish = owner_module.CorrectedDesignRejection.finish
    def publish(*args, **kwargs):
        finish(*args, **kwargs)
        cut()
    owner_module.CorrectedDesignRejection.finish = publish
elif fault in {"before-review-result", "after-review-result"}:
    save = Store.checkpoints
    def checkpoints(self, rid, values, **kwargs):
        review = any(key.startswith("provider-result/design/review/") for key in values)
        if review and fault == "before-review-result":
            cut()
        result = save(self, rid, values, **kwargs)
        if review:
            cut()
        return result
    Store.checkpoints = checkpoints
elif fault in {"binding", "reset", "cleanup", "extra-marker", "completed", "malformed", "versioned"}:
    checkpoint = Store.checkpoint_get_db
    def get(db, rid, key, default=None):
        row = checkpoint(db, rid, key, default)
        if not isinstance(row, dict):
            return row
        if key.startswith(owner_module.CORRECTED) and key.endswith("/finished"):
            if fault == "binding":
                return {**row, "authorization": {}}
            if fault in {"completed", "malformed"}:
                return {**row, "status": "approved" if fault == "completed" else "malformed"}
            if fault == "versioned":
                return {**row, "version": 1}
        if fault == "reset" and key.startswith(owner_module.CORRECTED) and key.endswith("/reset"):
            return {**row, "rows": {}}
        if fault == "cleanup" and key.startswith("provider-cleanup/"):
            return {**row, "status": "running"}
        if fault == "extra-marker" and key == owner_module.DESIGN:
            return {**row, "candidate": None}
        return row
    Store.checkpoint_get_db = staticmethod(get)
elif fault in {"slot", "legacy-slot", "guard", "lease", "dispatch", "claim", "result", "invocation", "review-slot", "pending"}:
    from auto_agents_2.candidate_workspace import CandidateSpec
    from auto_agents_2.skill_candidates import reservation_inputs

    rows = Store.checkpoint_rows_db
    keys = Store.checkpoint_keys_db
    store = Store(project, readonly=True)
    marker = store.get(run, owner_module.DESIGN)
    spec = CandidateSpec.model_validate(marker["spec"])
    scope, legacy, guard, _ = reservation_inputs(spec, marker["base"], None, None, None)
    with store.connect() as db:
        authorization = owner_module._authorization(store, db, run)[0]
    injected = {
        "slot": (scope, {}),
        "legacy-slot": (legacy, {}),
        "guard": (guard, {}),
        "lease": ("authoring/" + digest(["design", spec.generation]), {"status": "dispatched"}),
        "dispatch": ("candidate-dispatch/offline_orphan", {"attempt": "offline_orphan"}),
        "claim": (f"infra/design/workspace/{spec.generation}/codex", {"status": "reserved", "pending": True}),
        "result": (f"provider-result/design/workspace/{spec.generation}", {}),
        "invocation": ("invocation/design/review/orphan", {}),
        "review-slot": (authorization.removesuffix("/authorized") + "/review", {}),
        "pending": (owner_module.PENDING, None),
    }
    name, value = injected[fault]
    def get_rows(db, rid, **kwargs):
        result = rows(db, rid, **kwargs)
        if name in (kwargs.get("keys") or ()) or (
                kwargs.get("prefix") is not None and name.startswith(kwargs["prefix"])):
            result.append((name, value))
        return result
    def get_keys(db, rid, **kwargs):
        result = keys(db, rid, **kwargs)
        if kwargs.get("prefix") is not None and name.startswith(kwargs["prefix"]):
            result.append(name)
        return result
    Store.checkpoint_rows_db = staticmethod(get_rows)
    Store.checkpoint_keys_db = staticmethod(get_keys)

app()
'''


@pytest.fixture(autouse=True)
def synthetic_native_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "synthetic-linux-home/.codex"))


@pytest.fixture(scope="module")
def legacy_source(tmp_path_factory):
    path = tmp_path_factory.mktemp("legacy-aa2")
    archive = subprocess.check_output(["git", "archive", BASELINE, "src"], cwd=REPO)
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(path, filter="data")
    return path / "src"


def cli(workflow, run, mask, *, source=REPO / "src", fault="", spawn=False):
    launcher = workflow.project.parent / "resume-inert.py"
    if not launcher.exists():
        launcher.write_text(LAUNCHER)
    home = workflow.project.parent / "synthetic-linux-home"
    args = [sys.executable, str(launcher), fault, str(source), "resume", "--project", str(workflow.project), "--run", run]
    process = subprocess.Popen(args, umask=mask, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
             "PYTHONPATH": str(source), "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1"})
    return process if spawn else launched(workflow, run, mask, process)


def launched(workflow, run, mask, process):
    output, _ = process.communicate(timeout=90)
    json_line, _, _ = output.partition("\n")
    observed = json.loads(json_line)
    root = workflow.store.root / "candidates" / run
    expected = subprocess.check_output(["findmnt", "-J", "-T", str(root), "-o", "FSTYPE,OPTIONS"], text=True)
    assert observed == {"umask": f"{mask:04o}", "mount": json.loads(expected)["filesystems"][0],
                        "parent_identity": [root.stat().st_dev, root.stat().st_ino]}
    return process.returncode, output


def exact_checkpoints(store, run, *, exclude=()):
    with store.connect() as db:
        return {key: checkpoint_wire_bytes_db(db, run, key)
                for key in store.checkpoint_keys_db(db, run) if key not in exclude}


def events(store, run, kind):
    return [event["data"] for event in store.events(run) if event["kind"] == kind]


def authorize(workflow, run):
    planned = design_rejection.design_reentry_quote(workflow.project, run, "Use the offline design boundary.")
    receipt = design_rejection.design_reentry_quote(workflow.project, run, planned["quote"]["direction"],
                                                     expected=planned["sha256"])
    return design_rejection.CORRECTED + planned["quote"]["rejection"]["parent"], receipt


def authorize_legacy(workflow, run):
    # Serialize the v1 contract while allowing the fixture to use current candidate records.
    with pytest.MonkeyPatch.context() as issuer:
        issuer.setattr(design_rejection, "_quote", partial(design_rejection._quote, version=1))
        return authorize(workflow, run)


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize("version", [1, 2])
async def test_resume_design_after_search_path_change(workflow, monkeypatch, version):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, receipt = (authorize_legacy if version == 1 else authorize)(workflow, run)
    assert receipt["quote"]["version"] == version
    original_path = os.environ["PATH"]
    started = events(store, run, "agent.started")
    monkeypatch.setenv("PATH", str(workflow.project / "unused-bin") + os.pathsep + original_path)
    if version == 1:
        status, output = cli(workflow, run, 0o22)
        assert status == 0 and "当前运行设置与上次获准使用的设置不一致" in "".join(output.split()), output
        assert events(store, run, "design_reentry.blocked")[-1]["code"] == "DESIGN_REENTRY_LEGACY_INVOCATION_CHANGED"
        assert events(store, run, "agent.started") == started
        assert store.get(run, slot + "/reset") is None
        monkeypatch.setenv("PATH", original_path)
    else:
        original_config = workflow.config.path.read_bytes()
        config = json.loads(original_config)
        config["execution"]["infra_retries"] += 1
        workflow.config.path.write_text(json.dumps(config))
        status, output = cli(workflow, run, 0o22)
        assert status == 0 and "架构修订已暂停" in output, output
        assert events(store, run, "design_reentry.blocked")[-1]["code"] == "DESIGN_REENTRY_SELECTION_CHANGED"
        assert events(store, run, "agent.started") == started
        workflow.config.path.write_bytes(original_config)
    status, output = cli(workflow, run, 0o22)
    assert status == 0, output
    attempts = events(store, run, "agent.started")[len(started):]
    assert [row["stage"] for row in attempts] == ["design", "review"]
    assert store.get(run, slot + "/finished")["status"] == "approved"
    assert store.get(run, slot + "/authorized") == receipt


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
def test_design_selection_tracks_the_selected_node(workflow, monkeypatch):
    home = workflow.project.parent / "synthetic-linux-home"
    bindir = home / ".nvm/versions/node/v22-fixture/bin"
    bindir.mkdir(parents=True)
    provider = bindir / "codex"
    provider.write_text("#!/usr/bin/env node\n")
    provider.chmod(0o700)
    node = bindir / "node"
    shutil.copy("/usr/bin/true", node)
    config = json.loads(workflow.config.path.read_bytes())
    config["providers"]["codex"]["binary"] = str(provider)
    workflow.config.path.write_text(json.dumps(config))
    original_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + original_path)
    expected = design_rejection._selection(workflow, 2)
    assert expected["interpreters"]["design"] == expected["interpreters"]["review"]
    assert expected["interpreters"]["design"]
    unused = home / "unused"
    unused.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (unused, bindir, original_path))))
    assert design_rejection._checked_selection(workflow, 2, expected) == expected
    shutil.copy("/usr/bin/false", node)
    with pytest.raises(design_rejection.DesignSelectionChanged):
        design_rejection._checked_selection(workflow, 2, expected)
    shutil.copy(node, unused / "node")
    with pytest.raises(PolicyViolation, match="selected Linux Node version"):
        design_rejection._selection(workflow, 2)
    with pytest.raises(design_rejection.DesignSelectionChanged):
        design_rejection._checked_selection(workflow, 2, expected)


async def initial(workflow, monkeypatch, generations=0):
    launcher = workflow.project.parent / "inert-bwrap"
    script = launcher.read_text()
    point = '    doc.write_text(f"Architecture {number}\\nPreserve the README.")'
    assert script.count(point) == 1
    script = script.replace(point, '''
    if context.get("controller_feedback"):
        import os, stat
        assert not doc.exists()
        mask = next(line.split()[1] for line in pathlib.Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("Umask:"))
        pathlib.Path(__file__).with_name("inert-writer-umask").write_text(mask)
        private = doc.parent / ".fixture-private"
        with os.fdopen(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"):
            assert stat.S_IMODE(private.stat().st_mode) == 0o600
        private.unlink()
''' + point)
    launcher.write_text(script)
    if generations:
        design = workflow._candidate_design
        def advance(run):
            for i in range(generations):
                workflow.store.prepare_replan(run, "design", f"Prior offline reset {i}",
                    owner=lambda _, pending: {**pending, "granted": True})
                workflow.store.complete_replan(run, ["design"], [])
        async def before_first_design(run, *args, **kwargs):
            if workflow.store.run(run)["data"]["replans"] == 0:
                advance(run)
            return await design(run, *args, **kwargs)
        monkeypatch.setattr(workflow, "_candidate_design", before_first_design)
    return await retained_design_defect(workflow, monkeypatch)


def old_stop(workflow, run, slot, source):
    status, output = cli(workflow, run, 0o77, source=source)
    # The old renderer can fail after the stop commits, depending on task ordering.
    assert status == 0 or status == 2 and "Progress display failed" in output, output
    row = workflow.store.run(run)
    assert (row["status"], row["stage"], row["data"]["pause_reason"]) == (
        "PAUSED", "design", "corrected_design_reentry_blocked")
    stop = workflow.store.get(run, slot + "/finished")
    assert stop == {"status": "blocked", "code": "RECOVERY_PREREQUISITE",
                    "authorization": {"receipt": slot + "/authorized", "sha256":
                                      workflow.store.get(run, slot + "/authorized")["sha256"]},
                    "generation": row["data"]["replans"]}
    assert set(workflow.store.get(run, "candidate/design")) == {
        "output_protocol", "spec", "base", "request", "authority_sources", "upstream_sources"}
    return row["data"]["replans"]


def check_success(workflow, run, slot, receipt, generation, started, spawned, *, legacy=False, mask=0o77):
    store = workflow.store
    result = store.run(run)
    assert (result["status"], result["stage"], result["data"]["pause_reason"], result["data"]["replans"]) == (
        "PAUSED", "review", "corrected_design_reentry_approved", generation - 1)
    phase = store.get(run, "candidate/design")
    ref = phase["candidate"]
    source = Path(ref["source"])
    assert phase["spec"]["generation"] == generation
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o755 for path in (
        source, source / ".agents/skills", source / "docs", source / "docs/aa2"))
    assert stat.S_IMODE(source.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((source / "docs/aa2/design.md").stat().st_mode) == 0o644
    mask_record = workflow.project.parent / "inert-writer-umask"
    if mask_record.exists():
        assert mask_record.read_text() == f"{mask:04o}"
    assert design_review_attempts(workflow)[-1] == ["successor", str(source), ref["seal"]["hash"]]
    successor = f"design/workspace/{generation}"
    review = "design/review/" + ref["seal"]["hash"]
    assert [event["operation"] for event in events(store, run, "agent.started")[started:]] == [successor, review]
    assert len(events(store, run, "agent.spawned")) == spawned + 2
    assert store.get(run, f"infra/{successor}/codex")["role"] == "author"
    assert store.get(run, f"infra/{review}/codex")["role"] == "read_only"
    assert store.get(run, slot + "/review")["seal"] == ref["seal"]
    assert len(events(store, run, "design_reentry.authorized")) == 1
    assert store.get(run, "design") is None and store.get(run, "authority/accepted/design") is None
    assert store.get(run, "replanning/pending") is None and store.get(run, "plan") is None
    readback = design_rejection.design_reentry_quote(workflow.project, run, receipt["quote"]["direction"],
                                                     expected=receipt["sha256"])
    stop_key = "preparation_resume_stop" if legacy else "stop"
    assert readback[stop_key]["artifact"] == phase["review_artifact"]
    assert readback[stop_key]["version"] == 1
    if legacy:
        admission = store.get(run, slot + "/preparation-resume")
        assert admission["candidate"] == ref["id"]
        assert admission["generation"] == generation
        assert readback[stop_key]["preparation_resume"] == digest(admission)
        assert readback["stop"]["status"] == "blocked"
    before = exact_checkpoints(store, run), store.run(run), store.events(run)
    status, output = cli(workflow, run, mask)
    assert status == 0, output
    assert (exact_checkpoints(store, run), store.run(run), store.events(run)) == before


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize("mask", [0o22, 0o77], ids=["0022-control", "0077"])
async def test_prevention_real_cli(workflow, monkeypatch, mask):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, receipt = authorize(workflow, run)
    started, spawned = (len(events(store, run, "agent." + kind)) for kind in ("started", "spawned"))
    before = exact_checkpoints(store, run), store.run(run)
    resets = len(events(store, run, "replan.completed"))
    root = store.root / "candidates" / run
    dirs = sorted(root.iterdir())
    for wrong_mask, fault in [(0o27, ""), (0o77, "unsupported"), (0o77, "readback")]:
        status, output = cli(workflow, run, wrong_mask, fault=fault)
        assert status == 0 and "CANDIDATE_WORKSPACE_PREPARATION" == events(store, run, "design_reentry.blocked")[-1]["code"], output
        assert "修订所需的文件没有准备好" in "".join(output.split())
        assert (exact_checkpoints(store, run), store.run(run)) == before
        assert sorted(root.iterdir()) == dirs
        assert len(events(store, run, "agent.started")) == started
        assert len(events(store, run, "agent.spawned")) == spawned
    status, output = cli(workflow, run, mask)
    assert status == 0, output
    assert len(events(store, run, "replan.completed")) == resets + 1
    check_success(workflow, run, slot, receipt, 2, started, spawned, mask=mask)


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
async def test_failed_workspace_probe_after_reset_cut(workflow, monkeypatch):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, receipt = authorize(workflow, run)
    terminal = exact_checkpoints(store, run)
    started, spawned = (events(store, run, "agent." + kind) for kind in ("started", "spawned"))
    status, output = cli(workflow, run, 0o77, fault="after-reset")
    assert status == CUT, output
    before = store.run(run)
    assert (before["status"], before["stage"], before["data"]["replans"]) == ("RUNNING", "design", 1)
    assert store.get(run, "candidate/design") is None
    assert store.get(run, "replanning/pending") is None
    checkpoints = exact_checkpoints(store, run)
    resets = events(store, run, "replan.completed")
    archive = store.get(run, "recovery/gate-history/0")["checkpoints"]
    for key in (*receipt["quote"]["rejection"]["rows"], "recovery/path-exhausted", "candidate/design"):
        if key in archive:
            assert archive[key] == json.loads(terminal[key])
        else:
            assert checkpoints.get(key) == terminal.get(key)

    status, output = cli(workflow, run, 0o77, fault="unsupported")
    assert status == 0 and "修订所需的文件没有准备好" in "".join(output.split()), output
    assert events(store, run, "design_reentry.blocked")[-1]["code"] == "CANDIDATE_WORKSPACE_PREPARATION"
    paused = store.run(run)
    assert (paused["status"], paused["stage"]) == ("PAUSED", "design")
    assert paused["data"] == {**before["data"], "pause_reason": "corrected_design_reentry_preparation_blocked"}
    assert exact_checkpoints(store, run) == checkpoints
    assert events(store, run, "replan.completed") == resets
    assert events(store, run, "agent.started") == started
    assert events(store, run, "agent.spawned") == spawned

    status, output = cli(workflow, run, 0o77)
    assert status == 0, output
    assert events(store, run, "replan.completed") == resets
    check_success(workflow, run, slot, receipt, 2, len(started), len(spawned))


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
async def test_legacy_generation_10_and_racing_resumes(workflow, monkeypatch, legacy_source):
    run = await initial(workflow, monkeypatch, generations=8)
    await resume_legacy(workflow, run, legacy_source, generation=10, race=True)


@pytest.mark.parametrize("workflow", ["design-format-reentry-coverage-approved"], indirect=True)
async def test_legacy_with_retired_coverage(workflow, corrected_coverage_history, legacy_source):
    await resume_legacy(workflow, corrected_coverage_history, legacy_source, generation=2)


async def resume_legacy(workflow, run, legacy_source, *, generation, race=False):
    store = workflow.store
    private_log = workflow.artifacts.put("Offline private diagnostic fixture.\n", "check_log")
    store.checkpoint(run, "fixture/private-log", private_log)
    private_path = workflow.artifacts.root / private_log["hash"][:2] / private_log["hash"]
    private_before = private_path.read_bytes(), private_path.stat()
    executables = [Path(workflow.sandbox.binary), Path(workflow.config.resolve_ordinary("design")["binary"]).resolve()]
    identities = [(path.stat().st_dev, path.stat().st_ino) for path in executables]
    slot, receipt = authorize_legacy(workflow, run)
    started, spawned = (len(events(store, run, "agent." + kind)) for kind in ("started", "spawned"))
    assert old_stop(workflow, run, slot, legacy_source) == generation - 1
    assert len(events(store, run, "agent.started")) == started
    assert len(events(store, run, "agent.spawned")) == spawned
    before = exact_checkpoints(store, run, exclude=("candidate/design",))
    resets = events(store, run, "replan.completed")
    processes = [cli(workflow, run, 0o77, spawn=True) for _ in range(2 if race else 1)]
    for process in processes:
        status, output = launched(workflow, run, 0o77, process)
        assert status == 0, output
    assert events(store, run, "replan.completed") == resets
    assert [(path.stat().st_dev, path.stat().st_ino) for path in executables] == identities
    after = exact_checkpoints(store, run)
    assert {key: after[key] for key in before} == before
    assert private_path.read_bytes() == private_before[0]
    assert (private_path.stat().st_ino, stat.S_IMODE(private_path.stat().st_mode)) == (private_before[1].st_ino, 0o600)
    admission = store.get(run, slot + "/preparation-resume")
    assert admission["finished_sha256"] == digest(before[slot + "/finished"])
    check_success(workflow, run, slot, receipt, generation, started, spawned, legacy=True)


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
async def test_legacy_requires_exact_unused_evidence(workflow, monkeypatch, legacy_source):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, receipt = authorize_legacy(workflow, run)
    old_stop(workflow, run, slot, legacy_source)
    starts = events(store, run, "agent.started")
    spawns = events(store, run, "agent.spawned")
    before = exact_checkpoints(store, run), store.run(run)
    for fault in ("binding", "reset", "cleanup", "extra-marker", "completed", "malformed", "versioned",
                  "slot", "legacy-slot", "guard", "lease", "dispatch", "claim", "result", "invocation",
                  "review-slot", "pending"):
        status, output = cli(workflow, run, 0o77, fault=fault)
        assert status == 0, (fault, output)
        assert (exact_checkpoints(store, run), store.run(run)) == before, (fault, output)
        assert events(store, run, "agent.started") == starts
        assert events(store, run, "agent.spawned") == spawns
    orphan = store.root / "candidates" / run / "orphan"
    orphan.mkdir()
    status, output = cli(workflow, run, 0o77)
    assert status == 0 and orphan.is_dir(), output
    assert (exact_checkpoints(store, run), store.run(run)) == before
    orphan.rmdir()

    # The call event alone is a durable veto even without any corresponding claim.
    store.event(run, "agent.started", {"attempt": "offline_orphan", "operation": "design/workspace/2"})
    status, output = cli(workflow, run, 0o77)
    assert status == 0, output
    assert (exact_checkpoints(store, run), store.run(run)) == before
    assert events(store, run, "agent.started")[:-1] == starts and events(store, run, "agent.spawned") == spawns
    assert design_rejection.design_reentry_quote(workflow.project, run, receipt["quote"]["direction"],
           expected=receipt["sha256"])["stop"] == store.get(run, slot + "/finished")


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize(("fault", "before", "after", "outcome"), [
    ("before-admission", 0, 2, "approved"), ("during-admission", 0, 2, "approved"),
    ("after-admission", 0, 0, "blocked"),
    ("before-claim", 0, 0, "blocked"), ("after-claim", 0, 0, "blocked"),
    ("before-review-slot", 1, 2, "approved"), ("after-review-slot", 1, 1, "blocked"),
    ("before-review-result", 2, 2, "blocked"), ("after-review-result", 2, 2, "approved"),
    ("before-stop", 2, 2, "approved"), ("after-stop", 2, 2, "approved"),
])
async def test_legacy_process_cut(workflow, monkeypatch, legacy_source, fault, before, after, outcome):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, receipt = authorize_legacy(workflow, run)
    spawn_count = len(events(store, run, "agent.spawned"))
    start_count = len(events(store, run, "agent.started"))
    old_stop(workflow, run, slot, legacy_source)
    wire = exact_checkpoints(store, run)[slot + "/finished"]
    resets = events(store, run, "replan.completed")

    status, output = cli(workflow, run, 0o77, fault=fault)
    assert status == CUT, output
    assert len(events(store, run, "agent.spawned")) == spawn_count + before
    assert store.run(run)["data"]["replans"] == 1
    admitted = store.get(run, slot + "/preparation-resume")
    if fault in {"before-admission", "during-admission"}:
        assert admitted is None
        assert store.run(run)["data"]["pause_reason"] == "corrected_design_reentry_blocked"
    else:
        assert admitted and admitted["finished_sha256"] == digest(wire)
    status, output = cli(workflow, run, 0o77)
    assert status == 0, output
    assert len(events(store, run, "agent.spawned")) == spawn_count + after
    assert events(store, run, "replan.completed") == resets
    assert exact_checkpoints(store, run)[slot + "/finished"] == wire
    assert store.run(run)["data"]["replans"] == 1
    assert store.run(run)["data"]["pause_reason"] == "corrected_design_reentry_" + outcome
    assert store.get(run, slot + "/preparation-resume/finished")["status"] == outcome
    if outcome == "approved":
        check_success(workflow, run, slot, receipt, 2, start_count, spawn_count, legacy=True)
    else:
        state = exact_checkpoints(store, run), store.run(run), store.events(run)
        status, output = cli(workflow, run, 0o77)
        assert status == 0, output
        assert (exact_checkpoints(store, run), store.run(run), store.events(run)) == state
        assert store.get(run, "design") is None and store.get(run, "authority/accepted/design") is None


@pytest.mark.parametrize("workflow", ["design-format-reentry-approved"], indirect=True)
@pytest.mark.parametrize("evidence", ["review-start", "unbound-spawn", "repeated-writer"])
async def test_legacy_refuses_new_launch_evidence_after_admission(workflow, monkeypatch, legacy_source, evidence):
    run = await initial(workflow, monkeypatch)
    store = workflow.store
    slot, _ = authorize_legacy(workflow, run)
    old_stop(workflow, run, slot, legacy_source)
    status, output = cli(workflow, run, 0o77, fault="before-review-slot")
    assert status == CUT, output
    phase = store.get(run, "candidate/design")
    review = "design/review/" + phase["candidate"]["seal"]["hash"]
    before = exact_checkpoints(store, run)
    assert before[slot + "/preparation-resume"]
    assert slot + "/review" not in before
    assert not any(key.startswith(prefix + review) for key in before
                   for prefix in ("infra/", "invocation/", "provider-result/"))
    writer = events(store, run, "agent.started")[-1]
    assert writer["operation"] == "design/workspace/2"
    if evidence == "review-start":
        store.event(run, "agent.started", {**writer, "attempt": "fixture_review", "operation": review, "stage": "review"})
    elif evidence == "unbound-spawn":
        store.event(run, "agent.spawned", {"attempt": "fixture_review", "pid": 1})
    else:
        store.event(run, "agent.started", writer)
    launch_events = [event for event in store.events(run) if event["kind"] in {"agent.started", "agent.spawned"}]
    resets = events(store, run, "replan.completed")

    status, output = cli(workflow, run, 0o77)
    assert status == 0, output
    assert [event for event in store.events(run)
            if event["kind"] in {"agent.started", "agent.spawned"}] == launch_events
    assert events(store, run, "replan.completed") == resets
    after = exact_checkpoints(store, run)
    assert after.keys() - before.keys() == {slot + "/preparation-resume/finished"}
    assert {key: after[key] for key in before} == before
    assert store.get(run, slot + "/preparation-resume/finished")["status"] == "blocked"
    row = store.run(run)
    assert (row["status"], row["data"]["pause_reason"], row["data"]["replans"]) == (
        "PAUSED", "corrected_design_reentry_blocked", 1)
