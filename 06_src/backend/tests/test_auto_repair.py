"""镜头成片自动修复重剪测试（mock ComfyUI 生成与 ffmpeg 拼接）。"""

import pytest

import config
from database import Base, Keyframe, SessionLocal, Shot, VideoSegment, engine
from services import video_stitch as vs

Base.metadata.create_all(bind=engine)


@pytest.fixture
def repair_env(tmp_path, monkeypatch):
    """镜头 + 3 关键帧（2 个连续帧对）；pair1 片段文件完好，pair2 行存在但文件缺失。"""
    monkeypatch.setattr(config, "CLIPS_VIDEO_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        shot = Shot(project_name="修复测试", shot_no="S600", review_status="approved")
        db.add(shot)
        db.flush()
        kfs = []
        for seq in (1, 2, 3):
            kf = Keyframe(shot_id=shot.id, sequence_no=seq, image_prompt=f"p{seq}",
                          image_path=f"generated/kf{seq}.png", is_continuous=True)
            db.add(kf)
            kfs.append(kf)
        db.flush()
        with open(tmp_path / "good.mp4", "wb") as f:
            f.write(b"x" * 100)
        db.add(VideoSegment(shot_id=shot.id, start_frame_id=kfs[0].id,
                            end_frame_id=kfs[1].id, video_path="video/good.mp4"))
        db.add(VideoSegment(shot_id=shot.id, start_frame_id=kfs[1].id,
                            end_frame_id=kfs[2].id, video_path="video/lost.mp4"))  # 文件不存在
        db.commit()
        yield {"shot_id": shot.id, "kf_ids": [k.id for k in kfs], "tmp": tmp_path}
    finally:
        db.close()


def _mock_stitch(monkeypatch):
    monkeypatch.setattr(vs, "stitch_shot_videos",
                        lambda shot_id: {"stitched_path": f"video/shot_{shot_id}_t.mp4", "segments": 2})


def test_auto_repair_regenerates_missing_and_resets_review(repair_env, monkeypatch):
    env = repair_env
    _mock_stitch(monkeypatch)
    calls = []

    def fake_gen(shot, sk, ek):
        calls.append((sk.id, ek.id))
        return "video/regen.mp4"

    monkeypatch.setattr(vs, "_generate_video_segment", fake_gen)

    result = vs.auto_repair_shot(env["shot_id"])

    # 完好的 pair1 保留；缺失文件的 pair2 原地重生成
    assert result["kept"] == 1 and result["regenerated"] == 1 and result["failed"] == []
    assert calls == [(env["kf_ids"][1], env["kf_ids"][2])]
    assert result["stitched_path"].endswith(".mp4")

    db = SessionLocal()
    try:
        segs = {(s.start_frame_id, s.end_frame_id): s
                for s in db.query(VideoSegment).filter(VideoSegment.shot_id == env["shot_id"]).all()}
        assert segs[(env["kf_ids"][1], env["kf_ids"][2])].video_path == "video/regen.mp4"  # 原地更新
        shot = db.get(Shot, env["shot_id"])
        assert shot.review_status == "pending"   # 内容已变 → 回到待审
    finally:
        db.close()


def test_auto_repair_failure_clears_bad_path(repair_env, monkeypatch):
    env = repair_env
    _mock_stitch(monkeypatch)

    def boom(shot, sk, ek):
        raise RuntimeError("ComfyUI 挂了")

    monkeypatch.setattr(vs, "_generate_video_segment", boom)

    result = vs.auto_repair_shot(env["shot_id"])
    assert result["kept"] == 1 and result["regenerated"] == 0 and len(result["failed"]) == 1

    db = SessionLocal()
    try:
        seg = db.query(VideoSegment).filter(
            VideoSegment.shot_id == env["shot_id"],
            VideoSegment.start_frame_id == env["kf_ids"][1]).first()
        assert seg.video_path == ""   # 坏路径被清空：拼接跳过、下次修复重试
    finally:
        db.close()


def test_auto_repair_no_continuous_pairs(repair_env, monkeypatch):
    env = repair_env
    db = SessionLocal()
    try:
        for kf in db.query(Keyframe).filter(Keyframe.shot_id == env["shot_id"]).all():
            kf.is_continuous = False
        db.commit()
    finally:
        db.close()
    with pytest.raises(ValueError, match="没有可用的连续关键帧对"):
        vs.auto_repair_shot(env["shot_id"])


def test_auto_repair_endpoint_404():
    from fastapi.testclient import TestClient

    import main
    client = TestClient(main.app)
    assert client.post("/api/shots/999999/auto-repair").status_code == 404
