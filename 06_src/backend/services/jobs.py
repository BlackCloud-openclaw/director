"""长任务管理：POST 立即返回 job_id，后台线程干活，前端轮询 /api/job/{id}。

原因：LLM 提取/分镜单次要 3-90 分钟，同步长连接会被浏览器/网络层中途掐断；
轮询请求全部 <1s，彻底免疫断连，且能给前端实时进度。

v2 变更：任务状态持久化到 jobs 表（原为进程内存 dict，重启即失忆）。
- 重启后历史任务仍可查询；启动时把孤儿 running 任务标记为 error。
- 支持协作式取消：POST /api/job/{id}/cancel 置 cancelled，批处理循环逐帧检查。
"""
import json
import logging
import uuid

from fastapi import HTTPException

from database import SessionLocal, Job, utcnow

logger = logging.getLogger("director.jobs")

TERMINAL_STATUSES = ("done", "error", "cancelled")


def _new_job(kind: str = "") -> str:
    jid = uuid.uuid4().hex[:12]
    db = SessionLocal()
    try:
        db.add(Job(id=jid, kind=kind, status="running", progress="正在启动..."))
        db.commit()
    finally:
        db.close()
    return jid


def _job_update(jid: str, **kw):
    if "result" in kw and not isinstance(kw["result"], (str, type(None))):
        kw["result"] = json.dumps(kw["result"], ensure_ascii=False)
    db = SessionLocal()
    try:
        job = db.get(Job, jid)
        if job:
            for k, v in kw.items():
                setattr(job, k, v)
            job.updated_at = utcnow()
            db.commit()
    finally:
        db.close()


def get_job_dict(jid: str):
    db = SessionLocal()
    try:
        job = db.get(Job, jid)
        if not job:
            return None
        result = None
        if job.result:
            try:
                result = json.loads(job.result)
            except Exception:
                result = job.result
        return {
            "id": job.id, "kind": job.kind, "status": job.status,
            "progress": job.progress or "", "message": job.message or "",
            "error": job.error, "result": result,
            "created": job.created_at.isoformat() if job.created_at else None,
        }
    finally:
        db.close()


def request_cancel(jid: str) -> bool:
    """协作式取消：仅 running 任务可取消，返回是否受理。"""
    db = SessionLocal()
    try:
        job = db.get(Job, jid)
        if not job or job.status != "running":
            return False
        job.status = "cancelled"
        job.progress = "已请求取消，等待当前步骤结束..."
        job.updated_at = utcnow()
        db.commit()
        return True
    finally:
        db.close()


def is_cancelled(jid: str) -> bool:
    db = SessionLocal()
    try:
        job = db.get(Job, jid)
        return bool(job and job.status == "cancelled")
    finally:
        db.close()


def reap_orphan_jobs():
    """启动时调用：后端重启意味着所有后台线程已死，把 running 任务标记为 error。"""
    db = SessionLocal()
    try:
        n = db.query(Job).filter(Job.status == "running").update(
            {"status": "error", "error": "服务重启，任务中断", "progress": ""},
            synchronize_session=False)
        db.commit()
        if n:
            logger.warning("回收 %s 个因重启而中断的任务", n)
    finally:
        db.close()


def _progress_cb(jid):
    def cb(msg: str):
        _job_update(jid, progress=msg)
    return cb


def _run_job(jid: str, fn, *args, **kwargs):
    try:
        result = fn(*args, **kwargs)
        message = result.pop("message", "") if isinstance(result, dict) else ""
        _job_update(jid, status="done", progress="完成", message=message, result=result)
    except HTTPException as e:
        _job_update(jid, status="error", error=e.detail or "处理失败")
    except Exception as e:
        logger.exception("任务 %s 内部错误", jid)
        _job_update(jid, status="error", error=f"内部错误: {e}")
