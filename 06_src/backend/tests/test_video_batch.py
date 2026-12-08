"""视频批处理测试：跳过已有片段 + 完整批次流程（mock ComfyUI 生成）。"""
import pytest

from database import SessionLocal, Shot, Keyframe, VideoSegment
from services.jobs import _new_job, get_job_dict
import api.routers as routers


@pytest.fixture
def shot_with_keyframes():
    db = SessionLocal()
    try:
        shot = Shot(project_name="视频测试", shot_no="S900", visual_desc="测试镜头")
        db.add(shot)
        db.flush()
        kfs = []
        for seq in (1, 2, 3):
            kf = Keyframe(shot_id=shot.id, sequence_no=seq, image_prompt=f"p{seq}",
                          image_path=f"generated/kf_{seq}.png", is_continuous=True)
            db.add(kf)
            kfs.append(kf)
        db.commit()
        yield shot.id, [k.id for k in kfs]
    finally:
        db.close()


def test_video_batch_skips_existing_segments(shot_with_keyframes, monkeypatch):
    shot_id, kf_ids = shot_with_keyframes
    # 预置：KF1-KF2 已有成片
    db = SessionLocal()
    try:
        db.add(VideoSegment(shot_id=shot_id, start_frame_id=kf_ids[0],
                            end_frame_id=kf_ids[1], video_path="video/existing.mp4"))
        db.commit()
    finally:
        db.close()

    calls = []

    def fake_generate(shot, start_kf, end_kf):
        calls.append((start_kf.id, end_kf.id))
        return f"video/fake_{start_kf.id}_{end_kf.id}.mp4"

    monkeypatch.setattr(routers, "_generate_video_segment", fake_generate)

    jid = _new_job("batch_videos")
    routers.run_video_batch(jid, shot_id)

    # 只生成缺失的 KF2-KF3，KF1-KF2 被跳过
    assert calls == [(kf_ids[1], kf_ids[2])]
    job = get_job_dict(jid)
    assert job["status"] == "done"
    assert job["result"]["skipped"] == 1
    assert len(job["result"]["ok"]) == 1
    assert "跳过已有 1 段" in job["message"]


def test_video_batch_all_existing_is_noop(shot_with_keyframes, monkeypatch):
    shot_id, kf_ids = shot_with_keyframes
    db = SessionLocal()
    try:
        for i in range(2):
            db.add(VideoSegment(shot_id=shot_id, start_frame_id=kf_ids[i],
                                end_frame_id=kf_ids[i + 1], video_path=f"video/e{i}.mp4"))
        db.commit()
    finally:
        db.close()

    def boom(*a, **k):
        raise AssertionError("不应调用生成")

    monkeypatch.setattr(routers, "_generate_video_segment", boom)

    jid = _new_job("batch_videos")
    routers.run_video_batch(jid, shot_id)
    job = get_job_dict(jid)
    assert job["status"] == "done"
    assert job["result"]["skipped"] == 2
    assert job["result"]["ok"] == []


def test_video_batch_records_failure(shot_with_keyframes, monkeypatch):
    shot_id, kf_ids = shot_with_keyframes

    def flaky(shot, start_kf, end_kf):
        raise RuntimeError("ComfyUI 炸了")

    monkeypatch.setattr(routers, "_generate_video_segment", flaky)

    jid = _new_job("batch_videos")
    routers.run_video_batch(jid, shot_id)
    job = get_job_dict(jid)
    assert job["status"] == "done"
    assert len(job["result"]["failed"]) == 2
    assert "失败 2 段" in job["message"]


def test_single_segment_regenerate_updates_in_place(shot_with_keyframes, monkeypatch):
    shot_id, kf_ids = shot_with_keyframes
    db = SessionLocal()
    try:
        seg = VideoSegment(shot_id=shot_id, start_frame_id=kf_ids[0], end_frame_id=kf_ids[1],
                           video_path="video/old.mp4", review_status="approved")
        db.add(seg)
        db.commit()
        seg_id = seg.id
    finally:
        db.close()

    monkeypatch.setattr(routers, "_generate_video_segment", lambda shot, s, e: "video/new.mp4")

    jid = _new_job("regenerate_video")
    routers._run_single_video_job(jid, seg_id)

    job = get_job_dict(jid)
    assert job["status"] == "done"
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, seg_id)
        assert seg.video_path == "video/new.mp4"       # 原地更新，不产生新行
        assert seg.review_status == "pending"          # 内容已变 → 回到待审
    finally:
        db.close()


def test_video_segments_endpoint_frame_numbers_and_order(shot_with_keyframes):
    shot_id, kf_ids = shot_with_keyframes
    db = SessionLocal()
    try:
        # 故意乱序插入：先 KF2-KF3，再 KF1-KF2
        for a, b in ((kf_ids[1], kf_ids[2]), (kf_ids[0], kf_ids[1])):
            db.add(VideoSegment(shot_id=shot_id, start_frame_id=a, end_frame_id=b,
                                video_path=f"video/{a}_{b}.mp4"))
        db.commit()
    finally:
        db.close()

    data = routers.get_shot_video_segments(shot_id)
    segs = data["video_segments"]
    assert [s["start_frame_no"] for s in segs] == [1, 2]   # 按起始帧排序
    assert segs[0]["end_frame_no"] == 2
    assert segs[1]["start_frame_no"] == 2
