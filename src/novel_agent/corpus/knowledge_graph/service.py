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
    graph_resolution_concurrency, graph_rate_limit_retries, graph_min_entity_mentions)
from novel_agent.runtime.structured_output import invoke_structured, StructuredOutputError
from .extraction import (EXTRACTION_PROMPT, COMPACT_EXTRACTION_PROMPT, validate_batch,
    validate_compact_batch, core_candidate_counts, compact_window, windows, split_window)
from .concurrency import BuildStopped
from .models import (CatalogDecision, MentionBindingBatch, ExtractionBatch, CompactExtractionBatch,
                     GraphError, GraphOutputLimitError)
from .ontology import PARSER_VERSION, RULE_VERSION, digest, ontology_payload
from .output_contracts import output_contract
from .query import GraphReadSession
from .revisions import GraphRevisions
from .catalog import BINDING_PROMPT, CATALOG_PROMPT, build_catalog
from .storage import GraphStorage, encode, now
from .recovery import PhaseRecovery, RequestFailure, PendingUnits, SUMMARIES, classify, safe_message
from .journal import RequestJournal, coverage_summary
from .stages import PHASE_STAGE, IMPACTS, permissions, unit_phase

LOGGER = logging.getLogger(__name__)
ACTIVE = {"queued", "building", "stopping"}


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
            graph_resolution_concurrency()
            graph_rate_limit_retries()
            graph_min_entity_mentions()
            return config
        except (ValueError, RuntimeError) as exc:
            raise GraphError("graph_model_not_configured", "请先配置有效的聊天模型。") from exc

    def _fingerprint(self, item, config):
        return digest({"source": source_identity(item), "model": model_identity(config),
                       "rules": RULE_VERSION, "core_chars": 2500, "context_chars": 300,
                       "minimum_mentions": graph_min_entity_mentions(), "identity_pipeline": "catalog-v1",
                       "prompts": digest([EXTRACTION_PROMPT, COMPACT_EXTRACTION_PROMPT, CATALOG_PROMPT, BINDING_PROMPT]), "ontology": ontology_payload(),
                       "schemas": digest([ExtractionBatch.model_json_schema(), CompactExtractionBatch.model_json_schema(),
                                          CatalogDecision.model_json_schema(), MentionBindingBatch.model_json_schema()])})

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
                  "resolution_concurrency": graph_resolution_concurrency() if config else None,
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
                phase = {"extract": "extracting", "catalog": "cataloging", "link": "linking", "audit": "auditing"}.get(a["unit_id"].split(":", 1)[0], "resolving")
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
            quality = totals.get("quality_stats")
            if quality is not None:
                quality.setdefault("ambiguous_count", db.execute("SELECT COUNT(*) FROM graph_events WHERE job_id=? AND code='entity_identity_ambiguous'", (job["job_id"],)).fetchone()[0])
                quality.setdefault("identity_rejected_count", quality["filtered_reasons"].get("identity_evidence", 0) + db.execute(
                    "SELECT COUNT(*) FROM graph_events WHERE job_id=? AND code IN ('entity_identity_evidence_rejected','entity_identity_conflict_rejected')", (job["job_id"],)).fetchone()[0]
                )
                quality["batch_request_count"] = sum(a["unit_id"].startswith(("catalog:", "link:", "audit:", "resolve:batch:")) for a in attempts)
        def progress(kind):
            result = {"completed": counts.get((kind, "completed"), 0),
                      "total": sum(n for (k, state), n in counts.items() if k == kind and state != "split")}
            if counts.get((kind, "extracted"), 0):
                result["cached"] = counts[(kind, "extracted")]
            kinds = {"extract": "extracting", "cataloging": "cataloging", "linking": "linking", "auditing": "auditing"}
            result["failed"] = failed_by_phase.get(kinds.get(kind, kind), 0)
            if counts.get((kind, "skipped"), 0):
                result["skipped"] = counts[(kind, "skipped")]
            result["pending"] = max(0, result["total"] - result["completed"] - result["failed"] - result.get("skipped", 0))
            return result
        elapsed = job["elapsed_seconds"]
        clock = self.running_since
        if clock and clock[0] == job["job_id"]:
            elapsed = clock[2] + time.monotonic() - clock[1]
        phase_seconds = self.storage.phase_times(job["job_id"])
        phase_clock = self.phase_since
        if phase_clock and phase_clock[0] == job["job_id"]:
            phase_seconds[phase_clock[1]] = phase_seconds.get(phase_clock[1], 0) + time.monotonic() - phase_clock[2]
        return {"job_id": job["job_id"], "graph_version": version, "status": job["status"], "phase": job["phase"],
                "stop_requested": bool(job["stop_requested"]), "extraction": progress("extract"),
                "resolution": {key: sum(progress(kind)[key] for kind in ("resolve", "cataloging", "linking", "auditing")) for key in ("completed", "total")},
                "catalog": progress("cataloging"), "binding": progress("linking"), "audit": progress("auditing"),
                "entity_count": totals.get("entity_count", 0),
                "relation_count": totals.get("relation_count", 0), "usage": usage,
                "elapsed_seconds": elapsed, "error_code": job["error_code"], "events": events,
                "phase_elapsed_seconds": phase_seconds, "phase_model_seconds": model_seconds,
                "quality_stats": quality,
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
                    if current["error_code"] in {"graph_model_timeout", "graph_model_output_limit"}:
                        # Legacy attempts used a generic request-failed code. Preserve
                        # the known timeout on the pending unit before clearing job.error_code.
                        failed = db.execute("SELECT unit_id FROM graph_attempts WHERE version=? AND status='failed' ORDER BY rowid DESC LIMIT 1", (current["version"],)).fetchone()
                        if failed:
                            db.execute("UPDATE graph_units SET result_json=? WHERE version=? AND unit_id=? AND kind='extract' AND status='pending'",
                                (encode({"last_error_code": current["error_code"]}), current["version"], failed[0]))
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
        if unit_id.startswith("extract:"):
            location = self._request_window(novel_id, version, unit_id)[1]
            return {**location, "phase": "extracting", "impact_summary": IMPACTS["extracting"]}
        with self.storage.connect() as db:
            version_row = db.execute("SELECT source_identity FROM graph_versions WHERE novel_id=? AND version=?", (novel_id, version)).fetchone()
            unit = self.storage.unit(version, unit_id)
            if not version_row or json.loads(version_row[0]) != source_identity(self.novels.get(novel_id)):
                raise GraphError("graph_skip_conflict", "原文或位置映射已变化，无法处理此批次。")
            if not unit or not unit["input_hash"] or not unit_phase(unit_id):
                raise GraphError("graph_skip_conflict", "批次检查点不可用，请刷新状态。")
            snapshot = db.execute("SELECT p.content_json FROM graph_attempts a JOIN graph_attempt_content c USING(attempt_id) "
                                  "JOIN graph_payloads p ON p.hash=c.request_hash WHERE a.version=? AND a.unit_id=? ORDER BY a.rowid DESC LIMIT 1",
                                  (version, unit_id)).fetchone()
        payload = None
        if snapshot:
            for message in json.loads(snapshot[0]).get("messages", []):
                if message.get("role") != "user" or not isinstance(message.get("content"), str):
                    continue
                try:
                    candidate = json.loads(message["content"])
                except ValueError:
                    continue
                if digest(candidate) == unit["input_hash"]:
                    payload = candidate
                    break
            if payload is None:
                raise GraphError("graph_skip_conflict", "请求内容与检查点哈希不匹配，请刷新状态。")
        context = {"unit_id": unit_id, "input_hash": unit["input_hash"], "phase": unit_phase(unit_id),
                   "impact_summary": IMPACTS[unit_phase(unit_id)]}
        if isinstance(payload, dict):
            if isinstance(payload.get("mentions"), list):
                context["affected_mention_count"] = len(payload["mentions"])
            if isinstance(payload.get("entities"), list):
                context["affected_entity_count"] = len(payload["entities"])
        return context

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
            window = split_window(item.corpus, window, min_chars=parent["result"].get("split_min_chars", 500))[0 if suffix == "a" else 1]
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
                        {"role": "system", "content": EXTRACTION_PROMPT + "\n\n" + output_contract(ExtractionBatch)},
                        {"role": "user", "content": encode(window.payload(self.novels.get(novel_id).corpus))}],
                        "tools": [convert_to_openai_tool(ExtractionBatch)]}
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

    def _set_phase(self, job, phase, stage=None):
        with self.lock:
            self._finish_phase()
            self.storage.advance_stage(job["job_id"], PHASE_STAGE[phase] if stage is None else stage, phase)
            job["phase"] = phase
            self.phase_since = (job["job_id"], phase, time.monotonic())

    def _invoke(self, job, model, unit_id, schema, prompt, payload, *, timeout_retries=None, location=None):
        self._check_stop(job)
        service = self
        retries = graph_request_retries() if timeout_retries is None else timeout_retries
        recovery = self.recovery
        last_attempt = None
        if location is None:
            def find_location(value):
                if isinstance(value, dict):
                    if "section_id" in value:
                        return {key: value[key] for key in ("section_id", "start_char", "end_char") if key in value}
                    values = value.values()
                elif isinstance(value, list):
                    values = value
                else:
                    return None
                return next((found for child in values if (found := find_location(child))), None)
            location = find_location(payload)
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
                        "messages": convert_to_openai_messages(messages), "tools": [convert_to_openai_tool(schema)],
                        "tool_choice": {"type": "function", "function": {"name": schema.__name__}},
                        "parameters": job["model_snapshot"]["parameters"], "schema_name": schema.__name__})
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
                    from novel_agent.runtime.tracing import model_usage_event
                    usage = model_usage_event(response, "graph_" + job["phase"], model_elapsed)
                    limited = response_output_limited(response)
                    service.storage.finish_attempt(attempt, model_elapsed * 1000, usage=usage,
                        error_code="graph_model_output_limit" if limited else None)
                    if limited:
                        raise GraphOutputLimitError()
                    return response
        runnable = model.with_structured_output(schema, method="function_calling", include_raw=True)
        def diagnostic(data):
            details = {"unit_id": unit_id, "schema": schema.__name__, "failure_reason": data["failure_reason"],
                       "structured_attempt": data["attempt"]}
            self.storage.event(job["job_id"], data["diagnostic_code"], "warning", details)
            if last_attempt and data["diagnostic_code"] in {"structured_output_retry", "structured_output_failed"}:
                code = "graph_structured_output_failed"
                self.storage.annotate_attempt_failure(last_attempt, {**details, "code": code, "summary": SUMMARIES[code]})
            LOGGER.warning("Graph structured output job=%s unit=%s schema=%s attempt=%s reason=%s fields=%s",
                job["job_id"], unit_id, schema.__name__, data["attempt"], data["failure_reason"],
                data.get("validation_issues", []))
        # Format-only guidance does not invalidate completed semantic checkpoints.
        contract = output_contract(schema)
        request_prompt = prompt + "\n\n" + contract if contract else prompt
        try:
            value = invoke_structured(TrackedRunnable(), [SystemMessage(content=request_prompt), HumanMessage(content=encode(payload))], schema,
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

        def get_model():
            if not hasattr(local, "model"):
                local.model = self.model_factory() if self.model_factory else graph_config.create_model(
                    max_retries=0, max_tokens=graph_max_output_tokens())
            return local.model

        compact = threading.Event()
        with self.storage.connect() as db:
            had_output_limit = bool(db.execute("SELECT 1 FROM graph_attempts WHERE version=? AND error_code='graph_model_output_limit' LIMIT 1", (job["version"],)).fetchone())
            compact_event = db.execute("SELECT 1 FROM graph_events WHERE job_id=? AND code='graph_extraction_compact_fallback' LIMIT 1", (job["job_id"],)).fetchone()
        if had_output_limit:
            compact.set()
        if had_output_limit and not compact_event:
            self.storage.event(job["job_id"], "graph_extraction_compact_fallback", "warning")
        def extract_children(children, sequence):
            failure = None
            for child in children:
                try:
                    extract(child, sequence)
                except RequestFailure as exc:
                    if exc.details["fatal"]:
                        raise
                    failure = exc
            if failure:
                raise failure
        def split_extract(w, sequence, reason, min_chars=500, candidate_counts=None):
            children = split_window(corpus, w, min_chars=min_chars)
            self.storage.split_unit(job["version"], w.unit_id,
                [(child.unit_id, digest(child.payload(corpus))) for child in children], sequence,
                min_chars=min_chars, candidate_counts=candidate_counts)
            self.storage.event(job["job_id"], reason, "warning")
            extract_children(children, sequence)

        def extract(w, sequence):
            self._check_stop(job)
            saved = self.storage.unit(job["version"], w.unit_id)
            if saved and saved["status"] == "skipped":
                return
            if saved and saved["status"] == "completed":
                local.batches.append(saved["result"])
                return
            if saved and saved["status"] == "split":
                extract_children(split_window(corpus, w, min_chars=saved["result"].get("split_min_chars", 500)), sequence)
                return
            if not saved:
                self.storage.save_unit(job["version"], w.unit_id, "extract", sequence, digest(w.payload(corpus)), {}, "pending")
            cached = saved["result"] if saved and saved["status"] == "extracted" else None
            if cached is not None and not isinstance(cached, dict):
                raise GraphError("graph_checkpoint_invalid", "已缓存的候选结构不兼容，请检查图谱数据。")
            previous_error = saved["result"].get("last_error_code") if saved else None
            if previous_error == "graph_model_output_limit":
                compact.set()
            use_compact = cached.get("format") == "compact-v1" if cached is not None else compact.is_set()
            minimum = 200 if use_compact else 500
            can_split = w.end - w.start >= minimum * 2
            if cached is None and can_split and previous_error == "graph_model_timeout":
                split_extract(w, sequence, "graph_extraction_timeout_split", minimum)
                return
            try:
                input_window, payload = compact_window(corpus, w) if use_compact else (w, w.payload(corpus))
                schema = CompactExtractionBatch if use_compact else ExtractionBatch
                if cached is not None:
                    if saved["input_hash"] != digest(w.payload(corpus)) or cached.get("format") not in {"compact-v1", "full-v1"}:
                        raise GraphError("graph_checkpoint_invalid", "已缓存片段与当前原文或格式不匹配。")
                    try:
                        batch = schema.model_validate(cached["batch"])
                    except (KeyError, ValueError, TypeError) as exc:
                        raise GraphError("graph_checkpoint_invalid", "已缓存的候选结构不兼容，请检查图谱数据。") from exc
                else:
                    batch = self._invoke(job, get_model(), w.unit_id, schema,
                        COMPACT_EXTRACTION_PROMPT if use_compact else EXTRACTION_PROMPT, payload,
                        timeout_retries=0 if can_split else None,
                        location={"chunk_id": w.chunk_id, "start_char": w.start, "end_char": w.end,
                                  "section_id": corpus.get_chunk(w.chunk_id).section_id})
                    # Keep the successfully parsed response before any local validation,
                    # density decision or materialization can fail. This is schema-checked
                    # candidate data, never a supplier's raw response or credentials.
                    self.storage.save_unit(job["version"], w.unit_id, "extract", sequence, digest(w.payload(corpus)),
                        {"format": "compact-v1" if use_compact else "full-v1", "core_chars": w.end - w.start,
                         "batch": batch.model_dump()}, "extracted")
            except Exception as exc:
                if isinstance(exc, RequestFailure) and (exc.details["fatal"] or exc.code not in {
                        "graph_model_timeout", "graph_model_output_limit", "graph_model_input_limit"}):
                    raise
                input_limit = isinstance(exc, RequestFailure) and exc.code == "graph_model_input_limit"
                if not is_model_timeout(exc) and not is_output_limit(exc) and not input_limit:
                    raise
                self._check_stop(job)
                if is_output_limit(exc):
                    compact.set()
                    if not use_compact:
                        self.storage.event(job["job_id"], "graph_extraction_compact_fallback", "warning")
                        if w.end - w.start >= 1000:
                            split_extract(w, sequence, "graph_extraction_output_split", 200)
                        else:
                            self.storage.clear_failure(job["version"], w.unit_id)
                            extract(w, sequence)
                        return
                if not can_split:
                    raise
                split_extract(w, sequence, "graph_extraction_output_split" if is_output_limit(exc) else "graph_extraction_input_split" if input_limit else "graph_extraction_timeout_split", minimum)
                return
            try:
                result = validate_compact_batch(corpus, input_window, batch) if use_compact else validate_batch(corpus, w, batch)
                counts = core_candidate_counts(result, w)
                limits = (32, 48, 12) if use_compact else (80, 120, 40)
                saturated = any(size >= limit if use_compact else size > limit for size, limit in zip(counts.values(), limits))
                if saturated and can_split:
                    self._check_stop(job)
                    split_extract(w, sequence, "graph_extraction_capacity_split", minimum, counts)
                    return
                result["diagnostics"] = {"candidate_counts": counts, "core_chars": w.end - w.start,
                    "capacity_saturated": saturated, "at_minimum_window": not can_split}
                if saturated:
                    # A full, valid response at the minimum window is usable. Keep all
                    # validated candidates, disclose density, and never split below policy.
                    self.storage.event(job["job_id"], "graph_extraction_capacity_saved", "warning")
            except BuildStopped:
                raise
            except GraphError:
                raise
            except Exception as exc:
                self.storage.event(job["job_id"], f"graph_processing_failure:{w.unit_id}:{type(exc).__name__}", "error")
                raise GraphError("graph_extraction_processing_failed", "抽取结果处理失败，已缓存成功返回的候选。") from exc
            for entity in result["entities"]:
                entity["contexts"] = []
                for mention in entity["mentions"][:2]:
                    chunk = corpus.get_chunk(mention["chunk_id"])
                    a, b = max(chunk.start_char, mention["start_char"] - 100), min(chunk.end_char, mention["end_char"] + 150)
                    entity["contexts"].append({**mention, "start_char": a, "end_char": b, "quote": corpus.document.source.text[a:b]})
            self.storage.save_unit(job["version"], w.unit_id, "extract", sequence, digest(w.payload(corpus)), result)
            for kind, count in result["rejected"].items():
                if count:
                    self.storage.event(job["job_id"], f"rejected_{kind}:{count}", "warning")
            local.batches.append(result)
        def extract_root(item):
            sequence, window = item
            local.batches = []
            extract(window, sequence)
            return local.batches

        self._set_phase(job, "extracting")
        root_results = self.recovery.map(extract_root, enumerate(windows(corpus)), graph_extraction_concurrency(),
                                    check=lambda: self._check_stop(job), on_error=self.abort.set)
        batches = [batch for results in root_results for batch in results]
        self._check_stop(job)
        resolution_units = self.storage.identity_checkpoints(job["version"])
        checkpoint_lock = threading.Lock()
        def checkpoint(unit_id, input_hash, result=None, sequence=0):
            if result is not None:
                kind = {"catalog": "cataloging", "link": "linking", "audit": "auditing"}[unit_id.split(":", 1)[0]]
                self.storage.save_unit(job["version"], unit_id, kind, sequence, input_hash, result)
                with checkpoint_lock:
                    resolution_units[unit_id] = {"input_hash": input_hash, "result": result}
                return
            self._check_stop(job)
            with checkpoint_lock:
                saved = resolution_units.get(unit_id)
            if saved is not None:
                if saved["input_hash"] != input_hash:
                    raise ValueError("resolution_checkpoint_changed")
                return saved["result"]
            kind = {"catalog": "cataloging", "link": "linking", "audit": "auditing"}[unit_id.split(":", 1)[0]]
            self.storage.save_unit(job["version"], unit_id, kind, 0, input_hash, {}, "pending")
        binding_started = False
        def catalog_phase(phase):
            nonlocal binding_started
            if phase == "linking":
                binding_started = True
            self._set_phase(job, phase, 4 if phase == "auditing" and binding_started else PHASE_STAGE[phase])
        for identity_pass in range(2):
            try:
                result = build_catalog(batches, job["version"],
                    lambda uid, schema, prompt, payload: self._invoke(job, get_model(), uid, schema, prompt, payload,
                        timeout_retries=0 if schema is MentionBindingBatch and len(payload["mentions"]) > 1 else None),
                    checkpoint, lambda code: self.storage.event(job["job_id"], code, "warning"),
                    concurrency=graph_resolution_concurrency(), check=lambda: self._check_stop(job), on_error=self.abort.set,
                    minimum=graph_min_entity_mentions(), on_phase=catalog_phase,
                    map_units=self.recovery.map, phase_barrier=self.recovery.barrier)
                break
            except PendingUnits:
                # Audit neighborhoods can depend on earlier decisions. Finish
                # disjoint neighborhoods first, then reconstruct from paid
                # checkpoints to retry and unblock the dependent neighborhoods.
                with self.storage.connect() as db:
                    failed = db.execute("SELECT round,error_json FROM graph_unit_recovery WHERE version=? AND failed=1", (job["version"],)).fetchall()
                if identity_pass or not self.recovery.pending or not any(row["round"] == 0 and json.loads(row["error_json"])["retryable"] for row in failed):
                    raise
                self.recovery.pending = False
                self.storage.update_job(job["job_id"], recovery_state="supplementing")
                self.storage.event(job["job_id"], "graph_supplement_started", "warning")
        self.storage.update_job(job["job_id"], recovery_state="processing")
        self.storage.quality_stats(job["version"], result.stats)
        self.storage.save_identity(job["version"], result)
        self._check_stop(job)
        self._set_phase(job, "materializing")
        self.storage.materialize(job["version"], result.entities, result.relations)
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
