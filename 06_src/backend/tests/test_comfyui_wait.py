"""ComfyUI 轮询快速失败回归测试。

历史 bug：轮询循环里 raise 的 HTTPException 被自身 except Exception 吞掉，
ComfyUI 明确报错后仍空转到 1800s 超时。修复后应立即抛 502。
"""
import pytest
from fastapi import HTTPException

import services.comfyui_service as cs


class FakeHistoryResp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


def test_wait_image_fails_fast_on_error_status(monkeypatch):
    payload = {"pid1": {"status": {"status_str": "error"}, "outputs": {}}}
    monkeypatch.setattr(cs.requests, "get", lambda *a, **k: FakeHistoryResp(payload))
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)

    with pytest.raises(HTTPException) as ei:
        cs._wait_comfyui_image("pid1")
    assert ei.value.status_code == 502


def test_wait_video_fails_fast_on_error_status(monkeypatch):
    payload = {"pid1": {"status": {"status_str": "error"}, "outputs": {}}}
    monkeypatch.setattr(cs.requests, "get", lambda *a, **k: FakeHistoryResp(payload))
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)

    with pytest.raises(HTTPException) as ei:
        cs._wait_comfyui_video("pid1")
    assert ei.value.status_code == 502
