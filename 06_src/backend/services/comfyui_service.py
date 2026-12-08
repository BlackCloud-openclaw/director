"""ComfyUI 生成逻辑。"""
import json
import logging
import os
import random
import time
import difflib
import threading
import requests
from PIL import Image
from fastapi import HTTPException
from database import SessionLocal, Asset, Keyframe
import config
from models.schemas import DEFAULT_PROJECT

logger = logging.getLogger("director.comfyui")

COMFYUI_URL = config.COMFYUI_URL
ASSETS_DIR = config.ASSETS_DIR
GENERATED_DIR = config.GENERATED_DIR

class _ComfyUIError(Exception):
    """轮询期间发现的确定性失败（如 ComfyUI 报错）。必须穿透通用 except，快速失败而非空转到超时。"""

# 单 GPU 串行闸门：所有 ComfyUI 提交（单张/批量/视频）共用同一把锁，
# 避免多类任务并发打爆显存或互相排队造成假死。批处理循环内部本来就是串行的，
# 这里只负责把"单张接口"和"不同批次"也纳入同一队列。
_GPU_LOCK = threading.Lock()

def _clips_video_dir() -> str:
    os.makedirs(config.CLIPS_VIDEO_DIR, exist_ok=True)
    return config.CLIPS_VIDEO_DIR

def _ensure_placeholder_image() -> str:
    """生成一张纯白占位图，用于填充工作流中多余的 LoadImage 槽位，防止人脸重复融合导致崩坏。"""
    os.makedirs(GENERATED_DIR, exist_ok=True)
    path = os.path.join(GENERATED_DIR, "placeholder_white.png")
    if not os.path.exists(path):
        Image.new('RGB', (512, 512), color=(255, 255, 255)).save(path)
    return path

# ================= 基础工作流 =================
def _load_workflow() -> dict:
    fname = "image_qwen_image_2_1_turbo_t2i.json"
    cands = [os.getenv("COMFYUI_WORKFLOW", ""), os.path.join("/app/workflows", fname), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "workflows", fname), "/workspace/director/06_src/workflows/" + fname]
    for c in cands:
        if c and os.path.isfile(c):
            with open(c, "r", encoding="utf-8") as f: return json.load(f)
    raise HTTPException(status_code=500, detail=f"找不到文生图工作流: {fname}")

def _inject_prompt(workflow: dict, prompt: str):
    for node in workflow.values():
        if node.get("class_type") == "ComfySwitchNode":
            node.setdefault("inputs", {})["switch"] = False
            node["inputs"]["on_false"] = prompt
            return
    for node in workflow.values():
        ct = node.get("class_type", "")
        if ct in ("TextEncodeQwenImage21", "CLIPTextEncode"):
            node.setdefault("inputs", {})["prompt"] = prompt
            return
    raise HTTPException(status_code=500, detail="工作流中未找到可注入提示词的节点")

def _find_image_output(outputs: dict):
    for node_out in (outputs or {}).values():
        if isinstance(node_out, dict) and node_out.get("images"):
            img = node_out["images"][0]
            if isinstance(img, dict) and img.get("filename"): return img
    return None

def _wait_comfyui_image(pid: str, timeout: int = 1800):
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        try:
            h = requests.get(f"{COMFYUI_URL}/history/{pid}", timeout=(10, 30))
            if h.status_code != 200: continue
            hist = (h.json() or {}).get(pid)
            if not hist: continue
            status = hist.get("status") or {}
            if status.get("status_str") == "error": raise _ComfyUIError("ComfyUI 生成失败")
            img = _find_image_output(hist.get("outputs"))
            if img: return img
        except _ComfyUIError as e:
            raise HTTPException(status_code=502, detail=str(e))
        except Exception as e: logger.warning("轮询 ComfyUI: %s", e)
    raise HTTPException(status_code=502, detail="ComfyUI 生成超时")

# ================= 资产图（文生图） =================
def _comfyui_generate_one(prompt: str, asset_id: int, global_style: str = ""):
    with _GPU_LOCK:
        final_prompt = f"{global_style} {prompt}".strip() if global_style else prompt
        try:
            wf = _load_workflow()
            _inject_prompt(wf, final_prompt)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"加载工作流失败: {e}")

        try:
            r = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": wf}, timeout=(10, 60))
            r.raise_for_status()
            pid = (r.json() or {}).get("prompt_id")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"提交 ComfyUI 失败: {e}")

        img = _wait_comfyui_image(pid)
        try:
            q = {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
            data = requests.get(f"{COMFYUI_URL}/view", params=q, timeout=(10, 300))
            data.raise_for_status()
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"下载图片失败: {e}")

    os.makedirs(GENERATED_DIR, exist_ok=True)
    fname = f"asset_{asset_id}_{int(time.time())}.png"
    with open(os.path.join(GENERATED_DIR, fname), "wb") as f: f.write(data.content)

    rel_path = f"generated/{fname}"
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if asset:
            asset.image_path = rel_path
            db.commit()
    finally: db.close()
    return rel_path, len(data.content) // 1024

# ================= 关键帧（图生图） =================
I2I_WORKFLOW_NAME = "image_qwen_image_2_1_turbo_image_edit.json"

def _load_i2i_workflow() -> dict:
    cands = [os.getenv("COMFYUI_I2I_WORKFLOW", ""), os.path.join("/app/workflows", I2I_WORKFLOW_NAME), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "workflows", I2I_WORKFLOW_NAME), "/workspace/director/06_src/workflows/" + I2I_WORKFLOW_NAME]
    for c in cands:
        if c and os.path.isfile(c):
            with open(c, "r", encoding="utf-8") as f: return json.load(f)
    raise HTTPException(status_code=500, detail="找不到图生图工作流")

def _upload_reference_image(local_path: str) -> str:
    with open(local_path, "rb") as f:
        r = requests.post(f"{COMFYUI_URL}/upload/image", files={"image": (os.path.basename(local_path), f, "image/png")}, data={"subfolder": "", "type": "input"}, timeout=(10, 120))
    r.raise_for_status()
    return (r.json() or {}).get("name")

def _collect_character_references(shot, limit: int = 4):
    try: chars = json.loads(shot.characters or "[]")
    except: chars = []
    
    db = SessionLocal()
    try:
        all_chars = db.query(Asset).filter(Asset.project_name == (shot.project_name or DEFAULT_PROJECT), Asset.asset_type == "character").all()
        char_map = {c.name: c for c in all_chars if c.image_path}
    finally: db.close()

    out = []
    for cname in chars:
        if len(out) >= limit: break
        matched = char_map.get(cname)
        if not matched:
            best_ratio = 0
            for k, v in char_map.items():
                if cname in k or k in cname:
                    matched = v; break
                ratio = difflib.SequenceMatcher(None, cname, k).ratio()
                if ratio > 0.5 and ratio > best_ratio:
                    best_ratio = ratio; matched = v
                    
        if matched:
            p = os.path.join(ASSETS_DIR, matched.image_path)
            if os.path.isfile(p): out.append((matched.name, p))
            
    logger.info("垫图匹配: 镜头需要 %s，实际找到 %s（共 %s 张）", chars, [n for n, _ in out], len(out))
    return out

def _set_reference_images_multi(workflow: dict, filenames: list):
    nodes = [n for n in workflow.values() if n.get("class_type") == "LoadImage"]
    if not nodes: return
    
    if not filenames:
        placeholder_local = _ensure_placeholder_image()
        placeholder_name = _upload_reference_image(placeholder_local)
        for node in nodes:
            node.setdefault("inputs", {})["image"] = placeholder_name
        return
    
    placeholder_local = _ensure_placeholder_image()
    placeholder_name = _upload_reference_image(placeholder_local)
    
    for i, node in enumerate(nodes):
        if i < len(filenames):
            node.setdefault("inputs", {})["image"] = filenames[i]
        else:
            node.setdefault("inputs", {})["image"] = placeholder_name

def _inject_i2i_prompt(workflow: dict, prompt: str):
    for node in workflow.values():
        if node.get("class_type") == "ComfySwitchNode":
            ins = node.get("inputs", {})
            if isinstance(ins.get("on_false"), str):
                ins["switch"] = False
                ins["on_false"] = prompt
                return
    for node in workflow.values():
        if node.get("class_type") == "TextEncodeQwenImage21":
            node.setdefault("inputs", {})["prompt"] = prompt
            return
    raise HTTPException(status_code=500, detail="未找到注入节点")

def _randomize_seed(workflow: dict):
    """把工作流里所有 seed/noise 相关输入设为随机数，确保每次出图结果不同。
    【极其重要】绝对不要动 'noise' 键，因为它是连线（数组），不是整数！"""
    for node in workflow.values():
        ins = node.get("inputs", {})
        for k in list(ins.keys()):
            # 只命中包含 seed 的键（如 seed, noise_seed 等）
            if "seed" in k.lower():
                ins[k] = random.randint(1, 100000000)

def _generate_keyframe_image(shot, kf, global_style: str = "") -> tuple:
    kf_id = kf.id
    prompt = f"{global_style} {kf.image_prompt}".strip() if global_style else (kf.image_prompt or "").strip()
    if not prompt: raise ValueError(f"关键帧 #{kf_id} 没有 Prompt")

    with _GPU_LOCK:
        refs = _collect_character_references(shot, limit=4)
        up_names = [_upload_reference_image(p) for _n, p in refs]

        wf = _load_i2i_workflow()
        _set_reference_images_multi(wf, up_names)
        _inject_i2i_prompt(wf, prompt)
        _randomize_seed(wf)

        r = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": wf}, timeout=(10, 60))
        r.raise_for_status()
        pid = (r.json() or {}).get("prompt_id")
        ref_names = ", ".join(n for n, _p in refs) if refs else "无垫图(纯文本)"

        img = _wait_comfyui_image(pid)
        q = {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
        data = requests.get(f"{COMFYUI_URL}/view", params=q, timeout=(10, 300))
        data.raise_for_status()

    os.makedirs(GENERATED_DIR, exist_ok=True)
    fname = f"kf_{kf_id}_{int(time.time())}.png"
    with open(os.path.join(GENERATED_DIR, fname), "wb") as f: f.write(data.content)

    rel_path = f"generated/{fname}"
    ref_ids = ",".join(str(i) for i in (_asset_id_of(p) for _n, p in refs) if i)
    db = SessionLocal()
    try:
        k = db.get(Keyframe, kf_id)
        if k:
            k.image_path = rel_path
            k.referenced_assets = ref_names[:500]
            k.referenced_asset_ids = ref_ids[:500]
            db.commit()
    finally: db.close()
    return rel_path, ref_names


def _asset_id_of(abs_path: str):
    """由垫图绝对路径反查资产 ID（image_path 唯一对应一行资产），用于精确溯源。"""
    try:
        rel = os.path.relpath(abs_path, ASSETS_DIR).replace(os.sep, "/")
    except ValueError:
        return ""
    db = SessionLocal()
    try:
        a = db.query(Asset).filter(Asset.image_path == rel).first()
        return a.id if a else ""
    finally:
        db.close()

# ================= 视频片段 =================
VIDEO_WORKFLOW_NAME = "video_wan2_2_14B_fun_inpaint.json"

def _load_video_workflow() -> dict:
    cands = [os.getenv("COMFYUI_VIDEO_WORKFLOW", ""), os.path.join("/app/workflows", VIDEO_WORKFLOW_NAME), os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "workflows", VIDEO_WORKFLOW_NAME), "/workspace/director/06_src/workflows/" + VIDEO_WORKFLOW_NAME]
    for c in cands:
        if c and os.path.isfile(c):
            with open(c, "r", encoding="utf-8") as f: return json.load(f)
    raise HTTPException(status_code=500, detail="找不到视频工作流")

def _inject_video_frames(workflow: dict, start_name: str, end_name: str):
    load_nodes = [(nid, n) for nid, n in workflow.items() if n.get("class_type") == "LoadImage"]
    if len(load_nodes) < 2: raise HTTPException(status_code=500, detail="视频工作流 LoadImage 不足")
    workflow[load_nodes[0][0]]["inputs"]["image"] = start_name
    workflow[load_nodes[1][0]]["inputs"]["image"] = end_name

def _inject_video_prompt(workflow: dict, prompt: str):
    encoded = [(nid, n) for nid, n in workflow.items() if n.get("class_type") == "CLIPTextEncode"]
    if encoded: encoded[-1][1]["inputs"]["text"] = prompt

def _find_media_output(outputs: dict):
    for node_out in (outputs or {}).values():
        if isinstance(node_out, dict):
            for key in ("videos", "gifs", "images"):
                if node_out.get(key): return node_out[key][0]
    return None

def _wait_comfyui_video(pid: str, timeout: int = 1800):
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        try:
            h = requests.get(f"{COMFYUI_URL}/history/{pid}", timeout=(10, 30))
            hist = (h.json() or {}).get(pid)
            if hist:
                if hist.get("status", {}).get("status_str") == "error": raise _ComfyUIError("视频生成失败")
                media = _find_media_output(hist.get("outputs"))
                if media: return media
        except _ComfyUIError as e:
            raise HTTPException(status_code=502, detail=str(e))
        except Exception as e: logger.warning("轮询视频: %s", e)
    raise HTTPException(status_code=502, detail="视频生成超时")

def _generate_video_segment(shot, start_kf, end_kf) -> str:
    start_p, end_p = start_kf.image_path, end_kf.image_path
    if not start_p or not end_p: raise ValueError("首尾帧图片未生成")

    with _GPU_LOCK:
        start_name = _upload_reference_image(os.path.join(ASSETS_DIR, start_p))
        end_name = _upload_reference_image(os.path.join(ASSETS_DIR, end_p))

        wf = _load_video_workflow()
        _inject_video_frames(wf, start_name, end_name)
        _inject_video_prompt(wf, shot.visual_desc or "")
        _randomize_seed(wf)

        r = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": wf}, timeout=(10, 60))
        r.raise_for_status()
        pid = (r.json() or {}).get("prompt_id")

        media = _wait_comfyui_video(pid)
        q = {"filename": media["filename"], "subfolder": media.get("subfolder", ""), "type": media.get("type", "output")}
        data = requests.get(f"{COMFYUI_URL}/view", params=q, timeout=(10, 300))
        data.raise_for_status()

    vdir = _clips_video_dir()
    os.makedirs(vdir, exist_ok=True)
    fname = f"vs_{start_kf.id}_{end_kf.id}_{int(time.time())}.mp4"
    with open(os.path.join(vdir, fname), "wb") as f: f.write(data.content)

    return f"video/{fname}"
