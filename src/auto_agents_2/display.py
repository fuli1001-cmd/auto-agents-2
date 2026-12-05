"""Retained step history and a separate live area for active steps."""
from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass

from rich.console import Group
from rich.live import Live
from rich.text import Text

from .interaction import question_for_display, user_text

STAGE_LABELS = {"clarify": "需求澄清", "coverage_review": "需求覆盖审查", "provider_research": "外部服务研究",
                "prototype": "生成界面原型", "design": "架构设计", "plan": "任务规划", "implement": "开发实现",
                "review": "独立审查", "verify": "最终验收", "readme": "更新文档",
                "recovery_diagnosis": "检查问题原因", "decision": "确定下一步"}


def runtime_instructions(project, preview=None, *, runtime_ready=True):
    """Display the delivered environment and preview contract without running commands."""
    lines = ["如何运行项目（Bash）：", f"cd {shlex.quote(str(project))}"]
    if runtime_ready:
        lines.append("source .aa2/runtime.sh")
        if preview:
            lines.append("\n启动已验收的应用预览（示例端口 8000，可自行修改）：")
            if preview.command.cwd != ".":
                lines.append(f"cd {shlex.quote(preview.command.cwd)}")
            lines.append(shlex.join([arg.replace("{port}", "8000") for arg in preview.command.argv]))
            lines.append("启动后访问：http://127.0.0.1:8000" + preview.routes[0])
            lines.append("按 Ctrl+C 停止预览。预览可能使用临时数据；日常运行和数据保存方式请按 README.md 的说明。")
        else:
            lines.append("随后执行 README.md 中的项目启动命令。")
    else:
        lines.append("未找到已准备的环境入口，请按 README.md 的安装与启动说明运行项目。")
    lines.append(f"运行文档：{project / 'README.md'}")
    return "\n".join(lines)


def agent_label(data):
    stage, operation = data["stage"], data.get("operation", "")
    label = STAGE_LABELS.get(stage, "正在处理项目")
    if stage == "implement":
        label = {"dependencies": "修复依赖清单", "checks": "修复检查问题"}.get(data.get("repair_kind"), label)
    for key, value in (("prototype-review", "原型自动审查"), ("reintegration-prototype", "集成后原型审查"),
                       ("recovery/diagnose", "检查问题原因"), ("recovery/patch-review", "局部计划修订审查"),
                       ("recovery/patch/", "修订局部计划"),
                       ("plan-review", "任务规划审查"), ("test-change-review", "复核项目检查")):
        if key in operation:
            label = value
    model = data.get("model") or data.get("display_model") or "模型未知"
    effort = data.get("effort") or data.get("display_effort") or "思考深度未知"
    return f"{label}｜{data.get('level') or '档位未知'} | {model} {effort}"


FAILURE_REASONS = {
    "provider response incomplete (max_output_tokens)": "模型回复过长，未能完整返回",
    "provider 限流或容量不足": "模型服务当前繁忙",
    "provider 连接异常": "与模型服务的连接出现问题",
    "provider 认证或权限异常": "模型服务未能确认登录状态或访问权限",
    "provider 配置或参数异常": "模型服务无法使用当前设置",
    "provider 正在重试或重连": "模型服务重试期间未能完成请求",
    "provider 输入超过 CLI 长度上限": "本次发送的内容过长",
    "provider 会话超过模型上下文容量": "本次对话过长",
    "provider 只读材料挂载超过沙箱参数上限": "本次需要读取的材料过多",
    "provider 所选模型不可用或不受支持": "所选模型当前不可用",
    "保留的原生证据包含命令操作拒绝，具体规则未明": "执行命令的请求被拒绝",
    "保留的原生证据包含工具操作拒绝，具体规则未明": "使用工具的请求被拒绝",
    "checks_failed": "有项目检查未通过",
    "timeout": "等待时间过长",
    "permission": "缺少完成此操作的权限",
    "missing_file": "找不到需要的文件或程序",
}


@dataclass
class Step:
    title: str
    started: float
    output: float | None = None
    done: int = 0
    total: int | None = None

    def line(self, now, outcome=None):
        stamp = time.strftime("%H:%M:%S", time.localtime(self.started))
        prefix = f"[{stamp}] {user_text(self.title)}"
        duration = max(0, int(now - self.started))
        if outcome:
            state = {"success": "完成", "error": "失败", "interrupted": "已暂停",
                     "verified": "检查通过", "unpassed": "复测结束，仍有检查未通过"}.get(outcome, "已结束")
            return f"{prefix}｜{state}｜耗时 {duration} 秒"
        suffix = f"｜已运行 {duration} 秒"
        if self.total is not None:
            suffix += f"｜进度 {self.done}/{self.total}"
        suffix += ("｜尚未收到输出" if self.output is None
                   else f"｜最近输出 {max(0, int(now - self.output))} 秒前")
        if now - (self.output or self.started) >= 300:
            suffix += "｜⚠ 长时间无输出，状态待确认"
        return prefix + suffix


class ProgressDisplay:
    def __init__(self, console, tty):
        self.console, self.tty = console, tty
        self.steps = {}
        self.live = None

    def pause(self):
        if self.live:
            self.live.stop()
            self.live = None

    def message(self, text):
        if not re.match(r"\[\d{2}:\d{2}:\d{2}\]", text):
            text = f"[{time.strftime('%H:%M:%S')}] {text}"
        self.console.print(Text(user_text(text)))

    def start(self, key, label, when, total=None):
        self.steps[key] = Step(label, when, total=total)
        if not self.tty:
            self.message(f"[{time.strftime('%H:%M:%S', time.localtime(when))}] {label}")

    def finish(self, key, when, outcome, reason=None):
        step = self.steps.pop(key, None)
        if step:
            self.message(step.line(when, outcome) + (f"｜{reason}" if reason else ""))

    def event(self, event):
        kind, data, when = event["kind"], event["data"], event["time"]
        key = data.get("attempt", data.get("activity", "agent"))
        if kind == "agent.started":
            self.start(key, agent_label(data), when)
        elif kind == "provider.changed":
            self.message(f"当前 provider：{data['to']}")
        elif kind == "activity.started":
            label = re.sub(r"（[^）]+）(?:｜.*)?$", "", user_text(data["label"]))
            self.start(key, label, when, data.get("total"))
        elif kind in {"agent.output", "activity.output", "activity.progress"}:
            step = self.steps.get(key)
            if step:
                if data.get("last_output") is not None:
                    step.output = data["last_output"]
                step.done = data.get("done", step.done)
                step.total = data.get("total", step.total)
        elif kind in {"agent.finished", "activity.finished"}:
            outcome = data.get("outcome", "success" if data.get("complete") else "error")
            reason = None
            if outcome == "error":
                fallback = ("未取得可用的模型结果，具体原因尚未确认" if kind == "agent.finished"
                            else "操作未能完成，具体原因尚未确认")
                reason = FAILURE_REASONS.get(data.get("diagnostic"), fallback)
            self.finish(key, when, outcome, reason)
        elif kind == "agent.retrying":
            self.message(f"当前步骤暂时未完成，{data['delay']} 秒后自动重试。")
        elif kind == "question.waiting":
            self.message(data["label"])
            if not self.tty:
                prompt, interaction = question_for_display(data["prompt"], data.get("interaction", {}))
                self.message(prompt)
                for option in interaction.get("options", []):
                    self.message(f"{option['key']}. {option['label']}")
                self.message(data["reply_hint"])
        elif kind in {"resources.space_low", "resources.space_unknown"}:
            # Only controller-owned volume labels and numeric measurements belong
            # in the notice; registry paths and probe/native diagnostics do not.
            volumes = []
            for row in data.get("volumes", [])[:4]:
                if (isinstance(row, dict) and isinstance(row.get("name"), str)
                        and re.fullmatch(r"filesystem|host:[A-Z]", row["name"])
                        and type(row.get("free")) is int and row["free"] >= 0):
                    name = "项目文件系统" if row["name"] == "filesystem" else row["name"].removeprefix("host:") + " 盘"
                    volumes.append(f"{name} 剩余 {row['free'] / 1024**3:.2f} GiB")
            minimum = data.get("minimum_free_bytes")
            floor = f"{minimum / 1024**3:.2f} GiB" if type(minimum) is int and minimum >= 0 else "待核验"
            reason = "实际存储空间不足" if kind.endswith("_low") else "暂时无法确认剩余空间"
            details = "；".join(volumes)
            self.message(f"存储空间告警｜{reason}｜{details}｜最低 {floor}"
                         "｜请检查磁盘空间，AA2 会在继续前重新确认。")
        elif kind == "tasks.planned":
            self.message(f"任务计划｜共 {data['total']} 个任务｜已验收 {data['done']}/{data['total']}")
        elif kind == "task.started":
            self.message(f"正在执行第 {data['index']}/{data['total']} 个任务")
        elif kind == "task.integrated":
            self.message(f"任务验收 {data['done']}/{data['total']}")
        elif kind == "task.baseline_refreshed":
            self.message("前面的任务有更新，正在检查当前任务。")
        elif kind == "design_reentry.blocked" and data.get("code") == "CANDIDATE_WORKSPACE_PREPARATION":
            self.message("候选工作区准备暂停，已保存进度。")
        elif kind == "design_reentry.blocked" and data.get("code") == "DESIGN_REENTRY_LEGACY_INVOCATION_CHANGED":
            self.message("架构修订已暂停。启动配置或完整 PATH 与旧授权不符，请核对授权时使用的环境。")
        elif kind == "design_reentry.blocked" and data.get("code") == "DESIGN_REENTRY_SELECTION_CHANGED":
            self.message("架构修订已暂停。无法按授权记录确认当前启动配置或工具。")
        elif kind == "plan.patch_activated":
            self.message("任务计划已更新，将重新检查受影响的任务。")
        elif kind == "replan.completed":
            stage = STAGE_LABELS.get(data["stage"])
            if stage:
                self.message(f"返回「{stage}」继续修订")
        elif kind == "run.updated" and data.get("delivery_phase"):
            self.message("交付｜" + {"ready": "准备交付", "reintegrating": "合并成果并检查", "publishing": "保存项目成果",
                "published": "项目成果已保存", "runtime": "准备运行环境", "repairing_runtime": "修复运行问题",
                "complete": "交付完成"}.get(data["delivery_phase"], "正在处理"))

    def refresh(self, now=None):
        now = time.time() if now is None else now
        if not self.tty:
            return
        # Let Rich wrap long progress rows without losing the activity warning.
        lines = Group(*(Text(s.line(now), overflow="fold") for s in self.steps.values()))
        if not self.steps:
            self.pause()
        elif self.live is None:
            self.live = Live(lines, console=self.console, auto_refresh=False, transient=True,
                             redirect_stdout=False, redirect_stderr=False)
            self.live.start(refresh=True)
        else:
            self.live.update(lines, refresh=True)

    def close(self):
        self.pause()
        for key in list(self.steps):
            self.finish(key, time.time(), "interrupted")
