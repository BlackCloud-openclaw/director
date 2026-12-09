"""迁移执行器测试：在 SQLite 上模拟"老库升级"，验证幂等与版本记录。"""
from sqlalchemy import create_engine, inspect, text

from db_migrations import run_migrations, MIGRATIONS


def _make_legacy_db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        # 模拟历史老库：assets 缺新列、keyframes 缺 referenced_assets
        conn.execute(text("CREATE TABLE assets (id INTEGER PRIMARY KEY, name VARCHAR(100), reference_image_path VARCHAR(500))"))
        conn.execute(text("CREATE TABLE shots (id INTEGER PRIMARY KEY, shot_no VARCHAR(20))"))
        conn.execute(text("CREATE TABLE keyframes (id INTEGER PRIMARY KEY, shot_id INTEGER, image_prompt TEXT)"))
        conn.execute(text("CREATE TABLE video_segments (id INTEGER PRIMARY KEY, shot_id INTEGER, start_frame_id INTEGER, end_frame_id INTEGER, video_path VARCHAR(500), review_status VARCHAR(20))"))
    return engine


def test_migrations_upgrade_legacy_and_idempotent():
    engine = _make_legacy_db()
    run_migrations(engine)
    run_migrations(engine)  # 第二次全部跳过，不应报错

    cols_a = {c["name"] for c in inspect(engine).get_columns("assets")}
    assert {"description", "image_prompt", "image_path", "review_status", "image_prompt_cn"} <= cols_a
    assert "reference_image_path" not in cols_a  # 已改名

    cols_k = {c["name"] for c in inspect(engine).get_columns("keyframes")}
    assert {"referenced_assets", "is_continuous", "image_prompt_cn", "referenced_asset_ids", "ai_review"} <= cols_k

    cols_s = {c["name"] for c in inspect(engine).get_columns("shots")}
    assert {"stitched_path", "narration"} <= cols_s  # v3：成片路径 + 旁白

    cols_v = {c["name"] for c in inspect(engine).get_columns("video_segments")}
    assert "ai_review" in cols_v  # v5：视频片段 AI 审核结果

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT version FROM schema_migrations ORDER BY version")).fetchall()
    assert [r[0] for r in rows] == [v for v, _d, _f in MIGRATIONS]


def test_migration_versions_unique_and_increasing():
    versions = [v for v, _d, _f in MIGRATIONS]
    assert versions == sorted(set(versions))
