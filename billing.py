#!/usr/bin/env python3
"""
Creem billing for FeedTriCheck Scanner API (stdlib only)
=========================================================
Implements the billing layer from
hidden_files/最佳打法执行-20261202/Creem计费接入方案-20261202.md (route A:
webhook lands in the scanner-api service itself).

Secrets are read from environment variables ONLY (never hardcoded):
  CREEM_WEBHOOK_SECRET        HMAC key for the `creem-signature` header
  CREEM_API_KEY               reserved for license re-checks against Creem
  CREEM_SUBSCRIPTION_PRODUCT_ID   prod_... of the legacy scanner subscription (optional; new scanner keys are not currently sold)
  CREEM_CREDIT_PACK_PRODUCT_ID    prod_... of a credit pack (optional, not currently sold)
  CREEM_CREDIT_PACK_CREDITS       scans granted per pack purchase (default 10)
  CREEM_SUBSCRIPTION_MONTHLY_QUOTA scans per month for existing legacy licenses (env-set; not a current offer)
  SCANNER_REQUIRE_AUTH        "0" disables /scan auth (rollback switch, default on)
  BILLING_DATA_DIR            where billing.jsonl lives (default: /data
                              persistent disk when present, else this dir)

Storage: append-only billing.jsonl. Every accepted webhook event is written
as one JSON line; on startup the file is replayed to rebuild state.
License keys are stored ONLY as sha256 hash + last 4 chars (never plaintext).
"""

import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime, timezone

def _resolve_data_dir():
    """billing.jsonl location: $BILLING_DATA_DIR if set; else the Render
    persistent disk at /data when mounted+writable; else this script's
    dir (local dev fallback)."""
    env = os.environ.get("BILLING_DATA_DIR")
    if env:
        return env
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data"
    return os.path.dirname(os.path.abspath(__file__))


DATA_DIR = _resolve_data_dir()
BILLING_FILE = os.path.join(DATA_DIR, "billing.jsonl")

SUBSCRIPTION_PRODUCT_ID = os.environ.get("CREEM_SUBSCRIPTION_PRODUCT_ID", "")
CREDIT_PACK_PRODUCT_ID = os.environ.get("CREEM_CREDIT_PACK_PRODUCT_ID", "")
CREDIT_PACK_CREDITS = int(os.environ.get("CREEM_CREDIT_PACK_CREDITS", "10"))
SUBSCRIPTION_QUOTA = int(os.environ.get("CREEM_SUBSCRIPTION_MONTHLY_QUOTA", "100"))
PAST_DUE_GRACE_SECONDS = 3 * 24 * 3600  # plan: past_due grace 3 days

_lock = threading.RLock()  # reentrant: charge() -> balance() nests
# key_hash -> license record
_licenses = {}
# idempotency sets
_seen_event_ids = set()
_seen_checkout_ids = set()
# charge idempotency: "<key_hash>:<client Idempotency-Key>" already charged
_seen_charge_keys = set()


def _hash_key(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _now():
    return time.time()


def _parse_ts(value):
    """Parse ISO-8601 / epoch values defensively; return epoch float or None."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _append(record):
    record = dict(record)
    record["ts"] = _now()
    with open(BILLING_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def _get_or_create_license(license_id, key, email, product_id):
    kh = _hash_key(key) if key else None
    rec = _licenses.get(kh) if kh else None
    if rec is None and license_id:
        for r in _licenses.values():
            if r.get("license_id") == license_id:
                rec = r
                break
    if rec is None:
        rec = {
            "license_id": license_id,
            "key_hash": kh,
            "key_last4": (key or "")[-4:],
            "email": email,
            "product_id": product_id,
            "subscription_status": None,   # active/canceled/expired/...
            "period_start": None,
            "period_end": None,
            "period_used": 0,
            "credits": 0,
            "frozen": False,
        }
        if kh:
            _licenses[kh] = rec
    else:
        if license_id and not rec.get("license_id"):
            rec["license_id"] = license_id
        if email:
            rec["email"] = email
        if product_id:
            rec["product_id"] = product_id
    return rec


def _extract_license_keys(obj):
    """Pull (license_id, key) pairs out of a Creem event object, defensively.
    Official shape (docs.creem.io/code/webhooks): checkout.completed carries
    `license_keys: [{id, key, status, ...}]`; subscription events may carry
    `license` / `license_keys` on the subscription or nested checkout."""
    found = []

    def scan(o):
        if isinstance(o, dict):
            lks = o.get("license_keys")
            if isinstance(lks, list):
                for lk in lks:
                    if isinstance(lk, dict) and lk.get("key"):
                        found.append((lk.get("id"), lk["key"]))
            lic = o.get("license")
            if isinstance(lic, dict) and lic.get("key"):
                found.append((lic.get("id"), lic["key"]))
            for v in o.values():
                scan(v)
        elif isinstance(o, list):
            for v in o:
                scan(v)

    scan(obj)
    # dedupe preserving order
    seen, out = set(), []
    for lid, key in found:
        if key not in seen:
            seen.add(key)
            out.append((lid, key))
    return out


def _extract(obj, *paths):
    for path in paths:
        cur = obj
        ok = True
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, ""):
            return cur
    return None


def _apply_event(event_type, obj, event_id, checkout_id, replay=False):
    """Mutate in-memory state for one event. Returns a summary dict.
    Caller handles idempotency bookkeeping and file append."""
    email = _extract(obj, "customer.email", "customer_email", "email")
    product_id = _extract(obj, "product.id", "product_id", "productId")
    keys = _extract_license_keys(obj)
    summary = {"event_type": event_type, "licenses": len(keys)}

    def each_license(fn):
        for lid, key in keys:
            rec = _get_or_create_license(lid, key, email, product_id)
            fn(rec)

    if event_type == "subscription.paid":
        period_start = _parse_ts(_extract(
            obj, "current_period_start_date", "current_period_start",
            "period_start"))
        period_end = _parse_ts(_extract(
            obj, "current_period_end_date", "current_period_end",
            "period_end"))

        def activate(rec):
            new_period = (period_start is not None
                          and rec.get("period_start") != period_start)
            rec["subscription_status"] = "active"
            rec["period_start"] = period_start
            rec["period_end"] = period_end
            if new_period or rec.get("period_used") is None:
                rec["period_used"] = 0
            rec["frozen"] = False
        each_license(activate)
        summary["action"] = "subscription_activated"

    elif event_type in ("subscription.canceled", "subscription.expired",
                        "subscription.unpaid", "subscription.paused",
                        "subscription.scheduled_cancel"):
        status = event_type.split(".", 1)[1]

        def deactivate(rec):
            rec["subscription_status"] = status
        each_license(deactivate)
        summary["action"] = "subscription_" + status

    elif event_type == "subscription.past_due":
        def past_due(rec):
            rec["subscription_status"] = "past_due"
        each_license(past_due)
        summary["action"] = "subscription_past_due_grace"

    elif event_type == "checkout.completed":
        # Subscription checkouts also emit checkout.completed; only grant
        # credits for the credit-pack product (or unknown product when a
        # billing type says one_time). Subscription activation is driven by
        # subscription.paid per official guidance.
        billing_type = _extract(obj, "product.billing_type",
                                "billing_type") or ""
        is_pack = (
            (CREDIT_PACK_PRODUCT_ID and product_id == CREDIT_PACK_PRODUCT_ID)
            or (not SUBSCRIPTION_PRODUCT_ID
                and str(billing_type).lower() in ("one_time", "one-time"))
            or (CREDIT_PACK_PRODUCT_ID == "" and SUBSCRIPTION_PRODUCT_ID == ""
                and str(billing_type).lower() in ("one_time", "one-time"))
        )
        if is_pack:
            def grant(rec):
                rec["credits"] = int(rec.get("credits") or 0) + CREDIT_PACK_CREDITS
            each_license(grant)
            summary["action"] = f"credits_granted+{CREDIT_PACK_CREDITS}"
        else:
            # still register the license so the key is known
            each_license(lambda rec: None)
            summary["action"] = "checkout_registered"

    elif event_type == "refund.created":
        def revoke(rec):
            rec["subscription_status"] = "refunded"
            rec["credits"] = 0
        each_license(revoke)
        summary["action"] = "refund_revoked"

    elif event_type == "dispute.created":
        def freeze(rec):
            rec["frozen"] = True
        each_license(freeze)
        summary["action"] = "dispute_frozen"

    elif event_type in ("checkout.failed", "checkout.expired",
                        "checkout.canceled", "payment.failed",
                        "subscription.payment_failed"):
        # Failure events never grant credits and never deduct anything.
        # Deliberately no license registration/mutation here, and
        # handle_webhook only marks checkout ids seen for
        # checkout.completed, so a later successful checkout with the
        # same checkout id still grants.
        summary["action"] = "failure_no_charge"

    else:
        summary["action"] = "ignored"

    return summary


def handle_webhook(raw_body, signature_header):
    """Verify + process one Creem webhook delivery.
    Returns (http_status, response_dict)."""
    secret = os.environ.get("CREEM_WEBHOOK_SECRET", "")
    if not secret:
        return 503, {"ok": False, "error": "webhook secret not configured"}
    expected = hmac.new(secret.encode("utf-8"), raw_body,
                        hashlib.sha256).hexdigest()
    provided = (signature_header or "").strip()
    if not provided or not hmac.compare_digest(expected, provided):
        return 401, {"ok": False, "error": "invalid signature"}
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return 400, {"ok": False, "error": "invalid json"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "payload must be a json object"}

    event_id = payload.get("id") or payload.get("event_id") or ""
    if not event_id:
        # Layer-3 idempotency fallback: a delivery without any event id
        # would otherwise bypass dedupe entirely. Identical bytes are
        # the same delivery retried, so hash the raw body as the id.
        event_id = "payload-sha256:" + hashlib.sha256(raw_body).hexdigest()
    event_type = (payload.get("eventType") or payload.get("event_type")
                  or payload.get("type") or "")
    obj = payload.get("object") or payload.get("data") or {}
    if not isinstance(obj, dict):
        obj = {}
    checkout_id = (_extract(obj, "id", "checkout.id", "checkout_id")
                   if event_type == "checkout.completed" else None)

    with _lock:
        # Layer-1 idempotency: same event id (auto-retries keep the id).
        if event_id and event_id in _seen_event_ids:
            return 200, {"ok": True, "duplicate": True, "layer": "event_id"}
        # Layer-2 idempotency: manual resends get a NEW event id, so the
        # checkout id must also dedupe credit grants.
        if (event_type == "checkout.completed" and checkout_id
                and checkout_id in _seen_checkout_ids):
            return 200, {"ok": True, "duplicate": True, "layer": "checkout_id"}

        summary = _apply_event(event_type, obj, event_id, checkout_id)
        if event_id:
            _seen_event_ids.add(event_id)
        if checkout_id:
            _seen_checkout_ids.add(checkout_id)
        _append({
            "kind": "webhook_event",
            "event_id": event_id,
            "event_type": event_type,
            "checkout_id": checkout_id,
            "summary": summary,
            # store the raw object minus plaintext license keys
            "object": _redact(obj),
        })
    return 200, {"ok": True, **summary}


def _redact(obj):
    """Deep-copy with license key plaintext replaced by hash+last4."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "key" and isinstance(v, str) and len(v) > 4:
                out[k] = {"sha256": _hash_key(v), "last4": v[-4:]}
            else:
                out[k] = _redact(v)
        return out
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


def authorize(api_key):
    """Decide whether a /scan call may proceed.
    Returns (allowed, http_status, reason, license_record_or_None).
    Does NOT deduct; call charge() after a successful scan."""
    if os.environ.get("SCANNER_REQUIRE_AUTH", "1") == "0":
        return True, 200, "auth_disabled", None
    if not api_key:
        return False, 401, "missing api key", None
    with _lock:
        rec = _licenses.get(_hash_key(api_key))
        if rec is None:
            return False, 401, "unknown api key", None
        if rec.get("frozen"):
            return False, 402, "license frozen (dispute)", rec
        now = _now()
        status = rec.get("subscription_status")
        period_end = rec.get("period_end")
        if status == "active" and (period_end is None or now <= period_end):
            if int(rec.get("period_used") or 0) < SUBSCRIPTION_QUOTA:
                return True, 200, "subscription", rec
            # quota exhausted -> fall through to credits
        if status == "past_due" and period_end is not None \
                and now <= period_end + PAST_DUE_GRACE_SECONDS:
            if int(rec.get("period_used") or 0) < SUBSCRIPTION_QUOTA:
                return True, 200, "subscription_grace", rec
        if int(rec.get("credits") or 0) > 0:
            return True, 200, "credits", rec
        if status in ("active", "past_due"):
            return False, 402, "quota exhausted", rec
        return False, 402, "no active subscription or credits", rec


def balance(api_key, reason):
    """Current remaining quota/credits without deducting anything.
    Used for failed scans so the response can show the untouched
    balance alongside charged=False."""
    if not api_key or os.environ.get("SCANNER_REQUIRE_AUTH", "1") == "0":
        return {}
    with _lock:
        rec = _licenses.get(_hash_key(api_key))
        if rec is None:
            return {}
        if reason in ("subscription", "subscription_grace"):
            return {"charge_kind": "subscription_quota",
                    "remaining": SUBSCRIPTION_QUOTA
                    - int(rec.get("period_used") or 0)}
        return {"charge_kind": "credits",
                "remaining": int(rec.get("credits") or 0)}


def charge(api_key, reason, idempotency_key=None):
    """Deduct one scan after success. Returns remaining info dict.

    Idempotency: when the client sends an Idempotency-Key, the same
    (license, key) pair charges at most once — retries return
    duplicate=True with the current balance and deduct nothing.
    Guards: never deduct below zero / past quota, and a failed
    billing.jsonl append rolls the in-memory deduction back."""
    if not api_key or os.environ.get("SCANNER_REQUIRE_AUTH", "1") == "0":
        return {"charged": False}
    kh = _hash_key(api_key)
    scoped = f"{kh}:{idempotency_key}" if idempotency_key else None
    with _lock:
        rec = _licenses.get(kh)
        if rec is None:
            return {"charged": False}
        if scoped and scoped in _seen_charge_keys:
            out = {"charged": False, "duplicate": True}
            out.update(balance(api_key, reason))
            return out
        if reason in ("subscription", "subscription_grace"):
            if int(rec.get("period_used") or 0) >= SUBSCRIPTION_QUOTA:
                return {"charged": False, "reason": "quota exhausted",
                        "charge_kind": "subscription_quota",
                        "remaining": 0}
            rec["period_used"] = int(rec.get("period_used") or 0) + 1
            remaining = SUBSCRIPTION_QUOTA - rec["period_used"]
            kind = "subscription_quota"
            undo = lambda: rec.__setitem__(
                "period_used", int(rec.get("period_used") or 0) - 1)
        else:
            if int(rec.get("credits") or 0) <= 0:
                return {"charged": False,
                        "reason": "insufficient credits",
                        "charge_kind": "credits", "remaining": 0}
            rec["credits"] = int(rec.get("credits") or 0) - 1
            remaining = rec["credits"]
            kind = "credits"
            undo = lambda: rec.__setitem__(
                "credits", int(rec.get("credits") or 0) + 1)
        try:
            _append({
                "kind": "charge",
                "license_id": rec.get("license_id"),
                "key_hash": kh,
                "key_last4": rec.get("key_last4"),
                "charge_kind": kind,
                "remaining": remaining,
                "idempotency_key": idempotency_key,
            })
        except Exception:
            undo()
            return {"charged": False, "reason": "billing write failed",
                    "charge_kind": kind}
        if scoped:
            _seen_charge_keys.add(scoped)
        return {"charged": True, "charge_kind": kind, "remaining": remaining}


def load_state():
    """Replay billing.jsonl to rebuild in-memory state at startup.

    Idempotent: state is reset first, so calling load_state() twice
    yields the same balances (no double grant/charge on re-replay)."""
    with _lock:
        _licenses.clear()
        _seen_event_ids.clear()
        _seen_checkout_ids.clear()
        _seen_charge_keys.clear()
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except OSError:
        pass
    if not os.path.exists(BILLING_FILE):
        # One-time migration: adopt a legacy billing.jsonl left in the
        # script dir (pre-persistent-disk location) if one is present.
        legacy = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "billing.jsonl")
        if legacy != BILLING_FILE and os.path.exists(legacy):
            try:
                with open(legacy, "rb") as src, \
                        open(BILLING_FILE, "wb") as dst:
                    dst.write(src.read())
            except OSError:
                pass
    if not os.path.exists(BILLING_FILE):
        return
    with _lock:
        with open(BILLING_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("kind") == "webhook_event":
                    eid = rec.get("event_id")
                    cid = rec.get("checkout_id")
                    # Replay-side idempotency, mirroring handle_webhook
                    # Layer-1/Layer-2: a duplicated grant line in the
                    # file (retry artifact, manual resend, file merge)
                    # must not grant credits twice.
                    if eid and eid in _seen_event_ids:
                        continue
                    if (rec.get("event_type") == "checkout.completed"
                            and cid and cid in _seen_checkout_ids):
                        if eid:
                            _seen_event_ids.add(eid)
                        continue
                    if eid:
                        _seen_event_ids.add(eid)
                    if cid:
                        _seen_checkout_ids.add(cid)
                    # NOTE: replay uses redacted objects (keys hashed), so
                    # license records are rebuilt from stored summaries only
                    # where possible; plaintext keys are never persisted.
                    _replay_event(rec)
                elif rec.get("kind") == "charge":
                    _replay_charge(rec)


def _replay_event(rec):
    obj = rec.get("object") or {}
    # redacted license keys arrive as {"sha256": ..., "last4": ...}; rebuild
    # license stubs keyed by hash so authorize() still works after restart.
    def scan(o):
        if isinstance(o, dict):
            k = o.get("key")
            if isinstance(k, dict) and k.get("sha256"):
                kh = k["sha256"]
                if kh not in _licenses:
                    _licenses[kh] = {
                        "license_id": o.get("id"),
                        "key_hash": kh,
                        "key_last4": k.get("last4", ""),
                        "email": None, "product_id": None,
                        "subscription_status": None,
                        "period_start": None, "period_end": None,
                        "period_used": 0, "credits": 0, "frozen": False,
                    }
            for v in o.values():
                scan(v)
        elif isinstance(o, list):
            for v in o:
                scan(v)
    scan(obj)
    # re-apply state transitions using stored summary action
    action = (rec.get("summary") or {}).get("action", "")
    event_type = rec.get("event_type", "")
    period_start = _parse_ts(_extract(
        obj, "current_period_start_date", "current_period_start",
        "period_start"))
    period_end = _parse_ts(_extract(
        obj, "current_period_end_date", "current_period_end", "period_end"))
    for rec_lic in _licenses.values():
        pass  # transitions below apply to licenses in this event only
    # find hashes present in this event
    hashes = []

    def collect(o):
        if isinstance(o, dict):
            k = o.get("key")
            if isinstance(k, dict) and k.get("sha256"):
                hashes.append(k["sha256"])
            for v in o.values():
                collect(v)
        elif isinstance(o, list):
            for v in o:
                collect(v)
    collect(obj)
    # Dedupe hashes: the same license key can appear several times in
    # one event object (license_keys + license + nested checkout copy).
    # Live _extract_license_keys dedupes by key; replay must too, or a
    # single grant is applied once per occurrence after a restart.
    hashes = list(dict.fromkeys(hashes))
    # Grant amount: prefer the amount recorded at grant time in the
    # summary action ("credits_granted+10") so a later env change to
    # CREEM_CREDIT_PACK_CREDITS cannot rewrite historical balances.
    grant_amount = CREDIT_PACK_CREDITS
    if action.startswith("credits_granted+"):
        try:
            grant_amount = int(action.split("+", 1)[1])
        except (ValueError, IndexError):
            pass
    for kh in hashes:
        lic = _licenses.get(kh)
        if lic is None:
            continue
        if event_type == "subscription.paid":
            if period_start is not None and lic.get("period_start") != period_start:
                lic["period_used"] = 0
            lic["subscription_status"] = "active"
            lic["period_start"] = period_start
            lic["period_end"] = period_end
            lic["frozen"] = False
        elif event_type.startswith("subscription.") and event_type != "subscription.paid":
            lic["subscription_status"] = event_type.split(".", 1)[1]
        elif action.startswith("credits_granted"):
            lic["credits"] = int(lic.get("credits") or 0) + grant_amount
        elif event_type == "refund.created":
            lic["subscription_status"] = "refunded"
            lic["credits"] = 0
        elif event_type == "dispute.created":
            lic["frozen"] = True


def _replay_charge(rec):
    # rebuild charge idempotency keys so retries stay deduped
    # across restarts
    ikey = rec.get("idempotency_key")
    kh = rec.get("key_hash")
    if ikey and kh:
        scoped = f"{kh}:{ikey}"
        if scoped in _seen_charge_keys:
            return  # duplicated charge line: deduct at most once
        _seen_charge_keys.add(scoped)
    last4 = rec.get("key_last4")
    lid = rec.get("license_id")
    # Match by key_hash first (exact, stored on every charge record);
    # fall back to license_id, then last4 only when neither is known.
    # The old lid-only match silently skipped the deduction whenever
    # the replayed license stub had no license_id.
    lic = _licenses.get(kh) if kh else None
    if lic is None:
        for cand in _licenses.values():
            if (lid and cand.get("license_id") == lid) or \
                    (not lid and not kh
                     and cand.get("key_last4") == last4):
                lic = cand
                break
    if lic is not None:
        if rec.get("charge_kind") == "subscription_quota":
            lic["period_used"] = int(lic.get("period_used") or 0) + 1
        else:
            lic["credits"] = max(0, int(lic.get("credits") or 0) - 1)
