import json
import urllib.error

import kiro_register


class DummyResponse:
    def __init__(self, status=201, body="OK"):
        self.status = status
        self._body = body

    def read(self):
        return self._body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_push_kiro_to_sub2api_success(monkeypatch, tmp_path):
    captured = {}

    def fake_urlopen(req, timeout=15):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return DummyResponse(status=201, body="ok")

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    token = {
        "access_token": "at",
        "refresh_token": "rt",
        "expires_in": 10,
        "profile_arn": "arn",
        "idp": "builder",
    }
    ok = kiro_register._push_kiro_to_sub2api(
        email="a@b.com",
        kiro_token=token,
        sub2api_url="http://localhost:8000",
        sub2api_token="token",
        sub2api_group_ids=[1, 2],
        sub2api_account_concurrency=3,
        sub2api_account_priority=2,
        log_callback=None,
    )

    assert ok is True
    assert captured["url"].endswith("/api/v1/admin/accounts")
    assert captured["payload"]["platform"] == "kiro"
    assert captured["payload"]["credentials"]["access_token"] == "at"
    assert captured["payload"]["concurrency"] == 3
    assert captured["payload"]["priority"] == 2


def test_push_kiro_to_sub2api_with_full_endpoint(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=15):
        captured["url"] = req.full_url
        return DummyResponse(status=201, body="ok")

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    ok = kiro_register._push_kiro_to_sub2api(
        email="a@b.com",
        kiro_token={"access_token": "at", "refresh_token": "rt"},
        sub2api_url="http://localhost:8000/api/v1/admin/accounts",
        sub2api_token="token",
        sub2api_group_ids=[],
        sub2api_account_concurrency=1,
        sub2api_account_priority=1,
        log_callback=None,
    )

    assert ok is True
    assert captured["url"].endswith("/api/v1/admin/accounts")


def test_push_kiro_to_sub2api_missing_token(monkeypatch):
    called = {"count": 0}

    def fake_urlopen(req, timeout=15):
        called["count"] += 1
        return DummyResponse()

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    ok = kiro_register._push_kiro_to_sub2api(
        email="a@b.com",
        kiro_token={"access_token": "", "refresh_token": ""},
        sub2api_url="http://localhost:8000",
        sub2api_token="token",
        sub2api_group_ids=[],
        sub2api_account_concurrency=1,
        sub2api_account_priority=1,
        log_callback=None,
    )

    assert ok is False
    assert called["count"] == 0


def test_push_kiro_to_sub2api_http_error(monkeypatch, tmp_path):
    import urllib.error

    def fake_urlopen(req, timeout=15):
        raise urllib.error.URLError("boom")

    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    ok = kiro_register._push_kiro_to_sub2api(
        email="a@b.com",
        kiro_token={"access_token": "at", "refresh_token": "rt"},
        sub2api_url="http://localhost:8000",
        sub2api_token="token",
        sub2api_group_ids=[],
        sub2api_account_concurrency=1,
        sub2api_account_priority=1,
        log_callback=None,
    )

    assert ok is False
