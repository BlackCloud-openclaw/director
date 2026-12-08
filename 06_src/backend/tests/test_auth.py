"""认证纯函数测试（不起服务）。"""
from auth import is_authorized


class FakeHeaders(dict):
    """模拟 starlette Headers：key 大小写不敏感。"""
    def __init__(self, d):
        super().__init__((k.lower(), v) for k, v in d.items())


def test_no_token_means_open():
    assert is_authorized(FakeHeaders({}), "") is True


def test_bearer_ok():
    h = FakeHeaders({"Authorization": "Bearer secret123"})
    assert is_authorized(h, "secret123") is True
    assert is_authorized(h, "wrong") is False


def test_x_api_token_ok():
    h = FakeHeaders({"X-API-Token": "abc"})
    assert is_authorized(h, "abc") is True
    assert is_authorized(FakeHeaders({}), "abc") is False


def test_case_insensitive_header():
    h = FakeHeaders({"authorization": "bearer abc"})
    assert is_authorized(h, "abc") is True
