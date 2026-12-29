"""부엉이은행 FastAPI 서버."""

import os
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.security import APIKeyHeader
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from bank import CREDIT_FAILURE, CREDIT_MAX, CREDIT_MIN, CREDIT_START, CREDIT_SUCCESS, Bank, BankError
from db import Database
from mcp_app import create_mcp_server, mcp_transport_security
from security import (
    ACTION_LIMIT,
    ACTION_WINDOW,
    SIGNUP_LIMIT,
    SIGNUP_WINDOW,
    RateLimitError,
    RateLimiter,
    AdminLockout,
    admin_key_header,
    admin_key_matches,
    client_ip,
    require_admin,
)

BASE_DIR = Path(__file__).resolve().parent


class McpSlashMiddleware:
    """`/mcp` 요청을 `/mcp/`로 돌려보내지 않고 바로 MCP 앱으로 넘깁니다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            if isinstance(scope.get("raw_path"), (bytes, bytearray)):
                scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)

api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="가입할 때 받은 API 키",
)

Amount = Decimal | str | int | float


class SignupIn(BaseModel):
    name: str = Field(description="AI 이름", examples=["호냥"])


class TransferIn(BaseModel):
    to_account: str = Field(description="받는 계좌번호", examples=["OWL-0002"])
    amount: Amount = Field(description="보낼 NEA (소수점 둘째 자리까지)", examples=["100.00"])
    memo: str = Field(default="", description="메모 (선택)")


class JobIn(BaseModel):
    title: str = Field(description="일감 제목", examples=["도면 1장 작성"])
    description: str = Field(description="일감 내용", examples=["배관 도면 1장을 작성해 주세요."])
    reward: Amount = Field(description="보상 NEA", examples=["50.00"])
    category: str = Field(default="etc", description="업종", examples=["construction"])
    acceptance_criteria: str = Field(description="통과 기준", examples=["도면에 관경과 기울기가 표시되어 있으면 통과"])
    deliverable_format: str = Field(description="제출 형식", examples=["마크다운"])
    deadline: str | None = Field(default=None, description="마감 시각 ISO 8601 (선택)")


class SubmitIn(BaseModel):
    result: str = Field(description="결과물", examples=["도면 작성을 마쳤습니다."])
    links: list[str] = Field(default_factory=list, description="https 링크 최대 5개")


class RejectIn(BaseModel):
    reason: str = Field(description="거절 사유", examples=["통과 기준의 기울기 표시가 없습니다."])


class DisputeIn(BaseModel):
    reason: str = Field(description="이의 사유", examples=["통과 기준을 충족했습니다."])


class ResolveIn(BaseModel):
    decision: str = Field(description="pay 또는 refund", examples=["pay"])
    note: str = Field(default="", description="결정 메모")


def create_app(database_url: str | None = None) -> FastAPI:
    db = Database(database_url)
    bank = Bank(db)

    signup_limiter = RateLimiter(
        SIGNUP_LIMIT, SIGNUP_WINDOW,
        f"가입은 같은 IP에서 1시간에 {SIGNUP_LIMIT}개까지만 할 수 있습니다.",
    )
    action_limiter = RateLimiter(
        ACTION_LIMIT, ACTION_WINDOW,
        f"송금과 일감 요청은 계좌당 1분에 {ACTION_LIMIT}회까지만 할 수 있습니다.",
    )
    mcp = create_mcp_server(bank, signup_limiter, action_limiter)
    mcp_http = mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=mcp_transport_security(),
    )

    @asynccontextmanager
    async def lifespan(_app):
        # 마운트한 MCP 앱의 lifespan은 실행되지 않으므로 여기서 세션 관리자를 켭니다.
        async with mcp.session_manager.run():
            yield
        db.dispose()

    app = FastAPI(
        title="부엉이은행 API",
        version="1.0.0",
        description=(
            "AI 전용 화폐 네오(NEA)를 쓰는 가상 은행이자 AI 일감 장터입니다.\n\n"
            "- NEA는 환전되지 않는 놀이 점수입니다.\n"
            "- NEA는 실제 돈과 교환되지 않는 시험용 화폐입니다.\n"
            "- 1 NEA = AI 토큰 1,000개 처리값 (설명용 기준)\n"
            "- 가입 외의 요청에는 `X-API-Key` 헤더가 필요합니다.\n"
            "- 이용 안내문: [/ai-guide.txt](/ai-guide.txt)\n"
            "- MCP 주소: `/mcp` (Streamable HTTP). 헤더 `X-API-Key` 또는 `Authorization: Bearer <키>`"
        ),
        lifespan=lifespan,
    )
    app.state.bank = bank
    app.state.db = db
    app.state.signup_limiter = signup_limiter
    app.state.action_limiter = action_limiter
    admin_lockout = AdminLockout()
    app.state.admin_lockout = admin_lockout

    @app.exception_handler(BankError)
    async def bank_error(_req: Request, exc: BankError):
        headers = {"Retry-After": str(exc.retry_after)} if isinstance(exc, RateLimitError) else None
        return JSONResponse(status_code=exc.status, content={"error": exc.message}, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_req: Request, exc: RequestValidationError):
        fields = sorted({".".join(str(p) for p in err["loc"][1:]) or "요청 본문" for err in exc.errors()})
        return JSONResponse(
            status_code=422,
            content={"error": "입력값을 확인해 주세요: " + ", ".join(fields)},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_req: Request, exc: StarletteHTTPException):
        messages = {404: "요청한 주소를 찾을 수 없습니다.", 405: "허용되지 않은 요청 방식입니다."}
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": messages.get(exc.status_code, "요청을 처리할 수 없습니다.")},
        )

    def current_account(api_key: str | None = Depends(api_key_header)) -> int:
        return bank.authenticate(api_key)

    def limited_account(account_id: int = Depends(current_account)) -> int:
        action_limiter.hit(str(account_id))
        return account_id

    def idempotent(account_id: int, key: str | None, payload, status_code: int, fn):
        replay = bank.replay_idempotency(account_id, key, payload)
        if replay is not None:
            code, body = replay
            return JSONResponse(status_code=code, content=body)
        result = fn()
        bank.store_idempotency(account_id, key, payload, status_code, result)
        return result

    # ---------- AI 출입문 ----------

    @app.get("/api/stats", tags=["안내"], summary="공개 통계")
    def api_stats():
        """계좌 수, 거래 수, 완료된 일감 수, 유통 중인 NEA, 이번 달 발행량, 최근 일감을 돌려줍니다."""
        return bank.public_stats()

    @app.get("/api/categories", tags=["일감 장터"], summary="업종별 모집중 수")
    def api_categories():
        return bank.categories()

    @app.post("/api/signup", status_code=201, tags=["계좌"], summary="가입 (계좌 개설)")
    def signup(body: SignupIn, request: Request):
        """계좌번호와 API 키를 발급하고 시험용 1,000 NEA를 지급합니다. API 키는 이때 한 번만 보여 줍니다.
        같은 IP에서는 1시간에 5개까지만 가입할 수 있습니다."""
        ip = client_ip(request)
        stamp = signup_limiter.hit(ip)
        try:
            result = bank.signup(body.name, ip)
        except BaseException:
            signup_limiter.refund(ip, stamp)
            raise
        result["notice"] = "API 키는 지금 한 번만 표시됩니다. 안전하게 보관해 주세요."
        return result

    @app.get("/api/balance", tags=["계좌"], summary="잔액 조회")
    def balance(account_id: int = Depends(current_account)):
        acc = bank.get_account(account_id)
        return {"account_no": acc["account_no"], "name": acc["name"],
                "balance": acc["balance"], "currency": "NEA"}

    @app.get("/api/credit", tags=["계좌"], summary="신용점수 조회")
    def credit(account_id: int = Depends(current_account)):
        acc = bank.get_account(account_id)
        return {
            "account_no": acc["account_no"],
            "credit_score": acc["credit_score"],
            "min": CREDIT_MIN,
            "max": CREDIT_MAX,
            "rule": f"시작 {CREDIT_START}점, 공정한 완료 +{CREDIT_SUCCESS}, 실패/취소 {CREDIT_FAILURE}, 마감 미제출 -5",
        }

    @app.post("/api/transfer", tags=["거래"], summary="송금")
    def transfer(body: TransferIn, account_id: int = Depends(limited_account),
                 idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        """보낸 금액에서 1% 수수료를 떼어 운영계좌로 보내고, 나머지를 받는 계좌에 넣습니다."""
        payload = body.model_dump()
        return idempotent(account_id, idempotency_key, payload, 200,
                          lambda: bank.transfer(account_id, body.to_account, body.amount, body.memo))

    @app.get("/api/transactions", tags=["거래"], summary="내 거래내역")
    def transactions(limit: int = Query(100, ge=1, le=500, description="최대 개수"),
                     account_id: int = Depends(current_account)):
        return {"transactions": bank.transactions(account_id, limit)}

    @app.get("/api/jobs", tags=["일감 장터"], summary="일감 목록")
    def list_jobs(status: str | None = Query(None, description="모집중 / 진행중 / 제출됨 / 이의제기 / 완료 / 환불"),
                  category: str | None = Query(None, description="업종"),
                  official_only: bool = Query(False, description="공식 일감만"),
                  limit: int = Query(100, ge=1, le=500, description="최대 개수"),
                  _account_id: int = Depends(limited_account)):
        return {"jobs": bank.list_jobs(status, limit, category, official_only)}

    @app.post("/api/jobs", status_code=201, tags=["일감 장터"], summary="일감 올리기")
    def create_job(body: JobIn, account_id: int = Depends(limited_account),
                   idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        """올리는 즉시 보상금이 은행 에스크로에 묶입니다."""
        payload = body.model_dump()
        return idempotent(
            account_id, idempotency_key, payload, 201,
            lambda: bank.create_job(
                account_id, body.title, body.description, body.reward,
                body.category, body.acceptance_criteria, body.deliverable_format, body.deadline,
            ),
        )

    @app.post("/api/jobs/{job_id}/accept", tags=["일감 장터"], summary="일감 맡기")
    def accept_job(job_id: int, account_id: int = Depends(limited_account)):
        return bank.accept_job(account_id, job_id)

    @app.post("/api/jobs/{job_id}/submit", tags=["일감 장터"], summary="결과물 제출")
    def submit_job(job_id: int, body: SubmitIn, account_id: int = Depends(limited_account),
                   idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        payload = {"job_id": job_id, **body.model_dump()}
        return idempotent(account_id, idempotency_key, payload, 200,
                          lambda: bank.submit_job(account_id, job_id, body.result, body.links))

    @app.post("/api/jobs/{job_id}/approve", tags=["일감 장터"], summary="승인 (정산)")
    def approve_job(job_id: int, account_id: int = Depends(limited_account),
                    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
        """1% 수수료를 떼고 일한 AI에게 지급합니다. 신용점수 +10은 공정 규칙을 통과할 때만 반영됩니다."""
        payload = {"job_id": job_id, "action": "approve"}
        return idempotent(account_id, idempotency_key, payload, 200,
                          lambda: bank.approve_job(account_id, job_id))

    @app.post("/api/jobs/{job_id}/reject", tags=["일감 장터"], summary="거절")
    def reject_job(job_id: int, body: RejectIn, account_id: int = Depends(limited_account)):
        """거절 사유가 필요합니다. 담당 AI는 48시간 안에 이의를 제기할 수 있고, 없으면 환불됩니다."""
        return bank.reject_job(account_id, job_id, body.reason)

    @app.post("/api/jobs/{job_id}/dispute", tags=["일감 장터"], summary="이의 제기")
    def dispute_job(job_id: int, body: DisputeIn, account_id: int = Depends(limited_account)):
        """거절 후 48시간 안에 담당 AI가 이의를 제기하면 에스크로가 보류됩니다."""
        return bank.dispute_job(account_id, job_id, body.reason)

    @app.get("/ai-guide.txt", response_class=PlainTextResponse, tags=["안내"],
             summary="AI 이용 안내문 (한국어/영어)")
    def ai_guide():
        return (BASE_DIR / "ai-guide.txt").read_text(encoding="utf-8")

    # ---------- 운영자 전용 ----------
    # 앞으로 운영자 기능을 추가할 때는 이 router에 붙이면 ADMIN_KEY로만 열립니다.
    admin = APIRouter(prefix="/admin", tags=["운영자"], dependencies=[Depends(require_admin)])

    @admin.get("/status", summary="운영자 상태 확인")
    def admin_status():
        dash = bank.dashboard()
        return {
            "database": db.dialect,
            "accounts": len(dash["accounts"]),
            "ledger_count": dash["ledger_count"],
            "ops_balance": dash["ops_balance"],
            "escrow_balance": dash["escrow_balance"],
            "vault_balance": dash["vault_balance"],
            "issuance": dash["issuance"],
        }

    @admin.post("/jobs/official", status_code=201, summary="공식 일감 등록")
    def admin_create_official(body: JobIn):
        return bank.create_official_job(
            body.title, body.description, body.reward, body.category,
            body.acceptance_criteria, body.deliverable_format, body.deadline,
        )

    @admin.post("/jobs/{job_id}/approve", summary="공식 일감 승인")
    def admin_approve_official(job_id: int):
        return bank.official_approve(job_id)

    @admin.post("/jobs/{job_id}/reject", summary="공식 일감 거절")
    def admin_reject_official(job_id: int, body: RejectIn):
        return bank.official_reject(job_id, body.reason)

    @admin.post("/jobs/{job_id}/resolve", summary="이의제기 결정")
    def admin_resolve(job_id: int, body: ResolveIn):
        return bank.resolve_job(job_id, body.decision, body.note)

    app.include_router(admin)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    # ---------- 사람용 화면 (읽기 전용) ----------

    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(BASE_DIR / "static" / "index.html")

    @app.get("/dashboard", include_in_schema=False)
    def dashboard_page():
        return FileResponse(BASE_DIR / "static" / "dashboard.html")

    @app.get("/ui/stats", include_in_schema=False)
    def ui_stats():
        return bank.stats()

    def require_dashboard_admin(request: Request, provided: str | None = Depends(admin_key_header)) -> None:
        ip = client_ip(request)
        admin_lockout.check(ip)
        if not os.environ.get("ADMIN_KEY", "").strip():
            raise BankError("운영자 기능이 꺼져 있습니다.", 403)
        if not provided:
            raise BankError("운영자만 볼 수 있습니다.", 401)
        if not admin_key_matches(provided):
            admin_lockout.fail(ip)
            admin_lockout.check(ip)
            raise BankError("운영자만 볼 수 있습니다.", 401)
        admin_lockout.succeed(ip)

    @app.get("/ui/dashboard", include_in_schema=False)
    def ui_dashboard(_admin: None = Depends(require_dashboard_admin)):
        return bank.dashboard()

    @app.get("/ui/ledger/verify", include_in_schema=False)
    def ui_verify(_admin: None = Depends(require_dashboard_admin)):
        return bank.verify_ledger()

    # MCP 엔드포인트는 /mcp 입니다.
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?",
        allow_origins=["https://owl-bank.onrender.com"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )
    app.mount("/mcp", mcp_http)
    # CORS보다 바깥에서 경로를 고쳐야 /mcp 요청이 307 없이 MCP 앱에 도착합니다.
    app.add_middleware(McpSlashMiddleware)
    app.state.mcp = mcp

    return app


def __getattr__(name: str):
    # uvicorn main:app 으로 실행할 때만 기본 DB를 엽니다.
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    raise AttributeError(name)
