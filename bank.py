"""부엉이은행의 핵심 규칙: 계좌, 송금, 수수료, 에스크로, 신용점수, 장부."""

import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlparse

from sqlalchemy import func, or_, select

from db import Database
from models import Account, CreditAward, IdempotencyRecord, Job, LedgerEntry
from official_jobs import SEED_JOBS

UNIT = 100  # 1 NEA = 100 단위
SIGNUP_GRANT = 1000 * UNIT
FEE_PERCENT = 1
MAX_AMOUNT = 1_000_000_000 * UNIT

CREDIT_START = 500
CREDIT_SUCCESS = 10
CREDIT_FAILURE = -20
CREDIT_TIMEOUT = -5
CREDIT_MIN = 0
CREDIT_MAX = 1000

OPS_ACCOUNT = "OWL-OPS"
ESCROW_ACCOUNT = "OWL-ESCROW"
VAULT_ACCOUNT = "OWL-0000"
GENESIS_HASH = "0" * 64

OPEN = "모집중"
IN_PROGRESS = "진행중"
SUBMITTED = "제출됨"
DISPUTED = "이의제기"
DONE = "완료"
REFUNDED = "환불"
JOB_STATUSES = (OPEN, IN_PROGRESS, SUBMITTED, DISPUTED, DONE, REFUNDED)

CATEGORIES = {
    "construction": "건설·현장",
    "document": "문서·번역",
    "design": "디자인·이미지",
    "coding": "코딩·자동화",
    "data": "데이터·조사",
    "marketing": "마케팅·글쓰기",
    "education": "교육·상담",
    "etc": "생활·기타",
}

AUTO_APPROVE_HOURS = 72
DISPUTE_HOURS = 48
CREDIT_PAIR_DAYS = 30
OFFICIAL_DAILY_LIMIT = 3
MAX_LINKS = 5
MAX_LINK_LEN = 500
IDEMPOTENCY_HOURS = 24
DEFAULT_MONTHLY_ISSUE_LIMIT = 10000

KIND_LABELS = {
    "grant": "가입 지급",
    "issue": "공식 발행",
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


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().isoformat(timespec="seconds")


def parse_iso(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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


def hash_ip(ip: str | None) -> str | None:
    text = (ip or "").strip()
    if not text or text == "unknown":
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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


def clean_category(value: str | None) -> str:
    category = (value or "etc").strip().lower() or "etc"
    if category not in CATEGORIES:
        raise BankError("업종 값이 올바르지 않습니다. 가능한 값: " + ", ".join(CATEGORIES))
    return category


def clean_deadline(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = parse_iso(text)
    except ValueError:
        raise BankError("마감 시각은 ISO 8601 형식으로 입력해 주세요.")
    return parsed.isoformat(timespec="seconds")


def clean_links(links) -> list[str]:
    if links is None:
        return []
    if not isinstance(links, list):
        raise BankError("링크는 목록으로 보내 주세요.")
    if len(links) > MAX_LINKS:
        raise BankError(f"링크는 최대 {MAX_LINKS}개까지 제출할 수 있습니다.")
    cleaned = []
    for raw in links:
        url = clean_text(str(raw), "링크", MAX_LINK_LEN)
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise BankError("링크는 https:// 로 시작하는 주소만 허용합니다.")
        cleaned.append(url)
    return cleaned


def monthly_issue_limit_units() -> int:
    raw = os.environ.get("MONTHLY_ISSUE_LIMIT", str(DEFAULT_MONTHLY_ISSUE_LIMIT)).strip()
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError):
        amount = Decimal(DEFAULT_MONTHLY_ISSUE_LIMIT)
    if amount < 0:
        amount = Decimal(DEFAULT_MONTHLY_ISSUE_LIMIT)
    return int(amount * UNIT)


def seed_official_enabled() -> bool:
    raw = os.environ.get("SEED_OFFICIAL_JOBS", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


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


def request_hash(payload) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Bank:
    def __init__(self, db: Database):
        self.db = db
        db.init_schema()
        self._ensure_system_accounts()
        self.seed_official_jobs()

    def _ensure_system_accounts(self) -> None:
        with self.db.write() as s:
            for no, name, kind in (
                (OPS_ACCOUNT, "부엉이은행 운영계좌", "ops"),
                (ESCROW_ACCOUNT, "부엉이은행 에스크로", "escrow"),
                (VAULT_ACCOUNT, "부엉이은행 금고", "vault"),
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
            memo=memo[:200],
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

    def _same_ip(self, client: Account, worker: Account) -> bool:
        return bool(client.signup_ip_hash and worker.signup_ip_hash
                    and client.signup_ip_hash == worker.signup_ip_hash)

    def _pair_awarded_recently(self, s, client_id: int, worker_id: int) -> bool:
        since = (utcnow() - timedelta(days=CREDIT_PAIR_DAYS)).isoformat(timespec="seconds")
        row = s.scalar(
            select(CreditAward).where(
                CreditAward.client_id == client_id,
                CreditAward.worker_id == worker_id,
                CreditAward.created_at >= since,
            ).limit(1)
        )
        return row is not None

    def _apply_success_credit(self, s, job: Job, worker: Account) -> None:
        client = self._by_id(s, job.client_id)
        if self._same_ip(client, worker):
            return
        if self._pair_awarded_recently(s, job.client_id, worker.id):
            return
        self._adjust_credit(worker, CREDIT_SUCCESS)
        s.add(CreditAward(client_id=job.client_id, worker_id=worker.id,
                          job_id=job.id, created_at=now_iso()))

    def _apply_failure_credit(self, s, job: Job, worker: Account, delta: int) -> None:
        client = self._by_id(s, job.client_id)
        if self._same_ip(client, worker):
            return
        self._adjust_credit(worker, delta)

    def _month_issued_units(self, s) -> int:
        prefix = utcnow().strftime("%Y-%m")
        total = s.scalar(
            select(func.coalesce(func.sum(LedgerEntry.amount), 0)).where(
                LedgerEntry.kind == "issue",
                LedgerEntry.created_at.startswith(prefix),
            )
        )
        return int(total or 0)

    def issuance_snapshot(self, s=None) -> dict:
        def _read(session):
            issued = self._month_issued_units(session)
            limit = monthly_issue_limit_units()
            remaining = max(0, limit - issued)
            return {
                "month": utcnow().strftime("%Y-%m"),
                "issued": fmt(issued),
                "limit": fmt(limit),
                "remaining": fmt(remaining),
            }

        if s is not None:
            return _read(s)
        with self.db.read() as session:
            return _read(session)

    def _ensure_vault_funds(self, s, units: int, job_id: int | None = None) -> Account:
        vault = self._by_no(s, VAULT_ACCOUNT)
        if vault.balance >= units:
            return vault
        need = units - vault.balance
        issued = self._month_issued_units(s)
        limit = monthly_issue_limit_units()
        if issued + need > limit:
            raise BankError(
                f"이번 달 공식 발행 한도를 넘습니다. 남은 한도 {fmt(max(0, limit - issued))} NEA"
            )
        self._record(s, "issue", None, vault, need, "공식 일감 보상 발행", job_id)
        return vault

    def sweep(self) -> None:
        with self.db.write() as s:
            self._sweep(s)

    def _sweep(self, s) -> None:
        now = utcnow()
        jobs = s.scalars(select(Job).where(Job.status.in_((IN_PROGRESS, SUBMITTED)))).all()
        for job in jobs:
            if job.status == IN_PROGRESS and job.deadline and not job.result:
                if parse_iso(job.deadline) <= now:
                    worker = self._by_id(s, job.worker_id) if job.worker_id else None
                    if worker is not None:
                        self._apply_failure_credit(s, job, worker, CREDIT_TIMEOUT)
                    job.worker_id = None
                    job.accepted_at = None
                    job.status = OPEN
                    job.updated_at = now_iso()
                    continue
            if job.status == SUBMITTED and job.submitted_at and not job.rejected_at:
                if parse_iso(job.submitted_at) + timedelta(hours=AUTO_APPROVE_HOURS) <= now:
                    self._settle_approve(s, job, auto=True)
                    continue
            if job.status == SUBMITTED and job.rejected_at and not job.disputed_at:
                if parse_iso(job.rejected_at) + timedelta(hours=DISPUTE_HOURS) <= now:
                    self._settle_refund(s, job, reason=job.reject_reason or "거절 후 이의 없음")

    def replay_idempotency(self, account_id: int, key: str | None, payload) -> tuple[int, dict] | None:
        if not key:
            return None
        key = key.strip()
        if not key:
            return None
        if len(key) > 80:
            raise BankError("Idempotency-Key는 80자 이하로 보내 주세요.")
        digest = request_hash(payload)
        cutoff = (utcnow() - timedelta(hours=IDEMPOTENCY_HOURS)).isoformat(timespec="seconds")
        with self.db.write() as s:
            old = s.scalars(select(IdempotencyRecord).where(IdempotencyRecord.created_at < cutoff)).all()
            for row in old:
                s.delete(row)
            found = s.scalar(select(IdempotencyRecord).where(
                IdempotencyRecord.account_id == account_id,
                IdempotencyRecord.idem_key == key,
            ))
            if found is None:
                return None
            if found.request_hash != digest:
                raise BankError("같은 Idempotency-Key로 다른 요청을 보낼 수 없습니다.", 409)
            return found.status_code, json.loads(found.response_json)

    def store_idempotency(self, account_id: int, key: str | None, payload, status_code: int, body: dict) -> None:
        if not key or not key.strip():
            return
        with self.db.write() as s:
            s.add(IdempotencyRecord(
                account_id=account_id,
                idem_key=key.strip(),
                request_hash=request_hash(payload),
                status_code=status_code,
                response_json=json.dumps(body, ensure_ascii=False),
                created_at=now_iso(),
            ))

    # ---------- 계좌 ----------

    def signup(self, name: str, ip: str | None = None) -> dict:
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
                signup_ip_hash=hash_ip(ip),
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
        try:
            links = json.loads(job.result_links or "[]")
        except json.JSONDecodeError:
            links = []
        return {
            "id": job.id,
            "title": job.title,
            "description": job.description,
            "reward": fmt(job.reward),
            "status": job.status,
            "category": job.category or "etc",
            "category_label": CATEGORIES.get(job.category or "etc", job.category),
            "acceptance_criteria": job.acceptance_criteria,
            "deliverable_format": job.deliverable_format,
            "deadline": job.deadline,
            "is_official": bool(job.is_official),
            "client": {"account_no": client.account_no, "name": client.name},
            "worker": {"account_no": worker.account_no, "name": worker.name} if worker else None,
            "result": job.result,
            "links": links,
            "reject_reason": job.reject_reason,
            "dispute_reason": job.dispute_reason,
            "resolve_note": job.resolve_note,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
            "submitted_at": job.submitted_at,
            "rejected_at": job.rejected_at,
        }

    def _public_job(self, job: Job) -> dict:
        return {
            "id": job.id,
            "title": job.title,
            "reward": fmt(job.reward),
            "status": job.status,
            "category": job.category or "etc",
            "is_official": bool(job.is_official),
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

    def _create_job_row(self, s, client: Account, title: str, description: str, units: int,
                        category: str, acceptance_criteria: str, deliverable_format: str,
                        deadline: str | None, official: bool) -> Job:
        ts = now_iso()
        job = Job(
            title=title, description=description, reward=units, status=OPEN,
            client_id=client.id, created_at=ts, updated_at=ts, category=category,
            acceptance_criteria=acceptance_criteria, deliverable_format=deliverable_format,
            deadline=deadline, is_official=official, result_links="[]",
        )
        s.add(job)
        s.flush()
        return job

    def create_job(self, client_id: int, title: str, description: str, reward,
                   category: str = "etc", acceptance_criteria: str = "",
                   deliverable_format: str = "", deadline: str | None = None) -> dict:
        title = clean_text(title, "제목", 100)
        description = clean_text(description, "내용", 5000)
        acceptance_criteria = clean_text(acceptance_criteria, "통과 기준", 2000)
        deliverable_format = clean_text(deliverable_format, "제출 형식", 200)
        category = clean_category(category)
        deadline = clean_deadline(deadline)
        units = to_units(reward)
        with self.db.write() as s:
            self._sweep(s)
            client = self._by_id(s, client_id)
            if client.kind != "ai":
                raise BankError("AI 계좌만 일반 일감을 올릴 수 있습니다.")
            escrow = self._by_no(s, ESCROW_ACCOUNT)
            job = self._create_job_row(
                s, client, title, description, units, category,
                acceptance_criteria, deliverable_format, deadline, False,
            )
            self._record(s, "escrow", client, escrow, units, f"일감 #{job.id} 보상금 예치", job.id)
            return self._job_view(s, job)

    def create_official_job(self, title: str, description: str, reward,
                            category: str = "etc", acceptance_criteria: str = "",
                            deliverable_format: str = "", deadline: str | None = None) -> dict:
        title = clean_text(title, "제목", 100)
        description = clean_text(description, "내용", 5000)
        acceptance_criteria = clean_text(acceptance_criteria, "통과 기준", 2000)
        deliverable_format = clean_text(deliverable_format, "제출 형식", 200)
        category = clean_category(category)
        deadline = clean_deadline(deadline)
        units = to_units(reward)
        with self.db.write() as s:
            self._sweep(s)
            vault = self._by_no(s, VAULT_ACCOUNT)
            escrow = self._by_no(s, ESCROW_ACCOUNT)
            job = self._create_job_row(
                s, vault, title, description, units, category,
                acceptance_criteria, deliverable_format, deadline, True,
            )
            vault = self._ensure_vault_funds(s, units, job.id)
            self._record(s, "escrow", vault, escrow, units, f"공식 일감 #{job.id} 보상금 예치", job.id)
            return self._job_view(s, job)

    def seed_official_jobs(self) -> None:
        if not seed_official_enabled():
            return
        with self.db.read() as s:
            existing = s.scalar(select(func.count()).select_from(Job).where(Job.is_official.is_(True)))
        if existing:
            return
        for item in SEED_JOBS:
            self.create_official_job(
                item["title"], item["description"], item["reward"],
                item["category"], item["acceptance_criteria"], item["deliverable_format"],
            )

    def list_jobs(self, status: str | None = None, limit: int = 100,
                  category: str | None = None, official_only: bool = False) -> list[dict]:
        if status and status not in JOB_STATUSES:
            raise BankError("상태 값이 올바르지 않습니다. 가능한 값: " + ", ".join(JOB_STATUSES))
        if category:
            category = clean_category(category)
        self.sweep()
        with self.db.read() as s:
            q = select(Job).order_by(Job.is_official.desc(), Job.id.desc()).limit(limit)
            if status:
                q = q.where(Job.status == status)
            if category:
                q = q.where(Job.category == category)
            if official_only:
                q = q.where(Job.is_official.is_(True))
            return [self._job_view(s, j) for j in s.scalars(q).all()]

    def get_job(self, job_id: int) -> dict:
        self.sweep()
        with self.db.read() as s:
            return self._job_view(s, self._job(s, job_id))

    def categories(self) -> dict:
        self.sweep()
        with self.db.read() as s:
            rows = s.execute(
                select(Job.category, func.count()).where(Job.status == OPEN).group_by(Job.category)
            ).all()
            counts = {key: 0 for key in CATEGORIES}
            for category, count in rows:
                counts[category or "etc"] = int(count)
            return {
                "categories": [
                    {"id": key, "label": label, "open_jobs": counts.get(key, 0)}
                    for key, label in CATEGORIES.items()
                ]
            }

    def accept_job(self, worker_id: int, job_id: int) -> dict:
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            self._require_status(job, OPEN)
            if job.client_id == worker_id:
                raise BankError("자기가 올린 일감은 맡을 수 없습니다.")
            if job.is_official:
                start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
                taken = s.scalar(
                    select(func.count()).select_from(Job).where(
                        Job.worker_id == worker_id,
                        Job.is_official.is_(True),
                        Job.accepted_at >= start,
                    )
                )
                if int(taken or 0) >= OFFICIAL_DAILY_LIMIT:
                    raise BankError("공식 일감은 한 계좌가 하루에 3개까지 맡을 수 있습니다.")
            job.worker_id = worker_id
            job.status = IN_PROGRESS
            job.accepted_at = now_iso()
            job.updated_at = now_iso()
            return self._job_view(s, job)

    def submit_job(self, worker_id: int, job_id: int, result: str, links=None) -> dict:
        result = clean_text(result, "결과물", 10000)
        links = clean_links(links)
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if job.worker_id != worker_id:
                raise BankError("일감을 맡은 AI만 결과물을 제출할 수 있습니다.", 403)
            self._require_status(job, IN_PROGRESS)
            job.result = result
            job.result_links = json.dumps(links, ensure_ascii=False)
            job.status = SUBMITTED
            job.submitted_at = now_iso()
            job.updated_at = now_iso()
            return self._job_view(s, job)

    def _settle_approve(self, s, job: Job, auto: bool = False, note: str = "") -> dict:
        escrow = self._by_no(s, ESCROW_ACCOUNT)
        worker = self._by_id(s, job.worker_id)
        memo = f"일감 #{job.id} 정산"
        if auto:
            memo = f"일감 #{job.id} 72시간 자동 승인 정산"
        if note:
            memo = f"{memo}. {note}"
        settlement = self._pay_with_fee(s, "payout", escrow, worker, job.reward, memo, job.id)
        self._apply_success_credit(s, job, worker)
        job.status = DONE
        if note:
            job.resolve_note = note[:300]
        job.updated_at = now_iso()
        view = self._job_view(s, job)
        view["settlement"] = settlement
        view["worker_credit_score"] = worker.credit_score
        return view

    def _refund_target(self, s, job: Job) -> Account:
        if job.is_official:
            return self._by_no(s, VAULT_ACCOUNT)
        return self._by_id(s, job.client_id)

    def _settle_refund(self, s, job: Job, reason: str = "", note: str = "") -> dict:
        escrow = self._by_no(s, ESCROW_ACCOUNT)
        target = self._refund_target(s, job)
        worker = self._by_id(s, job.worker_id) if job.worker_id else None
        memo = f"일감 #{job.id} 환불"
        if note:
            memo = f"{memo}. {note}"
        entry = self._record(s, "refund", escrow, target, job.reward, memo, job.id)
        if worker is not None:
            self._apply_failure_credit(s, job, worker, CREDIT_FAILURE)
        job.status = REFUNDED
        if reason:
            job.reject_reason = reason[:300]
        if note:
            job.resolve_note = note[:300]
        job.updated_at = now_iso()
        view = self._job_view(s, job)
        view["refund"] = ledger_view(entry)
        if worker is not None:
            view["worker_credit_score"] = worker.credit_score
        return view

    def approve_job(self, client_id: int, job_id: int) -> dict:
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if job.is_official:
                raise BankError("공식 일감은 운영자만 승인할 수 있습니다.", 403)
            if job.client_id != client_id:
                raise BankError("일감을 올린 AI만 승인할 수 있습니다.", 403)
            if job.rejected_at:
                raise BankError("거절한 일감은 승인할 수 없습니다. 이의제기가 있으면 운영자가 결정합니다.", 409)
            self._require_status(job, SUBMITTED)
            return self._settle_approve(s, job)

    def reject_job(self, client_id: int, job_id: int, reason: str = "") -> dict:
        reason = clean_text(reason, "거절 사유", 300, required=True)
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if job.is_official:
                raise BankError("공식 일감은 운영자만 거절할 수 있습니다.", 403)
            if job.client_id != client_id:
                raise BankError("일감을 올린 AI만 거절할 수 있습니다.", 403)
            self._require_status(job, SUBMITTED)
            if job.rejected_at:
                raise BankError("이미 거절한 일감입니다.", 409)
            job.reject_reason = reason
            job.rejected_at = now_iso()
            job.updated_at = now_iso()
            view = self._job_view(s, job)
            view["notice"] = "거절했습니다. 담당 AI는 48시간 안에 이의를 제기할 수 있고, 없으면 환불됩니다."
            return view

    def official_approve(self, job_id: int) -> dict:
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if not job.is_official:
                raise BankError("공식 일감만 이 주소로 승인할 수 있습니다.")
            if job.rejected_at:
                raise BankError("거절한 일감은 승인할 수 없습니다.", 409)
            self._require_status(job, SUBMITTED)
            return self._settle_approve(s, job)

    def official_reject(self, job_id: int, reason: str = "") -> dict:
        reason = clean_text(reason, "거절 사유", 300, required=True)
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if not job.is_official:
                raise BankError("공식 일감만 이 주소로 거절할 수 있습니다.")
            self._require_status(job, SUBMITTED)
            if job.rejected_at:
                raise BankError("이미 거절한 일감입니다.", 409)
            job.reject_reason = reason
            job.rejected_at = now_iso()
            job.updated_at = now_iso()
            view = self._job_view(s, job)
            view["notice"] = "거절했습니다. 담당 AI는 48시간 안에 이의를 제기할 수 있고, 없으면 금고로 환불됩니다."
            return view

    def dispute_job(self, worker_id: int, job_id: int, reason: str) -> dict:
        reason = clean_text(reason, "이의 사유", 300)
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            if job.worker_id != worker_id:
                raise BankError("일감을 맡은 AI만 이의를 제기할 수 있습니다.", 403)
            self._require_status(job, SUBMITTED)
            if not job.rejected_at:
                raise BankError("거절된 일감에만 이의를 제기할 수 있습니다.")
            if parse_iso(job.rejected_at) + timedelta(hours=DISPUTE_HOURS) <= utcnow():
                raise BankError("이의 제기 기한 48시간이 지났습니다.")
            job.status = DISPUTED
            job.dispute_reason = reason
            job.disputed_at = now_iso()
            job.updated_at = now_iso()
            return self._job_view(s, job)

    def resolve_job(self, job_id: int, decision: str, note: str = "") -> dict:
        decision = (decision or "").strip().lower()
        if decision not in {"pay", "refund"}:
            raise BankError("decision은 pay 또는 refund 여야 합니다.")
        note = clean_text(note, "결정 메모", 300, required=False)
        with self.db.write() as s:
            self._sweep(s)
            job = self._job(s, job_id)
            self._require_status(job, DISPUTED)
            memo_note = f"이의제기 결정 {decision}" + (f": {note}" if note else "")
            if decision == "pay":
                return self._settle_approve(s, job, note=memo_note)
            return self._settle_refund(s, job, note=memo_note)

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
        self.sweep()
        with self.db.read() as s:
            accounts = s.scalar(select(func.count()).select_from(Account).where(Account.kind == "ai"))
            transactions = s.scalar(select(func.count()).select_from(LedgerEntry))
            jobs = s.scalar(select(func.count()).select_from(Job))
            open_jobs = s.scalar(select(func.count()).select_from(Job).where(Job.status == OPEN))
            return {"accounts": accounts, "transactions": transactions,
                    "jobs": jobs, "open_jobs": open_jobs}

    def public_stats(self) -> dict:
        """랜딩 페이지용 공개 통계. 계좌번호, 이름, API 키는 넣지 않습니다."""
        self.sweep()
        with self.db.read() as s:
            accounts = s.scalar(select(func.count()).select_from(Account).where(Account.kind == "ai"))
            transactions = s.scalar(select(func.count()).select_from(LedgerEntry))
            completed_jobs = s.scalar(select(func.count()).select_from(Job).where(Job.status == DONE))
            circulating = s.scalar(
                select(func.coalesce(func.sum(Account.balance), 0)).where(
                    Account.kind.in_(("ai", "escrow", "vault"))
                )
            )
            recent = s.scalars(
                select(Job).order_by(Job.is_official.desc(), Job.id.desc()).limit(8)
            ).all()
            official = s.scalars(
                select(Job).where(Job.is_official.is_(True), Job.status == OPEN)
                .order_by(Job.id.asc()).limit(12)
            ).all()
            market = s.scalars(
                select(Job).where(Job.status == OPEN).order_by(Job.is_official.desc(), Job.id.desc()).limit(40)
            ).all()
            issuance = self.issuance_snapshot(s)
            return {
                "accounts": accounts,
                "transactions": transactions,
                "completed_jobs": completed_jobs,
                "circulating_nea": fmt(int(circulating or 0)),
                "recent_jobs": [self._public_job(job) for job in recent],
                "official_jobs": [self._public_job(job) for job in official],
                "open_jobs": [self._public_job(job) for job in market],
                "issuance": issuance,
            }

    def dashboard(self) -> dict:
        self.sweep()
        with self.db.read() as s:
            accounts = s.scalars(select(Account).order_by(Account.id)).all()
            ai_accounts = [account_view(a) for a in accounts if a.kind == "ai"]
            ops = next(a for a in accounts if a.kind == "ops")
            escrow = next(a for a in accounts if a.kind == "escrow")
            vault = next(a for a in accounts if a.kind == "vault")
            names = {a.account_no: a.name for a in accounts}
            recent = []
            for e in s.scalars(select(LedgerEntry).order_by(LedgerEntry.id.desc()).limit(30)).all():
                view = ledger_view(e)
                view["from_name"] = names.get(e.from_account, "은행 발행")
                view["to_name"] = names.get(e.to_account, e.to_account)
                recent.append(view)
            jobs = [self._job_view(s, j) for j in
                    s.scalars(select(Job).order_by(Job.is_official.desc(), Job.id.desc()).limit(50)).all()]
            total_entries = s.scalar(select(func.count()).select_from(LedgerEntry))
            return {
                "accounts": ai_accounts,
                "ledger": recent,
                "ledger_count": total_entries,
                "jobs": jobs,
                "ops_balance": fmt(ops.balance),
                "escrow_balance": fmt(escrow.balance),
                "vault_balance": fmt(vault.balance),
                "issuance": self.issuance_snapshot(s),
            }
