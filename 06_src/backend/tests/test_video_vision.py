"""视频片段 AI 视觉审核测试：时长解析、提示词构造、真实 ffmpeg 抽帧、mock 全流程、批量跳过。"""
import json
import os

import pytest
from database import Base, engine, SessionLocal, Shot, Keyframe, VideoSegment
from services import vision_review as vr
from services.storyboard_service import video_segment_to_dict
import api.routers as routers

Base.metadata.create_all(bind=engine)


# ---------------- _parse_duration ----------------

def test_parse_duration_ok():
    stderr = "  Duration: 00:00:12.50, start: 0.000000, bitrate: N/A\n"
    assert vr._parse_duration(stderr) == pytest.approx(12.5)
    stderr_hms = "Duration: 01:02:03.04, total size:"
    assert vr._parse_duration(stderr_hms) == pytest.approx(3723.04)


def test_parse_duration_missing():
    assert vr._parse_duration("no duration here") is None
    assert vr._parse_duration("") is None
    assert vr._parse_duration(None) is None


# ---------------- build_segment_review_prompt ----------------

def test_build_segment_prompt_contains_context():
    p = vr.build_segment_review_prompt(
        {"scene_name": "破庙", "characters": '["焦飞"]', "visual_desc": "夜戏"},
        {"frame_count": 4, "start_no": 1, "end_no": 2,
         "start_prompt": "boy in temple", "start_prompt_cn": "少年入庙",
         "end_prompt": "boy turns", "end_prompt_cn": "少年回头", "is_continuous": True},
    )
    assert "破庙" in p and "焦飞" in p and "夜戏" in p
    assert "少年入庙" in p and "少年回头" in p
    assert "平滑连续" in p  # is_continuous=True 的运动要求
    assert "4 帧" in p


def test_build_segment_prompt_hard_cut():
    p = vr.build_segment_review_prompt(
        {}, {"frame_count": 2, "start_no": 3, "end_no": 4, "is_continuous": False},
    )
    assert "较大的镜头/动作变化" in p


# ---------------- extract_video_frames（真实 ffmpeg） ----------------

@pytest.fixture(scope="module")
def sample_video(tmp_path_factory):
    """用 imageio-ffmpeg 生成一个 2 秒小视频（testsrc），模块级复用。"""
    import imageio_ffmpeg
    import subprocess
    path = str(tmp_path_factory.mktemp("vframes") / "sample.mp4")
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-y",
         "-f", "lavfi", "-i", "testsrc=duration=2:size=64x64:rate=10",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-loglevel", "error", path],
        check=True, capture_output=True, timeout=60)
    assert os.path.isfile(path) and os.path.getsize(path) > 0
    return path


def test_extract_video_frames_real(sample_video, tmp_path):
    out_dir = tmp_path / "frames"
    frames = vr.extract_video_frames(sample_video, max_frames=4, out_dir=str(out_dir))
    assert len(frames) == 4
    for f in frames:
        assert os.path.isfile(f) and os.path.getsize(f) > 0
    # 时间点应避开首尾 10%：抽出的帧文件名按时间递增
    names = [os.path.basename(f) for f in frames]
    assert names == sorted(names)


def test_extract_video_frames_missing_file(tmp_path):
    with pytest.raises(ValueError, match="视频文件不存在"):
        vr.extract_video_frames(str(tmp_path / "nope.mp4"))


# ---------------- review_video_segment（mock 视觉模型） ----------------

@pytest.fixture
def seg_env(tmp_path, monkeypatch, sample_video):
    import shutil
    clips = tmp_path / "clips"
    clips.mkdir()
    shutil.copy(sample_video, clips / "seg1.mp4")
    monkeypatch.setattr(vr.config, "CLIPS_VIDEO_DIR", str(clips))
    db = SessionLocal()
    try:
        shot = Shot(project_name="视频审核测试", shot_no="S900", visual_desc="少年回头", scene_name="破庙")
        db.add(shot)
        db.flush()
        kf1 = Keyframe(shot_id=shot.id, sequence_no=1, image_prompt="p1", image_prompt_cn="少年入庙")
        kf2 = Keyframe(shot_id=shot.id, sequence_no=2, image_prompt="p2", image_prompt_cn="少年回头")
        db.add_all([kf1, kf2])
        db.flush()
        seg = VideoSegment(shot_id=shot.id, start_frame_id=kf1.id, end_frame_id=kf2.id,
                           video_path="video/seg1.mp4", review_status="pending")
        db.add(seg)
        db.commit()
        yield shot.id, seg.id
    finally:
        db.close()


def test_review_video_segment_persists(seg_env, monkeypatch):
    _, seg_id = seg_env
    seen = {}

    def fake_call(image_paths, prompt, timeout_s=300):
        seen["n_frames"] = len(image_paths)
        seen["prompt"] = prompt
        assert all(os.path.isfile(p) for p in image_paths)
        return '{"verdict": "fail", "score": 4, "issues": ["主体漂移"], "note": "需重剪"}'

    monkeypatch.setattr(vr, "call_vision", fake_call)
    result = vr.review_video_segment(seg_id)
    assert result["verdict"] == "fail" and result["score"] == 4
    assert seen["n_frames"] >= 2          # 真实抽帧后多图送审
    assert "少年入庙" in seen["prompt"] and "少年回头" in seen["prompt"]

    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, seg_id)
        stored = json.loads(seg.ai_review)
        assert stored["verdict"] == "fail"
        d = video_segment_to_dict(seg)
        assert d["ai_review"]["score"] == 4
    finally:
        db.close()


def test_review_video_segment_no_video(seg_env):
    _, seg_id = seg_env
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, seg_id)
        seg.video_path = ""
        db.commit()
    finally:
        db.close()
    with pytest.raises(ValueError, match="尚未生成视频"):
        vr.review_video_segment(seg_id)


def test_review_video_segment_missing(seg_env):
    with pytest.raises(ValueError, match="不存在"):
        vr.review_video_segment(999999)


# ---------------- 批量审核（routers 层） ----------------

def test_shot_segments_batch_skips_missing_videos(seg_env, monkeypatch, tmp_path):
    shot_id, seg_id = seg_env
    db = SessionLocal()
    try:
        kf3 = Keyframe(shot_id=shot_id, sequence_no=3, image_prompt="p3")
        kf4 = Keyframe(shot_id=shot_id, sequence_no=4, image_prompt="p4")
        db.add_all([kf3, kf4])
        db.flush()
        # 有 video_path 但文件不存在 → 跳过；无 video_path → 跳过
        db.add(VideoSegment(shot_id=shot_id, start_frame_id=kf3.id, end_frame_id=kf4.id,
                            video_path="video/ghost.mp4"))
        db.add(VideoSegment(shot_id=shot_id, start_frame_id=kf4.id, end_frame_id=kf3.id))
        db.commit()
    finally:
        db.close()

    called = []

    def fake_review(sid):
        called.append(sid)
        return {"verdict": "pass", "score": 8, "issues": [], "note": "ok"}

    # 回归保护：routers 里 AI 审核用的必须是视觉服务函数，不能被同名人工审核路由遮蔽
    assert routers.review_seg_ai is not routers.review_video_segment
    monkeypatch.setattr(routers, "review_seg_ai", fake_review)

    from services.jobs import _new_job, get_job_dict
    jid = _new_job("batch_video_segment_review")
    routers.run_shot_segments_vision_batch(jid, shot_id)
    job = get_job_dict(jid)
    assert job["status"] == "done"
    assert called == [seg_id]        # 只有文件真实存在的片段被审核
    assert job["result"]["skipped"] == 2
    assert len(job["result"]["ok"]) == 1


def test_shot_segments_batch_missing_shot():
    from services.jobs import _new_job, get_job_dict
    jid = _new_job("batch_video_segment_review")
    routers.run_shot_segments_vision_batch(jid, 999999)
    assert get_job_dict(jid)["status"] == "error"
