"""LLM 输出解析/归一化纯函数单测（不依赖网络与数据库）。"""
import json

from services.llm_service import (
    parse_items, _close_json, chunk_text, TYPE_MAP, _norm_name,
    _norm_chars, _norm_dialogue, _norm_duration, _norm_keyframes,
)


class TestParseItems:
    def test_plain_object(self):
        assert parse_items('{"items": [{"name": "焦飞"}]}') == [{"name": "焦飞"}]

    def test_markdown_fenced(self):
        raw = '```json\n{"shots": [{"visual_desc": "x"}]}\n```'
        assert parse_items(raw) == [{"visual_desc": "x"}]

    def test_bare_list(self):
        assert parse_items('[{"a": 1}]') == [{"a": 1}]

    def test_prose_around_json(self):
        raw = '好的，这是结果：{"items": [{"name": "蓝犁"}]} 以上。'
        assert parse_items(raw) == [{"name": "蓝犁"}]

    def test_trailing_comma(self):
        assert parse_items('{"items": [{"a": 1},]}') == [{"a": 1}]

    def test_truncated_salvage(self):
        raw = '{"items": [{"name": "甲"}, {"name": "乙"'  # 模型被截断
        out = parse_items(raw)
        assert isinstance(out, list) and len(out) >= 1

    def test_empty_raises(self):
        try:
            parse_items("   ")
            assert False, "should raise"
        except ValueError:
            pass

    def test_garbage_raises(self):
        try:
            parse_items("完全不是 JSON 的一段中文")
            assert False, "should raise"
        except ValueError:
            pass


class TestCloseJson:
    def test_balanced(self):
        assert json.loads(_close_json('{"a": [1, 2')) == {"a": [1, 2]}

    def test_unclosed_string(self):
        # 先补收尾引号再补右括号，结果应可被完整解析
        assert json.loads(_close_json('{"a": "abc')) == {"a": "abc"}


class TestChunkText:
    def test_empty(self):
        assert chunk_text("") == []
        assert chunk_text(None) == []

    def test_paragraph_split(self):
        text = "\n\n".join(f"第{i}段情节描述。" * 30 for i in range(50))
        chunks = chunk_text(text, target=200, hard=300)
        assert len(chunks) > 1
        assert all(len(c) <= 1500 for c in chunks)

    def test_hard_split_long_paragraph(self):
        chunks = chunk_text("啊" * 4000, target=1400, hard=1500)
        assert all(len(c) <= 1500 for c in chunks)
        assert sum(len(c) for c in chunks) == 4000


class TestNormalize:
    def test_type_map(self):
        assert TYPE_MAP["角色"] == "character"
        assert TYPE_MAP["道具"] == "prop"
        assert TYPE_MAP.get("unknown") is None

    def test_norm_name(self):
        assert _norm_name(' "焦飞" ') == "焦飞"
        assert _norm_name(None) == ""
        assert _norm_name(123) == ""

    def test_norm_chars_list_and_string(self):
        assert json.loads(_norm_chars(["甲", "乙"])) == ["甲", "乙"]
        assert json.loads(_norm_chars("甲、乙/丙")) == ["甲", "乙", "丙"]
        assert json.loads(_norm_chars('["甲","乙"]')) == ["甲", "乙"]

    def test_norm_dialogue(self):
        assert _norm_dialogue(None) == "[]"
        assert json.loads(_norm_dialogue("无")) == []
        assert json.loads(_norm_dialogue("甲：你好\n乙：再见")) == ["甲：你好", "乙：再见"]

    def test_norm_duration_clamp(self):
        assert _norm_duration("8") == 8
        assert _norm_duration("999") == 60
        assert _norm_duration("abc") == 5

    def test_norm_keyframes(self):
        kfs = _norm_keyframes([
            {"image_prompt": "a boy raises hand", "image_prompt_cn": "抬手", "is_continuous": False},
            {"prompt": "fingers curl", "is_continuous": False},  # 兼容 prompt 别名
            {"image_prompt": ""},                                 # 空 prompt 应丢弃
        ])
        assert len(kfs) == 2
        assert kfs[0]["is_continuous"] is True    # 首帧强制为接龙起点（实现约定）
        assert kfs[1]["is_continuous"] is False
