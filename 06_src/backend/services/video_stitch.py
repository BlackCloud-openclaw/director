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

from database import SessionLocal, Shot, Keyframe, VideoSegment
from services.comfyui_service import _generate_video_segment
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


def auto_repair_shot(shot_id: int, progress_cb=None) -> dict:
    """自动修复重剪：补齐缺失/损坏的片段 → 重新拼接成片 → 审核状态重置为 pending。

    修复规则（与批量生成的配对逻辑一致）：
    - is_continuous=true 的相邻关键帧对视为应有成片片段；
    - 片段文件完好 → 保留不动（不重渲染，省 GPU）；
    - 片段行存在但文件缺失/为空 → 原地重新生成并更新路径；
    - 片段行不存在 → 新建；
    - 重新生成仍失败 → 清空该行 video_path（拼接时自动跳过，下次修复会再试）。
    """
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise ValueError("分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id)\
                .order_by(Keyframe.sequence_no.asc()).all()
        seg_map = {(s.start_frame_id, s.end_frame_id): s
                   for s in db.query(VideoSegment).filter(VideoSegment.shot_id == shot_id).all()}
    finally:
        db.close()

    expected = []
    for i in range(len(kfs) - 1):
        sk, ek = kfs[i], kfs[i + 1]
        cont = bool(ek.is_continuous) if ek.is_continuous is not None else True
        if cont:
            expected.append((sk, ek))
    if not expected:
        raise ValueError("该镜头没有可用的连续关键帧对，无法修复")

    vdir = config.CLIPS_VIDEO_DIR
    kept, regenerated, failed = 0, 0, []
    for idx, (sk, ek) in enumerate(expected):
        label = f"KF{sk.sequence_no}-KF{ek.sequence_no}"
        if progress_cb:
            progress_cb(f"检查片段 {idx + 1}/{len(expected)}：{label}...")
        seg = seg_map.get((sk.id, ek.id))
        file_ok = False
        if seg and (seg.video_path or "").strip():
            p = os.path.join(vdir, os.path.basename(seg.video_path))
            file_ok = os.path.isfile(p) and os.path.getsize(p) > 0
        if file_ok:
            kept += 1
            continue
        try:
            rel = _generate_video_segment(shot, sk, ek)
            db = SessionLocal()
            try:
                if seg:
                    # seg 来自已关闭的会话（detached），必须在新会话里按主键重查再改
                    row = db.get(VideoSegment, seg.id)
                    if row:
                        row.video_path = rel
                else:
                    db.add(VideoSegment(shot_id=shot_id, start_frame_id=sk.id,
                                        end_frame_id=ek.id, video_path=rel))
                db.commit()
            finally:
                db.close()
            regenerated += 1
        except Exception as e:
            failed.append({"pair": label, "error": str(e)[:200]})
            logger.exception("自动修复片段 %s 生成失败", label)
            if seg is not None:
                # 清空坏路径：拼接时跳过该段，且下次修复会重试
                db = SessionLocal()
                try:
                    row = db.get(VideoSegment, seg.id)
                    if row:
                        row.video_path = ""
                    db.commit()
                finally:
                    db.close()

    stitched = stitch_shot_videos(shot_id)

    # 内容已变 → 镜头回到待审状态，导演重新把关
    db = SessionLocal()
    try:
        s = db.get(Shot, shot_id)
        if s:
            s.review_status = "pending"
            db.commit()
    finally:
        db.close()

    logger.info("镜头 #%s 自动修复重剪完成：保留 %d、重生成 %d、失败 %d", shot_id, kept, regenerated, len(failed))
    return {"kept": kept, "regenerated": regenerated, "failed": failed, **stitched}
