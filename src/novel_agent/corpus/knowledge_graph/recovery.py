"""Safe provider diagnostics and bounded, checkpointed phase recovery."""
from __future__ import annotations

import os
import re
import threading

from .concurrency import parallel_map
from .models import GraphError


SUMMARIES = {
    "graph_model_timeout": "模型请求超时。",
    "graph_model_connection_failed": "无法连接模型服务。",
    "graph_model_server_error": "模型服务暂时不可用。",
    "graph_model_rate_limited": "模型请求持续受到限流。",
    "graph_model_authentication_failed": "模型服务鉴权失败，请检查 API Key。",
    "graph_model_quota_exceeded": "模型服务额度不足，请检查账户余额或配额。",
    "graph_model_invalid_request": "模型或接口参数不被服务支持，请检查配置。",
    "graph_model_input_limit": "输入超过模型上下文容量。",
    "graph_model_output_limit": "模型输出未完整返回。",
    "graph_model_content_rejected": "供应商拒绝处理此片段，请查看供应商错误码。",
    "graph_structured_output_failed": "模型结果未通过结构校验。",
    "graph_model_request_failed": "模型请求失败，具体原因未知。",
    "graph_request_budget_exhausted": "本轮批次请求预算已用尽。",
}


def safe_identifier(value):
    """Only retain small identifiers, never arbitrary provider messages or bodies."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}", value):
        return None
    if re.search(r"(?:sk-|bearer|secret|token|password)", value, re.I):
        return None
    if any(secret and len(secret) >= 4 and secret in value for key, secret in os.environ.items()
           if any(word in key.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))):
        return None
    return value


def safe_message(value):
    if not isinstance(value, str):
        return None
    for key, secret in os.environ.items():
        if len(secret) >= 4 and any(word in key.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
            value = value.replace(secret, "[已隐藏]")
    value = re.sub(r"(?i)bearer\s+\S+|\S*(?:sk-|secret|password)\S*", "[已隐藏]", value)
    value = re.sub(r"(?i)(api[_-]?key|authorization)\s*[:=]\s*[^\s,;]+", r"\1=[已隐藏]", value)
    return value[:2000]


def classify(error):
    seen, chain = set(), []
    while error is not None and id(error) not in seen:
        if isinstance(error, RequestFailure):
            return error.details
        seen.add(id(error))
        chain.append(error)
        error = error.__cause__ or error.__context__
    for error in chain:
        name = type(error).__name__.lower()
        response = getattr(error, "response", None)
        status = getattr(error, "status_code", None) or getattr(response, "status_code", None)
        status = status if isinstance(status, int) else None
        body = getattr(error, "body", None)
        body = body.get("error", body) if isinstance(body, dict) else {}
        body = body if isinstance(body, dict) else {}
        provider = safe_identifier(body.get("code") or getattr(error, "code", None))
        hint = (provider or "").lower()
        code, fatal, retryable = "graph_model_request_failed", False, True
        if "quota" in hint or "balance" in hint or status == 402:
            code, fatal, retryable = "graph_model_quota_exceeded", True, False
        elif status in (401, 403) or "authentication" in name or "permissiondenied" in name:
            code, fatal, retryable = "graph_model_authentication_failed", True, False
        elif status == 429 or "ratelimit" in name:
            code, fatal = "graph_model_rate_limited", True
        elif isinstance(error, TimeoutError) or "timeout" in name:
            code = "graph_model_timeout"
        elif "connection" in name:
            code = "graph_model_connection_failed"
        elif status is not None and status >= 500:
            code = "graph_model_server_error"
        elif status == 413 or hint in {"context_length_exceeded", "input_length_exceeded"}:
            code = "graph_model_input_limit"
        elif "outputlimit" in name or "lengthfinishreason" in name:
            code = "graph_model_output_limit"
        elif "structuredoutput" in name:
            code = "graph_structured_output_failed"
        elif hint in {"content_filter", "content_policy_violation", "data_inspection_failed", "inappropriate_content"}:
            code, retryable = "graph_model_content_rejected", False
        elif status is not None and 400 <= status < 500:
            code, fatal, retryable = "graph_model_invalid_request", True, False
        # A wrapper without useful metadata must not hide the actual cause.
        if code == "graph_model_request_failed" and error is not chain[-1]:
            continue
        headers = getattr(response, "headers", None) or {}
        return {"code": code, "summary": SUMMARIES[code], "fatal": fatal, "retryable": retryable,
                "exception_type": safe_identifier(type(error).__name__), "http_status": status,
                "provider_code": provider,
                "provider_message": safe_message(body.get("message")),
                "provider_type": safe_identifier(body.get("type")), "parameter": safe_identifier(body.get("param")),
                "request_id": safe_identifier(getattr(error, "request_id", None) or headers.get("x-request-id"))}


class RequestFailure(GraphError):
    def __init__(self, details, unit_id, *, recorded=False):
        super().__init__(details["code"], details["summary"])
        self.details, self.unit_id = details, unit_id
        self.recorded = recorded


class PendingUnits(GraphError):
    def __init__(self):
        super().__init__("graph_units_pending", "其余批次已保存，仍有失败批次待处理。")


class PhaseRecovery:
    def __init__(self, service, job):
        self.service, self.job = service, job
        self.lock = threading.Lock()
        self.outage_units = set()
        self.pending = False

    def failure(self, unit_id, details):
        with self.lock:
            if details["code"] in {"graph_model_connection_failed", "graph_model_server_error"}:
                self.outage_units.add(unit_id)
                if len(self.outage_units) >= 3:
                    details = {**details, "fatal": True}
        self.service.storage.record_failure(self.job, unit_id, details)
        return RequestFailure(details, unit_id)

    def success(self, unit_id):
        self.service.storage.clear_failure(self.job["version"], unit_id)
        with self.lock:
            self.outage_units.clear()

    def barrier(self):
        if self.pending:
            raise PendingUnits()

    def map(self, function, items, workers, *, check=lambda: None, on_error=lambda: None, defer_barrier=False):
        """Only request failures are isolated; coding/storage/cancellation errors stay fatal."""
        items = list(items)
        missing = object()
        errors = {}
        def guarded(entry):
            index, item = entry
            try:
                return function(item)
            except RequestFailure as exc:
                if exc.details["fatal"]:
                    raise
                errors[index] = exc
                return missing
        results = parallel_map(guarded, enumerate(items), workers, check=check, on_error=on_error)
        failed = [i for i, value in enumerate(results) if value is missing]
        retry = [i for i in failed if errors[i].details["retryable"]]
        if retry and not defer_barrier:
            self.service.storage.update_job(self.job["job_id"], recovery_state="supplementing")
            self.service.storage.event(self.job["job_id"], "graph_supplement_started", "warning")
            for i, value in zip(retry, parallel_map(guarded, [(i, items[i]) for i in retry], workers,
                                                     check=check, on_error=on_error)):
                results[i] = value
            self.service.storage.update_job(self.job["job_id"], recovery_state="processing")
        if any(value is missing for value in results):
            if not defer_barrier:
                raise PendingUnits()
            self.pending = True
        return [value for value in results if value is not missing]
