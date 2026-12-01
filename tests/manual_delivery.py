"""Opt-in real Conda/npm/main-workdir handoff smoke; no model calls.

Uses disposable repositories only. Source and reports survive test teardown; generated
runtime dependencies are explicitly unpinned at the end to reclaim test disk space.
"""
import asyncio
import os
import tempfile
from pathlib import Path

from browser_fixtures import browser_cache_path
from manual_frontend import fixture
from manual_support import finalize

from auto_agents_2.config import ConfigStore
from auto_agents_2.design import inspect_application
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import PrototypeBrowserError
from auto_agents_2.models import Command, PlanResult, TaskSpec
from auto_agents_2.util import write_json
from auto_agents_2.verification import passed
from auto_agents_2.workspace import git, tree_hash


async def smoke(root, framework):
    project = root / framework
    project.mkdir()
    cfg = ConfigStore(project)
    cfg.initialize()
    settings = cfg.load().model_dump(mode="json")
    settings["cleanup"].update(cache_max_bytes=0, cache_ttl_seconds=0, min_free_bytes=0)
    write_json(cfg.path, settings)
    workflow = WorkflowEngine(project)
    workflow.workspaces.initialize()
    run = workflow.store.admit("fixture://delivery/" + framework, settings)
    rid = run["id"]
    workflow.store.update(rid, target_branch="main")
    baseline = workflow.workspaces.committed_baseline(rid, "main")
    workflow.store.checkpoint(rid, "target_base", "")
    work = workflow.workspaces.allocate(rid, "integration", baseline)
    workflow.resources.register(work, "worktree", rid)
    # Fixture expects a new directory; move only the fixture's generated source into work.
    staged = root / (framework + "-source")
    if framework == "python":
        staged.mkdir()
        (staged / "app.py").write_text("def add(a, b): return a + b\n")
        (staged / "test_app.py").write_text("from app import add\ndef test_add(): assert add(2,3) == 5\n")
        check = Command(argv=["python", "-m", "pytest", "-q"], expected_tests=1)
        probe = Command(argv=["python", "-c", "from app import add; assert add(2,3)==5"])
        preview = None
    else:
        preview = fixture(staged, framework)
        check = Command(argv=["npm", "run", "build"], timeout=300)
        probe = Command(argv=["node", "-e", "require('react'); console.log('runtime ready')"])
    for path in staged.iterdir():
        path.rename(work / path.name)
    staged.rmdir()
    plan = PlanResult(summary="Runtime handoff fixture", document="Real commands, no model claims",
        tasks=[TaskSpec(id="T1", title="fixture", description="fixture", requirement_ids=["R1"],
                        allowed_paths=["*"], acceptance=["runtime usable after GC"], checks=[check])],
        final_checks=[check], runtime_prepare=[] if framework == "python" else [check], runtime_probes=[probe], preview=preview)
    print(f"Preparing {framework}: isolated dependencies and verification", flush=True)
    try:
        environment = await workflow._environment(work, rid, plan)
        checks = await workflow.verifier.run(plan.final_checks, work, environment)
        if not (passed(checks)):
            raise RuntimeError([c.model_dump() for c in checks])
        workflow.store.checkpoint(rid, "verify/checks", [c.model_dump() for c in checks])
        workflow.store.checkpoint(rid, "verify/identity", tree_hash(work))
        candidate = workflow.workspaces.checkpoint(work, f"refs/aa2/{rid}/candidate", "verified smoke candidate")
        result = await workflow.delivery.finish(rid, candidate=candidate, work=work, environment=environment, plan=plan)
        if not (result["status"] == "SUCCEEDED"):
            raise RuntimeError('Manual verification failed')
        if not (not work.exists()):
            raise RuntimeError('Manual verification failed')
        if not (environment.prefix.exists()):
            raise RuntimeError('Manual verification failed')
        if not (not git(project, "for-each-ref", "refs/aa2", "refs/heads/aa2")):
            raise RuntimeError('Manual verification failed')
        if not (not git(project, "status", "--porcelain")):
            raise RuntimeError('Manual verification failed')
        after_gc = await workflow.verifier.run([probe], project, environment)
        if not (passed(after_gc)):
            raise RuntimeError('Manual verification failed')
        visuals = []
        if preview is not None:
            visuals = await inspect_application(preview, project, workflow.store.root / "visuals/after-gc",
                environment, workflow.sandbox, workflow.store.root)
            if not visuals or any(row.get("errors") for row in visuals):
                raise RuntimeError("Production preview failed after GC")
        missing_build_rejected = None
        if preview is not None:
            import shutil
            build = project / (".next" if framework == "next" else "dist")
            retained = root / (framework + "-hidden-build")
            build.rename(retained)
            try:
                try:
                    await inspect_application(preview, project, workflow.store.root / "visuals/missing-build",
                        environment, workflow.sandbox, workflow.store.root)
                except PrototypeBrowserError:
                    missing_build_rejected = True
                else:
                    raise RuntimeError("Preview incorrectly accepted a missing production build")
            finally:
                if build.exists():
                    shutil.rmtree(build)
                retained.rename(build)
        receipt = workflow.store.get(rid, "delivery/receipt")
        write_json(root / f"{framework}-result.json", {"receipt": receipt, "after_gc": [c.model_dump() for c in after_gc], "browser_after_gc": visuals, "missing_build_rejected": missing_build_rejected})
        print(f"Passed {framework}: primary source, frozen dependencies, runtime probes, GC pins", flush=True)
    except BaseException as exc:
        try:
            if workflow.store.run(rid)["status"] != "SUCCEEDED":
                workflow.store.update(rid, status="CANCELLED", outcome="SMOKE_FAILED")
            else:
                workflow.store.checkpoint(rid, "smoke/result", {"passed": False, "error_type": type(exc).__name__})
        except Exception as secondary:
            exc.add_note("Failure status could not be saved: " + type(secondary).__name__)
        raise
    finally:
        # Explicit teardown of this script's disposable fixture, not production GC behaviour.
        def unpin():
            with workflow.store.connect() as db:
                db.execute("DELETE FROM delivery_pins")
        def remove(path):
            import shutil
            resources = workflow.resources
            if any(path == held or path.is_relative_to(held) or held.is_relative_to(path)
                   for held in resources.process_paths()):
                raise RuntimeError("Live cleanup record pins fixture outputs")
            if path.exists():
                shutil.rmtree(path)
        finalize(unpin, lambda: workflow.resources.release_run(rid), lambda: workflow.resources.collect(),
                 *(lambda name=name: remove(project / name) for name in ("node_modules", ".next", "dist")))


async def main():
    root = Path(tempfile.mkdtemp(prefix="aa2-delivery-smoke-"))
    print(f"Evidence: {root}", flush=True)
    selected_cache = browser_cache_path()
    if selected_cache is None:
        raise RuntimeError("Prepare a matching browser with aa2 cache-browser")
    cache = str(selected_cache)
    # WorkflowEngine resets browser_environment, so copy only its browser lookup binding per fixture.
    from auto_agents_2 import engine
    engine.browser_environment = lambda _: os.environ.update(PLAYWRIGHT_BROWSERS_PATH=cache)
    async def existing_browser(*args):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = cache
    engine.WorkflowEngine._ensure_browser = existing_browser
    for framework in ("python", "react", "next"):
        await smoke(root, framework)


if __name__ == "__main__":
    asyncio.run(main())
