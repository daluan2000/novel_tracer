"""Local request snapshots and append-only human decisions, scoped to a novel."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .models import GraphError
from .ontology import digest


JOURNAL_SCHEMA = """
CREATE TABLE graph_payloads (hash TEXT PRIMARY KEY, content_json TEXT NOT NULL);
CREATE TABLE graph_attempt_content (
 attempt_id TEXT PRIMARY KEY REFERENCES graph_attempts(attempt_id),
 request_hash TEXT NOT NULL REFERENCES graph_payloads(hash),
 response_hash TEXT REFERENCES graph_payloads(hash));
CREATE TABLE graph_unit_decisions (
 decision_id INTEGER PRIMARY KEY AUTOINCREMENT,
 version TEXT NOT NULL REFERENCES graph_versions(version), unit_id TEXT NOT NULL,
 input_hash TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('skip','undo')),
 reason TEXT NOT NULL DEFAULT '', location_json TEXT NOT NULL,
 attempt_id TEXT REFERENCES graph_attempts(attempt_id), created_at TEXT NOT NULL);
CREATE INDEX graph_decision_unit ON graph_unit_decisions(version,unit_id,decision_id);
CREATE INDEX graph_attempt_unit ON graph_attempts(version,unit_id);
"""


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def coverage_summary(counts):
    return {"source_complete": counts.get("source_complete", True),
            "skipped_unit_count": counts.get("skipped_unit_count", 0),
            "skipped_characters": counts.get("skipped_characters", 0)}


def covered_characters(ranges):
    end, characters = -1, 0
    for item in sorted(ranges, key=lambda r: r["start_char"]):
        characters += max(0, item["end_char"] - max(item["start_char"], end))
        end = max(end, item["end_char"])
    return characters


def refresh_coverage(db, version):
    rows = db.execute("SELECT d.* FROM graph_unit_decisions d JOIN graph_units u "
                      "ON u.version=d.version AND u.unit_id=d.unit_id WHERE d.version=? AND u.status='skipped' "
                      "AND d.decision_id=(SELECT MAX(x.decision_id) FROM graph_unit_decisions x WHERE x.version=d.version AND x.unit_id=d.unit_id) "
                      "AND d.action='skip'", (version,)).fetchall()
    ranges = [{**json.loads(r["location_json"]), "unit_id": r["unit_id"], "reason": r["reason"],
               "decision_id": r["decision_id"], "created_at": r["created_at"]} for r in rows]
    counts = json.loads(db.execute("SELECT counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()[0])
    counts.update(source_complete=not ranges, skipped_unit_count=len(ranges), skipped_characters=covered_characters(ranges), skipped_ranges=ranges)
    db.execute("UPDATE graph_versions SET counts_json=? WHERE version=?", (json.dumps(counts, ensure_ascii=False), version))
    return {**coverage_summary(counts), "ranges": ranges}


class RequestJournal:
    def __init__(self, storage):
        self.storage = storage

    @staticmethod
    def _blob(db, content):
        key = digest(content)
        db.execute("INSERT OR IGNORE INTO graph_payloads VALUES(?,?)", (key, json.dumps(content, ensure_ascii=False)))
        return key

    def start(self, attempt_id, request):
        with self.storage.connect() as db:
            key = self._blob(db, request)
            db.execute("INSERT INTO graph_attempt_content(attempt_id,request_hash) VALUES(?,?)", (attempt_id, key))

    def response(self, attempt_id, response):
        raw = response.get("raw") if isinstance(response, dict) and "raw" in response else response
        parsed = response.get("parsed") if isinstance(response, dict) and "raw" in response else response
        if hasattr(parsed, "model_dump"):
            parsed = parsed.model_dump(mode="json")
        if not isinstance(parsed, (dict, list, str, int, float, bool, type(None))):
            parsed = None
        metadata = getattr(raw, "response_metadata", None) or {}
        content = {"content": getattr(raw, "content", None),
                   "tool_calls": getattr(raw, "tool_calls", None) or [],
                   "invalid_tool_calls": getattr(raw, "invalid_tool_calls", None) or [],
                   "finish_reason": metadata.get("finish_reason") or metadata.get("stop_reason"),
                   "parsed": parsed}
        # Deliberately omit additional_kwargs/headers, SDK objects and reasoning.
        with self.storage.connect() as db:
            key = self._blob(db, content)
            db.execute("UPDATE graph_attempt_content SET response_hash=? WHERE attempt_id=?", (key, attempt_id))

    def builds(self, novel_id, offset=0, limit=20):
        with self.storage.connect() as db:
            rows = db.execute("SELECT * FROM graph_jobs WHERE novel_id=? ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?",
                              (novel_id, limit, offset)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM graph_jobs WHERE novel_id=?", (novel_id,)).fetchone()[0]
        return {"items": [dict(row) for row in rows], "offset": offset, "limit": limit, "total": total}

    @staticmethod
    def _summary(row):
        details = json.loads(row["details_json"]) if row["details_json"] else {}
        phase = {"extract": "extracting", "catalog": "cataloging", "link": "linking", "audit": "auditing"}.get(row["unit_id"].split(":")[0], "resolving")
        status = row["unit_status"]
        disposition = "skipped" if status == "skipped" else "recovered" if status in {"completed", "split", "extracted"} else "pending"
        return {"attempt_id": row["attempt_id"], "job_id": row["job_id"], "graph_version": row["version"],
                "unit_id": row["unit_id"], "phase": details.get("phase", phase), "status": row["status"],
                "unit_status": status, "disposition": disposition,
                "started_at": details.get("started_at"), "finished_at": details.get("finished_at"),
                "elapsed_ms": row["elapsed_ms"], "error_code": row["error_code"],
                "http_status": details.get("http_status"), "provider_code": details.get("provider_code"),
                "request_id": details.get("request_id"), "error_summary": details.get("summary"),
                "usage": json.loads(row["usage_json"]) if row["usage_json"] else None,
                "content_origin": "captured" if row["request_hash"] else "unavailable"}

    SELECT = """SELECT a.*,j.job_id,j.novel_id,j.status job_status,j.phase job_phase,
        u.status unit_status,c.request_hash,c.response_hash FROM graph_attempts a
        JOIN graph_jobs j ON j.version=a.version
        LEFT JOIN graph_units u ON u.version=a.version AND u.unit_id=a.unit_id
        LEFT JOIN graph_attempt_content c ON c.attempt_id=a.attempt_id """

    def requests(self, novel_id, *, job_id=None, status=None, phase=None, unit_id=None, error_code=None,
                 started_after=None, started_before=None, offset=0, limit=20):
        clauses, params = ["j.novel_id=?"], [novel_id]
        for column, value in [("j.job_id", job_id), ("a.status", status), ("a.unit_id", unit_id), ("a.error_code", error_code)]:
            if value:
                clauses.append(column + "=?")
                params.append(value)
        if phase:
            prefix = {"extracting": "extract:", "cataloging": "catalog:", "linking": "link:", "auditing": "audit:", "resolving": "resolve:"}[phase]
            clauses.append("a.unit_id LIKE ?")
            params.append(prefix + "%")
        for operator, value in [(">=", started_after), ("<=", started_before)]:
            if value:
                clauses.append("julianday(json_extract(a.details_json,'$.started_at'))" + operator + "julianday(?)")
                params.append(value)
        where = " WHERE " + " AND ".join(clauses)
        with self.storage.connect() as db:
            rows = db.execute(self.SELECT + where + " ORDER BY a.rowid DESC LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
            total = db.execute("SELECT COUNT(*) FROM (" + self.SELECT + where + ")", params).fetchone()[0]
        return {"items": [self._summary(row) for row in rows], "total": total, "offset": offset, "limit": limit}

    def detail(self, novel_id, attempt_id):
        with self.storage.connect() as db:
            row = db.execute(self.SELECT + " WHERE j.novel_id=? AND a.attempt_id=?", (novel_id, attempt_id)).fetchone()
            if row is None:
                raise GraphError("graph_object_not_found", "请求不存在或不属于当前小说。", 404)
            def blob(key):
                return json.loads(db.execute("SELECT content_json FROM graph_payloads WHERE hash=?", (key,)).fetchone()[0]) if key else None
            decisions = [dict(d) for d in db.execute("SELECT decision_id,action,reason,created_at FROM graph_unit_decisions WHERE version=? AND unit_id=? ORDER BY decision_id", (row["version"], row["unit_id"]))]
            return {"attempt": self._summary(row), "request": blob(row["request_hash"]),
                    "response": blob(row["response_hash"]), "error": json.loads(row["details_json"]) if row["details_json"] else {},
                    "content_origin": "captured" if row["request_hash"] else "unavailable",
                    "reconstruction_limits": [], "decisions": decisions}

    @staticmethod
    def _editable(db, novel_id, job_id, expected_version):
        row = db.execute("SELECT j.*,v.state FROM graph_jobs j JOIN graph_versions v USING(version) WHERE j.novel_id=? AND j.job_id=?",
                         (novel_id, job_id)).fetchone()
        latest = db.execute("SELECT job_id FROM graph_jobs WHERE novel_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (novel_id,)).fetchone()
        if (row is None or row["version"] != expected_version or row["state"] != "staging"
                or row["status"] not in {"failed", "stopped"} or row["phase"] != "extracting" or latest[0] != job_id):
            raise GraphError("graph_skip_conflict", "仅当前已停止或失败、尚未进入身份处理的构建可处理跳过；请刷新状态。")
        return row

    def decisions(self, novel_id, job_id, version, locations, *, action="skip", reason="", preview=False):
        with self.storage.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._editable(db, novel_id, job_id, version)
            selected = []
            for unit_id, location in locations.items():
                unit = db.execute("SELECT * FROM graph_units WHERE version=? AND unit_id=?", (version, unit_id)).fetchone()
                failure = db.execute("SELECT 1 FROM graph_unit_recovery WHERE version=? AND unit_id=? AND failed=1", (version, unit_id)).fetchone()
                decision = db.execute("SELECT * FROM graph_unit_decisions WHERE version=? AND unit_id=? ORDER BY decision_id DESC LIMIT 1", (version, unit_id)).fetchone()
                already = action == "skip" and unit and unit["status"] == "skipped" and decision and decision["action"] == "skip" and decision["input_hash"] == unit["input_hash"]
                valid = unit and unit["kind"] == "extract" and unit["input_hash"] == location["input_hash"]
                if action == "skip":
                    valid = valid and (already or (unit["status"] == "pending" and failure))
                else:
                    valid = valid and unit["status"] == "skipped" and decision and decision["action"] == "skip"
                if not valid:
                    raise GraphError("graph_skip_conflict", "所选批次已变化，或不是可处理的失败抽取叶子批次；请刷新。")
                selected.append((unit, location, already))
            if preview:
                return {"graph_version": version, "unit_count": len(selected), "items": [location for _, location, _ in selected],
                        "skipped_characters": covered_characters([location for _, location, _ in selected]),
                        "message": "跳过后允许发布缺少这些范围抽取结果的图谱。"}
            changed = 0
            for unit, location, already in selected:
                if already:
                    continue
                changed += 1
                attempt = db.execute("SELECT attempt_id FROM graph_attempts WHERE version=? AND unit_id=? ORDER BY rowid DESC LIMIT 1", (version, unit["unit_id"])).fetchone()
                db.execute("INSERT INTO graph_unit_decisions(version,unit_id,input_hash,action,reason,location_json,attempt_id,created_at) VALUES(?,?,?,?,?,?,?,?)",
                           (version, unit["unit_id"], unit["input_hash"], action, reason, json.dumps(location, ensure_ascii=False), attempt[0] if attempt else None, timestamp()))
                db.execute("UPDATE graph_units SET status=? WHERE version=? AND unit_id=?", ("skipped" if action == "skip" else "pending", version, unit["unit_id"]))
                db.execute("UPDATE graph_unit_recovery SET failed=? WHERE version=? AND unit_id=?", (0 if action == "skip" else 1, version, unit["unit_id"]))
            coverage = refresh_coverage(db, version)
            remaining = db.execute("SELECT COUNT(*) FROM graph_unit_recovery WHERE version=? AND failed=1", (version,)).fetchone()[0]
            if not remaining or action == "undo":
                db.execute("UPDATE graph_jobs SET error_code=?,updated_at=? WHERE job_id=?",
                           ("graph_units_pending" if remaining else None, timestamp(), job_id))
            if changed:
                db.execute("INSERT INTO graph_events(job_id,code,level,created_at,details_json) VALUES(?,?,?,?,?)",
                           (job_id, "graph_units_skipped" if action == "skip" else "graph_skip_undone", "info", timestamp(),
                            json.dumps({"unit_ids": list(locations), "reason": reason}, ensure_ascii=False)))
        return coverage
