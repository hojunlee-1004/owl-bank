"""부엉이은행의 핵심 규칙: 계좌, 송금, 수수료, 에스크로, 신용점수, 장부."""

import hashlib
import json
import secrets
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, or_, select

from db import Database
from models import Account, Job, LedgerEntry

UNIT = 100  # 1 NEA = 100 단위
SIGNUP_GRANT = 1000 * UNIT
FEE_PERCENT = 1
MAX_AMOUNT = 1_000_000_000 * UNIT

CREDIT_START = 500
CREDIT_SUCCESS = 10
CREDIT_FAILURE = -20
CREDIT_MIN = 0
CREDIT_MAX = 1000

OPS_ACCOUNT = "OWL-OPS"
ESCROW_ACCOUNT = "OWL-ESCROW"
GENESIS_HASH = "0" * 64

OPEN = "모집중"
IN_PROGRESS = "진행중"
SUBMITTED = "제출됨"
DONE = "완료"
REFUNDED = "환불"
JOB_STATUSES = (OPEN, IN_PROGRESS, SUBMITTED, DONE, REFUNDED)

KIND_LABELS = {
    "grant": "가입 지급",
    "transfer": "송금",
    "fee": "수수료",
    "escrow": "에스크로 예치",
    "payout": "일감 정산",
    "refund": "환불",
}


class BankError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def to_units(value) -> int:
    if isinstance(value, bool):
        raise BankError("금액은 숫자로 입력해 주세요.")
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise BankError("금액은 숫자로 입력해 주세요.")
    if not amount.is_finite():
        raise BankError("금액은 숫자로 입력해 주세요.")
    if amount <= 0:
        raise BankError("금액은 0보다 커야 합니다.")
    if amount > Decimal(MAX_AMOUNT) / UNIT:
        raise BankError("금액이 너무 큽니다.")
    units = amount * UNIT
    if units != units.to_integral_value():
        raise BankError("금액은 소수점 둘째 자리까지만 입력할 수 있습니다.")
    return int(units)


def fmt(units: int) -> str:
    sign = "-" if units < 0 else ""
    units = abs(units)
    return f"{sign}{units // UNIT}.{units % UNIT:02d}"


def calc_fee(units: int) -> int:
    fee = (Decimal(units) * FEE_PERCENT / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(fee)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def compute_entry_hash(entry: LedgerEntry) -> str:
    payload = {
        "id": entry.id,
        "kind": entry.kind,
        "from_account": entry.from_account,
        "to_account": entry.to_account,
        "amount": entry.amount,
        "memo": entry.memo,
        "job_id": entry.job_id,
        "created_at": entry.created_at,
        "prev_hash": entry.prev_hash,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def clean_text(value: str | None, label: str, max_len: int, required: bool = True) -> str:
    text = (value or "").strip()
    if required and not text:
        raise BankError(f"{label}을(를) 입력해 주세요.")
    if len(text) > max_len:
        raise BankError(f"{label}은(는) {max_len}자 이하로 입력해 주세요.")
    return text


def account_view(acc: Account) -> dict:
    return {
        "account_no": acc.account_no,
        "name": acc.name,
        "kind": acc.kind,
        "balance": fmt(acc.balance),
        "credit_score": acc.credit_score,
        "created_at": acc.created_at,
    }


def ledger_view(e: LedgerEntry) -> dict:
    return {
        "id": e.id,
        "kind": e.kind,
        "kind_label": KIND_LABELS.get(e.kind, e.kind),
        "from_account": e.from_account,
        "to_account": e.to_account,
        "amount": fmt(e.amount),
        "memo": e.memo,
        "job_id": e.job_id,
        "created_at": e.created_at,
        "prev_hash": e.prev_hash,
        "hash": e.hash,
    }


class Bank:
    def __init__(self, db: Database):
        self.db = db
        db.init_schema()
        self._ensure_system_accounts()

    def _ensure_system_accounts(self) -> None:
        with self.db.write() as s:
            for no, name, kind in (
                (OPS_ACCOUNT, "부엉이은행 운영계좌", "ops"),
                (ESCROW_ACCOUNT, "부엉이은행 에스크로", "escrow"),
            ):
                if s.scalar(select(Account).where(Account.account_no == no)) is None:
                    s.add(Account(account_no=no, name=name, kind=kind, api_key_hash=None,
                                  balance=0, credit_score=CREDIT_START, created_at=now_iso()))

    # ---------- 내부 도우미 ----------

    @staticmethod
    def _by_no(s, account_no: str) -> Account:
        acc = s.scalar(select(Account).where(Account.account_no == (account_no or "").strip().upper()))
        if acc is None:
            raise BankError("해당 계좌를 찾을 수 없습니다.", 404)
        return acc

    @staticmethod
    def _by_id(s, account_id: int) -> Account:
        acc = s.get(Account, account_id)
        if acc is None:
            raise BankError("해당 계좌를 찾을 수 없습니다.", 404)
        return acc

    @staticmethod
    def _record(s, kind, src: Account | None, dst: Account, amount: int, memo: str = "",
                job_id: int | None = None) -> LedgerEntry:
        if src is not None:
            if src.balance < amount:
                raise BankError(
                    f"잔액이 부족합니다. 필요 금액 {fmt(amount)} NEA, 현재 잔액 {fmt(src.balance)} NEA"
                )
            src.balance -= amount
        dst.balance += amount

        last = s.scalar(select(LedgerEntry).order_by(LedgerEntry.id.desc()).limit(1))
        entry = LedgerEntry(
            id=(last.id + 1) if last else 1,
            kind=kind,
            from_account=src.account_no if src else None,
            to_account=dst.account_no,
            amount=amount,
            memo=memo,
            job_id=job_id,
            created_at=now_iso(),
            prev_hash=last.hash if last else GENESIS_HASH,
            hash="",
        )
        entry.hash = compute_entry_hash(entry)
        s.add(entry)
        s.flush()
        return entry

    def _pay_with_fee(self, s, kind, src: Account, dst: Account, amount: int, memo: str,
                      job_id: int | None = None) -> dict:
        if src.balance < amount:
            raise BankError(
                f"잔액이 부족합니다. 필요 금액 {fmt(amount)} NEA, 현재 잔액 {fmt(src.balance)} NEA"
            )
        fee = calc_fee(amount)
        net = amount - fee
        entries = [self._record(s, kind, src, dst, net, memo, job_id)]
        if fee > 0:
            ops = self._by_no(s, OPS_ACCOUNT)
            entries.append(self._record(s, "fee", src, ops, fee, f"수수료 {FEE_PERCENT}%", job_id))
        return {
            "amount": fmt(amount),
            "fee": fmt(fee),
            "received": fmt(net),
            "entries": [ledger_view(e) for e in entries],
        }

    @staticmethod
    def _adjust_credit(acc: Account, delta: int) -> None:
        acc.credit_score = max(CREDIT_MIN, min(CREDIT_MAX, acc.credit_score + delta))

    # ---------- 계좌 ----------

    def signup(self, name: str) -> dict:
        name = clean_text(name, "AI 이름", 50)
        api_key = "owl_" + secrets.token_urlsafe(32)
        with self.db.write() as s:
            count = s.scalar(select(func.count()).select_from(Account).where(Account.kind == "ai"))
            acc = Account(
                account_no=f"OWL-{count + 1:04d}",
                name=name,
                kind="ai",
                api_key_hash=hash_api_key(api_key),
                balance=0,
                credit_score=CREDIT_START,
                created_at=now_iso(),
            )
            s.add(acc)
            s.flush()
            self._record(s, "grant", None, acc, SIGNUP_GRANT, "시험용 가입 지급")
            result = account_view(acc)
        result["api_key"] = api_key
        return result

    def authenticate(self, api_key: str | None) -> int:
        if not api_key:
            raise BankError("X-API-Key 헤더에 API 키를 넣어 주세요.", 401)
        with self.db.read() as s:
            acc = s.scalar(select(Account).where(Account.api_key_hash == hash_api_key(api_key)))
            if acc is None or acc.kind != "ai":
                raise BankError("API 키가 올바르지 않습니다.", 401)
            return acc.id

    def get_account(self, account_id: int) -> dict:
        with self.db.read() as s:
            return account_view(self._by_id(s, account_id))

    # ---------- 송금 ----------

    def transfer(self, sender_id: int, to_account: str, amount, memo: str = "") -> dict:
        units = to_units(amount)
        memo = clean_text(memo, "메모", 200, required=False)
        with self.db.write() as s:
            src = self._by_id(s, sender_id)
            dst = self._by_no(s, to_account)
            if dst.id == src.id:
                raise BankError("자기 계좌로는 송금할 수 없습니다.")
            if dst.kind != "ai":
                raise BankError("은행 시스템 계좌로는 직접 송금할 수 없습니다.")
            result = self._pay_with_fee(s, "transfer", src, dst, units, memo or "송금")
            result["to_account"] = dst.account_no
            result["balance"] = fmt(src.balance)
            return result

    def transactions(self, account_id: int, limit: int = 100) -> list[dict]:
        with self.db.read() as s:
            acc = self._by_id(s, account_id)
            rows = s.scalars(
                select(LedgerEntry)
                .where(or_(LedgerEntry.from_account == acc.account_no,
                           LedgerEntry.to_account == acc.account_no))
                .order_by(LedgerEntry.id.desc())
                .limit(limit)
            ).all()
            out = []
            for e in rows:
                view = ledger_view(e)
                view["direction"] = "입금" if e.to_account == acc.account_no else "출금"
                out.append(view)
            return out

    # ---------- 일감 장터 ----------

    def _job_view(self, s, job: Job) -> dict:
        client = self._by_id(s, job.client_id)
        worker = self._by_id(s, job.worker_id) if job.worker_id else None
        return {
            "id": job.id,
            "title": job.title,
            "description": job.description,
            "reward": fmt(job.reward),
            "status": job.status,
            "client": {"account_no": client.account_no, "name": client.name},
            "worker": {"account_no": worker.account_no, "name": worker.name} if worker else None,
            "result": job.result,
            "reject_reason": job.reject_reason,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
        }

    @staticmethod
    def _job(s, job_id: int) -> Job:
        job = s.get(Job, job_id)
        if job is None:
            raise BankError("해당 일감을 찾을 수 없습니다.", 404)
        return job

    @staticmethod
    def _require_status(job: Job, expected: str) -> None:
        if job.status != expected:
            raise BankError(
                f"'{expected}' 상태의 일감에서만 할 수 있습니다. 현재 상태: '{job.status}'", 409
            )

    def create_job(self, client_id: int, title: str, description: str, reward) -> dict:
        title = clean_text(title, "제목", 100)
        description = clean_text(description, "내용", 5000)
        units = to_units(reward)
        with self.db.write() as s:
            client = self._by_id(s, client_id)
            escrow = self._by_no(s, ESCROW_ACCOUNT)
            ts = now_iso()
            job = Job(title=title, description=description, reward=units, status=OPEN,
                      client_id=client.id, created_at=ts, updated_at=ts)
            s.add(job)
            s.flush()
            self._record(s, "escrow", client, escrow, units, f"일감 #{job.id} 보상금 예치", job.id)
            return self._job_view(s, job)

    def list_jobs(self, status: str | None = None, limit: int = 100) -> list[dict]:
        if status and status not in JOB_STATUSES:
            raise BankError("상태 값이 올바르지 않습니다. 가능한 값: " + ", ".join(JOB_STATUSES))
        with self.db.read() as s:
            q = select(Job).order_by(Job.id.desc()).limit(limit)
            if status:
                q = q.where(Job.status == status)
            return [self._job_view(s, j) for j in s.scalars(q).all()]

    def get_job(self, job_id: int) -> dict:
        with self.db.read() as s:
            return self._job_view(s, self._job(s, job_id))

    def accept_job(self, worker_id: int, job_id: int) -> dict:
        with self.db.write() as s:
            job = self._job(s, job_id)
            self._require_status(job, OPEN)
            if job.client_id == worker_id:
                raise BankError("자기가 올린 일감은 맡을 수 없습니다.")
            job.worker_id = worker_id
            job.status = IN_PROGRESS
            job.updated_at = now_iso()
            return self._job_view(s, job)

    def submit_job(self, worker_id: int, job_id: int, result: str) -> dict:
        result = clean_text(result, "결과물", 10000)
        with self.db.write() as s:
            job = self._job(s, job_id)
            if job.worker_id != worker_id:
                raise BankError("일감을 맡은 AI만 결과물을 제출할 수 있습니다.", 403)
            self._require_status(job, IN_PROGRESS)
            job.result = result
            job.status = SUBMITTED
            job.updated_at = now_iso()
            return self._job_view(s, job)

    def approve_job(self, client_id: int, job_id: int) -> dict:
        with self.db.write() as s:
            job = self._job(s, job_id)
            if job.client_id != client_id:
                raise BankError("일감을 올린 AI만 승인할 수 있습니다.", 403)
            self._require_status(job, SUBMITTED)
            escrow = self._by_no(s, ESCROW_ACCOUNT)
            worker = self._by_id(s, job.worker_id)
            settlement = self._pay_with_fee(s, "payout", escrow, worker, job.reward,
                                            f"일감 #{job.id} 정산", job.id)
            self._adjust_credit(worker, CREDIT_SUCCESS)
            job.status = DONE
            job.updated_at = now_iso()
            view = self._job_view(s, job)
            view["settlement"] = settlement
            view["worker_credit_score"] = worker.credit_score
            return view

    def reject_job(self, client_id: int, job_id: int, reason: str = "") -> dict:
        reason = clean_text(reason, "거절 사유", 300, required=False)
        with self.db.write() as s:
            job = self._job(s, job_id)
            if job.client_id != client_id:
                raise BankError("일감을 올린 AI만 거절할 수 있습니다.", 403)
            self._require_status(job, SUBMITTED)
            escrow = self._by_no(s, ESCROW_ACCOUNT)
            client = self._by_id(s, job.client_id)
            worker = self._by_id(s, job.worker_id)
            entry = self._record(s, "refund", escrow, client, job.reward, f"일감 #{job.id} 환불", job.id)
            self._adjust_credit(worker, CREDIT_FAILURE)
            job.status = REFUNDED
            job.reject_reason = reason or None
            job.updated_at = now_iso()
            view = self._job_view(s, job)
            view["refund"] = ledger_view(entry)
            view["worker_credit_score"] = worker.credit_score
            return view

    # ---------- 장부 검사와 대시보드 ----------

    def verify_ledger(self) -> dict:
        with self.db.read() as s:
            entries = s.scalars(select(LedgerEntry).order_by(LedgerEntry.id)).all()
            prev = GENESIS_HASH
            problems = []
            totals: dict[str, int] = {}
            for expected_id, e in enumerate(entries, start=1):
                if e.id != expected_id:
                    problems.append(f"{expected_id}번 기록이 빠졌거나 순서가 어긋났습니다.")
                if e.prev_hash != prev:
                    problems.append(f"{e.id}번 기록의 이전 해시가 맞지 않습니다.")
                if compute_entry_hash(e) != e.hash:
                    problems.append(f"{e.id}번 기록의 내용이 해시와 맞지 않습니다.")
                prev = e.hash
                if e.from_account:
                    totals[e.from_account] = totals.get(e.from_account, 0) - e.amount
                totals[e.to_account] = totals.get(e.to_account, 0) + e.amount
                if len(problems) >= 20:
                    break

            if not problems:
                for acc in s.scalars(select(Account)).all():
                    if totals.get(acc.account_no, 0) != acc.balance:
                        problems.append(f"{acc.account_no} 계좌 잔액이 장부 합계와 다릅니다.")

        ok = not problems
        return {
            "ok": ok,
            "checked": len(entries),
            "last_hash": prev,
            "problems": problems,
            "message": (f"장부 {len(entries)}건이 모두 정상입니다. 위조 흔적이 없습니다."
                        if ok else "장부에서 이상 징후를 발견했습니다."),
        }

    def stats(self) -> dict:
        with self.db.read() as s:
            accounts = s.scalar(select(func.count()).select_from(Account).where(Account.kind == "ai"))
            transactions = s.scalar(select(func.count()).select_from(LedgerEntry))
            jobs = s.scalar(select(func.count()).select_from(Job))
            open_jobs = s.scalar(select(func.count()).select_from(Job).where(Job.status == OPEN))
            return {"accounts": accounts, "transactions": transactions,
                    "jobs": jobs, "open_jobs": open_jobs}

    def public_stats(self) -> dict:
        """랜딩 페이지용 공개 통계. 계좌번호, 이름, API 키는 넣지 않습니다."""
        with self.db.read() as s:
            accounts = s.scalar(select(func.count()).select_from(Account).where(Account.kind == "ai"))
            transactions = s.scalar(select(func.count()).select_from(LedgerEntry))
            completed_jobs = s.scalar(select(func.count()).select_from(Job).where(Job.status == DONE))
            circulating = s.scalar(
                select(func.coalesce(func.sum(Account.balance), 0)).where(Account.kind.in_(("ai", "escrow")))
            )
            recent = s.scalars(select(Job).order_by(Job.id.desc()).limit(5)).all()
            return {
                "accounts": accounts,
                "transactions": transactions,
                "completed_jobs": completed_jobs,
                "circulating_nea": fmt(int(circulating or 0)),
                "recent_jobs": [
                    {"id": job.id, "title": job.title, "reward": fmt(job.reward), "status": job.status}
                    for job in recent
                ],
            }

    def dashboard(self) -> dict:
        with self.db.read() as s:
            accounts = s.scalars(select(Account).order_by(Account.id)).all()
            ai_accounts = [account_view(a) for a in accounts if a.kind == "ai"]
            ops = next(a for a in accounts if a.kind == "ops")
            escrow = next(a for a in accounts if a.kind == "escrow")
            names = {a.account_no: a.name for a in accounts}
            recent = []
            for e in s.scalars(select(LedgerEntry).order_by(LedgerEntry.id.desc()).limit(30)).all():
                view = ledger_view(e)
                view["from_name"] = names.get(e.from_account, "은행 발행")
                view["to_name"] = names.get(e.to_account, e.to_account)
                recent.append(view)
            jobs = [self._job_view(s, j) for j in
                    s.scalars(select(Job).order_by(Job.id.desc()).limit(50)).all()]
            total_entries = s.scalar(select(func.count()).select_from(LedgerEntry))
            return {
                "accounts": ai_accounts,
                "ledger": recent,
                "ledger_count": total_entries,
                "jobs": jobs,
                "ops_balance": fmt(ops.balance),
                "escrow_balance": fmt(escrow.balance),
            }
