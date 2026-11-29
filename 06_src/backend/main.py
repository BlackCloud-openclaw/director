from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect as sa_inspect, text, case
from database import engine, Base, SessionLocal, Asset, AssetVariant, Shot, Keyframe
from pydantic import BaseModel
import requests
import json
import os
import re
import time

Base.metadata.create_all(bind=engine)
app = FastAPI(title="Director API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

LLM_URL = os.getenv("LLM_URL", "http://llamacpp-qwen:8080/v1")
DEFAULT_PROJECT = "仙葫"

# =====================================================================
# 长任务管理：POST 立即返回 job_id，后台线程干活，前端轮询 /api/job/{id} 拿进度。
# 原因：LLM 提取/分镜单次要 3-90 分钟，同步长连接会被浏览器/网络层中途掐断
# （Firefox 表现为 "NetworkError when attempting to fetch resource"）；
# 轮询请求全部 <1s，彻底免疫断连，且能给前端实时进度。
# =====================================================================
import threading
import uuid

_JOBS = {}
_JOBS_LOCK = threading.Lock()

def _new_job() -> str:
    jid = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        now = time.time()
        for k in [k for k, v in _JOBS.items() if now - v["created"] > 3600]:
            _JOBS.pop(k, None)  # 清理 1 小时前的旧任务
        _JOBS[jid] = {"status": "running", "progress": "正在启动...", "message": "",
                      "error": None, "result": None, "created": now}
    return jid

def _job_update(jid: str, **kw):
    with _JOBS_LOCK:
        job = _JOBS.get(jid)
        if job:
            job.update(kw)

def _progress_cb(jid):
    def cb(msg: str):
        _job_update(jid, progress=msg)
    return cb

def _run_job(jid: str, fn, *args, **kwargs):
    try:
        result = fn(*args, **kwargs)
        message = result.pop("message", "") if isinstance(result, dict) else ""
        _job_update(jid, status="done", progress="完成", message=message, result=result)
    except HTTPException as e:
        _job_update(jid, status="error", error=e.detail or "处理失败")
    except Exception as e:
        print(f"❌ 任务 {jid} 内部错误: {e}")
        _job_update(jid, status="error", error=f"内部错误: {e}")

# =====================================================================
# 启动迁移：旧表结构补列 + 一次性合并遗留变体数据（幂等）
# =====================================================================
def migrate_schema():
    insp = sa_inspect(engine)
    tables = insp.get_table_names()

    if "assets" in tables:
        cols = {c["name"] for c in insp.get_columns("assets")}
        with engine.begin() as conn:
            if "description" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN description TEXT"))
            if "image_prompt" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt TEXT"))
            # 参考图字段：旧名 reference_image_path → 新名 image_path（幂等改名/补列）
            if "image_path" not in cols:
                if "reference_image_path" in cols:
                    conn.execute(text("ALTER TABLE assets RENAME COLUMN reference_image_path TO image_path"))
                else:
                    conn.execute(text("ALTER TABLE assets ADD COLUMN image_path VARCHAR(500) DEFAULT ''"))
            if "review_status" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN review_status VARCHAR(20) DEFAULT 'pending'"))
            if "image_prompt_cn" not in cols:
                conn.execute(text("ALTER TABLE assets ADD COLUMN image_prompt_cn TEXT DEFAULT ''"))

    if "shots" in tables:
        scols = {c["name"] for c in insp.get_columns("shots")}
        with engine.begin() as conn:
            if "duration" not in scols:
                conn.execute(text("ALTER TABLE shots ADD COLUMN duration INTEGER DEFAULT 5"))
            if "source_text" not in scols:
                conn.execute(text("ALTER TABLE shots ADD COLUMN source_text TEXT DEFAULT ''"))

    if "keyframes" in tables:
        kcols = {c["name"] for c in insp.get_columns("keyframes")}
        with engine.begin() as conn:
            if "referenced_assets" not in kcols:
                conn.execute(text("ALTER TABLE keyframes ADD COLUMN referenced_assets VARCHAR(500) DEFAULT ''"))

    # 旧变体数据一次性并入主表（只补空描述，优先取"默认"状态），之后不再使用 asset_variants
    if "asset_variants" in tables:
        db = SessionLocal()
        try:
            by_asset = {}
            for v in db.query(AssetVariant).all():
                by_asset.setdefault(v.asset_id, []).append(v)
            for asset_id, vs in by_asset.items():
                asset = db.get(Asset, asset_id)
                if not asset or (asset.description or "").strip():
                    continue
                preferred = [v for v in vs if (v.variant_name or "") in ("默认", "默认状态")]
                src = (preferred or sorted(vs, key=lambda x: len(x.description or ""), reverse=True))[0]
                if src.description:
                    asset.description = src.description.strip()[:300]
            db.commit()
        except Exception as e:
            print(f"⚠️ 遗留变体合并跳过: {e}")
            db.rollback()
        finally:
            db.close()

migrate_schema()

# =====================================================================
# 大模型调用：严格 JSON 契约（response_format=json_object + 纯 JSON 指令）
# =====================================================================
SYSTEM_PROMPT = (
    "你是影视资产提取器。只输出一个合法 JSON 对象，结构为 {\"items\": [...]}。"
    "禁止输出解释、markdown、代码块或思考文字。type 只能是 character / scene / prop。"
)

def build_user_prompt(chunk: str, tail: str = "现在直接输出 JSON 对象：") -> str:
    return f"""你是一个专业的影视制片人。请全面提取下面小说文本中出现的所有核心角色、关键场景和重要道具。
要求：
1. name: 标准名称（2-10字），去掉称号前缀。
2. description: 中文，30字以内，标准视觉特征。
3. image_prompt: 英文！15-40词，可直接用于 ComfyUI 文生图（角色写年龄/发型/服装/构图；场景写时间/天气/光线/视角）。
4. 同一对象只输出一次，禁止"少年期"等状态变体。

【极其重要的强制要求】：
每一项资产的 JSON 中，必须有 image_prompt 字段，且不能为空！如果你遗漏了英文 Prompt，这条数据将被系统直接丢弃。请务必认真翻译！

小说文本：
{chunk}

{tail}"""

def _to_items(obj):
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        items = None
        for key in ("items", "shots", "assets", "data"):
            v = obj.get(key)
            if isinstance(v, list):
                items = v
                break
        if items is None:
            items = next((v for v in obj.values() if isinstance(v, list)), [])
    else:
        items = []
    return [it for it in items if isinstance(it, dict)]

def _close_json(s: str) -> str:
    """补全被截断的 JSON：闭合未结束的字符串与括号。"""
    in_str = False
    esc = False
    stack = []
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append(ch)
            elif ch in "}]":
                if stack:
                    stack.pop()
    out = s
    if in_str:
        out += '"'
    out += "".join("}" if c == "{" else "]" for c in reversed(stack))
    return out

def _salvage_truncated(s: str):
    """输出被 token 上限截断时，回退到最后一个完整 item 再闭合括号，抢救部分结果。"""
    last = s.rfind("}")
    if last == -1:
        return None
    head = s[:last + 1]
    for cand in (head, re.sub(r",\s*$", "", head)):
        try:
            return _to_items(json.loads(_close_json(cand)))
        except Exception:
            continue
    return None

def parse_items(raw: str):
    """把模型输出解析成 item 列表；容忍代码块围栏、前后废话、尾逗号、截断。"""
    if raw is None or not raw.strip():
        raise ValueError("empty content")
    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)

    candidates = [s]
    if "{" in s:
        a, b = s.find("{"), s.rfind("}")
        if 0 <= a < b:
            candidates.append(s[a:b + 1])
    if "[" in s:
        a, b = s.find("["), s.rfind("]")
        if 0 <= a < b:
            candidates.append(s[a:b + 1])

    last_err = None
    for cand in candidates:
        for attempt_text in (cand, re.sub(r",\s*([}\]])", r"\1", cand)):
            try:
                return _to_items(json.loads(attempt_text))
            except Exception as e:
                last_err = e
    # 最后手段：截断抢救（回退到最后一个完整 item）
    salvaged = _salvage_truncated(s)
    if salvaged:
        print(f"⚠️ JSON 不完整，已抢救出 {len(salvaged)} 条 item")
        return salvaged
    raise ValueError(f"无法解析 JSON（{last_err}），开头: {s[:120]!r}")

def call_llm_json(chunk: str, build_prompt=None, system_prompt: str = SYSTEM_PROMPT):
    """带重试的 LLM 调用（入参为原始文本块）。该模型每次会先输出内部思考(reasoning)，
    思考长度不稳定：偶尔"跑飞"把整个 token 预算耗尽在思考上、正文为空，故多轮重试 +
    预算逐级加大；同时每轮换一次提示词结尾，避开服务端上下文槽位可能残留的脏状态。

    build_prompt: 可选的 (chunk, tail) -> str 提示词构造器；默认用资产提取模板。
    system_prompt: 可选系统指令；默认用资产提取系统指令。分镜等功能可传入各自的。"""
    if build_prompt is None:
        build_prompt = build_user_prompt
    tails = (
        "现在直接输出 JSON 对象：",
        "请直接输出对应的 JSON 对象，不要输出任何其它内容：",
    )
    last_err = None
    budgets = (16384, 24576, 32768, 32768, 32768)
    for attempt in range(1, len(budgets) + 1):
        budget = budgets[attempt - 1]
        payload = {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": build_prompt(chunk, tails[attempt % 2])},
            ],
            "temperature": 0,
            "max_tokens": budget,
            "response_format": {"type": "json_object"},
        }
        try:
            res = requests.post(f"{LLM_URL}/chat/completions", json=payload, timeout=(10, 1500))
            res.raise_for_status()
            choice = res.json()["choices"][0]
            message = choice.get("message") or {}
            content = message.get("content") or ""
            reasoning_len = len(message.get("reasoning_content") or "")
            if not content.strip():
                print(f"   ↳ 诊断: finish={choice.get('finish_reason')} "
                      f"reasoning_chars={reasoning_len}（思考耗尽预算则需加大 max_tokens）")
            items = parse_items(content)
            if not items:
                raise ValueError("模型返回空列表")
            return items
        except Exception as e:
            last_err = e
            wait = 10 * attempt
            print(f"⚠️ LLM 请求/解析失败（第 {attempt}/{len(budgets)} 次，预算 {budget}）: {e}，{wait}s 后重试")
            time.sleep(wait)
    raise RuntimeError(f"LLM 连续 {len(budgets)} 次失败: {last_err}")

# =====================================================================
# 长文分块：按段落边界切分。模型上下文 262k，单块放大到 6000 字以减少
# LLM 调用次数（该模型每次调用都有固定的"思考"开销）；超过 8000 字硬切。
# =====================================================================
def chunk_text(text: str, target=1400, hard=1500):
    """按段落边界切块：所有块长度 ≤ 1500 字（hard 硬切兜底超长单段）。
    小块策略：单次发给大模型的上下文小、输出短（每块只提 1-2 个镜头），秒级完成不超时。"""
    text = (text or "").strip()
    if not text:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n+", text) if p.strip()]
    chunks, cur = [], ""
    for p in paragraphs:
        while len(p) > hard:  # 超长单段硬切
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(p[:hard])
            p = p[hard:]
        if cur and len(cur) + len(p) + 1 > target:
            chunks.append(cur)
            cur = p
        else:
            cur = f"{cur}\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks

# =====================================================================
# 合并与入库：同名资产全局去重，只保留一个标准形象
# =====================================================================
TYPE_MAP = {
    "character": "character", "角色": "character", "人物": "character",
    "scene": "scene", "场景": "scene", "地点": "scene",
    "prop": "prop", "道具": "prop", "物品": "prop",
}

def _norm_name(name) -> str:
    if not isinstance(name, str):
        return ""
    return name.strip().strip("\"'“”‘’「」《》[]() ").replace(" ", "")

def process_novel_sync(novel_text: str, project_name: str = DEFAULT_PROJECT, progress_cb=None):
    chunks = chunk_text(novel_text)
    if not chunks:
        raise HTTPException(status_code=400, detail="小说文本为空")
    print(f"📄 共切分为 {len(chunks)} 个文本块，开始逐块提取...")
    if progress_cb:
        progress_cb(f"已切分为 {len(chunks)} 个文本块，开始逐块提取...")

    merged = {}   # name -> {type,name,description,image_prompt}
    order = []
    failed_chunks = []

    for idx, chunk in enumerate(chunks):
        print(f"⏳ 正在处理第 {idx + 1}/{len(chunks)} 块（{len(chunk)} 字）...")
        if progress_cb:
            progress_cb(f"正在提取第 {idx + 1}/{len(chunks)} 块（{len(chunk)} 字）...")
        try:
            items = call_llm_json(chunk)
        except Exception as e:
            print(f"❌ 第 {idx + 1} 块重试后仍失败: {e}")
            failed_chunks.append(idx + 1)
            continue

        for it in items:
            name = _norm_name(it.get("name"))
            if not name or len(name) > 20:
                continue
            raw_type = str(it.get("type", "")).strip()
            atype = TYPE_MAP.get(raw_type.lower()) or TYPE_MAP.get(raw_type)
            if atype is None:
                continue
            desc = str(it.get("description") or "").strip()[:300]
            iprompt = str(it.get("image_prompt") or "").strip()[:600]
            if not iprompt:
                # 兜底：如果大模型偷懒没写英文，用中文描述拼一个基础英文 Prompt
                iprompt = f"masterpiece, best quality, 3D anime style, {desc}"
                print(f"⚠️ 警告: {name} 缺少英文 Prompt，已自动兜底生成。")

            if name not in merged:
                merged[name] = {"type": atype, "name": name, "description": desc, "image_prompt": iprompt}
                order.append(name)
            else:
                cur = merged[name]
                if len(desc) > len(cur["description"]):
                    cur["description"] = desc
                if len(iprompt) > len(cur["image_prompt"]):
                    cur["image_prompt"] = iprompt
        print(f"✅ 第 {idx + 1} 块完成，当前累计 {len(merged)} 个资产")

    # ---- 写库（按 name upsert）----
    db = SessionLocal()
    new_count = updated_count = 0
    saved = []
    try:
        for name in order:
            rec = merged[name]
            asset = db.query(Asset).filter(Asset.project_name == project_name, Asset.name == name).first()
            if asset:
                changed = False
                if len(rec["description"]) > len(asset.description or ""):
                    asset.description = rec["description"]
                    changed = True
                if len(rec["image_prompt"]) > len(asset.image_prompt or ""):
                    asset.image_prompt = rec["image_prompt"]
                    changed = True
                if changed:
                    updated_count += 1
            else:
                asset = Asset(
                    project_name=project_name,
                    asset_type=rec["type"],
                    name=name,
                    description=rec["description"],
                    image_prompt=rec["image_prompt"],
                    review_status="pending",
                )
                db.add(asset)
                new_count += 1
            db.commit()
            db.refresh(asset)
            saved.append({
                "id": asset.id,
                "asset_type": asset.asset_type,
                "name": asset.name,
                "description": asset.description or "",
                "image_prompt": asset.image_prompt or "",
            })
    finally:
        db.close()

    if not merged and failed_chunks:
        raise HTTPException(status_code=502, detail=f"大模型提取失败（失败块: {failed_chunks}），请稍后重试")

    msg = f"提取完成：共 {len(order)} 个资产（新增 {new_count} / 合并更新 {updated_count}）"
    if failed_chunks:
        msg += f"，注意有 {len(failed_chunks)} 个块失败: {failed_chunks}"
    print(f"🎉 全部处理完毕：{msg}")
    return {
        "message": msg,
        "total": len(order),
        "new_count": new_count,
        "updated_count": updated_count,
        "chunks": len(chunks),
        "failed_chunks": failed_chunks,
        "assets": saved,
    }

# =====================================================================
# 接口
# =====================================================================
class ReviewRequest(BaseModel):
    status: str

class NovelInput(BaseModel):
    novel_text: str
    project_name: str = DEFAULT_PROJECT

@app.get("/api/assets")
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

@app.post("/api/assets/{asset_id}/review")
def review_asset(asset_id: int, request: ReviewRequest):
    if request.status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="status 只能是 pending/approved/rejected")
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        asset.review_status = request.status
        db.commit()
    finally:
        db.close()
    return {"message": "审核完成"}

class AssetPromptUpdate(BaseModel):
    image_prompt: str = ""
    image_prompt_cn: str = ""

@app.post("/api/assets/{asset_id}/update-prompts")
def update_asset_prompts(asset_id: int, data: AssetPromptUpdate):
    """重置/手动修改资产的英文 image_prompt 与中文 image_prompt_cn（导演核对用）。"""
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        asset.image_prompt = (data.image_prompt or "").strip()[:2000]
        asset.image_prompt_cn = (data.image_prompt_cn or "").strip()[:1000]
        db.commit()
    finally:
        db.close()
    return {"message": "提示词已更新"}

# =====================================================================
# ComfyUI 资产参考图生成：工作流参数替换 → /prompt 提交 → /history 轮询
# → /view 下载图片 → 存 01_assets/generated/ → 更新 Asset.image_path
# =====================================================================
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://comfyui:8188").rstrip("/")

def _assets_dir() -> str:
    """01_assets 目录：docker 内挂载在 /app/01_assets，本地开发在仓库根下。"""
    for cand in (os.getenv("ASSETS_DIR", ""), "/app/01_assets",
                 os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "01_assets"),
                 "/workspace/director/01_assets"):
        if cand and os.path.isdir(cand):
            return cand
    raise RuntimeError("找不到 01_assets 目录（请检查 ASSETS_DIR / 挂载卷）")

ASSETS_DIR = _assets_dir()
GENERATED_DIR = os.path.join(ASSETS_DIR, "generated")

def _load_workflow() -> dict:
    """加载文生图工作流 JSON（docker 内 /app/workflows，本地仓库 06_src/workflows）。"""
    fname = "image_qwen_image_2_1_turbo_t2i.json"
    cands = [os.getenv("COMFYUI_WORKFLOW", ""),
             os.path.join("/app/workflows", fname),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workflows", fname),
             "/workspace/director/06_src/workflows/" + fname]
    for c in cands:
        if c and os.path.isfile(c):
            with open(c, "r", encoding="utf-8") as f:
                return json.load(f)
    raise HTTPException(status_code=500, detail=f"找不到 ComfyUI 工作流文件: {fname}")

def _inject_prompt(workflow: dict, prompt: str):
    """把 image_prompt 塞进工作流：走 If/Else Switch 的直连文本支路（on_false），
    跳过工作流内置的 LLM 提示词改写节点，保证确定性与速度。"""
    for node in workflow.values():
        if node.get("class_type") == "ComfySwitchNode":
            node.setdefault("inputs", {})["switch"] = False
            node["inputs"]["on_false"] = prompt
            return
    # 兜底：没有 Switch 节点时，直接找 TextEncodeQwenImage21 / CLIPTextEncode 的文本输入
    for node in workflow.values():
        ct = node.get("class_type", "")
        if ct in ("TextEncodeQwenImage21", "CLIPTextEncode"):
            node.setdefault("inputs", {})["prompt"] = prompt
            return
    raise HTTPException(status_code=500, detail="工作流中未找到可注入提示词的节点")

def _find_image_output(outputs: dict):
    """从 history outputs 里找第一个 images 输出 {filename, subfolder, type}。"""
    for node_out in (outputs or {}).values():
        if isinstance(node_out, dict) and node_out.get("images"):
            img = node_out["images"][0]
            if isinstance(img, dict) and img.get("filename"):
                return img
    return None

def _wait_comfyui_image(pid: str, timeout: int = 1800):
    """轮询 /history/{pid} 直到出图（或报错/超时）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(3)
        try:
            h = requests.get(f"{COMFYUI_URL}/history/{pid}", timeout=(10, 30))
            if h.status_code != 200:
                continue
            hist = (h.json() or {}).get(pid)
            if not hist:
                continue
            status = hist.get("status") or {}
            if status.get("status_str") == "error":
                raise HTTPException(status_code=502, detail=f"ComfyUI 生成失败: {str(status.get('messages'))[:300]}")
            img = _find_image_output(hist.get("outputs"))
            if img:
                return img
        except HTTPException:
            raise
        except Exception as e:
            print(f"⚠️ 轮询 ComfyUI history 失败（继续重试）: {e}")
    raise HTTPException(status_code=502, detail=f"ComfyUI 生成超时（{timeout // 60} 分钟），请稍后重试")

def _comfyui_generate_one(prompt: str, asset_id: int):
    """单张出图完整链路：工作流注入 → /prompt 提交 → /history 轮询 → /view 下载
    → 存 generated/ → 回写 Asset.image_path。返回 (相对路径, KB)。
    失败抛 HTTPException（含具体原因），由调用方决定重试或跳过。"""
    # 1) 工作流 + 参数替换
    try:
        wf = _load_workflow()
        _inject_prompt(wf, prompt)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"加载/处理工作流失败: {e}")

    # 2) 提交 ComfyUI
    try:
        r = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": wf}, timeout=(10, 60))
        r.raise_for_status()
        pid = (r.json() or {}).get("prompt_id")
        if not pid:
            raise ValueError(r.text[:200])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"提交 ComfyUI 任务失败（服务未启动或网络不通）: {e}")
    print(f"🎨 资产 #{asset_id} 出图任务已提交: prompt_id={pid}")

    # 3) 轮询直到出图
    img = _wait_comfyui_image(pid)

    # 4) 经 /view 下载图片字节，落到 01_assets/generated/（不依赖 ComfyUI 的存储路径）
    try:
        q = {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
        data = requests.get(f"{COMFYUI_URL}/view", params=q, timeout=(10, 300))
        data.raise_for_status()
        body = data.content
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"下载 ComfyUI 输出图片失败: {e}")

    os.makedirs(GENERATED_DIR, exist_ok=True)
    ext = (img.get("filename", "").rsplit(".", 1)[-1] or "png").lower()
    if ext not in ("png", "jpg", "jpeg", "webp"):
        ext = "png"
    fname = f"asset_{asset_id}_{int(time.time())}.{ext}"
    with open(os.path.join(GENERATED_DIR, fname), "wb") as f:
        f.write(body)

    # 5) 回写数据库（存相对路径，前端经 /assets/ 静态挂载访问）
    rel_path = f"generated/{fname}"
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        asset.image_path = rel_path
        db.commit()
    finally:
        db.close()

    kb = len(body) // 1024
    print(f"✅ 资产 #{asset_id} 参考图完成: {rel_path}（{kb} KB）")
    return rel_path, kb

@app.post("/api/assets/{asset_id}/generate-image")
def generate_asset_image(asset_id: int):
    """一键生成资产参考图：读取 image_prompt → ComfyUI 出图 → 存入 generated/ 并回写 image_path。"""
    db = SessionLocal()
    try:
        asset = db.get(Asset, asset_id)
        if not asset:
            raise HTTPException(status_code=404, detail="资产不存在")
        prompt = (asset.image_prompt or "").strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="该资产没有英文 image_prompt，无法出图")
    finally:
        db.close()

    try:
        rel_path, _kb = _comfyui_generate_one(prompt, asset_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"图片生成失败: {e}")
    return {"message": "图片生成完成", "image_url": f"/assets/{rel_path}", "image_path": rel_path}

# =====================================================================
# 批量出图：POST 立即返回，BackgroundTasks 后台串行逐个生成（防 ComfyUI 显存崩溃）
# =====================================================================
_BATCH_LOCK = threading.Lock()
_BATCH_RUNNING = False

def run_batch_images(jid: str):
    """后台批量出图 worker：串行处理所有 image_path 为空的资产，单个失败不中断整批。"""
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
        print(f"🚀 批量出图启动: 待生成 {total} 个，跳过（无 prompt）{len(skipped_no_prompt)} 个")
        _job_update(jid, progress=f"批量出图开始：共 {total} 个资产待生成..." if total else "没有需要生成的资产",
                    message=f"待生成 {total} 个资产" + (f"，跳过 {len(skipped_no_prompt)} 个无 prompt" if skipped_no_prompt else ""))

        ok, failed = [], []
        for idx, (aid, name, p) in enumerate(todo):
            _job_update(jid, progress=f"正在生成第 {idx + 1}/{total} 个：{name}（{len(p)} 字 prompt）...")
            try:
                _comfyui_generate_one(p, aid)
                ok.append(name)
            except Exception as e:
                failed.append({"id": aid, "name": name, "error": str(e)[:200]})
                print(f"❌ 批量出图 #{aid} {name} 失败（继续下一个）: {e}")

        msg = f"批量生成完成：成功 {len(ok)} 个"
        if failed:
            msg += f"，失败 {len(failed)} 个: " + "、".join(f"{f['name']}({f['error'][:40]})" for f in failed)
        if skipped_no_prompt:
            msg += f"，跳过 {len(skipped_no_prompt)} 个（无 prompt）"
        print(f"🎉 {msg}")
        _job_update(jid, status="done", message=msg, progress="",
                    result={"total": total, "ok": ok, "failed": failed,
                            "skipped_no_prompt": skipped_no_prompt})
    except Exception as e:
        print(f"❌ 批量出图任务内部错误: {e}")
        _job_update(jid, status="error", error=f"批量任务内部错误: {e}", progress="")
    finally:
        with _BATCH_LOCK:
            _BATCH_RUNNING = False

@app.post("/api/assets/generate-all-images")
def generate_all_images(background_tasks: BackgroundTasks):
    """一键批量生成资产图：立即返回，后台串行（一个一个来）调 ComfyUI 出图。
    前端轮询 /api/job/{job_id} 看进度，并定时刷新 /api/assets 让图片逐行出现。"""
    global _BATCH_RUNNING
    with _BATCH_LOCK:
        if _BATCH_RUNNING:
            raise HTTPException(status_code=409, detail="已有批量生成任务在运行，请等待其完成")
        _BATCH_RUNNING = True

    db = SessionLocal()
    try:
        pending_count = db.query(Asset).filter(
            (Asset.image_path.is_(None)) | (Asset.image_path == "")).count()
    finally:
        db.close()

    jid = _new_job()
    background_tasks.add_task(run_batch_images, jid)
    print(f"🚀 批量出图任务已启动: job={jid} pending={pending_count}")
    return {"message": f"批量生成任务已启动（{pending_count} 个资产待生成），请留意后端日志和表格刷新",
            "job_id": jid, "pending_count": pending_count}

@app.post("/api/generate-assets")
def generate_assets(data: NovelInput):
    """启动资产提取任务：立即返回 job_id，前端轮询 /api/job/{job_id} 获取进度与结果。
    长文自动分块 + 循环请求 + 全局合并去重（后台线程执行，避免同步长连接被掐断）。"""
    jid = _new_job()
    threading.Thread(target=_run_job,
                     args=(jid, process_novel_sync, data.novel_text, data.project_name),
                     kwargs={"progress_cb": _progress_cb(jid)}, daemon=True).start()
    return {"job_id": jid}

@app.get("/api/job/{job_id}")
def get_job(job_id: str):
    """轮询任务状态：running（看 progress）/ done（看 message+result）/ error（看 error）。"""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return dict(job)

# =====================================================================
# 分镜生成：复用 chunk_text + call_llm_json（重试/预算/结尾轮换），严格纯 JSON 契约
# 导演视角约束：第一人称短剧（POV_CHARACTER 视角）——所有镜头必须经过他，
# 他不在场的情节一律过滤；心理活动提取为 "焦飞(内心)" 台词；主观镜头标注 [主观视角]
# =====================================================================
POV_CHARACTER = "焦飞"

SHOT_SYSTEM_PROMPT = (
    f"你是影视分镜师，为第一人称短剧写分镜：全部镜头必须来自 {POV_CHARACTER} 的视角——"
    f"即 {POV_CHARACTER} 看到的、经历的或在场参与的。原著中 {POV_CHARACTER} 不在场的情节一律跳过，绝对不要生成这些镜头。"
    "只输出一个合法 JSON 对象，结构为 {\"shots\": [...]}。禁止输出解释、markdown、代码块或思考文字。"
    f"{POV_CHARACTER} 的心理活动/内心独白必须提取为台词，speaker 统一写为 \"{POV_CHARACTER}(内心)\"。"
    "每个镜头的字段限定为：shot_no / scene_name / characters / visual_desc / dialogue / source_text / duration / keyframes。"
    "**关键帧接龙（keyframes）是硬性要求，且必须极度细化**：一个宏观镜头必须拆解为 10-100 张甚至更多关键帧，"
    "绝对不能少于 10 张——后续将用相邻两帧生成极短微视频再逐段拼接成完整镜头。"
    "每一张关键帧只能描述 0.3-0.5 秒的微小动作变化（如：拳头离开腰侧 2 厘米 -> 前臂开始抬起 -> 肘部过肩 -> 拳面到达目标前半米...），"
    "禁止一张帧里跨越多个动作阶段。"
    "每张关键帧是一个对象，只含一个字段 image_prompt（40-80 词极其精细的英文生图提示词，必须精确到该帧瞬间的：机位/景别、人物完整肢体姿态与关节角度、面部表情细节、服装褶皱、场景元素位置、光线方向与色温），"
    "相邻关键帧构成逐帧连贯的微动作链，且角色外貌服饰、场景、光线在所有关键帧中严格一致。"
)

def _shot_ref_lines(scene_names, char_names):
    lines = []
    if scene_names:
        lines.append(f"- scene_name 必须从资产库现有场景名中选用：{ '、'.join(scene_names) }；确无匹配时才允许新名称")
    if char_names:
        lines.append(f"- characters 中的角色名优先与资产库标准名保持一致：{ '、'.join(char_names) }；文本中出现的其他主要人物按原文名字如实填写")
    return "\n".join(lines)

def make_shot_prompt_builder(chunk_idx: int, total_chunks: int, scene_names=(), char_names=()):
    """返回 (chunk, tail) -> str 的提示词构造器，供 call_llm_json 复用其重试机制。
    chunk_idx 为 1-based 段号；每块单独构造，重试时复用同一 builder。
    小块策略：每次请求只从当前文本块提取 1-2 个主要宏观镜头，不贪多。"""
    ref = _shot_ref_lines(scene_names, char_names)
    head = (f"这是长篇文本的第 {chunk_idx}/{total_chunks} 段（共 {total_chunks} 段，每段独立处理，后端会把各段结果合并并统一重排镜头号）。"
            f"**只从当前这段文本中提取 1 到 2 个主要宏观镜头**，覆盖本段最关键的情节/转折即可——不要贪多，"
            f"宁缺毋滥：若本段值得拍的主要镜头不足 2 个就少输出（甚至 1 个），绝不要为凑数而编造或重复其他段落的内容。"
            f"输出 JSON 对象，结构为 {{\"shots\": [...]}}。每个镜头只含以下字段：")

    def _build(chunk: str, tail: str) -> str:
        return f"""{head}
- shot_no: 镜头号，S001 格式（本段内从 S001 顺序编号，后端会全局重排）
- scene_name: 镜头发生的场景名
{ref}
- characters: 出场人物名字的 JSON 数组，必须包含 "{POV_CHARACTER}"（他是每镜的视角人物），如 ["{POV_CHARACTER}","蓝犁"]
- visual_desc: 中文画面描述（30-80字），必须包含景别/构图/光线和核心动作；若该镜头是 {POV_CHARACTER} 的主观视角（POV，即画面=他亲眼所见），开头必须标注 [主观视角]
- dialogue: 台词数组，每项格式 "角色名：台词"；{POV_CHARACTER} 的心理活动/内心独白必须提取进来，speaker 统一写为 "{POV_CHARACTER}(内心)"；无台词用空数组 []
- source_text: 该镜头对应的原著文本（从下方小说原文中逐字摘录对应段落，30-150字，不要改写）
- duration: 预估镜头时长（整数秒，一般 3-15；约等于关键帧数 × 0.3-0.5）
- keyframes: 该镜头的关键帧接龙数组。**数量硬性下限 10 张，上限不设**（复杂动作 20-100 张）：每一张只描述 0.3-0.5 秒的微小动作变化，禁止跨阶段；每项是对象 {{"image_prompt": "..."}}，image_prompt 为 40-80 词极其精细的英文提示词（该帧瞬间的机位/景别、完整肢体姿态与关节角度、表情细节、服装褶皱、场景元素位置、光线方向与色温），相邻帧逐帧连贯且角色外貌服饰/场景/光线严格一致

硬性过滤规则：只保留 {POV_CHARACTER} 在场（看到/经历/参与）的镜头；原文中他不在场的情节（他人独处、他未参与的远景交代等）一律跳过，不生成。

小说文本：
{chunk}

{tail}"""
    return _build

def _norm_chars(v) -> str:
    """把出场人物规范成 JSON 列表字符串；兼容 list / JSON 串 / 逗号分隔串。"""
    if isinstance(v, list):
        names = [str(x).strip() for x in v]
    elif isinstance(v, str):
        s = v.strip()
        if s.startswith("["):
            try:
                arr = json.loads(s)
                names = [str(x).strip() for x in arr] if isinstance(arr, list) else []
            except Exception:
                names = [p.strip() for p in re.split(r"[,，、/]", s)]
        else:
            names = [p.strip() for p in re.split(r"[,，、/]", s)]
    else:
        names = []
    seen, out = set(), []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return json.dumps(out[:12], ensure_ascii=False)

def _norm_dialogue(v) -> str:
    """把台词规范成 JSON 列表字符串（每项 "角色名：台词"）；兼容 list / JSON 串 / 多行文本。"""
    if isinstance(v, list):
        lines = [str(x).strip() for x in v]
    elif isinstance(v, str):
        s = v.strip()
        if not s or s.lower() in ("none", "null", "无", "没有"):
            return "[]"
        if s.startswith("["):
            try:
                arr = json.loads(s)
                lines = [str(x).strip() for x in arr] if isinstance(arr, list) else []
            except Exception:
                lines = [ln.strip() for ln in re.split(r"[\n;；]", s)]
        else:
            lines = [ln.strip() for ln in re.split(r"[\n;；]", s)]
    else:
        lines = []
    return json.dumps([l for l in lines if l][:30], ensure_ascii=False)

def _norm_duration(v) -> int:
    """规范镜头时长（秒）：兼容数字/数字串，越界收敛到 1-60，缺省 5。"""
    try:
        d = int(float(str(v).strip()))
    except Exception:
        return 5
    return max(1, min(60, d))

def _norm_keyframes(v) -> list:
    """规范关键帧序列：返回 [image_prompt, ...]（按接龙顺序）。
    数量不设上限；兼容 [{image_prompt},...] / ["prompt",...] / 混排；丢弃空项。"""
    if not isinstance(v, list):
        return []
    out = []
    for item in v:
        if isinstance(item, dict):
            p = str(item.get("image_prompt") or item.get("prompt") or "").strip()
        else:
            p = str(item or "").strip()
        p = p[:1000]
        if p:
            out.append(p)
    return out

def shot_to_dict(s) -> dict:
    try:
        kf_count = len(s.keyframes)
    except Exception:
        kf_count = 0
    return {
        "id": s.id,
        "project_name": s.project_name or "",
        "shot_no": s.shot_no or "",
        "scene_name": s.scene_name or "",
        "characters": s.characters or "[]",
        "visual_desc": s.visual_desc or "",
        "dialogue": s.dialogue or "[]",
        "source_text": s.source_text or "",
        "duration": s.duration or 5,
        "keyframe_count": kf_count,
        "review_status": s.review_status or "pending",
    }

def _asset_names_by_type(project_name: str):
    db = SessionLocal()
    try:
        scenes = [a.name for a in db.query(Asset).filter(
            Asset.project_name == project_name, Asset.asset_type == "scene").all()]
        chars = [a.name for a in db.query(Asset).filter(
            Asset.project_name == project_name, Asset.asset_type == "character").all()]
    finally:
        db.close()
    return scenes[:30], chars[:40]

def process_storyboard_sync(novel_text: str, project_name: str = DEFAULT_PROJECT, progress_cb=None):
    chunks = chunk_text(novel_text)
    if not chunks:
        raise HTTPException(status_code=400, detail="小说文本为空")
    print(f"🎬 分镜生成：共切分为 {len(chunks)} 个文本块...")
    if progress_cb:
        progress_cb(f"已切分为 {len(chunks)} 个文本块，开始生成分镜...")

    scene_names, char_names = _asset_names_by_type(project_name)

    merged = []       # 按顺序的镜头记录（scene_name/characters/visual_desc/dialogue）
    failed_chunks = []
    for idx, chunk in enumerate(chunks):
        print(f"⏳ 分镜：正在处理第 {idx + 1}/{len(chunks)} 块（{len(chunk)} 字）...")
        if progress_cb:
            progress_cb(f"正在生成分镜 第 {idx + 1}/{len(chunks)} 块（{len(chunk)} 字）...")
        builder = make_shot_prompt_builder(idx + 1, len(chunks), scene_names, char_names)
        try:
            items = call_llm_json(chunk, builder, SHOT_SYSTEM_PROMPT)
        except Exception as e:
            print(f"❌ 分镜：第 {idx + 1} 块重试后仍失败: {e}")
            failed_chunks.append(idx + 1)
            continue
        for it in items:
            visual = str(it.get("visual_desc") or "").strip()[:500]
            dialogue = _norm_dialogue(it.get("dialogue"))
            if not visual and dialogue == "[]":
                continue  # 空镜头，丢弃
            merged.append({
                "scene_name": str(it.get("scene_name") or "").strip()[:100],
                "characters": _norm_chars(it.get("characters")),
                "visual_desc": visual,
                "dialogue": dialogue,
                "source_text": str(it.get("source_text") or "").strip()[:500],
                "duration": _norm_duration(it.get("duration")),
                "keyframes": _norm_keyframes(it.get("keyframes")),  # 数量不设上限
            })
        print(f"✅ 分镜：第 {idx + 1} 块完成，当前累计 {len(merged)} 个镜头")

    if not merged and failed_chunks:
        raise HTTPException(status_code=502, detail=f"大模型生成分镜失败（失败块: {failed_chunks}），请稍后重试")

    # ---- 写库：重新生成语义 = 先清空该项目旧关键帧+旧分镜，再按序插入并全局重排镜头号 ----
    db = SessionLocal()
    try:
        shot_ids = [r[0] for r in db.query(Shot.id).filter(Shot.project_name == project_name).all()]
        if shot_ids:
            db.query(Keyframe).filter(Keyframe.shot_id.in_(shot_ids)).delete(synchronize_session=False)  # 先删子表（外键）
        db.query(Shot).filter(Shot.project_name == project_name).delete(synchronize_session=False)
        db.commit()
        total_kf = 0
        for i, rec in enumerate(merged, start=1):
            kfs = rec.pop("keyframes", [])
            shot = Shot(project_name=project_name, shot_no=f"S{i:03d}", review_status="pending", **rec)
            db.add(shot)
            db.flush()  # 拿到 shot.id
            for j, kp in enumerate(kfs, start=1):
                db.add(Keyframe(shot_id=shot.id, sequence_no=j, image_prompt=kp))
            total_kf += len(kfs)
        db.commit()
        rows = db.query(Shot).filter(Shot.project_name == project_name).order_by(Shot.shot_no.asc()).all()
        saved = [shot_to_dict(s) for s in rows]
    finally:
        db.close()

    msg = f"分镜生成完成：共 {len(saved)} 个镜头"
    if failed_chunks:
        msg += f"，注意有 {len(failed_chunks)} 个块失败: {failed_chunks}"
    print(f"🎉 {msg}")
    return {"message": msg, "total": len(saved), "chunks": len(chunks),
            "failed_chunks": failed_chunks, "shots": saved}

@app.post("/api/generate-storyboard")
def generate_storyboard(data: NovelInput):
    """启动分镜生成任务：立即返回 job_id，前端轮询 /api/job/{job_id} 获取进度与结果。
    小块提取+代码汇总策略：长文按 ≤1500 字切块，每块只让大模型提取 1-2 个主要镜头（秒级完成、不超时），
    各块结果在代码里列表累加合并，写库前统一重排镜头号 S001..SNNN；重新生成会覆盖旧分镜。"""
    jid = _new_job()
    threading.Thread(target=_run_job,
                     args=(jid, process_storyboard_sync, data.novel_text, data.project_name),
                     kwargs={"progress_cb": _progress_cb(jid)}, daemon=True).start()
    return {"job_id": jid}

@app.get("/api/shots")
def get_shots():
    db = SessionLocal()
    try:
        rows = db.query(Shot).order_by(Shot.project_name.asc(), Shot.shot_no.asc()).all()
        return [shot_to_dict(s) for s in rows]
    finally:
        db.close()

@app.post("/api/shots/{shot_id}/review")
def review_shot(shot_id: int, request: ReviewRequest):
    if request.status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="status 只能是 pending/approved/rejected")
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="分镜不存在")
        shot.review_status = request.status
        db.commit()
    finally:
        db.close()
    return {"message": "审核完成"}

# =====================================================================
# 关键帧接龙：分镜下的连续微镜头帧。图生图工作流（Qwen Image 2.1 Turbo image edit）
# 垫图 = 该镜头出场人物的资产标准图（Asset.image_path），提示词 = 关键帧 image_prompt。
# LoadImage 只认 ComfyUI input/ 目录里的文件名 → 先经 /upload/image 上传垫图再填节点。
# =====================================================================
I2I_WORKFLOW_NAME = "image_qwen_image_2_1_turbo_image_edit.json"

def _load_i2i_workflow() -> dict:
    """加载图生图工作流 JSON（候选路径与文生图一致）。"""
    cands = [os.getenv("COMFYUI_I2I_WORKFLOW", ""),
             os.path.join("/app/workflows", I2I_WORKFLOW_NAME),
             os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workflows", I2I_WORKFLOW_NAME),
             "/workspace/director/06_src/workflows/" + I2I_WORKFLOW_NAME]
    for c in cands:
        if c and os.path.isfile(c):
            with open(c, "r", encoding="utf-8") as f:
                return json.load(f)
    raise HTTPException(status_code=500, detail=f"找不到图生图工作流文件: {I2I_WORKFLOW_NAME}")

def _set_reference_images_multi(workflow: dict, filenames: list):
    """把资产标准图按序填入全部 LoadImage 垫图槽位（工作流共 4 个：
    image_1..image_4）；不足 4 张时余位用第一张补齐，避免缺文件报错。"""
    nodes = [n for n in workflow.values() if n.get("class_type") == "LoadImage"]
    if not nodes or not filenames:
        raise HTTPException(status_code=500, detail="图生图工作流缺少 LoadImage 垫图节点或垫图列表为空")
    for i, node in enumerate(nodes):
        node.setdefault("inputs", {})["image"] = filenames[min(i, len(filenames) - 1)]

def _inject_i2i_prompt(workflow: dict, prompt: str):
    """把关键帧 image_prompt 注入直连文本支路：
    找 on_false 为字符串的 ComfySwitchNode（提示词选择开关，switch=False 直连，
    跳过内置 TextGenerate LLM 改写）；兜底找 TextEncodeQwenImage21 的字符串 prompt。"""
    for node in workflow.values():
        if node.get("class_type") == "ComfySwitchNode":
            ins = node.get("inputs", {})
            if isinstance(ins.get("on_false"), str):
                ins["switch"] = False
                ins["on_false"] = prompt
                return
    for node in workflow.values():
        if node.get("class_type") == "TextEncodeQwenImage21":
            ins = node.get("inputs", {})
            if isinstance(ins.get("prompt"), str):
                ins["prompt"] = prompt
                return
    raise HTTPException(status_code=500, detail="图生图工作流中未找到可注入提示词的节点")

def _upload_reference_image(local_path: str) -> str:
    """把资产标准图上传到 ComfyUI 的 input/ 目录，返回 LoadImage 可用的文件名。"""
    with open(local_path, "rb") as f:
        r = requests.post(
            f"{COMFYUI_URL}/upload/image",
            files={"image": (os.path.basename(local_path), f, "image/png")},
            data={"subfolder": "", "type": "input"},
            timeout=(10, 120))
    r.raise_for_status()
    name = (r.json() or {}).get("name")
    if not name:
        raise ValueError(r.text[:200])
    return name

def _collect_character_references(shot, limit: int = 4):
    """按出场人物顺序查标准资产图 → [(角色名, 本地路径), ...]（最多 limit 张，
    对应工作流的 4 个 LoadImage 垫图槽位）。"""
    try:
        chars = json.loads(shot.characters or "[]")
    except Exception:
        chars = []
    out = []
    db = SessionLocal()
    try:
        for cname in chars:
            if len(out) >= limit:
                break
            a = db.query(Asset).filter(
                Asset.project_name == (shot.project_name or DEFAULT_PROJECT),
                Asset.name == cname, Asset.asset_type == "character").first()
            if a and (a.image_path or "").strip():
                p = os.path.join(ASSETS_DIR, a.image_path)
                if os.path.isfile(p):
                    out.append((a.name, p))
    finally:
        db.close()
    return out

def keyframe_to_dict(k) -> dict:
    return {
        "id": k.id,
        "shot_id": k.shot_id,
        "sequence_no": k.sequence_no or 0,
        "image_prompt": k.image_prompt or "",
        "image_path": k.image_path or "",
        "referenced_assets": k.referenced_assets or "",
        "review_status": k.review_status or "pending",
    }

@app.get("/api/shots/{shot_id}/keyframes")
def get_shot_keyframes(shot_id: int):
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="分镜不存在")
        kfs = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all()
        return {"shot": shot_to_dict(shot), "keyframes": [keyframe_to_dict(k) for k in kfs]}
    finally:
        db.close()

@app.post("/api/keyframes/{keyframe_id}/review")
def review_keyframe(keyframe_id: int, request: ReviewRequest):
    if request.status not in ("pending", "approved", "rejected"):
        raise HTTPException(status_code=400, detail="status 只能是 pending/approved/rejected")
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        kf.review_status = request.status
        db.commit()
    finally:
        db.close()
    return {"message": "审核完成"}

class ShotUpdate(BaseModel):
    visual_desc: str = ""
    source_text: str = ""
    duration: int = 5

@app.post("/api/shots/{shot_id}/update")
def update_shot(shot_id: int, data: ShotUpdate):
    """重置/手动修改宏观镜头：画面描述、原著文本、时长。"""
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="分镜不存在")
        shot.visual_desc = (data.visual_desc or "").strip()[:500]
        shot.source_text = (data.source_text or "").strip()[:500]
        shot.duration = _norm_duration(data.duration)
        db.commit()
    finally:
        db.close()
    return {"message": "镜头已更新"}

class KeyframePromptUpdate(BaseModel):
    image_prompt: str = ""

@app.post("/api/keyframes/{keyframe_id}/update")
def update_keyframe_prompt(keyframe_id: int, data: KeyframePromptUpdate):
    """微调关键帧的英文 image_prompt（重绘前修改构图/动作描述）。"""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        kf.image_prompt = (data.image_prompt or "").strip()[:1500]
        db.commit()
    finally:
        db.close()
    return {"message": "关键帧提示词已更新"}

@app.post("/api/shots/{shot_id}/keyframes/add")
def add_shot_keyframe(shot_id: int, data: KeyframePromptUpdate):
    """手动追加一个微镜头（关键帧）到该镜头接龙序列末尾。"""
    prompt = (data.image_prompt or "").strip()[:1500]
    if not prompt:
        raise HTTPException(status_code=400, detail="image_prompt 不能为空")
    db = SessionLocal()
    try:
        shot = db.get(Shot, shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="分镜不存在")
        rows = db.query(Keyframe).filter(Keyframe.shot_id == shot_id).all()
        next_no = max([k.sequence_no or 0 for k in rows], default=0) + 1
        kf = Keyframe(shot_id=shot_id, sequence_no=next_no, image_prompt=prompt)
        db.add(kf)
        db.commit()
        db.refresh(kf)
    finally:
        db.close()
    return {"message": f"已追加微镜头 KF{next_no}", "keyframe": keyframe_to_dict(kf)}

@app.delete("/api/keyframes/{keyframe_id}")
def delete_keyframe(keyframe_id: int):
    """删除一个微镜头（关键帧），剩余关键帧按接龙顺序重排 sequence_no。"""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        shot_id = kf.shot_id
        db.delete(kf)
        db.flush()
        for i, k in enumerate(db.query(Keyframe).filter(
                Keyframe.shot_id == shot_id).order_by(Keyframe.sequence_no.asc()).all(), start=1):
            k.sequence_no = i
        db.commit()
    finally:
        db.close()
    return {"message": "微镜头已删除"}

@app.post("/api/keyframes/{keyframe_id}/generate-image")
def generate_keyframe_image(keyframe_id: int):
    """关键帧出图（图生图）：出场人物资产标准图作垫图 + 关键帧 image_prompt → ComfyUI。"""
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        prompt = (kf.image_prompt or "").strip()
        if not prompt:
            raise HTTPException(status_code=400, detail="该关键帧没有英文 image_prompt，无法出图")
        shot = db.get(Shot, kf.shot_id)
        if not shot:
            raise HTTPException(status_code=404, detail="关联分镜不存在")
    finally:
        db.close()

    # 1) 垫图：出场人物的标准资产图（按顺序，最多 4 张，对应工作流 4 个 LoadImage 槽位）
    refs = _collect_character_references(shot, limit=4)
    if not refs:
        raise HTTPException(status_code=400, detail="该镜头的出场人物都还没有生成资产标准图，请先在资产库生成图片")

    # 2) 上传垫图到 ComfyUI input/（LoadImage 只认它自己目录里的文件名）
    try:
        up_names = [_upload_reference_image(p) for _n, p in refs]
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"上传垫图到 ComfyUI 失败: {e}")

    # 3) 工作流注入：4 个 LoadImage 槽位按序填垫图 + 直连文本提示词
    try:
        wf = _load_i2i_workflow()
        _set_reference_images_multi(wf, up_names)
        _inject_i2i_prompt(wf, prompt)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"加载/处理图生图工作流失败: {e}")

    # 4) 提交 ComfyUI
    try:
        r = requests.post(f"{COMFYUI_URL}/prompt", json={"prompt": wf}, timeout=(10, 60))
        r.raise_for_status()
        pid = (r.json() or {}).get("prompt_id")
        if not pid:
            raise ValueError(r.text[:200])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"提交 ComfyUI 任务失败（服务未启动或网络不通）: {e}")
    ref_names = ", ".join(n for n, _p in refs)
    print(f"🎞️ 关键帧 #{keyframe_id} 图生图已提交（垫图={ref_names} → {len(up_names)} 张）: prompt_id={pid}")

    # 5) 轮询直到出图
    img = _wait_comfyui_image(pid)

    # 6) 经 /view 下载，落盘 generated/ 并回写 Keyframe.image_path
    try:
        q = {"filename": img["filename"], "subfolder": img.get("subfolder", ""), "type": img.get("type", "output")}
        data = requests.get(f"{COMFYUI_URL}/view", params=q, timeout=(10, 300))
        data.raise_for_status()
        body = data.content
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"下载 ComfyUI 输出图片失败: {e}")

    os.makedirs(GENERATED_DIR, exist_ok=True)
    ext = (img.get("filename", "").rsplit(".", 1)[-1] or "png").lower()
    if ext not in ("png", "jpg", "jpeg", "webp"):
        ext = "png"
    fname = f"kf_{keyframe_id}_{int(time.time())}.{ext}"
    with open(os.path.join(GENERATED_DIR, fname), "wb") as f:
        f.write(body)

    rel_path = f"generated/{fname}"
    ref_names_str = ref_names[:500]
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, keyframe_id)
        if not kf:
            raise HTTPException(status_code=404, detail="关键帧不存在")
        kf.image_path = rel_path
        kf.referenced_assets = ref_names_str   # 垫图溯源：前端弹窗展示"垫图资产：xxx"
        db.commit()
    finally:
        db.close()

    print(f"✅ 关键帧 #{keyframe_id} 出图完成: {rel_path}（{len(body) // 1024} KB，垫图={ref_names_str}）")
    return {"message": "关键帧图片生成完成", "image_url": f"/assets/{rel_path}", "image_path": rel_path,
            "referenced_assets": ref_names_str}

# =====================================================================
# 静态文件：前端经 http://<backend>/assets/generated/xxx.png 直接访问参考图
# =====================================================================
from fastapi.staticfiles import StaticFiles

os.makedirs(GENERATED_DIR, exist_ok=True)
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
