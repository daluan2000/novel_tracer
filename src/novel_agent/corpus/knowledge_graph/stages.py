"""Shared stage boundaries and conservative results for human-skipped requests."""
from __future__ import annotations

STAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS graph_stage_progress (
 job_id TEXT PRIMARY KEY REFERENCES graph_jobs(job_id), stage INTEGER NOT NULL)"""

PHASE_STAGE = {"extracting": 0, "materializing": 1, "publishing": 2}
IMPACTS = {"extracting": "不加入此范围的抽取结果。"}
SKIPPED = {"human_skipped": True}


def unit_phase(unit_id):
    return "extracting" if unit_id.startswith("extract:") else None


def current_stage(db, job):
    saved = db.execute("SELECT stage FROM graph_stage_progress WHERE job_id=?", (job["job_id"],)).fetchone()
    return max(PHASE_STAGE[job["phase"]], saved[0] if saved else -1)


def permissions(db, novel_id, job_id, version, unit_id):
    job = db.execute("SELECT j.*,v.state FROM graph_jobs j JOIN graph_versions v USING(version) "
                     "WHERE j.novel_id=? AND j.job_id=?", (novel_id, job_id)).fetchone()
    latest = db.execute("SELECT job_id FROM graph_jobs WHERE novel_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                        (novel_id,)).fetchone()
    unit = db.execute("SELECT * FROM graph_units WHERE version=? AND unit_id=?", (version, unit_id)).fetchone()
    blocked = None
    if not job or job["version"] != version or not latest or latest[0] != job_id:
        blocked = "仅当前构建任务可处理跳过。"
    elif job["state"] != "staging":
        blocked = "此版本已结束构建，人工处理记录只读。"
    elif job["status"] not in {"failed", "stopped"}:
        blocked = "构建仍在运行，请先停止构建。"
    elif not unit or unit_phase(unit_id) is None or not unit["input_hash"]:
        blocked = "此记录不是可跳过的模型请求批次。"
    elif current_stage(db, job) != PHASE_STAGE["extracting"]:
        blocked = "已进入后续阶段，此阶段的记录只读；补全需要重新构建。"
    failure = db.execute("SELECT 1 FROM graph_unit_recovery WHERE version=? AND unit_id=? AND failed=1",
                         (version, unit_id)).fetchone()
    decision = db.execute("SELECT * FROM graph_unit_decisions WHERE version=? AND unit_id=? ORDER BY decision_id DESC LIMIT 1",
                          (version, unit_id)).fetchone()
    skipped = bool(unit and unit["status"] == "skipped" and decision and decision["action"] == "skip"
                   and decision["input_hash"] == unit["input_hash"])
    skip_reason = blocked or ("此批次已经人工跳过。" if skipped else
                             None if unit and unit["status"] == "pending" and failure else "仅失败的叶子批次可跳过。")
    undo_reason = blocked or (None if skipped else "此批次没有可撤销的跳过决定。")
    return {"can_skip": skip_reason is None, "can_undo": undo_reason is None,
            "skip_blocked_reason": skip_reason, "undo_blocked_reason": undo_reason}
