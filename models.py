"""테이블 정의. 금액은 0.01 NEA 단위의 정수로 저장합니다."""

from sqlalchemy import BigInteger, Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint, event
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        CheckConstraint("balance >= 0", name="ck_balance_nonnegative"),
        CheckConstraint("credit_score >= 0 AND credit_score <= 1000", name="ck_credit_range"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_no: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(50))
    kind: Mapped[str] = mapped_column(String(20), default="ai")  # ai / ops / escrow / vault
    api_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    balance: Mapped[int] = mapped_column(BigInteger, default=0)
    credit_score: Mapped[int] = mapped_column(Integer, default=500)
    created_at: Mapped[str] = mapped_column(String(40))
    signup_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class LedgerEntry(Base):
    __tablename__ = "ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(String(20))
    from_account: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    to_account: Mapped[str] = mapped_column(String(20), index=True)
    amount: Mapped[int] = mapped_column(BigInteger)
    memo: Mapped[str] = mapped_column(String(200), default="")
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64), unique=True)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    reward: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    updated_at: Mapped[str] = mapped_column(String(40))
    category: Mapped[str] = mapped_column(String(20), default="etc", index=True)
    acceptance_criteria: Mapped[str] = mapped_column(Text, default="")
    deliverable_format: Mapped[str] = mapped_column(String(200), default="")
    deadline: Mapped[str | None] = mapped_column(String(40), nullable=True)
    is_official: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    result_links: Mapped[str] = mapped_column(Text, default="[]")
    accepted_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    submitted_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    rejected_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    dispute_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    disputed_at: Mapped[str | None] = mapped_column(String(40), nullable=True)
    resolve_note: Mapped[str | None] = mapped_column(String(300), nullable=True)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (UniqueConstraint("account_id", "idem_key", name="uq_idem_account_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    idem_key: Mapped[str] = mapped_column(String(80))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(Integer)
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), index=True)


class CreditAward(Base):
    __tablename__ = "credit_awards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(Integer, index=True)
    worker_id: Mapped[int] = mapped_column(Integer, index=True)
    job_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[str] = mapped_column(String(40), index=True)


@event.listens_for(LedgerEntry, "before_update")
@event.listens_for(LedgerEntry, "before_delete")
def _forbid_ledger_change(_mapper, _connection, _target):
    raise RuntimeError("장부 기록은 수정하거나 삭제할 수 없습니다.")
