"""轻量级版本化迁移执行器（替代 main.py 里的手写 migrate_schema）。

- schema_migrations 表记录已应用的版本号，每个迁移只跑一次；
- 每个迁移函数必须幂等（先探测再改），保证在"老库直接升级"场景下安全；
- 新表仍由 Base.metadata.create_all 负责，迁移只管对既有表的 ALTER。
未来若引入 Alembic，把这些迁移固化为 baseline 即可平滑切换。
"""
import logging
from datetime import datetime, timezone

from sqlalchemy import inspect as sa_inspect, text

logger = logging.getLogger("director.migrations")


def _columns(insp, table):
    return {c["name"] for c in insp.get_columns(table)}


def _m1_align_legacy_schema(engine):
    """v1：把历史上散落的 ALTER TABLE 收敛为一条基线迁移（全部幂等）。"""
    insp = sa_inspect(engine)
    tables = insp.get_table_names()
    with engine.begin() as conn:
        if "assets" in tables:
            cols = _columns(insp, "assets")
            if "description" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN description TEXT"))
            if "image_prompt" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt TEXT"))
            if "image_path" not in cols:
                if "reference_image_path" in cols:
                    conn.execute(text("ALTER TABLE assets RENAME COLUMN reference_image_path TO image_path"))
                else:
                    conn.execute(text("ALTER TABLE assets ADD COLUMN image_path VARCHAR(500) DEFAULT ''"))
            if "review_status" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN review_status VARCHAR(20) DEFAULT 'pending'"))
            if "image_prompt_cn" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt_cn TEXT DEFAULT ''"))
        if "shots" in tables:
            scols = _columns(insp, "shots")
            if "duration" not in scols:
                conn.execute(text("ALTER TABLE shots ADD COLUMN duration INTEGER DEFAULT 5"))
            if "source_text" not in scols:
                conn.execute(text("ALTER TABLE shots ADD COLUMN source_text TEXT DEFAULT ''"))
        if "keyframes" in tables:
            kcols = _columns(insp, "keyframes")
            if "referenced_assets" not in kcols:
                conn.execute(text("ALTER TABLE keyframes ADD COLUMN referenced_assets VARCHAR(500) DEFAULT ''"))
            if "is_continuous" not in kcols:
                conn.execute(text("ALTER TABLE keyframes ADD COLUMN is_continuous BOOLEAN DEFAULT TRUE"))
            if "image_prompt_cn" not in kcols:
                conn.execute(text("ALTER TABLE keyframes ADD COLUMN image_prompt_cn TEXT DEFAULT ''"))


def _m2_keyframe_referenced_ids(engine):
    """v2：关键帧垫图资产从"仅名字字符串"升级为"ID + 名字"双轨，避免改名/合并后错配。"""
    insp = sa_inspect(engine)
    if "keyframes" not in insp.get_table_names():
        return
    if "referenced_asset_ids" not in _columns(insp, "keyframes"):
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE keyframes ADD COLUMN referenced_asset_ids VARCHAR(500) DEFAULT ''"))


def _m3_shot_stitch_and_narration(engine):
    """v3：shots 增加拼接成片路径（功能：视频片段拼接）与旁白文本（功能：台词/旁白提取）。"""
    insp = sa_inspect(engine)
    if "shots" not in insp.get_table_names():
        return
    cols = _columns(insp, "shots")
    with engine.begin() as conn:
        if "stitched_path" not in cols:
            conn.execute(text("ALTER TABLE shots ADD COLUMN stitched_path VARCHAR(500) DEFAULT ''"))
        if "narration" not in cols:
            conn.execute(text("ALTER TABLE shots ADD COLUMN narration TEXT DEFAULT ''"))


def _m4_keyframe_ai_review(engine):
    """v4：关键帧增加 AI 视觉审核结果列（JSON 字符串，空=未审核）。"""
    insp = sa_inspect(engine)
    if "keyframes" not in insp.get_table_names():
        return
    if "ai_review" not in _columns(insp, "keyframes"):
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE keyframes ADD COLUMN ai_review TEXT DEFAULT ''"))


def _m5_video_segment_ai_review(engine):
    """v5：视频片段增加 AI 视觉审核结果列（JSON 字符串，空=未审核）。"""
    insp = sa_inspect(engine)
    if "video_segments" not in insp.get_table_names():
        return
    if "ai_review" not in _columns(insp, "video_segments"):
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE video_segments ADD COLUMN ai_review TEXT DEFAULT ''"))


# 版本号必须单调递增；新迁移追加到末尾。
MIGRATIONS = [
    (1, "对齐历史遗留 schema（原 main.migrate_schema）", _m1_align_legacy_schema),
    (2, "keyframes 增加 referenced_asset_ids", _m2_keyframe_referenced_ids),
    (3, "shots 增加 stitched_path / narration", _m3_shot_stitch_and_narration),
    (4, "keyframes 增加 ai_review", _m4_keyframe_ai_review),
    (5, "video_segments 增加 ai_review", _m5_video_segment_ai_review),
]


def run_migrations(engine):
    """建 schema_migrations 表并依序执行未应用的迁移。"""
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version INTEGER PRIMARY KEY,"
            " description VARCHAR(200) DEFAULT '',"
            " applied_at TIMESTAMP)"
        ))
    insp = sa_inspect(engine)
    if "schema_migrations" in insp.get_table_names():
        with engine.begin() as conn:
            applied = {row[0] for row in conn.execute(text("SELECT version FROM schema_migrations"))}
    else:
        applied = set()

    for version, desc, fn in MIGRATIONS:
        if version in applied:
            continue
        logger.info("应用迁移 v%s：%s", version, desc)
        fn(engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO schema_migrations (version, description, applied_at) "
                              "VALUES (:v, :d, :t)"),
                         {"v": version, "d": desc[:200], "t": datetime.now(timezone.utc).replace(tzinfo=None)})
    logger.info("数据库迁移完成，当前版本 v%s", MIGRATIONS[-1][0] if MIGRATIONS else 0)
