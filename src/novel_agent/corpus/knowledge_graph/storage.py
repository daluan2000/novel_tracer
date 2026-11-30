from __future__ import annotations

import json
import sqlite3
import time
from functools import wraps
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .models import GraphError
from .ontology import digest, normalize
from .journal import JOURNAL_SCHEMA, coverage_summary, refresh_coverage
from .stages import STAGE_SCHEMA, SKIPPED, PHASE_STAGE, unit_stage


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def retry_busy(operation):
    """Retry rolled-back storage operations without re-invoking an extraction model."""
    @wraps(operation)
    def wrapped(*args, **kwargs):
        for attempt in range(3):
            try:
                return operation(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if attempt == 2 or not any(word in str(exc).lower() for word in ("locked", "busy")):
                    raise
                time.sleep(0.1 * (2 ** attempt))
    return wrapped


PHASE_SCHEMA = """CREATE TABLE graph_phase_timings (
 job_id TEXT NOT NULL REFERENCES graph_jobs(job_id), phase TEXT NOT NULL,
 elapsed_seconds REAL NOT NULL DEFAULT 0, PRIMARY KEY(job_id,phase))"""

IDENTITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_source_mentions (
 version TEXT NOT NULL REFERENCES graph_versions(version), mention_id TEXT NOT NULL,
 entity_id TEXT, status TEXT NOT NULL CHECK(status IN ('resolved','pending','filtered')),
 section_order INTEGER NOT NULL, start_char INTEGER NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(version,mention_id));
CREATE INDEX IF NOT EXISTS graph_pending_mentions ON graph_source_mentions(version,status,section_order,start_char);
CREATE TABLE IF NOT EXISTS graph_identity_decisions (
 version TEXT NOT NULL REFERENCES graph_versions(version), decision_id TEXT NOT NULL,
 payload TEXT NOT NULL, PRIMARY KEY(version,decision_id));
CREATE TABLE IF NOT EXISTS graph_fact_candidates (
 version TEXT NOT NULL REFERENCES graph_versions(version), candidate_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('resolved','pending','filtered')), payload TEXT NOT NULL,
 PRIMARY KEY(version,candidate_id));
"""

REVISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS graph_revisions (
 version TEXT PRIMARY KEY REFERENCES graph_versions(version),
 parent_version TEXT REFERENCES graph_versions(version),
 operation TEXT NOT NULL CHECK(operation IN ('build','merge','restore','correction')),
 details TEXT NOT NULL DEFAULT '{}', corrections TEXT NOT NULL DEFAULT '[]',
 origin_job_id TEXT REFERENCES graph_jobs(job_id),
 restored_from TEXT REFERENCES graph_versions(version));
CREATE TABLE IF NOT EXISTS graph_build_bases (
 version TEXT PRIMARY KEY REFERENCES graph_versions(version),
 parent_version TEXT REFERENCES graph_versions(version), corrections TEXT NOT NULL DEFAULT '[]');
"""

RECOVERY_SCHEMA = """
ALTER TABLE graph_jobs ADD COLUMN recovery_cycle INTEGER NOT NULL DEFAULT 0;
ALTER TABLE graph_jobs ADD COLUMN recovery_state TEXT NOT NULL DEFAULT 'processing';
ALTER TABLE graph_attempts ADD COLUMN details_json TEXT;
ALTER TABLE graph_events ADD COLUMN details_json TEXT;
CREATE TABLE graph_unit_recovery (
 version TEXT NOT NULL REFERENCES graph_versions(version), unit_id TEXT NOT NULL,
 phase TEXT NOT NULL, cycle INTEGER NOT NULL, round INTEGER NOT NULL DEFAULT 0,
 requests INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
 error_json TEXT, location_json TEXT, updated_at TEXT NOT NULL,
 PRIMARY KEY(version,unit_id));
CREATE INDEX graph_failed_units ON graph_unit_recovery(version,failed,updated_at);
"""

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE graph_versions (
 version TEXT PRIMARY KEY, novel_id TEXT NOT NULL, state TEXT NOT NULL,
 fingerprint TEXT NOT NULL, source_identity TEXT NOT NULL, model_identity TEXT NOT NULL,
 created_at TEXT NOT NULL, published_at TEXT, counts_json TEXT NOT NULL DEFAULT '{}');
CREATE UNIQUE INDEX graph_version_scope ON graph_versions(novel_id,version);
CREATE TABLE graph_novels (
 novel_id TEXT PRIMARY KEY, active_version TEXT REFERENCES graph_versions(version),
 FOREIGN KEY(novel_id,active_version) REFERENCES graph_versions(novel_id,version));
CREATE TABLE graph_jobs (
 job_id TEXT PRIMARY KEY, novel_id TEXT NOT NULL, version TEXT NOT NULL REFERENCES graph_versions(version),
 status TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'extracting', stop_requested INTEGER NOT NULL DEFAULT 0,
 error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, elapsed_seconds REAL NOT NULL DEFAULT 0,
 FOREIGN KEY(novel_id,version) REFERENCES graph_versions(novel_id,version));
CREATE UNIQUE INDEX graph_one_job_per_novel ON graph_jobs(novel_id)
 WHERE status IN ('queued','building','stopping');
CREATE UNIQUE INDEX graph_one_worker ON graph_jobs((1)) WHERE status IN ('building','stopping');
CREATE INDEX graph_job_queue ON graph_jobs(status, created_at);
CREATE TABLE graph_units (
 version TEXT NOT NULL REFERENCES graph_versions(version), unit_id TEXT NOT NULL, kind TEXT NOT NULL,
 sequence INTEGER NOT NULL, input_hash TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT NOT NULL,
 PRIMARY KEY(version, unit_id));
CREATE TABLE graph_attempts (
 attempt_id TEXT PRIMARY KEY, version TEXT NOT NULL REFERENCES graph_versions(version), unit_id TEXT NOT NULL,
 status TEXT NOT NULL, usage_json TEXT, elapsed_ms REAL, error_code TEXT);
CREATE TABLE graph_events (
 event_id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES graph_jobs(job_id),
 code TEXT NOT NULL, level TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE graph_entities (
 version TEXT NOT NULL REFERENCES graph_versions(version), entity_id TEXT NOT NULL,
 type TEXT NOT NULL, name TEXT NOT NULL, normalized_name TEXT NOT NULL,
 first_section_order INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(version,entity_id));
CREATE INDEX graph_names ON graph_entities(version,normalized_name,type);
CREATE TABLE graph_aliases (
 version TEXT NOT NULL, entity_id TEXT NOT NULL, alias TEXT NOT NULL, normalized_alias TEXT NOT NULL,
 PRIMARY KEY(version,entity_id,normalized_alias),
 FOREIGN KEY(version,entity_id) REFERENCES graph_entities(version,entity_id) ON DELETE CASCADE);
CREATE INDEX graph_alias_names ON graph_aliases(version,normalized_alias);
CREATE TABLE graph_mentions (
 version TEXT NOT NULL, mention_id TEXT NOT NULL, entity_id TEXT NOT NULL,
 section_order INTEGER NOT NULL, start_char INTEGER NOT NULL, end_char INTEGER NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(version,mention_id),
 FOREIGN KEY(version,entity_id) REFERENCES graph_entities(version,entity_id) ON DELETE CASCADE);
CREATE INDEX graph_mention_range ON graph_mentions(version,entity_id,section_order);
CREATE TABLE graph_relations (
 version TEXT NOT NULL, relation_id TEXT NOT NULL, source_id TEXT NOT NULL, target_id TEXT NOT NULL,
 relation_type TEXT NOT NULL, polarity TEXT NOT NULL, statement_mode TEXT NOT NULL,
 PRIMARY KEY(version,relation_id), CHECK(source_id != target_id),
 UNIQUE(version,source_id,relation_type,target_id,polarity,statement_mode),
 FOREIGN KEY(version,source_id) REFERENCES graph_entities(version,entity_id),
 FOREIGN KEY(version,target_id) REFERENCES graph_entities(version,entity_id));
CREATE INDEX graph_sources ON graph_relations(version,source_id);
CREATE INDEX graph_targets ON graph_relations(version,target_id);
CREATE TABLE graph_evidence_groups (
 version TEXT NOT NULL, group_id TEXT NOT NULL, relation_id TEXT NOT NULL,
 first_section INTEGER NOT NULL, last_section INTEGER NOT NULL, evidence_hash TEXT NOT NULL,
 PRIMARY KEY(version,group_id), UNIQUE(version,relation_id,evidence_hash),
 FOREIGN KEY(version,relation_id) REFERENCES graph_relations(version,relation_id) ON DELETE CASCADE);
CREATE INDEX graph_group_relation ON graph_evidence_groups(version,relation_id,first_section,last_section);
CREATE TABLE graph_evidence_spans (
 version TEXT NOT NULL, group_id TEXT NOT NULL, span_index INTEGER NOT NULL,
 section_order INTEGER NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(version,group_id,span_index),
 FOREIGN KEY(version,group_id) REFERENCES graph_evidence_groups(version,group_id) ON DELETE CASCADE);
""" + PHASE_SCHEMA + ";\n" + IDENTITY_SCHEMA + REVISION_SCHEMA + RECOVERY_SCHEMA + JOURNAL_SCHEMA + ";\n" + STAGE_SCHEMA + ";\nPRAGMA user_version=7;\nCOMMIT;\n"


class GraphStorage:
    def __init__(self, root: Path):
        self.root = root / "knowledge_graph"
        self.path = self.root / "graph.sqlite3"
        self.lock_file = None

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    def open(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock_file = (self.root / "process.lock").open("a+b")
        self.lock_file.seek(0)
        self.lock_file.write(b"0")
        self.lock_file.flush()
        self.lock_file.seek(0)
        try:
            if __import__("os").name == "nt":
                import msvcrt
                msvcrt.locking(self.lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.lock_file.close()
            self.lock_file = None
            raise GraphError("graph_process_busy", "另一服务进程正在使用图谱。", 503) from exc
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(SCHEMA)
            elif version == 1:
                db.execute("BEGIN IMMEDIATE")
                db.execute(PHASE_SCHEMA)
                for statement in IDENTITY_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=3")
            elif version == 2:
                db.execute("BEGIN IMMEDIATE")
                for statement in IDENTITY_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=3")
            elif version not in {3, 4, 5, 6, 7}:
                raise GraphError("graph_storage_unavailable", "图谱数据库版本不兼容。", 503)
            if version in {1, 2, 3}:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                for statement in REVISION_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=4")
            if version in {1, 2, 3, 4}:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                for statement in RECOVERY_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=5")
                # Legacy requests did not retain provider details. Expose their
                # pending units without pretending that the lost cause is known.
                from .recovery import SUMMARIES
                for unit in db.execute("SELECT u.* FROM graph_units u WHERE status='pending' AND EXISTS "
                                       "(SELECT 1 FROM graph_attempts a WHERE a.version=u.version AND a.unit_id=u.unit_id AND a.status='failed')").fetchall():
                    phase = {"extract": "extracting", "cataloging": "cataloging", "linking": "linking", "auditing": "auditing"}.get(unit["kind"], "resolving")
                    code = "graph_model_request_failed"
                    db.execute("INSERT INTO graph_unit_recovery(version,unit_id,phase,cycle,failed,error_json,updated_at) VALUES(?,?,?,0,1,?,?)",
                               (unit["version"], unit["unit_id"], phase,
                                encode({"code": code, "summary": SUMMARIES[code], "fatal": False, "retryable": True}), now()))
            if version in {1, 2, 3, 4, 5}:
                if not db.in_transaction:
                    db.execute("BEGIN IMMEDIATE")
                for statement in JOURNAL_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=6")
            db.execute(STAGE_SCHEMA)
            for stage_job in db.execute("SELECT job_id,version,phase FROM graph_jobs j WHERE NOT EXISTS (SELECT 1 FROM graph_stage_progress s WHERE s.job_id=j.job_id)").fetchall():
                reached = max([PHASE_STAGE.get(stage_job["phase"], 0), *[
                    unit_stage(unit[0]) for unit in db.execute("SELECT unit_id FROM graph_units WHERE version=?", (stage_job["version"],))]])
                db.execute("INSERT INTO graph_stage_progress VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET stage=MAX(stage,excluded.stage)", (stage_job["job_id"], reached))
            db.execute("PRAGMA user_version=7")
            # Preserve published legacy snapshots without inventing lost merges.
            previous = {}
            for row in db.execute("SELECT * FROM graph_versions WHERE state IN ('published','superseded','invalid') ORDER BY COALESCE(published_at,created_at),rowid").fetchall():
                job = db.execute("SELECT job_id FROM graph_jobs WHERE version=? ORDER BY rowid DESC LIMIT 1", (row["version"],)).fetchone()
                db.execute("INSERT OR IGNORE INTO graph_revisions(version,parent_version,operation,origin_job_id) VALUES(?,?,'build',?)",
                           (row["version"], previous.get(row["novel_id"]), job[0] if job else None))
                previous[row["novel_id"]] = row["version"]
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                raise GraphError("graph_storage_unavailable", "图谱数据库校验失败。", 503)
            jobs = db.execute("SELECT job_id FROM graph_jobs WHERE status IN ('queued','building','stopping')").fetchall()
            db.execute("UPDATE graph_jobs SET status='stopped',error_code='service_interrupted',updated_at=? WHERE status IN ('queued','building','stopping')", (now(),))
            db.execute("UPDATE graph_attempts SET status='interrupted',error_code='service_interrupted' WHERE status='started'")
            for job in jobs:
                db.execute("INSERT INTO graph_events(job_id,code,level,created_at) VALUES(?,?,?,?)", (job[0], "service_interrupted", "warning", now()))

    def close(self):
        if self.lock_file:
            self.lock_file.close()
            self.lock_file = None

    def active(self, novel_id: str) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT active_version FROM graph_novels WHERE novel_id=?", (novel_id,)).fetchone()
            return row[0] if row else None

    def job(self, novel_id: str, job_id: str | None = None) -> dict | None:
        with self.connect() as db:
            sql = "SELECT * FROM graph_jobs WHERE novel_id=?"
            params = [novel_id]
            if job_id:
                sql += " AND job_id=?"
                params.append(job_id)
            row = db.execute(sql + " ORDER BY created_at DESC, rowid DESC LIMIT 1", params).fetchone()
            return dict(row) if row else None

    @retry_busy
    def add_phase_time(self, job_id: str, phase: str, seconds: float):
        with self.connect() as db:
            db.execute("INSERT INTO graph_phase_timings VALUES(?,?,?) "
                       "ON CONFLICT(job_id,phase) DO UPDATE SET elapsed_seconds=elapsed_seconds+excluded.elapsed_seconds",
                       (job_id, phase, seconds))

    def phase_times(self, job_id: str) -> dict[str, float]:
        with self.connect() as db:
            return {row["phase"]: row["elapsed_seconds"] for row in db.execute(
                "SELECT phase,elapsed_seconds FROM graph_phase_timings WHERE job_id=?", (job_id,))}

    @retry_busy
    def update_job(self, job_id: str, **fields):
        allowed = {"status", "phase", "error_code", "stop_requested", "elapsed_seconds", "recovery_state"}
        if not fields.keys() <= allowed:
            raise ValueError("invalid_job_update")
        fields["updated_at"] = now()
        with self.connect() as db:
            db.execute("UPDATE graph_jobs SET " + ",".join(f"{k}=?" for k in fields) + " WHERE job_id=?", [*fields.values(), job_id])

    @retry_busy
    def event(self, job_id: str, code: str, level: str = "info", details: dict | None = None):
        with self.connect() as db:
            job = db.execute("SELECT phase FROM graph_jobs WHERE job_id=?", (job_id,)).fetchone()
            details = {"phase": job[0] if job else None, **(details or {})}
            db.execute("INSERT INTO graph_events(job_id,code,level,created_at,details_json) VALUES(?,?,?,?,?)",
                       (job_id, code, level, now(), encode(details) if details else None))

    def unit(self, version: str, unit_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM graph_units WHERE version=? AND unit_id=?", (version, unit_id)).fetchone()
            return {**dict(row), "result": json.loads(row["result_json"])} if row else None

    @retry_busy
    def save_unit(self, version: str, unit_id: str, kind: str, sequence: int, input_hash: str, result: dict, status="completed"):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO graph_units VALUES(?,?,?,?,?,?,?)", (version, unit_id, kind, sequence, input_hash, status, encode(result)))
            if status in {"completed", "extracted", "split"}:
                db.execute("UPDATE graph_unit_recovery SET failed=0 WHERE version=? AND unit_id=?", (version, unit_id))

    @retry_busy
    def save_predictions(self, version: str, records):
        """Save every per-record prediction together before applying a batch."""
        with self.connect() as db:
            for unit_id, input_hash, result, sequence in records:
                db.execute("INSERT OR REPLACE INTO graph_units VALUES(?,?,?,?,?,'completed',?)",
                           (version, unit_id, "resolve_prediction", sequence, input_hash, encode(result)))

    @retry_busy
    def prepare_resolution(self, version: str, entity_count: int, identity_count: int) -> dict:
        """Reserve progress units in one transaction and load resumable decisions."""
        with self.connect() as db:
            records = [(version, f"resolve:{i}", "resolve", i, "", "pending", "{}") for i in range(entity_count)]
            records.extend((version, f"resolve:identity:{i}", "resolve", entity_count + i, "", "pending", "{}")
                           for i in range(identity_count))
            db.executemany("INSERT OR IGNORE INTO graph_units VALUES(?,?,?,?,?,?,?)", records)
            return {row["unit_id"]: {"input_hash": row["input_hash"], "result": SKIPPED if row["status"] == "skipped" else json.loads(row["result_json"])}
                    for row in db.execute("SELECT unit_id,input_hash,result_json,status FROM graph_units WHERE version=? AND kind IN ('resolve','resolve_batch','resolve_prediction') AND status IN ('completed','skipped')", (version,))}

    def identity_checkpoints(self, version: str) -> dict:
        with self.connect() as db:
            return {r["unit_id"]: {"input_hash": r["input_hash"], "result": SKIPPED if r["status"] == "skipped" else json.loads(r["result_json"])}
                    for r in db.execute("SELECT * FROM graph_units WHERE version=? AND kind IN ('cataloging','linking','auditing') AND status IN ('completed','skipped')", (version,))}

    @retry_busy
    def advance_stage(self, job_id, stage, phase):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO graph_stage_progress VALUES(?,?) ON CONFLICT(job_id) DO UPDATE SET stage=MAX(stage,excluded.stage)", (job_id, stage))
            db.execute("UPDATE graph_jobs SET phase=?,updated_at=? WHERE job_id=?", (phase, now(), job_id))

    @retry_busy
    def save_identity(self, version: str, result):
        with self.connect() as db:
            for table in ("graph_source_mentions", "graph_identity_decisions", "graph_fact_candidates"):
                db.execute(f"DELETE FROM {table} WHERE version=?", (version,))
            for binding in result.bindings:
                mention = result.inventory.mentions[binding["mention_id"]]
                payload = {**mention, **binding}
                db.execute("INSERT INTO graph_source_mentions VALUES(?,?,?,?,?,?,?)", (version,
                    binding["mention_id"], binding["entity_id"], binding["status"],
                    mention["anchor"]["section_order"], mention["anchor"]["start_char"], encode(payload)))
            for index, decision in enumerate(result.decisions):
                db.execute("INSERT INTO graph_identity_decisions VALUES(?,?,?)", (version, str(index), encode(decision)))
            for fact in result.facts:
                db.execute("INSERT INTO graph_fact_candidates VALUES(?,?,?,?)", (version, fact["candidate_id"], fact["status"], encode(fact)))

    @retry_busy
    def quality_stats(self, version: str, stats: dict):
        with self.connect() as db:
            counts = json.loads(db.execute("SELECT counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()[0])
            counts["quality_stats"] = stats
            db.execute("UPDATE graph_versions SET counts_json=? WHERE version=?", (encode(counts), version))

    @retry_busy
    def split_unit(self, version: str, unit_id: str, children: list[tuple[str, str]], sequence: int, *, min_chars: int = 500, candidate_counts: dict | None = None):
        """Persist both halves before requesting either, including across restarts."""
        with self.connect() as db:
            metadata = {"split_min_chars": min_chars}
            if candidate_counts is not None:
                metadata["candidate_counts"] = candidate_counts
            db.execute("UPDATE graph_units SET status='split',result_json=? WHERE version=? AND unit_id=?", (encode(metadata), version, unit_id))
            db.execute("UPDATE graph_unit_recovery SET failed=0 WHERE version=? AND unit_id=?", (version, unit_id))
            for child_id, input_hash in children:
                db.execute("INSERT OR IGNORE INTO graph_units VALUES(?,?,?,?,?,'pending','{}')", (version, child_id, "extract", sequence, input_hash))

    @retry_busy
    def start_attempt(self, attempt_id: str, version: str, unit_id: str):
        with self.connect() as db:
            recovery = db.execute("SELECT phase,round,requests FROM graph_unit_recovery WHERE version=? AND unit_id=?", (version, unit_id)).fetchone()
            details = {"started_at": now(), **(dict(recovery) if recovery else {})}
            db.execute("INSERT INTO graph_attempts(attempt_id,version,unit_id,status,details_json) VALUES(?,?,?,'started',?)",
                       (attempt_id, version, unit_id, encode(details)))

    @retry_busy
    def finish_attempt(self, attempt_id: str, elapsed_ms: float, usage: dict | None = None, error_code: str | None = None, details: dict | None = None):
        with self.connect() as db:
            prior = db.execute("SELECT details_json FROM graph_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            details = {**(json.loads(prior[0]) if prior and prior[0] else {}), **(details or {}), "finished_at": now()}
            db.execute("UPDATE graph_attempts SET status=?,usage_json=?,elapsed_ms=?,error_code=?,details_json=? WHERE attempt_id=?",
                ("failed" if error_code else "completed", encode(usage) if usage is not None else None, elapsed_ms,
                 error_code, encode(details), attempt_id))

    @retry_busy
    def prepare_request(self, job, unit_id, location=None):
        """Persist budgets before dispatch, including failed units surviving restarts."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM graph_unit_recovery WHERE version=? AND unit_id=?",
                             (job["version"], unit_id)).fetchone()
            supplement = db.execute("SELECT recovery_state FROM graph_jobs WHERE job_id=?", (job["job_id"],)).fetchone()[0] == "supplementing"
            if row is None:
                db.execute("INSERT INTO graph_unit_recovery(version,unit_id,phase,cycle,location_json,updated_at) VALUES(?,?,?,?,?,?)",
                           (job["version"], unit_id, job["phase"], job.get("recovery_cycle", 0), encode(location), now()))
            elif row["cycle"] != job.get("recovery_cycle", 0):
                db.execute("UPDATE graph_unit_recovery SET cycle=?,round=0,requests=0,failed=0 WHERE version=? AND unit_id=?",
                           (job.get("recovery_cycle", 0), job["version"], unit_id))
            elif row["failed"]:
                details = json.loads(row["error_json"])
                if not supplement or row["round"] >= 1 or not details["retryable"]:
                    return {**details, "recorded": True}
                db.execute("UPDATE graph_unit_recovery SET round=1,requests=0,failed=0 WHERE version=? AND unit_id=?",
                           (job["version"], unit_id))
            row = db.execute("SELECT requests FROM graph_unit_recovery WHERE version=? AND unit_id=?", (job["version"], unit_id)).fetchone()
            if row[0] >= 8:
                from .recovery import SUMMARIES
                return {"code": "graph_request_budget_exhausted", "summary": SUMMARIES["graph_request_budget_exhausted"],
                        "fatal": False, "retryable": True}
            db.execute("UPDATE graph_unit_recovery SET requests=requests+1,updated_at=? WHERE version=? AND unit_id=?",
                       (now(), job["version"], unit_id))
        return None

    @retry_busy
    def annotate_attempt_failure(self, attempt_id, details):
        """Mark a schema-invalid response without losing its paid usage or timing."""
        with self.connect() as db:
            row = db.execute("SELECT details_json FROM graph_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row:
                metadata = {**(json.loads(row[0]) if row[0] else {}), **details}
                db.execute("UPDATE graph_attempts SET status='failed',error_code=?,details_json=? WHERE attempt_id=?",
                           (details["code"], encode(metadata), attempt_id))

    @retry_busy
    def record_failure(self, job, unit_id, details):
        with self.connect() as db:
            db.execute("UPDATE graph_unit_recovery SET failed=1,error_json=?,updated_at=? WHERE version=? AND unit_id=?",
                       (encode(details), now(), job["version"], unit_id))
            db.execute("INSERT INTO graph_events(job_id,code,level,created_at,details_json) VALUES(?,?,?,?,?)",
                       (job["job_id"], "graph_unit_deferred", "error", now(), encode({**details, "unit_id": unit_id, "phase": job["phase"]})))

    @retry_busy
    def clear_failure(self, version, unit_id):
        with self.connect() as db:
            db.execute("UPDATE graph_unit_recovery SET failed=0 WHERE version=? AND unit_id=?", (version, unit_id))

    def failures(self, version, offset=0, limit=20, include_skipped=False, phase=None):
        with self.connect() as db:
            condition = "(r.failed=1 OR (? AND EXISTS (SELECT 1 FROM graph_units u WHERE u.version=r.version AND u.unit_id=r.unit_id AND u.status='skipped')))"
            if phase:
                condition += " AND r.phase=?"
            params = (version, include_skipped, *([phase] if phase else []))
            rows = db.execute("SELECT r.*, (SELECT COUNT(*) FROM graph_attempts a WHERE a.version=r.version AND a.unit_id=r.unit_id) attempts "
                              ", (SELECT attempt_id FROM graph_attempts a WHERE a.version=r.version AND a.unit_id=r.unit_id ORDER BY rowid DESC LIMIT 1) latest_attempt_id "
                              "FROM graph_unit_recovery r WHERE version=? AND " + condition + " ORDER BY updated_at DESC,unit_id LIMIT ? OFFSET ?",
                              (*params, limit, offset)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM graph_unit_recovery r WHERE version=? AND " + condition, params).fetchone()[0]
        return {"items": [{"unit_id": row["unit_id"], "phase": row["phase"], "attempts": row["attempts"],
                           "round": row["round"], "updated_at": row["updated_at"],
                           "latest_attempt_id": row["latest_attempt_id"], "disposition": "pending" if row["failed"] else "skipped",
                           "location": json.loads(row["location_json"]) if row["location_json"] else None,
                           "error": json.loads(row["error_json"])} for row in rows],
                "offset": offset, "limit": limit, "total": total}

    def coverage(self, version, offset=0, limit=20):
        with self.connect() as db:
            row = db.execute("SELECT counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()
            counts = json.loads(row[0]) if row else {}
        ranges = counts.get("skipped_ranges", [])
        return {**coverage_summary(counts), "items": ranges[offset:offset + limit], "offset": offset, "limit": limit, "total": len(ranges)}

    @retry_busy
    def materialize(self, version: str, entities: list[dict], relations: list[dict]):
        with self.connect() as db:
            self.materialize_in(db, version, entities, relations)

    def materialize_in(self, db, version, entities, relations):
        """Materialize inside the caller's atomic snapshot transaction."""
        for table in ("graph_evidence_spans", "graph_evidence_groups", "graph_relations", "graph_mentions", "graph_aliases", "graph_entities"):
            db.execute(f"DELETE FROM {table} WHERE version=?", (version,))
        for e in entities:
            payload = {"aliases": e["aliases"]}
            payload.update({key: e[key] for key in ("name_forms", "person_name", "identity_evidence", "description") if key in e})
            db.execute("INSERT INTO graph_entities VALUES(?,?,?,?,?,?,?)", (version, e["id"], e["type"], e["name"], normalize(e["name"]), min(m["section_order"] for m in e["mentions"]), encode(payload)))
            for alias in dict.fromkeys([e["name"], *e["aliases"]]):
                db.execute("INSERT OR IGNORE INTO graph_aliases VALUES(?,?,?,?)", (version, e["id"], alias, normalize(alias)))
            for mention in e["mentions"]:
                mid = digest([mention["start_char"], mention["end_char"], e["type"]])
                db.execute("INSERT OR IGNORE INTO graph_mentions VALUES(?,?,?,?,?,?,?)", (version, mid, e["id"], mention["section_order"], mention["start_char"], mention["end_char"], encode(mention)))
        for r in relations:
            db.execute("INSERT INTO graph_relations VALUES(?,?,?,?,?,?,?)", (version, r["id"], r["source"], r["target"], r["type"], r["polarity"], r["statement_mode"]))
            for group in r["groups"]:
                evidence_hash = digest(sorted((s["start_char"], s["end_char"]) for s in group))
                gid = digest([r["id"], evidence_hash])
                db.execute("INSERT OR IGNORE INTO graph_evidence_groups VALUES(?,?,?,?,?,?)", (version, gid, r["id"], min(s["section_order"] for s in group), max(s["section_order"] for s in group), evidence_hash))
                for i, span in enumerate(group):
                    db.execute("INSERT OR IGNORE INTO graph_evidence_spans VALUES(?,?,?,?,?)", (version, gid, i, span["section_order"], encode(span)))
        counts = json.loads(db.execute("SELECT counts_json FROM graph_versions WHERE version=?", (version,)).fetchone()[0])
        counts.update(entity_count=len(entities), relation_count=len(relations))
        db.execute("UPDATE graph_versions SET counts_json=? WHERE version=?", (encode(counts), version))

    @retry_busy
    def publish(self, novel_id: str, version: str, job_id: str) -> bool:
        with self.connect() as db:
            if (db.execute("SELECT 1 FROM graph_units WHERE version=? AND status NOT IN ('completed','split','skipped') LIMIT 1", (version,)).fetchone()
                    or db.execute("SELECT 1 FROM graph_unit_recovery WHERE version=? AND failed=1 LIMIT 1", (version,)).fetchone()):
                raise GraphError("graph_units_pending", "存在未完成批次，无法发布图谱。")
            row = db.execute("SELECT stop_requested FROM graph_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row[0]:
                return False
            if not db.execute("SELECT 1 FROM graph_versions WHERE novel_id=? AND version=? AND state='staging'", (novel_id, version)).fetchone():
                raise ValueError("graph_version_not_staging")
            if db.execute("SELECT 1 FROM graph_units WHERE version=? AND status NOT IN ('completed','split','skipped') LIMIT 1", (version,)).fetchone():
                raise ValueError("graph_units_incomplete")
            if db.execute("SELECT 1 FROM graph_units u WHERE version=? AND status='skipped' AND NOT EXISTS "
                          "(SELECT 1 FROM graph_unit_decisions d WHERE d.version=u.version AND d.unit_id=u.unit_id AND d.input_hash=u.input_hash AND d.action='skip' "
                          "AND d.decision_id=(SELECT MAX(x.decision_id) FROM graph_unit_decisions x WHERE x.version=u.version AND x.unit_id=u.unit_id)) LIMIT 1", (version,)).fetchone():
                raise GraphError("graph_skip_conflict", "跳过批次缺少有效的人工处理记录，无法发布。")
            refresh_coverage(db, version)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("graph_foreign_key_failed")
            if db.execute("SELECT 1 FROM graph_source_mentions m WHERE m.version=? AND m.status='resolved' AND NOT EXISTS (SELECT 1 FROM graph_entities e WHERE e.version=m.version AND e.entity_id=m.entity_id) LIMIT 1", (version,)).fetchone():
                raise ValueError("graph_identity_binding_invalid")
            missing = db.execute("SELECT 1 FROM graph_relations r WHERE version=? AND NOT EXISTS (SELECT 1 FROM graph_evidence_groups g WHERE g.version=r.version AND g.relation_id=r.relation_id) LIMIT 1", (version,)).fetchone()
            if missing:
                raise ValueError("graph_evidence_missing")
            db.execute("UPDATE graph_versions SET state='superseded' WHERE novel_id=? AND state='published'", (novel_id,))
            db.execute("UPDATE graph_versions SET state='published',published_at=? WHERE novel_id=? AND version=? AND state='staging'", (now(), novel_id, version))
            db.execute("INSERT INTO graph_novels VALUES(?,?) ON CONFLICT(novel_id) DO UPDATE SET active_version=excluded.active_version", (novel_id, version))
            db.execute("UPDATE graph_jobs SET status='completed',updated_at=? WHERE job_id=?", (now(), job_id))
            base = db.execute("SELECT * FROM graph_build_bases WHERE version=?", (version,)).fetchone()
            db.execute("INSERT INTO graph_revisions(version,parent_version,operation,corrections,origin_job_id) VALUES(?,?,'build',?,?)",
                       (version, base["parent_version"] if base else None, base["corrections"] if base else "[]", job_id))
        return True
