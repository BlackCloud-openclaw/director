"""长任务管理（从 main.py 拆分）：POST 立即返回 job_id，后台线程干活，前端轮询 /api/job/{id}。
原因：LLM 提取/分镜单次要 3-90 分钟，同步长连接会被浏览器/网络层中途掐断；
轮询请求全部 <1s，彻底免疫断连，且能给前端实时进度。"""
import threading
import time
import uuid

from fastapi import HTTPException

_JOBS = {}
_JOBS_LOCK = threading.Lock()


def _new_job() -> str:
    jid = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        now = time.time()
        # 只清理 1 小时前已结束的旧任务；运行中的任务绝不回收
        for k in [k for k, v in _JOBS.items()
                  if now - v["created"] > 3600 and v.get("status") in ("done", "error")]:
            _JOBS.pop(k, None)
        _JOBS[jid] = {"status": "running", "progress": "正在启动...", "message": "",
                      "error": None, "result": None, "created": now}
    return jid


def _job_update(jid: str, **kw):
    with _JOBS_LOCK:
        job = _JOBS.get(jid)
        if job:
            job.update(kw)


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
        print(f"❌ 任务 {jid} 内部错误: {e}")
        _job_update(jid, status="error", error=f"内部错误: {e}")
