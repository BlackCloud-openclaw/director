"""所有 FastAPI 路由（从 main.py 拆分）。统一挂到 APIRouter，由 main.py include_router。"""
import threading

from fastapi import APIRouter, HTTPException, BackgroundTasks

from database import SessionLocal, Asset, AssetVariant, Shot, Keyframe, VideoSegment
from models.schemas import (
    ReviewRequest, NovelInput, AssetPromptUpdate, AssetMergeRequest,
    AssetDeleteRequest, ShotUpdate, KeyframePromptUpdate,
)
from services.jobs import _new_job, _job_update, _run_job
from services.comfyui_service import (
    _comfyui_generate_one, _generate_keyframe_image, _generate_video_segment,
)
from services.storyboard_service import (
    process_novel_sync, process_storyboard_sync,
    shot_to_dict, keyframe_to_dict, video_segment_to_dict,
)

router = APIRouter()

# =====================================================================
# 资产接口
# =====================================================================
@router.get("/api/assets")
def get_assets():
    db = SessionLocal()
    try:
        from sqlalchemy import case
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
def update_asset_info(asset_id: int, data: dict):
    """重置/手动修改资产信息（名称、类型、描述、提示词）。"""
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        if "name" in data: asset.name = str(data["name"]).strip()[:100]
        if "asset_type" in data: asset.asset_type = str(data["asset_type"]).strip()
        if "description" in data: asset.description = str(data["description"]).strip()[:300]
        if "image_prompt" in data: asset.image_prompt = str(data["image_prompt"]).strip()[:2000]
        if "image_prompt_cn" in data: asset.image_prompt_cn = str(data["image_prompt_cn"]).strip()[:1000]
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
            if s.image_path and not target.image_path: target.image_path = s.image_path
            elif s.image_path and target.image_path and len(s.image_path) > len(target.image_path): target.image_path = s.image_path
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


@router.post("/api/assets/{asset_id}/generate-image")
def generate_asset_image(asset_id: int, data: dict = None):
    global_style = data.get("global_style", "") if data else ""
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset: raise HTTPException(status_code=404, detail="资产不存在")
        prompt = (asset.image_prompt or "").strip()
        if not prompt: raise HTTPException(status_code=400, detail="该资产没有英文 image_prompt，无法出图")
    finally:
        db.close()

    try:
        rel_path, _kb = _comfyui_generate_one(prompt, asset_id, global_style)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"图片生成失败: {e}")
    return {"message": "图片生成完成", "image_url": f"/assets/{rel_path}", "image_path": rel_path}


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

        skipped_no_prompt = [name for _id, name, p in todo if not p]
        todo = [(i, n, p) for i, n, p in todo if p]
        total = len(todo)
        _job_update(jid, progress=f"批量出图开始：共 {total} 个资产待生成..." if total else "没有需要生成的资产",
                    message=f"待生成 {total} 个资产")

        ok, failed = [], []
        for idx, (aid, name, p) in enumerate(todo):
            _job_update(jid, progress=f"正在生成第 {idx + 1}/{total} 个：{name}...")
            try:
                _comfyui_generate_one(p, aid, global_style)
                ok.append(name)
            except Exception as e:
                failed.append({"id": aid, "name": name, "error": str(e)[:200]})
                print(f"❌ 批量出图 #{aid} {name} 失败: {e}")

        msg = f"批量生成完成：成功 {len(ok)} 个"
        if failed: msg += f"，失败 {len(failed)} 个"
        _job_update(jid, status="done", message=msg, progress="", result={"total": total, "ok": ok, "failed": failed})
    except Exception as e:
        _job_update(jid, status="error", error=f"批量任务内部错误: {e}", progress="")
    finally:
        with _BATCH_LOCK:
            _BATCH_RUNNING = False

@router.post("/api/assets/generate-all-images")
def generate_all_images(background_tasks: BackgroundTasks, data: dict = None):
    global _BATCH_RUNNING
    with _BATCH_LOCK:
        if _BATCH_RUNNING: raise HTTPException(status_code=409, detail="已有批量生成任务在运行")
        _BATCH_RUNNING = True

    global_style = data.get("global_style", "") if data else ""
    jid = _new_job()
    background_tasks.add_task(run_batch_images, jid, global_style)
    return {"message": "批量生成任务已启动，请留意后端日志和表格刷新", "job_id": jid}

@router.post("/api/generate-assets")
def generate_assets(data: NovelInput):
    jid = _new_job()
    threading.Thread(target=_run_job, args=(jid, process_novel_sync, data.novel_text, data.project_name), daemon=True).start()
    return {"job_id": jid}

@router.get("/api/job/{job_id}")
def get_job(job_id: str):
    from services.jobs import _JOBS, _JOBS_LOCK
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job: raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return dict(job)

@router.post("/api/generate-storyboard")
def generate_storyboard(data: NovelInput):
    jid = _new_job()
    threading.Thread(target=_run_job, args=(jid, process_storyboard_sync, data.novel_text, data.project_name), daemon=True).start()
    return {"job_id": jid}

@router.get("/api/shots")
def get_shots():
    db = SessionLocal()
    try:
        rows = db.query(Shot).order_by(Shot.project_name.asc(), Shot.shot_no.asc()).all()
        return [shot_to_dict(s) for s in rows]
    finally: db.close()

@router.get("/api/shots/{shot_id}/keyframes")
def get_shot_keyframes(shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all()
        return {"shot": shot_to_dict(shot), "keyframes": [keyframe_to_dict(k) for k in kfs]}
    finally: db.close()

@router.post("/api/keyframes/{keyframe_id}/generate-image")
def generate_keyframe_image(keyframe_id: int, data: dict = None):
    global_style = data.get("global_style", "") if data else ""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf: raise HTTPException(status_code=404, detail="关键帧不存在")
        shot = db.get(Shot, kf.shot_id)
        if not shot: raise HTTPException(status_code=404, detail="关联分镜不存在")
    finally: db.close()
    try:
        rel_path, ref_names = _generate_keyframe_image(shot, kf, global_style)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"关键帧图片生成失败: {e}")
    return {"message": "关键帧生成完成", "image_path": rel_path, "referenced_assets": ref_names}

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
def generate_all_keyframes(shot_id: int, background_tasks: BackgroundTasks, data: dict = None):
    global _KF_BATCH_RUNNING
    with _KF_BATCH_LOCK:
        if _KF_BATCH_RUNNING: raise HTTPException(status_code=409, detail="已有批量关键帧任务在运行")
        _KF_BATCH_RUNNING = True
    global_style = data.get("global_style", "") if data else ""
    jid = _new_job()
    background_tasks.add_task(run_keyframe_batch, jid, shot_id, global_style)
    return {"message": "批量关键帧任务已启动", "job_id": jid}

@router.get("/api/shots/{shot_id}/video_segments")
def get_shot_video_segments(shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
        segs = db.query(VideoSegment).filter(VideoSegment.shot_id == shot_id).all()
        return {"shot": shot_to_dict(shot), "video_segments": [video_segment_to_dict(v) for v in segs]}
    finally: db.close()

def run_video_batch(jid: str, shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: _job_update(jid, status="error", error="分镜不存在"); return
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all()
    finally: db.close()
    if len(kfs) < 2: _job_update(jid, status="error", error="关键帧少于2张，无法生成"); return

    pairs = []
    for i in range(len(kfs) - 1):
        sk, ek = kfs[i], kfs[i + 1]
        cont = bool(ek.is_continuous) if ek.is_continuous is not None else True
        if cont: pairs.append({"start": sk, "end": ek})
    
    ok, failed = [], []
    for idx, p in enumerate(pairs):
        _job_update(jid, progress=f"正在生成视频 {idx + 1}/{len(pairs)}：KF{p['start'].sequence_no}-KF{p['end'].sequence_no}...")
        try:
            rel = _generate_video_segment(shot, p["start"], p["end"])
            db = SessionLocal()
            seg = VideoSegment(shot_id=shot_id, start_frame_id=p["start"].id, end_frame_id=p["end"].id, video_path=rel)
            db.add(seg); db.commit(); db.close()
            ok.append(rel)
        except Exception as e:
            failed.append({"pair": f"KF{p['start'].sequence_no}-KF{p['end'].sequence_no}", "error": str(e)})
    _job_update(jid, status="done", message=f"视频生成完成：成功 {len(ok)} 段", progress="")

@router.post("/api/shots/{shot_id}/generate-videos")
def generate_shot_videos(shot_id: int, background_tasks: BackgroundTasks):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot: raise HTTPException(status_code=404, detail="分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).all()
    finally: db.close()
    if len(kfs) < 2: raise HTTPException(status_code=400, detail="关键帧少于2张")
    jid = _new_job()
    background_tasks.add_task(run_video_batch, jid, shot_id)
    return {"message": "视频生成任务已启动", "job_id": jid}