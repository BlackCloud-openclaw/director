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
        db.add(Keyframe(shot_id=shot.id, sequence_no=1, image_prompt="p1"))
        db.commit()
        yield {"asset_id": asset.id, "shot_id": shot.id}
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
