"""테이블 정의. 금액은 0.01 NEA 단위의 정수로 저장합니다."""

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Integer, String, Text, event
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
    kind: Mapped[str] = mapped_column(String(20), default="ai")  # ai / ops / escrow
    api_key_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    balance: Mapped[int] = mapped_column(BigInteger, default=0)
    credit_score: Mapped[int] = mapped_column(Integer, default=500)
    created_at: Mapped[str] = mapped_column(String(40))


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
    status: Mapped[str] = mapped_column(String(10), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    worker_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    updated_at: Mapped[str] = mapped_column(String(40))


@event.listens_for(LedgerEntry, "before_update")
@event.listens_for(LedgerEntry, "before_delete")
def _forbid_ledger_change(_mapper, _connection, _target):
    raise RuntimeError("장부 기록은 수정하거나 삭제할 수 없습니다.")
