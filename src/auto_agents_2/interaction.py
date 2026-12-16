"""Validated user input; choices and editable prose have distinct contracts."""
from __future__ import annotations

import re
from contextlib import nullcontext

from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.shortcuts import print_formatted_text
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.validation import ValidationError, Validator

from .errors import AA2Error
from .util import digest


def user_text(text: str) -> str:
    return "".join(c for c in text if c in "\n\t" or (ord(c) >= 32 and ord(c) != 127)).strip()


def question_text(text: str) -> str:
    # Strip a legacy requirement prefix, never identifiers inside URLs, branch
    # names, or user-selected model/profile names.
    return re.sub(r"(?m)^R\d+(?:[^\S\r\n]+|[：:][^\S\r\n]*)", "", user_text(text))


def is_prototype_approval(question) -> bool:
    if not isinstance(question, str):
        return question.purpose == "prototype_approval"
    # Compatibility with proposals saved before questions had an explicit purpose.
    return bool(re.search(r"原型|prototype", question, re.I) and
                re.search(r"批准|审批|审阅|审核|通过|approv|review", question, re.I))


def choice_spec(labels: list[str], values: list[str] | None = None, *, yes_no=False) -> dict:
    keys = ["y", "n"] if yes_no else [str(i + 1) for i in range(len(labels))]
    if yes_no and len(labels) != 2:
        raise ValueError("y/n requires two options")
    return {"kind": "choice", "options": [
        {"key": k, "label": user_text(label), "value": value}
        for k, label, value in zip(keys, labels, values if values is not None else labels, strict=True)
    ]}


def question_binding(q):
    return digest([q["run_id"], q["id"], q["key"], q["artifact_hash"], q["prompt"], q["interaction"]])


def validate_answer(answer: str, interaction: dict) -> str:
    if interaction.get("kind") == "choice":
        value = answer.strip()
        keys = [o["key"] for o in interaction["options"]]
        if value not in keys:
            raise AA2Error("请输入 " + "/".join(keys) + " 中的一个选项。")
        return value
    if not answer.strip():
        raise AA2Error("内容不能为空，请继续输入。")
    return answer


class AnswerValidator(Validator):
    def __init__(self, interaction):
        self.interaction = interaction

    def validate(self, document):
        try:
            validate_answer(document.text, self.interaction)
        except AA2Error as exc:
            raise ValidationError(message=str(exc), cursor_position=len(document.text)) from exc


def wrap_prompt(text, columns):
    """PromptSession's multiline prefix does not wrap long lines by itself."""
    lines = []
    for line in text.expandtabs(4).split("\n"):
        row, width = [], 0
        for char in line:
            size = get_cwidth(char)
            if row and width + size > columns:
                lines.append("".join(row))
                row, width = [], 0
            row.append(char)
            width += size
        lines.append("".join(row))
    return "\n".join(lines)


def question_for_display(prompt, interaction):
    """Present recovery choices without rewriting their stored question or answer identity."""
    if [o["key"] for o in interaction.get("options", [])] != ["y", "n"]:
        return prompt, interaction
    if prompt.startswith("当前操作未通过路径、权限或候选完整性核对"):
        return ("AA2 无法确认当前文件和保存的进度一致，已保留进度。\n"
                "建议先暂停，查明问题后再重新检查。", interaction)
    if prompt.startswith("模型回复未通过核对，项目进度已保存。"):
        return ("模型回复未通过核对，项目进度已保存。\n"
                "可以先暂停，待维护人员核对失败记录后再继续。", interaction)
    from .provider_failure import NativeProtocolIncompatible, NativeStdoutRejected
    for reason in (NativeStdoutRejected.user_reason, NativeProtocolIncompatible.user_reason):
        if prompt.startswith(reason + "\n需要处理："):
            return reason + "\n请先暂停，核对该次调用的输出和进程清理记录后再继续。", interaction
    from .completion_dispatch import UNRESOLVED_STDERR
    if prompt.startswith(UNRESOLVED_STDERR + "\n"):
        return (UNRESOLVED_STDERR + "\n请先暂停，核对该次调用的诊断记录后再重新检查。", interaction)
    from .workflow_authority import MIXED_SOURCE_OWNERS
    if prompt.startswith(MIXED_SOURCE_OWNERS + "\n需要处理："):
        return ("审查意见引用了不同来源的条目，无法确认应修订哪份记录。进度和意见已保存。\n"
                "请先暂停，确认这些条目与当前版本的对应关系后再重新核对。", interaction)
    from .errors import PROTOTYPE_BROWSER_INTERRUPTED
    for kind, reason in PROTOTYPE_BROWSER_INTERRUPTED.items():
        if prompt.startswith(reason + "。\n需要处理：查看保存的检查记录，"):
            if kind == "browser_capture":
                reason = "上次原型检查在截图或复核页面状态时中断"
            return (reason + "。\n处理故障后，可用当前检查器重新检查同一份原型。"
                    "如有未解决的权限拒绝，请暂停。", interaction)
    from .prototype_research import CHANGED
    if prompt.startswith(CHANGED + "\n需要处理："):
        return (CHANGED + "\n请先暂停，检查研究验收记录和归档资料是否完整，再重新核对。", interaction)
    if "\n需要处理：核对所引用的真实要求及当前阶段" in prompt:
        from .util import scrub_text
        match = re.search(r"(?m)^\[[^\]\n]+; evidence_gap; owner=controller\] ([^\n]+)", prompt)
        detail = user_text(scrub_text(match[1].split(" (evidence: ", 1)[0]))[:240] if match else ""
        return ("原型审查未通过，当前检查无法提供所需证据。\n" + (detail + "\n" if detail else "")
                + "请先暂停，核对这项要求的验收阶段和可用证据。重新核对不会跳过验收。", interaction)
    from .repair_history import PREREQUISITE_REASONS
    for reason in PREREQUISITE_REASONS.values():
        if prompt.startswith(reason + "\n需要处理："):
            detail = prompt.split("\n需要处理：", 1)[1].split("\n继续条件：", 1)[0]
            return (reason + "\n" + user_text(detail), interaction)
    if not prompt.startswith("当前故障：\n"):
        if "\n需要处理：" in prompt and "\n继续条件：" in prompt:
            return ("有一项准备工作未能完成，项目进度已保存。\n"
                    "建议先暂停，查看项目状态或请维护人员检查。处理好后可重新检查。", interaction)
        return prompt, interaction
    values = dict(re.findall(r"(?m)^(原恢复请求|允许范围|先执行)：([^\n]+)", prompt))
    action = {
        "clarify": "修订需求", "provider_research": "重新核对外部服务",
        "prototype": "修订原型", "design": "修订架构设计",
        "plan": "修订任务计划", "plan_patch": "修订任务计划", "readme": "更新项目文档",
        "diagnose": "检查问题原因", "recheck": "重新检查", "repair": "修复当前问题",
        "prototype_recheck": "重新检查已批准的原型", "preview_recheck": "重新检查应用预览",
    }.get(values.get("先执行"))
    if not action or "恢复需要人工决定：" not in prompt:
        return prompt, interaction
    reason = values.get("原恢复请求", "")
    if values["先执行"] == "provider_research" and reason.startswith("Source-bound correction "):
        reason = "上一轮审查还有资料没有核实，需要补充核对后再审查。"
    elif reason.startswith("visual_brief has unknown or duplicate source_refs: "):
        reason = "界面设计简报使用了无法核对的需求来源。"
    elif reason == "UI clarification requires a source-bound visual_brief":
        reason = "需求里缺少界面设计简报。"
    else:
        reason = "上一轮遇到的问题需要处理，完成后会重新检查。"
    repeated = "上一轮返回这个阶段后，同一个问题仍然存在。" in prompt
    for explanation in ("同一问题已按这套办法试过一轮，需要核对原因或提供新的依据。",
                        "现有检查记录无法支持另一种可验证的修法。",
                        "上次修复仍有问题，尚未确认新的修法或可执行的验证步骤。"):
        if "恢复需要人工决定：" + explanation in prompt:
            reason = explanation
            break
    lines = [f"是否继续一轮，{action}？"]
    scenario = re.search(r"(?m)^原型场景声明：([^\n]+)$", prompt)
    if scenario:
        lines.append(user_text(scenario[1]))
    if repeated:
        lines.append("上一轮处理后，同一个问题仍然存在。")
    if reason:
        lines.append(reason)
    scope = values.get("允许范围")
    if scope and scope != "控制器声明的当前操作":
        lines.append(f"涉及范围为 {scope}。")
    if repeated:
        lines.append("建议暂停，先核对为什么上一轮没有解决问题。")
    elif reason and values["先执行"] == "clarify":
        lines.append("建议继续，让 AA2 修订后重新审查。")
    labels = [f"继续一轮，{action}", "保存进度，暂时退出"]
    options = [{**option, "label": label} for option, label in zip(interaction["options"], labels, strict=True)]
    return "\n".join(lines), {**interaction, "options": options}


async def prompt_answer(session, question: dict) -> str:
    prompt, interaction = question_for_display(question["prompt"], question.get("interaction", {}))
    choice = interaction.get("kind") == "choice"
    message = "\n" + user_text(prompt) + "\n"
    bindings = KeyBindings()
    if choice:
        for option in interaction["options"]:
            message += f"{option['key']}. {option['label']}\n"
        message += "请选择 [" + "/".join(o["key"] for o in interaction["options"]) + "]："
        # Ctrl+D is not EOF or submission for a choice.
        @bindings.add("c-d")
        def ignore(event):
            pass
    else:
        message += "回车换行，Ctrl+D 提交；方向键移动，Backspace/Delete 删除。\n> "

        @bindings.add("c-d")
        def submit(event):
            event.current_buffer.validate_and_handle()

    # A dumb-terminal prompt is printed before prompt_toolkit enters raw mode.
    # Enter it first so an immediate Ctrl+C cannot be swallowed by line discipline.
    output = getattr(session, "output", None)
    if output is not None:
        message = wrap_prompt(message, max(2, output.get_size().columns - 1))
    prompt_input = getattr(session, "input", None)
    with prompt_input.raw_mode() if prompt_input is not None else nullcontext():
        if output is not None:
            # Long static prefixes are clipped vertically by PromptSession's
            # layout. Keep the full question in terminal scrollback instead.
            before, _, message = message.rpartition("\n")
            print_formatted_text(before, output=output)
        return await session.prompt_async(
            message, multiline=not choice, key_bindings=bindings,
            validator=AnswerValidator(interaction), validate_while_typing=False,
            prompt_continuation="  ", enable_history_search=False,
        )
