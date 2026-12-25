"""Bounded descriptions of technical stops and verified repair proposals."""
import re

from .errors import (
    DocumentAcquisitionTimeout,
    DocumentAcquisitionUnavailable,
    InvalidStructuredResponse,
    ProviderError,
    ResearchResolverUnavailable,
    http_failure_classification,
)
from .util import digest, scrub_text

ACTIONS = {
    "clarify": "修订需求", "provider_research": "核对外部服务资料", "prototype": "修订原型",
    "design": "修订架构设计", "plan": "修订任务计划", "plan_patch": "修订任务计划",
    "readme": "更新项目文档", "diagnose": "检查问题原因", "recheck": "重新检查",
    "repair": "修复当前问题", "prototype_recheck": "复核原型", "preview_recheck": "复核应用预览",
}


def _short(value):
    text = " ".join(scrub_text(value).split())
    text = "".join(c for c in text if c.isprintable())
    text = re.sub(r"(?i)\b(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+", "[已隐藏]", text)
    return text if len(text) <= 180 else text[:179] + "…"


def repair_notes(failure, observed, prior, assessment, guards, *, blocked=False, separate=None):
    """Display each issue with its matched method. Several issues can share a strategy."""
    pending = failure.evidence.get("pending", {})
    review_id = pending.get("repair_review")
    proof = guards.get("authority/prototype-reviews/" + (review_id or "")) or {}
    review = proof.get("review") or {}
    findings = {}
    if review_id and digest(review) == review_id:
        findings = {digest([review_id, i]): r["description"] for i, r in enumerate(review["findings"])}
    methods = {r.current_id: r for r in assessment.comparisons} if assessment else {}
    groups = []
    detailed = any((f.get("clause") or "").startswith("clause:") for facts in observed.values() for f in facts)
    for topic, facts in observed.items():
        for fact in facts:
            row = methods.get(fact["id"])
            issue = findings.get(fact["id"]) or fact.get("observation")
            if (not issue or "failure" in fact and "inputs" in fact
                    or fact.get("clause") == "stage:prototype" and detailed):
                continue
            lines = ["问题　" + _short(issue)]
            if row:
                attempt = prior.get(topic, {})
                method = attempt.get("method")
                comparisons = method.get("comparisons", []) if isinstance(method, dict) else []
                old = next((m.get("next_method") for m in comparisons if m.get("current_id") == row.previous_id), None)
                if not old:
                    old = next((m["method"] for m in reversed(attempt.get("methods_tried", []))
                                if m["strategy"] == row.strategy and m["target"] == row.target), row.previous_method)
                lines.append("旧修法　" + _short(old))
                if blocked:
                    from .repair_history import trial_key
                    trials = (separate or {}).get(row.current_id) or {trial_key(topic, assessment.action, row)}
                    owners = {guards.get(key) for key in trials}
                    matches = {m["method"] for m in attempt.get("methods_tried", [])
                               if m["permit"] in owners and m["target"] == row.target and m["strategy"] == row.strategy}
                    for matched in sorted(matches - {old}):
                        lines.append("触发重复检查的历史修法　" + _short(matched))
                lines.append("拟用修法　" + _short(row.next_method))
            groups.append(lines)
    lines = [line for group in groups[:9] for line in group]
    if len(groups) > 9:
        lines.append(f"另有 {len(groups) - 9} 项问题，请查看完整审查记录。")
    return lines


def stop_reason(action, code, trial_block, notes, failure):
    reason = trial_block or {
        "automation_disabled": "自动决策已关闭，当前步骤缺少执行授权。",
        "repeated_stage_reason": "上次返回该阶段后同一问题再次出现，缺少可核验的新修法。",
        "decision_unavailable": "自动决策未给出可核验的执行方案。",
    }.get(code, "没有足够依据继续执行。")
    lines = [f"{ACTIONS.get(action, '技术恢复')}未获执行许可。{reason}"]
    if not notes:
        pending = failure.evidence.get("pending", {})
        issue = pending.get("prototype_failure") or {}
        review = failure.evidence.get("review") or {}
        if pending.get("reason", "").startswith("visual_brief has unknown or duplicate source_refs: "):
            lines.append("界面设计简报使用了无法核对的需求来源。")
        elif issue.get("detail"):
            lines.append("检查结果　" + _short(issue["detail"]))
        elif review.get("summary"):
            lines.append("审查结果　" + _short(review["summary"]))
    return "\n".join([*lines, *notes, "请核对失败记录、补充依据或修复程序，再用原项目续跑。"])


def _network_reason(facts):
    if (facts.get("recording_failure") or facts.get("connection_failures_truncated")
            or facts.get("error_type") == "PoolTimeout"
            or facts.get("proxy_status") in {401, 403, 407, 451}
            or http_failure_classification(facts) != ("network", True)):
        return None
    for item in facts.get("connection_failures", []):
        if http_failure_classification(item) != ("network", True):
            return None
    status = facts.get("http_status", facts.get("proxy_status"))
    if status is not None:
        return f"HTTP {status}" if status in {408, 429, 500, 502, 503, 504} else None
    return "请求超时" if facts.get("category") == "timeout" else "网络连接中断"


def interruption(service, stage, symptom, operation):
    from .display import STAGE_LABELS

    step = STAGE_LABELS.get(stage, ACTIONS.get(stage, "项目检查"))
    return (f"{step}时，{service}可能临时中断（{symptom}）。\n"
            f"进度已保存。选择 y 会{operation}，仍需通过原有检查。选择 n 会暂停，待服务恢复后续跑。")


def external_retry(boundary):
    """Classify controller observations, never words in a model or command message."""
    facts = boundary.requirement.evidence
    code = boundary.reason_code
    if facts.get("authority") == "research_source_observation" or facts.get("recording_failure"):
        return None  # An outstanding refusal owns the original dispatch.
    if (code == DocumentAcquisitionTimeout.code and facts.get("source_url_hash")
            and set(facts) == {"operation", "timeout_seconds", "source_url_hash"}):
        seconds = facts.get("timeout_seconds")
        if type(seconds) in (int, float) and seconds > 0:
            return interruption("外部资料服务", boundary.phase, f"请求在 {seconds:g} 秒后超时", "重新获取同一份资料")
    services = {DocumentAcquisitionUnavailable.code: ("research_document", "外部资料服务", "重新获取同一份资料"),
                ResearchResolverUnavailable.code: ("research_resolver", "域名解析服务", "重新解析同一来源")}
    if code in services:
        operation, service, retry = services[code]
        if facts.get("operation") == operation and (symptom := _network_reason(facts)):
            return interruption(service, boundary.phase, symptom, retry)
    return None


def provider_interruption(error, stage, provider):
    """Only a typed transport failure in a call already eligible for interactive retry."""
    import httpx

    from .errors import http_failure_details

    if (type(error) is not ProviderError or not error.retryable or error.evidence
            or getattr(error, "native_denial_diagnostic", "")):
        return None
    cause = error.__cause__
    if not isinstance(cause, httpx.HTTPError):
        return None
    facts = http_failure_details(cause)
    if "status_code" in facts:
        facts["http_status"] = facts.pop("status_code")
    if symptom := _network_reason(facts):
        return interruption(f"模型服务 {provider}", stage, symptom, "重新请求当前步骤的模型回复")
    return None


def _native_outage(artifacts, rid, refs):
    """A terminal service error can explain a stop. It cannot renew a native launch."""
    from .errors import AA2Error
    from .provider_failure import CODEX_ROUTING_FAILED, CODEX_ROUTING_TIMEOUT, code, routing_terminal

    if not artifacts or not isinstance(refs, list) or len(refs) != 1:
        return None
    try:
        fact = artifacts.json(refs[0])
        from .provider_outage import BLOCKED, blocking_reason
        if (fact.get("run_id") == rid and fact.get("authority") == "provider_failure_observation"
                and fact.get("activity") and (reason := blocking_reason(fact))):
            return BLOCKED[reason] + "。未重新派发，请核对原调用。"
        terminal = routing_terminal(fact) if fact.get("run_id") == rid else None
        if terminal == CODEX_ROUTING_FAILED:
            return "Codex 工作区路由发现失败。原调用记录已保留，尚未授权重试。"
        if terminal == CODEX_ROUTING_TIMEOUT:
            if fact.get("stage") == "review" and re.fullmatch(
                    r"prototype-review(?:/(?:candidate|reassess)/[0-9a-f]{64})?", fact.get("operation", "")):
                return ("原型自动审查遇到 Codex 工作区路由超时。已保留原型与失败记录。"
                        "续跑时将核对是否可以单独发起新的只读审查。")
            return "Codex 工作区路由发现超时，可能是临时的外部服务中断。未能确认可安全重试，已保留原调用。"
        if (fact["authority"] != "provider_failure_observation" or fact["version"] != 1 or fact["run_id"] != rid
                or fact["projection_complete"] is not True or fact["terminal_count"] != 1
                or fact["terminal_failures"] != [fact["last_terminal"]] or fact["terminal_failures_truncated"]
                or fact["tool_error_count"] or fact["error_count"] or "result.denied_actions" in fact["error_sources"]):
            return None
        last = fact["last_terminal"]
        if last.get("denied_actions_present") or last["event"] not in {"turn.failed", "result"}:
            return None
        for value, symptom in (("UNAVAILABLE", "服务不可用"), ("RATE_LIMITED", "请求受到限流")):
            if last["error"]["code"] == code(value):
                return f"模型服务可能临时中断（{symptom}，{value}）。原调用无法安全重放，请核对服务状态和调用记录。"
    except (AA2Error, KeyError, AttributeError, OSError, TypeError, ValueError):
        return None


def prerequisite_reason(error, *, artifacts=None, rid=None):
    from .interaction import prerequisite_detail

    if error.phase == "provider_research" and error.reason_code == "state_conflict":
        from . import codex_research_draft, research_interruption
        if error.requirement.reason in {codex_research_draft.UNVERIFIED, research_interruption.UNVERIFIED,
                                        research_interruption.INCOMPLETE}:
            return error.requirement.reason
    if error.requirement._native_denial_diagnostic:
        return error.requirement._native_denial_diagnostic + "。请先核对原调用及拒绝记录。"
    evidence = error.requirement.evidence
    if error.reason_code in {"prototype_browser_startup_failed", "prototype_browser_observation_failed"}:
        return error.requirement.reason + "请检查浏览器运行环境和保存的检查记录。"
    if error.reason_code == ProviderError.code:
        if detail := _native_outage(artifacts, rid, evidence.get("provider_failures", [])):
            return detail
        return "模型调用未完成，无法确认可安全重试。请检查服务状态、认证和原调用记录。"
    if error.reason_code == InvalidStructuredResponse.code:
        return "模型回复未通过核对。请检查已保存的回复和校验记录。"
    if error.reason_code == "research_acquisition_blocked":
        blocked = [k for k, row in (evidence.get("gap_review") or {}).get("items", {}).items()
                   if row.get("disposition") == "required_now" and re.fullmatch(r"g[0-9]+", k)]
        if blocked:
            return "调研仍缺少当前阶段必需的依据（" + "、".join(blocked[:10]) + "）。已保留报告和逐项补正记录。"
        return "调研仍缺少必要依据，已保留原报告、来源采集记录和待核实事项。"
    if evidence.get("authority") == "external_command_observation":
        return "环境准备操作未完成。请核对命令的退出记录、依赖和权限，未授权重试。"
    if error.reason_code == "REVIEW_MATERIAL_CHANGED":
        return "审查材料与已保存的输入不一致。请核对原始材料和失败调用记录。"
    if error.reason_code.startswith(("DOCUMENT_", "RESEARCH_")):
        status = evidence.get("http_status")
        detail = f"（HTTP {status}）" if type(status) is int else ""
        return f"资料采集未完成{detail}。请核对来源、网络、证书和访问权限。"
    if shown := prerequisite_detail(error.requirement.prompt()):
        return shown
    return f"当前步骤未通过核对（{error.reason_code}）。请用 aa2 status 查看故障记录。"
