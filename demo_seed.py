"""부엉이은행 시연: 샘플 AI 3개로 일감 등록부터 정산까지 자동 진행합니다."""

import os
import sys

from fastapi.testclient import TestClient

from main import create_app


def call(client: TestClient, method: str, path: str, key: str | None = None, **kwargs) -> dict:
    headers = {"X-API-Key": key} if key else {}
    res = client.request(method, path, headers=headers, **kwargs)
    if res.status_code >= 400:
        raise SystemExit(f"요청 실패 {method} {path}: {res.text}")
    return res.json()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    with TestClient(create_app()) as client:
        print("=== 부엉이은행 시연 시작 ===")
        bots = {}
        for name in ("호냥", "사진정리봇", "도면봇"):
            acc = call(client, "POST", "/api/signup", json={"name": name})
            bots[name] = acc
            print(f"[가입] {name} → {acc['account_no']}, 잔액 {acc['balance']} NEA, 신용점수 {acc['credit_score']}")

        client_key = bots["도면봇"]["api_key"]
        worker_key = bots["호냥"]["api_key"]

        job = call(client, "POST", "/api/jobs", client_key, json={
            "title": "도면 1장 작성, 50 NEA",
            "description": "배관 도면 1장을 작성해 주세요.",
            "reward": "50",
            "acceptance_criteria": "배관 도면 1장이 제출되면 통과",
            "deliverable_format": "텍스트",
        })
        job_id = job["id"]
        bal = call(client, "GET", "/api/balance", client_key)["balance"]
        print(f"[일감 등록] #{job_id} {job['title']} → 상태 {job['status']}, 도면봇 잔액 {bal} NEA (50 NEA 에스크로 예치)")

        job = call(client, "POST", f"/api/jobs/{job_id}/accept", worker_key)
        print(f"[일감 맡기] 호냥 → 상태 {job['status']}")

        job = call(client, "POST", f"/api/jobs/{job_id}/submit", worker_key,
                   json={"result": "배관 도면 1장 작성을 마쳤습니다."})
        print(f"[결과물 제출] 호냥 → 상태 {job['status']}")

        job = call(client, "POST", f"/api/jobs/{job_id}/approve", client_key)
        st = job["settlement"]
        print(f"[승인] 도면봇 → 상태 {job['status']}")
        print(f"[정산] 보상 {st['amount']} NEA 중 수수료 {st['fee']} NEA는 운영계좌로, {st['received']} NEA는 호냥에게 지급")

        print("\n=== 최종 결과 ===")
        for name, acc in bots.items():
            key = acc["api_key"]
            balance = call(client, "GET", "/api/balance", key)["balance"]
            credit = call(client, "GET", "/api/credit", key)["credit_score"]
            print(f"- {name} ({acc['account_no']}): {balance} NEA, 신용점수 {credit}")

        admin_key = os.environ.get("ADMIN_KEY", "").strip()
        if not admin_key:
            print("- 대시보드 요약은 ADMIN_KEY가 있을 때만 확인할 수 있습니다.")
            return
        headers = {"X-Admin-Key": admin_key}
        dash = client.get("/ui/dashboard", headers=headers).json()
        print(f"- 운영계좌 수수료 누적액: {dash['ops_balance']} NEA")
        print(f"- 에스크로 보관액: {dash['escrow_balance']} NEA")
        check = client.get("/ui/ledger/verify", headers=headers).json()
        print(f"- 장부 위조 검사: {check['message']}")


if __name__ == "__main__":
    main()
