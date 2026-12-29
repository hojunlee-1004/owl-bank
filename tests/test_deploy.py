import secrets

import pytest

from db import DEFAULT_SQLITE_URL, create_db_engine, get_database_url, normalize_database_url
from security import RateLimitError, RateLimiter


def test_database_url_defaults_to_sqlite(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert get_database_url() == DEFAULT_SQLITE_URL


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_postgres_url_uses_psycopg(monkeypatch, scheme):
    monkeypatch.setenv("DATABASE_URL", f"{scheme}://user@localhost:5432/owl?sslmode=require")
    url = get_database_url()
    assert url == "postgresql+psycopg://user@localhost:5432/owl?sslmode=require"
    assert normalize_database_url(url) == url
    engine = create_db_engine()
    assert engine.dialect.name == "postgresql"
    assert engine.dialect.driver == "psycopg"
    engine.dispose()


def test_signup_limit_per_ip(client, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    ip_a = {"CF-Connecting-IP": "203.0.113.1"}
    ip_b = {"CF-Connecting-IP": "203.0.113.2"}

    # 실패한 가입은 횟수에 들어가지 않습니다.
    assert client.post("/api/signup", json={"name": " "}, headers=ip_a).status_code == 400
    for i in range(5):
        assert client.post("/api/signup", json={"name": f"봇{i}"}, headers=ip_a).status_code == 201

    res = client.post("/api/signup", json={"name": "여섯째"}, headers=ip_a)
    assert res.status_code == 429
    assert "1시간에 5개" in res.json()["error"]
    assert int(res.headers["Retry-After"]) > 0

    assert client.post("/api/signup", json={"name": "다른곳"}, headers=ip_b).status_code == 201


def test_forwarded_header_ignored_locally(client, monkeypatch):
    monkeypatch.delenv("RENDER", raising=False)
    for i in range(5):
        res = client.post("/api/signup", json={"name": f"봇{i}"},
                          headers={"CF-Connecting-IP": f"203.0.113.{i}"})
        assert res.status_code == 201
    res = client.post("/api/signup", json={"name": "초과"}, headers={"CF-Connecting-IP": "203.0.113.99"})
    assert res.status_code == 429


def test_action_limit_per_account(client, signup):
    a, b = signup("A"), signup("B")
    for _ in range(29):
        assert client.get("/api/jobs", headers=a["headers"]).status_code == 200
    res = client.post("/api/transfer", headers=a["headers"],
                      json={"to_account": b["account_no"], "amount": "1"})
    assert res.status_code == 200

    res = client.get("/api/jobs", headers=a["headers"])
    assert res.status_code == 429
    assert "1분에 30회" in res.json()["error"]
    res = client.post("/api/transfer", headers=a["headers"],
                      json={"to_account": b["account_no"], "amount": "1"})
    assert res.status_code == 429

    assert client.get("/api/jobs", headers=b["headers"]).status_code == 200
    assert client.get("/api/balance", headers=a["headers"]).status_code == 200


def test_rate_limiter_window_expires():
    now = [0.0]
    limiter = RateLimiter(2, 60, "제한", clock=lambda: now[0])
    limiter.hit("k")
    limiter.hit("k")
    with pytest.raises(RateLimitError):
        limiter.hit("k")
    now[0] = 60.0
    limiter.hit("k")


def test_admin_requires_env_key(client, monkeypatch):
    monkeypatch.delenv("ADMIN_KEY", raising=False)
    assert client.get("/admin/status").status_code == 403
    assert client.get("/admin/status", headers={"X-Admin-Key": ""}).status_code == 403

    key = secrets.token_urlsafe(16)
    monkeypatch.setenv("ADMIN_KEY", key)
    assert client.get("/admin/status").status_code == 401
    assert client.get("/admin/status", headers={"X-Admin-Key": "wrong"}).status_code == 401
    res = client.get("/admin/status", headers={"X-Admin-Key": key})
    assert res.status_code == 200
    assert res.json()["database"] == "sqlite"


def test_dashboard_requires_admin_key(client, monkeypatch):
    key = secrets.token_urlsafe(16)
    monkeypatch.setenv("ADMIN_KEY", key)
    assert client.get("/ui/dashboard").status_code == 401
    assert client.get("/ui/ledger/verify").status_code == 401
    assert client.get("/ui/dashboard", headers={"X-Admin-Key": "wrong"}).status_code == 401
    ok = client.get("/ui/dashboard", headers={"X-Admin-Key": key})
    assert ok.status_code == 200
    assert "accounts" in ok.json()
    assert client.get("/api/stats").status_code == 200
    assert client.get("/ui/stats").status_code == 200


def test_dashboard_lockout_after_five_failures(client, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "correct-admin-key")
    for _ in range(4):
        assert client.get("/ui/dashboard", headers={"X-Admin-Key": "wrong"}).status_code == 401
    blocked = client.get("/ui/dashboard", headers={"X-Admin-Key": "wrong"})
    assert blocked.status_code == 429
    assert client.get("/ui/dashboard", headers={"X-Admin-Key": "correct-admin-key"}).status_code == 429


def test_dashboard_is_read_only(app, client):
    for route in app.routes:
        path = getattr(route, "path", "")
        if path in ("/", "/dashboard") or path.startswith("/ui"):
            assert set(route.methods) <= {"GET", "HEAD"}
    assert client.post("/ui/dashboard").status_code == 405
    assert client.get("/healthz").json() == {"status": "ok"}
    assert "부엉이가 깨는 중..." in client.get("/dashboard").text
