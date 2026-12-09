"""所有 FastAPI 路由（从 main.py 拆分）。统一挂到 APIRouter，由 main.py include_router。"""
import logging
import os
import threading
import time

from fastapi import APIRouter, HTTPException, BackgroundTasks
from sqlalchemy import case, func

import config
from database import SessionLocal, Asset, AssetVariant, Shot, Keyframe, VideoSegment
from models.schemas import (
    ReviewRequest, NovelInput, AssetMergeRequest, AssetDeleteRequest, AssetUpdate,
    GenerateRequest, GcOrphansRequest, ShotUpdate, KeyframePromptUpdate,
    VALID_REVIEW_STATUSES,
)
from services.jobs import _new_job, _job_update, _run_job, get_job_dict, request_cancel, is_cancelled, _progress_cb
from services.comfyui_service import (
    _comfyui_generate_one, _generate_keyframe_image, _generate_video_segment,
    GENERATED_DIR, _clips_video_dir,
)
from services.storyboard_service import (
    process_novel_sync, process_storyboard_sync,
    shot_to_dict, keyframe_to_dict, video_segment_to_dict,
)
from services.video_stitch import stitch_shot_videos, auto_repair_shot
# 注意：不能叫 review_keyframe —— 与下方审核路由同名会遮蔽导入，导致 AI 审核调到路由函数
from services.vision_review import review_keyframe as run_visual_review
# 同理不能叫 review_video_segment（下方有同名人工审核路由）
from services.vision_review import review_video_segment as review_seg_ai

logger = logging.getLogger("director.api")

router = APIRouter()


# =====================================================================
# 审核接口（导演把控：pending -> approved / rejected）
# =====================================================================
_REVIEW_MODELS = {"assets": Asset, "shots": Shot, "keyframes": Keyframe, "video_segments": VideoSegment}

def _apply_review(model_name: str, obj_id: int, status: str):
    model = _REVIEW_MODELS.get(model_name)
    if not model: raise HTTPException(status_code=404, detail=f"未知审核对象类型: {model_name}")
    if status not in VALID_REVIEW_STATUSES:
        raise HTTPException(status_code=400, detail=f"status 只能是 {VALID_REVIEW_STATUSES}")
    db = SessionLocal()
    try:
        obj = db.get(model, obj_id)
        if not obj: raise HTTPException(status_code=404, detail="对象不存在")
        obj.review_status = status
        db.commit()
        return {"message": f"已标记为 {status}", "id": obj_id, "review_status": status}
    finally:
        db.close()


@router.post("/api/assets/{asset_id}/review")
def review_asset(asset_id: int, data: ReviewRequest):
    return _apply_review("assets", asset_id, (data.status or "").strip())

@router.post("/api/shots/{shot_id}/review")
def review_shot(shot_id: int, data: ReviewRequest):
    return _apply_review("shots", shot_id, (data.status or "").strip())

@router.post("/api/keyframes/{keyframe_id}/review")
def review_keyframe(keyframe_id: int, data: ReviewRequest):
    return _apply_review("keyframes", keyframe_id, (data.status or "").strip())

@router.post("/api/video_segments/{segment_id}/review")
def review_video_segment(segment_id: int, data: ReviewRequest):
    return _apply_review("video_segments", segment_id, (data.status or "").strip())


# =====================================================================
# 全局配置 / 健康
# =====================================================================
@router.get("/api/config")
def get_config():
    """前端启动时拉取：项目名等只读配置（避免前端硬编码）。"""
    return {"project_name": config.PROJECT_NAME, "auth_required": bool(config.API_TOKEN)}

# =====================================================================
# 资产接口
# =====================================================================
@router.get("/api/assets")
def get_assets():
    db = SessionLocal()
    try:
        type_order = case(
            (Asset.asset_type == "character", 0),
            (Asset.asset_type == "scene", 1),
            else_=2,
        )
        rows = db.query(Asset).order_by(type_order, Asset.id.desc()).all()
        return [
            {
                "id": a.id,
                "asset_type": a.asset_type,
                "name": a.name or "未命名",
                "description": a.description or "",
                "image_prompt": a.image_prompt or "",
                "image_prompt_cn": a.image_prompt_cn or "",
                "image_path": a.image_path or "",
                "review_status": a.review_status or "pending",
            }
            for a in rows
        ]
    finally:
        db.close()


@router.post("/api/assets/{asset_id}/update")
def update_asset_info(asset_id: int, data: AssetUpdate):
    """重置/手动修改资产信息（名称、类型、描述、提示词）。"""
    # exclude_unset：只更新请求里显式出现的字段，未传字段保持原值
    payload = data.model_dump(exclude_unset=True)
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        if "name" in payload: asset.name = str(payload["name"]).strip()[:100]
        if "asset_type" in payload: asset.asset_type = str(payload["asset_type"]).strip()
        if "description" in payload: asset.description = str(payload["description"]).strip()[:300]
        if "image_prompt" in payload: asset.image_prompt = str(payload["image_prompt"]).strip()[:2000]
        if "image_prompt_cn" in payload: asset.image_prompt_cn = str(payload["image_prompt_cn"]).strip()[:1000]
        db.commit()
    finally:
        db.close()
    return {"message": "资产信息已更新"}

@router.post("/api/assets/merge")
def merge_assets(data: AssetMergeRequest):
    if not data.source_ids: raise HTTPException(status_code=400, detail="请选择至少一个要合并的资产")
    if data.target_id in data.source_ids: raise HTTPException(status_code=400, detail="目标资产不能同时是来源资产")
    db = SessionLocal()
    try:
        target = db.get(Asset, data.target_id)
        if not target: raise HTTPException(status_code=404, detail="目标资产不存在")
        sources = [s for s in (db.get(Asset, i) for i in data.source_ids) if s]
        if not sources: raise HTTPException(status_code=400, detail="所选来源资产均不存在")
        if any(s.asset_type != target.asset_type for s in sources): raise HTTPException(status_code=400, detail="只能合并同类型资产")
        merged_names = []
        for s in sources:
            if len(s.description or "") > len(target.description or ""): target.description = s.description
            if len(s.image_prompt or "") > len(target.image_prompt or ""): target.image_prompt = s.image_prompt
            if len(s.image_prompt_cn or "") > len(target.image_prompt_cn or ""): target.image_prompt_cn = s.image_prompt_cn
            # 图片保留策略：目标资产已有图则不动；否则取第一个有图的来源（确定性，不看路径长度）
            if s.image_path and not target.image_path: target.image_path = s.image_path
            merged_names.append(s.name)
            db.delete(s)
        db.commit()
    finally:
        db.close()
    return {"message": f"已合并 {len(sources)} 个资产到「{target.name}」", "target": target.name, "merged_from": merged_names}


@router.post("/api/assets/delete-batch")
def delete_assets_batch(data: AssetDeleteRequest):
    if not data.ids: raise HTTPException(status_code=400, detail="请选择要删除的资产")
    ids = list(dict.fromkeys(data.ids))
    db = SessionLocal()
    try:
        db.query(AssetVariant).filter(AssetVariant.asset_id.in_(ids)).delete(synchronize_session=False)
        result = db.query(Asset).filter(Asset.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
        deleted = result or 0
    finally:
        db.close()
    return {"message": f"已删除 {deleted} 个资产", "deleted": deleted}


def _run_single_image_job(jid: str, asset_id: int, global_style: str):
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        prompt = (asset.image_prompt or "").strip() if asset else ""
    finally:
        db.close()
    if not prompt:
        _job_update(jid, status="error", error="该资产没有英文 image_prompt，无法出图")
        return
    try:
        rel_path, _kb = _comfyui_generate_one(prompt, asset_id, global_style)
        _job_update(jid, status="done", progress="完成", message="图片生成完成",
                    result={"image_path": rel_path, "image_url": f"/assets/{rel_path}"})
    except Exception as e:
        logger.exception("资产 #%s 出图失败", asset_id)
        _job_update(jid, status="error", error=f"图片生成失败: {e}")


@router.post("/api/assets/{asset_id}/generate-image")
def generate_asset_image(asset_id: int, background_tasks: BackgroundTasks, data: GenerateRequest = None):
    """异步 job 模式：出图可能耗时数分钟，同步接口会被 nginx/浏览器掐断。"""
    global_style = (data.global_style if data else "") or ""
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset: raise HTTPException(status_code=404, detail="资产不存在")
    finally:
        db.close()
    jid = _new_job("single_image")
    background_tasks.add_task(_run_single_image_job, jid, asset_id, global_style)
    return {"message": "出图任务已启动", "job_id": jid}


# =====================================================================
# 批量出图（后台串行）
# =====================================================================
_BATCH_LOCK = threading.Lock()
_BATCH_RUNNING = False

def run_batch_images(jid: str, global_style: str = ""):
    global _BATCH_RUNNING
    try:
        db = SessionLocal()
        try:
            pending = [a for a in db.query(Asset).order_by(Asset.id.asc()).all()
                       if not (a.image_path or "").strip()]
            todo = [(a.id, a.name or "未命名", (a.image_prompt or "").strip()) for a in pending]
        finally:
            db.close()

        todo = [(i, n, p) for i, n, p in todo if p]
        total = len(todo)
        _job_update(jid, progress=f"批量出图开始：共 {total} 个资产待生成..." if total else "没有需要生成的资产",
                    message=f"待生成 {total} 个资产")

        ok, failed = [], []
        for idx, (aid, name, p) in enumerate(todo):
            if is_cancelled(jid):
                _job_update(jid, status="cancelled", progress="", message=f"任务已取消：已完成 {len(ok)} 个")
                return
            _job_update(jid, progress=f"正在生成第 {idx + 1}/{total} 个：{name}...")
            try:
                _comfyui_generate_one(p, aid, global_style)
                ok.append(name)
            except Exception as e:
                failed.append({"id": aid, "name": name, "error": str(e)[:200]})
                logger.exception("批量出图 #%s %s 失败", aid, name)

        msg = f"批量生成完成：成功 {len(ok)} 个"
        if failed: msg += f"，失败 {len(failed)} 个"
        _job_update(jid, status="done", message=msg, progress="", result={"total": total, "ok": ok, "failed": failed})
    except Exception as e:
        _job_update(jid, status="error", error=f"批量任务内部错误: {e}", progress="")
    finally:
        with _BATCH_LOCK:
            _BATCH_RUNNING = False

@router.post("/api/assets/generate-all-images")
def generate_all_images(background_tasks: BackgroundTasks, data: GenerateRequest = None):
    global _BATCH_RUNNING
    with _BATCH_LOCK:
        if _BATCH_RUNNING: raise HTTPException(status_code=409, detail="已有批量生成任务在运行")
        _BATCH_RUNNING = True

    # 启动失败必须释放闸门，否则批量接口永久 409，只能重启进程
    try:
        global_style = (data.global_style if data else "") or ""
        jid = _new_job("batch_images")
    except Exception:
        with _BATCH_LOCK: _BATCH_RUNNING = False
        raise
    background_tasks.add_task(run_batch_images, jid, global_style)
    return {"message": "批量生成任务已启动，请留意后端日志和表格刷新", "job_id": jid}

@router.post("/api/generate-assets")
def generate_assets(data: NovelInput, background_tasks: BackgroundTasks):
    jid = _new_job("extract_assets")
    background_tasks.add_task(_run_job, jid, process_novel_sync, data.novel_text, data.project_name)
    return {"job_id": jid}

@router.get("/api/job/{job_id}")
def get_job(job_id: str):
    job = get_job_dict(job_id)
    if not job: raise HTTPException(status_code=404, detail="任务不存在")
    return job

@router.post("/api/job/{job_id}/cancel")
def cancel_job(job_id: str):
    """协作式取消：批处理循环会在下一个条目前退出。"""
    if not request_cancel(job_id):
        raise HTTPException(status_code=409, detail="任务不存在或已结束，无法取消")
    return {"message": "已请求取消"}

@router.post("/api/generate-storyboard")
def generate_storyboard(data: NovelInput, background_tasks: BackgroundTasks):
    jid = _new_job("storyboard")
    background_tasks.add_task(_run_job, jid, process_storyboard_sync, data.novel_text, data.project_name)
    return {"job_id": jid}

@router.get("/api/shots")
def get_shots():
    db = SessionLocal()
    try:
        rows = db.query(Shot).order_by(Shot.project_name.asc(), Shot.shot_no.asc()).all()
        # 一条 GROUP BY 统计各镜头关键帧数，避免逐 shot 懒加载 keyframes（N+1）
        counts = dict(db.query(Keyframe.shot_id, func.count(Keyframe.id)).group_by(Keyframe.shot_id).all())
        return [shot_to_dict(s, keyframe_count=counts.get(s.id, 0)) for s in rows]
    finally: db.close()

@router.post("/api/shots/{shot_id}/update")
def update_shot_info(shot_id: int, data: ShotUpdate):
    """重置/手动修改分镜信息（画面描述、原著文本、时长）。exclude_unset：只改显式传入的字段。"""
    payload = data.model_dump(exclude_unset=True)
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="分镜不存在")
        if "visual_desc" in payload: shot.visual_desc = str(payload["visual_desc"]).strip()[:2000]
        if "source_text" in payload: shot.source_text = str(payload["source_text"]).strip()[:5000]
        if "narration" in payload: shot.narration = str(payload["narration"]).strip()[:2000]
        if "duration" in payload: shot.duration = max(1, min(60, int(payload["duration"])))
        db.commit()
    finally:
        db.close()
    return {"message": "分镜信息已更新"}

def _run_stitch_job(jid: str, shot_id: int):
    try:
        result = stitch_shot_videos(shot_id)
        _job_update(jid, status="done", progress="完成",
                    message=f"成片拼接完成：{result['stitched_path']}（{result['segments']} 段）",
                    result=result)
    except ValueError as e:
        _job_update(jid, status="error", error=str(e))
    except Exception as e:
        logger.exception("镜头 #%s 成片拼接失败", shot_id)
        _job_update(jid, status="error", error=f"拼接失败: {e}")

@router.post("/api/shots/{shot_id}/stitch")
def stitch_shot(background_tasks: BackgroundTasks, shot_id: int):
    """把该镜头已生成的全部视频片段按帧序拼接为一个成片（video/shot_xxx.mp4）。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
    finally:
        db.close()
    jid = _new_job("stitch_video")
    background_tasks.add_task(_run_stitch_job, jid, shot_id)
    return {"message": "拼接任务已启动", "job_id": jid}

def _run_auto_repair_job(jid: str, shot_id: int):
    try:
        result = auto_repair_shot(shot_id, progress_cb=_progress_cb(jid))
        msg = f"自动修复重剪完成：保留 {result['kept']} 段、重生成 {result['regenerated']} 段"
        if result["failed"]: msg += f"，失败 {len(result['failed'])} 段"
        _job_update(jid, status="done", progress="", message=msg, result=result)
    except ValueError as e:
        _job_update(jid, status="error", error=str(e))
    except Exception as e:
        logger.exception("镜头 #%s 自动修复重剪失败", shot_id)
        _job_update(jid, status="error", error=f"自动修复失败: {e}")

@router.post("/api/shots/{shot_id}/auto-repair")
def auto_repair_shot_endpoint(background_tasks: BackgroundTasks, shot_id: int):
    """成片审核驳回后的自动修复：补齐缺失/损坏片段 → 重新拼接 → 镜头回到待审。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
    finally:
        db.close()
    jid = _new_job("auto_repair")
    background_tasks.add_task(_run_auto_repair_job, jid, shot_id)
    return {"message": "自动修复任务已启动", "job_id": jid}

@router.get("/api/shots/{shot_id}/keyframes")
def get_shot_keyframes(shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all()
        return {"shot": shot_to_dict(shot), "keyframes": [keyframe_to_dict(k) for k in kfs]}
    finally: db.close()

@router.post("/api/keyframes/{keyframe_id}/update")
def update_keyframe_prompt(keyframe_id: int, data: KeyframePromptUpdate):
    """手动修正关键帧提示词（导演把控）。exclude_unset：只改显式传入的字段。"""
    payload = data.model_dump(exclude_unset=True)
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        if "image_prompt" in payload: kf.image_prompt = str(payload["image_prompt"]).strip()[:2000]
        if "image_prompt_cn" in payload: kf.image_prompt_cn = str(payload["image_prompt_cn"]).strip()[:1000]
        if payload.get("is_continuous") is not None: kf.is_continuous = bool(payload["is_continuous"])
        db.commit()
    finally:
        db.close()
    return {"message": "关键帧信息已更新"}

def _run_single_keyframe_job(jid: str, keyframe_id: int, global_style: str):
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        shot = db.get(Shot, kf.shot_id) if kf else None
    finally:
        db.close()
    if not kf or not shot:
        _job_update(jid, status="error", error="关键帧或分镜不存在")
        return
    try:
        rel_path, ref_names = _generate_keyframe_image(shot, kf, global_style)
        _job_update(jid, status="done", progress="完成", message="关键帧生成完成",
                    result={"image_path": rel_path, "referenced_assets": ref_names})
    except Exception as e:
        logger.exception("关键帧 #%s 出图失败", keyframe_id)
        _job_update(jid, status="error", error=f"关键帧图片生成失败: {e}")


@router.post("/api/keyframes/{keyframe_id}/generate-image")
def generate_keyframe_image(keyframe_id: int, background_tasks: BackgroundTasks, data: GenerateRequest = None):
    """异步 job 模式（与资产单图一致，避免长连接被掐断）。"""
    global_style = (data.global_style if data else "") or ""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf: raise HTTPException(status_code=404, detail="关键帧不存在")
    finally:
        db.close()
    jid = _new_job("single_keyframe_image")
    background_tasks.add_task(_run_single_keyframe_job, jid, keyframe_id, global_style)
    return {"message": "关键帧出图任务已启动", "job_id": jid}

def _run_single_vision_job(jid: str, keyframe_id: int):
    try:
        result = run_visual_review(keyframe_id)
        _job_update(jid, status="done", progress="完成",
                    message=f"AI 审核：{result['verdict']}（{result['score']} 分）", result=result)
    except ValueError as e:
        _job_update(jid, status="error", error=str(e))
    except Exception as e:
        logger.exception("关键帧 #%s AI 视觉审核失败", keyframe_id)
        _job_update(jid, status="error", error=f"AI 审核失败: {e}")

@router.post("/api/keyframes/{keyframe_id}/visual-review")
def visual_review_keyframe(keyframe_id: int, background_tasks: BackgroundTasks):
    """单帧 AI 视觉审核（llamacpp-qwen 多模态）：结果持久化在 keyframes.ai_review。"""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf: raise HTTPException(status_code=404, detail="关键帧不存在")
    finally:
        db.close()
    jid = _new_job("keyframe_visual_review")
    background_tasks.add_task(_run_single_vision_job, jid, keyframe_id)
    return {"message": "AI 审核任务已启动", "job_id": jid}

def run_shot_vision_batch(jid: str, shot_id: int):
    """整镜头批量 AI 视觉审核：逐帧串行（视觉模型单并发），支持协作式取消。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            _job_update(jid, status="error", error="分镜不存在"); return
        kfs = [(k.id, k.sequence_no, bool((k.image_path or "").strip()))
               for k in db.query(Keyframe).filter(Keyframe.shot_id == shot_id)
               .order_by(Keyframe.sequence_no.asc()).all()]
    finally:
        db.close()
    todo = [(kid, seq) for kid, seq, has_img in kfs if has_img]
    skipped = len(kfs) - len(todo)
    total = len(todo)
    _job_update(jid, progress=f"AI 视觉审核开始：共 {total} 帧待审..." if total else "没有已生成图片的关键帧")

    ok, failed = [], []
    for idx, (kid, seq) in enumerate(todo):
        if is_cancelled(jid):
            _job_update(jid, status="cancelled", progress="", message=f"任务已取消：已完成 {len(ok)} 帧")
            return
        _job_update(jid, progress=f"正在 AI 审核第 {idx + 1}/{total} 帧：KF{seq}...")
        try:
            result = run_visual_review(kid)
            ok.append({"id": kid, "sequence_no": seq, **result})
        except Exception as e:
            failed.append({"id": kid, "sequence_no": seq, "error": str(e)[:200]})
            logger.exception("关键帧 #%s AI 审核失败", kid)
    msg = f"AI 审核完成：{len(ok)} 帧"
    if failed: msg += f"，失败 {len(failed)} 帧"
    if skipped: msg += f"，跳过未生成 {skipped} 帧"
    _job_update(jid, status="done", message=msg, progress="", result={"ok": ok, "failed": failed, "skipped": skipped})

@router.post("/api/shots/{shot_id}/visual-review")
def visual_review_shot(shot_id: int, background_tasks: BackgroundTasks):
    """整镜头批量 AI 视觉审核（只审已生成图片的关键帧）。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
    finally:
        db.close()
    jid = _new_job("batch_visual_review")
    background_tasks.add_task(run_shot_vision_batch, jid, shot_id)
    return {"message": "批量 AI 审核任务已启动", "job_id": jid}

def _run_single_video_seg_vision_job(jid: str, segment_id: int):
    try:
        result = review_seg_ai(segment_id)
        _job_update(jid, status="done", progress="完成",
                    message=f"AI 审核：{result['verdict']}（{result['score']} 分）", result=result)
    except ValueError as e:
        _job_update(jid, status="error", error=str(e))
    except Exception as e:
        logger.exception("视频片段 #%s AI 视觉审核失败", segment_id)
        _job_update(jid, status="error", error=f"AI 审核失败: {e}")

@router.post("/api/video_segments/{segment_id}/visual-review")
def visual_review_video_segment(segment_id: int, background_tasks: BackgroundTasks):
    """单片段 AI 视觉审核：ffmpeg 均匀抽帧后多图送审，结果持久化在 video_segments.ai_review。"""
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, segment_id)
        if not seg: raise HTTPException(status_code=404, detail="视频片段不存在")
    finally:
        db.close()
    jid = _new_job("video_segment_visual_review")
    background_tasks.add_task(_run_single_video_seg_vision_job, jid, segment_id)
    return {"message": "AI 审核任务已启动", "job_id": jid}

def run_shot_segments_vision_batch(jid: str, shot_id: int):
    """整镜头批量视频片段 AI 审核：逐段串行，只审已有视频文件的片段，支持协作式取消。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            _job_update(jid, status="error", error="分镜不存在"); return
        segs = [(v.id, v.start_frame_id, (v.video_path or "").strip())
                for v in db.query(VideoSegment).filter(VideoSegment.shot_id == shot_id)
                .order_by(VideoSegment.start_frame_id.asc()).all()]
    finally:
        db.close()
    todo = [(vid, sfid) for vid, sfid, vp in segs if vp and os.path.isfile(os.path.join(config.CLIPS_VIDEO_DIR, os.path.basename(vp)))]
    skipped = len(segs) - len(todo)
    total = len(todo)
    _job_update(jid, progress=f"视频片段 AI 审核开始：共 {total} 段待审..." if total else "没有已生成视频的视频片段")

    ok, failed = [], []
    for idx, (vid, sfid) in enumerate(todo):
        if is_cancelled(jid):
            _job_update(jid, status="cancelled", progress="", message=f"任务已取消：已完成 {len(ok)} 段")
            return
        _job_update(jid, progress=f"正在 AI 审核第 {idx + 1}/{total} 段...")
        try:
            result = review_seg_ai(vid)
            ok.append({"id": vid, "start_frame_id": sfid, **result})
        except Exception as e:
            failed.append({"id": vid, "start_frame_id": sfid, "error": str(e)[:200]})
            logger.exception("视频片段 #%s AI 审核失败", vid)
    msg = f"AI 审核完成：{len(ok)} 段"
    if failed: msg += f"，失败 {len(failed)} 段"
    if skipped: msg += f"，跳过未生成 {skipped} 段"
    _job_update(jid, status="done", message=msg, progress="", result={"ok": ok, "failed": failed, "skipped": skipped})

@router.post("/api/shots/{shot_id}/visual-review-segments")
def visual_review_shot_segments(shot_id: int, background_tasks: BackgroundTasks):
    """整镜头批量视频片段 AI 审核（只审已有视频文件的片段）。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
    finally:
        db.close()
    jid = _new_job("batch_video_segment_review")
    background_tasks.add_task(run_shot_segments_vision_batch, jid, shot_id)
    return {"message": "批量 AI 审核任务已启动", "job_id": jid}

_KF_BATCH_LOCK = threading.Lock()
_KF_BATCH_RUNNING = False

def run_keyframe_batch(jid: str, shot_id: int, global_style: str = ""):
    global _KF_BATCH_RUNNING
    try:
        db = SessionLocal()
        try:
            shot = db.get(Shot, shot_id)
            if not shot: _job_update(jid, status="error", error="分镜不存在"); return
            kfs = [k for k in db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all() if not (k.image_path or "").strip()]
        finally: db.close()
        total = len(kfs)
        _job_update(jid, progress=f"批量关键帧生成开始：共 {total} 帧...")
        ok, failed = [], []
        for idx, kf in enumerate(kfs):
            if is_cancelled(jid):
                _job_update(jid, status="cancelled", progress="", message=f"任务已取消：已完成 {len(ok)} 帧")
                return
            _job_update(jid, progress=f"正在生成关键帧 {idx + 1}/{total}：KF{kf.sequence_no}...")
            try:
                rel, ref_names = _generate_keyframe_image(shot, kf, global_style)
                ok.append({"id": kf.id, "sequence_no": kf.sequence_no, "image_path": rel})
            except Exception as e:
                failed.append({"id": kf.id, "sequence_no": kf.sequence_no, "error": str(e)[:200]})
        _job_update(jid, status="done", message=f"批量关键帧生成完成：成功 {len(ok)} 帧", progress="", result={"total": total, "ok": ok, "failed": failed})
    finally:
        with _KF_BATCH_LOCK: _KF_BATCH_RUNNING = False

@router.post("/api/shots/{shot_id}/generate-all-keyframes")
def generate_all_keyframes(shot_id: int, background_tasks: BackgroundTasks, data: GenerateRequest = None):
    global _KF_BATCH_RUNNING
    with _KF_BATCH_LOCK:
        if _KF_BATCH_RUNNING: raise HTTPException(status_code=409, detail="已有批量关键帧任务在运行")
        _KF_BATCH_RUNNING = True
    try:
        global_style = (data.global_style if data else "") or ""
        jid = _new_job("batch_keyframes")
    except Exception:
        with _KF_BATCH_LOCK: _KF_BATCH_RUNNING = False
        raise
    background_tasks.add_task(run_keyframe_batch, jid, shot_id, global_style)
    return {"message": "批量关键帧任务已启动", "job_id": jid}

@router.get("/api/shots/{shot_id}/video_segments")
def get_shot_video_segments(shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
        # 按起始帧排序保证展示顺序稳定；附带首尾帧号供前端显示 "KF12→KF13"
        segs = db.query(VideoSegment).filter(VideoSegment.shot_id == shot_id)\
                 .order_by(VideoSegment.start_frame_id.asc()).all()
        kf_seq = {k.id: k.sequence_no for k in db.query(Keyframe).filter(Keyframe.shot_id == shot_id).all()}
        out = []
        for v in segs:
            d = video_segment_to_dict(v)
            d["start_frame_no"] = kf_seq.get(v.start_frame_id)
            d["end_frame_no"] = kf_seq.get(v.end_frame_id)
            out.append(d)
        return {"shot": shot_to_dict(shot), "video_segments": out}
    finally: db.close()

def _run_single_video_job(jid: str, segment_id: int):
    """单段视频重绘：原地更新 video_path 并重置审核状态（内容已变，需重新审）。"""
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, segment_id)
        if not seg:
            _job_update(jid, status="error", error="视频片段不存在"); return
        shot = db.get(Shot, seg.shot_id)
        start_kf = db.get(Keyframe, seg.start_frame_id)
        end_kf = db.get(Keyframe, seg.end_frame_id)
    finally:
        db.close()
    if not (shot and start_kf and end_kf):
        _job_update(jid, status="error", error="片段关联的镜头或关键帧缺失，无法重绘")
        return
    try:
        rel = _generate_video_segment(shot, start_kf, end_kf)
        db = SessionLocal()
        try:
            seg = db.get(VideoSegment, segment_id)
            if seg:
                seg.video_path = rel
                seg.review_status = "pending"
                db.commit()
        finally:
            db.close()
        _job_update(jid, status="done", progress="完成", message="视频片段重绘完成",
                    result={"video_path": rel})
    except Exception as e:
        logger.exception("视频段 #%s 重绘失败", segment_id)
        _job_update(jid, status="error", error=f"视频重绘失败: {e}")

@router.post("/api/video_segments/{segment_id}/regenerate")
def regenerate_video_segment(segment_id: int, background_tasks: BackgroundTasks):
    """单段重绘：只重新渲染这一对首尾帧，不影响其它片段（批量任务的重试入口）。"""
    db = SessionLocal()
    try:
        seg = db.get(VideoSegment, segment_id)
        if not seg: raise HTTPException(status_code=404, detail="视频片段不存在")
    finally:
        db.close()
    jid = _new_job("regenerate_video")
    background_tasks.add_task(_run_single_video_job, jid, segment_id)
    return {"message": "视频重绘任务已启动", "job_id": jid}

def run_video_batch(jid: str, shot_id: int):
    global _VIDEO_BATCH_RUNNING
    try:
        db = SessionLocal()
        try:
            shot = db.get(Shot, shot_id)
            if not shot: _job_update(jid, status="error", error="分镜不存在"); return
            kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all()
            # 已有成片的帧对直接跳过：重复点击"生成视频"不会重复渲染、不产生重复行与孤儿文件
            existing_pairs = {(s.start_frame_id, s.end_frame_id)
                              for s in db.query(VideoSegment).filter(VideoSegment.shot_id == shot_id).all()}
        finally: db.close()
        if len(kfs) < 2: _job_update(jid, status="error", error="关键帧少于2张，无法生成"); return

        pairs = []
        skipped = 0
        for i in range(len(kfs) - 1):
            sk, ek = kfs[i], kfs[i + 1]
            cont = bool(ek.is_continuous) if ek.is_continuous is not None else True
            if not cont: continue
            if (sk.id, ek.id) in existing_pairs:
                skipped += 1
                continue
            pairs.append({"start": sk, "end": ek})

        ok, failed = [], []
        for idx, p in enumerate(pairs):
            if is_cancelled(jid):
                _job_update(jid, status="cancelled", progress="", message=f"任务已取消：已完成 {len(ok)} 段")
                return
            _job_update(jid, progress=f"正在生成视频 {idx + 1}/{len(pairs)}：KF{p['start'].sequence_no}-KF{p['end'].sequence_no}...")
            try:
                rel = _generate_video_segment(shot, p["start"], p["end"])
                db = SessionLocal()
                try:
                    seg = VideoSegment(shot_id=shot_id, start_frame_id=p["start"].id, end_frame_id=p["end"].id, video_path=rel)
                    db.add(seg); db.commit()
                finally:
                    db.close()  # commit 失败也必须归还连接，避免批处理循环泄漏 session
                ok.append(rel)
            except Exception as e:
                failed.append({"pair": f"KF{p['start'].sequence_no}-KF{p['end'].sequence_no}", "error": str(e)[:200]})
                logger.exception("视频段 KF%s-KF%s 生成失败", p["start"].sequence_no, p["end"].sequence_no)
        msg = f"视频生成完成：成功 {len(ok)} 段"
        if failed: msg += f"，失败 {len(failed)} 段"
        if skipped: msg += f"，跳过已有 {skipped} 段"
        _job_update(jid, status="done", message=msg, progress="", result={"ok": ok, "failed": failed, "skipped": skipped})
    finally:
        with _VIDEO_BATCH_LOCK: _VIDEO_BATCH_RUNNING = False

_VIDEO_BATCH_LOCK = threading.Lock()
_VIDEO_BATCH_RUNNING = False


@router.post("/api/shots/{shot_id}/generate-videos")
def generate_shot_videos(shot_id: int, background_tasks: BackgroundTasks):
    global _VIDEO_BATCH_RUNNING
    with _VIDEO_BATCH_LOCK:
        if _VIDEO_BATCH_RUNNING: raise HTTPException(status_code=409, detail="已有批量视频任务在运行")
        _VIDEO_BATCH_RUNNING = True
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            with _VIDEO_BATCH_LOCK: _VIDEO_BATCH_RUNNING = False
            raise HTTPException(status_code=404, detail="分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).all()
    finally:
        db.close()
    if len(kfs) < 2:
        with _VIDEO_BATCH_LOCK: _VIDEO_BATCH_RUNNING = False
        raise HTTPException(status_code=400, detail="关键帧少于2张")
    try:
        jid = _new_job("batch_videos")
    except Exception:
        with _VIDEO_BATCH_LOCK: _VIDEO_BATCH_RUNNING = False
        raise
    background_tasks.add_task(run_video_batch, jid, shot_id)
    return {"message": "视频生成任务已启动", "job_id": jid}

# =====================================================================
# 维护：孤儿生成文件清理（磁盘与数据库漂移治理）
# =====================================================================
@router.post("/api/maintenance/gc-orphans")
def gc_orphan_files(data: GcOrphansRequest = None):
    """扫描 generated/ 与 clips/video/，删除【未被任何数据库记录引用】且超过龄期的文件。

    默认 dry_run=true 只报告不删除；确认列表后传 {"dry_run": false} 执行。
    出图中途失败（先写盘、后更新 DB）产生的孤儿文件由此收敛。
    """
    req = data or GcOrphansRequest()
    older_than_days = max(int(req.older_than_days), 0)
    dry_run = bool(req.dry_run)
    cutoff = time.time() - older_than_days * 86400

    # 1) 收集所有被引用的文件名
    referenced = set()
    db = SessionLocal()
    try:
        for a in db.query(Asset.image_path).all():
            if a[0]: referenced.add(os.path.basename(a[0]))
        for k in db.query(Keyframe.image_path).all():
            if k[0]: referenced.add(os.path.basename(k[0]))
        for v in db.query(VideoSegment.video_path).all():
            if v[0]: referenced.add(os.path.basename(v[0]))
    finally:
        db.close()
    referenced.add("placeholder_white.png")  # 工作流占位图永不删除

    # 2) 扫描两个生成目录
    deleted, kept_orphan = [], []
    for directory in (GENERATED_DIR, _clips_video_dir()):
        if not os.path.isdir(directory): continue
        for fname in os.listdir(directory):
            path = os.path.join(directory, fname)
            if not os.path.isfile(path) or fname in referenced: continue
            if os.path.getmtime(path) >= cutoff: continue  # 龄期不够，先留着
            if dry_run:
                kept_orphan.append(fname)
            else:
                try:
                    os.remove(path)
                    deleted.append(fname)
                except OSError as e:
                    logger.warning("删除孤儿文件失败 %s: %s", fname, e)

    msg = (f"[演练] 发现 {len(kept_orphan)} 个可清理的孤儿文件" if dry_run
           else f"已清理 {len(deleted)} 个孤儿文件")
    logger.info("GC 孤儿文件：%s", msg)
    return {"message": msg, "dry_run": dry_run, "files": kept_orphan if dry_run else deleted}
