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
- COMFYUI_URL=http://comfyui:8188
- LLM_URL=http://llamacpp-deepseek:8080/v1
- VL_URL=http://llamacpp-qwen-vl:8080/v1


# 重建前端
docker compose up -d --build director-frontend
# 重建后端
docker compose up -d --build director-backend

docker compose up -d --build director-backend && docker compose up -d --build director-frontend


docker compose --profile manual up -d llamacpp-deepseek
