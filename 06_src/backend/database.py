from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, ForeignKey, Boolean
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from datetime import datetime, timezone

import config

DATABASE_URL = config.DATABASE_URL

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def utcnow():
    """统一时间源：UTC naive（datetime.utcnow 已弃用）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)

# 1. 章节表（记录每次投喂的小说内容，保留兼容）
class Chapter(Base):
    __tablename__ = "chapters"
    id = Column(Integer, primary_key=True, index=True)
    project_name = Column(String(100), index=True)
    chapter_number = Column(Integer)
    title = Column(String(200))
    content = Column(Text)
    created_at = Column(DateTime, default=utcnow)

# 2. 核心资产表（重构后：一个角色/场景/道具 = 一行 = 一个标准形象）
#    不再维护状态变体；image_prompt 为英文 ComfyUI 文生图提示词，
#    image_path 为 ComfyUI 生成的参考图相对路径（如 generated/asset_1_xxx.png，经 /assets 静态挂载访问）
class Asset(Base):
    __tablename__ = "assets"
    id = Column(Integer, primary_key=True, index=True)
    project_name = Column(String(100), default="仙葫", index=True)
    asset_type = Column(String(20), index=True)   # character / scene / prop
    name = Column(String(100), index=True)        # 标准名称，如：焦飞、破庙、仙葫
    description = Column(Text, default="")        # 中文简短视觉描述（标准形象）
    image_prompt = Column(Text, default="")       # 英文 ComfyUI 文生图提示词
    image_prompt_cn = Column(Text, default="")    # 中文提示词（与英文 Prompt 对照，供导演核对）
    image_path = Column(String(500), default="")  # ComfyUI 生成的参考图相对路径（空=未生成）
    review_status = Column(String(20), default="pending", index=True)  # pending / approved / rejected
    created_at = Column(DateTime, default=utcnow)

# 3. 分镜表（宏观镜头：由小说原文经大模型生成；一个 Shot 可长达 10-15s，
#    实际视频由关联的 Keyframe 关键帧序列"接龙"式生成）
class Shot(Base):
    __tablename__ = "shots"
    id = Column(Integer, primary_key=True, index=True)
    project_name = Column(String(100), default="仙葫", index=True)
    shot_no = Column(String(20), index=True)       # 镜头号，如 S001
    scene_name = Column(String(100))                # 引用资产库里的场景名
    characters = Column(Text, default="")           # 出场人物（JSON 列表字符串，如 ["焦飞","蓝犁"]）
    visual_desc = Column(Text, default="")          # 中文画面描述（含景别/构图/光线）
    dialogue = Column(Text, default="")             # 台词（JSON 列表字符串 "角色：台词"，无台词为空）
    source_text = Column(Text, default="")          # 原著文本：该镜头对应的原始小说段落（verbatim 摘录）
    duration = Column(Integer, default=5)           # 预估镜头时长（秒），≈ 关键帧数 × 0.3-0.5s
    narration = Column(Text, default="")             # 旁白文本（与 dialogue 台词区分，供配音/字幕使用）
    stitched_path = Column(String(500), default="")  # 该镜头视频片段拼接后的成片相对路径（video/shot_xxx.mp4，空=未拼接）
    review_status = Column(String(20), default="pending", index=True)  # pending / approved / rejected
    created_at = Column(DateTime, default=utcnow)

# 3.1 关键帧表（"接龙"序列：同一 Shot 下的连续微镜头帧。
#     每个宏观镜头必须拆 10-100+ 张关键帧，每张只描述 0.3-0.5s 的微小动作变化；
#     image_prompt 为极其精细的英文构图/动作描述；referenced_assets 记录出图时用到的垫图资产名）
class Keyframe(Base):
    __tablename__ = "keyframes"
    id = Column(Integer, primary_key=True, index=True)
    shot_id = Column(Integer, ForeignKey("shots.id"), index=True)      # 关联宏观镜头
    sequence_no = Column(Integer, default=1, index=True)               # 序列号 1,2,3...（接龙顺序）
    image_prompt = Column(Text, default="")                             # 该关键帧的英文生图提示词（0.3-0.5s 微动作，构图级精细）
    image_prompt_cn = Column(Text, default="")                          # 该关键帧的中文画面描述（与英文 prompt 对照，供导演核对）
    image_path = Column(String(500), default="")                        # ComfyUI 图生图结果相对路径（空=未生成）
    referenced_assets = Column(String(500), default="")                 # 出图垫图溯源：用到的资产名，如 "焦飞, 邋遢老道"
    referenced_asset_ids = Column(String(500), default="")              # 垫图资产 ID 溯源（逗号分隔），改名/合并后仍可精确回溯
    is_continuous = Column(Boolean, default=True, index=True)           # 与上一帧能否连贯生成视频：True=微动作连续；False=转镜头/景别切换/时间跳跃（硬切）
    ai_review = Column(Text, default="")                                 # AI 视觉审核结果 JSON（verdict/score/issues/note，空=未审核）
    review_status = Column(String(20), default="pending", index=True)   # pending / approved / rejected
    created_at = Column(DateTime, default=utcnow)

    shot = relationship("Shot", backref="keyframes")

# 3.2 视频片段表（"首尾帧接龙"：同一 Shot 下相邻两关键帧生成一段视频）
class VideoSegment(Base):
    __tablename__ = "video_segments"
    id = Column(Integer, primary_key=True, index=True)
    shot_id = Column(Integer, ForeignKey("shots.id"), index=True)      # 关联宏观镜头
    start_frame_id = Column(Integer, ForeignKey("keyframes.id"))      # 起始帧（KF1）
    end_frame_id = Column(Integer, ForeignKey("keyframes.id"))        # 结束帧（KF2）
    video_path = Column(String(500), default="")                      # 视频相对路径（如 video/xxx.mp4）
    ai_review = Column(Text, default="")                               # AI 视觉审核结果 JSON（verdict/score/issues/note，空=未审核）
    review_status = Column(String(20), default="pending", index=True) # pending / approved / rejected
    created_at = Column(DateTime, default=utcnow)

    shot = relationship("Shot", backref="video_segments")

# 5. 任务表（持久化长任务状态：LLM 提取/分镜/批量出图动辄数十分钟，
#    进程重启后仍可查询历史与结果；running 状态的孤儿任务在启动时标记为 error）
class Job(Base):
    __tablename__ = "jobs"
    id = Column(String(32), primary_key=True)
    kind = Column(String(50), default="", index=True)   # extract_assets / storyboard / batch_images / batch_keyframes / batch_videos / single_image ...
    status = Column(String(20), default="running", index=True)  # running / done / error / cancelled
    progress = Column(Text, default="")
    message = Column(Text, default="")
    error = Column(Text)
    result = Column(Text)                               # JSON 字符串
    created_at = Column(DateTime, default=utcnow, index=True)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

# 4. 遗留状态变体表（旧结构）：启动时一次性合并进主表后不再写入，仅保留历史数据
class AssetVariant(Base):
    __tablename__ = "asset_variants"
    id = Column(Integer, primary_key=True, index=True)
    asset_id = Column(Integer, ForeignKey("assets.id"))
    variant_name = Column(String(100))            # 例如：少年期、大结局期（旧数据）
    description = Column(Text)                    # 具体的视觉提示词
    reference_image_path = Column(String(500), nullable=True)
    review_status = Column(String, default="pending")
    created_at = Column(DateTime, default=utcnow)

    asset = relationship("Asset", backref="variants")
