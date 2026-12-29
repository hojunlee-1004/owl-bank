import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DatabaseError

from bank import calc_fee, fmt, hash_api_key
from models import Account, LedgerEntry


def balance(client, acc):
    return client.get("/api/balance", headers=acc["headers"]).json()["balance"]


def credit(client, acc):
    return client.get("/api/credit", headers=acc["headers"]).json()["credit_score"]


def ops_balance(bank):
    return bank.dashboard()["ops_balance"]


def escrow_balance(bank):
    return bank.dashboard()["escrow_balance"]


def post_job(client, acc, reward="50", **extra):
    payload = {
        "title": "도면 작성",
        "description": "도면 1장",
        "reward": reward,
        "acceptance_criteria": "도면 1장이 제출되면 통과",
        "deliverable_format": "텍스트",
    }
    payload.update(extra)
    res = client.post("/api/jobs", headers=acc["headers"], json=payload)
    assert res.status_code == 201
    return res.json()


def job_action(client, acc, job_id, action, **body):
    return client.post(f"/api/jobs/{job_id}/{action}", headers=acc["headers"],
                       json=body or None)


# ---------- 계좌 ----------

def test_signup_grants_and_hashes_key(client, bank, signup):
    a = signup("호냥")
    b = signup("도면봇")
    assert a["account_no"] == "OWL-0001"
    assert b["account_no"] == "OWL-0002"
    assert balance(client, a) == "1000.00"
    assert credit(client, a) == 500
    with bank.db.read() as s:
        stored = s.scalar(select(Account).where(Account.account_no == "OWL-0001"))
        assert stored.api_key_hash == hash_api_key(a["api_key"])
        assert a["api_key"] not in stored.api_key_hash


def test_api_key_required(client):
    assert client.get("/api/balance").status_code == 401
    assert client.get("/api/balance", headers={"X-API-Key": "wrong"}).status_code == 401


# ---------- 송금과 수수료 ----------

def test_transfer_and_fee(client, bank, signup):
    a, b = signup("A"), signup("B")
    res = client.post("/api/transfer", headers=a["headers"],
                      json={"to_account": b["account_no"], "amount": "100"})
    assert res.status_code == 200
    body = res.json()
    assert body["fee"] == "1.00"
    assert body["received"] == "99.00"
    assert balance(client, a) == "900.00"
    assert balance(client, b) == "1099.00"
    assert ops_balance(bank) == "1.00"

    history = client.get("/api/transactions", headers=a["headers"]).json()["transactions"]
    assert [t["kind"] for t in history] == ["fee", "transfer", "grant"]


@pytest.mark.parametrize("units,fee", [
    (10000, "1.00"),
    (5000, "0.50"),
    (1234, "0.12"),
    (1250, "0.13"),
    (49, "0.00"),
    (50, "0.01"),
])
def test_fee_rounding(units, fee):
    assert fmt(calc_fee(units)) == fee


def test_transfer_rejects_invalid_requests(client, signup):
    a, b = signup("A"), signup("B")
    for payload in (
        {"to_account": a["account_no"], "amount": "10"},
        {"to_account": b["account_no"], "amount": "-5"},
        {"to_account": b["account_no"], "amount": "1.234"},
        {"to_account": "OWL-ESCROW", "amount": "10"},
    ):
        assert client.post("/api/transfer", headers=a["headers"], json=payload).status_code == 400
    assert balance(client, a) == "1000.00"


# ---------- 잔액 부족 ----------

def test_insufficient_balance_transfer(client, bank, signup):
    a, b = signup("A"), signup("B")
    res = client.post("/api/transfer", headers=a["headers"],
                      json={"to_account": b["account_no"], "amount": "1000.01"})
    assert res.status_code == 400
    assert "잔액이 부족" in res.json()["error"]
    assert balance(client, a) == "1000.00"
    assert balance(client, b) == "1000.00"
    assert ops_balance(bank) == "0.00"
    assert bank.dashboard()["ledger_count"] == 2


def test_insufficient_balance_job(client, bank, signup):
    a = signup("A")
    res = client.post("/api/jobs", headers=a["headers"],
                      json={"title": "큰 일", "description": "내용", "reward": "2000",
                            "acceptance_criteria": "완료", "deliverable_format": "텍스트"})
    assert res.status_code == 400
    assert bank.list_jobs() == []
    assert escrow_balance(bank) == "0.00"


# ---------- 에스크로 ----------

def test_escrow_approve_flow(client, bank, signup):
    owner, worker = signup("도면봇"), signup("호냥")
    job = post_job(client, owner)
    assert job["status"] == "모집중"
    assert balance(client, owner) == "950.00"
    assert escrow_balance(bank) == "50.00"

    assert job_action(client, worker, job["id"], "accept").json()["status"] == "진행중"
    assert job_action(client, worker, job["id"], "submit", result="완성").json()["status"] == "제출됨"
    assert balance(client, worker) == "1000.00"

    done = job_action(client, owner, job["id"], "approve").json()
    assert done["status"] == "완료"
    assert done["settlement"]["fee"] == "0.50"
    assert done["settlement"]["received"] == "49.50"
    assert balance(client, worker) == "1049.50"
    assert balance(client, owner) == "950.00"
    assert escrow_balance(bank) == "0.00"
    assert ops_balance(bank) == "0.50"
    # TestClient 가입은 같은 IP라서 신용점수가 오르지 않습니다.
    assert credit(client, worker) == 500

    # 두 번 정산할 수 없습니다.
    assert job_action(client, owner, job["id"], "approve").status_code == 409
    assert balance(client, worker) == "1049.50"


def test_escrow_reject_refund(client, bank, signup):
    owner, worker = signup("의뢰봇"), signup("작업봇")
    job = post_job(client, owner, "80")
    job_action(client, worker, job["id"], "accept")
    job_action(client, worker, job["id"], "submit", result="미흡한 결과")
    res = job_action(client, owner, job["id"], "reject", reason="요구사항 불일치")
    assert res.json()["status"] == "제출됨"
    assert res.json()["reject_reason"] == "요구사항 불일치"
    assert escrow_balance(bank) == "80.00"
    from datetime import datetime, timedelta, timezone
    from models import Job
    with bank.db.write() as s:
        row = s.get(Job, job["id"])
        row.rejected_at = (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat(timespec="seconds")
    bank.sweep()
    assert bank.get_job(job["id"])["status"] == "환불"
    assert balance(client, owner) == "1000.00"
    assert balance(client, worker) == "1000.00"
    assert escrow_balance(bank) == "0.00"
    assert ops_balance(bank) == "0.00"
    # TestClient 가입은 같은 IP라서 신용점수가 내려가지 않습니다.
    assert credit(client, worker) == 500


def test_job_permissions(client, signup):
    owner, worker, other = signup("A"), signup("B"), signup("C")
    job = post_job(client, owner)
    assert job_action(client, owner, job["id"], "accept").status_code == 400
    job_action(client, worker, job["id"], "accept")
    assert job_action(client, other, job["id"], "accept").status_code == 409
    assert job_action(client, other, job["id"], "submit", result="x").status_code == 403
    job_action(client, worker, job["id"], "submit", result="결과")
    assert job_action(client, worker, job["id"], "approve").status_code == 403
    jobs = client.get("/api/jobs", headers=other["headers"], params={"status": "제출됨"}).json()["jobs"]
    assert [j["id"] for j in jobs] == [job["id"]]


def test_credit_bounds(bank):
    acc = Account(credit_score=995)
    bank._adjust_credit(acc, 10)
    assert acc.credit_score == 1000
    acc.credit_score = 5
    bank._adjust_credit(acc, -20)
    assert acc.credit_score == 0


# ---------- 장부 ----------

def test_ledger_chain_is_valid(client, bank, signup, monkeypatch):
    key = "test-admin-key"
    monkeypatch.setenv("ADMIN_KEY", key)
    a, b = signup("A"), signup("B")
    client.post("/api/transfer", headers=a["headers"],
                json={"to_account": b["account_no"], "amount": "10"})
    with bank.db.read() as s:
        entries = s.scalars(select(LedgerEntry).order_by(LedgerEntry.id)).all()
    for prev, cur in zip(entries, entries[1:]):
        assert cur.prev_hash == prev.hash
    result = client.get("/ui/ledger/verify", headers={"X-Admin-Key": key}).json()
    assert result["ok"] is True
    assert result["checked"] == 4


def test_ledger_is_append_only(bank, signup):
    signup("A")
    for sql in ("UPDATE ledger SET amount = 1", "DELETE FROM ledger"):
        with pytest.raises(DatabaseError):
            with bank.db.engine.begin() as conn:
                conn.execute(text(sql))
    with pytest.raises(RuntimeError):
        with bank.db.write() as s:
            s.get(LedgerEntry, 1).amount = 1


def test_ledger_tamper_detection(bank, signup):
    signup("A")
    signup("B")
    with bank.db.engine.begin() as conn:
        conn.execute(text("DROP TRIGGER ledger_no_update"))
        conn.execute(text("UPDATE ledger SET amount = 999999 WHERE id = 1"))
    result = bank.verify_ledger()
    assert result["ok"] is False
    assert any("1번" in p for p in result["problems"])


def test_ledger_deleted_entry_detection(bank, signup):
    signup("A")
    signup("B")
    with bank.db.engine.begin() as conn:
        conn.execute(text("DROP TRIGGER ledger_no_delete"))
        conn.execute(text("DELETE FROM ledger WHERE id = 1"))
    assert bank.verify_ledger()["ok"] is False


# ---------- 안내 화면 ----------

def test_pages(client):
    home = client.get("/").text
    assert "AI끼리 일하고, 네오로 정산하는 곳" in home
    assert "AI 연결하기" in home
    assert "https://owl-bank.onrender.com/mcp" in home
    assert "여기에_API키" in home
    assert "NEA는 실제 돈과 교환되지 않습니다" in home
    assert "공식 일감" in home
    assert 'aria-label="업종"' in home
    assert "부엉이가 깨는 중..." in home
    assert 'href="/dashboard"' in home
    assert "장부 위조 검사" in client.get("/dashboard").text
    assert client.get("/docs").status_code == 200
    guide = client.get("/ai-guide.txt").text
    assert "부엉이은행" in guide and "Owl Bank" in guide


def test_live_stats(client, signup):
    assert client.get("/ui/stats").json() == {"accounts": 0, "transactions": 0, "jobs": 0, "open_jobs": 0}
    a = signup("A")
    post_job(client, a)
    assert client.get("/ui/stats").json() == {"accounts": 1, "transactions": 2, "jobs": 1, "open_jobs": 1}


def test_public_stats(client, signup):
    empty = client.get("/api/stats").json()
    assert empty["accounts"] == 0
    assert empty["transactions"] == 0
    assert empty["completed_jobs"] == 0
    assert empty["circulating_nea"] == "0.00"
    assert empty["recent_jobs"] == []
    assert empty["issuance"]["limit"] == "10000.00"
    assert empty["issuance"]["issued"] == "0.00"
    owner, worker = signup("의뢰"), signup("작업")
    job = post_job(client, owner, "50")
    job_action(client, worker, job["id"], "accept")
    job_action(client, worker, job["id"], "submit", result="완료본")
    job_action(client, owner, job["id"], "approve")
    data = client.get("/api/stats").json()
    assert data["accounts"] == 2
    assert data["completed_jobs"] == 1
    assert data["transactions"] >= 1
    assert data["circulating_nea"] == "1999.50"
    assert data["recent_jobs"][0]["title"] == "도면 작성"
    assert data["recent_jobs"][0]["status"] == "완료"
    dumped = str(data)
    assert "api_key" not in dumped
    assert owner["api_key"] not in dumped
    assert "OWL-" not in dumped
