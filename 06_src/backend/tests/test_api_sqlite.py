# SQLite 上的 API 层测试：验证分镜列表计数（N+1 优化后）与资产部分更新语义。
# DATABASE_URL 由 conftest 在导入任何后端模块之前统一设置为临时 SQLite。
import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from database import Base, engine, SessionLocal, Asset, Shot, Keyframe  # noqa: E402
from api.routers import get_shots, update_asset_info  # noqa: E402
from models.schemas import AssetUpdate, GcOrphansRequest  # noqa: E402

Base.metadata.create_all(bind=engine)


def _seed():
    db = SessionLocal()
    try:
        s1 = Shot(project_name="P", shot_no="S001")
        s2 = Shot(project_name="P", shot_no="S002")
        db.add_all([s1, s2])
        db.flush()
        for _ in range(3):
            db.add(Keyframe(shot_id=s1.id, image_prompt="x"))
        db.add(Keyframe(shot_id=s2.id, image_prompt="y"))
        db.add(Asset(project_name="P", asset_type="character", name="焦飞",
                     description="旧描述", image_prompt="old prompt"))
        db.commit()
    finally:
        db.close()


_seed()


def test_get_shots_keyframe_counts():
    rows = get_shots()
    by_no = {r["shot_no"]: r for r in rows}
    assert by_no["S001"]["keyframe_count"] == 3
    assert by_no["S002"]["keyframe_count"] == 1


def test_update_asset_only_touches_sent_fields():
    db = SessionLocal()
    try:
        aid = db.query(Asset).filter(Asset.name == "焦飞").first().id
    finally:
        db.close()
    update_asset_info(aid, AssetUpdate(name="蓝犁"))
    db = SessionLocal()
    try:
        a = db.get(Asset, aid)
        assert a.name == "蓝犁"
        assert a.description == "旧描述"      # 未传字段保持原值（exclude_unset 语义）
        assert a.image_prompt == "old prompt"
    finally:
        db.close()


def test_update_asset_missing_returns_404():
    with pytest.raises(HTTPException) as ei:
        update_asset_info(999999, AssetUpdate(name="x"))
    assert ei.value.status_code == 404


def test_gc_request_defaults_are_safe():
    req = GcOrphansRequest()
    assert req.dry_run is True          # 默认只演练，不误删
    assert req.older_than_days == 7
