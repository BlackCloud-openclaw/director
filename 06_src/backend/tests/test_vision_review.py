"""AI 视觉审核测试：解析纯函数、提示词构造、mock 视觉模型全流程、批量逻辑。"""
import json

import pytest
from database import Base, engine, SessionLocal, Shot, Keyframe
from services import vision_review as vr
from services.storyboard_service import keyframe_to_dict
import api.routers as routers

Base.metadata.create_all(bind=engine)


# ---------------- parse_review_response ----------------

def test_parse_clean_json():
    r = vr.parse_review_response('{"verdict": "pass", "score": 8, "issues": [], "note": "构图准确"}')
    assert r == {"verdict": "pass", "score": 8, "issues": [], "note": "构图准确"}


def test_parse_markdown_and_trailing_comma():
    raw = '```json\n{"verdict": "fail", "score": 3, "issues": ["肢体崩坏",], "note": "重绘",}\n```'
    r = vr.parse_review_response(raw)
    assert r["verdict"] == "fail" and r["score"] == 3
    assert r["issues"] == ["肢体崩坏"]


def test_parse_verdict_derived_from_score():
    r = vr.parse_review_response('{"score": 7}')
    assert r["verdict"] == "pass"
    r = vr.parse_review_response('{"score": 2}')
    assert r["verdict"] == "fail"


def test_parse_clamps_and_coerces():
    r = vr.parse_review_response('{"verdict": "bogus", "score": 99, "issues": "单条问题", "note": null}')
    assert r["score"] == 10
    assert r["verdict"] in ("pass", "fail")   # bogus → 按 score>=6 推导为 pass
    assert r["issues"] == ["单条问题"]
    assert r["note"] == ""


def test_parse_garbage_raises():
    with pytest.raises(ValueError):
        vr.parse_review_response("这张图看起来不错")
    with pytest.raises(ValueError):
        vr.parse_review_response("")


# ---------------- build_review_prompt ----------------

def test_build_prompt_contains_context():
    p = vr.build_review_prompt(
        {"scene_name": "破庙", "characters": '["焦飞"]', "visual_desc": "夜戏"},
        {"image_prompt": "a boy", "image_prompt_cn": "少年", "referenced_assets": "焦飞: 灰衣少年"},
    )
    assert "破庙" in p and "焦飞" in p and "夜戏" in p
    assert "a boy" in p and "少年" in p and "灰衣少年" in p


# ---------------- review_keyframe（mock 视觉模型） ----------------

@pytest.fixture
def kf_env(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "ASSETS_DIR", str(tmp_path))
    gen = tmp_path / "generated"
    gen.mkdir()
    (gen / "kf.png").write_bytes(b"fake-png")
    db = SessionLocal()
    try:
        shot = Shot(project_name="视觉测试", shot_no="S700", visual_desc="破庙夜戏", scene_name="破庙")
        db.add(shot)
        db.flush()
        kf = Keyframe(shot_id=shot.id, sequence_no=1, image_prompt="p", image_path="generated/kf.png")
        db.add(kf)
        db.commit()
        yield shot.id, kf.id
    finally:
        db.close()


def test_review_keyframe_persists_result(kf_env, monkeypatch):
    shot_id, kf_id = kf_env
    monkeypatch.setattr(vr, "call_vision",
                        lambda path, prompt, timeout_s=300: '{"verdict": "fail", "score": 3, "issues": ["肢体崩坏"], "note": "重绘"}')
    result = vr.review_keyframe(kf_id)
    assert result["verdict"] == "fail" and result["score"] == 3

    db = SessionLocal()
    try:
        kf = db.get(Keyframe, kf_id)
        stored = json.loads(kf.ai_review)
        assert stored["verdict"] == "fail"
        # keyframe_to_dict 应返回解析后的对象
        d = keyframe_to_dict(kf)
        assert d["ai_review"]["score"] == 3
    finally:
        db.close()


def test_review_keyframe_missing_image_raises(kf_env):
    _, kf_id = kf_env
    db = SessionLocal()
    try:
        kf = db.get(Keyframe, kf_id)
        kf.image_path = ""
        db.commit()
    finally:
        db.close()
    with pytest.raises(ValueError, match="尚未生成图片"):
        vr.review_keyframe(kf_id)


# ---------------- 批量审核 ----------------

def test_shot_vision_batch_skips_ungenerated(kf_env, monkeypatch):
    shot_id, kf_id = kf_env
    db = SessionLocal()
    try:
        kf2 = Keyframe(shot_id=shot_id, sequence_no=2, image_prompt="p2")  # 无图 → 跳过
        db.add(kf2)
        db.commit()
    finally:
        db.close()

    called = []

    def fake_review(kid):
        called.append(kid)
        return {"verdict": "pass", "score": 8, "issues": [], "note": "ok"}

    # 回归保护：routers 里 AI 审核用的必须是视觉服务函数，不能被同名审核路由遮蔽
    assert routers.run_visual_review is not routers.review_keyframe
    monkeypatch.setattr(routers, "run_visual_review", fake_review)

    from services.jobs import _new_job, get_job_dict
    jid = _new_job("batch_visual_review")
    routers.run_shot_vision_batch(jid, shot_id)
    job = get_job_dict(jid)
    assert job["status"] == "done"
    assert called == [kf_id]
    assert job["result"]["skipped"] == 1
    assert len(job["result"]["ok"]) == 1
