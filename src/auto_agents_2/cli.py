from __future__ import annotations

import asyncio
import json
import shlex
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
from prompt_toolkit import PromptSession
from rich.console import Console
from rich.text import Text

from .config import Config, ConfigStore, DesignChoice, default_config
from .display import ProgressDisplay, paused_reason, runtime_instructions
from .engine import WorkflowEngine
from .errors import (
    AA2Error, BusyProject, ConfigurationError, IncompleteIteration, PlanRepairStopped, RecoveryPathExhausted, RecoveryStopped,
)
from .faults import HumanIntervention, InternalWorkflowError
from .interaction import choice_spec, interactive_question, prompt_answer
from .models import PreviewSpec, ReviewResult
from .providers import ProviderRouter
from .requirements import validate_requirements_text
from .review_completion import ReviewCompletionStopped
from .resources import ResourceManager
from .sandbox import SandboxRunner
from .state_connection import check_project_format, migration_gate
from .store import Store
from .toolchain import ToolchainPreflight
from .util import file_lock, write_json
from .workspace import WorkspaceManager

app = typer.Typer(help="aa2 — 可恢复的软件开发编排", no_args_is_help=True)
provider_app = typer.Typer(help="配置中的 provider 实例")
app.add_typer(provider_app, name="provider")
console = Console()
Project = Annotated[Path, typer.Option("--project", "-p", help="目标项目目录")]
DesignOption = Annotated[DesignChoice | None, typer.Option("--design-choice",
    help="本轮新设计的选型方式，auto 自动、reference 选参考、sample 选样稿")]


def configuration(project: Path):
    check_project_format(project)
    if not ConfigStore(project).path.is_file():
        raise AA2Error(f"项目尚未初始化。执行：aa2 init --project {shlex.quote(str(project))}")
    return ConfigStore(project)


def fail(exc: Exception):
    console.print(f"[red]{getattr(exc, 'code', 'ERROR')}[/red]: {exc}", markup=True)
    raise typer.Exit(2)


def fail_run(exc: AA2Error):
    if type(exc) in {RecoveryStopped, RecoveryPathExhausted}:
        typer.echo(f"[{exc.code}] 已停止，进度已保存。\n{exc}", err=True)
        raise typer.Exit(2)
    if isinstance(exc, ReviewCompletionStopped):
        message = str(exc)
    elif isinstance(exc, (InternalWorkflowError, PlanRepairStopped)):
        message = f"[{exc.code}] {exc}"
    elif isinstance(exc, ConfigurationError):
        message = "项目设置暂时无法读取或使用，请检查设置后再试。"
    elif isinstance(exc, ProgressDisplayError):
        message = "进度显示出错，本次运行已暂停。"
    elif isinstance(exc, HumanIntervention):
        message = "继续前需要处理一个问题。请查看项目状态，确认需要采取的操作。"
    elif isinstance(exc, (BusyProject, IncompleteIteration)) or str(exc).startswith(("项目尚未初始化。", "尚无可恢复迭代")):
        message = str(exc)
    else:
        message = "AA2 暂时无法继续。请查看项目状态或联系维护人员。"
    console.print(Text(message))
    raise typer.Exit(2)


@app.command()
def init(project: Project = Path("."), from_config: Annotated[
    Path | None, typer.Option("--from-config", help="导入 provider 实例、effort 映射和下载代理设置。")
] = None):
    """初始化项目配置，不安装目标依赖或改动全局设置。"""
    try:
        project = project.resolve()
        check_project_format(project, allow_missing=True)
        project.mkdir(parents=True, exist_ok=True)
        config = ConfigStore(project)
        if from_config:
            try:
                imported = json.loads(from_config.expanduser().read_text())
                with file_lock(config.path.with_suffix(".lock")):
                    new_project = not config.path.exists()
                    selected = default_config(shared_cache=True) if new_project else config.load()
                    selected.require_current_provider_settings()
                    if imported.get("isolated_provider_login") is True:
                        raise AA2Error("The import uses retired isolated_provider_login=true; migrate it explicitly")
                    body = selected.project_file(new_project=new_project)
                    fields = {"kind", "binary", "environment", "profile_map", "extra_args"}
                    body["providers"] = {name: {k: v for k, v in value.items() if k in fields}
                                         for name, value in imported["providers"].items()}
                    body["active_provider"] = imported["active_provider"]
                    body["efforts"].update(imported.get("efforts", {}))
                    switches = ("design_reference_use_proxy", "conda_download_use_proxy", "chromium_download_use_proxy")
                    for key in (*switches, "download_proxy_url"):
                        if key in imported:
                            body[key] = imported[key]
                    if new_project and "download_proxy_url" not in imported and any(body[k] for k in switches):
                        # Legacy configs with an enabled switch and no URL use a direct connection.
                        body["download_proxy_url"] = ""
                    Config.model_validate(body)
                    write_json(config.path, body)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                raise AA2Error("Cannot read, validate or persist imported configuration") from exc
        else:
            config.initialize(shared_cache=True)
        Store(project)
        WorkspaceManager(project).initialize()
        console.print(f"配置已创建：{config.path}")
        console.print("请检查 providers/profile_map，然后运行 aa2 doctor。")
    except AA2Error as exc:
        fail(exc)


@app.command("cache-browser")
def cache_browser(project: Project = Path("."),
                  import_from: Annotated[Path | None, typer.Option("--import-from")] = None):
    """准备与当前 AA2 驱动匹配的共享浏览器，可导入明确指定的完整旧缓存。"""
    from .browser_cache import BrowserCache
    from .environment import EnvironmentManager
    from .ordinary_managed_launch import controller_lock

    async def prepare(config):
        manager = EnvironmentManager(config, SandboxRunner(config.path.parent, config.load().sandbox_binary))
        with controller_lock(manager.root):
            if not manager.shared.enabled:
                raise AA2Error("请先为项目启用 shared_cache")
            with manager.resources.temporary("controller-browser-cache") as work:
                cache = BrowserCache(manager)
                record = (await cache.import_controller(work, import_from.expanduser().absolute())
                          if import_from is not None else await cache.prototype(work))
                return record["path"]

    try:
        console.print(Text(asyncio.run(prepare(configuration(project.resolve())))))
    except (AA2Error, OSError, ValueError) as exc:
        fail(exc)


async def render(store: Store, stop: asyncio.Event, paused: asyncio.Event, last: int, input_ready=None):
    display = ProgressDisplay(console, sys.stdout.isatty())
    try:
        while not stop.is_set():
            if not paused.is_set() or input_ready is None or not input_ready.is_set():
                for event in store.events(after=last):
                    last = event["seq"]
                    display.event(event)
            if paused.is_set():
                display.pause()
                if input_ready is not None:
                    input_ready.set()
            else:
                display.refresh()
            await asyncio.sleep(1)
        # Calls can finish while the controller is stopping.
        for event in store.events(after=last):
            display.event(event)
    finally:
        display.close()


class ProgressDisplayError(AA2Error):
    """An unexpected renderer exit stops the workflow."""


async def execute(project, requirements=None, provider=None, run_id=None, *, requirements_text=None, stop_after=None,
                  design_choice=None):
    if requirements_text is not None and (requirements is not None or run_id is not None):
        raise AA2Error("需求文本不能与需求文件或恢复迭代 ID 同时提供")
    config = configuration(project)
    store = Store(project)
    new_iteration = requirements is not None or requirements_text is not None
    if new_iteration and store.current(unfinished=True):
        raise IncompleteIteration(f"上一轮迭代尚未完成。请先执行：aa2 run --project {shlex.quote(str(project))}")
    if not new_iteration and run_id is None:
        attached = store.current()
        if not attached:
            raise AA2Error("尚无可恢复迭代，请通过 --requirements 提供原始需求")
        run_id = attached["id"]
    stop = asyncio.Event()
    paused = asyncio.Event()
    input_ready = asyncio.Event()
    with store.connect() as db:
        cursor = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    console.print(Text(f"当前 provider：{config.load().active_provider}"))
    session = PromptSession() if sys.stdin.isatty() and sys.stdout.isatty() else None
    display = asyncio.create_task(render(store, stop, paused, cursor, input_ready))

    async def question(request):
        input_ready.clear()
        paused.set()
        try:
            await input_ready.wait()
            return await prompt_answer(session, request)
        finally:
            paused.clear()

    async def supervised_start(*args, **kwargs):
        owner = asyncio.create_task(engine.start(*args, **kwargs))
        try:
            await asyncio.wait([owner, display], return_when=asyncio.FIRST_COMPLETED)
            if display.done():
                try:
                    await display
                except Exception as exc:
                    raise ProgressDisplayError("Progress display failed; workflow paused") from exc
                raise ProgressDisplayError("Progress display stopped before the workflow")
            return await owner
        finally:
            if not owner.done():
                owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)

    try:
        engine = WorkflowEngine(project, question_handler=question if session else None)
        engine.weixin_notifications = True
        try:
            text_input = {"requirements_text": requirements_text} if requirements_text is not None else {}
            if stop_after is not None:
                text_input["stop_after"] = stop_after
            if design_choice is not None:
                text_input["design_choice"] = design_choice
            result = await supervised_start(requirements, provider, run_id, **text_input)
        except BusyProject:
            if design_choice is not None:
                raise BusyProject("当前控制进程正在运行，请在下次启动时指定设计模式。")
            if stop_after is not None:
                raise BusyProject("A stage stop cannot be attached to another running controller")
            if new_iteration:
                raise IncompleteIteration(f"项目已有控制进程。请先执行：aa2 run --project {project}")
            if provider:
                raise BusyProject("当前控制进程仍在运行；未切换 provider。")
            console.print("已连接当前控制进程；使用 aa2 respond 回复待处理问题。")
            while True:
                await asyncio.sleep(1)
                attached = store.run(run_id)
                if attached["status"] in {"SUCCEEDED", "CANCELLED"}:
                    result = attached
                    break
                try:
                    result = await supervised_start(run_id=run_id, allow_resume=False)
                    break
                except BusyProject:
                    continue
    finally:
        stop.set()
        if display.done() and not display.cancelled() and display.exception() is not None:
            display.exception()  # Already propagated by supervised_start.
        else:
            original = sys.exception()
            try:
                await display
            except BaseException as exc:
                if original is not None:
                    original.add_note("Progress display shutdown failed: " + type(exc).__name__)
                else:
                    raise ProgressDisplayError("Progress display failed during shutdown") from exc
    if result:
        stamp = time.strftime("%H:%M:%S")
        status = result["status"]
        if (status == "PAUSED" and result["data"].get("last_error") == PlanRepairStopped.code
                and result["data"].get("pause_reason") == PlanRepairStopped.reason):
            raise PlanRepairStopped({})
        if (status == "PAUSED" and result["data"].get("last_error") == RecoveryStopped.code
                and result["data"].get("pause_reason")):
            raise RecoveryStopped(result["data"]["pause_reason"])
        if status == "PAUSED" and result["data"].get("last_error") == RecoveryPathExhausted.code:
            raise RecoveryPathExhausted({}, "现有依据下的修复方案已用尽，请核对失败证据和已尝试的修法。")
        label = {"SUCCEEDED": "交付完成", "CANCELLED": "本次运行已停止｜已收到停止请求"}.get(
            status, "本次运行已结束")
        if status == "PAUSED":
            label = f"已暂停，进度已保存｜{paused_reason(result['data'])}"
        if result["data"].get("outcome") == "NO_CHANGES":
            label = "需求已经实现，无需重复开发"
        console.print(f"[{stamp}] {label}", markup=False)
        if result["status"] == "SUCCEEDED":
            plan = store.get(result["id"], "plan") or {}
            preview = PreviewSpec.model_validate(plan["preview"]) if plan.get("preview") else None
            instructions = runtime_instructions(project, preview,
                                               runtime_ready=(project / ".aa2/runtime.sh").is_file())
            console.print(Text(f"[{stamp}] {instructions}"), soft_wrap=True)
    return result


async def run_session(project, requirements=None, provider=None, *, design_choice=None):
    """Offer one new iteration only when this interactive command began on a completed run."""
    options = {"design_choice": design_choice} if design_choice is not None else {}
    if requirements is not None or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return await execute(project, requirements, provider, **options)
    configuration(project)
    store = Store(project)
    initial = store.current()
    result = await execute(project, provider=provider, run_id=initial["id"] if initial else None, **options)
    current = store.current()
    if (not initial or initial["status"] != "SUCCEEDED" or not result or result["status"] != "SUCCEEDED"
            or result["id"] != initial["id"] or not current or current["id"] != initial["id"]):
        return result
    # execute has flushed and stopped its renderer. These prompts belong to the
    # CLI, not to the completed run's durable question queue.
    try:
        session = PromptSession()
        answer = await prompt_answer(session, {
            "prompt": "是否开始新的迭代？",
            "interaction": choice_spec(["开始新的迭代", "退出"], yes_no=True),
        })
        if answer.strip() != "y":
            console.print("已退出，未创建新迭代。")
            return result
        while True:
            text = await prompt_answer(session, {"prompt": "请描述本次迭代的需求："})
            try:
                validate_requirements_text(text)
                break
            except AA2Error as exc:
                console.print(Text(str(exc)))
    except (KeyboardInterrupt, asyncio.CancelledError, EOFError):
        console.print("已退出，未创建新迭代。")
        return result
    return await execute(project, provider=provider, requirements_text=text, **options)



@contextmanager
def workflow_command(project, pause_message):
    try:
        yield
    except (KeyboardInterrupt, asyncio.CancelledError):
        console.print(pause_message)
    except Exception as exc:
        if not isinstance(exc, AA2Error) or isinstance(exc, (InternalWorkflowError, ProgressDisplayError)):
            try:
                from .hermes_bridge import notify_abnormal_exit
                if isinstance(exc, InternalWorkflowError):
                    notify_abnormal_exit(project, exc.code, incident=exc.incident)
                else:
                    notify_abnormal_exit(project, type(exc).__name__)
            except Exception:
                typer.echo("微信通知发送失败，具体原因尚未确认。", err=True)
        if isinstance(exc, AA2Error):
            fail_run(exc)
        raise


@app.command()
def run(project: Project = Path("."), requirements: Annotated[str | None, typer.Option("--requirements")] = None,
        provider: Annotated[str | None, typer.Option("--provider")] = None, design_choice: DesignOption = None):
    """带 --requirements 开启新迭代；省略时续跑，已完成项目可交互输入新需求。"""
    with workflow_command(project, "已暂停，进度已保存｜本次运行被中断。再次运行同一项目即可继续。"):
        options = {"design_choice": design_choice} if design_choice is not None else {}
        asyncio.run(run_session(project.resolve(), requirements, provider, **options))


@app.command()
def resume(project: Project = Path("."), run_id: Annotated[str | None, typer.Option("--run")] = None,
           provider: Annotated[str | None, typer.Option("--provider")] = None,
           design_choice: DesignOption = None,
           stop_after: Annotated[str | None, typer.Option("--stop-after", help="本次运行在 provider_research 或 prototype 发布后暂停；不保存为配置")] = None):
    """显式恢复入口，RUN_ID 可省略。"""
    with workflow_command(project, "已暂停，进度已保存｜本次运行被中断。"):
        options = {"design_choice": design_choice} if design_choice is not None else {}
        asyncio.run(execute(project.resolve(), provider=provider, run_id=run_id, stop_after=stop_after, **options))


@app.command("admit-prototype")
def admit_prototype(
    run_id: Annotated[str, typer.Option("--run")],
    source_project: Annotated[Path, typer.Option("--source-project", help="拥有源 AA2 存储的项目根目录")],
    source_run: Annotated[str, typer.Option("--source-run")],
    project: Project = Path("."),
):
    """为已暂停的迭代选择并核验原始原型审批。"""
    from .prototype_admission import admit

    try:
        project = project.resolve()
        configuration(project)
        console.print_json(data=admit(project, run_id, source_project, source_run))
    except AA2Error as exc:
        fail(exc)


@app.command("prepare-output-limit-handoff")
def prepare_output_limit_handoff(
    run_id: Annotated[str, typer.Option("--run")],
    authorization_reference: Annotated[str, typer.Option("--authorization-reference")],
    project: Project = Path("."),
):
    """Inspect the exact stopped episode for an explicitly authorized return to normal recovery."""
    from .output_limit_recovery import prepare_handoff
    try:
        console.print_json(data=prepare_handoff(project.resolve(), run_id=run_id,
                                               authorization_reference=authorization_reference))
    except AA2Error as exc:
        fail(exc)


@app.command("handoff-output-limit-recovery")
def handoff_output_limit_recovery(
    request: Annotated[Path, typer.Option("--request")],
    sha256: Annotated[str, typer.Option("--sha256")],
    project: Project = Path("."),
    confirm_normal_recovery: Annotated[bool, typer.Option("--confirm-normal-recovery")] = False,
):
    """Preserve the stopped episode and return to the existing recovery policy without a new call cap."""
    from .output_limit_recovery import authorize_handoff
    try:
        console.print_json(data=authorize_handoff(project.resolve(), request, sha256,
                                                 confirm_normal_recovery=confirm_normal_recovery))
    except AA2Error as exc:
        fail(exc)


@app.command("authorize-output-limit-correction")
def authorize_output_limit_correction(
    request: Annotated[Path, typer.Option("--request")],
    sha256: Annotated[str, typer.Option("--sha256")],
    project: Project = Path("."),
    confirm_one_call: Annotated[bool, typer.Option("--confirm-one-call")] = False,
    confirm_two_material_probes: Annotated[bool, typer.Option("--confirm-two-material-probes")] = False,
):
    """Authorize one reviewed incident correction after the controller has paused."""
    from .output_limit_recovery import authorize
    try:
        console.print_json(data=authorize(project.resolve(), request, sha256, confirm_one_call=confirm_one_call,
                                          confirm_two_material_probes=confirm_two_material_probes))
    except AA2Error as exc:
        fail(exc)


@app.command("activate-output-limit-runtime")
def activate_output_limit_runtime(
    quote: Annotated[Path, typer.Option("--quote")],
    sha256: Annotated[str, typer.Option("--sha256")],
    authorization_reference: Annotated[str, typer.Option("--authorization-reference")],
    project: Project = Path("."),
):
    """Submit the exact quote to its live controller; this command does not edit the database."""
    from .output_limit_runtime import publish_activation
    try:
        console.print_json(data=publish_activation(project.resolve(), quote, sha256, authorization_reference))
    except (AA2Error, OSError, ValueError) as exc:
        fail(exc if isinstance(exc, AA2Error) else AA2Error("Invalid incident runtime activation file"))


@app.command("reconcile-process-reboot")
def reconcile_process_reboot(
    request: Annotated[Path, typer.Option("--request", help="已独立核对的单进程重启恢复请求")],
    sha256: Annotated[str, typer.Option("--sha256", help="请求原件的 SHA256")],
    project: Project = Path("."),
    confirm_local_host_reboot: Annotated[bool, typer.Option("--confirm-local-host-reboot")] = False,
):
    """在已确认的本机 WSL 宿主重启后，归档证据并解除一个残留进程记录。"""
    from .process_reboot import reconcile
    try:
        console.print_json(data=reconcile(project, request, sha256,
                                         confirm_local_host_reboot=confirm_local_host_reboot))
    except AA2Error as exc:
        fail(exc)


@app.command()
def status(project: Project = Path("."), run_id: Annotated[str | None, typer.Option("--run")] = None):
    """显示迭代当前进度。详细记录可用 status-history 查看。"""
    from . import prototype_admission as admission

    try:
        cfg = configuration(project).load()
        store = Store(project, readonly=True)
        current = store.run(run_id) if run_id else store.current()
        selection = store.get(current["id"], admission.SELECTION) if current else None
        prototype = ({"prototype_admission": {"selection": selection,
                     "receipt": store.get(current["id"], admission.RECEIPT),
                     "publication": store.get(current["id"], admission.PUBLICATION)}} if selection else {})
        catalog = (store.get(current["id"], "prototype-versions") or {}) if current else {}
        if catalog:
            prototype["prototype_versions"] = {
                "active": catalog["active"], "selected": catalog.get("selected"),
                "versions": [{"name": name, "parent": row["parent"], "summary": row["summary"]}
                             for name, row in catalog["versions"].items()]}
        counters, history_counts = store.status_recovery_summary(current["id"]) if current else ({}, {})
        tasks = ((store.get(current["id"], "plan", {}) or {}).get("tasks", []) if current else [])
        delivery = ({name: current["data"][name] for name in ("delivery_phase", "delivery_commit")
                     if name in current["data"]} if current else {})
        reviews = []
        intake_status = {}
        if current:
            with store.connect() as db:
                reviews = [value for _, value in store.checkpoint_rows_db(
                    db, current["id"], prefix="review-completion/status/")]
            from .intake_contract import VERSION as PRODUCT_INTAKE
            from .util import digest
            intake = store.get(current["id"], "clarify_context") or {}
            repair = intake.get("repair_assessment") or {}
            feedback = intake.get("review_feedback") or {}
            if (not store.get(current["id"], "clarify") and repair.get("version") == PRODUCT_INTAKE
                    and repair.get("review") == digest(feedback)):
                intake_status["requirements_review"] = {"revision": repair["attempt"], "summary": feedback["summary"],
                                                        "findings": feedback["findings"],
                                                        **({"progress": repair["progress"]} if "progress" in repair else {})}
        pending = store.pending(current["id"]) if current else []
        retained = [{k: q[k] for k in ("id", "key", "artifact_hash")} for q in pending if not interactive_question(q)]
        from .provider_recovery import status as provider_status
        console.print_json(data={"review_completion": reviews, "run": current,
                                "provider_recovery": provider_status(store, current["id"] if current else None),
                                "questions": [q for q in pending if interactive_question(q)],
                                **({"recovery_records": retained} if retained else {}),
                                **prototype, **intake_status,
                                "automation_policy": {"enabled": cfg.automation.enabled,
                                    "continuation": "rules_then_decision", "count_limits_enforced": False,
                                    "scope": "generation_and_prepublication_verification",
                                    "legacy_count_settings": {"execution": {key: getattr(cfg.execution, key) for key in
                                        ("max_rounds", "max_diagnosis_rounds", "max_stalled_rounds", "max_stalled_replans")},
                                        "automation": {key: getattr(cfg.automation, key) for key in
                                            ("max_implementation_rounds", "max_diagnosis_rounds")}}},
                                "tokens": store.usage_summary(current["id"]) if current else {},
                                "replanning": store.get(current["id"], "replanning/pending", {}) if current else {},
                                "recovery": store.get(current["id"], "recovery/active", {}) if current else {},
                                "fault": store.get(current["id"], "recovery/current-fault", {}) if current else {},
                                "action_budgets": counters,
                                "recovery_history_counts": history_counts,
                                "plan_revision": store.get(current["id"], "plan_revision/current", {}) if current else {},
                                "tasks": {t["id"]: store.get(current["id"], "task_state/" + t["id"], {})
                                          for t in tasks},
                                "delivery": delivery})
    except AA2Error as exc:
        fail(exc)


@app.command("status-history")
def status_history(
    project: Project = Path("."),
    run_id: Annotated[str | None, typer.Option("--run")] = None,
    after: Annotated[str, typer.Option(help="上一页返回的 next_after")] = "",
    limit: Annotated[int, typer.Option(min=1, max=100)] = 50,
    key: Annotated[str | None, typer.Option(help="输出指定记录的完整 JSON")] = None,
):
    """分页列出状态详情的键和大小，或读取一条记录。"""
    try:
        configuration(project)
        store = Store(project, readonly=True)
        current = store.run(run_id) if run_id else store.current()
        if key is not None:
            if current is None:
                raise AA2Error("项目没有迭代记录")
            store.write_status_history_record(current["id"], key, sys.stdout.buffer)
        else:
            page = (store.status_history(current["id"], after=after, limit=limit) if current else
                    {"records": [], "next_after": None})
            console.print_json(data={"run_id": current["id"] if current else None, **page})
    except AA2Error as exc:
        fail(exc)


@app.command()
def logs(project: Project = Path("."), run_id: Annotated[str | None, typer.Option("--run")] = None,
         after: int = 0):
    try:
        configuration(project)
        store = Store(project, readonly=True)
        current = store.run(run_id) if run_id else store.current()
        if current:
            for event in store.events(current["id"], after):
                print(json.dumps(event, ensure_ascii=False))
    except AA2Error as exc:
        fail(exc)


@app.command()
def respond(answer: Annotated[str | None, typer.Option("--answer")] = None, project: Project = Path("."),
            request: Annotated[str | None, typer.Option("--request")] = None,
            run_id: Annotated[str | None, typer.Option("--run")] = None,
            artifact: Annotated[str | None, typer.Option("--artifact")] = None,
            answer_file: Annotated[Path | None, typer.Option("--answer-file", help="UTF-8 多行回复文件")] = None):
    try:
        if (answer is None) == (answer_file is None):
            raise AA2Error("请指定 --answer 或 --answer-file，二选一。")
        if answer_file is not None:
            try:
                answer = answer_file.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise AA2Error("无法读取 UTF-8 回复文件") from exc
        configuration(project)
        store = Store(project)
        current = store.run(run_id) if run_id else store.current(unfinished=True)
        pending = store.pending(current["id"]) if current else []
        if request:
            pending = [q for q in pending if q["id"] == request]
        else:
            pending = [q for q in pending if interactive_question(q)]
        if len(pending) != 1:
            raise AA2Error("需要唯一待处理问题；使用 --request 指定 status 显示的问题")
        if (not request and pending[0]["key"] == "prototype-approval"
                and pending[0]["interaction"].get("prototype_version")):
            raise AA2Error("原型版本操作需要 --request 指定当前问题")
        if pending[0]["key"] == "prototype-approval" and artifact is None:
            raise AA2Error("脚本审批需要 --artifact 指定 status 显示的原型版本")
        store.answer(pending[0]["id"], answer, artifact)
        console.print("回复已保存。")
    except AA2Error as exc:
        fail(exc)


@app.command("plan-frontend-recovery")
def plan_frontend_recovery(
    run_id: Annotated[str, typer.Option("--run")],
    question: Annotated[str, typer.Option("--question")],
    project: Project = Path("."),
    retry_of: Annotated[str | None, typer.Option("--retry-of", help="Exact spent original frontend approval SHA-256.")] = None,
):
    """Inspect an exact paused Playwright preparation and print its approval digest."""
    from .candidate_frontend_recovery import prepare

    try:
        console.print_json(data=asyncio.run(prepare(project, run_id, question, retry_of=retry_of)))
    except AA2Error as exc:
        fail(exc)


@app.command("plan-clarify-anchor-recovery")
def plan_clarify_anchor_recovery(
    run_id: Annotated[str, typer.Option("--run")],
    question: Annotated[str, typer.Option("--question")],
    project: Project = Path("."),
):
    """Quote one exact paused clarification anchor recovery for operator approval."""
    from .clarify_anchor_recovery import prepare

    try:
        console.print_json(data=prepare(project, run_id, question))
    except AA2Error as exc:
        fail(exc)


@app.command("replace-rejected-research")
def replace_rejected_research(
    run_id: Annotated[str, typer.Option("--run")],
    reviewed_failure: Annotated[str, typer.Option("--reviewed-failure", help="已人工核对输出及清理记录，确认无未解决拒绝的失败回执 SHA-256")],
    project: Project = Path("."),
):
    """归档旧版 Codex 拒收的首次调研并登记独立新候选。保留暂停，续跑时会产生新用量。"""
    from .research_capture_resume import replace_rejected

    try:
        project = project.resolve()
        configuration(project)
        console.print_json(data=replace_rejected(WorkflowEngine(project), run_id, reviewed_failure))
    except AA2Error as exc:
        fail(exc)


@app.command("recover-clarify-anchor")
def recover_clarify_anchor(
    run_id: Annotated[str, typer.Option("--run")],
    question: Annotated[str, typer.Option("--question")],
    expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
    project: Project = Path("."),
):
    """Authorize one distinct successor for normal clarification resume."""
    from .clarify_anchor_recovery import recover

    try:
        console.print_json(data=recover(project, run_id, question, expected_sha256))
    except AA2Error as exc:
        fail(exc)


@app.command("plan-design-reentry")
def plan_design_reentry(
    run_id: Annotated[str, typer.Option("--run")],
    project: Project = Path("."),
    direction: Annotated[str | None, typer.Option("--direction", help="Bounded revision direction for the author.")] = None,
):
    """Quote one architecture revision and independent read-only review."""
    from .design_rejection import design_reentry_quote

    try:
        console.print_json(data=design_reentry_quote(project.resolve(), run_id, direction))
    except AA2Error as exc:
        fail(exc)


@app.command("authorize-design-reentry")
def authorize_design_reentry(
    run_id: Annotated[str, typer.Option("--run")],
    expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
    project: Project = Path("."),
    direction: Annotated[str | None, typer.Option("--direction", help="Repeat the exact direction from the quote.")] = None,
):
    """Authorize the exact design quote for one bounded resume."""
    from .design_rejection import design_reentry_quote

    try:
        console.print_json(data=design_reentry_quote(project.resolve(), run_id, direction, expected=expected_sha256))
    except AA2Error as exc:
        fail(exc)


@app.command("plan-coverage-rereview")
def plan_coverage_rereview(
    run_id: Annotated[str, typer.Option("--run")],
    reason: Annotated[str, typer.Option("--reason")],
    project: Project = Path("."),
):
    """Quote a single re-review of the current sealed clarification."""
    from .coverage_rereview import prepare

    try:
        console.print_json(data=prepare(project.resolve(), run_id, reason))
    except AA2Error as exc:
        fail(exc)


@app.command("authorize-coverage-rereview")
def authorize_coverage_rereview(
    run_id: Annotated[str, typer.Option("--run")],
    reason: Annotated[str, typer.Option("--reason")],
    expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
    project: Project = Path("."),
):
    """Authorize the quoted read-only review for normal resume."""
    from .coverage_rereview import authorize

    try:
        console.print_json(data=authorize(project.resolve(), run_id, reason, expected_sha256))
    except AA2Error as exc:
        fail(exc)


@app.command("plan-research-rereview")
def plan_research_rereview(
    run_id: Annotated[str, typer.Option("--run")],
    reason: Annotated[str, typer.Option("--reason", help="Attest that the quoted finding is solely a raw-response delivery gap.")],
    project: Project = Path("."),
    required_raw_sha256: Annotated[list[str] | None, typer.Option("--required-raw-sha256",
        help="Require this exact response hash to be missing from the original delivery. Repeat for each hash.")] = None,
):
    """Quote one read-only review of the current sealed research."""
    from .research_rereview import prepare

    try:
        console.print_json(data=prepare(project.resolve(), run_id, reason, required_raw_sha256=required_raw_sha256))
    except AA2Error as exc:
        fail(exc)


@app.command("authorize-research-rereview")
def authorize_research_rereview(
    run_id: Annotated[str, typer.Option("--run")],
    reason: Annotated[str, typer.Option("--reason")],
    expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
    project: Project = Path("."),
    required_raw_sha256: Annotated[list[str] | None, typer.Option("--required-raw-sha256",
        help="Repeat the required response hashes from the quote.")] = None,
):
    """Authorize the exact research review quote for explicit resume."""
    from .research_rereview import authorize

    try:
        console.print_json(data=authorize(project.resolve(), run_id, reason, expected_sha256,
                                          required_raw_sha256=required_raw_sha256))
    except AA2Error as exc:
        fail(exc)


@app.command("recover-frontend")
def recover_frontend(
    run_id: Annotated[str, typer.Option("--run")],
    question: Annotated[str, typer.Option("--question")],
    expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
    project: Project = Path("."),
    retry_of: Annotated[str | None, typer.Option("--retry-of", help="Exact spent original frontend approval SHA-256.")] = None,
):
    """Run the approved offline frontend recovery or publish its durable proof."""
    from .candidate_frontend_recovery import recover

    try:
        console.print_json(data=asyncio.run(recover(project, run_id, question, expected_sha256, retry_of=retry_of)))
    except AA2Error as exc:
        fail(exc)


@app.command()
def cancel(project: Project = Path(".")):
    """发布前取消迭代；发布开始后暂停收尾并保留恢复记录。"""
    try:
        cfg = configuration(project)
        store = Store(project)
        current = store.current(unfinished=True)
        if not current:
            raise AA2Error("没有未完成迭代")
        store.checkpoint(current["id"], "control/cancel", True)
        try:
            with file_lock(store.root / "controller.lock", blocking=False):
                active = store.current(unfinished=True)
                if store.run(current["id"])["status"] in {"SUCCEEDED", "CANCELLED"} or not active or active["id"] != current["id"]:
                    console.print("所选迭代已结束；未修改其状态。")
                    return
                SandboxRunner(store.root, cfg.load().sandbox_binary).reap_orphans()
                published = store.get(current["id"], "delivery/journal", {}).get("publication_started", False)
                if published:
                    store.update(current["id"], status="PAUSED")
                else:
                    WorkflowEngine(project).archive_workspaces(current["id"])
                    store.update(current["id"], status="CANCELLED")
                    resources = ResourceManager(store, cfg.load().cleanup)
                    resources.release_run(current["id"])
                    resources.collect()
                    resources.collect_artifacts_safely()
        except BusyProject:
            pass
        console.print("停止请求已保存；若已开始发布则保留现场并暂停，使用 aa2 run 继续完成交付。")
    except AA2Error as exc:
        fail(exc)


@app.command()
def gc(project: Project = Path("."), dry_run: bool = False, shared: bool = False):
    try:
        cfg = configuration(project).load()
        if shared:
            from .shared_cache import SharedCache
            cache = SharedCache(configuration(project))
            if not cache.enabled:
                raise AA2Error("Shared cache is not enabled for this project")
            console.print_json(data=cache.collect(dry_run=dry_run, ttl_seconds=cfg.cleanup.cache_ttl_seconds))
            return
        store = Store(project)
        resources = ResourceManager(store, cfg.cleanup)
        if not dry_run:
            try:
                with file_lock(store.root / "controller.lock", blocking=False):
                    resources.finish_pending()
                    resources.collect_artifacts_safely()
                    result = resources.collect()
            except BusyProject:
                raise AA2Error("控制器正在运行；本次未执行资源删除，请稍后重试") from None
        else:
            result = resources.collect(True)
        console.print_json(data=result)
    except AA2Error as exc:
        fail(exc)


@provider_app.command("use")
def provider_use(name: str, project: Project = Path(".")):
    try:
        check_project_format(project)
        with migration_gate(project.resolve() / ".aa2"):
            config = configuration(project)
            config.resolve_ordinary("clarify", name)
            store = Store(project)  # format is checked before activate changes configuration
            old, new = config.activate(name)
            store.event(None, "provider.changed", {"from": old, "to": new, "reason": "explicit"})
            console.print(f"active_provider = {new}")
    except AA2Error as exc:
        fail(exc)


@app.command()
def doctor(project: Project = Path("."), live: bool = False):
    """检查配置、工具和实际只读执行边界；--live 才调用真实 agent。"""
    try:
        config = configuration(project)
        cfg, store = config.load(), Store(project)
        runner = SandboxRunner(store.root, cfg.sandbox_binary)
        preflight = ToolchainPreflight(config, runner).inspect()
        checks = {"toolchain": preflight, "sandbox": preflight["checks"]["sandbox"],
                  "conda": preflight["checks"]["conda"]["ok"], "providers": {}}
        for name in cfg.providers:
            try:
                effective = config.resolve_ordinary("review", name, config=cfg)
                public_fields = ("provider", "kind", "level", "model", "effort", "native_profile",
                                 "extra_args", "prompt_profile", "fingerprint", "binary")
                checks["providers"][name] = {key: effective[key] for key in public_fields}
            except AA2Error as exc:
                checks["providers"][name] = {"error": str(exc)}
        console.print_json(data=checks)
        if live:
            with file_lock(store.root / "controller.lock", blocking=False):
                if store.current(unfinished=True):
                    raise IncompleteIteration("请先完成当前迭代，再执行 live doctor")
                if not preflight["ok"]:
                    raise AA2Error("Toolchain preflight must pass before live checks")
                run_record = store.admit("doctor://live", cfg.model_dump(mode="json"))
                try:
                    result = asyncio.run(ProviderRouter(config, store, runner).invoke(
                        "review", {"task": "Return approved=true, summary='provider contract verified', findings=[]. Do not execute tools."},
                        ReviewResult, project.resolve(), run_record["id"], "doctor", True))
                    store.update(run_record["id"], status="SUCCEEDED", outcome="DIAGNOSTIC")
                    console.print_json(data=result.model_dump())
                except BaseException:
                    store.update(run_record["id"], status="CANCELLED", outcome="DIAGNOSTIC_FAILED")
                    raise
                finally:
                    resources = ResourceManager(store, cfg.cleanup)
                    resources.release_run(run_record["id"])
                    resources.collect()
        if not preflight["ok"]:
            raise typer.Exit(1)
    except AA2Error as exc:
        fail(exc)


@app.command("prepare-research-source-replacement")
def prepare_research_source_replacement(
        run_id: Annotated[str, typer.Option("--run-id")],
        proposal: Annotated[Path, typer.Option("--proposal")],
        authorization_reference: Annotated[str, typer.Option("--authorization-reference")],
        project: Project = Path(".")):
    """只读生成原需求绑定的来源替换请求，不联网、不改状态。"""
    try:
        from .research_replacement import prepare
        console.print_json(data=prepare(project.resolve(), run_id=run_id, proposal=proposal,
                                       authorization_reference=authorization_reference))
    except AA2Error as exc:
        fail(exc)


@app.command("replace-research-sources")
def replace_research_sources(
        request: Annotated[Path, typer.Option("--request")],
        expected_sha256: Annotated[str, typer.Option("--expected-sha256")],
        confirm_new_sources: Annotated[bool, typer.Option("--confirm-new-sources")] = False,
        project: Project = Path(".")):
    """原子登记已确认的新来源候选；保留旧问题，不批准研究或原型。"""
    try:
        from .research_replacement import submit
        console.print_json(data=submit(project.resolve(), request, expected_sha256,
                                       confirm_new_sources=confirm_new_sources))
    except AA2Error as exc:
        fail(exc)
