"""FastAPI 入口（薄壳）。"""
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import inspect as sa_inspect, text

from database import engine, Base, SessionLocal, Asset, AssetVariant
from api.routers import router
from services.comfyui_service import ASSETS_DIR, GENERATED_DIR, _clips_video_dir

def migrate_schema():
    insp = sa_inspect(engine)
    tables = insp.get_table_names()
    # 数据库迁移逻辑保持不变
    if "assets" in tables:
        cols = {c["name"] for c in insp.get_columns("assets")}
        with engine.begin() as conn:
            if "description" not in cols: conn.execute(text("ALTER TABLE assets ADD COLUMN description TEXT"))
            if "image_prompt" not in cols: conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt TEXT"))
            if "image_path" not in cols:
                if "reference_image_path" in cols: conn.execute(text("ALTER TABLE assets RENAME COLUMN reference_image_path TO image_path"))
                else: conn.execute(text("ALTER TABLE assets ADD COLUMN image_path VARCHAR(500) DEFAULT ''"))
            if "review_status" not in cols: conn.execute(text("ALTER TABLE assets ADD COLUMN review_status VARCHAR(20) DEFAULT 'pending'"))
            if "image_prompt_cn" not in cols: conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt_cn TEXT DEFAULT ''"))
    if "shots" in tables:
        scols = {c["name"] for c in insp.get_columns("shots")}
        with engine.begin() as conn:
            if "duration" not in scols: conn.execute(text("ALTER TABLE shots ADD COLUMN duration INTEGER DEFAULT 5"))
            if "source_text" not in scols: conn.execute(text("ALTER TABLE shots ADD COLUMN source_text TEXT DEFAULT ''"))
    if "keyframes" in tables:
        kcols = {c["name"] for c in insp.get_columns("keyframes")}
        with engine.begin() as conn:
            if "referenced_assets" not in kcols: conn.execute(text("ALTER TABLE keyframes ADD COLUMN referenced_assets VARCHAR(500) DEFAULT ''"))
            if "is_continuous" not in kcols: conn.execute(text("ALTER TABLE keyframes ADD COLUMN is_continuous BOOLEAN DEFAULT TRUE"))
            if "image_prompt_cn" not in kcols: conn.execute(text("ALTER TABLE keyframes ADD COLUMN image_prompt_cn TEXT DEFAULT ''"))

Base.metadata.create_all(bind=engine)
migrate_schema()

app = FastAPI(title="Director API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(router)

os.makedirs(GENERATED_DIR, exist_ok=True)
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
os.makedirs(_clips_video_dir(), exist_ok=True)
app.mount("/clips", StaticFiles(directory=_clips_video_dir()), name="clips")