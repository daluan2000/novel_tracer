from __future__ import annotations

import json
import logging
import math
import random
import sqlite3
import threading
import time
import uuid
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from langchain_core.messages import HumanMessage, SystemMessage, convert_to_openai_messages
from langchain_core.utils.function_calling import convert_to_openai_tool

from novel_agent.runtime.config import (ModelConfig, structured_output_retries, graph_request_timeout_seconds,
    graph_request_retries, graph_max_output_tokens, graph_extraction_concurrency,
    graph_rate_limit_retries)
from novel_agent.runtime.structured_output import invoke_structured, StructuredOutputError
from novel_agent.runtime.tracing import model_usage_event
from .extraction import (EXTRACTION_PROMPT, WINDOW_CHARS, SEGMENT_CHARS,
                         assemble, can_split, split_window, validate_batch, windows)
from .concurrency import BuildStopped
from .models import GraphError, GraphOutputLimitError, IndexBatch
from .ontology import PARSER_VERSION, RULE_VERSION, digest, ontology_payload
from .query import GraphReadSession
from .revisions import GraphRevisions
from .storage import GraphStorage, encode, now
from .recovery import PhaseRecovery, RequestFailure, SUMMARIES, classify, safe_message
from .journal import RequestJournal, coverage_summary
from .stages import PHASE_STAGE, IMPACTS, permissions

LOGGER = logging.getLogger(__name__)
ACTIVE = {"queued", "building", "stopping"}
INDEX_TOOL = convert_to_openai_tool(IndexBatch)


def rate_limit_delay(error: BaseException, retry: int) -> float | None:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        response = getattr(error, "response", None)
        if (getattr(error, "status_code", None) == 429
                or getattr(response, "status_code", None) == 429
                or "ratelimit" in type(error).__name__.lower()):
            headers = getattr(response, "headers", None) or getattr(error, "headers", None) or {}
            raw = headers.get("retry-after") or headers.get("Retry-After")
            if raw is not None:
                try:
                    seconds = float(raw)
                except (ValueError, TypeError):
                    try:
                        date = parsedate_to_datetime(raw)
                        if date.tzinfo is None:
                            date = date.replace(tzinfo=timezone.utc)
                        seconds = (date - datetime.now(timezone.utc)).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        seconds = -1
                if math.isfinite(seconds) and seconds >= 0:
                    return seconds
            return min(2 ** retry, 30) + random.uniform(0, 1)
        error = error.__cause__ or error.__context__
    return None


def is_model_timeout(error: BaseException) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower():
            return True
        error = error.__cause__ or error.__context__
    return False


def is_output_limit(error: BaseException) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, GraphOutputLimitError) or "lengthfinishreason" in type(error).__name__.lower():
            return True
        error = error.__cause__ or error.__context__
    return False


def response_output_limited(response) -> bool:
    raw = response.get("raw") if isinstance(response, dict) else response
    metadata = getattr(raw, "response_metadata", None) or {}
    return any(metadata.get(key) in {"length", "max_tokens", "max_output_tokens"}
               for key in ("finish_reason", "stop_reason"))


def source_identity(item):
    return {"source_hash": item.source_hash, "parser": PARSER_VERSION,
            "mapping": digest([(c.chunk_id, c.section_id, c.start_char, c.end_char) for c in item.corpus.document.chunks])}


def model_identity(config):
    parsed = urlsplit(config.base_url or "https://api.openai.com/v1")
    host = parsed.netloc.rsplit("@", 1)[-1].lower()
    safe_url = urlunsplit((parsed.scheme.lower(), host, parsed.path.rstrip("/"), "", ""))
    return {"model_name": config.model_name, "base_url": safe_url,
            "temperature": config.temperature, "thinking_mode": config.thinking_mode}


class KnowledgeGraphService:
    def __init__(self, root: Path, novels, model_factory: Callable | None = None):
        self.storage = GraphStorage(root)
        self.journal = RequestJournal(self.storage)
        self.revisions = GraphRevisions(self.storage)
        self.novels, self.model_factory = novels, model_factory
        self.error_code = None
        self.lock = threading.RLock()
        self.wake, self.shutdown = threading.Event(), threading.Event()
        self.worker = None
        self.running_since: tuple[str, float, float] | None = None
        self.phase_since: tuple[str, str, float] | None = None
        self.abort = threading.Event()
        self.cooldown_lock = threading.Lock()
        self.cooldown_until = 0.0

    def open(self):
        try:
            self.storage.open()
            with self.storage.connect() as db:
                for item in self.novels.list():
                    for row in db.execute("SELECT version,source_identity FROM graph_versions WHERE novel_id=? AND state IN ('published','superseded')", (item.novel_id,)).fetchall():
                        if json.loads(row["source_identity"]) != source_identity(item):
                            db.execute("UPDATE graph_versions SET state='invalid' WHERE version=?", (row["version"],))
                            db.execute("UPDATE graph_novels SET active_version=NULL WHERE active_version=?", (row["version"],))
            self.worker = threading.Thread(target=self._worker, name="novel-graph-builder", daemon=True)
            self.worker.start()
        except (OSError, sqlite3.Error, GraphError) as exc:
            self.error_code = exc.code if isinstance(exc, GraphError) else "graph_storage_unavailable"
            self.storage.close()
            LOGGER.warning("Knowledge graph unavailable: %s", self.error_code)

    def close(self):
        self.shutdown.set()
        self.wake.set()
        # The configured request timeout bounds the wait; never release the process lock
        # while a synchronous model request can still write a checkpoint.
        if self.worker:
            self.worker.join()
        self.storage.close()

    def _available(self):
        if self.error_code:
            raise GraphError(self.error_code, "图谱子系统不可用，原文检索仍可使用。", 503)

    def _config(self):
        try:
            config = ModelConfig.from_env()
            graph_request_timeout_seconds(config.request_timeout_seconds)
            graph_request_retries()
            graph_max_output_tokens()
            graph_extraction_concurrency()
            graph_rate_limit_retries()
            return config
        except (ValueError, RuntimeError) as exc:
            raise GraphError("graph_model_not_configured", "请先配置有效的聊天模型。") from exc

    def _fingerprint(self, item, config):
        return digest({"source": source_identity(item), "model": model_identity(config),
                       "rules": RULE_VERSION, "window_chars": WINDOW_CHARS, "segment_chars": SEGMENT_CHARS,
                       "prompt": EXTRACTION_PROMPT, "ontology": ontology_payload(),
                       "schema": IndexBatch.model_json_schema()})

    def status(self, novel_id):
        item = self.novels.get(novel_id)
        try:
            config = self._config()
        except GraphError:
            config = None
        result = {"available": False, "active_version": None, "error_code": self.error_code,
                  "configured": config is not None, "model_name": config.model_name if config else None,
                  "source_characters": len(item.corpus.document.source.text),
                  "estimated_extraction_units": len(windows(item.corpus)), "job": None,
                  "request_timeout_seconds": graph_request_timeout_seconds(config.request_timeout_seconds) if config else None,
                  "timeout_retries": graph_request_retries() if config else None,
                  "max_output_tokens": graph_max_output_tokens() if config else None,
                  "extraction_concurrency": graph_extraction_concurrency() if config else None,
                  "rate_limit_retries": graph_rate_limit_retries() if config else None,
                  "ontology": ontology_payload()}
        if self.error_code:
            return result
        try:
            # Publication changes active_version and job status together. Hold the
            # publication lock across this composite status read as well.
            with self.lock:
                version = self.storage.active(novel_id)
                result.update(available=version is not None, active_version=version)
                job = self.storage.job(novel_id)
                if job:
                    result["job"] = self.job_payload(job, item, config)
                if version:
                    with self.storage.connect() as db:
                        row = db.execute("SELECT counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()
                        result["revision"] = self.revisions.metadata(db, version)
                        counts = json.loads(row[0])
                        result["counts"] = {key: counts[key] for key in ("entity_count", "relation_count")}
                        result["coverage"] = coverage_summary(counts)
        except sqlite3.Error:
            self.error_code = "graph_storage_unavailable"
            result.update(available=False, error_code=self.error_code)
        return result

    def job_payload(self, job, item=None, config=None):
        version = job["version"]
        with self.storage.connect() as db:
            units = db.execute("SELECT kind,status,COUNT(*) n FROM graph_units WHERE version=? GROUP BY kind,status", (version,)).fetchall()
            counts = {(u["kind"], u["status"]): u["n"] for u in units}
            attempts = db.execute("SELECT unit_id,status,usage_json,elapsed_ms FROM graph_attempts WHERE version=?", (version,)).fetchall()
            model_seconds = {}
            usage = {"request_count": len(attempts), "reported_input_tokens": 0, "reported_output_tokens": 0,
                     "unknown_request_count": 0, "failed_request_count": 0}
            for a in attempts:
                phase = "extracting"
                model_seconds[phase] = model_seconds.get(phase, 0) + (a["elapsed_ms"] or 0) / 1000
                u = json.loads(a["usage_json"]) if a["usage_json"] else {}
                usage["reported_input_tokens"] += u.get("input_tokens") or 0
                usage["reported_output_tokens"] += u.get("output_tokens") or 0
                usage["unknown_request_count"] += int(u.get("input_tokens") is None or u.get("output_tokens") is None)
                usage["failed_request_count"] += int(a["status"] in {"failed", "interrupted"})
            version_row = db.execute("SELECT fingerprint,counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()
            totals = json.loads(version_row["counts_json"])
            events = [dict(e) for e in db.execute("SELECT code,level,created_at FROM graph_events WHERE job_id=? ORDER BY event_id DESC LIMIT 50", (job["job_id"],))]
            failed_units = db.execute("SELECT COUNT(*) FROM graph_unit_recovery WHERE version=? AND failed=1", (version,)).fetchone()[0]
            failed_by_phase = {row[0]: row[1] for row in db.execute("SELECT phase,COUNT(*) FROM graph_unit_recovery WHERE version=? AND failed=1 GROUP BY phase", (version,))}
            latest_failure = db.execute("SELECT error_json FROM graph_unit_recovery WHERE version=? AND failed=1 ORDER BY updated_at DESC LIMIT 1", (version,)).fetchone()
            interruptions = db.execute("SELECT COUNT(*) FROM graph_events WHERE job_id=? AND (code IN ('service_interrupted','graph_stop_requested') OR (level='error' AND code!='graph_unit_deferred' AND code NOT LIKE 'graph_processing_failure:%'))", (job["job_id"],)).fetchone()[0]
        extraction = {"completed": counts.get(("extract", "completed"), 0),
                      "total": sum(n for (_, state), n in counts.items() if state != "split"),
                      "cached": counts.get(("extract", "extracted"), 0),
                      "failed": failed_by_phase.get("extracting", 0),
                      "skipped": counts.get(("extract", "skipped"), 0)}
        extraction["pending"] = max(0, extraction["total"] - sum(extraction[key] for key in ("completed", "failed", "skipped")))
        elapsed = job["elapsed_seconds"]
        clock = self.running_since
        if clock and clock[0] == job["job_id"]:
            elapsed = clock[2] + time.monotonic() - clock[1]
        phase_seconds = self.storage.phase_times(job["job_id"])
        phase_clock = self.phase_since
        if phase_clock and phase_clock[0] == job["job_id"]:
            phase_seconds[phase_clock[1]] = phase_seconds.get(phase_clock[1], 0) + time.monotonic() - phase_clock[2]
        return {"job_id": job["job_id"], "graph_version": version, "status": job["status"], "phase": job["phase"],
                "stop_requested": bool(job["stop_requested"]), "extraction": extraction,
                "entity_count": totals.get("entity_count", 0),
                "relation_count": totals.get("relation_count", 0), "usage": usage,
                "elapsed_seconds": elapsed, "error_code": job["error_code"], "events": events,
                "phase_elapsed_seconds": phase_seconds, "phase_model_seconds": model_seconds,
                "coverage": coverage_summary(totals),
                "novel_id": job["novel_id"], "failed_unit_count": failed_units,
                "recovery_state": job.get("recovery_state", "processing"),
                "latest_error": json.loads(latest_failure[0]) if latest_failure else None,
                "interruption_count": interruptions,
                "can_resume": bool(job["status"] in {"failed", "stopped"} and config and item
                                   and version_row["fingerprint"] == self._fingerprint(item, config))}

    def build(self, novel_id, mode="start", job_id=None):
        self._available()
        item = self.novels.get(novel_id)
        config = self._config()
        fingerprint = self._fingerprint(item, config)
        with self.lock:
            current = self.storage.job(novel_id)
            if current and current["status"] in ACTIVE:
                if mode == "resume" and job_id != current["job_id"]:
                    raise GraphError("graph_job_conflict", "已有其他构建任务。")
                return self.job_payload(current, item, config), 202
            with self.storage.connect() as db:
                if mode == "resume":
                    current = self.storage.job(novel_id, job_id)
                    if not current:
                        raise GraphError("graph_object_not_found", "构建任务不存在。", 404)
                    row = db.execute("SELECT fingerprint FROM graph_versions WHERE version=?", (current["version"],)).fetchone()
                    if current["status"] not in {"failed", "stopped"}:
                        raise GraphError("graph_job_conflict", "该任务无法继续。")
                    if row[0] != fingerprint:
                        raise GraphError("graph_fingerprint_changed", "正文或模型配置已变化，请重建。")
                    db.execute("UPDATE graph_jobs SET status='queued',stop_requested=0,error_code=NULL,recovery_cycle=recovery_cycle+1,recovery_state='processing',updated_at=? WHERE job_id=?", (now(), current["job_id"]))
                else:
                    active = self.storage.active(novel_id)
                    if mode == "start" and active:
                        row = db.execute("SELECT fingerprint,counts_json FROM graph_versions WHERE version=?", (active,)).fetchone()
                        if row[0] == fingerprint:
                            return {"cache_hit": True, "graph_version": active, "status": "completed", "coverage": coverage_summary(json.loads(row[1]))}, 200
                    if mode == "start" and current and current["status"] in {"failed", "stopped"}:
                        raise GraphError("graph_resume_required", "存在未完成任务，请选择继续或重建。")
                    version, job_id = uuid.uuid4().hex, uuid.uuid4().hex
                    db.execute("INSERT INTO graph_versions(version,novel_id,state,fingerprint,source_identity,model_identity,created_at) VALUES(?,?,?,?,?,?,?)", (version, novel_id, "staging", fingerprint, encode(source_identity(item)), encode(model_identity(config)), now()))
                    db.execute("INSERT INTO graph_jobs(job_id,novel_id,version,status,created_at,updated_at) VALUES(?,?,?,?,?,?)", (job_id, novel_id, version, "queued", now(), now()))
                    for i, w in enumerate(windows(item.corpus)):
                        db.execute("INSERT INTO graph_units VALUES(?,?,?,?,?,?,?)", (version, w.unit_id, "extract", i, digest(w.payload(item.corpus)), "pending", "{}"))
                self.revisions.capture_build(db, novel_id, current["version"] if mode == "resume" else version)
            job = self.storage.job(novel_id, job_id if mode != "resume" else current["job_id"])
            response = self.job_payload(job, item, config)
            self.wake.set()
            return response, 202

    def stop(self, novel_id, job_id):
        self._available()
        self.novels.get(novel_id)
        with self.lock:
            job = self.storage.job(novel_id, job_id)
            if not job:
                raise GraphError("graph_object_not_found", "构建任务不存在。", 404)
            if job["status"] in ACTIVE and not job["stop_requested"]:
                self.storage.update_job(job_id, stop_requested=1, status="stopped" if job["status"] == "queued" else "stopping")
                self.storage.event(job_id, "graph_stop_requested")
            return self.job_payload(self.storage.job(novel_id, job_id))

    def reader(self, novel_id, version=None, current_only=True):
        self._available()
        item = self.novels.get(novel_id)
        active = self.storage.active(novel_id)
        if not active:
            raise GraphError("graph_not_ready", "请先构建知识图谱。")
        if version is not None and current_only and version != active:
            raise GraphError("graph_version_changed", "图谱已更新，请刷新。")
        return GraphReadSession(self.storage, item.corpus, novel_id, version or active)

    def capture(self, novel_id):
        try:
            return self.reader(novel_id)
        except (GraphError, sqlite3.Error):
            return None

    def history(self, novel_id, offset=0, limit=20):
        self._available()
        with self.lock:
            return self.revisions.history(novel_id, source_identity(self.novels.get(novel_id)), offset, limit)

    def merge_entities(self, novel_id, body, *, preview=False):
        self._available()
        with self.lock:
            return self.revisions.merge(novel_id, body, source_identity(self.novels.get(novel_id)), preview=preview)

    def restore_revision(self, novel_id, expected, target):
        self._available()
        with self.lock:
            return self.revisions.restore(novel_id, expected, target, source_identity(self.novels.get(novel_id)))

    def manual_corrections(self, novel_id, version):
        with self.lock:
            self.reader(novel_id, version)
            return self.revisions.corrections(novel_id, version)

    def failures(self, novel_id, job_id, offset=0, limit=20, include_skipped=False, phase=None):
        self._available()
        self.novels.get(novel_id)
        job = self.storage.job(novel_id, job_id)
        if job is None:
            raise GraphError("graph_object_not_found", "构建任务不存在。", 404)
        result = self.storage.failures(job["version"], offset, limit, include_skipped, phase)
        corpus = self.novels.get(novel_id).corpus
        sections = {section.section_id: section.title for section in corpus.document.sections}
        for item in result["items"]:
            item.update(self._unit_permissions(novel_id, job, item["unit_id"]))
            if item["location"] is None and item["unit_id"].startswith("extract:"):
                root_id = ":".join(item["unit_id"].split(":")[:3])
                root = next((w for w in windows(corpus) if w.unit_id == root_id), None)
                if root:
                    item["location"] = {"chunk_id": root.chunk_id, "section_id": corpus.get_chunk(root.chunk_id).section_id,
                                        "start_char": root.start, "end_char": root.end}
            if item["location"]:
                item["location"]["section_title"] = sections.get(item["location"].get("section_id"))
        return result

    def events(self, novel_id, job_id, **filters):
        self._available()
        self.novels.get(novel_id)
        return self.journal.events(novel_id, job_id, **filters)

    def _unit_permissions(self, novel_id, job, unit_id):
        with self.storage.connect() as db:
            result = permissions(db, novel_id, job["job_id"], job["version"], unit_id)
        if result["can_skip"] or result["can_undo"]:
            try:
                self._skip_context(novel_id, job["version"], unit_id)
            except GraphError as exc:
                result.update(can_skip=False, can_undo=False, skip_blocked_reason=str(exc), undo_blocked_reason=str(exc))
        return result

    def _skip_context(self, novel_id, version, unit_id):
        _, location = self._request_window(novel_id, version, unit_id)
        return {**location, "phase": "extracting", "impact_summary": IMPACTS["extracting"]}

    def request_builds(self, novel_id, offset=0, limit=20):
        self._available()
        self.novels.get(novel_id)
        return self.journal.builds(novel_id, offset, limit)

    def requests(self, novel_id, **filters):
        self._available()
        self.novels.get(novel_id)
        return self.journal.requests(novel_id, **filters)

    def _request_window(self, novel_id, version, unit_id):
        item = self.novels.get(novel_id)
        with self.storage.connect() as db:
            row = db.execute("SELECT source_identity FROM graph_versions WHERE novel_id=? AND version=?", (novel_id, version)).fetchone()
        if not row or json.loads(row[0]) != source_identity(item):
            raise GraphError("graph_request_content_unavailable", "原文或位置映射已变化，无法还原此请求。")
        parts = unit_id.split(":")
        root_id = ":".join(parts[:3])
        window = next((w for w in windows(item.corpus) if w.unit_id == root_id), None)
        if window is None:
            raise GraphError("graph_request_content_unavailable", "无法定位此抽取批次。")
        for suffix in parts[3:]:
            parent = self.storage.unit(version, window.unit_id)
            if suffix not in {"a", "b"} or not parent or parent["status"] != "split":
                raise GraphError("graph_request_content_unavailable", "拆分检查点不可用，无法还原此请求。")
            window = split_window(window)[0 if suffix == "a" else 1]
        unit = self.storage.unit(version, unit_id)
        if unit is None or digest(window.payload(item.corpus)) != unit["input_hash"]:
            raise GraphError("graph_request_content_unavailable", "原文与检查点哈希不匹配。")
        chunk = item.corpus.get_chunk(window.chunk_id)
        section = next(s for s in item.corpus.document.sections if s.section_id == chunk.section_id)
        location = {"unit_id": unit_id, "input_hash": unit["input_hash"], "chunk_id": window.chunk_id,
                    "section_id": chunk.section_id, "section_title": section.title, "start_char": window.start, "end_char": window.end}
        return window, location

    def request_detail(self, novel_id, attempt_id):
        self._available()
        self.novels.get(novel_id)
        detail = self.journal.detail(novel_id, attempt_id)
        attempt = detail["attempt"]
        job = self.storage.job(novel_id, attempt["job_id"])
        detail.update(self._unit_permissions(novel_id, job, attempt["unit_id"]), location=None)
        if attempt["unit_id"].startswith("extract:"):
            try:
                window, location = self._request_window(novel_id, attempt["graph_version"], attempt["unit_id"])
                detail["location"] = location
                detail["core_text"] = self.novels.get(novel_id).corpus.document.source.text[window.start:window.end]
                if detail["request"] is None:
                    with self.storage.connect() as db:
                        model = json.loads(db.execute("SELECT model_identity FROM graph_versions WHERE version=?", (attempt["graph_version"],)).fetchone()[0])
                    detail["request"] = {"model": model["model_name"], "messages": [
                        {"role": "system", "content": EXTRACTION_PROMPT},
                        {"role": "user", "content": encode(window.payload(self.novels.get(novel_id).corpus))}],
                        "tools": [INDEX_TOOL]}
                    detail["content_origin"] = "reconstructed"
                    detail["reconstruction_limits"] = ["原文及位置已通过检查点哈希验证；提示词为当前标准模板。", "当时实际抽取格式、生成参数、工具选择和重试纠错消息未保存。"]
            except GraphError as exc:
                detail["can_skip"] = detail["can_undo"] = False
                detail["skip_blocked_reason"] = detail["undo_blocked_reason"] = str(exc)
                detail["reconstruction_limits"] = [str(exc)]
        elif detail["request"] is None:
            detail["reconstruction_limits"] = ["此历史请求未保存内容，无法可靠还原。"]
        return detail

    def skip_units(self, novel_id, job_id, body, *, preview=False, undo=False):
        self._available()
        with self.lock:
            with self.storage.connect() as db:
                self.journal._editable(db, novel_id, job_id, body.graph_version)
            locations = {uid: self._skip_context(novel_id, body.graph_version, uid) for uid in dict.fromkeys(body.unit_ids)}
            result = self.journal.decisions(novel_id, job_id, body.graph_version, locations,
                                            action="undo" if undo else "skip", reason=body.reason, preview=preview)
            if preview:
                return result
            # Deliberately do not enqueue model work here.
            try:
                config = self._config()
            except GraphError:
                config = None
            return {"coverage": result, "job": self.job_payload(self.storage.job(novel_id, job_id), self.novels.get(novel_id), config)}

    def coverage(self, novel_id, version=None, offset=0, limit=20):
        self._available()
        self.novels.get(novel_id)
        version = version or self.storage.active(novel_id)
        with self.storage.connect() as db:
            if not db.execute("SELECT 1 FROM graph_versions WHERE novel_id=? AND version=?", (novel_id, version)).fetchone():
                raise GraphError("graph_object_not_found", "图谱版本不存在。", 404)
        return self.storage.coverage(version, offset, limit)

    def skip_correction(self, novel_id, version, correction_id):
        self._available()
        with self.lock:
            return self.revisions.skip(novel_id, version, correction_id, source_identity(self.novels.get(novel_id)))

    def _check_stop(self, job):
        latest = self.storage.job(job["novel_id"], job["job_id"])
        if self.shutdown.is_set() or self.abort.is_set() or latest["stop_requested"]:
            raise BuildStopped()

    def _wait_for_retry(self, job, seconds):
        deadline = time.monotonic() + seconds
        while True:
            self._check_stop(job)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self.shutdown.wait(min(remaining, 0.1)):
                raise BuildStopped()

    def _wait_for_cooldown(self, job):
        while True:
            self._check_stop(job)
            with self.cooldown_lock:
                remaining = self.cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            self._wait_for_retry(job, remaining)

    def _finish_phase(self):
        with self.lock:
            clock = self.phase_since
            if clock:
                self.storage.add_phase_time(clock[0], clock[1], time.monotonic() - clock[2])
                self.phase_since = None

    def _set_phase(self, job, phase):
        with self.lock:
            self._finish_phase()
            self.storage.advance_stage(job["job_id"], PHASE_STAGE[phase], phase)
            job["phase"] = phase
            self.phase_since = (job["job_id"], phase, time.monotonic())

    def _invoke(self, job, runnable, unit_id, payload, location):
        self._check_stop(job)
        service = self
        retries = graph_request_retries()
        recovery = self.recovery
        last_attempt = None
        class TrackedRunnable:
            def invoke(self, messages):
                nonlocal last_attempt
                timeout_attempts, rate_attempts, transient_attempts = 0, 0, 0
                while True:
                    service._check_stop(job)
                    service._wait_for_cooldown(job)
                    blocked = service.storage.prepare_request(job, unit_id, location)
                    if blocked:
                        recorded = blocked.pop("recorded", False)
                        raise RequestFailure(blocked, unit_id, recorded=recorded)
                    attempt = uuid.uuid4().hex
                    last_attempt = attempt
                    service.storage.start_attempt(attempt, job["version"], unit_id)
                    service.journal.start(attempt, {"model": job["model_snapshot"]["model_name"],
                        "messages": convert_to_openai_messages(messages), "tools": [INDEX_TOOL],
                        "tool_choice": {"type": "function", "function": {"name": IndexBatch.__name__}},
                        "parameters": job["model_snapshot"]["parameters"], "schema_name": IndexBatch.__name__})
                    started = time.monotonic()
                    try:
                        response = runnable.invoke(messages)
                    except Exception as exc:
                        timed_out = is_model_timeout(exc)
                        delay = rate_limit_delay(exc, rate_attempts)
                        details = classify(exc)
                        service.storage.finish_attempt(attempt, (time.monotonic() - started) * 1000,
                            error_code=details["code"], details=details)
                        service._check_stop(job)
                        if delay is not None and details["code"] == "graph_model_rate_limited":
                            with service.cooldown_lock:
                                service.cooldown_until = max(service.cooldown_until, time.monotonic() + delay)
                            if rate_attempts >= graph_rate_limit_retries():
                                raise RequestFailure(details, unit_id) from exc
                            rate_attempts += 1
                            service.storage.event(job["job_id"], "graph_model_rate_limit_retry", "warning")
                            continue
                        if is_output_limit(exc):
                            raise GraphOutputLimitError() from exc
                        if details["code"] in {"graph_model_connection_failed", "graph_model_server_error"} and transient_attempts < 2:
                            service.storage.event(job["job_id"], "graph_model_transient_retry", "warning", {"unit_id": unit_id, **details})
                            service._wait_for_retry(job, 2 ** transient_attempts + random.uniform(0, 1))
                            transient_attempts += 1
                            continue
                        if not timed_out or timeout_attempts >= retries:
                            raise RequestFailure(details, unit_id) from exc
                        service.storage.event(job["job_id"], "graph_model_timeout_retry", "warning")
                        service._wait_for_retry(job, min(2 ** timeout_attempts, 4))
                        timeout_attempts += 1
                        continue
                    model_elapsed = time.monotonic() - started
                    service.journal.response(attempt, response)
                    usage = model_usage_event(response, "graph_" + job["phase"], model_elapsed)
                    limited = response_output_limited(response)
                    service.storage.finish_attempt(attempt, model_elapsed * 1000, usage=usage,
                        error_code="graph_model_output_limit" if limited else None)
                    if limited:
                        raise GraphOutputLimitError()
                    return response
        def diagnostic(data):
            details = {"unit_id": unit_id, "schema": IndexBatch.__name__, "failure_reason": data["failure_reason"],
                       "structured_attempt": data["attempt"]}
            self.storage.event(job["job_id"], data["diagnostic_code"], "warning", details)
            if last_attempt and data["diagnostic_code"] in {"structured_output_retry", "structured_output_failed"}:
                code = "graph_structured_output_failed"
                self.storage.annotate_attempt_failure(last_attempt, {**details, "code": code, "summary": SUMMARIES[code]})
            LOGGER.warning("Graph structured output job=%s unit=%s schema=%s attempt=%s reason=%s fields=%s",
                job["job_id"], unit_id, IndexBatch.__name__, data["attempt"], data["failure_reason"],
                data.get("validation_issues", []))
        # Format-only guidance does not invalidate completed semantic checkpoints.
        try:
            value = invoke_structured(TrackedRunnable(), [SystemMessage(content=EXTRACTION_PROMPT), HumanMessage(content=encode(payload))], IndexBatch,
                source_node="graph_" + job["phase"], retries=structured_output_retries(),
                on_diagnostic=diagnostic, sleeper=lambda seconds: self._wait_for_retry(job, seconds)).value
        except (RequestFailure, StructuredOutputError, GraphOutputLimitError) as exc:
            if isinstance(exc, RequestFailure) and exc.recorded:
                raise
            raise recovery.failure(unit_id, classify(exc)) from exc
        recovery.success(unit_id)
        return value

    def _run(self, job):
        self.abort.clear()
        with self.cooldown_lock:
            self.cooldown_until = 0.0
        try:
            self._run_job(job)
        finally:
            self._finish_phase()

    def _run_job(self, job):
        started = time.monotonic()
        item = self.novels.get(job["novel_id"])
        corpus = item.corpus
        config = self._config()
        self.recovery = PhaseRecovery(self, job)
        with self.storage.connect() as db:
            expected = db.execute("SELECT fingerprint FROM graph_versions WHERE version=?", (job["version"],)).fetchone()[0]
        if expected != self._fingerprint(item, config):
            raise GraphError("graph_fingerprint_changed", "配置已变化，请重建。")
        graph_config = replace(config, request_timeout_seconds=graph_request_timeout_seconds(config.request_timeout_seconds))
        job["model_snapshot"] = {"model_name": graph_config.model_name, "parameters": {
            "temperature": graph_config.temperature, "max_output_tokens": graph_max_output_tokens(),
            "thinking_mode": graph_config.thinking_mode, "timeout_seconds": graph_config.request_timeout_seconds}}
        local = threading.local()

        def get_extractor():
            if not hasattr(local, "extractor"):
                model = self.model_factory() if self.model_factory else graph_config.create_model(
                    max_retries=0, max_tokens=graph_max_output_tokens())
                local.extractor = model.with_structured_output(IndexBatch, method="function_calling", include_raw=True)
            return local.extractor

        def extract(entry):
            sequence, window = entry
            self._check_stop(job)
            unit_id = window.unit_id
            saved = self.storage.unit(job["version"], unit_id)
            if saved and saved["status"] == "skipped":
                return []
            if saved and saved["status"] == "completed":
                return [saved["result"]]
            if saved and saved["status"] == "split":
                return extract_children(sequence, window)

            payload = window.payload(corpus)
            input_hash = digest(payload)
            if saved and saved["input_hash"] != input_hash:
                raise GraphError("graph_checkpoint_invalid", "抽取批次与原文不匹配。")
            if not saved:
                self.storage.save_unit(job["version"], unit_id, "extract", sequence, input_hash, {}, "pending")
            if saved and saved["status"] == "extracted":
                try:
                    batch = IndexBatch.model_validate(saved["result"])
                except ValueError as exc:
                    raise GraphError("graph_checkpoint_invalid", "已缓存的抽取结果格式不匹配。") from exc
            else:
                try:
                    batch = self._invoke(job, get_extractor(), unit_id, payload,
                        location={"chunk_id": window.chunk_id, "start_char": window.start, "end_char": window.end,
                                  "section_id": corpus.get_chunk(window.chunk_id).section_id})
                except RequestFailure as exc:
                    if exc.code not in {"graph_model_input_limit", "graph_model_output_limit"} or not can_split(window):
                        raise
                    children = split_window(window)
                    self.storage.split_unit(job["version"], unit_id,
                        [(child.unit_id, digest(child.payload(corpus))) for child in children], sequence)
                    self.storage.event(job["job_id"],
                        "graph_extraction_input_split" if exc.code == "graph_model_input_limit" else "graph_extraction_output_split",
                        "warning")
                    return extract_children(sequence, window)
                self.storage.save_unit(job["version"], unit_id, "extract", sequence, input_hash,
                                       batch.model_dump(), "extracted")

            try:
                result = validate_batch(corpus, window, batch)
            except Exception as exc:
                self.storage.event(job["job_id"], f"graph_processing_failure:{unit_id}:{type(exc).__name__}", "error")
                raise GraphError("graph_extraction_processing_failed", "原文位置校验失败，已保留抽取结果。") from exc
            self.storage.save_unit(job["version"], unit_id, "extract", sequence, input_hash, result)
            for kind, count in result["rejected"].items():
                if count:
                    self.storage.event(job["job_id"], f"rejected_{kind}:{count}", "warning")
            return [result]

        def extract_children(sequence, window):
            batches, failure = [], None
            for child in split_window(window):
                try:
                    batches.extend(extract((sequence, child)))
                except RequestFailure as exc:
                    if exc.details["fatal"]:
                        raise
                    failure = exc
            if failure:
                raise failure
            return batches

        self._set_phase(job, "extracting")
        results = self.recovery.map(extract, enumerate(windows(corpus)), graph_extraction_concurrency(),
                                    check=lambda: self._check_stop(job), on_error=self.abort.set)
        self._check_stop(job)
        self._set_phase(job, "materializing")
        entities, relations = assemble([batch for result in results for batch in result])
        self.storage.materialize(job["version"], entities, relations)
        self.revisions.apply_to_build(job["version"], source_identity(item))
        with self.lock:
            self._check_stop(job)
            if source_identity(item) != json.loads(self._version_source(job["version"])):
                raise ValueError("graph_source_changed")
            self._set_phase(job, "publishing")
            self.storage.update_job(job["job_id"], elapsed_seconds=job["elapsed_seconds"] + time.monotonic() - started)
            if not self.storage.publish(job["novel_id"], job["version"], job["job_id"]):
                raise BuildStopped()

    def _version_source(self, version):
        with self.storage.connect() as db:
            return db.execute("SELECT source_identity FROM graph_versions WHERE version=?", (version,)).fetchone()[0]

    def _worker(self):
        while not self.shutdown.is_set():
            self.wake.wait(0.5)
            self.wake.clear()
            while not self.shutdown.is_set():
                try:
                    with self.lock, self.storage.connect() as db:
                        row = db.execute("SELECT * FROM graph_jobs WHERE status='queued' ORDER BY created_at,rowid LIMIT 1").fetchone()
                        if row is None:
                            break
                        job = dict(row)
                        db.execute("UPDATE graph_jobs SET status='building',updated_at=? WHERE job_id=?", (now(), job["job_id"]))
                    try:
                        self.running_since = (job["job_id"], time.monotonic(), job["elapsed_seconds"])
                        self._run(job)
                    except BuildStopped:
                        self.storage.update_job(job["job_id"], status="stopped", error_code="service_interrupted" if self.shutdown.is_set() else None)
                    except Exception as exc:
                        error_type = type(exc).__name__.lower()
                        code = exc.code if isinstance(exc, GraphError) else (
                            "graph_model_timeout" if is_model_timeout(exc) else
                            "graph_model_authentication_failed" if "authentication" in error_type else
                            "graph_model_rate_limited" if "ratelimit" in error_type else
                            "graph_model_connection_failed" if "connection" in error_type else
                            "graph_structured_output_failed" if "structuredoutput" in error_type else "graph_build_failed")
                        latest = self.storage.job(job["novel_id"], job["job_id"])
                        if self.shutdown.is_set() or latest["stop_requested"]:
                            self.storage.update_job(job["job_id"], status="stopped",
                                error_code="service_interrupted" if self.shutdown.is_set() else None)
                        else:
                            self.storage.event(job["job_id"], code, "error", {
                                "phase": latest["phase"], "exception_type": type(exc).__name__,
                                "summary": safe_message(str(exc)),
                                "trace": [f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" for frame in traceback.extract_tb(exc.__traceback__)]})
                            self.storage.update_job(job["job_id"], status="failed", error_code=code, recovery_state="blocked")
                        frames, seen, failure = [], set(), exc
                        while failure is not None and id(failure) not in seen:
                            seen.add(id(failure))
                            frames.extend(traceback.extract_tb(failure.__traceback__))
                            failure = failure.__cause__ or failure.__context__
                        location = " -> ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)
                        LOGGER.warning("Graph job %s failed (%s) at %s", job["job_id"], type(exc).__name__, location)
                    finally:
                        clock = self.running_since
                        if clock:
                            self.storage.update_job(job["job_id"], elapsed_seconds=clock[2] + time.monotonic() - clock[1])
                        self.running_since = None
                except sqlite3.Error:
                    self.error_code = "graph_storage_unavailable"
                    return
