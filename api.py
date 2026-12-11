#!/usr/bin/env python3
"""
FeedTriCheck Scanner API (stdlib only, no FastAPI dependency)
=============================================================
Wraps scan.py's scan_store() behind HTTP:

  GET /health                      -> {"ok": true}
  GET /scan?url=<store-or-product-url>[&per_store=3]
      -> JSON: store status + per-product five item-by-item fields
      (1/0/null each, no total score)
  GET /pricing                     -> pricing tiers as JSON
  GET /stats                       -> public counters (ledger store
      counts + live billing counts, no PII)

Five fields (each 1 = machine-readable & consistent, 0 = missing/conflicting,
null = could not be determined from fetched pages — never fabricated):
  total_price  structured price present and matches visible price
  stock        structured availability present and matches visible state
  returns      a returns/refund policy page is reachable
  shipping     a shipping policy page is reachable
  reviews      aggregateRating present in product structured data

Politeness: inherits scan.py rules (browser UA, sequential, delay,
no login/CAPTCHA bypass). One scan at a time (global lock).

Run:  python3 api.py [--port 8790] [--per-store 3] [--delay 1.0]
"""

import argparse
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, __file__.rsplit("/", 1)[0])
import scan as scanner  # noqa: E402
import billing  # noqa: E402  (Creem billing: webhook + license auth)

PER_STORE = 3
DELAY = 1.0
SCAN_LOCK = threading.Lock()

POLICY_PATHS = {
    "returns": ["/policies/refund-policy", "/pages/returns",
                "/pages/refund-policy", "/pages/return-policy"],
    "shipping": ["/policies/shipping-policy", "/pages/shipping",
                 "/pages/shipping-policy", "/pages/delivery"],
}


def _domain_of(url):
    if "://" not in url:
        url = "https://" + url
    host = urlparse(url).netloc
    return host.split(":")[0].strip().lower()


def _policy_present(origin, paths):
    """1 if any candidate policy page returns HTML, 0 if all fail,
    None if every attempt errored inconclusively (kept simple: 0/1)."""
    for p in paths:
        r = scanner.fetch(origin + p, timeout=12)
        time.sleep(DELAY)
        if r.get("html"):
            return 1
    return 0


def _reviews_present(product_url):
    """1 if aggregateRating appears in the page's structured data."""
    if not product_url:
        return None
    r = scanner.fetch(product_url, timeout=12)
    time.sleep(DELAY)
    if not r.get("html"):
        return None
    return 1 if "aggregateRating" in r["html"] else 0


def five_field_score(prod, origin):
    judgments = set(prod.get("judgments") or [])
    total_price = None
    if prod.get("structured_price") is not None:
        total_price = 0 if ({"price_mismatch", "currency_mismatch"}
                            & judgments) else 1
    elif "missing_structured_data" in judgments:
        total_price = 0
    stock = None
    if prod.get("structured_availability"):
        stock = 0 if "availability_mismatch" in judgments else 1
    elif "missing_structured_data" in judgments:
        stock = 0
    return {
        "total_price": total_price,
        "stock": stock,
        "returns": _policy_present(origin, POLICY_PATHS["returns"]),
        "shipping": _policy_present(origin, POLICY_PATHS["shipping"]),
        "reviews": _reviews_present(prod.get("final_url") or prod.get("url")),
    }


def run_scan(url, per_store):
    domain = _domain_of(url)
    if not domain or "." not in domain:
        return {"ok": False, "error": "invalid url"}
    seed = (domain, domain, "api")
    res = scanner.scan_store(seed, per_store, DELAY)
    origin = ""
    if res.get("final_home_url"):
        u = urlparse(res["final_home_url"])
        origin = f"{u.scheme}://{u.netloc}"
    products = []
    for p in res.get("products", []):
        item = {
            "url": p.get("url"),
            "title": p.get("title"),
            "visible_price": p.get("visible_price"),
            "structured_price": p.get("structured_price"),
            "visible_availability": p.get("visible_availability"),
            "structured_availability": p.get("structured_availability"),
            "judgments": p.get("judgments"),
        }
        item["five_field_score"] = five_field_score(p, origin) if origin else None
        products.append(item)
    return {
        "ok": True,
        "domain": domain,
        "store_name": res.get("store_name"),
        "platform": res.get("platform"),
        "status": res.get("status"),
        "error": res.get("error"),
        "findings": res.get("findings"),
        "scan_elapsed_seconds": res.get("scan_elapsed_seconds"),
        "products": products,
    }


# Current offers, copied from https://gate.wuqiongzhiwai.com/pricing
# (read 2026-12-11). No standalone scan-credit tier is sold.
PRICING = {'currency': 'USD',
 'pricing_url': 'https://gate.wuqiongzhiwai.com/pricing',
 'scanner_keys': 'Standalone scan credits and new scanner license keys are '
                 'not currently sold, and these offers do not include an MCP '
                 'scanner key. Existing license keys keep working.',
 'tiers': [{'name': 'Dated Trace Report',
            'price': 'US$49',
            'billing': 'one-time',
            'deliverables': ['Scope: your home page plus up to 4 public URLs '
                             'you send us, with robots.txt and llms.txt',
                             'Eight sections per page: title and meta; '
                             'JSON-LD; llms.txt, reported as fact; robots '
                             'access for 8 named AI crawlers; raw-HTML '
                             'readability; content and trust signals; '
                             'accessibility static items; shopping-agent '
                             'readiness',
                             'Fetch time and HTTP status for every page, '
                             'dated',
                             'JSON-LD block count per page, with price, '
                             'currency, availability and GTIN fields read '
                             'out where present',
                             'Cross-source diff: schema price, visible price '
                             'and llms.txt side by side, disagreements '
                             'shown, stale side never guessed',
                             'A dated single-source line for any page with '
                             'no price in schema',
                             'A named fix list: the page, the field, the '
                             'values found, and what to change',
                             'One re-run of the same pages and list: ask by '
                             'email within 30 days after delivery; we email '
                             'it within 48 hours of your request',
                             'One dated HTML report file by email; scripts '
                             'run the checks and a person assembles the '
                             'file']},
           {'name': 'Human-Reviewed Audit',
            'price': 'US$69',
            'billing': 'one-time',
            'deliverables': ['The same scope, eight sections, field '
                             'read-out, cross-source diff, single-source '
                             'lines and dated HTML report file as the Dated '
                             'Trace Report',
                             'A person reads every finding against the '
                             'fetched pages and removes false flags',
                             'The fix list put in fix-first order, with the '
                             'reason for each item',
                             'Thirty days after delivery we re-check the '
                             'same pages ourselves, without you asking, and '
                             'email a before-and-after item list; this is '
                             'the included re-run, scheduled by us']},
           {'name': 'Monthly Re-check',
            'price': 'US$17/mo',
            'billing': 'monthly',
            'deliverables': ['Scope: your home page plus up to 4 public URLs '
                             'you register with us, with robots.txt and '
                             'llms.txt',
                             'The same eight sections and cross-source price '
                             'diff as the Dated Trace Report, re-run once '
                             'per paid month',
                             'A dated item list by email each month, with '
                             'every change against the previous check named, '
                             'plus an updated fix list',
                             'First re-check within 48 hours after you '
                             'register your URLs by email; later months '
                             'within 48 hours after each monthly payment',
                             'Cancel anytime and future billing stops']}],
 'terms': 'Every tier checks public page signals only. None queries ChatGPT '
          'or Perplexity live, and no score or ranking is sold here. After '
          'payment, email your home page and up to 4 more public URLs to '
          'waveletbobo@gmail.com. Delivery: by email within 48 hours after '
          'payment and your details are complete.',
 'auth': 'Existing license holders send their key as the X-API-Key header on '
         '/scan.'}


# --- Public counters for GET /stats (added 2026-12-07, S173-1) --------
# Store counts are ledger constants, NOT live-computed: they are the
# tail-line reading of the deep-research ledger
# (深研迭代台账.md, tail line 807, batch641, 2026-12-07):
#   cumulative 3,097 -> 3,103 scanned (实测), 2,208 -> 2,213 emailable (可发).
# Line 805 (batch489, frozen +0/+0, real +6/+4 pending quality-officer
# re-verification) and line 806 (batch543 void note) add nothing to the
# cumulative; the tail-line cumulative stays 3,103 / 2,213.
# 口径: stores_scanned = cumulative scanned stores; stores_emailable =
# subset with a reachable contact email / emailable. Update these two
# constants when the ledger tail moves; do not invent a live count.
# Known discrepancy (stated, not silently merged): recount R11
# (2026-12-07 13:35, ledger snapshot 807 lines) recomputed line 807
# (batch641) true value 3,172 / 2,260, i.e. +69 / +47 vs the claimed
# tail. R7's +75 / +51 was wrong (R8/R9 proved). /stats follows the
# tail-line reading; the gap is disclosed in stores_recount_note until
# the ledger is reconciled.
LEDGER_STORES_SCANNED = 3103
LEDGER_STORES_EMAILABLE = 2213
LEDGER_STORES_SOURCE = ("深研迭代台账.md tail line 807 (batch641 +6/+5, "
                        "batch489 frozen +0/+0, batch543 void note), "
                        "2026-12-07: cumulative 3097->3103 scanned, "
                        "2208->2213 emailable")
LEDGER_STORES_RECOUNT_NOTE = (
    "recount R11 2026-12-07 13:35: line 807 recount true value 3172/2260, "
    "diff +69/+47 vs claimed tail, not merged; R7 +75/+51 superseded "
    "(wrong); this endpoint follows the tail-line reading")


def _billing_counts():
    """Live counters replayed from billing.jsonl (no PII, aggregates
    only). Missing/unreadable ledger file -> zeros, never an error.

    scans_charged: {"kind": "charge"} records (one per successful paid
      scan deduction). orders_paid: distinct checkout_id values among
      checkout.completed webhook events. licenses: licenses currently
      in memory after load_state() replay."""
    charged = 0
    checkouts = set()
    try:
        with open(billing.BILLING_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("kind") == "charge":
                    charged += 1
                elif (rec.get("kind") == "webhook_event"
                        and rec.get("event_type") == "checkout.completed"
                        and rec.get("checkout_id")):
                    checkouts.add(rec["checkout_id"])
    except OSError:
        charged = 0
        checkouts = set()
    try:
        licenses = len(getattr(billing, "_licenses", {}) or {})
    except Exception:
        licenses = 0
    return charged, len(checkouts), licenses


def _stats_payload():
    charged, orders, licenses = _billing_counts()
    try:
        import usage_count
        mcp_total, mcp_by_tool = usage_count.counts()
    except Exception:
        mcp_total, mcp_by_tool = 0, {}
    return {
        "ok": True,
        "stores_scanned": LEDGER_STORES_SCANNED,
        "stores_emailable": LEDGER_STORES_EMAILABLE,
        "stores_source": LEDGER_STORES_SOURCE,
        "stores_recount_note": LEDGER_STORES_RECOUNT_NOTE,
        "scans_charged": charged,
        "orders_paid": orders,
        "licenses": licenses,
        "mcp_calls_total": mcp_total,
        "mcp_calls_by_tool": mcp_by_tool,
        "as_of": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._send(200, {"ok": True})
        if u.path == "/pricing":
            return self._send(200, PRICING)
        if u.path == "/stats":
            return self._send(200, _stats_payload())
        if u.path == "/scan":
            q = parse_qs(u.query)
            url = (q.get("url") or [""])[0]
            if not url:
                return self._send(400, {"ok": False,
                                        "error": "missing ?url= parameter"})
            api_key = self.headers.get("X-API-Key", "")
            idem_key = (self.headers.get("Idempotency-Key", "")
                        or self.headers.get("X-Idempotency-Key", ""))
            allowed, status, reason, _rec = billing.authorize(api_key)
            if not allowed:
                return self._send(status, {"ok": False, "error": reason})
            try:
                per_store = max(1, min(10, int((q.get("per_store") or [PER_STORE])[0])))
            except ValueError:
                per_store = PER_STORE
            with SCAN_LOCK:  # one scan at a time: politeness + memory
                try:
                    result = run_scan(url, per_store)
                except Exception as e:
                    return self._send(500, {"ok": False,
                                            "error": f"{type(e).__name__}: {e}"})
            # Charge ONLY on a successful scan (status == "ok").
            # Failed scans (unreachable / unparseable /
            # no_product_links / invalid url) and scanner crashes
            # (500 above) never deduct credits or quota.
            if result.get("ok") and result.get("status") == "ok":
                result["billing"] = billing.charge(
                    api_key, reason, idempotency_key=idem_key or None)
            elif result.get("ok"):
                result["billing"] = {
                    "charged": False,
                    "reason": "scan_failed_no_charge",
                    **billing.balance(api_key, reason)}
            else:
                result["billing"] = {"charged": False,
                                     "reason": "invalid_url_no_charge"}
            return self._send(200, result)
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path in ("/webhooks/creem", "/api/creem/webhook"):
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            raw = self.rfile.read(length) if length > 0 else b""
            status, payload = billing.handle_webhook(
                raw, self.headers.get("creem-signature", ""))
            return self._send(status, payload)
        return self._send(404, {"ok": False, "error": "not found"})

    def log_message(self, fmt, *args):
        sys.stderr.write("[api] " + fmt % args + "\n")


def main():
    global PER_STORE, DELAY
    ap = argparse.ArgumentParser()
    # Render injects $PORT; local default stays 8790. Bind 0.0.0.0 so the
    # platform router can reach the service (127.0.0.1-only fails on Render).
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT", "8790")))
    ap.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    ap.add_argument("--per-store", type=int, default=3)
    ap.add_argument("--delay", type=float, default=1.0)
    args = ap.parse_args()
    PER_STORE, DELAY = args.per_store, args.delay
    billing.load_state()  # replay billing.jsonl -> license/credit state
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Scanner API on http://{args.host}:{args.port} "
          f"(per_store={PER_STORE}, delay={DELAY})", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
