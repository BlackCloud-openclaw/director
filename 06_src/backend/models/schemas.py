"""Pydantic 请求模型（从 main.py 拆分）。"""
from pydantic import BaseModel
from typing import Optional

import config

DEFAULT_PROJECT = config.PROJECT_NAME

# 审核状态的合法取值（资产/分镜/关键帧/视频片段通用）
VALID_REVIEW_STATUSES = ("pending", "approved", "rejected")


class ReviewRequest(BaseModel):
    status: str  # pending / approved / rejected


class NovelInput(BaseModel):
    novel_text: str
    project_name: str = DEFAULT_PROJECT


class AssetPromptUpdate(BaseModel):
    image_prompt: str = ""
    image_prompt_cn: str = ""


class AssetUpdate(BaseModel):
    """重置/编辑资产：类型、名称、中文描述、英文 image_prompt。"""
    asset_type: str = ""
    name: str = ""
    description: str = ""
    image_prompt: str = ""
    image_prompt_cn: str = ""


class GenerateRequest(BaseModel):
    """出图请求（单张/批量/关键帧通用）：携带全局画风约束。"""
    global_style: str = ""


class AssetMergeRequest(BaseModel):
    target_id: int          # 合并目标（保留的资产）
    source_ids: list[int]   # 被合并的来源资产（将被删除）


class AssetDeleteRequest(BaseModel):
    ids: list[int] = []


class GcOrphansRequest(BaseModel):
    """孤儿文件清理：默认 dry_run 只演练，确认后才真正删除。"""
    older_than_days: int = 7
    dry_run: bool = True


class ShotUpdate(BaseModel):
    visual_desc: str = ""
    source_text: str = ""
    narration: str = ""
    duration: int = 5


class KeyframePromptUpdate(BaseModel):
    image_prompt: str = ""
    image_prompt_cn: str = ""
    is_continuous: Optional[bool] = None  # 与上一帧是否动作连续（决定视频接龙配对）；None=不修改
