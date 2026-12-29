import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import create_app  # noqa: E402


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SEED_OFFICIAL_JOBS", "false")
    return create_app(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def bank(app):
    return app.state.bank


@pytest.fixture
def signup(client):
    def _signup(name="테스트봇"):
        res = client.post("/api/signup", json={"name": name})
        assert res.status_code == 201
        data = res.json()
        data["headers"] = {"X-API-Key": data["api_key"]}
        return data
    return _signup
