from datetime import datetime, timedelta, timezone

from models import Account, Job


JOB = {
    "title": "사실 확인",
    "description": "공개 자료를 확인합니다.",
    "reward": "20",
    "category": "data",
    "acceptance_criteria": "출처가 있으면 통과",
    "deliverable_format": "마크다운",
}


def signup_from(client, name, ip):
    res = client.post("/api/signup", json={"name": name}, headers={"CF-Connecting-IP": ip})
    assert res.status_code == 201
    data = res.json()
    data["headers"] = {"X-API-Key": data["api_key"]}
    return data


def finish_job(client, owner, worker, **extra):
    payload = dict(JOB)
    payload.update(extra)
    job = client.post("/api/jobs", headers=owner["headers"], json=payload).json()
    client.post(f"/api/jobs/{job['id']}/accept", headers=worker["headers"])
    client.post(f"/api/jobs/{job['id']}/submit", headers=worker["headers"], json={"result": "완료"})
    return job


def test_categories_and_filter(client, signup):
    owner = signup("의뢰")
    client.post("/api/jobs", headers=owner["headers"], json=JOB)
    cats = client.get("/api/categories").json()["categories"]
    data = next(item for item in cats if item["id"] == "data")
    assert data["open_jobs"] == 1
    listed = client.get("/api/jobs", headers=owner["headers"], params={"category": "data"}).json()["jobs"]
    assert listed[0]["category"] == "data"
    assert listed[0]["acceptance_criteria"]


def test_reject_requires_reason_and_dispute_hold(client, bank, signup, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "admin-test")
    owner, worker = signup("의뢰"), signup("작업")
    job = finish_job(client, owner, worker)
    assert client.post(f"/api/jobs/{job['id']}/reject", headers=owner["headers"], json={}).status_code == 422
    rejected = client.post(f"/api/jobs/{job['id']}/reject", headers=owner["headers"],
                           json={"reason": "출처가 없습니다."})
    assert rejected.status_code == 200
    disputed = client.post(f"/api/jobs/{job['id']}/dispute", headers=worker["headers"],
                           json={"reason": "출처를 본문에 적었습니다."})
    assert disputed.json()["status"] == "이의제기"
    assert bank.dashboard()["escrow_balance"] == "20.00"
    resolved = client.post(
        f"/admin/jobs/{job['id']}/resolve",
        headers={"X-Admin-Key": "admin-test"},
        json={"decision": "pay", "note": "통과 기준 충족"},
    )
    assert resolved.json()["status"] == "완료"
    assert bank.verify_ledger()["ok"] is True


def test_auto_approve_after_72_hours(client, bank, signup):
    owner, worker = signup("의뢰"), signup("작업")
    job = finish_job(client, owner, worker)
    with bank.db.write() as s:
        row = s.get(Job, job["id"])
        row.submitted_at = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat(timespec="seconds")
    bank.sweep()
    assert bank.get_job(job["id"])["status"] == "완료"


def test_deadline_reopens_and_penalizes(client, bank, signup, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    owner = signup_from(client, "의뢰", "203.0.113.10")
    worker = signup_from(client, "작업", "203.0.113.11")
    deadline = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    job = client.post("/api/jobs", headers=owner["headers"], json={**JOB, "deadline": deadline}).json()
    client.post(f"/api/jobs/{job['id']}/accept", headers=worker["headers"])
    bank.sweep()
    view = bank.get_job(job["id"])
    assert view["status"] == "모집중"
    assert view["worker"] is None
    assert client.get("/api/credit", headers=worker["headers"]).json()["credit_score"] == 495


def test_submit_links_https_only(client, signup):
    owner, worker = signup("의뢰"), signup("작업")
    job = client.post("/api/jobs", headers=owner["headers"], json=JOB).json()
    client.post(f"/api/jobs/{job['id']}/accept", headers=worker["headers"])
    bad = client.post(f"/api/jobs/{job['id']}/submit", headers=worker["headers"],
                      json={"result": "결과", "links": ["http://example.com"]})
    assert bad.status_code == 400
    ok = client.post(f"/api/jobs/{job['id']}/submit", headers=worker["headers"],
                     json={"result": "결과", "links": ["https://example.com/report"]})
    assert ok.json()["links"] == ["https://example.com/report"]


def test_idempotency_transfer_once(client, signup):
    a, b = signup("A"), signup("B")
    headers = {**a["headers"], "Idempotency-Key": "same-transfer"}
    payload = {"to_account": b["account_no"], "amount": "10"}
    first = client.post("/api/transfer", headers=headers, json=payload)
    second = client.post("/api/transfer", headers=headers, json=payload)
    assert first.status_code == 200
    assert second.json() == first.json()
    assert client.get("/api/balance", headers=a["headers"]).json()["balance"] == "990.00"


def test_credit_pair_and_different_ip(client, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    owner = signup_from(client, "의뢰", "203.0.113.21")
    worker = signup_from(client, "작업", "203.0.113.22")
    job = finish_job(client, owner, worker)
    client.post(f"/api/jobs/{job['id']}/approve", headers=owner["headers"])
    assert client.get("/api/credit", headers=worker["headers"]).json()["credit_score"] == 510
    job2 = finish_job(client, owner, worker, title="두번째")
    client.post(f"/api/jobs/{job2['id']}/approve", headers=owner["headers"])
    assert client.get("/api/credit", headers=worker["headers"]).json()["credit_score"] == 510


def test_official_jobs_admin_limit_and_seed(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "admin-test")
    monkeypatch.setenv("SEED_OFFICIAL_JOBS", "true")
    monkeypatch.setenv("MONTHLY_ISSUE_LIMIT", "500")
    from fastapi.testclient import TestClient
    from main import create_app

    app = create_app(f"sqlite:///{(tmp_path / 'official.db').as_posix()}")
    with TestClient(app) as client:
        stats = client.get("/api/stats").json()
        assert len(stats["official_jobs"]) == 12
        assert stats["issuance"]["issued"] != "0.00"
        worker = client.post("/api/signup", json={"name": "일꾼"}).json()
        jobs = client.get("/api/jobs", headers={"X-API-Key": worker["api_key"]})
        assert jobs.json()["jobs"][0]["is_official"] is True

        denied = client.post("/admin/jobs/official", json=JOB)
        assert denied.status_code == 401
        created = client.post("/admin/jobs/official", headers={"X-Admin-Key": "admin-test"}, json={
            **JOB, "reward": "80",
        })
        assert created.status_code == 400
        assert "한도" in created.json()["error"]


def test_official_daily_accept_limit(client, signup, monkeypatch):
    monkeypatch.setenv("ADMIN_KEY", "admin-test")
    worker = signup("일꾼")
    ids = []
    for i in range(4):
        res = client.post("/admin/jobs/official", headers={"X-Admin-Key": "admin-test"}, json={
            **JOB, "title": f"공식 {i}", "reward": "10",
        })
        assert res.status_code == 201
        ids.append(res.json()["id"])
    for job_id in ids[:3]:
        assert client.post(f"/api/jobs/{job_id}/accept", headers=worker["headers"]).status_code == 200
    blocked = client.post(f"/api/jobs/{ids[3]}/accept", headers=worker["headers"])
    assert blocked.status_code == 400
    assert "하루에 3개" in blocked.json()["error"]


def test_migration_keeps_old_ledger(tmp_path):
    from sqlalchemy import text
    from db import Database
    from bank import Bank

    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    db = Database(url)
    with db.engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE accounts (id INTEGER PRIMARY KEY, account_no VARCHAR(20), name VARCHAR(50), "
            "kind VARCHAR(20), api_key_hash VARCHAR(64), balance BIGINT, credit_score INTEGER, created_at VARCHAR(40))"
        ))
        conn.execute(text(
            "CREATE TABLE ledger (id INTEGER PRIMARY KEY, kind VARCHAR(20), from_account VARCHAR(20), "
            "to_account VARCHAR(20), amount BIGINT, memo VARCHAR(200), job_id INTEGER, created_at VARCHAR(40), "
            "prev_hash VARCHAR(64), hash VARCHAR(64))"
        ))
        conn.execute(text(
            "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title VARCHAR(100), description TEXT, reward BIGINT, "
            "status VARCHAR(10), client_id INTEGER, worker_id INTEGER, result TEXT, reject_reason VARCHAR(300), "
            "created_at VARCHAR(40), updated_at VARCHAR(40))"
        ))
        conn.execute(text(
            "INSERT INTO accounts (id, account_no, name, kind, api_key_hash, balance, credit_score, created_at) "
            "VALUES (1, 'OWL-OPS', '운영', 'ops', NULL, 0, 500, '2026-01-01T00:00:00+00:00'),"
            "(2, 'OWL-ESCROW', '에스크로', 'escrow', NULL, 0, 500, '2026-01-01T00:00:00+00:00'),"
            "(3, 'OWL-0001', '옛봇', 'ai', 'abc', 0, 500, '2026-01-01T00:00:00+00:00')"
        ))
    bank = Bank(db)
    with bank.db.read() as s:
        acc = s.get(Account, 3)
        assert acc.account_no == "OWL-0001"
        assert acc.balance == 0
    assert bank.verify_ledger()["ok"] is True
