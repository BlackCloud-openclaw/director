"""AI 视觉审核：用 llamacpp-qwen 的多模态接口审核关键帧生成图。

- 输入：镜头上下文（画面描述/场景/人物）+ 关键帧意图（英/中文 prompt、垫图资产描述）+ 生成图；
- 输出：{"verdict": "pass|fail", "score": 0-10, "issues": [...], "note": "..."}，持久化在 keyframes.ai_review。
- 解析容错与 llm_service 同风格：剥离 markdown、截取 {...}、修复尾逗号；解析失败即报错不猜。
- 视频片段审核：llama.cpp 多模态不支持视频输入，用 ffmpeg 均匀抽帧后以多图方式送审。
"""
import base64
import json
import logging
import os
import re
import subprocess
import tempfile

import imageio_ffmpeg
import requests

import config
from database import SessionLocal, Asset, Shot, Keyframe, VideoSegment
from services.comfyui_service import ASSETS_DIR

logger = logging.getLogger("director.vision")

VISION_SYSTEM_PROMPT = (
    "你是专业的影视审片助手。只输出一个合法 JSON 对象，禁止输出解释、markdown 或代码块。"
    '结构：{"verdict": "pass 或 fail", "score": 0到10的整数, "issues": [问题列表], "note": "一句话总评"}。'
    "verdict 为 pass 当且仅当 score >= 6 且没有严重缺陷。"
)


def build_review_prompt(shot_ctx: dict, kf_ctx: dict) -> str:
    """纯函数：拼装审核提示词（便于单测）。"""
    refs = kf_ctx.get("referenced_assets") or "无"
    return f"""请审核这张 AI 生成的关键帧图片是否符合制片要求。

【镜头信息】
场景：{shot_ctx.get('scene_name') or '未知'}
出场人物：{shot_ctx.get('characters') or '未知'}
画面描述：{shot_ctx.get('visual_desc') or ''}

【本帧意图】
英文提示词：{kf_ctx.get('image_prompt') or ''}
中文描述：{kf_ctx.get('image_prompt_cn') or ''}
垫图参考资产：{refs}

【审核维度】
1. 主体一致性：人物/场景是否与描述相符，有没有画错或漏画主体；
2. 构图与景别：是否符合描述的景别/构图，机位是否客观第三人称；
3. 画面质量：有无严重肢体畸形、面部崩坏、文字乱码、大面积模糊或伪影；
4. 风格统一：是否符合整体画风。

轻微瑕疵（如背景细节）不扣分；严重缺陷（主体缺失、肢体崩坏、文不对题）必须 fail。
只输出 JSON 对象。"""


def parse_review_response(raw: str) -> dict:
    """纯函数：从 LLM 输出解析审核结果，字段规范化；解析失败抛 ValueError。"""
    if not raw or not raw.strip():
        raise ValueError("视觉审核返回为空")
    s = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    s = re.sub(r"\s*```$", "", s)
    candidates = [s]
    if "{" in s:
        a, b = s.find("{"), s.rfind("}")
        if 0 <= a < b:
            candidates.append(s[a:b + 1])
    obj = None
    last_err = None
    for cand in candidates:
        for attempt in (cand, re.sub(r",\s*([}\]])", r"\1", cand)):
            try:
                obj = json.loads(attempt)
                break
            except Exception as e:
                last_err = e
        if obj is not None:
            break
    if not isinstance(obj, dict):
        raise ValueError(f"无法解析审核 JSON（{last_err}），开头: {s[:120]!r}")

    # 字段规范化
    verdict = str(obj.get("verdict") or "").strip().lower()
    try:
        score = max(0, min(10, int(float(obj.get("score", 0)))))
    except (TypeError, ValueError):
        score = 0
    if verdict not in ("pass", "fail"):
        verdict = "pass" if score >= 6 else "fail"
    issues = obj.get("issues")
    if isinstance(issues, str):
        issues = [issues]
    if not isinstance(issues, list):
        issues = []
    issues = [str(x).strip()[:200] for x in issues if str(x).strip()][:10]
    note = str(obj.get("note") or "").strip()[:500]
    return {"verdict": verdict, "score": score, "issues": issues, "note": note}


def _image_to_data_url(path: str) -> str:
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def call_vision(image_paths, prompt: str, timeout_s: int = 300) -> str:
    """调用多模态 chat/completions（支持多图），返回模型文本输出。"""
    if isinstance(image_paths, (str, os.PathLike)):
        image_paths = [image_paths]
    for p in image_paths:
        if not os.path.isfile(p):
            raise ValueError(f"图片文件不存在: {p}")
    payload = {
        "messages": [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                *[{"type": "image_url", "image_url": {"url": _image_to_data_url(p)}} for p in image_paths],
            ]},
        ],
        "temperature": 0,
        "max_tokens": 1024,
        "response_format": {"type": "json_object"},
    }
    res = requests.post(f"{config.VISION_URL}/chat/completions", json=payload, timeout=(10, timeout_s))
    res.raise_for_status()
    return res.json()["choices"][0]["message"].get("content") or ""


def _kf_context(kf: Keyframe, shot: Shot) -> dict:
    """关键帧 + 垫图资产的审核上下文（资产描述 helps 模型核对人物一致性）。"""
    ref_names = (kf.referenced_assets or "").split(", ") if kf.referenced_assets else []
    ref_desc = ""
    if ref_names:
        db = SessionLocal()
        try:
            assets = db.query(Asset).filter(Asset.name.in_(ref_names)).all()
            ref_desc = "; ".join(f"{a.name}: {(a.description or '')[:60]}" for a in assets)
        finally:
            db.close()
    return {
        "scene_name": shot.scene_name,
        "characters": shot.characters,
        "visual_desc": shot.visual_desc,
        "image_prompt": kf.image_prompt,
        "image_prompt_cn": kf.image_prompt_cn,
        "referenced_assets": (ref_desc or kf.referenced_assets or ""),
    }


def review_keyframe(kf_id: int) -> dict:
    """审核单张关键帧：读图 → 调视觉模型 → 解析 → 持久化 ai_review。返回审核结果 dict。"""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, kf_id)
        if not kf:
            raise ValueError("关键帧不存在")
        shot = db.get(Shot, kf.shot_id)
        if not shot:
            raise ValueError("关键帧关联的分镜不存在")
        if not (kf.image_path or "").strip():
            raise ValueError("该关键帧尚未生成图片，无法审核")
        image_abs = os.path.join(ASSETS_DIR, kf.image_path)
        ctx = _kf_context(kf, shot)
    finally:
        db.close()

    raw = call_vision([image_abs], build_review_prompt(
        {"scene_name": ctx["scene_name"], "characters": ctx["characters"], "visual_desc": ctx["visual_desc"]},
        ctx,
    ))
    result = parse_review_response(raw)

    db = SessionLocal()
    try:
        kf = db.get(Keyframe, kf_id)
        if kf:
            kf.ai_review = json.dumps(result, ensure_ascii=False)
            db.commit()
    finally:
        db.close()
    logger.info("关键帧 #%s AI 审核：%s（%s 分）%s", kf_id, result["verdict"], result["score"],
                ("；".join(result["issues"]))[:120])
    return result


# ================= 视频片段视觉审核（抽帧 → 多图送审） =================

VIDEO_SYSTEM_PROMPT = (
    "你是专业的影视审片助手。你会看到同一个视频片段按时间顺序抽取的多帧画面。"
    "只输出一个合法 JSON 对象，禁止输出解释、markdown 或代码块。"
    '结构：{"verdict": "pass 或 fail", "score": 0到10的整数, "issues": [问题列表], "note": "一句话总评"}。'
    "verdict 为 pass 当且仅当 score >= 6 且没有严重缺陷。"
)

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+)\.(\d+)")


def _parse_duration(stderr: str):
    """从 ffmpeg -i 的 stderr 解析时长（秒）；解析失败返回 None。"""
    m = _DURATION_RE.search(stderr or "")
    if not m:
        return None
    h, mi, s, frac = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s + int(frac) / 10 ** len(m.group(4))


def extract_video_frames(video_path: str, max_frames: int = 4, out_dir: str = None) -> list:
    """用 ffmpeg 从视频中均匀抽取最多 max_frames 帧（JPEG），返回按时间排序的路径列表。

    - 时长来自 `ffmpeg -i` 的 stderr（imageio-ffmpeg 不带 ffprobe）；
    - 抽帧时间点避开首尾各 10%（首尾帧本就是关键帧原图，审核价值低）；
    - 拿不到时长时退化为只抽首帧。
    """
    if not os.path.isfile(video_path):
        raise ValueError(f"视频文件不存在: {video_path}")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    probe = subprocess.run([ffmpeg, "-i", video_path], capture_output=True, text=True, timeout=60)
    duration = _parse_duration(probe.stderr)

    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="director_vframes_")
    os.makedirs(out_dir, exist_ok=True)

    if not duration or duration <= 0.2:
        timestamps = [0.0]
    else:
        lo, hi = duration * 0.1, duration * 0.9
        if max_frames == 1:
            timestamps = [(lo + hi) / 2]
        else:
            step = (hi - lo) / (max_frames - 1)
            timestamps = [lo + step * i for i in range(max_frames)]

    frames = []
    for i, t in enumerate(timestamps):
        out_path = os.path.join(out_dir, f"frame_{i:02d}.jpg")
        proc = subprocess.run(
            [ffmpeg, "-y", "-ss", f"{t:.3f}", "-i", video_path,
             "-frames:v", "1", "-q:v", "3", out_path],
            capture_output=True, text=True, timeout=120)
        if proc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
            frames.append(out_path)
    if not frames:
        raise ValueError("视频抽帧失败：ffmpeg 未能从该视频提取任何画面")
    return frames


def build_segment_review_prompt(shot_ctx: dict, seg_ctx: dict) -> str:
    """纯函数：拼装视频片段审核提示词（便于单测）。"""
    return f"""请审核这个 AI 生成的视频片段。你会看到它按时间顺序抽取的 {seg_ctx.get('frame_count', '?')} 帧画面。

【镜头信息】
场景：{shot_ctx.get('scene_name') or '未知'}
出场人物：{shot_ctx.get('characters') or '未知'}
画面描述：{shot_ctx.get('visual_desc') or ''}

【本片段意图】
起始关键帧（KF{seg_ctx.get('start_no', '?')}）：{seg_ctx.get('start_prompt_cn') or seg_ctx.get('start_prompt') or ''}
结束关键帧（KF{seg_ctx.get('end_no', '?')}）：{seg_ctx.get('end_prompt_cn') or seg_ctx.get('end_prompt') or ''}
运动要求：{'两帧间应为平滑连续的微动作' if seg_ctx.get('is_continuous', True) else '本段允许较大的镜头/动作变化'}

【审核维度】
1. 主体一致性：人物/场景在各帧之间是否稳定，有无身份漂移、服装突变、主体消失；
2. 运动合理性：帧间变化是否平滑连贯，有无剧烈跳变、画面撕裂、物体瞬移；
3. 画面质量：有无严重肢体畸形、面部崩坏、文字乱码、大面积模糊或伪影；
4. 内容匹配：是否符合镜头描述与首尾关键帧意图。

轻微瑕疵不扣分；主体漂移、剧烈跳变、严重畸形必须 fail。
只输出 JSON 对象。"""


def review_video_segment(segment_id: int) -> dict:
    """审核单个视频片段：抽帧 → 多图送审 → 解析 → 持久化 ai_review。返回审核结果 dict。"""
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, segment_id)
        if not seg:
            raise ValueError("视频片段不存在")
        shot = db.get(Shot, seg.shot_id)
        if not shot:
            raise ValueError("片段关联的分镜不存在")
        if not (seg.video_path or "").strip():
            raise ValueError("该片段尚未生成视频，无法审核")
        video_abs = os.path.join(config.CLIPS_VIDEO_DIR, os.path.basename(seg.video_path))
        start_kf = db.get(Keyframe, seg.start_frame_id)
        end_kf = db.get(Keyframe, seg.end_frame_id)
    finally:
        db.close()

    tmp_dir = tempfile.mkdtemp(prefix="director_vreview_")
    try:
        frames = extract_video_frames(video_abs, max_frames=4, out_dir=tmp_dir)
        prompt = build_segment_review_prompt(
            {"scene_name": shot.scene_name, "characters": shot.characters, "visual_desc": shot.visual_desc},
            {
                "frame_count": len(frames),
                "start_no": start_kf.sequence_no if start_kf else "?",
                "end_no": end_kf.sequence_no if end_kf else "?",
                "start_prompt": start_kf.image_prompt if start_kf else "",
                "start_prompt_cn": start_kf.image_prompt_cn if start_kf else "",
                "end_prompt": end_kf.image_prompt if end_kf else "",
                "end_prompt_cn": end_kf.image_prompt_cn if end_kf else "",
                "is_continuous": bool(end_kf.is_continuous) if (end_kf and end_kf.is_continuous is not None) else True,
            },
        )
        raw = call_vision(frames, prompt, timeout_s=600)
    finally:
        import shutil
        shutil.rmtree(tmp_dir, ignore_errors=True)

    result = parse_review_response(raw)

    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, segment_id)
        if seg:
            seg.ai_review = json.dumps(result, ensure_ascii=False)
            db.commit()
    finally:
        db.close()
    logger.info("视频片段 #%s AI 审核：%s（%s 分，%d 帧）%s", segment_id, result["verdict"], result["score"],
                len(frames), ("；".join(result["issues"]))[:120])
    return result
