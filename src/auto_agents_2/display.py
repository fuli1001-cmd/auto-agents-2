"""Retained step history and a separate live area for active steps."""
from __future__ import annotations

import re
import shlex
import time
from dataclasses import dataclass

from rich.console import Group
from rich.live import Live
from rich.text import Text

from .errors import PROTOTYPE_BROWSER_INTERRUPTED
from .interaction import question_for_display, user_text
from .provider_outage import BLOCKED as PROVIDER_BLOCKS
from .provider_outage import LABELS as OUTAGES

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
    if stage == "provider_research" and operation.startswith("research-interruption/"):
        label = ("按验收阶段核对调研待确认事项" if "/classification/" in operation
                 else "只读整理调研草稿的来源和接口规则")
    if stage == "prototype" and operation.startswith("ui_design/study/"):
        if "/screens/workspace/" in operation:
            label = "核对补充参考截图" if "/more/screens/" in operation else "核对参考截图"
        elif "/refill/workspace/" in operation:
            label = "根据核对结果寻找补充参考"
        elif "/direction/" in operation:
            label = "拟定界面设计方案"
    if stage == "implement":
        label = {"dependencies": "修复依赖清单", "checks": "修复检查问题"}.get(data.get("repair_kind"), label)
    for key, value in (("prototype-review", "原型自动审查"), ("reintegration-prototype", "集成后原型审查"),
                       ("recovery/diagnose", "检查问题原因"), ("recovery/patch-review", "局部计划修订审查"),
                       ("recovery/patch/", "修订局部计划"),
                       ("plan-review", "任务规划审查"), ("test-change-review", "复核项目检查")):
        if key in operation:
            label = value
    if operation.startswith("acceptance/legacy/"):
        part = operation.split("/")[3:4]
        if part:
            label = {"propose": "整理需求验收范围", "check": "复核需求验收范围"}.get(part[0], label)
    model = data.get("model") or data.get("display_model") or "模型未知"
    effort = data.get("effort") or data.get("display_effort") or "思考深度未知"
    return f"{label}｜{data.get('level') or '档位未知'} | {model} {effort}"


FAILURE_REASONS = {
    **{"provider." + code: label for code, label in OUTAGES.items()},
    **{"provider." + code: label for code, label in PROVIDER_BLOCKS.items()},
    "workspace routing discovery failed": "Codex 工作区路由发现失败，未取得模型回复",
    "workspace routing discovery timed out": "Codex 工作区路由发现超时，未取得模型回复",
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
    "invalid_structured_response": "模型回复未通过核对",
    "PROVIDER_STDOUT_UNVERIFIED": "标准输出中有未核实的事件，模型结果未被采纳",
    "unavailable": "本次未能从模型服务取得结果",
    "prototype_route": "需要检查的原型页面找不到或无法确定",
    "prototype_ambiguous_action": "一个检查动作同时找到了多个页面元素",
    "prototype_text_mismatch": "页面显示的文字与检查预期不一致",
    "prototype_ui_mismatch": "页面布局或控件状态与检查预期不一致",
    "prototype_terminal_mismatch": "截图复核时，页面已不再满足刚通过的检查",
    "prototype_terminal_conflict": "同一控件的截图检查要求互相矛盾",
    "prototype_page_error": "原型页面运行时出错",
    **PROTOTYPE_BROWSER_INTERRUPTED,
}

REPLAN_REASONS = {
    **FAILURE_REASONS,
    "prototype_scenario_declaration": "原型说明中的场景声明需要修订",
    "prototype_review_scope": "独立审查发现需要先确认的产品要求",
    "prototype_review_defect": "独立审查发现有页面或交互不符合要求",
    "prototype_review_gap": "独立审查发现有要求缺少实际检查结果",
    "prototype_review_defect_and_gap": "独立审查发现有页面或交互不符合要求，部分要求还缺少检查结果",
    "prototype_user_feedback": "用户提出了原型修改意见",
    "research_source": "部分资料无法核实，需要更换或补充来源",
    "research_operation_checklist": "有些接口的规则清单还没填全或缺少来源",
}

REPLAN_STAGE_REASONS = {
    "clarify": "有需求需要进一步明确或核对",
    "coverage_review": "需要重新核对需求是否已有对应结果",
    "provider_research": "外部服务的资料仍需核实或补充",
    "prototype": "原型或检查结果尚未满足进入下一步的条件",
    "design": "设计方案还需要补充或核对",
    "plan": "当前任务安排需要补充或调整",
    "readme": "项目说明仍需补充或核对",
}


def rollback_reason(data):
    stage = data.get("stage")
    if stage == "prototype" and data.get("scenario_declaration"):
        return user_text(data["scenario_declaration"])
    return REPLAN_REASONS.get(data.get("diagnostic"),
        REPLAN_STAGE_REASONS.get(stage, "当前结果需要修订后再核对"))


def paused_reason(data):
    reason = data.get("pause_reason")
    if reason == "requested_stage_boundary":
        return "已到达指定的停止位置"
    if reason == "requested_stage_boundary_unavailable":
        return "当前进度无法停在指定阶段"
    if reason == "prototype_not_applicable":
        return "这个项目没有需要生成的界面原型"
    if reason == "corrected_design_reentry_preparation_blocked":
        return "修订所需的文件没有准备好"
    if reason == "corrected_design_reentry_blocked":
        return "修订设计前需要先核对原有运行条件"
    if data.get("last_error"):
        return "继续前需要处理已记录的问题"
    if reason:
        return "继续条件尚未满足"
    return "本次暂停的具体原因未记录"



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
                     "verified": "检查通过", "unpassed": "检查未通过"}.get(outcome, "已结束")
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
            if reason is None:
                reason = {"unpassed": "有检查结果未达到要求", "interrupted": "操作中途停止，当前结果待确认"}.get(outcome)
            self.message(step.line(when, outcome) + (f"｜{reason}" if reason else ""))

    def event(self, event):
        kind, data, when = event["kind"], event["data"], event["time"]
        key = data.get("attempt", data.get("activity", "agent"))
        if kind == "agent.started":
            self.start(key, agent_label(data), when)
        elif kind == "review.completion":
            stage = {"prototype": "原型", "research": "研究", "plan": "规划", "metadata": "候选元数据",
                     "coverage_review": "需求覆盖", "allocation": "验收安排", "design": "架构", "test_changes": "受保护修改",
                     "implementation": "实现", "plan_patch": "计划修订", "verify": "最终审查",
                     "preview_contract": "预览比较"}.get(data["stage"], "独立审查")
            action = "沿用" if data["round"] == 0 else "本轮新增"
            if data.get("replayed_round"):
                action = "复核旧回复后新增"
            progress = f"{action} {data['added']} 项"
            if data.get("linked_findings"):
                progress = f"已从封存记录补齐 {data['linked_findings']} 条意见的验收依据，保留原退回结论"
            elif data.get("reused_original"):
                progress = "原答复已通过完整校验，沿用原审查结论"
            elif data.get("full_review"):
                progress = "没有可沿用的核验结果，开始一次完整重审"
            if data.get("scheduled_deferrals"):
                progress = f"按验收计划补齐 {data['scheduled_deferrals']} 项后续核验记录"
            if data.get("resuming_dispositions"):
                progress = "恢复待处置意见的核验"
            if data.get("resuming_visuals"):
                progress = "已核对原回执，恢复视觉补审"
            if data.get("resuming_sources"):
                progress = "已核对原回执，继续检查未完成的原文和后续答复关联"
            if data.get("resuming_research_evidence"):
                progress = "已核对原审查和采集资料，继续核验剩余条款"
            pending = f"，待处置旧意见 {data['pending_findings']} 条" if data.get("pending_findings") else ""
            if visuals := data.get("pending_visuals"):
                names = {"hierarchy": "视觉主次", "density": "信息密度", "plain_language": "用户文案",
                         "consistency": "组件一致性"}
                pending += "，待核验" + "、".join(names[dim] for dim in visuals)
                if "visual_defect_requires_grounded_finding" in visuals.values():
                    pending += "（部分引用条款缺少对应的缺陷记录）"
            if data.get("unresolved_criteria"):
                pending += f"。审查未通过，仍有 {data['unresolved_criteria']} 项不符合要求或缺少证据"
            if data.get("section"):
                label = {"start":"复审准备", "source":"原文行为核对", "module":"分模块审查",
                         "integration":"联合审查"}[data["section"]]
                stage = f"需求{label}"
                if data["section"] == "start":
                    progress = f"复用 {data['reused_count']} 项已核验证据"
            else:
                stage += "补审核验"
            self.message(f"{stage} {data['verified']}/{data['total']} 项，{progress}{pending}。"
                         + (data["stopped"] or ""))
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
                if kind == "agent.finished" and data.get("complete") and data.get("diagnostic") == "provider 正在重试或重连":
                    reason = "模型已返回答复，重连记录尚未通过核对"
            elif outcome == "unpassed":
                reason = FAILURE_REASONS.get(data.get("diagnostic"))
            self.finish(key, when, outcome, reason)
        elif kind == "provider.retry_scheduled":
            reason = OUTAGES.get(data["last_failure"], "模型服务暂时不可用")
            if data.get("unclassified_startup"):
                self.message("本机记录中有一条输入前的未分类启动诊断，已独立核实没有模型答复或工具调用。")
            self.message(f"{STAGE_LABELS.get(data['stage'], '模型调用')}遇到{reason}，已连续出现 {data['same_failures']} 次。"
                         + (f"{data['delay']} 秒后自动重试 {data['number']+1}/{data['automatic_retries_limit']}。"
                            if data["status"] == "retry_wait" else "自动重试已用完，等待确认。"))
        elif kind == "provider.retry_started" and data["manual_retries_used"]:
            self.message(f"已按确认再次请求模型，本次为第 {data['manual_retries_used']} 次人工追加。")
        elif kind == "provider.retry_succeeded":
            self.message("模型服务调用已恢复，继续核验原请求。")
        elif kind == "agent.retrying":
            reason = FAILURE_REASONS.get(data.get("diagnostic"), "刚才未能取得可用结果")
            self.message(f"{reason}，{data['delay']} 秒后自动重试。")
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
            self.message("已暂停｜修订所需的文件没有准备好，进度已保存。")
        elif kind == "design_reentry.blocked" and data.get("code") == "DESIGN_REENTRY_LEGACY_INVOCATION_CHANGED":
            self.message("架构修订已暂停｜当前运行设置与上次获准使用的设置不一致。")
        elif kind == "design_reentry.blocked" and data.get("code") == "DESIGN_REENTRY_SELECTION_CHANGED":
            self.message("架构修订已暂停｜无法确认当前使用的工具和运行设置。")
        elif kind == "plan.patch_activated":
            self.message("任务计划已更新，将重新检查受影响的任务。")
        elif kind in {"prototype.scope_reassessment", "stage.scope_reassessment"}:
            self.message("已找到上次的成果和检查记录，正在按本阶段的要求重新审查。")
        elif kind == "acceptance.response_correction":
            self.message("上次的回复未能通过核对，正在重新获取需求验收范围。")
        elif kind == "research.html_budget_resumed":
            self.message(f"已保留调研报告及已核实的资料。正在按新的正文上限重新采集 {len(data['outcomes'])} 份资料。")
        elif kind == "research.interrupted_draft_sealed":
            self.message("已核对并封存中断前写入的调研草稿。原调用和未核实的诊断记录已保留，编写任务不会重发。")
            if data["diagnostics"]["auth_hint"]:
                self.message("原调用曾提示认证或权限异常，原因未核实。只读补全将禁用网页搜索。")
        elif kind == "research.draft_indexed":
            self.message("已整理草稿的来源清单，仍需核实原文并独立审查。")
        elif kind == "research.local_proposal_recovered":
            self.message("已从本机完成记录核对并保留调研答复，未重发原请求。原始诊断仍保留，答复仍须核验。")
        elif kind == "clarify.review_scope":
            if data.get("global_recheck"):
                self.message(f"全局约定有变化，先核对 {data['changed']} 项改动和 {data['affected']} 项关联要求，"
                             f"其余 {data['global_recheck']} 项也须重新审查。")
            elif data["eligible"]:
                self.message(f"需求复审重点核对 {data['changed']} 项改动和 {data['affected']} 项关联要求，"
                             f"另有 {data['eligible']} 项可复用上次判断，批准前仍须完整核对。")
            elif data["inherited"]:
                self.message(f"已保留原文中的 {data['inherited']} 条验收要求，正在完整审查 {data['total']} 项需求。")
        elif kind == "clarify.contract_transition":
            self.message(f"已保留旧审查的 {data['verified']} 项判断和 {data['concerns']} 条待核意见，"
                         "将直接核对现有草稿的业务需求和验收范围。")
        elif kind in {"clarify.contract_rejected", "clarify.contract_resumed"}:
            action = {
                "revise": "正在合并修订。",
                "advance": "复审确认问题减少，继续修订剩余项。",
                "continue": "继续修订剩余项。",
                "check": "意见条数减少，继续核对尚无解决依据的旧问题。",
                "retarget": "继续修订新发现的遗漏。",
                "focus": "正在针对遗留问题改用局部修法。",
                "restore": "正在对照较好版本，修复新增或复发的问题。",
                "reconcile": "正在比对原始需求与历次答复，排查矛盾或遗漏。",
                "stalled": "自动修订暂时无法继续，已保存审查记录。",
            }.get(data.get("mode"), "自动修订已停止。" if data["stopped"] else "正在合并修订。")
            closed = data.get("previously_blocked_passed", 0)
            message = f"需求复审确认解决了上轮 {closed} 条意见，本轮有" if closed else "需求审查仍有"
            self.message(f"{message} {data['count']} 条阻断意见。{action}")
        elif kind == "clarify.coverage_progress":
            next_mode = {"sweep":"下一版集中排查。", "pause":"修订进度停滞，将暂停。",
                         "incremental":"", "complete":"本轮覆盖审查已通过。"}[data["mode"]]
            self.message(f"需求验收义务｜新增 {data['new']}，解决 {data['resolved']}，重复 {data['repeated']}，"
                         f"重新出现 {data['reopened']}，未核实 {data['unknown']}，待解决 {data['remaining']}。{next_mode}")
        elif kind == "clarify.coverage_rejected":
            self.message("已对照上次的需求修法，正在按新方法修订并复审。"
                         if data.get("new_method") else "需求覆盖审查发现还有条目需要补充或核对，正在修订这份需求草稿。")
        elif kind == "repair.diagnosis":
            self.message("修订后仍有类似问题，正在核对上次的修法和这次的检查结果。")
        elif kind == "research.correcting_citation":
            self.message("已有正文支持报告结论，正在更正引用日期并重新核对报告。")
        elif kind == "recovery.authorized" and data.get("method"):
            if data.get("repair_notes"):
                self.message("本次审查核实了不同的交互依据。以下修法仍需复验。\n" + "\n".join(data["repair_notes"]))
            method = {"change_source": "换用有依据的资料", "correct_interpretation": "修正对要求的理解",
                      "change_rule": "修正处理规则", "change_data_flow": "修正数据传递方式",
                      "repair_environment": "修复运行环境", "change_verification": "调整核对步骤",
                      "complete_response": "补全缺失的回复"}.get(data["method"], "采用新的修法")
            self.message(f"已核对上次失败的原因，将{method}并验证一轮。")
        elif kind == "replan.completed":
            stage = STAGE_LABELS.get(data.get("stage"), "前一阶段")
            self.message(f"返回「{stage}」继续修订｜{rollback_reason(data)}")
        elif kind == "run.updated" and data.get("delivery_phase"):
            self.message("交付｜" + {"ready": "准备交付", "reintegrating": "合并成果并检查", "publishing": "保存项目成果",
                "published": "项目成果已保存", "runtime": "准备运行环境",
                "repairing_runtime": "修复运行问题｜项目未能通过运行检查",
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
