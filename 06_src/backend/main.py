"""FastAPI 入口（薄壳）：只做装配，不写业务。

启动顺序：建表(create_all) → 版本化迁移(run_migrations) → 回收孤儿任务(reap_orphan_jobs)。
schema 演进一律走 db_migrations.MIGRATIONS，禁止再往这里塞 ALTER TABLE。
"""
import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

import config
from auth import AuthMiddleware
from database import engine, Base, SessionLocal
from db_migrations import run_migrations
from api.routers import router
from services.comfyui_service import ASSETS_DIR, GENERATED_DIR, _clips_video_dir
from services.jobs import reap_orphan_jobs

logger = logging.getLogger("director.main")

Base.metadata.create_all(bind=engine)
run_migrations(engine)
reap_orphan_jobs()

os.makedirs(GENERATED_DIR, exist_ok=True)
_clips_video_dir()

app = FastAPI(title="Director API")

# 可选 Bearer Token 认证（DIRECTOR_API_TOKEN 为空时自动放行，兼容本地开发）
if config.API_TOKEN:
    app.add_middleware(AuthMiddleware)
    logger.info("API 认证已启用（DIRECTOR_API_TOKEN）")
else:
    logger.warning("API 认证未启用：生产环境请在 .env 中设置 DIRECTOR_API_TOKEN")

# CORS 仅在显式配置 DIRECTOR_CORS_ORIGINS 时启用（前端经 Nginx 同源反代，默认无需跨域）
if config.CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])
    logger.info("CORS 已启用，白名单: %s", config.CORS_ORIGINS)
app.include_router(router)

app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
app.mount("/clips", StaticFiles(directory=_clips_video_dir()), name="clips")


@app.get("/healthz")
def healthz():
    """存活 + 依赖探活（docker healthcheck / 运维使用，无需认证）。"""
    try:
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
    except Exception as e:
        return {"status": "degraded", "db": f"error: {e}"}
    return {"status": "ok", "db": "ok"}
