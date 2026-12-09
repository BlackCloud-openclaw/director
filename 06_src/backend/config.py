"""全局配置（唯一事实来源）。

所有模块从这里读取配置，不再各自 os.getenv 散落各处。
根目录旧 config.json 已废弃删除（与 docker-compose 环境变量长期不一致）。
"""
import logging
import os

# ---------------------------------------------------------------- 基础
PROJECT_NAME = os.getenv("DIRECTOR_PROJECT", "仙葫").strip() or "仙葫"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

# 可选 API 认证：为空则不启用（兼容本地开发）；生产在 .env 中设置。
API_TOKEN = os.getenv("DIRECTOR_API_TOKEN", "").strip()

# 可选 CORS 白名单（逗号分隔的 origin 列表）。默认空 = 不启用 CORS：
# 前端经 Nginx 同源反代访问后端，正常部署不需要跨域；仅当前端以其它源
# （如独立 dev server）直连 API 时才需要配置 DIRECTOR_CORS_ORIGINS。
CORS_ORIGINS = [o.strip() for o in os.getenv("DIRECTOR_CORS_ORIGINS", "").split(",") if o.strip()]

# ---------------------------------------------------------------- 外部服务
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://director:director_pass@director-db:5432/director_db")

COMFYUI_URL = os.getenv("COMFYUI_URL", "http://comfyui:8188").rstrip("/")
LLM_URL = os.getenv("LLM_URL", "http://llamacpp-qwen:8080/v1").rstrip("/")
# 视觉审核端点：优先独立 VL 服务；未配置则回退主 LLM（llamacpp-qwen 已挂 mmproj，具备多模态能力）
VISION_URL = (os.getenv("VISION_URL", "").rstrip("/") or LLM_URL)

# ---------------------------------------------------------------- 目录解析
def _first_existing(candidates):
    for cand in candidates:
        if cand and os.path.isdir(cand):
            return cand
    return None

# config.py 位于 06_src/backend/，上溯两级即仓库根目录
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

ASSETS_DIR = _first_existing([
    os.getenv("ASSETS_DIR", ""),
    "/app/01_assets",
    os.path.join(_REPO_ROOT, "01_assets"),
    "/workspace/director/01_assets",
])
if not ASSETS_DIR:
    raise RuntimeError("找不到 01_assets 目录（可设置环境变量 ASSETS_DIR）")
GENERATED_DIR = os.path.join(ASSETS_DIR, "generated")

CLIPS_VIDEO_DIR = _first_existing([
    os.getenv("CLIPS_DIR", ""),
    "/app/04_clips/video",
    os.path.join(_REPO_ROOT, "04_clips", "video"),
    "/workspace/director/04_clips/video",
]) or os.path.join(_REPO_ROOT, "04_clips", "video")

# ---------------------------------------------------------------- 日志
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)

logger = logging.getLogger("director.config")
