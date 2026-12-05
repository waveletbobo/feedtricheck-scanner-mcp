#!/usr/bin/env python3
"""Local end-to-end test for mcp_server.py (phase 1, stdio).

Grants a test credit-pack license through the real billing webhook path
into a temp BILLING_DATA_DIR, then drives mcp_server.py as a subprocess
through the official MCP stdio client:

  1. list_tools -> scan_store / get_pricing / get_balance (schema check)
  2. get_balance -> 10 credits
  3. scan_store(invalid domain) -> charged=false, balance still 10
  4. scan_store(allbirds.com) -> status=ok, charged=true, 10 -> 9
  5. scan_store(allbirds.com, same idempotency_key) -> duplicate, still 9
  6. second server WITHOUT SCANNER_API_KEY -> purchase guidance, no scan

Run:  .venv-mcp/bin/python test_mcp.py   (exit 0 = all pass)
Real network scans happen in steps 4-5 (tens of seconds each).
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
_tmp = tempfile.mkdtemp(prefix="mcp-test-")
os.environ["BILLING_DATA_DIR"] = _tmp
os.environ["CREEM_WEBHOOK_SECRET"] = "test-webhook-secret"
os.environ["CREEM_SUBSCRIPTION_PRODUCT_ID"] = "prod_sub_test"
os.environ["CREEM_CREDIT_PACK_PRODUCT_ID"] = "prod_pack_test"
os.environ["CREEM_CREDIT_PACK_CREDITS"] = "10"
os.environ["CREEM_SUBSCRIPTION_MONTHLY_QUOTA"] = "100"
os.environ["SCANNER_REQUIRE_AUTH"] = "1"
sys.path.insert(0, HERE)

import billing  # noqa: E402

KEY_PACK = "CREEM-PACKKEY-MCP1-TEST-0001"
PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name} {extra}")


def grant_pack():
    payload = {
        "id": "evt_mcp_pack_1", "eventType": "checkout.completed",
        "object": {
            "id": "chk_mcp_pack_1", "product": {"id": "prod_pack_test"},
            "customer": {"email": "mcp@example.com"},
            "license_keys": [{"id": "lk_mcp_1", "key": KEY_PACK,
                              "status": "active"}],
        },
    }
    body = json.dumps(payload).encode()
    sig = hmac.new(b"test-webhook-secret", body, hashlib.sha256).hexdigest()
    st, resp = billing.handle_webhook(body, sig)
    assert st == 200 and resp.get("action") == "credits_granted+10", (st, resp)


def server_params(api_key):
    from mcp.client.stdio import StdioServerParameters
    env = dict(os.environ)
    env.pop("SCANNER_API_KEY", None)
    if api_key:
        env["SCANNER_API_KEY"] = api_key
    return StdioServerParameters(
        command=sys.executable,
        args=[os.path.join(HERE, "mcp_server.py")],
        env=env, cwd=HERE)


def tool_json(result):
    """Last text block that parses as JSON (scan returns summary+JSON)."""
    text = "\n".join(getattr(c, "text", "") for c in result.content)
    start = text.rfind("\n{")
    if start >= 0:
        try:
            return json.loads(text[start + 1:]), text
        except ValueError:
            pass
    try:
        return json.loads(text), text
    except ValueError:
        return {}, text


async def run():
    from mcp.client.session import ClientSession
    from mcp.client.stdio import stdio_client

    grant_pack()
    print(f"[setup] granted 10 credits to test key, ledger={_tmp}")

    async with stdio_client(server_params(KEY_PACK)) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()

            tools = await s.list_tools()
            names = {t.name for t in tools.tools}
            check("list_tools has 3 tools",
                  names == {"scan_store", "get_pricing", "get_balance"},
                  f"got {names}")
            scan_tool = next(t for t in tools.tools if t.name == "scan_store")
            props = (scan_tool.inputSchema or {}).get("properties", {})
            check("scan_store schema has url/per_store/idempotency_key",
                  {"url", "per_store", "idempotency_key"} <= set(props),
                  f"got {list(props)}")

            r = await s.call_tool("get_pricing", {})
            data, _ = tool_json(r)
            check("get_pricing returns tiers",
                  bool(data.get("tiers")), f"got {data}")

            r = await s.call_tool("get_balance", {})
            data, _ = tool_json(r)
            check("get_balance -> 10", data.get("remaining") == 10,
                  f"got {data}")

            r = await s.call_tool("scan_store", {
                "url": "nonexistent-store-xyz123.invalid", "per_store": 1})
            data, _ = tool_json(r)
            bill = data.get("billing", {})
            check("invalid domain -> charged=false",
                  bill.get("charged") is False, f"got {bill} status={data.get('status')}")
            check("invalid domain -> balance still 10",
                  bill.get("remaining") == 10, f"got {bill}")

            print("[scan] allbirds.com (real scan, tens of seconds)...")
            r = await s.call_tool("scan_store", {
                "url": "allbirds.com", "per_store": 1,
                "idempotency_key": "mcp-test-1"})
            data, text = tool_json(r)
            bill = data.get("billing", {})
            check("allbirds status=ok", data.get("status") == "ok",
                  f"got status={data.get('status')} err={data.get('error')}")
            check("allbirds charged=true 10->9",
                  bill.get("charged") is True and bill.get("remaining") == 9,
                  f"got {bill}")
            check("summary carries source badge",
                  "FeedTriCheck Scanner" in text, "")

            print("[scan] allbirds.com again, same idempotency_key...")
            r = await s.call_tool("scan_store", {
                "url": "allbirds.com", "per_store": 1,
                "idempotency_key": "mcp-test-1"})
            data, _ = tool_json(r)
            bill = data.get("billing", {})
            check("same idempotency_key -> duplicate, still 9",
                  bill.get("charged") is False
                  and bill.get("duplicate") is True
                  and bill.get("remaining") == 9, f"got {bill}")

    async with stdio_client(server_params(None)) as (read, write):
        async with ClientSession(read, write) as s:
            await s.initialize()
            r = await s.call_tool("scan_store", {"url": "allbirds.com"})
            data, _ = tool_json(r)
            check("no SCANNER_API_KEY -> purchase guidance, no scan",
                  data.get("error") == "missing_api_key"
                  and bool(data.get("pricing")), f"got {data}")

    print(f"\n{PASS} pass / {FAIL} fail")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
