"""HTTP 集成测试（TestClient + 临时 SQLite）：验证路由装配、审核闭环与探活。

conftest 已把 DATABASE_URL 指到临时 SQLite，main 导入时自动建表+迁移。
"""
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402  （导入即完成 create_all / run_migrations / reap）
from database import SessionLocal, Asset, Shot, Keyframe  # noqa: E402

client = TestClient(main.app)


@pytest.fixture(scope="module")
def seeded():
    db = SessionLocal()
    try:
        asset = Asset(project_name="测试项目", asset_type="character", name="焦飞", description="少年")
        shot = Shot(project_name="测试项目", shot_no="S001", visual_desc="破庙内景")
        db.add_all([asset, shot])
        db.flush()
        kf = Keyframe(shot_id=shot.id, sequence_no=1, image_prompt="p1", image_prompt_cn="第一帧")
        db.add(kf)
        db.commit()
        yield {"asset_id": asset.id, "shot_id": shot.id, "kf_id": kf.id}
    finally:
        db.close()


def test_healthz(seeded):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json()["status"] in ("ok", "degraded")


def test_config_endpoint(seeded):
    r = client.get("/api/config")
    assert r.status_code == 200
    assert "project_name" in r.json()


def test_assets_list_and_review_flow(seeded):
    r = client.get("/api/assets")
    assert r.status_code == 200
    names = [a["name"] for a in r.json()]
    assert "焦飞" in names

    aid = seeded["asset_id"]
    r = client.post(f"/api/assets/{aid}/review", json={"status": "approved"})
    assert r.status_code == 200
    assert r.json()["review_status"] == "approved"

    r = client.post(f"/api/assets/{aid}/review", json={"status": "bogus"})
    assert r.status_code == 400


def test_shots_include_keyframe_count(seeded):
    r = client.get("/api/shots")
    assert r.status_code == 200
    rows = {s["shot_no"]: s for s in r.json()}
    assert rows["S001"]["keyframe_count"] == 1


def test_shot_keyframes_and_segments(seeded):
    sid = seeded["shot_id"]
    r = client.get(f"/api/shots/{sid}/keyframes")
    assert r.status_code == 200
    assert len(r.json()["keyframes"]) == 1

    r = client.get(f"/api/shots/{sid}/video_segments")
    assert r.status_code == 200
    assert r.json()["video_segments"] == []


def test_job_404():
    r = client.get("/api/job/nonexistent")
    assert r.status_code == 404


def test_regenerate_missing_segment_404(seeded):
    r = client.post("/api/video_segments/999999/regenerate")
    assert r.status_code == 404


def test_shot_update_partial_and_clamp(seeded):
    sid = seeded["shot_id"]
    r = client.post(f"/api/shots/{sid}/update", json={"visual_desc": " 新描述 "})
    assert r.status_code == 200

    from database import Shot as _Shot
    db = SessionLocal()
    try:
        s = db.get(_Shot, sid)
        assert s.visual_desc == "新描述"     # 已 strip
        assert s.duration == 5               # 未传字段不动
    finally:
        db.close()

    r = client.post(f"/api/shots/{sid}/update", json={"duration": 999})
    assert r.status_code == 200
    db = SessionLocal()
    try:
        s = db.get(_Shot, sid)
        assert s.duration == 60              # 上限钳制
        assert s.visual_desc == "新描述"     # 仍不受影响
    finally:
        db.close()


def test_shot_update_404(seeded):
    r = client.post("/api/shots/999999/update", json={"visual_desc": "x"})
    assert r.status_code == 404


def test_keyframe_prompt_update_partial(seeded):
    kid = seeded["kf_id"]
    r = client.post(f"/api/keyframes/{kid}/update", json={"image_prompt": " refined prompt "})
    assert r.status_code == 200

    from database import Keyframe as _Keyframe
    db = SessionLocal()
    try:
        kf = db.get(_Keyframe, kid)
        assert kf.image_prompt == "refined prompt"   # 已 strip
        assert kf.image_prompt_cn == "第一帧"         # 未传字段不动
    finally:
        db.close()


def test_keyframe_prompt_update_404(seeded):
    r = client.post("/api/keyframes/999999/update", json={"image_prompt": "x"})
    assert r.status_code == 404


def test_keyframe_is_continuous_toggle(seeded):
    kid = seeded["kf_id"]
    r = client.post(f"/api/keyframes/{kid}/update", json={"is_continuous": False})
    assert r.status_code == 200

    from database import Keyframe as _Keyframe
    db = SessionLocal()
    try:
        kf = db.get(_Keyframe, kid)
        assert kf.is_continuous is False
    finally:
        db.close()

    # null / 未传 均不修改
    r = client.post(f"/api/keyframes/{kid}/update", json={})
    assert r.status_code == 200
    db = SessionLocal()
    try:
        kf = db.get(_Keyframe, kid)
        assert kf.is_continuous is False
    finally:
        db.close()


def test_stitch_missing_shot_404(seeded):
    r = client.post("/api/shots/999999/stitch")
    assert r.status_code == 404


def test_shot_update_narration(seeded):
    sid = seeded["shot_id"]
    r = client.post(f"/api/shots/{sid}/update", json={"narration": " 夜风吹过破庙。 "})
    assert r.status_code == 200

    from database import Shot as _Shot
    db = SessionLocal()
    try:
        s = db.get(_Shot, sid)
        assert s.narration == "夜风吹过破庙。"
    finally:
        db.close()

    # /api/shots 列表应带回 narration 与 stitched_path 字段
    r = client.get("/api/shots")
    row = next(s for s in r.json() if s["id"] == sid)
    assert row["narration"] == "夜风吹过破庙。"
    assert "stitched_path" in row


def test_visual_review_endpoints_404(seeded):
    assert client.post("/api/keyframes/999999/visual-review").status_code == 404
    assert client.post("/api/shots/999999/visual-review").status_code == 404
    assert client.post("/api/video_segments/999999/visual-review").status_code == 404
    assert client.post("/api/shots/999999/visual-review-segments").status_code == 404
