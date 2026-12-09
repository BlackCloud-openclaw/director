# 🎬 Director - 半自动 AI 影视控制台

本项目是一个基于本地大模型与 ComfyUI 的半自动短剧制作管线。
核心逻辑：用 AI 辅助生成分镜和关键帧，由导演（人工）把控审美、审核一致性与剧情连贯性，最终通过自动化脚本拼接成片。

## 📁 目录结构
- `01_assets/`: 角色、场景、道具参考图库
- `02_scripts/`: 原著及分镜表
- `03_keyframes/`: 关键帧草稿与审核版
- `04_clips/`: 视频片段与音频素材
- `05_output/`: 最终成片
- `06_src/`: Python 核心业务代码与 ComfyUI 工作流
- `07_logs/`: 运行日志

## 🛠️ 环境准备
- 本地 Conda 环境：`.conda` (Python 3.10)
- 复制 `.env.example` 为 `.env` 并按注释填写（docker compose 自动读取）：
  - `DIRECTOR_DB_PASSWORD`: PostgreSQL 密码（已有数据卷改密码需先 `ALTER USER`）
  - `DIRECTOR_API_TOKEN`: API 认证令牌，**留空 = 不启用认证**（仅建议本机开发）
  - `DIRECTOR_DSH_KEY`: DSH 工作台容器密钥
  - `DIRECTOR_CORS_ORIGINS`: 可选 CORS 白名单（逗号分隔 origin），**默认留空 = 不启用 CORS**（前端经 Nginx 同源反代，无需跨域）
- 服务地址（唯一事实来源是 `docker-compose.yml` + `.env`，根目录旧 `config.json` 已删除）：
  - COMFYUI_URL=http://comfyui:8188
  - LLM_URL=http://llamacpp-qwen:8080/v1

端口说明：Postgres 调试端口只绑定本机（`127.0.0.1:5433`）；容器间走内部网络。

## 🔐 API 认证
启用 `DIRECTOR_API_TOKEN` 后：
- 浏览器经前端（Nginx 反代自动注入 Authorization 头）访问，无感。
- 直连 `:8000` 的脚本调用需带 `Authorization: Bearer <token>` 或 `X-API-Token: <token>`。
- `/healthz` 永不鉴权（容器探活用）。

## 🗄️ 数据库迁移
Schema 演进统一走 `06_src/backend/db_migrations.py`（版本化、幂等、记录在 `schema_migrations` 表）。
**禁止**再往 `main.py` 塞 ALTER TABLE；新迁移追加到 `MIGRATIONS` 列表末尾即可，重启后端自动应用。

## ⚙️ 任务与审核
- 所有长任务（提取/分镜/批量出图/单图/视频）均为异步 job：`POST` 返回 `job_id`，轮询 `GET /api/job/{id}`；
  支持 `POST /api/job/{id}/cancel` 协作式取消。任务状态持久化在 `jobs` 表，重启后可查历史。
- 审核闭环：`POST /api/{assets|shots|keyframes|video_segments}/{id}/review`，body `{"status": "approved|rejected|pending"}`。
- 手动修正：`POST /api/assets/{id}/update`（名称/类型/描述/提示词）、`POST /api/shots/{id}/update`（画面描述/原著文本/时长）、
  `POST /api/keyframes/{id}/update`（英/中文提示词），只更新显式传入的字段；前端"重置/✏️"按钮即此入口。
  关键帧卡片支持改完 prompt 直接单张重出（`POST /api/keyframes/{id}/generate-image`）。
- 视频片段：`POST /api/shots/{id}/generate-videos` 按相邻关键帧对（`is_continuous=true`）首尾帧接龙生成；
  **重复执行会自动跳过已有成片的帧对**，只补缺失/失败段，不产生重复记录。审片弹窗内可看进度、取消、逐段审核。
  关键帧卡片可切换"连续/硬切"标记（`POST /api/keyframes/{id}/update` 传 `is_continuous`），硬切帧对不参与视频接龙。
  单段重绘：`POST /api/video_segments/{id}/regenerate`（原地更新路径并重置为待审）。
  成片审核与自动修复：审片弹窗"镜头成片"播放器旁可 ✅通过 / ❌驳回并自动修复；
  `POST /api/shots/{id}/auto-repair` 会补齐缺失/损坏的片段（完好的段保留不重渲染）、重新拼接成片，并把镜头重置为待审。
- 镜头成片：`POST /api/shots/{id}/stitch` 把该镜头全部视频片段按帧序用 ffmpeg concat 拼接为
  `video/shot_{id}_{ts}.mp4`（流复制优先、失败自动重编码），路径回写 `shots.stitched_path`；审片弹窗一键拼接并播放。
- 台词与旁白：分镜提取时 LLM 同时产出 `dialogue`（台词数组）与 `narration`（旁白文本），
  审片弹窗展示旁白，分镜编辑弹窗可手动修正。
- AI 视觉审核：`POST /api/keyframes/{id}/visual-review`（单帧）与 `POST /api/shots/{id}/visual-review`（整镜头批量），
  用 llamacpp-qwen 多模态接口核对生成图与镜头描述/人物一致性/画面质量，结果（pass/fail + 分数 + 问题列表）持久化在 `keyframes.ai_review`；
  审片弹窗逐帧 🤖 按钮或"AI 视觉审核全部"一键批量。端点可用环境变量 `VISION_URL` 覆盖（默认回退 `LLM_URL`，qwen 已挂 mmproj）。
- AI 视频片段审核：`POST /api/video_segments/{id}/visual-review`（单段）与 `POST /api/shots/{id}/visual-review-segments`（整镜头批量），
  ffmpeg 从片段均匀抽取最多 4 帧（避开首尾 10%）后多图一次送审，核对主体一致性/运动合理性/画面质量/内容匹配，
  结果持久化在 `video_segments.ai_review`；审片弹窗"视频片段"区逐段 🤖 按钮或"AI 审核全部片段"批量。
- 所有 ComfyUI 生成经全局 GPU 串行闸门排队，避免并发打爆显存。
- 孤儿文件清理：`POST /api/maintenance/gc-orphans`，默认 `{"dry_run": true}` 只演练；
  确认后用 `{"dry_run": false, "older_than_days": 7}` 执行。

## 🧪 测试
```bash
cd 06_src/backend
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q

# 前端模板编译自检（捕获 Vue 模板语法错误，如模板字符串内转义符导致的整页挂载失败）
node 06_src/frontend/check_templates.js
```

## 🚀 常用命令
```bash
# 重建前端
docker compose up -d --build director-frontend
# 重建后端
docker compose up -d --build director-backend

docker compose up -d --build director-backend && docker compose up -d --build director-frontend

docker compose --profile manual up -d llamacpp-deepseek
```
