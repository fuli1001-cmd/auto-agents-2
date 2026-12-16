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


def external_retry_choices():
    return {**choice_spec(["重试本次请求", "保存进度，暂时退出"], ["retry", "pause"], yes_no=True),
            "pause_on": "n", "external_service_retry": True}


def interactive_question(question):
    """Stored operator prerequisites and obsolete technical grants are never a live retry menu."""
    key = question["key"]
    if key.startswith(("prerequisite/", "provider/")):
        return question["interaction"].get("external_service_retry") is True
    return (key not in {"recovery", "token-budget", "coverage-evidence", "disk-space"}
            and not key.startswith(("recovery-cycle/", "incident/", "round-budget/", "diagnosis/", "grant/",
                                    "recovery/budgets/diagnosis/", "replan-stalled/", "automation/human/",
                                    "evidence-capture/")))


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
    if detail := prerequisite_detail(prompt):
        return detail, interaction
    if prompt.startswith("当前故障：\n") and "恢复需要人工决定：" in prompt:
        return "旧版技术恢复请求已停止，请查看本次运行的故障记录。", interaction
    if "\n需要处理：" in prompt and "\n继续条件：" in prompt:
        return ("有一项准备工作未能完成，项目进度已保存。\n"
                "建议先暂停，查看项目状态或请维护人员检查。处理好后可重新检查。", interaction)
    return prompt, interaction


def prerequisite_detail(prompt):
    """Display only known, bounded controller guidance."""
    if prompt.startswith("当前操作未通过路径、权限或候选完整性核对"):
        return ("AA2 无法确认当前文件和保存的进度一致，已保留进度。\n"
                "请核对源码、权限和候选记录后再检查。")
    if prompt.startswith("模型回复未通过核对，项目进度已保存。"):
        return ("模型回复未通过核对，项目进度已保存。\n"
                "请核对失败记录后再继续。")
    from .provider_failure import NativeProtocolIncompatible, NativeStdoutRejected
    for reason in (NativeStdoutRejected.user_reason, NativeProtocolIncompatible.user_reason):
        if prompt.startswith(reason + "\n需要处理："):
            return reason + "\n请核对该次调用的输出和进程清理记录后再继续。"
    from .completion_dispatch import UNRESOLVED_STDERR
    if prompt.startswith(UNRESOLVED_STDERR + "\n"):
        return (UNRESOLVED_STDERR + "\n请核对该次调用的诊断记录后再重新检查。")
    from .workflow_authority import MIXED_SOURCE_OWNERS
    if prompt.startswith(MIXED_SOURCE_OWNERS + "\n需要处理："):
        return ("审查意见引用了不同来源的条目，无法确认应修订哪份记录。进度和意见已保存。\n"
                "请确认这些条目与当前版本的对应关系后再重新核对。")
    from .errors import PROTOTYPE_BROWSER_INTERRUPTED
    for kind, reason in PROTOTYPE_BROWSER_INTERRUPTED.items():
        if prompt.startswith(reason + "。\n需要处理：查看保存的检查记录，"):
            if kind == "browser_capture":
                reason = "上次原型检查在截图或复核页面状态时中断"
            return (reason + "。\n处理故障后，可用当前检查器重新检查同一份原型。"
                    "如有未解决的权限拒绝，请暂停。")
    from .prototype_research import CHANGED
    if prompt.startswith(CHANGED + "\n需要处理："):
        return (CHANGED + "\n请检查研究验收记录和归档资料是否完整，再重新核对。")
    if "\n需要处理：核对所引用的真实要求及当前阶段" in prompt:
        from .util import scrub_text
        match = re.search(r"(?m)^\[[^\]\n]+; evidence_gap; owner=controller\] ([^\n]+)", prompt)
        detail = user_text(scrub_text(match[1].split(" (evidence: ", 1)[0]))[:240] if match else ""
        return ("原型审查未通过，当前检查无法提供所需证据。\n" + (detail + "\n" if detail else "")
                + "请核对这项要求的验收阶段和可用证据。重新核对不会跳过验收。")
    from .repair_history import PREREQUISITE_REASONS
    for reason in PREREQUISITE_REASONS.values():
        if prompt.startswith(reason + "\n需要处理："):
            detail = prompt.split("\n需要处理：", 1)[1].split("\n继续条件：", 1)[0]
            return (reason + "\n" + user_text(detail))
    return None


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
