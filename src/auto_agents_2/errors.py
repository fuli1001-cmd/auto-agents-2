class AA2Error(Exception):
    code = "AA2_ERROR"


class RecoveryStopped(AA2Error):
    """A technical recovery has no verified next action. The iteration is resumable."""
    code = "RECOVERY_STOPPED"

    def __init__(self, reason, *, reason_code="unverified_recovery", evidence_refs=(), retire=(), failure=None):
        self.reason_code = reason_code
        self.evidence_refs = list(evidence_refs)
        self.retire = list(retire)
        self.failure = failure
        super().__init__(reason)


class RecoveryPathExhausted(AA2Error):
    """No useful permitted action remains on these unchanged recovery facts."""
    code = "RECOVERY_PATH_EXHAUSTED"

    def __init__(self, evidence, reason, *, proposal=None):
        self.evidence = evidence
        self.proposal = proposal
        super().__init__(reason)


class PlanRepairStopped(RecoveryPathExhausted):
    code = "PLAN_REPAIR_NO_PROGRESS"
    reason = "任务规划连续两轮没有可核验进展，已保存候选和审查记录。"

    def __init__(self, evidence):
        super().__init__(evidence, self.reason)


class IncompleteIteration(AA2Error):
    code = "ITERATION_INCOMPLETE"


class ConfigurationError(AA2Error):
    code = "CONFIGURATION_ERROR"


class ToolchainUnavailable(AA2Error):
    """A concrete execution prerequisite, not a product defect or a retry permit."""
    code = "TOOLCHAIN_UNAVAILABLE"

    def __init__(self, tool, status, action, report=None):
        self.tool, self.status, self.action, self.report = tool, status, action, report
        super().__init__(f"工具链预检未通过：{tool} ({status})。{action}")

    def record(self):
        return {"tool": self.tool, "status": self.status, "action": self.action}


class EnvironmentCommandError(AA2Error):
    """An observed external environment command failure, never a repair permit."""
    code = "ENVIRONMENT_COMMAND_ERROR"

    def __init__(self, message, *, evidence=None):
        self.evidence = evidence or {}
        super().__init__(message)


class DependencyResolutionError(EnvironmentCommandError):
    """Resolution of declared workspace dependencies failed; diagnosis owns the cause."""
    code = "DEPENDENCY_RESOLUTION_ERROR"


class DependencySolverError(DependencyResolutionError):
    """A recognized external resolver crash, not proof of invalid dependencies."""
    code = "DEPENDENCY_SOLVER_ERROR"


class DocumentAcquisitionTimeout(AA2Error, TimeoutError):
    """An expired controller-owned HTTP document deadline, not an arbitrary timeout."""

    code = "DOCUMENT_ACQUISITION_TIMEOUT"

    def __init__(self, label, timeout, *, source_url):
        from .util import digest
        self.evidence = {"operation": label, "timeout_seconds": timeout,
                         "source_url_hash": digest(source_url)}
        super().__init__(f"{label} timed out after {timeout:g}s; check network connectivity and "
                         "HTTP_PROXY/HTTPS_PROXY in the aa2 process environment")


_HTTP_FAILURE_NAMES = ("HTTPStatusError", "ProxyError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
                      "PoolTimeout", "ConnectError", "ReadError", "WriteError", "CloseError",
                      "LocalProtocolError", "RemoteProtocolError", "UnsupportedProtocol", "DecodingError",
                      "TooManyRedirects", "TimeoutException", "NetworkError", "ProtocolError", "TransportError",
                      "RequestError", "HTTPError")


def _safe_connection_failure(row):
    if (type(row) is not dict or type(row.get("category")) is not str
            or row["category"] not in {"http_status", "proxy", "timeout", "network", "protocol", "http"}
            or type(row.get("error_type")) is not str or row["error_type"] not in _HTTP_FAILURE_NAMES):
        return None
    result = {key: row[key] for key in ("category", "error_type")}
    for key, lower in (("os_errno", -(2**31)), ("ssl_verify_code", 0)):
        value = row.get(key)
        if type(value) is int and lower <= value < 2**31:
            result[key] = value
    if row.get("connection_context_uncertain") is True:
        result["connection_context_uncertain"] = True
    if row.get("connection_scope") in {"origin", "shared_proxy"}:
        result["connection_scope"] = row["connection_scope"]
    if type(row.get("proxy_status")) is int and 100 <= row["proxy_status"] <= 599:
        result["proxy_status"] = row["proxy_status"]
    if type(row.get("attempt")) is int and 0 < row["attempt"] < 2**31:
        result["attempt"] = row["attempt"]
    return result


class _HTTPConnectionFailure:
    """A controller observation bound to the exact exception before pool remapping."""

    __slots__ = ("attempts", "count", "error_id", "numeric", "phase", "uncertain", "scope", "proxy_status")

    def __init__(self, error, phase, numeric, attempts, count, uncertain, scope, proxy_status):
        self.scope, self.proxy_status = scope, proxy_status
        self.error_id, self.phase, self.numeric = id(error), phase, numeric
        self.attempts, self.count, self.uncertain = attempts, count, uncertain


def _http_cause_details(error):
    import ssl

    details = {}
    cause, seen = error, set()
    while isinstance(cause, BaseException) and id(cause) not in seen and len(seen) < 8:
        seen.add(id(cause))
        if isinstance(cause, OSError) and type(cause.errno) is int and -(2**31) <= cause.errno < 2**31:
            details.setdefault("os_errno", cause.errno)
        if isinstance(cause, ssl.SSLCertVerificationError):
            code = getattr(cause, "verify_code", None)
            if type(code) is int and 0 <= code < 2**31:
                details.setdefault("ssl_verify_code", code)
        snapshot = getattr(cause, "_aa2_http_connection_failure", None)
        valid = (isinstance(snapshot, _HTTPConnectionFailure) and snapshot.error_id == id(cause)
                 and type(snapshot.phase) is str and snapshot.phase in {"public_connect", "origin_tls"}
                 and type(snapshot.numeric) is dict and type(snapshot.uncertain) is bool)
        if valid:
            details.setdefault("connection_phase", snapshot.phase)
            if snapshot.scope in {"origin", "shared_proxy"}:
                details.setdefault("connection_scope", snapshot.scope)
            if type(snapshot.proxy_status) is int and 100 <= snapshot.proxy_status <= 599:
                details.setdefault("proxy_status", snapshot.proxy_status)
            for key, lower in (("os_errno", -(2**31)), ("ssl_verify_code", 0)):
                value = snapshot.numeric.get(key)
                if type(value) is int and lower <= value < 2**31:
                    details.setdefault(key, value)
            if type(snapshot.attempts) is tuple and snapshot.attempts:
                details.setdefault("connection_failures", [safe for row in snapshot.attempts[:16]
                                                            if (safe := _safe_connection_failure(row)) is not None])
            if type(snapshot.count) is int and 0 < snapshot.count < 2**31:
                details.setdefault("connection_failure_count", snapshot.count)
                if snapshot.count > len(details.get("connection_failures", [])):
                    details["connection_failures_truncated"] = True
            if snapshot.uncertain is True:
                details["connection_context_uncertain"] = True
        elif cause.__context__ is not None and cause.__context__ is not cause.__cause__:
            # Do not traverse implicit context or treat it as evidence of a
            # particular cause. A cleanup failure may have covered an unknown
            # earlier error; numeric facts alone cannot rule that out.
            details["connection_context_uncertain"] = True
        cause = cause.__cause__  # Explicit causes only, not unrelated implicit context.
    return details


def preserve_http_connection_failure(error, phase, *, attempts=None, attempt_count=None,
                                     scope=None, proxy_status=None):
    """Snapshot finite facts at httpcore's connection trace, before it clears causes."""
    if isinstance(error, Exception) and phase in {"public_connect", "origin_tls"}:
        details = _http_cause_details(error)
        numeric = {key: value for key, value in details.items()
                   if key in {"os_errno", "ssl_verify_code"}}
        rows = details.get("connection_failures", []) if attempts is None else attempts
        # Callers supply only the finite http_failure_details projection. Never
        # keep request/trace arguments or arbitrary exception fields here.
        rows = rows[:16] if type(rows) in (list, tuple) else ()
        rows = tuple(safe for row in rows if (safe := _safe_connection_failure(row)) is not None)
        count = details.get("connection_failure_count", len(rows)) if attempt_count is None else attempt_count
        error._aa2_http_connection_failure = _HTTPConnectionFailure(
            error, phase, numeric, rows, count, details.get("connection_context_uncertain") is True,
            scope or details.get("connection_scope"), proxy_status or details.get("proxy_status"))


def http_failure_details(error):
    """Finite HTTPX types and numeric causes only; never retain arbitrary error text."""
    import httpx

    category = next(label for kind, label in (
        (httpx.HTTPStatusError, "http_status"), (httpx.ProxyError, "proxy"),
        (httpx.TimeoutException, "timeout"), (httpx.NetworkError, "network"),
        (httpx.ProtocolError, "protocol"), (httpx.HTTPError, "http")) if isinstance(error, kind))
    details = {"category": category, "error_type": next(name for name in _HTTP_FAILURE_NAMES if isinstance(error, getattr(httpx, name)))}
    status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
    if type(status) is int and 100 <= status <= 599:
        details["status_code"] = status
    return {**details, **_http_cause_details(error)}


def http_failure_classification(evidence, *, document=False):
    """Shared positive HTTP failure rules; a missing cause never grants recovery."""
    import errno

    status = evidence.get("http_status", evidence.get("proxy_status"))
    if ("ssl_verify_code" in evidence or evidence.get("os_errno") in {errno.EACCES, errno.EPERM}
            or status in {401, 403, 407, 451}):
        return ("security" if "ssl_verify_code" in evidence else "permission"), False
    if evidence.get("connection_context_uncertain") is True:
        return "unknown", False
    if evidence.get("category") == "timeout":
        return "network", True
    if document and evidence.get("category") == "body_limit":
        return "unavailable", False
    if document and status in {404, 410}:
        return "unavailable", True
    if status in {408, 429, 500, 502, 503, 504}:
        return "network", True
    if evidence.get("category") == "network" and evidence.get("os_errno") in {
            errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT, errno.ENETUNREACH,
            errno.EHOSTUNREACH, errno.ENETDOWN, errno.EPIPE}:
        return "network", True
    return "unknown", False


class DocumentBodyLimitExceeded(AA2Error):
    """A bounded transport read could not retain the complete document."""

    def __init__(self, limit, representation, message):
        self.details = {"category": "body_limit", "error_type": type(self).__name__,
                        "limit_bytes": limit, "representation": representation}
        super().__init__(message)


class DocumentAcquisitionUnavailable(AA2Error):
    """An observed document HTTP failure, distinct from resolver/policy/collection errors."""
    code = "DOCUMENT_ACQUISITION_UNAVAILABLE"

    def __init__(self, source_url, error):
        import httpx

        from .util import digest
        details = dict(error.details) if isinstance(error, DocumentBodyLimitExceeded) else http_failure_details(error)
        status = details.pop("status_code", None)
        self.evidence = {"operation": "research_document", "source_origin": str(httpx.URL(source_url).copy_with(
            username="", password="", path="/", query=None, fragment=None)), "source_url_hash": digest(source_url), **details}
        if status is not None:
            self.evidence["http_status"] = status
        if isinstance(error, DocumentBodyLimitExceeded):
            super().__init__(f"Research document exceeds the {details['limit_bytes']} byte acquisition limit")
            return
        suffix = f", HTTP {status}" if status is not None else ""
        super().__init__(f"Research document acquisition failed ({details['category']}, {details['error_type']}{suffix}); "
                         "check the source service and aa2 process network/proxy route")


class ResearchResolverUnavailable(AA2Error):
    """An observed resolver HTTP failure, not a retry or network-policy permit."""
    code = "RESEARCH_RESOLVER_UNAVAILABLE"

    def __init__(self, *, category, error_type, endpoint_origin, endpoint_url_hash, status_code=None, os_errno=None,
                 ssl_verify_code=None, connection_phase=None, connection_failures=None, connection_failure_count=None,
                 connection_context_uncertain=False, connection_failures_truncated=False,
                 connection_scope=None, proxy_status=None):
        self.evidence = {"operation": "research_resolver", "category": category,
                         "error_type": error_type, "endpoint_origin": endpoint_origin,
                         "endpoint_url_hash": endpoint_url_hash}
        if status_code is not None:
            self.evidence["http_status"] = status_code
        for key, value in (("os_errno", os_errno), ("ssl_verify_code", ssl_verify_code)):
            if value is not None:
                self.evidence[key] = value
        if connection_phase in {"public_connect", "origin_tls"}:
            self.evidence["connection_phase"] = connection_phase
        if connection_scope in {"origin", "shared_proxy"}:
            self.evidence["connection_scope"] = connection_scope
        if type(proxy_status) is int and 100 <= proxy_status <= 599:
            self.evidence["proxy_status"] = proxy_status
        if connection_failures:
            self.evidence["connection_failures"] = connection_failures
        if connection_failure_count is not None:
            self.evidence["connection_failure_count"] = connection_failure_count
        if connection_context_uncertain is True:
            self.evidence["connection_context_uncertain"] = True
        if connection_failures_truncated is True:
            self.evidence["connection_failures_truncated"] = True
        status = f", HTTP {status_code}" if status_code is not None else ""
        super().__init__(f"Research HTTPS DNS JSON request failed ({category}, {error_type}{status}); "
                         "check the configured resolver and aa2 process proxy route")


class ResearchDestinationRejected(AA2Error):
    """The public research TCP boundary observed empty or non-public DNS results."""

    code = "RESEARCH_DESTINATION_REJECTED"

    def __init__(self, hostname, *, empty_resolution=False):
        self.evidence = {"operation": "research_connect", "hostname": hostname,
                         "resolution": "empty" if empty_resolution else "non_public"}
        observation = "DNS returned no addresses" if empty_resolution else "DNS included a non-public address"
        super().__init__(f"Research destination {hostname} must resolve exclusively to public addresses; "
                         f"{observation}. Check DNS, possible Fake-IP mapping, or whether the destination "
                         "itself is non-public.")


class ResearchDocumentAuthorizationRequired(ResearchDestinationRejected):
    """A local pre-dispatch document scope gap, never a remote refusal."""
    code = "RESEARCH_DOCUMENT_AUTHORIZATION_REQUIRED"

    def __init__(self, hostname, origin, path, reason):
        self.evidence = {"operation": "research_document_authorization", "hostname": hostname,
                         "resolution": "authorization_required", "scope": {"origin": origin, "path": path},
                         "local_admission_only": True, "target_request_executed": False,
                         "target_connection_dispatched": False,
                         "policy_version": 1, "reason": reason}
        AA2Error.__init__(self, f"Research document needs explicit owner authorization for {origin}{path}")


class ResearchDestinationPolicyRejected(ResearchDestinationRejected):
    """A document-only destination refusal, not a claim that all private IPs are unsafe."""
    def __init__(self, hostname, reason):
        self.evidence = {"operation": "research_document_destination", "hostname": hostname,
                         "resolution": reason}
        AA2Error.__init__(self, f"Research document destination {hostname} was rejected ({reason})")


class ResearchURLRejected(ResearchDestinationRejected):
    """A per-source URL admission refusal, without inventing a DNS observation."""
    def __init__(self, hostname, reason, message):
        self.evidence = {"operation": "research_url_admission", "hostname": hostname, "reason": reason}
        AA2Error.__init__(self, message)


class ResearchSourceExcluded(ResearchDestinationRejected):
    """A preserved source exclusion, not an observation about fresh DNS."""

    def __init__(self, hostname):
        self.evidence = {"operation": "research_source_replacement", "hostname": hostname,
                         "reason": "preserved_source_exclusion"}
        AA2Error.__init__(self, f"Research replacement must not contact excluded source {hostname}")


class RetryableInfrastructureError(AA2Error):
    """An explicitly recognized transient transport/timeout failure, not a manifest defect."""

    code = "RETRYABLE_INFRASTRUCTURE_ERROR"

    def __init__(self, message, *, evidence=None):
        self.evidence = evidence or {}
        super().__init__(message)


class IntegrationConflict(AA2Error):
    """Git reported unmerged paths, rather than an unrelated command failure."""

    code = "INTEGRATION_CONFLICT"


class VerificationPreparationError(AA2Error):
    """The declared command cannot safely collect controller-owned evidence."""

    code = "VERIFICATION_PREPARATION_ERROR"


class PolicyViolation(AA2Error):
    code = "POLICY_VIOLATION"


class ControllerContractError(AA2Error):
    """A controller-owned dispatch or result contract failed before acceptance."""

    code = "CONTROLLER_CONTRACT_ERROR"
    _reasons = {
        "decision_result_type": "自动决策接口返回了错误的结果类型。",
        "writer_registration": "AA2 没有为本阶段登记作者派发入口。",
        "review_registration": "AA2 没有为本阶段登记只读审查派发入口。",
        "read_only_role_registration": "AA2 没有登记当前阶段的只读执行角色。",
        "decision_registration": "AA2 没有为当前恢复操作登记自动决策入口。",
        "diagnosis_access_registration": "AA2 未为恢复诊断提供只读工作区绑定，诊断未启动。",
        "diagnosis_dispatch_registration": "AA2 未登记当前恢复诊断的派发入口，诊断未启动。",
        "task_decision_registration": "AA2 未登记当前任务的只读决策绑定，决策未启动。",
        "generator_output_registration": "AA2 未登记控制器生成器的目标文件，生成未启动。",
        "environment_generator_output_registration": "AA2 无法从当前计划和候选登记环境生成文件，生成未启动。",
        "metadata_correction_registration": "AA2 尚未为当前 provider 登记候选元数据修正入口。",
        "failed_source_reader_registration": "AA2 尚未为启动失败的候选登记只读诊断入口。",
        "native_adapter_plan": "AA2 没有生成内置 provider 派发方案。",
        "native_adapter_policy": "内置 provider 适配器生成的方案与 AA2 声明的执行范围不一致。",
        "verification_output_mapping": "AA2 没有为验证命令的已声明输出建立运行目录映射。",
        "delivery_evidence_validator": "AA2 没有连接交付证据校验器。",
        "completion_browser_identity": "AA2 的交付浏览器校验器未返回有效版本标识。",
        "preview_port_registration": "预览命令需要可核对的端口参数。请在计划中提供 {port} 或一个明确的 --port 数值，浏览器验收尚未启动。",
    }

    def __init__(self, reason_code):
        self.reason_code = reason_code
        super().__init__(self._reasons[reason_code])


class CandidatePathScopeViolation(PolicyViolation):
    """An actual sealed candidate delta crossed its permitted source scope."""


class ReplacementMismatch(PolicyViolation):
    """A replace anchor failed validation before any files were written."""

    def __init__(self, path, index, matches, reason):
        self.details = {"path": path, "change_index": index, "matches": matches, "reason": reason}
        super().__init__(f"Replacement must match exactly once: {path} "
                         f"(change {index + 1}, matches={matches}, reason={reason})")


class PatchRepairBlocked(AA2Error):
    code = "PATCH_REPAIR_BLOCKED"


class PatchRepairExhausted(PatchRepairBlocked):
    """This correction attempt ended; recovery may authorize a new candidate."""


class ProtectedChange(PolicyViolation):
    """A valid candidate requiring independent protected-file authorization."""


class ProviderError(AA2Error):
    code = "PROVIDER_ERROR"

    def __init__(self, message: str, retryable: bool = False, *, evidence=None):
        super().__init__(message)
        self.retryable = retryable
        self.evidence = evidence or {}


class InvalidStructuredResponse(ProviderError):
    code = "INVALID_STRUCTURED_RESPONSE"


class InvalidEvidenceReference(InvalidStructuredResponse):
    """Safe, controller-generated reference diagnostics, never arbitrary model text."""

    def __init__(self, issues, *, omitted=0):
        import json
        self.issues = issues
        super().__init__("Ambiguous material hash; cite an explicit supplied source_ref or material_id "
                         "after checking its source; candidates do not establish factual authority. "
                         + json.dumps({"issues": issues, "omitted": omitted}, ensure_ascii=False))


class PrototypeBrowserError(AA2Error):
    """Controller browser failure with the actual completed steps attached."""

    failure_kind: str | None = None

    def __init__(self, message: str, results: list[dict], *, failure_kind: str | None = None):
        super().__init__(message)
        self.results = results
        if failure_kind is not None:
            self.failure_kind = failure_kind


class PrototypeBrowserStartupError(PrototypeBrowserError):
    """The controller failed to start Chromium before observing any page."""

    failure_kind = "browser_startup"


PROTOTYPE_BROWSER_INTERRUPTED = {
    "browser_startup": "检查用的浏览器未能启动",
    "browser_setup": "检查用的页面未能准备好",
    "browser_navigation": "浏览器未能打开检查页面",
    "browser_capture": "未能保存完整的页面截图",
    "browser_cleanup": "浏览器检查结束后的清理未完成",
    "browser_observation_unconfirmed": "检查未取得足够的结果，具体原因仍需核对",
}


class BusyProject(AA2Error):
    code = "PROJECT_BUSY"


class Waiting(AA2Error):
    code = "WAITING_USER"


class PostCommitError(AA2Error):
    """A durable provider result exists; only reconciliation is permitted."""

    code = "PROVIDER_RESULT_COMMITTED"


class CollectionError(AA2Error):
    code = "EVIDENCE_COLLECTION_FAILED"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or {}
