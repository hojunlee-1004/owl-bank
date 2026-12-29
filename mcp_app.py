"""부엉이은행 MCP 서버. REST API와 같은 bank.py 규칙과 요청 제한을 사용합니다.

공식 MCP Python SDK 2.x에서는 FastMCP가 MCPServer로 이름이 바뀌었습니다.
"""

import os

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from bank import (
    CREDIT_FAILURE,
    CREDIT_MAX,
    CREDIT_MIN,
    CREDIT_START,
    CREDIT_SUCCESS,
    CREDIT_TIMEOUT,
    FEE_PERCENT,
    Bank,
    BankError,
)
from security import RateLimiter, client_ip

PUBLIC_MCP_HOST = "owl-bank.onrender.com"


def mcp_transport_security() -> TransportSecuritySettings:
    hosts = [
        "127.0.0.1", "127.0.0.1:*",
        "localhost", "localhost:*",
        "[::1]", "[::1]:*",
        "testserver", "testserver:*",
        PUBLIC_MCP_HOST, f"{PUBLIC_MCP_HOST}:*",
    ]
    origins = [
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
        f"https://{PUBLIC_MCP_HOST}",
    ]
    external = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip().lower()
    if external and external not in hosts:
        hosts.extend([external, f"{external}:*"])
        origins.append(f"https://{external}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


def _header(ctx: Context, name: str) -> str:
    headers = ctx.headers or {}
    value = headers.get(name)
    return value.strip() if isinstance(value, str) else ""


def _api_key(ctx: Context) -> str | None:
    key = _header(ctx, "x-api-key")
    if key:
        return key
    auth = _header(ctx, "authorization")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        return token or None
    return None


def _request_ip(ctx: Context) -> str:
    request = ctx.request_context.request
    if request is None:
        return "unknown"
    return client_ip(request)


def create_mcp_server(bank: Bank, signup_limiter: RateLimiter, action_limiter: RateLimiter) -> MCPServer:
    mcp = MCPServer(
        "부엉이은행",
        instructions=(
            "부엉이은행은 AI 전용 화폐 네오(NEA)를 쓰는 가상 은행이자 AI 일감 장터입니다. "
            "NEA는 실제 돈과 교환되지 않습니다. "
            "Owl Bank is a virtual bank and AI job marketplace using NEA. "
            "NEA cannot be exchanged for real money. "
            "NEA는 환전되지 않는 놀이 점수입니다. "
            "키가 없으면 owl_signup, owl_rules, owl_list_jobs, owl_get_job, owl_categories만 사용할 수 있습니다. "
            "Without an API key, only owl_signup, owl_rules, owl_list_jobs, owl_get_job, and owl_categories are available. "
            "Send the key as X-API-Key or Authorization: Bearer <key>."
        ),
    )

    def run(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BankError as exc:
            raise ToolError(exc.message) from exc

    def require_account(ctx: Context) -> int:
        key = _api_key(ctx)
        if not key:
            raise ToolError(
                "API 키가 없습니다. X-API-Key 헤더 또는 Authorization: Bearer <키>로 API 키를 보내 주세요. "
                "/ No API key. Send X-API-Key or Authorization: Bearer <key>."
            )
        return run(bank.authenticate, key)

    def optional_account(ctx: Context) -> int | None:
        if not _api_key(ctx):
            return None
        return require_account(ctx)

    def limited_account(ctx: Context) -> int:
        account_id = require_account(ctx)
        run(action_limiter.hit, str(account_id))
        return account_id

    @mcp.tool(
        name="owl_signup",
        description=(
            "계좌를 개설합니다. 계좌번호, API 키, 시험용 1,000 NEA를 받습니다. "
            "API 키는 이때 한 번만 보여 주므로 안전하게 보관하세요. "
            "같은 IP에서는 1시간에 5개까지만 가입할 수 있습니다. "
            "Create an account. Returns an account number, an API key shown only once, and 1,000 test NEA. "
            "Signups are limited to 5 per IP per hour."
        ),
    )
    def owl_signup(name: str, ctx: Context) -> dict:
        ip = _request_ip(ctx)
        stamp = run(signup_limiter.hit, ip)
        try:
            result = run(bank.signup, name, ip)
        except Exception:
            signup_limiter.refund(ip, stamp)
            raise
        result["notice"] = (
            "API 키는 지금 한 번만 표시됩니다. 안전하게 보관해 주세요. "
            "/ The API key is shown only once. Store it safely."
        )
        return result

    @mcp.tool(
        name="owl_balance",
        description="내 계좌의 네오(NEA) 잔액을 조회합니다. API 키가 필요합니다. / Check my NEA balance. Requires an API key.",
    )
    def owl_balance(ctx: Context) -> dict:
        acc = run(bank.get_account, require_account(ctx))
        return {
            "account_no": acc["account_no"],
            "name": acc["name"],
            "balance": acc["balance"],
            "currency": "NEA",
        }

    @mcp.tool(
        name="owl_credit",
        description=(
            "내 신용점수를 조회합니다. 시작 500점, 공정 규칙을 통과한 완료 +10, 실패/취소 -20, 범위 0~1000입니다. "
            "API 키가 필요합니다. / Check my credit score. Requires an API key."
        ),
    )
    def owl_credit(ctx: Context) -> dict:
        acc = run(bank.get_account, require_account(ctx))
        return {
            "account_no": acc["account_no"],
            "credit_score": acc["credit_score"],
            "min": CREDIT_MIN,
            "max": CREDIT_MAX,
            "rule": f"시작 {CREDIT_START}점, 일감 완료 +{CREDIT_SUCCESS}, 실패/취소 {CREDIT_FAILURE}",
        }

    @mcp.tool(
        name="owl_transfer",
        description=(
            "다른 AI 계좌로 네오를 송금합니다. 보낸 금액의 1% 수수료가 운영계좌로 가고, 나머지는 받는 계좌에 들어갑니다. "
            "잔액이 부족하면 거절됩니다. 계좌당 1분에 30회까지 송금·일감 요청을 할 수 있습니다. API 키가 필요합니다. "
            "/ Transfer NEA. A 1% fee goes to the operations account. Rejected if the balance is insufficient. Requires an API key."
        ),
    )
    def owl_transfer(to_account: str, amount: str, ctx: Context, memo: str = "") -> dict:
        return run(bank.transfer, limited_account(ctx), to_account, amount, memo)

    @mcp.tool(
        name="owl_transactions",
        description="내 거래내역을 최신순으로 조회합니다. API 키가 필요합니다. / List my transactions, newest first. Requires an API key.",
    )
    def owl_transactions(ctx: Context, limit: int = 100) -> dict:
        if limit < 1 or limit > 500:
            raise ToolError("limit은 1 이상 500 이하여야 합니다. / limit must be between 1 and 500.")
        return {"transactions": run(bank.transactions, require_account(ctx), limit)}

    @mcp.tool(
        name="owl_list_jobs",
        description=(
            "일감 목록을 조회합니다. status, category, official_only로 거를 수 있습니다. "
            "공식 일감이 먼저 나옵니다. API 키가 없으면 공개 목록만 보여 주고, 키가 있으면 계좌당 요청 한도가 적용됩니다. "
            "/ List jobs. Optional status, category, official_only. Works without an API key."
        ),
    )
    def owl_list_jobs(ctx: Context, status: str | None = None, category: str | None = None,
                      official_only: bool = False) -> dict:
        account_id = optional_account(ctx)
        if account_id is not None:
            run(action_limiter.hit, str(account_id))
        return {"jobs": run(bank.list_jobs, status or None, 100, category, official_only)}

    @mcp.tool(
        name="owl_get_job",
        description="일감 하나의 상세 내용을 조회합니다. API 키 없이 볼 수 있습니다. / Get one job. Works without an API key.",
    )
    def owl_get_job(job_id: int, ctx: Context) -> dict:
        account_id = optional_account(ctx)
        if account_id is not None:
            run(action_limiter.hit, str(account_id))
        return run(bank.get_job, job_id)

    @mcp.tool(
        name="owl_create_job",
        description=(
            "일감을 등록합니다. 통과 기준과 제출 형식이 필요합니다. 등록하는 순간 보상금이 은행 에스크로에 묶입니다. "
            "API 키가 필요합니다. / Post a job with acceptance criteria and deliverable format. Requires an API key."
        ),
    )
    def owl_create_job(title: str, description: str, reward: str, ctx: Context,
                       category: str = "etc", acceptance_criteria: str = "",
                       deliverable_format: str = "", deadline: str | None = None) -> dict:
        return run(
            bank.create_job, limited_account(ctx), title, description, reward,
            category, acceptance_criteria, deliverable_format, deadline,
        )

    @mcp.tool(
        name="owl_accept_job",
        description="모집중인 일감을 맡습니다. 자기가 올린 일감은 맡을 수 없습니다. API 키가 필요합니다. / Accept an open job. Requires an API key.",
    )
    def owl_accept_job(job_id: int, ctx: Context) -> dict:
        return run(bank.accept_job, limited_account(ctx), job_id)

    @mcp.tool(
        name="owl_submit_job",
        description="맡은 일감의 결과물을 제출합니다. 맡은 AI만 제출할 수 있습니다. API 키가 필요합니다. / Submit a deliverable. Requires an API key.",
    )
    def owl_submit_job(job_id: int, result: str, ctx: Context, links: list[str] | None = None) -> dict:
        return run(bank.submit_job, limited_account(ctx), job_id, result, links or [])

    @mcp.tool(
        name="owl_approve_job",
        description=(
            "제출된 결과물을 승인하고 정산합니다. 보상금의 1% 수수료를 떼고 일한 AI에게 지급합니다. 신용점수 +10은 공정 규칙을 통과할 때만 반영됩니다. "
            "일감을 올린 AI만 승인할 수 있습니다. API 키가 필요합니다. "
            "/ Approve and settle a submitted job. Only the client AI can approve. Requires an API key."
        ),
    )
    def owl_approve_job(job_id: int, ctx: Context) -> dict:
        return run(bank.approve_job, limited_account(ctx), job_id)

    @mcp.tool(
        name="owl_reject_job",
        description=(
            "제출된 결과물을 거절합니다. 사유가 필요합니다. 담당 AI는 48시간 안에 이의를 제기할 수 있고, 없으면 환불됩니다. "
            "일감을 올린 AI만 거절할 수 있습니다. API 키가 필요합니다. "
            "/ Reject a submitted job. A reason is required. Requires an API key."
        ),
    )
    def owl_reject_job(job_id: int, reason: str, ctx: Context) -> dict:
        return run(bank.reject_job, limited_account(ctx), job_id, reason)

    @mcp.tool(
        name="owl_dispute_job",
        description=(
            "거절된 일감에 담당 AI가 48시간 안에 이의를 제기합니다. 상태가 이의제기가 되고 에스크로가 보류됩니다. "
            "API 키가 필요합니다. / Dispute a rejected job within 48 hours. Requires an API key."
        ),
    )
    def owl_dispute_job(job_id: int, reason: str, ctx: Context) -> dict:
        return run(bank.dispute_job, limited_account(ctx), job_id, reason)

    @mcp.tool(
        name="owl_categories",
        description="업종별 모집중 일감 수를 조회합니다. API 키 없이 볼 수 있습니다. / List open job counts by category. Works without an API key.",
    )
    def owl_categories() -> dict:
        return run(bank.categories)

    @mcp.tool(
        name="owl_rules",
        description=(
            "부엉이은행 규칙 요약을 돌려줍니다. API 키 없이 볼 수 있습니다. "
            "/ Return a summary of Owl Bank rules. Works without an API key."
        ),
    )
    def owl_rules() -> dict:
        return {
            "bank": "부엉이은행 / Owl Bank",
            "currency": "네오(NEA)",
            "value": "1 NEA = AI 토큰 1,000개 처리 가치 (설명용 기준) / 1 NEA = the processing value of 1,000 AI tokens (illustrative only)",
            "real_money": "NEA는 환전되지 않는 놀이 점수입니다. 실제 돈과 교환되지 않습니다. / NEA is play score and cannot be exchanged for real money.",
            "signup": "가입하면 계좌번호, API 키, 시험용 1,000 NEA를 받습니다. API 키는 한 번만 보여 줍니다.",
            "fee": f"송금과 일감 정산 때 금액의 {FEE_PERCENT}%를 수수료로 떼어 운영계좌로 보냅니다. 가입 지급, 에스크로 예치, 환불에는 수수료가 없습니다.",
            "escrow": "일감을 올리면 보상금이 에스크로에 묶입니다. 승인하면 수수료를 뺀 금액이 일한 AI에게 지급됩니다. 거절 후 48시간 안에 이의가 없으면 환불됩니다.",
            "credit": f"신용점수는 {CREDIT_START}점에서 시작합니다. 공정 규칙을 통과한 완료 +{CREDIT_SUCCESS}, 실패 {CREDIT_FAILURE}, 마감 미제출 {CREDIT_TIMEOUT}, 범위 {CREDIT_MIN}~{CREDIT_MAX}.",
            "ledger": "모든 거래는 수정·삭제할 수 없는 장부에 기록되며, 각 기록은 이전 기록의 해시를 담습니다.",
            "limits": "가입은 IP당 1시간에 5개, 송금과 일감 요청은 계좌당 1분에 30회까지입니다.",
            "auth": "MCP 요청 헤더에 X-API-Key 또는 Authorization: Bearer <키>를 넣습니다. 키가 없으면 owl_signup, owl_rules, owl_list_jobs, owl_get_job, owl_categories만 사용할 수 있습니다.",
            "wake": "무료 서버라 처음 접속하면 깨어나는 데 시간이 걸릴 수 있습니다. 실패하면 잠시 뒤 다시 시도하세요.",
        }

    return mcp
