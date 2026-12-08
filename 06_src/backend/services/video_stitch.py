"""镜头成片拼接：把一个镜头的所有视频片段按帧序用 ffmpeg concat 成一个 mp4。

- 优先 -c copy 流复制（各段出自同一 ComfyUI 工作流，编码参数一致，速度秒级）；
- 失败自动回退重编码（libx264），再失败才报错；
- 产物写入 04_clips/video/shot_{id}_{ts}.mp4，路径回写 shots.stitched_path。
"""
import logging
import os
import subprocess
import tempfile
import time

import imageio_ffmpeg

from database import SessionLocal, Shot, VideoSegment
import config

logger = logging.getLogger("director.stitch")


def _ffmpeg_exe() -> str:
    return imageio_ffmpeg.get_ffmpeg_exe()


def _collect_segment_paths(shot_id: int):
    """按起始帧序收集该镜头所有成片片段；任何一段文件缺失即报错（避免静默丢段）。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise ValueError("分镜不存在")
        segs = (db.query(VideoSegment)
                .filter(VideoSegment.shot_id == shot_id, VideoSegment.video_path != "")
                .order_by(VideoSegment.start_frame_id.asc()).all())
        if not segs:
            raise ValueError("该镜头还没有任何视频片段，请先生成")
        paths = []
        for s in segs:
            p = os.path.join(config.CLIPS_VIDEO_DIR, os.path.basename(s.video_path))
            if not os.path.isfile(p):
                raise ValueError(f"视频段文件缺失（{s.video_path}），请先重新生成或重绘该段")
            paths.append(p)
        return shot, paths
    finally:
        db.close()


def _quote_for_concat(path: str) -> str:
    """concat demuxer 的 file 行转义（单引号安全）。"""
    return "file '" + path.replace("'", "'\\''") + "'"


def stitch_shot_videos(shot_id: int) -> dict:
    shot, paths = _collect_segment_paths(shot_id)

    vdir = config.CLIPS_VIDEO_DIR
    os.makedirs(vdir, exist_ok=True)
    out_name = f"shot_{shot.id}_{int(time.time())}.mp4"
    out_path = os.path.join(vdir, out_name)

    fd, list_path = tempfile.mkstemp(suffix=".txt", prefix="director_concat_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for p in paths:
                f.write(_quote_for_concat(p) + "\n")

        ffmpeg = _ffmpeg_exe()
        base = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", list_path]
        attempts = (
            base + ["-c", "copy", out_path],
            base + ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-an", out_path],
        )
        last_err = None
        for args in attempts:
            try:
                proc = subprocess.run(args, capture_output=True, text=True, timeout=1800)
            except subprocess.TimeoutExpired:
                last_err = "ffmpeg 超时（30min）"
                continue
            if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                break
            last_err = (proc.stderr or f"exit {proc.returncode}")[-500:]
            logger.warning("拼接尝试失败（%s），回退下一种编码方式", last_err)
            if os.path.isfile(out_path):
                os.remove(out_path)
        else:
            raise RuntimeError(f"ffmpeg 拼接失败: {last_err}")
    finally:
        if os.path.exists(list_path):
            os.unlink(list_path)

    rel = f"video/{out_name}"
    db = SessionLocal()
    try:
        s = db.get(Shot, shot_id)
        if s:
            s.stitched_path = rel
            db.commit()
    finally:
        db.close()
    logger.info("镜头 #%s 成片拼接完成：%s（%d 段）", shot_id, rel, len(paths))
    return {"stitched_path": rel, "segments": len(paths)}
