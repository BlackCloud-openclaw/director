import json
import logging
from fastapi import HTTPException
from database import SessionLocal, Asset, Shot, Keyframe, VideoSegment
from models.schemas import DEFAULT_PROJECT

from services.llm_service import (
    chunk_text, call_llm_json, make_asset_prompt_builder, make_shot_prompt_builder,
    make_keyframe_prompt_builder, SHOT_SYSTEM_PROMPT, KEYFRAME_SYSTEM_PROMPT,
    _norm_chars, _norm_dialogue, _norm_duration, _norm_narration, _norm_keyframes,
    TYPE_MAP, _norm_name
)

logger = logging.getLogger("director.storyboard")


def _asset_names_by_type(project_name: str):
    db = SessionLocal()
    try:
        scenes = [a.name for a in db.query(Asset).filter(Asset.project_name == project_name, Asset.asset_type == "scene").all()]
        chars = [a.name for a in db.query(Asset).filter(Asset.project_name == project_name, Asset.asset_type == "character").all()]
    finally:
        db.close()
    return scenes[:30], chars[:40]

def _get_char_aliases_map(project_name: str):
    """从数据库中提取角色的别名映射表"""
    db = SessionLocal()
    try:
        chars = db.query(Asset).filter(Asset.project_name == project_name, Asset.asset_type == "character").all()
        result = {}
        for c in chars:
            desc = c.description or ""
            aliases = []
            if "别名" in desc:
                part = desc.split("别名")[-1].strip("：: （）()")
                aliases = [a.strip() for a in part.split("、")]
            result[c.name] = aliases
        return result
    finally:
        db.close()

def shot_to_dict(s, keyframe_count=None) -> dict:
    """keyframe_count 显式传入时不再触发 s.keyframes 懒加载（列表页 N+1 优化）。"""
    if keyframe_count is None:
        keyframe_count = len(s.keyframes) if s.keyframes else 0
    return {
        "id": s.id, "project_name": s.project_name, "shot_no": s.shot_no,
        "scene_name": s.scene_name, "characters": s.characters, "visual_desc": s.visual_desc,
        "dialogue": s.dialogue, "source_text": s.source_text, "duration": s.duration,
        "narration": getattr(s, "narration", "") or "", "stitched_path": getattr(s, "stitched_path", "") or "",
        "keyframe_count": keyframe_count, "review_status": s.review_status
    }

def keyframe_to_dict(k) -> dict:
    ai_review = None
    raw = getattr(k, "ai_review", "") or ""
    if raw:
        try:
            ai_review = json.loads(raw)
        except Exception:
            ai_review = None
    return {
        "id": k.id,
        "shot_id": k.shot_id,
        "sequence_no": k.sequence_no or 0,
        "image_prompt": k.image_prompt or "",
        "image_prompt_cn": k.image_prompt_cn or "",
        "image_path": k.image_path or "",
        "referenced_assets": k.referenced_assets or "",
        "is_continuous": bool(k.is_continuous) if k.is_continuous is not None else True,
        "review_status": k.review_status or "pending",
        "ai_review": ai_review,
    }

def video_segment_to_dict(v) -> dict:
    ai_review = None
    raw = getattr(v, "ai_review", "") or ""
    if raw:
        try:
            ai_review = json.loads(raw)
        except Exception:
            ai_review = None
    return {
        "id": v.id,
        "shot_id": v.shot_id,
        "start_frame_id": v.start_frame_id,
        "end_frame_id": v.end_frame_id,
        "video_path": v.video_path or "",
        "review_status": v.review_status or "pending",
        "ai_review": ai_review,
    }

def process_novel_sync(novel_text: str, project_name: str = DEFAULT_PROJECT, progress_cb=None):
    chunks = chunk_text(novel_text)
    if not chunks: raise HTTPException(status_code=400, detail="小说文本为空")
    
    merged = {}
    order = []
    known_scenes, known_chars = _asset_names_by_type(project_name)
    builder = make_asset_prompt_builder(known_chars, known_scenes)

    for idx, chunk in enumerate(chunks):
        if progress_cb: progress_cb(f"正在提取第 {idx + 1}/{len(chunks)} 块...")
        try:
            items = call_llm_json(chunk, builder)
        except Exception:
            logger.exception("第 %s 块资产提取失败（跳过该块）", idx + 1)
            continue

        for it in items:
            name = _norm_name(it.get("name"))
            if not name or len(name) > 20: continue
            atype = TYPE_MAP.get(str(it.get("type", "")).strip().lower())
            if atype is None: continue
            
            desc = str(it.get("description") or "").strip()[:300]
            aliases = it.get("aliases", [])
            if aliases:
                desc += f"（别名：{'、'.join(aliases)}）"

            iprompt = str(it.get("image_prompt") or "").strip()[:600]
            iprompt_cn = str(it.get("image_prompt_cn") or "").strip()[:600]

            if name not in merged:
                merged[name] = {"type": atype, "name": name, "description": desc, "image_prompt": iprompt, "image_prompt_cn": iprompt_cn}
                order.append(name)
            else:
                cur = merged[name]
                if len(desc) > len(cur["description"]): cur["description"] = desc
                if len(iprompt) > len(cur["image_prompt"]): cur["image_prompt"] = iprompt
                if len(iprompt_cn) > len(cur["image_prompt_cn"]): cur["image_prompt_cn"] = iprompt_cn

    db = SessionLocal()
    try:
        for name in order:
            rec = merged[name]
            asset = db.query(Asset).filter(Asset.project_name == project_name, Asset.name == name).first()
            if asset:
                if len(rec["description"]) > len(asset.description or ""): asset.description = rec["description"]
                if len(rec["image_prompt"]) > len(asset.image_prompt or ""): asset.image_prompt = rec["image_prompt"]
                if rec["image_prompt_cn"]: asset.image_prompt_cn = rec["image_prompt_cn"]
            else:
                db.add(Asset(project_name=project_name, asset_type=rec["type"], name=name, description=rec["description"], image_prompt=rec["image_prompt"], image_prompt_cn=rec["image_prompt_cn"]))
        db.commit()
    finally: db.close()

    return {"message": f"提取完成：共 {len(order)} 个资产"}

def process_storyboard_sync(novel_text: str, project_name: str = DEFAULT_PROJECT, progress_cb=None):
    chunks = chunk_text(novel_text)
    if not chunks: raise HTTPException(status_code=400, detail="小说文本为空")
    
    scene_names, char_names = _asset_names_by_type(project_name)
    char_aliases_map = _get_char_aliases_map(project_name)
    merged = []

    for idx, chunk in enumerate(chunks):
        if progress_cb: progress_cb(f"[1/2] 提取骨架：{idx + 1}/{len(chunks)}")
        builder = make_shot_prompt_builder(idx + 1, len(chunks), scene_names, char_names, char_aliases_map)
        try:
            items = call_llm_json(chunk, builder, SHOT_SYSTEM_PROMPT, budgets=(8192, 16384), timeout_s=600)
            for it in items:
                if not it.get("visual_desc") and it.get("dialogue") == "[]": continue
                merged.append({
                    "scene_name": str(it.get("scene_name") or "").strip()[:100],
                    "characters": _norm_chars(it.get("characters")),
                    "visual_desc": str(it.get("visual_desc") or "").strip()[:500],
                    "dialogue": _norm_dialogue(it.get("dialogue")),
                    "narration": _norm_narration(it.get("narration")),
                    "source_text": str(it.get("source_text") or "").strip()[:500],
                    "duration": _norm_duration(it.get("duration")),
                })
        except Exception:
            logger.exception("骨架提取失败（第 %s 块，跳过）", idx + 1)

    # 非破坏性保障：如果所有分块都提取失败（merged 为空），绝不触碰既有数据。
    if not merged:
        raise HTTPException(status_code=400, detail="未能从文本中提取到任何镜头（LLM 全部失败），已保留原有分镜数据")

    db = SessionLocal()
    shot_rows = []
    try:
        # 删除旧数据 + 插入新分镜在【同一个事务】内完成：中途任何异常整体回滚，
        # 不会出现"旧的已删、新的没进"的中间态。
        shot_ids = [r[0] for r in db.query(Shot.id).filter(Shot.project_name == project_name).all()]
        if shot_ids:
            db.query(VideoSegment).filter(VideoSegment.shot_id.in_(shot_ids)).delete(synchronize_session=False)
            db.query(Keyframe).filter(Keyframe.shot_id.in_(shot_ids)).delete(synchronize_session=False)
        db.query(Shot).filter(Shot.project_name == project_name).delete(synchronize_session=False)
        
        for i, rec in enumerate(merged, start=1):
            shot = Shot(project_name=project_name, shot_no=f"S{i:03d}", review_status="pending", **rec)
            db.add(shot); db.flush()
            shot_rows.append((shot.id, f"S{i:03d}", rec))
        db.commit()
    finally: db.close()

    total_kf = 0
    for i, (shot_id, shot_no, rec) in enumerate(shot_rows, start=1):
        if progress_cb: progress_cb(f"[2/2] 生成关键帧：{shot_no} ({i}/{len(shot_rows)})")
        kb = make_keyframe_prompt_builder(rec)
        kfs = []
        try:
            items = call_llm_json("", kb, KEYFRAME_SYSTEM_PROMPT, budgets=(16384, 24576), timeout_s=1500)
            kfs = _norm_keyframes(items)
        except Exception as e:
            logger.warning("%s 关键帧请求失败（该镜头暂时无关键帧）: %s", shot_no, e)
            continue

        if not kfs: continue
        db = SessionLocal()
        try:
            for j, kp in enumerate(kfs, start=1):
                db.add(Keyframe(shot_id=shot_id, sequence_no=j, image_prompt=kp["image_prompt"], image_prompt_cn=kp.get("image_prompt_cn", ""), is_continuous=kp.get("is_continuous", True)))
            db.commit()
            total_kf += len(kfs)
        finally: db.close()

    return {"message": f"分镜完成：共 {len(shot_rows)} 个镜头、{total_kf} 张关键帧"}
