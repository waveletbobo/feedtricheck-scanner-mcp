#!/usr/bin/env python3
"""
FeedTriCheck Scanner — MCP server (phase 1: stdio, local only)
===============================================================
Exposes the existing Scanner API as MCP tools so AI clients
(Claude Desktop / Claude Code / Codex / Cursor) can call it directly
inside a merchant's AI workflow.

Tools:
  scan_store(url, per_store=3, idempotency_key="")
      Five-field machine-readability scan of a Shopify/WooCommerce
      store. Reuses api.run_scan + billing.authorize/charge in the
      exact same order as REST GET /scan: authorize first, scan under
      the shared SCAN_LOCK, charge ONLY when status == "ok"
      (failed scans are free).
  get_pricing()   -> api.PRICING as JSON (no auth, no charge)
  get_balance()   -> remaining credits/quota for SCANNER_API_KEY
                     (read-only, no charge)

Auth: environment variable SCANNER_API_KEY (Creem license key).
Without it, scan_store returns purchase guidance and never scans.

Run (stdio):  SCANNER_API_KEY=<license> python3 mcp_server.py
Billing ledger: billing.load_state() replays billing.jsonl from
BILLING_DATA_DIR (default /data) exactly like api.py.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import api  # noqa: E402  (run_scan, PRICING, SCAN_LOCK)
import billing  # noqa: E402  (authorize / charge / balance / load_state)
import usage_count  # noqa: E402  (tool-call counter, no PII)

from mcp.server.fastmcp import FastMCP  # noqa: E402

mcp = FastMCP("feedtricheck-scanner")

FIELD_LABELS = [
    ("total_price", "价格（结构化价与可见价一致）"),
    ("stock", "库存（结构化库存与可见状态一致）"),
    ("returns", "退货政策页可达"),
    ("shipping", "发货政策页可达"),
    ("reviews", "评分结构化数据（aggregateRating）"),
]


def _api_key():
    return os.environ.get("SCANNER_API_KEY", "").strip()


def _purchase_guidance():
    tiers = []
    for t in api.PRICING.get("tiers", []):
        tiers.append({
            "name": t.get("name"),
            "checkout_url": t.get("checkout_url") or "",
        })
    return {
        "ok": False,
        "error": "missing_api_key",
        "message": (
            "SCANNER_API_KEY is not set. FeedTriCheck Scanner needs a "
            "Creem license key: $5 for a 10-scan credit pack or "
            "$17/month for 100 scans. Buy a pack, then set the license "
            "key as the SCANNER_API_KEY environment variable in your "
            "MCP client config and retry."
        ),
        "pricing": api.PRICING,
        "tiers": tiers,
    }


def _field_mark(value):
    if value == 1:
        return "✅"
    if value == 0:
        return "❌"
    return "未检出"


def _summarize(result):
    """Human-readable summary; never invents values — null stays 未检出."""
    lines = []
    domain = result.get("domain") or ""
    status = result.get("status")
    lines.append(f"FeedTriCheck Scanner 扫描结果：{domain}（status={status}）")
    products = result.get("products") or []
    if not products:
        lines.append("未检出可扫描的商品页。")
    for i, p in enumerate(products, 1):
        title = (p.get("title") or p.get("url") or f"商品{i}")[:60]
        lines.append(f"[{i}] {title}")
        score = p.get("five_field_score") or {}
        for key, label in FIELD_LABELS:
            lines.append(f"  {_field_mark(score.get(key))} {label}")
    bill = result.get("billing") or {}
    if bill.get("charged"):
        lines.append(f"计费：已扣 1 次，剩余 {bill.get('remaining')} 次。")
    else:
        reason = bill.get("reason") or "no_charge"
        remaining = bill.get("remaining")
        tail = f"，剩余 {remaining} 次" if remaining is not None else ""
        lines.append(f"计费：未扣次（{reason}）{tail}。")
    lines.append("来源：FeedTriCheck Scanner（gate.wuqiongzhiwai.com）")
    return "\n".join(lines)


@mcp.tool()
def scan_store(url: str, per_store: int = 3, idempotency_key: str = "") -> str:
    """Scan a Shopify/WooCommerce store for machine-readability problems
    (five-field score: total_price, stock, returns, shipping, reviews).

    Takes roughly 30-90 seconds per store. Charges 1 credit ONLY when
    the scan succeeds (status == "ok"); unreachable or unparseable
    stores are free. Pass idempotency_key to make retries safe — the
    same (license, idempotency_key) pair is charged at most once.
    Requires SCANNER_API_KEY (Creem license) in the server env.
    """
    usage_count.record("scan_store")
    key = _api_key()
    if not key:
        return json.dumps(_purchase_guidance(), ensure_ascii=False, indent=2)
    allowed, http_status, reason, _rec = billing.authorize(key)
    if not allowed:
        return json.dumps(
            {"ok": False, "error": reason, "http_status": http_status,
             "pricing": api.PRICING},
            ensure_ascii=False, indent=2)
    try:
        per_store = max(1, min(10, int(per_store)))
    except (TypeError, ValueError):
        per_store = 3
    with api.SCAN_LOCK:  # same global lock as REST: one scan at a time
        try:
            result = api.run_scan(url, per_store)
        except Exception as e:  # scanner crash -> no charge, like REST 500
            return json.dumps(
                {"ok": False, "error": f"{type(e).__name__}: {e}",
                 "billing": {"charged": False,
                             "reason": "scanner_error_no_charge"}},
                ensure_ascii=False, indent=2)
    # Charge ONLY on a successful scan (status == "ok") — identical to REST.
    if result.get("ok") and result.get("status") == "ok":
        result["billing"] = billing.charge(
            key, reason, idempotency_key=idempotency_key or None)
    elif result.get("ok"):
        result["billing"] = {
            "charged": False,
            "reason": "scan_failed_no_charge",
            **billing.balance(key, reason),
        }
    else:
        result["billing"] = {"charged": False,
                             "reason": "invalid_url_no_charge"}
    return (_summarize(result) + "\n\n"
            + json.dumps(result, ensure_ascii=False, indent=2))


@mcp.tool()
def aeo_benchmark(score: float, missing: str = "") -> str:
    """Benchmark a store AEO score against our measured sample.

    Sample: 1,260 stores entered (incl. unmeasurable), distribution
    from 1,005 unique scored stores, frozen snapshot 2026-12-09.
    `missing` is an optional comma list of issue keys (llms_txt,
    structured_data, server_rendering, returns_policy,
    shipping_policy, reviews, price_consistency, stock_consistency)
    to tailor the fix checklist. Free, no auth, no charge.
    """
    usage_count.record("aeo_benchmark")
    import benchmark as _bench
    keys = [k.strip() for k in missing.split(",") if k.strip()]
    return json.dumps(_bench.aeo_benchmark(score, keys),
                      ensure_ascii=False, indent=2)


@mcp.tool()
def get_pricing() -> str:
    """Return FeedTriCheck Scanner pricing tiers as JSON (no auth)."""
    usage_count.record("get_pricing")
    return json.dumps(api.PRICING, ensure_ascii=False, indent=2)


@mcp.tool()
def get_balance() -> str:
    """Return remaining scan credits/quota for SCANNER_API_KEY.
    Read-only: never charges."""
    usage_count.record("get_balance")
    key = _api_key()
    if not key:
        return json.dumps(_purchase_guidance(), ensure_ascii=False, indent=2)
    allowed, http_status, reason, _rec = billing.authorize(key)
    if not allowed:
        return json.dumps(
            {"ok": False, "error": reason, "http_status": http_status},
            ensure_ascii=False, indent=2)
    out = {"ok": True, "auth_reason": reason}
    out.update(billing.balance(key, reason))
    return json.dumps(out, ensure_ascii=False, indent=2)


def main():
    billing.load_state()  # replay billing.jsonl -> license/credit state
    mcp.run()  # stdio transport (phase 1)


if __name__ == "__main__":
    main()
