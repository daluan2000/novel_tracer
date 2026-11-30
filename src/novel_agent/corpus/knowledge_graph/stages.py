"""Shared stage boundaries and conservative results for human-skipped requests."""
from __future__ import annotations

STAGE_SCHEMA = """CREATE TABLE IF NOT EXISTS graph_stage_progress (
 job_id TEXT PRIMARY KEY REFERENCES graph_jobs(job_id), stage INTEGER NOT NULL)"""

PHASES = {"extract": "extracting", "catalog": "cataloging", "link": "linking",
          "audit": "auditing", "resolve": "resolving"}
PHASE_STAGE = {"extracting": 0, "cataloging": 1, "resolving": 1, "auditing": 2,
               "linking": 3, "materializing": 5, "publishing": 6}
IMPACTS = {
    "extracting": "不加入此范围的抽取结果。",
    "cataloging": "不采用此批次的模型身份提议，未确认身份保留为待确认。",
    "linking": "相关提及保留为待确认，不生成缺少确认端点的关系。",
    "auditing": "保留复核前的有效身份；需要复核的绑定保留为待确认。",
    "resolving": "不执行此批次的身份合并，保留身份区分。",
}
SKIPPED = {"human_skipped": True}


def unit_phase(unit_id):
    return PHASES.get(unit_id.split(":", 1)[0])


def unit_stage(unit_id):
    return 4 if unit_id.startswith("audit:binding:") else PHASE_STAGE.get(unit_phase(unit_id), -1)


def current_stage(db, job):
    saved = db.execute("SELECT stage FROM graph_stage_progress WHERE job_id=?", (job["job_id"],)).fetchone()
    stage = PHASE_STAGE.get(job["phase"], -1)
    if job["phase"] == "auditing" and db.execute(
            "SELECT 1 FROM graph_unit_recovery WHERE version=? AND failed=1 AND unit_id LIKE 'audit:binding:%'",
            (job["version"],)).fetchone():
        stage = 4
    return max(stage, saved[0] if saved else -1)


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
    elif unit_stage(unit_id) != current_stage(db, job):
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


def skipped_result(schema, payload):
    """Return uncertainty, never synthesize a successful semantic decision."""
    name = schema.__name__
    if name == "BatchResolutionDecision":
        return schema.model_validate({"decisions": [{"entity_ref": e["entity_ref"], "decision": "ambiguous"}
                                                   for e in payload["entities"]]})
    if name == "ResolutionDecision":
        return schema.model_validate({"decision": "ambiguous"})
    return schema.model_validate({})
