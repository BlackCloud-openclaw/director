"""Pydantic 请求模型（从 main.py 拆分）。"""
from pydantic import BaseModel

DEFAULT_PROJECT = "仙葫"


class ReviewRequest(BaseModel):
    status: str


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


class GenerateRequest(BaseModel):
    """出图请求（单张/批量/关键帧通用）：携带全局画风约束。"""
    global_style: str = ""


class AssetMergeRequest(BaseModel):
    target_id: int          # 合并目标（保留的资产）
    source_ids: list[int]   # 被合并的来源资产（将被删除）


class AssetDeleteRequest(BaseModel):
    ids: list[int] = []


class ShotUpdate(BaseModel):
    visual_desc: str = ""
    source_text: str = ""
    duration: int = 5


class KeyframePromptUpdate(BaseModel):
    image_prompt: str = ""
