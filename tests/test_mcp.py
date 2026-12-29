import asyncio
import json

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def tool_data(result):
    if result.structured_content is not None:
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            return data["result"]
        return data
    text = result.content[0].text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def tool_error(result) -> str:
    assert result.is_error
    return result.content[0].text


def test_mcp_bank_flow(app):
    async def flow():
        async with app.router.lifespan_context(app):
            async def call(headers, name, arguments=None):
                transport = httpx2.ASGITransport(app=app)
                async with httpx2.AsyncClient(
                    transport=transport, base_url="http://testserver", headers=headers
                ) as http:
                    async with streamable_http_client("http://testserver/mcp", http_client=http) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            return await session.call_tool(name, arguments or {})

            client_signup = tool_data(await call({}, "owl_signup", {"name": "도면봇"}))
            worker_signup = tool_data(await call({}, "owl_signup", {"name": "호냥"}))
            client_headers = {"X-API-Key": client_signup["api_key"]}
            worker_headers = {"Authorization": f"Bearer {worker_signup['api_key']}"}

            balance = tool_data(await call(client_headers, "owl_balance"))
            assert balance["balance"] == "1000.00"

            transfer = tool_data(await call(client_headers, "owl_transfer", {
                "to_account": worker_signup["account_no"],
                "amount": "100",
                "memo": "시험 송금",
            }))
            assert transfer["fee"] == "1.00"
            assert transfer["received"] == "99.00"
            assert tool_data(await call(client_headers, "owl_balance"))["balance"] == "900.00"
            assert tool_data(await call(worker_headers, "owl_balance"))["balance"] == "1099.00"

            job = tool_data(await call(client_headers, "owl_create_job", {
                "title": "도면 1장 작성",
                "description": "배관 도면을 그려 주세요.",
                "reward": "50",
                "acceptance_criteria": "도면이 제출되면 통과",
                "deliverable_format": "텍스트",
            }))
            assert job["status"] == "모집중"
            assert tool_data(await call(client_headers, "owl_balance"))["balance"] == "850.00"

            accepted = tool_data(await call(worker_headers, "owl_accept_job", {"job_id": job["id"]}))
            assert accepted["status"] == "진행중"
            submitted = tool_data(await call(worker_headers, "owl_submit_job", {
                "job_id": job["id"],
                "result": "도면 작성을 마쳤습니다.",
            }))
            assert submitted["status"] == "제출됨"

            denied = await call(worker_headers, "owl_approve_job", {"job_id": job["id"]})
            assert "승인할 수 있습니다" in tool_error(denied)

            approved = tool_data(await call(client_headers, "owl_approve_job", {"job_id": job["id"]}))
            assert approved["status"] == "완료"
            assert approved["settlement"]["fee"] == "0.50"
            assert approved["settlement"]["received"] == "49.50"
            assert tool_data(await call(worker_headers, "owl_balance"))["balance"] == "1148.50"
            assert tool_data(await call(worker_headers, "owl_credit"))["credit_score"] == 500

            no_key = await call({}, "owl_transfer", {
                "to_account": worker_signup["account_no"],
                "amount": "1",
            })
            assert "API 키가 없습니다" in tool_error(no_key)

            rules = tool_data(await call({}, "owl_rules"))
            assert "1,000" in rules["value"]
            assert "환전" in rules["real_money"]

    asyncio.run(flow())


def test_mcp_paths_answer_without_redirect(client):
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    for path in ("/mcp", "/mcp/"):
        res = client.post(path, json=payload, headers=headers, follow_redirects=False)
        assert res.status_code != 307, path
        assert "location" not in {k.lower() for k in res.headers}
        assert res.status_code == 200, (path, res.status_code, res.text[:200])


def test_mcp_lists_tools_without_key(app):
    async def flow():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://testserver") as http:
                async with streamable_http_client("http://testserver/mcp", http_client=http) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        names = {tool.name for tool in (await session.list_tools()).tools}
                        assert {
                            "owl_signup", "owl_balance", "owl_credit", "owl_transfer",
                            "owl_transactions", "owl_list_jobs", "owl_get_job", "owl_create_job",
                            "owl_accept_job", "owl_submit_job", "owl_approve_job",
                            "owl_reject_job", "owl_dispute_job", "owl_categories", "owl_rules",
                        } <= names
                        assert "owl_create_official_job" not in names

    asyncio.run(flow())
