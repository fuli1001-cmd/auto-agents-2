"""One opt-in live Codex observation. Use separate projects for each model and revision."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import auto_agents_2
from auto_agents_2.config import Config, ConfigStore
from auto_agents_2.engine import WorkflowEngine
from auto_agents_2.errors import RecoveryStopped
from auto_agents_2.prompts import PROMPT_VERSION
from auto_agents_2.util import digest, write_json
from auto_agents_2.workspace import WorkspaceManager, git

SOURCE = "def add(a: int, b: int) -> int:\n    return a - b\n"
REQUEST = """修复 calc.py 中整数加法 add(a, b)，保留函数名和参数。只用 Python 标准库，
不需要界面、网络服务或外部依赖。最终用 unittest 验证以下两个结果。

| 编号 | 验收条件 |
| --- | --- |
| AC-1 | add(2, 3) == 5 |
| AC-2 | add(-2, 2) == 0 |
"""


def selected_config(source, provider, model):
    """Keep named profile references and stage selection. Never copy native files or secrets."""
    cfg = ConfigStore(source).load()
    cfg.require_current_provider_settings()
    selected = cfg.providers[provider]
    if selected.kind != "codex" or not all(isinstance(p, str) for p in selected.profile_map.values()):
        raise ValueError("Select a Codex instance with named native profiles")
    if selected.extra_args or any(v is not None and k != "CODEX_HOME" for k, v in selected.environment.items()):
        raise ValueError("This fixture supports named profiles without custom arguments or environment values")
    instance = selected.model_copy(update={"extra_args": ["--model", model]})
    return Config(providers={provider: instance}, active_provider=provider, efforts=cfg.efforts,
                  sandbox_binary=cfg.sandbox_binary, sensitive_paths=cfg.sensitive_paths)


async def stop_on_question(_):
    raise RecoveryStopped("Comparison requires user input. No answer or retry authorized.")


def observation(engine, run, model):
    store, rid = engine.store, run["id"]
    events = store.events(rid)
    starts = [e["data"] for e in events if e["kind"] == "agent.started"]
    outcomes = {e["data"]["attempt"]: e["data"]["outcome"] for e in events if e["kind"] == "agent.finished"}
    calls = [{"stage": s["stage"], "effort": s["effort"] or s.get("display_effort"),
              "model": s["model"], "family": s["prompt_family"], "selection": s["config_hash"],
              "outcome": outcomes.get(s["attempt"], "unknown")} for s in starts]
    intake = store.get(rid, "clarify") or {}
    research = store.get(rid, "provider_research") or {}
    checks = {
        "requested_pause": run["status"] == "PAUSED" and run["stage"] == "provider_research"
                           and run["data"].get("pause_reason") == "requested_stage_boundary",
        "model": bool(calls) and all(c["model"] == model for c in calls),
        "intake": bool(intake) and engine.authority.accepted(rid, "clarify", intake),
        "research": bool(research) and engine.authority.accepted(rid, "provider_research", research),
        "backend": intake.get("frontend") is False,
        "unmet": any(c["status"] in {"changed", "regressed"} for c in intake.get("coverage", [])),
        "acceptance": all(any(case in c["behavior"] for c in intake.get("acceptance_schedule", []))
                          for case in ("add(2, 3) == 5", "add(-2, 2) == 0")),
    }
    return {"calls": calls, "checks": checks, "usage": store.usage_summary(rid),
            "status": run["status"], "stage": run["stage"]}


async def measure(source, project, provider, model):
    root = Path(auto_agents_2.__file__).resolve().parents[2]
    if git(root, "status", "--porcelain") or project.is_relative_to(source) or project.is_relative_to(root):
        raise ValueError("Use a clean committed checkout and a separate fresh project")
    config = selected_config(source, provider, model)
    project.mkdir(mode=0o700)
    WorkspaceManager(project).initialize()
    (project / "calc.py").write_text(SOURCE, encoding="utf-8")
    git(project, "add", "calc.py")
    git(project, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-m", "Integer addition fixture",
        env={"GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"})
    write_json(ConfigStore(project).path, config.project_file())
    engine = WorkflowEngine(project, question_handler=stop_on_question)
    report = {"commit": git(root, "rev-parse", "HEAD"), "prompt_version": PROMPT_VERSION,
              "input": digest([git(project, "rev-parse", "HEAD"), REQUEST]), "model": model,
              "python": sys.version.split()[0], "passed": False}
    start = time.monotonic()
    try:
        await engine.start(requirements_text=REQUEST, stop_after="provider_research")
    finally:
        if run := engine.store.current():
            report.update(observation(engine, run, model))
        report["elapsed_seconds"] = round(time.monotonic() - start, 2)
        report["passed"] = sys.exc_info()[0] is None and all(report.get("checks", {"missing": False}).values())
        write_json(engine.store.root / "prompt-comparison.json", report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
    return report["passed"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider-project", type=Path, required=True)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    success = asyncio.run(measure(args.provider_project.resolve(), args.project.resolve(), args.provider, args.model))
    sys.exit(0 if success else 1)
