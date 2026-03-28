import types

import config_loader


class DummyResponse:
    def __init__(self, status=201, text="ok"):
        self.status_code = status
        self.text = text


def test_team_enqueue_sub2api_push(monkeypatch):
    called = {}

    def fake_start_worker():
        called["started"] = True

    monkeypatch.setattr(
        config_loader, "SUB2API_URL", "http://localhost:8000/api/v1/admin/accounts"
    )
    monkeypatch.setattr(config_loader, "SUB2API_TOKEN", "token")
    monkeypatch.setattr(config_loader, "_start_sub2api_worker", fake_start_worker)

    config_loader._enqueue_sub2api_push(
        "a@b.com", {"access_token": "at", "refresh_token": "rt"}
    )

    assert called.get("started") is True


def test_team_push_payload(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=30):
        captured["url"] = url
        captured["payload"] = json
        return DummyResponse(status=201, text="ok")

    monkeypatch.setattr(
        config_loader, "SUB2API_URL", "http://localhost:8000/api/v1/admin/accounts"
    )
    monkeypatch.setattr(config_loader, "SUB2API_TOKEN", "token")
    monkeypatch.setattr(
        config_loader, "curl_requests", types.SimpleNamespace(post=fake_post)
    )

    config_loader._push_sub2api_payload(
        {"email": "a@b.com", "tokens": {"access_token": "at", "refresh_token": "rt"}}
    )

    assert captured["payload"]["platform"] == "openai"
    assert captured["payload"]["credentials"]["access_token"] == "at"
