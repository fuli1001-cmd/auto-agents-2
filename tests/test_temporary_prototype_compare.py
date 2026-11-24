"""Synthetic comparison only: no native profiles, credentials, network or real models."""
import asyncio
import copy
import sys

import pytest
from authority_review_fixtures import authority_review
from browser_fixtures import prototype_rows
from prototype_review_fixtures import prototype_verdict
from test_decisions import ApprovingAgent
from test_prototype_recovery import prototype_fixture
from test_workflow import engine, fixture_host_volume
from visual_design_fixtures import visual_brief

from auto_agents_2 import skill_startup
from auto_agents_2.config import ConfigStore
from auto_agents_2.engine import Replan
from auto_agents_2.faults import StateConflict
from auto_agents_2.models import (
    BrowserAction,
    Change,
    Coverage,
    DocumentResult,
    IntakeResult,
    Requirement,
    SourceEvidence,
)
from auto_agents_2.providers import ProviderRouter
from auto_agents_2.research import ResearchService
from auto_agents_2.sandbox import SandboxRunner
from auto_agents_2.skill_origin import ref_oid
from auto_agents_2.skill_policy import SkillPolicyService
from auto_agents_2.storage_space import StorageMonitor
from auto_agents_2.temporary_prototype_compare import (
    ComparisonEngine,
    StageConfig,
    frozen_input,
    initialize_arm,
    validate_frozen,
)
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import git


def provider_configs(project):
    config = ConfigStore(project)
    body = config.load().model_dump(mode="json")
    body["providers"] = {"codex": body["providers"]["codex"]}
    body["active_provider"] = "codex"
    body["providers"]["codex"]["binary"] = sys.executable
    body["providers"]["codex"]["profile_map"]["max"] = {"model": "unchanged-fixture-codex", "effort": "high"}
    body["providers"]["codex"]["profile_map"]["balanced"] = {"model": "unchanged-fixture-review", "effort": "medium"}
    body["cleanup"]["min_free_bytes"] = 0
    write_json(config.path, body)
    agy = copy.deepcopy(body["providers"]["codex"])
    agy.update(kind="antigravity", binary=sys.executable, extra_args=["--settings", '{"useG1Credits":false}'], environment={},
        profile_map={level: {"model": "gemini-3.8-flash-high", "effort": "high"}
                     for level in ("balanced", "deep", "max")})
    return config.load(), agy


async def test_stage_selection_is_concurrent_local_and_restored(tmp_path):
    ConfigStore(tmp_path).initialize()
    base, agy = provider_configs(tmp_path)
    configs = [StageConfig(tmp_path, arm, agy, digest(base.model_dump(mode="json"))) for arm in ("codex", "agy")]
    original = ConfigStore(tmp_path).path.read_bytes()
    async def inspect(config, arm):
        assert config.load() == base
        with config.at("prototype"):
            await asyncio.sleep(0)
            assert config.load().active_provider == arm
            assert set(config.load().providers) == {arm}
            with config.at("review"):
                assert config.load() == base
            assert config.load().active_provider == arm
        assert config.load() == base
    await asyncio.gather(*(inspect(cfg, arm) for cfg, arm in zip(configs, ("codex", "agy"))))
    assert ConfigStore(tmp_path).path.read_bytes() == original


@pytest.mark.parametrize("arm,donor_model,model,effort", [
    ("codex", "gemini-3.8-flash-high", "gpt-6.1-sol", "max"),
    ("agy", "gemini-3.8-flash-high", "gemini-3.8-flash", "high"),
    ("agy", "gemini-3.8-flash", "gemini-3.8-flash", "high"),
])
def test_ordinary_selector_keeps_native_inputs_unread_by_aa2(tmp_path, monkeypatch, arm, donor_model, model, effort):
    ConfigStore(tmp_path).initialize()
    _, agy = provider_configs(tmp_path)
    agy["profile_map"]["max"]["model"] = donor_model
    donor_hash = digest(agy)
    body = ConfigStore(tmp_path).load().model_dump(mode="json")
    body["providers"]["codex"]["profile_map"]["max"] = "max"
    body["providers"]["codex"]["extra_args"] = ["-c", "service_tier=flex"]
    write_json(ConfigStore(tmp_path).path, body)
    base = ConfigStore(tmp_path).load()
    cfg = StageConfig(tmp_path, arm, agy, digest(base.model_dump(mode="json")))
    workflow = engine(tmp_path, ApprovingAgent())
    router = ProviderRouter(cfg, workflow.store, workflow.sandbox)

    def forbidden(*args, **kwargs):
        pytest.fail("Ordinary comparison selection must not enter legacy native account reads")

    monkeypatch.setattr(ConfigStore, "resolve", forbidden)
    monkeypatch.setattr("auto_agents_2.transports.native_input_bytes", forbidden)
    with cfg.at("prototype"):
        selected = cfg.load()
        effective = router.effective("prototype", arm)
        assert effective == cfg.resolve_ordinary("prototype", config=selected)
        assert (effective["provider"], effective["model"], effective["effort"]) == (arm, model, effort)
        transport = router.transports[effective["kind"]]
        schema = tmp_path / "schema.json"
        if arm == "codex":
            assert effective["native_profile"] == "max"
            argv = transport.ordinary_argv(effective, tmp_path, schema, tmp_path / "result.json", [])
            assert argv[1:6] == ["exec", "-p", "max", "-C", str(tmp_path)]
            assert argv[6:12] == ["-c", "service_tier=flex", "-m", model, "-c", "model_reasoning_effort=max"]
        else:
            assert effective["native_profile"] == ""
            argv = transport.ordinary_argv(effective, tmp_path, schema, "synthetic", [], [])
            assert argv.count("--model") == argv.count("--effort") == argv.count("--settings") == 1
            assert argv[-7:] == ["--model", model, "--effort", effort, "--settings", '{"useG1Credits":false}', "--sandbox"]
        with pytest.raises(StateConflict, match="no longer matches"):
            cfg.resolve_ordinary("prototype", config=base)
    assert cfg.load() == base and digest(agy) == donor_hash
    for stage in ("review", "provider_research", "decision"):
        with cfg.at(stage):
            assert cfg.resolve_ordinary(stage, config=base) == ConfigStore(tmp_path).resolve_ordinary(stage)


@pytest.mark.parametrize("conflict", [["--model=other"], ["--effort", "low"]])
def test_comparison_rejects_agy_configuration_overriding_the_exact_tuple(tmp_path, conflict):
    ConfigStore(tmp_path).initialize()
    base, agy = provider_configs(tmp_path)
    agy["extra_args"] += conflict
    cfg = StageConfig(tmp_path, "agy", agy, digest(base.model_dump(mode="json")))
    with cfg.at("prototype"), pytest.raises(StateConflict, match="different model or effort"):
        cfg.resolve_ordinary("prototype")


@pytest.mark.parametrize("damage", [None, "review", "image", "actions"])
async def test_deferred_human_gate_retains_full_automation_check(tmp_path, monkeypatch, damage):
    workflow, rid, _, _, calls = prototype_fixture(tmp_path, monkeypatch)
    async def no_question(*args):
        pytest.fail("Comparison must not ask for or publish human approval")
    workflow.question_handler = no_question
    async def forbidden_catalog(*args):
        pytest.fail("Both arms must use the frozen catalog rather than a fresh query")
    monkeypatch.setattr("auto_agents_2.engine.DesignCatalog.candidates", forbidden_catalog)
    from visual_design_fixtures import URL
    spec = IntakeResult(summary="UI", document="UI", frontend=True)
    document, _ = await workflow._prepare_prototype(rid, tmp_path, spec, spec.model_dump(), {}, "UI",
                                                   defer_human=True, frozen_design_candidates=[{"url": URL}])
    assert calls[-2:] == ["browser", "review"]
    assert workflow.store.get(rid, "prototype_approval") is None
    assert not any(q["key"] == "prototype-approval" for q in workflow.store.pending(rid))
    pending = workflow.store.get(rid, "prototype/pending")
    review, visuals = copy.deepcopy(pending["review"]), copy.deepcopy(pending["visuals"])
    if damage == "review":
        review["approved"] = False
    elif damage == "image":
        visuals[0]["image_artifact"]["hash"] = "0" * 64
    elif damage == "actions":
        document.browser_actions = [BrowserAction(route="/different.html", action="expect_text", selector="h1", value="Changed")]
    if damage:
        with pytest.raises((Replan, ValueError)):
            await workflow._record_prototype_approval(rid, tmp_path, document, review, visuals, defer_human=True)
    else:
        assert await workflow._record_prototype_approval(rid, tmp_path, document, review, visuals, defer_human=True) is None
    assert workflow.store.get(rid, "prototype_approval") is None


async def test_persisted_legacy_comparison_keeps_workspace_receipt_and_no_approval(tmp_path, monkeypatch):
    from auto_agents_2.design import PROTOTYPE_BROWSER_VERSION
    workflow, rid, document, _, calls = prototype_fixture(tmp_path, monkeypatch)
    cfg, agy = provider_configs(tmp_path)
    spec = IntakeResult(summary="Historical UI", document="Retained requirements", frontend=True)
    captured = {"artifact": workflow.artifacts.put("Retained requirements", "requirements")}
    inputs = {"capture": captured, "clarify": spec.model_dump(),
              "provider_research": DocumentResult(summary="Historical research", document="Retained report").model_dump()}
    source = {"version": 1, "checkpoints": inputs, "design_candidates": [],
              "configuration_hash": digest(cfg.model_dump(mode="json")), "agy_configuration_hash": digest(agy)}
    source["input_hash"] = digest(source)
    invocation = {"identity": "EXAMPLE_HISTORICAL_INVOCATION", "result": document.model_dump(),
                  "artifact": workflow.artifacts.put(document.model_dump(), "prototype")}
    pending = {"identity": digest([spec.model_dump(), workflow.store.get(rid, "baseline"), None]),
               "document": document.model_dump(), "design_candidates": [],
               "question_refresh_version": PROTOTYPE_BROWSER_VERSION, "ui_design_version": 0}
    workflow.store.checkpoints(rid, {**inputs, "comparison/input": source,
        "prototype/pending": pending, "invocation/prototype": invocation})
    current = ComparisonEngine(tmp_path, "codex", agy, agent=workflow.agent, sandbox=workflow.sandbox)
    current.storage = workflow.storage
    current._ensure_browser = workflow._ensure_browser
    async def forbidden(*args, **kwargs):
        raise AssertionError("Historical comparison cannot ask for consent or enter delivery")
    current.question_handler = forbidden
    monkeypatch.setattr(current.delivery, "finish", forbidden)
    monkeypatch.setattr(current, "_candidate_design", forbidden)
    monkeypatch.setattr(current, "_candidate_plan", forbidden)
    async def no_new_author(*args, **kwargs):
        raise AssertionError("Exact historical comparison must not invoke a new author")
    monkeypatch.setattr(current.authoring, "generate", no_new_author)
    before = copy.deepcopy(invocation)
    result = await current._execute(rid)
    ready = current.store.get(rid, "comparison/result")
    work = current.store.root / "worktrees" / rid / "integration"
    assert result["status"] == "PAUSED" and result["stage"] == "prototype"
    assert ready["workspace"] == str(work) and ready["generation_receipt"] == before
    assert current.store.get(rid, "invocation/prototype") == before
    assert calls == ["browser", "review"]
    assert (work / "design/prototypes/task/index.html").is_file()
    assert all(current.store.get(rid, key) is None for key in ("prototype", "prototype_approval", "design", "plan", "delivery/journal"))
    assert not any(q["key"] == "prototype-approval" for q in current.store.pending(rid))


class ComparisonAgent(ApprovingAgent):
    def __init__(self, label="source"):
        super().__init__()
        self.label, self.observed, self.settings = label, [], []

    async def _respond(self, stage, context, schema, workspace, run_id, operation, fresh=False):
        self.observed.append((stage, context))
        if self.label in {"codex", "agy"} and stage in {"prototype", "review"}:
            config = self.direct_engine.config
            effective = config.resolve_ordinary(stage, config=config.load())
            self.settings.append((stage, effective["provider"], effective["model"], effective["effort"]))
        if stage == "clarify":
            return IntakeResult(summary="Task UI", document="Create a simple task interface.", frontend=True,
                ui_changes=True, prototype_paths=["design/prototypes/**", "DESIGN.md"], visual_brief=visual_brief(update="required"),
                requirements=[Requirement(id="R1", description="Task UI", acceptance=["Show the task"])],
                coverage=[Coverage(requirement_id="R1", status="changed", rationale="New blank project")])
        if stage == "provider_research":
            return DocumentResult(summary="research", document="Retained fixture fact",
                sources=[SourceEvidence(url="https://fixture.invalid/reference", claim="Retained fixture fact")])
        if stage == "prototype":
            assert not (workspace / "DESIGN.md").exists()
            assert not (workspace / "design/prototypes").exists()
            return DocumentResult(summary="Fresh task UI", document="New isolated design", files=[
                Change(path="DESIGN.md", content="Fresh task design. Awaiting user comparison; not approved."),
                Change(path="design/prototypes/index.html", content="<h1>" + self.label + " task</h1>")],
                browser_actions=[BrowserAction(route="/index.html", action="expect_text", selector="h1", value=self.label + " task")])
        if context.get("review_kind") == "prototype":
            return prototype_verdict(context)
        if context.get("review_kind") == "research":
            return authority_review(context)
        return await super()._respond(stage, context, schema, workspace, run_id, operation, fresh=fresh)


async def shared_source(tmp_path, monkeypatch):
    from test_research_document_ledger import capture

    from auto_agents_2.models import ReviewResult
    from auto_agents_2.prototype_contract import prototype_context
    from auto_agents_2.research_acquisition import ResearchAcquisitionRecovery
    from auto_agents_2.review_authority import VERSION as authority_version
    from auto_agents_2.util import file_lock
    from auto_agents_2.visual_design import UIDesign
    project = tmp_path / "shared"
    project.mkdir()
    workflow = engine(project, ComparisonAgent())
    cfg, agy = provider_configs(project)
    body = cfg.model_dump(mode="json")
    body["providers"]["retained-research-alias"] = copy.deepcopy(agy)
    write_json(ConfigStore(project).path, body)
    cfg = ConfigStore(project).load()
    (project / "requirements.md").write_text("Create a simple task-focused Chinese interface.\n")
    git(project, "add", "requirements.md")
    git(project, "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "requirements")
    # This temporary importer is for already persisted historical contracts.
    # Seed genuine old JSON and owned evidence, not metadata with its marker removed.
    rid = workflow.store.admit(str(project / "requirements.md"), cfg.model_dump(mode="json"))["id"]
    raw = workflow.artifacts.put((project / "requirements.md").read_text(), "original-input")
    spec = IntakeResult(summary="Task UI", document="Create a simple task interface.", frontend=True,
        prototype_paths=["design/prototypes/**", "DESIGN.md"], visual_brief=visual_brief(update="required"),
        requirements=[Requirement(id="R1", description="Task UI", acceptance=["Show the task"])],
        coverage=[Coverage(requirement_id="R1", status="changed", rationale="New blank project")])
    document = DocumentResult(summary="research", document="Retained fixture fact",
        sources=[SourceEvidence(url="https://fixture.invalid/reference", claim="Retained fixture fact")])
    ref = workflow.artifacts.put(document.model_dump(), "provider_research")
    workflow.store.checkpoints(rid, {"capture": {"artifact": raw, "hash": raw["hash"]},
        "clarify": spec.model_dump(), "baseline": git(project, "rev-parse", "HEAD"), "authority/protocol": authority_version,
        "candidate/provider_research": {"document": document.model_dump()},
        "invocation/provider_research": {"identity": digest(document.model_dump()), "result": document.model_dump(), "artifact": ref}})
    workflow.store.checkpoints(rid, UIDesign(workflow.store, workflow.artifacts).brief_updates(
        rid, spec.model_dump(), prototype_context(workflow, rid)["prototype_requirement_source"]))
    async def retrieve(service, url):
        return capture(service.artifacts, url, "Retained fixture fact")
    monkeypatch.setattr(ResearchService, "capture", retrieve)
    acquisition = ResearchAcquisitionRecovery(workflow)
    service = workflow._research_service(rid)
    service.ledger = acquisition.begin(rid, document, acquisition.dispatch_binding(rid, document))
    retrieved = await service.verify(document.sources)
    review = await workflow._invoke("review", {"review_kind": "research", "research": document.model_dump(),
        "retrieved_sources": retrieved}, ReviewResult, project, rid, "historical-research-review", fresh=True)
    stage = {**document.model_dump(), "verified_sources": [{k: v for k, v in row.items() if k != "excerpt"} for row in retrieved]}
    workflow.store.checkpoints(rid, {"provider_research": stage,
        **workflow.authority.acceptance(rid, "provider_research", stage, review),
        **acquisition.acceptance(rid, document.model_dump(), review, retrieved)})
    with file_lock(workflow.store.root / "controller.lock", blocking=False):
        workflow.store.update(rid, status="PAUSED", stage="provider_research")
    source = frozen_input(project, rid)
    source.update(design_candidates=[], configuration_hash=digest(cfg.model_dump(mode="json")), agy_configuration_hash=digest(agy))
    source["input_hash"] = digest(source)
    return workflow, rid, source, cfg, agy


async def test_both_arms_import_one_input_run_normally_and_never_approve(tmp_path, monkeypatch):
    parent, original_rid, source, cfg, agy = await shared_source(tmp_path, monkeypatch)
    from auto_agents_2.output_limit_runtime import controller_identity

    original_events = parent.store.events()
    original_configs = {parent.project: ConfigStore(parent.project).path.read_bytes()}
    engines, runs, bootstrapped = {}, {}, []
    initialize = skill_startup.initialize

    def observe_startup(current, rid, target):
        controller_identity(current.store.root)  # Must own the actual ordinary controller flock.
        assert current.store.get(rid, "baseline") is None and target == "main"
        assert current.config.load().active_provider == cfg.active_provider
        bootstrapped.append((current.config.arm, rid))
        return initialize(current, rid, target)

    monkeypatch.setattr(skill_startup, "initialize", observe_startup)
    for arm in ("codex", "agy"):
        project = tmp_path / arm
        rid = initialize_arm(project, arm, source, cfg)
        agent = ComparisonAgent(arm)
        current = ComparisonEngine(project, arm, agy, agent=agent,
            sandbox=SandboxRunner(project / ".aa2", _test_unconfined=True))
        agent.direct_engine = current
        original_configs[project] = ConfigStore(project).path.read_bytes()
        assert current.store.get(rid, "baseline") is None
        assert ref_oid(project, f"refs/aa2/{rid}/baseline") is None
        assert current.store.get(rid, skill_startup.KEY) is None
        assert current.store.get(rid, skill_startup.PROJECT)["project"] == str(project)
        copied = current.store.get(rid, "comparison/import")["artifacts"]
        assert source["checkpoints"]["capture"]["artifact"]["hash"] in copied
        with current.store.connect() as db:
            owned = {h for (h,) in db.execute("SELECT hash FROM artifact_owners WHERE run_id=?", (rid,))}
        assert set(copied) == owned

        def allocate(*args, current=current, original=current.workspaces.allocate, **kwargs):
            assert current.store.get(args[0], skill_startup.KEY)["phase"] == "completed"
            return original(*args, **kwargs)

        monkeypatch.setattr(current.workspaces, "allocate", allocate)
        current.storage = StorageMonitor(current.store.root, backing_volume_reader=fixture_host_volume)
        async def preflight():
            return {"ok": True, "fixture": True}
        async def installed(*args):
            pass
        current.toolchain.check = preflight
        current._ensure_browser = installed
        engines[arm], runs[arm] = current, rid
    async def browser(work, *args):
        selected = next(value for value in engines.values() if work.is_relative_to(value.project))
        return prototype_rows(work, args[1] if len(args) > 1 else [], selected.artifacts)
    monkeypatch.setattr("auto_agents_2.engine.inspect_prototype", browser)
    # Production launches separate OS processes. Run these in-memory engine fixtures
    # sequentially because the unchanged browser runtime has process-global state.
    from auto_agents_2.design import browser_environment
    results = []
    for arm in engines:
        browser_environment(engines[arm].store.root / "cache/browsers")
        results.append(await engines[arm].start(run_id=runs[arm]))
    assert all(row["status"] == "PAUSED" and row["stage"] == "prototype" for row in results)
    for arm, current in engines.items():
        rid = runs[arm]
        ready = current.store.get(rid, "comparison/result")
        assert ready, current.store.get(rid, "comparison/blocked")
        assert ready["status"] == "ready_for_user_comparison" and ready["input_hash"] == source["input_hash"]
        assert current.store.get(rid, "prototype") is None and current.store.get(rid, "prototype_approval") is None
        assert all(current.store.get(rid, key) is None for key in ("design", "plan", "delivery/journal"))
        assert all(current.store.get(rid, key) == value for key, value in source["checkpoints"].items())
        assert current.authority.accepted(rid, "provider_research", current.store.get(rid, "provider_research"))
        policy = SkillPolicyService(current.store).require_policy(rid, current.store.get(rid, "skills/policy"))
        assert policy.baseline == ref_oid(current.project, f"refs/aa2/{rid}/baseline")
        assert not policy.packages and set(current.workspaces.entries(policy.baseline)) == {"requirements.md"}
        assert {name: row["kind"] for name, row in policy.provider_bindings.items()} == {
            "codex": "codex", "retained-research-alias": "antigravity", "agy": "antigravity"}
        expected = ("gpt-6.1-sol", "max") if arm == "codex" else ("gemini-3.8-flash", "high")
        assert current.agent.settings == [("prototype", arm, *expected),
                                          ("review", "codex", "unchanged-fixture-review", "medium")]
        assert not any(q["key"] == "prototype-approval" for q in current.store.pending(rid))
        assert not any(stage in {"clarify", "provider_research", "design", "plan", "implement"} for stage, _ in current.agent.observed)
        before = len(current.agent.observed)
        assert initialize_arm(current.project, arm, source, cfg) == rid
        browser_environment(current.store.root / "cache/browsers")
        await current.start(run_id=rid)
        assert len(current.agent.observed) == before
    assert bootstrapped == list(runs.items())
    assert runs["codex"] != runs["agy"]
    assert all(ConfigStore(project).path.read_bytes() == raw for project, raw in original_configs.items())
    assert parent.store.run(original_rid)["stage"] == "provider_research"
    assert parent.store.events() == original_events


@pytest.mark.parametrize("damage", ["bare_baseline", "started_prototype", "missing_binding", "wrong_arm"])
async def test_incompatible_imported_arm_keeps_its_exact_retained_state(tmp_path, monkeypatch, damage):
    _, _, source, cfg, agy = await shared_source(tmp_path, monkeypatch)
    project = tmp_path / "arm"
    rid = initialize_arm(project, "codex", source, cfg)
    current = ComparisonEngine(project, "agy" if damage == "wrong_arm" else "codex", agy, agent=ComparisonAgent())
    if damage == "bare_baseline":
        current.store.checkpoint(rid, "baseline", git(project, "rev-parse", "HEAD"))
    elif damage == "started_prototype":
        current.store.checkpoint(rid, "prototype/pending", {"identity": "retained-fixture"})
    elif damage == "missing_binding":
        current.store.invalidate(rid, [skill_startup.PROJECT])
    before = current.store.events()
    run = current.store.run(rid)
    with pytest.raises(StateConflict, match="preserve it"):
        initialize_arm(project, current.config.arm, source, cfg)
    with pytest.raises(StateConflict, match="preserve it"):
        await current.start(run_id=rid)
    assert current.store.run(rid) == run and current.store.events() == before
    assert ref_oid(project, f"refs/aa2/{rid}/baseline") is None


@pytest.mark.parametrize("change", ["clean_branch_switch", "clean_head_change"])
async def test_unstarted_arm_rejects_changed_import_branch(tmp_path, monkeypatch, change):
    from auto_agents_2.ordinary_managed_launch import controller_lock

    _, _, source, cfg, agy = await shared_source(tmp_path, monkeypatch)
    project = tmp_path / "arm"
    rid = initialize_arm(project, "codex", source, cfg)
    if change == "clean_branch_switch":
        git(project, "switch", "-c", "different")
    else:
        git(project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "Previous import HEAD is no longer selected")
    head = git(project, "rev-parse", "HEAD")
    current = ComparisonEngine(project, "codex", agy, agent=ComparisonAgent())
    with controller_lock(current.store.root), pytest.raises(StateConflict, match="original requirements-only branch changed"):
        await current._execute(rid)
    assert git(project, "rev-parse", "HEAD") == head
    assert current.store.get(rid, skill_startup.KEY) is None
    assert ref_oid(project, f"refs/aa2/{rid}/baseline") is None


async def test_import_rejects_corrupt_source_and_changed_manifest(tmp_path, monkeypatch):
    parent, rid, source, cfg, _ = await shared_source(tmp_path, monkeypatch)
    bad = copy.deepcopy(source)
    bad["design_candidates"] = [{"url": "https://different.invalid"}]
    with pytest.raises(StateConflict, match="Frozen"):
        validate_frozen(bad)
    ref = source["checkpoints"]["capture"]["artifact"]
    (parent.artifacts.root / ref["hash"][:2] / ref["hash"]).write_text("Changed owned fixture")
    with pytest.raises(StateConflict, match="bytes changed"):
        initialize_arm(tmp_path / "damaged", "codex", source, cfg)
    assert parent.store.run(rid)["status"] == "PAUSED"


async def test_importer_does_not_strip_new_contract_protocol(tmp_path, monkeypatch):
    from auto_agents_2.models import IntakeMetadata
    parent, rid, _, _, _ = await shared_source(tmp_path, monkeypatch)
    metadata = IntakeMetadata(summary="New protocol needs its owned source", output_protocol="workspace-files-v1").model_dump()
    parent.store.checkpoint(rid, "clarify", metadata)
    before = parent.store.events()
    with pytest.raises(StateConflict, match="owned source import"):
        frozen_input(parent.project, rid)
    assert parent.store.get(rid, "clarify") == metadata and parent.store.events() == before


async def test_configuration_drift_and_downstream_reentry_are_preserved(tmp_path, monkeypatch):
    from auto_agents_2.temporary_prototype_compare import ComparisonPause
    parent, _, source, cfg, agy = await shared_source(tmp_path, monkeypatch)
    project = tmp_path / "arm"
    rid = initialize_arm(project, "codex", source, cfg)
    workflow = ComparisonEngine(project, "codex", agy, agent=ComparisonAgent())
    pending = {"stage": "provider_research", "reason": "Fixture source correction", "granted": True, "permit": "owned-permit"}
    workflow.store.checkpoints(rid, {"replanning/pending": pending, "owned-permit": {"phase": "ready"}})
    shared = workflow.store.get(rid, "provider_research")
    async def forbidden(*args):
        pytest.fail("Shared-source reentry must stop before existing controller work")
    workflow.toolchain.check = forbidden
    with pytest.raises(ComparisonPause):
        await workflow.start(run_id=rid)
    with pytest.raises(ComparisonPause):
        await workflow._resume_replan(rid)
    assert workflow.store.get(rid, "replanning/pending") == pending
    assert workflow.store.get(rid, "owned-permit") == {"phase": "ready"}
    assert workflow.store.get(rid, "provider_research") == shared
    body = cfg.model_dump(mode="json")
    body["efforts"]["review"] = "deep"
    write_json(ConfigStore(project).path, body)
    with pytest.raises(StateConflict, match="configuration changed"):
        workflow.config.load()
    with pytest.raises(StateConflict):
        initialize_arm(project, "codex", source, cfg)


async def test_arm_controllers_are_distinct_processes(tmp_path, monkeypatch):
    import os

    from auto_agents_2.temporary_prototype_compare import run_arm_process
    real_create = asyncio.create_subprocess_exec
    calls, pids = [], []
    async def fixture_process(*args, **kwargs):
        calls.append((args, kwargs["start_new_session"]))
        process = await real_create(sys.executable, "-c", "import os,time; print(os.getpid(), flush=True); time.sleep(.15)", **kwargs)
        pids.append(process.pid)
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fixture_process)
    for arm in ("codex", "agy"):
        (tmp_path / arm / ".aa2").mkdir(parents=True)
    codes = await asyncio.gather(*(run_arm_process(tmp_path / arm, arm, "owned-run", tmp_path / "fixture-config.json")
                                   for arm in ("codex", "agy")))
    assert codes == [0, 0] and len(set(pids)) == 2 and os.getpid() not in pids
    assert all(session and "auto_agents_2.temporary_prototype_compare" in args for args, session in calls)
    assert {args[args.index("--arm") + 1] for args, _ in calls} == {"codex", "agy"}


async def test_failed_child_cannot_publish_retained_ready_result(tmp_path, monkeypatch):
    import json

    import auto_agents_2.temporary_prototype_compare as comparison
    parent, rid, _, cfg, agy = await shared_source(tmp_path, monkeypatch)
    body = cfg.model_dump(mode="json")
    body.update(providers={"agy": agy}, active_provider="agy")
    agy_config = tmp_path / "owned-agy-config.json"
    write_json(agy_config, body)
    async def candidates(*args):
        return []
    monkeypatch.setattr("auto_agents_2.design.DesignCatalog.candidates", candidates)
    codes = {"codex": 0, "agy": 0}
    async def child(project, arm, run, config):
        return codes[arm]
    monkeypatch.setattr(comparison, "run_arm_process", child)
    def retained_ready(project, run, input_hash):
        return {"run_id": run, "status": "ready_for_user_comparison",
                "result": {"fixture": "retained result"}}
    monkeypatch.setattr(comparison, "arm_result", retained_ready)
    output = tmp_path / "comparison"
    await comparison.compare(parent.project, rid, output, agy_config)
    assert json.loads((output / "results.json").read_text())["status"] == "awaiting_user_comparison"
    codes["agy"] = 23
    results = await comparison.compare(parent.project, rid, output, agy_config)
    assert results["agy"]["status"] == "incomplete"
    assert results["agy"]["result"] is None and results["agy"]["controller_exit_code"] == 23
    assert results["codex"]["status"] == "ready_for_user_comparison"
    assert json.loads((output / "results.json").read_text())["status"] == "incomplete"
    assert parent.store.run(rid)["status"] == "PAUSED"
