"""成片拼接与旁白提取测试。

- _norm_narration：纯函数规范化；
- stitch_shot_videos：mock ffmpeg 验证帧序/回写/缺文件报错；
- 真实 ffmpeg 端到端拼接（imageio-ffmpeg 静态二进制，缺失时跳过）。
"""
import os
import subprocess

import pytest

import config
from database import Base, engine, SessionLocal, Shot, VideoSegment
from services.llm_service import _norm_narration
import services.video_stitch as vs

Base.metadata.create_all(bind=engine)  # 模块可独立运行：确保临时 SQLite 里有表


# ---------------- _norm_narration ----------------

def test_norm_narration_variants():
    assert _norm_narration(None) == ""
    assert _norm_narration("  夜色渐深。 ") == "夜色渐深。"
    assert _norm_narration(["第一段", " 第二段 ", ""]) == "第一段\n第二段"
    assert _norm_narration("无") == ""
    assert _norm_narration("null") == ""
    assert len(_norm_narration("x" * 5000)) == 2000


# ---------------- stitch（mock ffmpeg） ----------------

@pytest.fixture
def stitch_env(tmp_path, monkeypatch):
    """临时 CLIPS 目录 + 一个镜头两段视频（按帧序）。"""
    monkeypatch.setattr(config, "CLIPS_VIDEO_DIR", str(tmp_path))
    db = SessionLocal()
    try:
        shot = Shot(project_name="拼接测试", shot_no="S800")
        db.add(shot)
        db.flush()
        # 故意乱序入库：b_second 帧号大但先插入，验证按 start_frame_id 排序
        for seq, name in ((2, "b_second.mp4"), (1, "a_first.mp4")):
            with open(tmp_path / name, "wb") as f:
                f.write(b"fake-mp4-bytes")
            db.add(VideoSegment(shot_id=shot.id, start_frame_id=seq,
                                end_frame_id=seq + 1, video_path=f"video/{name}"))
        db.commit()
        yield shot.id
    finally:
        db.close()


def test_stitch_orders_by_frame_and_writes_back(stitch_env, monkeypatch):
    shot_id = stitch_env
    seen_cmds = []

    class FakeProc:
        returncode = 0
        stderr = ""

    def fake_run(args, **kw):
        seen_cmds.append(args)
        # 模拟 ffmpeg 产出文件
        with open(args[-1], "wb") as f:
            f.write(b"stitched")
        return FakeProc()

    monkeypatch.setattr(vs.subprocess, "run", fake_run)
    result = vs.stitch_shot_videos(shot_id)

    assert result["segments"] == 2
    assert result["stitched_path"].startswith("video/shot_")
    # concat 列表文件里 a_first 必须排在 b_second 前面（按 start_frame_id 排序）
    list_arg = seen_cmds[0][seen_cmds[0].index("-i") + 1]
    content = open(list_arg, encoding="utf-8").read() if os.path.exists(list_arg) else ""
    # 列表文件在调用后已删除，改为直接验证收集顺序：重跑收集函数
    _, paths = vs._collect_segment_paths(shot_id)
    assert [os.path.basename(p) for p in paths] == ["a_first.mp4", "b_second.mp4"]

    db = SessionLocal()
    try:
        s = db.get(Shot, shot_id)
        assert s.stitched_path == result["stitched_path"]
    finally:
        db.close()


def test_stitch_missing_file_raises(stitch_env, monkeypatch):
    shot_id = stitch_env
    os.remove(os.path.join(config.CLIPS_VIDEO_DIR, "b_second.mp4"))
    with pytest.raises(ValueError, match="文件缺失"):
        vs.stitch_shot_videos(shot_id)


def test_stitch_no_segments_raises(monkeypatch):
    monkeypatch.setattr(config, "CLIPS_VIDEO_DIR", "/tmp/does-not-matter")
    db = SessionLocal()
    try:
        shot = Shot(project_name="拼接测试", shot_no="S801")
        db.add(shot)
        db.commit()
        sid = shot.id
    finally:
        db.close()
    with pytest.raises(ValueError, match="还没有任何视频片段"):
        vs.stitch_shot_videos(sid)


# ---------------- 真实 ffmpeg 端到端 ----------------

def test_stitch_real_ffmpeg(stitch_env):
    ffmpeg = pytest.importorskip("imageio_ffmpeg").get_ffmpeg_exe()
    tmp = config.CLIPS_VIDEO_DIR
    # 用真实编码参数覆盖假字节，生成两段可拼接的小视频
    for name in ("a_first.mp4", "b_second.mp4"):
        subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=64x64:rate=10:duration=1",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", os.path.join(tmp, name)],
            check=True, capture_output=True)

    result = vs.stitch_shot_videos(stitch_env)
    out = os.path.join(tmp, os.path.basename(result["stitched_path"]))
    assert os.path.isfile(out) and os.path.getsize(out) > 0
