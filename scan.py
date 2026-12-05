#!/usr/bin/env python3
"""
FeedTriCheck Lead Engine v1
===========================
Scans public product pages of real Shopify / WooCommerce stores and compares
what a human sees on the page (visible price / availability) against what
Google reads (JSON-LD / microdata offers). Stores with real, measured
mismatches are warm leads for FeedTriCheck.

Usage:
    python3 scan.py --stores stores.txt --out results.json
    python3 scan.py --stores stores.txt --out results.json --limit 3   # smoke test
    python3 scan.py --stores stores.txt --out results.json --per-store 3 --delay 1.0

Politeness rules (hard-coded, do not remove):
  * Normal browser User-Agent, sequential requests, --delay between fetches.
  * No login, no CAPTCHA/bot-wall bypass. A blocked page is recorded and skipped.
  * Only facts actually extracted are reported. A mismatch is judged ONLY when
    both sides were really extracted from the same page.

Judgment classes: price_mismatch, availability_mismatch, currency_mismatch,
missing_structured_data, none.
"""

import argparse
import gzip
import http.client
import io
import json
import re
import sys
import time
from datetime import date
from urllib.parse import urljoin, urlparse
import urllib.request
import urllib.error

from lxml import html as lxml_html

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

MONEY_RE = re.compile(
    r"(USD|EUR|GBP|AUD|CAD|NZD|CHF|JPY|CNY|HKD|SGD|SEK|DKK|NOK|PLN|[$€£¥₹])\s*"
    r"(\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{2})?|\d+(?:[.,]\d{2})?|\d+)(?!\d)"
    r"|(\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{2})?|\d+(?:[.,]\d{2})?|\d+)(?!\d)\s*"
    r"(USD|EUR|GBP|AUD|CAD|NZD|CHF|JPY|CNY|HKD|SGD|SEK|DKK|NOK|[$€£¥₹])"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
DOLLAR_FAMILY = {"USD", "AUD", "CAD", "NZD", "HKD", "SGD"}
SYMBOL_TO_ISO = {"€": "EUR", "£": "GBP"}  # only unambiguous symbols

# ---------------------------------------------------------------- fetch ----

def _read_body(resp):
    """Read a response body in 64KB chunks.

    Returns (raw_bytes, truncated). On http.client.IncompleteRead the
    bytes received so far are kept (resp.read() would have discarded
    them); truncated=True tells the caller the body is short.
    """
    chunks = []
    try:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    except http.client.IncompleteRead as e:
        if e.partial:
            chunks.append(e.partial)
        return b"".join(chunks), True
    return b"".join(chunks), False


def _fetch_once(url, timeout, headers):
    """One raw request. Returns dict(status, final_url, raw, truncated,
    error). raw is None when nothing usable was received."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, truncated = _read_body(resp)
            return {"status": resp.status, "final_url": resp.geturl(),
                    "headers": resp.headers, "raw": raw,
                    "truncated": truncated, "error": None}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "final_url": url, "headers": None,
                "raw": None, "truncated": False,
                "error": f"HTTP {e.code}"}
    except Exception as e:  # DNS, timeout, SSL, connection reset...
        return {"status": None, "final_url": url, "headers": None,
                "raw": None, "truncated": False,
                "error": f"{type(e).__name__}: {str(e)[:120]}"}


def _decode_fetch(r, raw):
    """Decode a complete raw body (gzip-aware) into the public fetch
    result shape. Assumes raw is a complete body."""
    headers = r["headers"]
    if headers is not None and headers.get("Content-Encoding") == "gzip":
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        charset = headers.get_content_charset() or "utf-8"
    else:
        charset = (headers.get_content_charset()
                   if headers is not None else None) or "utf-8"
    return {"status": r["status"], "final_url": r["final_url"],
            "html": raw.decode(charset, errors="replace"), "error": None}


def _fetch_curl(url, timeout):
    """Last-resort fetch via the curl binary.

    2026-11-15, ColourPop: urllib (and sometimes urllib3) connections
    are cut mid-body by the server edge while curl completes 5/5 —
    same URL, same headers, HTTP/1.1. curl drains the stream in a way
    the edge tolerates. Used ONLY after every urllib attempt failed
    with a truncation, never for normal pages. Returns the public
    fetch result shape, or None when curl is unavailable / failed.
    """
    try:
        import subprocess
        proc = subprocess.run(
            ["curl", "-sS", "-L", "--compressed", "-m", str(timeout),
             "-A", UA,
             "-H", "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
             "-H", "Accept-Language: en-US,en;q=0.9",
             "-w", "\n__FETCH_STATUS__:%{http_code}:%{url_effective}",
             url],
            capture_output=True, timeout=timeout + 5)
    except (FileNotFoundError, OSError):
        return None
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout or b""
    head, sep, tail = out.rpartition(b"\n__FETCH_STATUS__:")
    if not sep:
        return None
    try:
        status_s, _, effective = tail.decode("ascii", "replace").partition(":")
        status = int(status_s)
    except ValueError:
        return None
    if not (200 <= status < 300) or not head:
        return None
    return {"status": status, "final_url": effective or url,
            "html": head.decode("utf-8", errors="replace"), "error": None}


def _base_headers(identity=False):
    h = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    h["Accept-Encoding"] = "identity" if identity else "gzip"
    return h


def fetch(url, timeout=18):
    """Fetch a page, tolerating truncated (chunked) responses.

    2026-11-15, ColourPop: runs died with IncompleteRead at random
    cut points (~61KB, ~741KB, ~1MB) while plain curl got HTTP 200 with
    the full 1,168,203-byte body — the stream is flaky, not capped, and
    the server ignores Range (answers 200, no Accept-Ranges). Strategy:
    read in 64KB chunks so a truncation keeps its partial body; retry
    the full fetch on fresh connections (a later attempt often
    completes); then resume the longest identity partial with Range
    requests for servers that honour it; as a last resort the curl
    binary, which drains this edge where urllib stalls (5/5 on
    ColourPop vs urllib 0/N). A body is only returned when
    a read completed without truncation; otherwise the page is reported
    as an error and never judged from a truncated page.
    """
    r = _fetch_once(url, timeout, _base_headers())
    if r["error"] is not None:
        return {"status": r["status"], "final_url": r["final_url"],
                "html": None, "error": r["error"]}
    if not r["truncated"]:
        return _decode_fetch(r, r["raw"])

    # Truncated. A gzip partial cannot be resumed (its bytes are a
    # truncated gzip stream), so the retry rounds use identity encoding
    # and keep the longest usable partial for a Range resume.
    seen = len(r["raw"] or b"")
    raw = b""
    for _ in range(3):
        time.sleep(0.5)
        r = _fetch_once(url, timeout, _base_headers(identity=True))
        if r["error"] is not None:
            continue
        if not r["truncated"]:
            return _decode_fetch(r, r["raw"])
        if len(r["raw"] or b"") > len(raw):
            raw = r["raw"]
        seen = max(seen, len(r["raw"] or b""))

    # Range resume from the longest identity partial.
    for _round in range(3):
        if not raw:
            break
        headers = _base_headers(identity=True)
        headers["Range"] = f"bytes={len(raw)}-"
        r = _fetch_once(url, timeout, headers)
        if r["error"] is not None:
            break
        if r["status"] == 206:
            raw += r["raw"]
            if not r["truncated"]:
                return _decode_fetch(r, raw)
        elif r["status"] == 200:
            # Server ignored Range: another full-body attempt.
            if not r["truncated"]:
                return _decode_fetch(r, r["raw"])
            if len(r["raw"] or b"") > len(raw):
                raw = r["raw"]
            seen = max(seen, len(r["raw"] or b""))
        else:
            break

    # Last resort: the curl binary drains this edge where urllib stalls.
    curled = _fetch_curl(url, timeout)
    if curled is not None:
        return curled
    return {"status": None, "final_url": url, "html": None,
            "error": (f"IncompleteRead: stream cut after "
                      f"{max(seen, len(raw))} bytes, resume failed")}


def parse_html(text):
    try:
        return lxml_html.fromstring(text)
    except Exception:
        return None


_SKIP_TAGS = ("script", "style", "noscript", "template")


def _visible_text(el):
    """text_content() minus script/style/template noise (hidden theme
    templates and JS strings otherwise pollute price/stock extraction)."""
    parts = []
    for node in el.iter():
        if node.tag in _SKIP_TAGS:
            continue
        if node.text:
            parts.append(node.text)
        if node.tail:
            parts.append(node.tail)
    return " ".join(" ".join(parts).split())

# ------------------------------------------------------------- numbers -----

def normalize_number(tok):
    """'1,299.00' -> 1299.0 ; '1.299,00' -> 1299.0 ; '49,00' -> 49.0"""
    if tok is None:
        return None
    tok = str(tok).replace(" ", "").replace("\u00a0", "").strip()
    if not tok:
        return None
    if "," in tok and "." in tok:
        if tok.rfind(",") > tok.rfind("."):
            tok = tok.replace(".", "").replace(",", ".")
        else:
            tok = tok.replace(",", "")
    elif "," in tok:
        parts = tok.split(",")
        if len(parts) == 2 and len(parts[-1]) == 2:
            tok = tok.replace(",", ".")
        else:
            tok = tok.replace(",", "")
    try:
        return round(float(tok), 2)
    except ValueError:
        return None


def money_from_text(text):
    """Return (amount, currency_token) for the first money-looking token.

    A trailing-currency match must not swallow the "$" that begins the
    real $-led amount: price blocks such as "2200 $22.00 Unit price / per"
    (2026-11-16, Farmacy batch-25) carry the cents value 2200 ahead of
    the real price $22.00; MONEY_RE's trailing-currency alternative would
    otherwise match "2200 $" first and report a false price_mismatch.
    When that symbol is directly followed by digits, re-read from it.
    """
    if not text:
        return None, None
    m = MONEY_RE.search(text)
    if not m:
        return None, None
    if m.group(1) is not None:
        return normalize_number(m.group(2)), m.group(1)
    cur = m.group(4)
    if cur in "$€£¥₹":
        i = text.find(cur, m.start(3))
        if i != -1 and i + 1 < len(text) and text[i + 1].isdigit():
            m2 = MONEY_RE.search(text, i)
            if m2 is not None and m2.group(1) is not None:
                return normalize_number(m2.group(2)), m2.group(1)
    return normalize_number(m.group(3)), m.group(4)

# --------------------------------------------------------- structured ------

def _norm_type(t):
    """Schema.org @type may be a bare name ("Offer") or a full URL
    ("http://schema.org/Offer", "https://schema.org/Offer#Offer").
    Compare on the trailing segment so both forms match.
    (2026-11-15, Catbird: Magento emits full-URL @type; the old exact
    match missed its priced offers and reported missing_structured_data.)"""
    if not t or not isinstance(t, str):
        return t
    return t.rstrip("/").split("/")[-1].split("#")[-1]


def _walk(obj, out):
    if isinstance(obj, dict):
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if "Product" in [_norm_type(x) for x in types if x]:
            out.append(obj)
        for v in obj.values():
            _walk(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, out)


def _norm_item_condition(v):
    """2026-11-30 fix111: normalize a schema.org itemCondition value
    (bare token "NewCondition", full URL
    "https://schema.org/NewCondition", or a dict carrying @id/@type)
    to its trailing token, mirroring the availability normalization
    in _offer_from_dict. Empty / unusable values become None.
    Annotation-layer only."""
    if isinstance(v, dict):
        v = v.get("@id") or v.get("@type") or v.get("name")
    if not isinstance(v, str):
        return None
    v = v.strip().rstrip("/").split("/")[-1].split("#")[-1].strip()
    return v or None


def _norm_adult_value(v):
    """2026-12-01 fix135: normalize an adult-flag value (JSON
    boolean, "yes"/"no"/"true"/"false" text, schema.org
    enumeration URL ".../SexualContentConsideration", or a
    dict carrying @id/@type/name) to a lowercased token.
    Empty / unusable values become None; present-but-
    unsupported values (numbers, free text) are kept as
    strings so invalid_adult_annotation() can flag them.
    Annotation-layer only."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dict):
        v = v.get("@id") or v.get("@type") or v.get("name")
    if isinstance(v, (int, float)):
        return str(v).strip().lower() or None
    if not isinstance(v, str):
        return None
    v = v.strip().rstrip("/").split("/")[-1].split("#")[-1].strip()
    return v.lower() or None


def _norm_energy_class(v):
    """2026-12-01 fix137: normalize an energy efficiency
    class value (GMC text "A+".."G", schema.org
    EUEnergyEfficiencyEnumeration member name/URL
    "EUEnergyEfficiencyCategoryA3Plus".."..G", or a dict
    carrying @id/@type/name) to the GMC text form ("A+++",
    "A++", "A+", "A".."G"). Empty / unusable values become
    None; present-but-unsupported values are kept
    (uppercased last segment) so
    invalid_energy_efficiency_annotation() can flag them.
    Annotation-layer only."""
    if isinstance(v, dict):
        v = v.get("@id") or v.get("@type") or v.get("name")
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return str(v).strip() or None
    if not isinstance(v, str):
        return None
    v = v.strip().rstrip("/").split("/")[-1].split("#")[-1].strip()
    if not v:
        return None
    enum_map = {
        "EUEnergyEfficiencyCategoryA3Plus": "A+++",
        "EUEnergyEfficiencyCategoryA2Plus": "A++",
        "EUEnergyEfficiencyCategoryA1Plus": "A+",
        "EUEnergyEfficiencyCategoryA": "A",
        "EUEnergyEfficiencyCategoryB": "B",
        "EUEnergyEfficiencyCategoryC": "C",
        "EUEnergyEfficiencyCategoryD": "D",
        "EUEnergyEfficiencyCategoryE": "E",
        "EUEnergyEfficiencyCategoryF": "F",
        "EUEnergyEfficiencyCategoryG": "G",
    }
    if v in enum_map:
        return enum_map[v]
    return v.upper()


def _norm_size_system(v):
    """2026-12-03 fix138: normalize a size system value (GMC feed
    text "US"/"EU"/"MEX"..., schema.org
    WearableSizeSystemEnumeration member name/URL
    "WearableSizeSystemUS".."..Europe"/"..MX", or a dict
    carrying @id/@type/name) to the GMC feed form ("AU", "BR",
    "CN", "DE", "EU", "FR", "IT", "JP", "MEX", "UK", "US").
    Empty / unusable values become None; present-but-unsupported
    values are kept (uppercased last segment) so
    invalid_size_system_annotation() can flag them.
    Annotation-layer only."""
    if isinstance(v, dict):
        v = v.get("@id") or v.get("@type") or v.get("name")
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return str(v).strip() or None
    if not isinstance(v, str):
        return None
    v = v.strip().rstrip("/").split("/")[-1].split("#")[-1].strip()
    if not v:
        return None
    enum_map = {
        "WearableSizeSystemAU": "AU",
        "WearableSizeSystemBR": "BR",
        "WearableSizeSystemCN": "CN",
        "WearableSizeSystemDE": "DE",
        "WearableSizeSystemEurope": "EU",
        "WearableSizeSystemFR": "FR",
        "WearableSizeSystemIT": "IT",
        "WearableSizeSystemJP": "JP",
        "WearableSizeSystemMX": "MEX",
        "WearableSizeSystemUK": "UK",
        "WearableSizeSystemUS": "US",
        "MX": "MEX",
        "EUROPE": "EU",
    }
    if v in enum_map:
        return enum_map[v]
    vu = v.upper()
    if vu in enum_map:
        return enum_map[vu]
    return vu


def _offer_from_dict(o):
    if not isinstance(o, dict):
        return None
    t = o.get("@type")
    types = t if isinstance(t, list) else [t]
    if not any(_norm_type(x) in ("Offer", "AggregateOffer") for x in types if x):
        return None
    price = o.get("price", o.get("lowPrice"))
    currency = o.get("priceCurrency")
    if price is None:
        # 2026-11-17, Soylent batch-45: Yoast SEO emits the Offer price
        # inside priceSpecification (UnitPriceSpecification) instead of a
        # top-level "price" — the old code returned None and the page was
        # wrongly reported missing_structured_data although the offer
        # ($35.00 / OutOfStock) was fully present.
        spec = o.get("priceSpecification")
        specs = spec if isinstance(spec, list) else [spec] if spec else []
        for s in specs:
            if isinstance(s, dict) and s.get("price") is not None:
                price = s.get("price")
                currency = currency or s.get("priceCurrency")
                break
    if price is None:
        return None
    avail = o.get("availability") or ""
    avail = avail.rstrip("/").split("/")[-1] if avail else None
    # 2026-11-30 fix111: record the Offer itemCondition so
    # invalid_condition_annotation() can flag priced Products whose
    # filled condition value is outside the official schema.org
    # mapping set (GMC condition attribute, Help 6324469 —
    # annotation only, judgment unchanged).
    cond = _norm_item_condition(o.get("itemCondition"))
    # 2026-11-27 fix28: record whether this offer carries a
    # priceSpecification (UnitPriceSpecification). Subscription stores
    # that publish only a bare price give agents/crawlers no way to
    # tell the subscribe price from the one-time price (CatalogScan
    # 100-store scan: 94% of subscription stores lack it, C-grade
    # vendor source — annotation only, judgment unchanged).
    # 2026-11-27 fix44: an AggregateOffer carries a price RANGE
    # (lowPrice..highPrice); only lowPrice was kept as "price", so a
    # visible price inside the range (batch-91 Positive Grid Spark 2:
    # visible $244, aggregate $239..$244 across 4 variants) read as a
    # mismatch against the low end alone. Keep high_price alongside;
    # judge_all is unchanged (annotation only via
    # aggregate_range_annotation).
    high = o.get("highPrice")
    # 2026-11-28 fix52: record whether this offer is an AggregateOffer
    # so aggregate_offer_annotation() can flag range-pricing itself
    # as a merchant risk (Debutify/AEOuse: variants must not be
    # represented by an AggregateOffer range in place of a single
    # price; annotation only, judgment unchanged).
    is_agg = any(_norm_type(x) == "AggregateOffer" for x in types if x)
    return {"price": normalize_number(price)
            if not isinstance(price, (int, float))
            else round(float(price), 2),
            # 2026-12-01 fix118: keep the raw price value so
            # invalid_price_format_annotation() can flag a present
            # but malformed amount (comma / symbol / letters /
            # NaN) that normalization would otherwise hide
            # (GMC Price help 6324371 — annotation only).
            "price_raw": price,
            "high_price": (normalize_number(high)
                           if high is not None
                           and not isinstance(high, (int, float))
                           else round(float(high), 2)
                           if high is not None else None),
            "currency": currency, "availability": avail,
            "item_condition": cond,
            "is_aggregate": is_agg,
            "has_price_specification": bool(o.get("priceSpecification")),
            # 2026-11-30 fix112: keep the Offer priceValidUntil value
            # so expired_price_valid_until_annotation() can flag a
            # priced Product whose validity date is already past
            # (GMC sale-price effective dates, Help family — annotation
            # only, judgment unchanged).
            "price_valid_until": (str(o.get("priceValidUntil")).strip()
                                  if o.get("priceValidUntil") else None),
            # 2026-11-30 fix116: keep the Offer availabilityStarts value
            # so missing_availability_date_annotation() can flag priced
            # preorder/backorder Products with no availability date
            # (GMC availability_date [availability_date] is Required
            # when availability is preorder, Help 7052112 — annotation
            # only, judgment unchanged).
            "availability_starts": (
                str(o.get("availabilityStarts")).strip()
                if o.get("availabilityStarts") else None)}


def _collect_offers(obj, offers, state):
    if isinstance(obj, dict):
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(_norm_type(x) in ("Product", "ProductGroup") for x in types if x):
            state["has_product"] = True
            for k in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin", "isbn"):
                if obj.get(k) and not state.get("gtin"):
                    state["gtin"] = str(obj[k])
            # 2026-11-27 fix29: capture the Product image (first one) so
            # image_gap() can flag missing / sub-500px images (GMC min
            # product image 500x500 from 2027-01-31, C-grade vendor
            # source — annotation only, judgment unchanged).
            img = obj.get("image")
            if img and not state.get("image"):
                if isinstance(img, list):
                    img = img[0] if img else None
                if isinstance(img, str):
                    state["image"] = {"url": img, "width": None,
                                      "height": None}
                elif isinstance(img, dict):
                    def _dim(v):
                        try:
                            return int(float(str(v).strip().rstrip("px")))
                        except Exception:
                            return None
                    state["image"] = {
                        "url": img.get("url") or img.get("contentUrl"),
                        "width": _dim(img.get("width")),
                        "height": _dim(img.get("height"))}
            # 2026-12-01 fix136: count Product images so
            # too_many_images_annotation() can flag priced Products
            # publishing more than 11 images (GMC allows 1 main
            # image_link + up to 10 additional_image_link, Help
            # 6324370, A-grade; schema.org Product.image —
            # annotation only). Keep the max count seen on any
            # single Product block so duplicate theme+app blocks
            # do not double-count. fix29 first-image capture
            # above is untouched.
            _img_raw = obj.get("image")
            if isinstance(_img_raw, list):
                _img_n = len([x for x in _img_raw if x])
            elif _img_raw:
                _img_n = 1
            else:
                _img_n = 0
            if _img_n > int(state.get("image_count") or 0):
                state["image_count"] = _img_n
            # 2026-11-29 fix93: capture whether the Product block
            # carries any description text so
            # missing_description_annotation() can flag priced
            # Products with none (GMC requires a description,
            # Help 9773429 family — annotation only).
            desc = obj.get("description")
            if isinstance(desc, str) and desc.strip():
                state["has_description"] = True
            # 2026-12-01 fix124: also keep the stripped length of
            # each Product description so
            # overlong_description_annotation() can flag priced
            # Products whose description exceeds the GMC
            # 5,000-character limit (Description help 6324468,
            # A-grade; schema.org Product.description —
            # annotation only). has_description above is
            # untouched, so fix93 behaviour is unchanged.
            if isinstance(desc, str) and desc.strip():
                state.setdefault("description_lengths", []).append(
                    len(desc.strip()))
            elif isinstance(desc, list):
                for _d in desc:
                    if isinstance(_d, str) and _d.strip():
                        state.setdefault(
                            "description_lengths", []).append(
                            len(_d.strip()))
            # 2026-11-29 fix94: capture whether the Product block
            # carries a brand (string or Brand/Organization with a
            # name) so missing_brand_annotation() can flag priced
            # Products with none (GMC requires brand for products
            # with a clearly associated brand, Help 6324351,
            # A-grade — annotation only).
            brand = obj.get("brand")
            if isinstance(brand, str) and brand.strip():
                state["has_brand"] = True
                # 2026-12-01 fix126: also keep the stripped length
                # of each Product brand so
                # overlong_brand_annotation() can flag priced
                # Products whose brand exceeds the GMC
                # 70-character limit (Brand help 6324351,
                # A-grade; schema.org Product.brand —
                # annotation only). has_brand above is
                # untouched, so fix94 behaviour is unchanged.
                state.setdefault("brand_lengths", []).append(
                    len(brand.strip()))
            elif isinstance(brand, dict):
                bname = brand.get("name")
                if isinstance(bname, str) and bname.strip():
                    state["has_brand"] = True
                    state.setdefault("brand_lengths", []).append(
                        len(bname.strip()))
            elif isinstance(brand, list):
                for _b in brand:
                    _bn = None
                    if isinstance(_b, str) and _b.strip():
                        _bn = _b
                    elif isinstance(_b, dict):
                        _x = _b.get("name")
                        if isinstance(_x, str) and _x.strip():
                            _bn = _x
                    if _bn is not None:
                        state["has_brand"] = True
                        state.setdefault(
                            "brand_lengths", []).append(
                            len(_bn.strip()))
            # 2026-11-30 fix97: capture whether the Product block
            # carries a name/title so missing_title_annotation()
            # can flag priced Products with none (GMC requires the
            # title attribute, Help 7052112 family, A-grade —
            # annotation only).
            nm = obj.get("name")
            if isinstance(nm, str) and nm.strip():
                state["has_title"] = True
            # 2026-12-01 fix123: also keep the Product name text
            # itself so overlong_title_annotation() can flag priced
            # Products whose title exceeds the GMC 150-character
            # limit (Title help 6324415, A-grade; schema.org
            # Product.name — annotation only). has_title above is
            # untouched, so fix97 behaviour is unchanged.
            if isinstance(nm, str) and nm.strip():
                state.setdefault("title_texts", []).append(nm)
            elif isinstance(nm, list):
                for _n in nm:
                    if isinstance(_n, str) and _n.strip():
                        state.setdefault("title_texts", []).append(_n)
            # 2026-11-30 fix111: capture the Product block's own
            # itemCondition value(s) so
            # invalid_condition_annotation() can flag filled values
            # outside the official mapping set at either level
            # (GMC condition attribute, Help 6324469; schema.org
            # Offer.itemCondition — annotation only).
            _pcond = _norm_item_condition(obj.get("itemCondition"))
            if _pcond:
                state.setdefault("item_conditions", []).append(_pcond)
            # 2026-11-30 fix102: capture whether the Product block
            # carries a landing-page url so missing_link_annotation()
            # can flag priced Products with none (GMC requires the
            # link attribute, Help 6324416, A-grade; schema.org
            # Offer.url — annotation only).
            purl = obj.get("url")
            if isinstance(purl, list):
                purl = next((x for x in purl
                             if isinstance(x, str) and x.strip()), None)
            if isinstance(purl, str) and purl.strip():
                state["has_link"] = True
                # 2026-11-30 fix107: keep the URL value itself so
                # invalid_link_url_annotation() can flag a present
                # but non-absolute link (annotation only).
                state.setdefault("link_urls", []).append(purl.strip())
            # 2026-11-30 fix95: capture whether the Product block
            # carries an MPN/SKU identifier so
            # missing_mpn_annotation() can flag priced Products with
            # neither GTIN nor MPN (GMC requires MPN for products
            # without a manufacturer-assigned GTIN, Help 6324482,
            # A-grade — annotation only).
            # 2026-11-30 fix96: placeholder values (N/A, NA, -, none,
            # null, TBD, unknown, not applicable) do not count as
            # identifiers (batch-207 Canada Pooch sku="N/A" was
            # counted as has_mpn, hiding the no-identifier shape).
            # 2026-11-30 fix115: also record has_sku separately so
            # missing_sku_annotation() can flag priced Products
            # with no SKU at all (GMC ID [id] Required, Help
            # 7052112 — annotation only).
            for k in ("mpn", "sku"):
                v = obj.get(k)
                if v is not None and str(v).strip() \
                        and not _is_placeholder_mpn(v):
                    state["has_mpn"] = True
                    if k == "mpn":
                        # 2026-12-01 fix127: keep the MPN length so
                        # overlong_mpn_annotation() can flag priced
                        # Products whose MPN exceeds the GMC MPN
                        # 70-character limit (MPN help 6324482,
                        # A-grade; schema.org Product.mpn —
                        # annotation only). Only the mpn key feeds
                        # this list; SKU maps to the GMC ID limit
                        # (fix125) and is tracked separately.
                        # has_mpn above is untouched, so fix95
                        # behaviour is unchanged.
                        state.setdefault("mpn_lengths", []).append(
                            len(str(v).strip()))
                    if k == "sku":
                        state["has_sku"] = True
                        # 2026-12-01 fix125: keep the SKU length so
                        # overlong_sku_annotation() can flag priced
                        # Products whose SKU exceeds the GMC ID
                        # 50-character limit (ID help 6324405,
                        # A-grade; schema.org Product.sku —
                        # annotation only). has_sku above is
                        # untouched, so fix115 behaviour is unchanged.
                        state.setdefault("sku_lengths", []).append(
                            len(str(v).strip()))
            # 2026-12-01 fix128: capture the Product block's
            # itemGroupID length(s) so
            # overlong_item_group_id_annotation() can flag priced
            # Products whose variant-group ID exceeds the GMC
            # item_group_id 50-character limit (Item group ID help
            # 6324507, A-grade; schema.org Product.itemGroupID —
            # annotation only).
            for k in ("itemGroupID", "item_group_id", "itemGroupId"):
                _igv = obj.get(k)
                if _igv is not None and str(_igv).strip():
                    state.setdefault("item_group_lengths", []).append(
                        len(str(_igv).strip()))
            # 2026-12-01 fix129: capture the Product block's color
            # length(s) so overlong_color_annotation() can flag
            # priced Products whose color exceeds the GMC color
            # 100-character total limit (Color help 6324487,
            # A-grade; schema.org Product.color — annotation
            # only). String or array of strings (dict entries
            # read via name), stripped before measuring.
            _col = obj.get("color")
            _cols = _col if isinstance(_col, list) else (
                [_col] if _col is not None else [])
            for _c in _cols:
                _cs = None
                if isinstance(_c, str) and _c.strip():
                    _cs = _c
                elif isinstance(_c, dict):
                    _x = _c.get("name")
                    if isinstance(_x, str) and _x.strip():
                        _cs = _x
                if _cs is not None:
                    state.setdefault("color_lengths", []).append(
                        len(_cs.strip()))
            # 2026-12-01 fix130: capture the Product block's size
            # length(s) so overlong_size_annotation() can flag
            # priced Products whose size exceeds the GMC size
            # 100-character limit (Size help 6324492, A-grade;
            # schema.org Product.size — annotation only).
            # String or array of strings (dict entries read via
            # name, else QuantitativeValue value), stripped
            # before measuring.
            _sz = obj.get("size")
            _szs = _sz if isinstance(_sz, list) else (
                [_sz] if _sz is not None else [])
            for _s in _szs:
                _ss = None
                if isinstance(_s, str) and _s.strip():
                    _ss = _s
                elif isinstance(_s, dict):
                    _x = _s.get("name")
                    if isinstance(_x, str) and _x.strip():
                        _ss = _x
                    else:
                        _v = _s.get("value")
                        if _v is not None and str(_v).strip():
                            _ss = str(_v)
                elif isinstance(_s, (int, float)):
                    _ss = str(_s)
                if _ss is not None:
                    state.setdefault("size_lengths", []).append(
                        len(_ss.strip()))
            # 2026-12-01 fix131: capture the Product block's
            # material length(s) so
            # overlong_material_annotation() can flag priced
            # Products whose material exceeds the GMC material
            # 200-character limit (Material help 6324410,
            # A-grade; schema.org Product.material — annotation
            # only). String or array of strings (dict entries
            # read via name), stripped before measuring.
            _mat = obj.get("material")
            _mats = _mat if isinstance(_mat, list) else (
                [_mat] if _mat is not None else [])
            for _m in _mats:
                _ms = None
                if isinstance(_m, str) and _m.strip():
                    _ms = _m
                elif isinstance(_m, dict):
                    _x = _m.get("name")
                    if isinstance(_x, str) and _x.strip():
                        _ms = _x
                if _ms is not None:
                    state.setdefault("material_lengths", []).append(
                        len(_ms.strip()))
            # 2026-12-01 fix132: capture the Product block's
            # pattern length(s) so
            # overlong_pattern_annotation() can flag priced
            # Products whose pattern exceeds the GMC pattern
            # 100-character limit (Pattern help 6324483,
            # A-grade; schema.org Product.pattern — annotation
            # only). String or array of strings (dict entries
            # read via name), stripped before measuring.
            _pat = obj.get("pattern")
            _pats = _pat if isinstance(_pat, list) else (
                [_pat] if _pat is not None else [])
            for _p in _pats:
                _ps = None
                if isinstance(_p, str) and _p.strip():
                    _ps = _p
                elif isinstance(_p, dict):
                    _x = _p.get("name")
                    if isinstance(_x, str) and _x.strip():
                        _ps = _x
                if _ps is not None:
                    state.setdefault("pattern_lengths", []).append(
                        len(_ps.strip()))
            # 2026-12-01 fix133: capture the Product block's
            # gender value(s) so invalid_gender_annotation()
            # can flag priced Products whose gender is not a
            # GMC supported value (Gender help 6324479,
            # A-grade; schema.org
            # Product.audience.suggestedGender — annotation
            # only). Read audience.suggestedGender (dict or
            # list) plus direct gender/suggestedGender keys;
            # schema.org enumeration URLs normalize to their
            # last path segment, lowercased.
            _gvals = []
            _aud = obj.get("audience")
            _auds = _aud if isinstance(_aud, list) else (
                [_aud] if _aud is not None else [])
            for _a in _auds:
                if isinstance(_a, dict):
                    _gvals.append(_a.get("suggestedGender"))
                elif isinstance(_a, str):
                    _gvals.append(_a)
            _gvals.append(obj.get("suggestedGender"))
            _gvals.append(obj.get("gender"))
            for _g in _gvals:
                if isinstance(_g, dict):
                    _g = _g.get("name") or _g.get("@id")
                if isinstance(_g, str) and _g.strip():
                    _gv = _g.strip().rstrip("/").rsplit("/", 1)[-1]
                    state.setdefault("gender_values", []).append(
                        _gv.strip().lower())
            # 2026-12-01 fix134: capture the Product block's
            # age-group signal(s) so
            # invalid_age_group_annotation() can flag priced
            # Products whose age group is not a GMC supported
            # value / defined age range (Age group help
            # 6324463 + Supported structured data help
            # 6386198, A-grade; schema.org
            # Product.audience.suggestedMinAge /
            # suggestedMaxAge (or suggestedAge.minValue /
            # maxValue) — annotation only). Textual values
            # come from direct age_group/ageGroup keys;
            # numeric ranges come from the audience object
            # (dict or list). Unparseable non-empty numeric
            # fields are kept as strings so the annotation
            # can flag them (they are not a defined range).
            def _age_num(v):
                if isinstance(v, bool):
                    return None
                if isinstance(v, (int, float)):
                    return float(v)
                if isinstance(v, str) and v.strip():
                    try:
                        return float(v.strip())
                    except ValueError:
                        return v.strip()
                return None
            for _k in ("age_group", "ageGroup", "agegroup"):
                _av = obj.get(_k)
                if isinstance(_av, str) and _av.strip():
                    state.setdefault("age_group_texts", []).append(
                        _av.strip().lower())
            for _a in _auds:
                if not isinstance(_a, dict):
                    continue
                for _k in ("age_group", "ageGroup", "agegroup"):
                    _av = _a.get(_k)
                    if isinstance(_av, str) and _av.strip():
                        state.setdefault(
                            "age_group_texts", []).append(
                            _av.strip().lower())
                _sa = _a.get("suggestedAge")
                _mn = _age_num(_a.get("suggestedMinAge"))
                _mx = _age_num(_a.get("suggestedMaxAge"))
                if isinstance(_sa, dict):
                    if _mn is None:
                        _mn = _age_num(_sa.get("minValue"))
                    if _mx is None:
                        _mx = _age_num(_sa.get("maxValue"))
                if _mn is not None:
                    state.setdefault("age_min_values", []).append(_mn)
                if _mx is not None:
                    state.setdefault("age_max_values", []).append(_mx)
                if _mn is not None or _mx is not None:
                    state.setdefault("age_pairs", []).append(
                        [_mn, _mx])
            # 2026-12-01 fix135: capture the Product block's
            # adult flag value(s) so
            # invalid_adult_annotation() can flag priced
            # Products whose adult value is not a GMC
            # supported value (Adult help 6324508, A-grade;
            # schema.org Offer.hasAdultconsideration,
            # AdultOrientedEnumeration — annotation only).
            # Keys: hasAdultconsideration /
            # hasAdultConsideration / isAdult / adult;
            # booleans, yes/no text and enumeration URLs
            # normalize via _norm_adult_value.
            for _k in ("hasAdultconsideration",
                       "hasAdultConsideration",
                       "isAdult", "adult"):
                _adv = obj.get(_k)
                _advs = _adv if isinstance(_adv, list) else (
                    [_adv] if _adv is not None else [])
                for _x in _advs:
                    _nv = _norm_adult_value(_x)
                    if _nv is not None:
                        state.setdefault(
                            "adult_values", []).append(_nv)
            # 2026-12-01 fix137: capture the Product block's
            # energy efficiency class value(s) so
            # invalid_energy_efficiency_annotation() can flag
            # priced Products whose class is not a GMC
            # supported value (Energy efficiency class help
            # 7562785, A-grade; schema.org
            # Product.hasEnergyConsumptionDetails ->
            # hasEnergyEfficiencyCategory, values from
            # EUEnergyEfficiencyEnumeration per help 6386198 —
            # annotation only). Read
            # hasEnergyConsumptionDetails (dict or list) plus
            # direct energyEfficiencyClass /
            # energy_efficiency_class keys; enumeration URLs
            # and enum names normalize via _norm_energy_class.
            _edets = obj.get("hasEnergyConsumptionDetails")
            _edets = _edets if isinstance(_edets, list) else (
                [_edets] if _edets is not None else [])
            _evals = []
            for _d in _edets:
                if isinstance(_d, dict):
                    _evals.append(
                        _d.get("hasEnergyEfficiencyCategory"))
                elif isinstance(_d, str):
                    _evals.append(_d)
            _evals.append(obj.get("energyEfficiencyClass"))
            _evals.append(obj.get("energy_efficiency_class"))
            for _e in _evals:
                _nv = _norm_energy_class(_e)
                if _nv is not None:
                    state.setdefault(
                        "energy_efficiency_values", []).append(_nv)
            # 2026-12-03 fix138: capture the Product block's size
            # system value(s) so invalid_size_system_annotation()
            # can flag priced Products whose size system is not a
            # GMC supported value (Size system help 6324502,
            # A-grade; schema.org Product.size (SizeSpecification)
            # -> sizeSystem, values from
            # WearableSizeSystemEnumeration per help 6386198 --
            # annotation only). Read size (dict or list) ->
            # sizeSystem plus direct size_system / sizeSystem
            # keys; enumeration URLs and enum names normalize via
            # _norm_size_system.
            _szspecs = obj.get("size")
            _szspecs = _szspecs if isinstance(_szspecs, list) else (
                [_szspecs] if _szspecs is not None else [])
            _ssvals = []
            for _sp in _szspecs:
                if isinstance(_sp, dict):
                    _ssvals.append(_sp.get("sizeSystem"))
            _ssvals.append(obj.get("size_system"))
            _ssvals.append(obj.get("sizeSystem"))
            for _sv in _ssvals:
                _nv = _norm_size_system(_sv)
                if _nv is not None:
                    state.setdefault(
                        "size_system_values", []).append(_nv)
        # 2026-11-16, Sunday Riley batch-25: per-variant gtin12 lives on
        # the Offer ("offers": [{"@type": "Offer", "gtin12": "817..."}]),
        # not on the Product. Only reading Product-level keys reported a
        # false "no GTIN".
        if any(_norm_type(x) in ("Offer", "AggregateOffer") for x in types if x):
            # 2026-11-30 fix102: an Offer-level url also satisfies
            # the GMC link attribute (schema.org Offer.url).
            ourl = obj.get("url")
            if isinstance(ourl, list):
                ourl = next((x for x in ourl
                             if isinstance(x, str) and x.strip()), None)
            if isinstance(ourl, str) and ourl.strip():
                state["has_link"] = True
                state.setdefault("link_urls", []).append(ourl.strip())
            for k in ("gtin13", "gtin14", "gtin12", "gtin8", "gtin", "isbn"):
                if obj.get(k) and not state.get("gtin"):
                    state["gtin"] = str(obj[k])
            for k in ("mpn", "sku"):
                v = obj.get(k)
                if v is not None and str(v).strip() \
                        and not _is_placeholder_mpn(v):
                    state["has_mpn"] = True
                    # 2026-12-01 fix127: Offer-level MPN length
                    # likewise (annotation only).
                    if k == "mpn":
                        state.setdefault("mpn_lengths", []).append(
                            len(str(v).strip()))
                    # 2026-11-30 fix115: Offer-level sku also
                    # satisfies has_sku (annotation only).
                    if k == "sku":
                        state["has_sku"] = True
                        # 2026-12-01 fix125: Offer-level SKU length
                        # likewise (annotation only).
                        state.setdefault("sku_lengths", []).append(
                            len(str(v).strip()))
            # 2026-12-01 fix128: Offer-level itemGroupID length
            # likewise (annotation only).
            for k in ("itemGroupID", "item_group_id", "itemGroupId"):
                _igv = obj.get(k)
                if _igv is not None and str(_igv).strip():
                    state.setdefault("item_group_lengths", []).append(
                        len(str(_igv).strip()))
            # 2026-12-01 fix135: Offer-level adult flag
            # likewise (schema.org Offer.hasAdultconsideration
            # lives on the Offer; annotation only).
            for _k in ("hasAdultconsideration",
                       "hasAdultConsideration",
                       "isAdult", "adult"):
                _adv = obj.get(_k)
                _advs = _adv if isinstance(_adv, list) else (
                    [_adv] if _adv is not None else [])
                for _x in _advs:
                    _nv = _norm_adult_value(_x)
                    if _nv is not None:
                        state.setdefault(
                            "adult_values", []).append(_nv)
        off = _offer_from_dict(obj)
        if off:
            # 2026-11-30 fix111: item_condition joins the dedup key so
            # an offer differing only by condition is not dropped
            # (which would hide a filled-but-invalid value from
            # invalid_condition_annotation).
            key = (off["price"], off["currency"], off["availability"],
                   off.get("item_condition"),
                   off.get("price_valid_until"))
            if key not in state["seen"]:
                state["seen"].add(key)
                offers.append(off)
        for v in obj.values():
            _collect_offers(v, offers, state)
    elif isinstance(obj, list):
        for v in obj:
            _collect_offers(v, offers, state)


def _contains_product_type(obj):
    """2026-11-30 fix108 helper: True when a parsed JSON-LD value
    contains any Product/ProductGroup-typed dict anywhere inside."""
    if isinstance(obj, dict):
        t = obj.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(_norm_type(x) in ("Product", "ProductGroup")
               for x in types if x):
            return True
        return any(_contains_product_type(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_product_type(v) for v in obj)
    return False


def structured_info(doc):
    """ALL priced offers in the page's JSON-LD (any Product / ProductGroup /
    hasVariant context), falling back to microdata. Multi-variant stores
    publish one offer per variant — an inconsistency counts only when the
    visible value matches NONE of them."""
    offers, state = [], {"has_product": False, "gtin": None,
                         "image": None, "has_description": False,
                         "has_brand": False, "has_mpn": False,
                         "has_sku": False,
                         "has_title": False, "has_link": False,
                         "sku_lengths": [],
                         "mpn_lengths": [],
                         "item_group_lengths": [],
                         "color_lengths": [],
                         "size_lengths": [],
                         "material_lengths": [],
                         "pattern_lengths": [],
                         "gender_values": [],
                         "age_group_texts": [],
                         "age_min_values": [],
                         "age_max_values": [],
                         "age_pairs": [],
                         "adult_values": [],
                         "energy_efficiency_values": [],
                         "size_system_values": [],
                         "image_count": 0,
                         "title_texts": [],
                         "brand_lengths": [],
                         "description_lengths": [],
                         "item_conditions": [],
                         "link_urls": [], "product_scripts": 0,
                         "seen": set()}
    for el in doc.xpath('//script[@type="application/ld+json"]'):
        txt = (el.text_content() or "").strip()
        if not txt:
            continue
        try:
            data = json.loads(txt)
        except Exception:
            # 2026-11-16, Branch Basics batch-16: a Product block can be
            # present yet unparsable by strict JSON (raw control character
            # inside a string) — "missing" would be the wrong verdict.
            # Retry leniently so the offers are still recovered, but flag
            # the block as malformed so judge_all() labels it correctly.
            # 2026-11-17, Nature's Bakery batch-42: a Product block can fail
            # BOTH strict and lenient parse (syntax break, not a control
            # character) — skipping it silently made judge_all() report
            # missing_structured_data. Flag it malformed before continuing.
            try:
                data = json.loads(txt, strict=False)
            except Exception:
                state["malformed_json_ld"] = True
                continue
            state["malformed_json_ld"] = True
        # 2026-11-30 fix108: count ld+json scripts that each carry a
        # Product so duplicate_product_block_annotation() can flag
        # theme+app double injection (annotation only).
        if _contains_product_type(data):
            state["product_scripts"] = state.get("product_scripts", 0) + 1
        _collect_offers(data, offers, state)
    if offers:
        return {"source": "JSON-LD", "offers": offers,
                "has_product": state["has_product"], "gtin": state["gtin"],
                "image": state.get("image"),
                "has_description": state.get("has_description", False),
                "has_brand": state.get("has_brand", False),
                "has_mpn": state.get("has_mpn", False),
                "has_sku": state.get("has_sku", False),
                "has_title": state.get("has_title", False),
                "has_link": state.get("has_link", False),
                "sku_lengths": list(state.get("sku_lengths") or []),
                "mpn_lengths": list(state.get("mpn_lengths") or []),
                "item_group_lengths": list(
                    state.get("item_group_lengths") or []),
                "item_group_lengths": list(
                    state.get("item_group_lengths") or []),
                "color_lengths": list(state.get("color_lengths") or []),
                "size_lengths": list(state.get("size_lengths") or []),
                "material_lengths": list(
                    state.get("material_lengths") or []),
                "pattern_lengths": list(
                    state.get("pattern_lengths") or []),
                "gender_values": list(
                    state.get("gender_values") or []),
                "age_group_texts": list(
                    state.get("age_group_texts") or []),
                "age_min_values": list(
                    state.get("age_min_values") or []),
                "age_max_values": list(
                    state.get("age_max_values") or []),
                "age_pairs": [list(p) for p in
                              (state.get("age_pairs") or [])],
                "adult_values": list(
                    state.get("adult_values") or []),
                "energy_efficiency_values": list(
                    state.get("energy_efficiency_values") or []),
                "size_system_values": list(
                    state.get("size_system_values") or []),
                "image_count": int(state.get("image_count") or 0),
                "title_texts": list(state.get("title_texts") or []),
                "brand_lengths": list(state.get("brand_lengths") or []),
                "description_lengths": list(
                    state.get("description_lengths") or []),
                "item_conditions": list(state.get("item_conditions") or []),
                "link_urls": list(state.get("link_urls") or []),
                "product_scripts": state.get("product_scripts", 0),
                "malformed_json_ld": state.get("malformed_json_ld", False)}
    md = microdata_product(doc)
    if md:
        return {"source": "microdata",
                "offers": [{"price": md.get("price"),
                            "price_raw": md.get("price_raw"),
                            "currency": md.get("currency"),
                            "item_condition": md.get("item_condition"),
                            "availability": md.get("availability"),
                            "availability_starts":
                                md.get("availability_starts")}],
                "has_product": True, "gtin": state["gtin"],
                "image": state.get("image"),
                "has_description": state.get("has_description", False),
                "has_brand": bool(state.get("has_brand", False)
                                  or (md.get("brand")
                                      and str(md["brand"]).strip())),
                "has_mpn": bool(state.get("has_mpn", False)
                                or (md.get("mpn")
                                    and not _is_placeholder_mpn(
                                        md.get("mpn")))),
                "has_sku": bool(state.get("has_sku", False)
                                or (md.get("sku")
                                    and not _is_placeholder_mpn(
                                        md.get("sku")))),
                "has_title": state.get("has_title", False),
                "has_link": bool(state.get("has_link", False)
                                 or md.get("url")),
                "sku_lengths": (
                    list(state.get("sku_lengths") or [])
                    + ([len(str(md["sku"]).strip())]
                       if md.get("sku")
                       and str(md["sku"]).strip()
                       and not _is_placeholder_mpn(md.get("sku"))
                       else [])),
                "mpn_lengths": (
                    list(state.get("mpn_lengths") or [])
                    + ([len(str(md["mpn"]).strip())]
                       if md.get("mpn")
                       and str(md["mpn"]).strip()
                       and not _is_placeholder_mpn(md.get("mpn"))
                       else [])),
                "item_group_lengths": (
                    list(state.get("item_group_lengths") or [])
                    + ([len(str(md["item_group_id"]).strip())]
                       if md.get("item_group_id")
                       and str(md["item_group_id"]).strip()
                       else [])),
                "color_lengths": (
                    list(state.get("color_lengths") or [])
                    + ([len(str(md["color"]).strip())]
                       if md.get("color")
                       and str(md["color"]).strip() else [])),
                "size_lengths": (
                    list(state.get("size_lengths") or [])
                    + ([len(str(md["size"]).strip())]
                       if md.get("size")
                       and str(md["size"]).strip() else [])),
                "material_lengths": (
                    list(state.get("material_lengths") or [])
                    + ([len(str(md["material"]).strip())]
                       if md.get("material")
                       and str(md["material"]).strip() else [])),
                "pattern_lengths": (
                    list(state.get("pattern_lengths") or [])
                    + ([len(str(md["pattern"]).strip())]
                       if md.get("pattern")
                       and str(md["pattern"]).strip() else [])),
                "gender_values": (
                    list(state.get("gender_values") or [])
                    + ([str(md["gender"]).strip().rstrip("/")
                        .rsplit("/", 1)[-1].strip().lower()]
                       if md.get("gender")
                       and str(md["gender"]).strip() else [])),
                "age_group_texts": (
                    list(state.get("age_group_texts") or [])
                    + ([str(md["age_group"]).strip().lower()]
                       if md.get("age_group")
                       and str(md["age_group"]).strip() else [])),
                "age_min_values": (
                    list(state.get("age_min_values") or [])
                    + ([md["age_min"]] if md.get("age_min") is not None
                       else [])),
                "age_max_values": (
                    list(state.get("age_max_values") or [])
                    + ([md["age_max"]] if md.get("age_max") is not None
                       else [])),
                "age_pairs": (
                    [list(p) for p in (state.get("age_pairs") or [])]
                    + ([[md.get("age_min"), md.get("age_max")]]
                       if md.get("age_min") is not None
                       or md.get("age_max") is not None else [])),
                "adult_values": (
                    list(state.get("adult_values") or [])
                    + ([_norm_adult_value(md["adult"])]
                       if md.get("adult") is not None
                       and _norm_adult_value(md["adult"]) is not None
                       else [])),
                "energy_efficiency_values": list(
                    state.get("energy_efficiency_values") or []),
                "size_system_values": list(
                    state.get("size_system_values") or []),
                "image_count": int(state.get("image_count") or 0),
                "title_texts": (list(state.get("title_texts") or [])
                                + ([md["name"]]
                                   if md.get("name")
                                   and str(md["name"]).strip()
                                   else [])),
                "brand_lengths": (
                    list(state.get("brand_lengths") or [])
                    + ([len(str(md["brand"]).strip())]
                       if md.get("brand")
                       and str(md["brand"]).strip() else [])),
                "description_lengths": (
                    list(state.get("description_lengths") or [])
                    + ([len(str(md["description"]).strip())]
                       if md.get("description")
                       and str(md["description"]).strip() else [])),
                "item_conditions": (list(state.get("item_conditions") or [])
                                    + ([md["item_condition"]]
                                       if md.get("item_condition")
                                       else [])),
                "link_urls": (list(state.get("link_urls") or [])
                              + ([str(md["url"]).strip()]
                                 if md.get("url")
                                 and str(md["url"]).strip() else [])),
                "product_scripts": state.get("product_scripts", 0),
                "malformed_json_ld": state.get("malformed_json_ld", False)}
    src = "JSON-LD (Product, no priced offers)" if state["has_product"] else None
    return {"source": src, "offers": [],
            "has_product": state["has_product"], "gtin": state["gtin"],
            "image": state.get("image"),
            "has_description": state.get("has_description", False),
                "has_brand": state.get("has_brand", False),
                "has_mpn": state.get("has_mpn", False),
                "has_sku": state.get("has_sku", False),
                "has_title": state.get("has_title", False),
                "has_link": state.get("has_link", False),
                "sku_lengths": list(state.get("sku_lengths") or []),
                "mpn_lengths": list(state.get("mpn_lengths") or []),
                "color_lengths": list(state.get("color_lengths") or []),
                "size_lengths": list(state.get("size_lengths") or []),
                "material_lengths": list(
                    state.get("material_lengths") or []),
                "pattern_lengths": list(
                    state.get("pattern_lengths") or []),
                "gender_values": list(
                    state.get("gender_values") or []),
                "age_group_texts": list(
                    state.get("age_group_texts") or []),
                "age_min_values": list(
                    state.get("age_min_values") or []),
                "age_max_values": list(
                    state.get("age_max_values") or []),
                "age_pairs": [list(p) for p in
                              (state.get("age_pairs") or [])],
                "adult_values": list(
                    state.get("adult_values") or []),
                "energy_efficiency_values": list(
                    state.get("energy_efficiency_values") or []),
                "size_system_values": list(
                    state.get("size_system_values") or []),
                "image_count": int(state.get("image_count") or 0),
                "title_texts": list(state.get("title_texts") or []),
                "brand_lengths": list(state.get("brand_lengths") or []),
                "description_lengths": list(
                    state.get("description_lengths") or []),
                "item_conditions": list(state.get("item_conditions") or []),
                "link_urls": list(state.get("link_urls") or []),
            "product_scripts": state.get("product_scripts", 0),
                "malformed_json_ld": state.get("malformed_json_ld", False)}


def microdata_product(doc):
    nodes = doc.xpath('//*[@itemscope and contains(@itemtype,"Product")]')
    for node in nodes:
        price_el = node.xpath('.//*[@itemprop="price"]')
        if not price_el:
            continue
        el = price_el[0]
        raw = el.get("content") or el.text_content()
        cur_el = node.xpath('.//*[@itemprop="priceCurrency"]')
        currency = None
        if cur_el:
            currency = cur_el[0].get("content") or cur_el[0].text_content().strip()
        avail_el = node.xpath('.//*[@itemprop="availability"]')
        avail = None
        if avail_el:
            href = avail_el[0].get("href") or avail_el[0].get("content") or ""
            avail = href.rstrip("/").split("/")[-1] if href else None
        # 2026-11-30 fix102: microdata url (link attribute) so the
        # missing-link annotation does not false-fire on microdata
        # pages that do declare one.
        url_el = node.xpath('.//*[@itemprop="url"]')
        murl = None
        if url_el:
            murl = (url_el[0].get("href") or url_el[0].get("content")
                    or (url_el[0].text_content() or "").strip() or None)
        # 2026-11-30 fix111: microdata itemCondition so the
        # invalid-condition annotation covers microdata pages too
        # (annotation only).
        cond_el = node.xpath('.//*[@itemprop="itemCondition"]')
        mcond = None
        if cond_el:
            mcond = _norm_item_condition(
                cond_el[0].get("href") or cond_el[0].get("content")
                or (cond_el[0].text_content() or "").strip() or None)
        # 2026-11-30 fix115: microdata sku so the missing-sku
        # annotation covers microdata pages too (annotation only).
        sku_el = node.xpath('.//*[@itemprop="sku"]')
        msku = None
        if sku_el:
            msku = (sku_el[0].get("content")
                    or (sku_el[0].text_content() or "").strip() or None)
        # 2026-12-01 fix127: microdata mpn so the overlong-mpn
        # annotation covers microdata pages too (annotation only;
        # has_mpn/fix95 behaviour is unchanged apart from now
        # also counting a microdata MPN as present).
        mpn_el = node.xpath('.//*[@itemprop="mpn"]')
        mmpn = None
        if mpn_el:
            mmpn = (mpn_el[0].get("content")
                    or (mpn_el[0].text_content() or "").strip() or None)
        # 2026-11-30 fix116: microdata availabilityStarts so the
        # missing-availability-date annotation covers microdata
        # pages too (annotation only).
        astart_el = node.xpath('.//*[@itemprop="availabilityStarts"]')
        mstart = None
        if astart_el:
            mstart = (astart_el[0].get("content")
                      or (astart_el[0].text_content() or "").strip()
                      or None)
        # 2026-12-01 fix123: microdata name so the overlong-title
        # annotation covers microdata pages too (annotation only;
        # has_title/fix97 behaviour is unchanged).
        name_el = node.xpath('.//*[@itemprop="name"]')
        mname = None
        if name_el:
            mname = (name_el[0].get("content")
                     or (name_el[0].text_content() or "").strip()
                     or None)
        # 2026-12-01 fix124: microdata description so the
        # overlong-description annotation covers microdata
        # pages too (annotation only; has_description/fix93
        # behaviour is unchanged).
        desc_el = node.xpath('.//*[@itemprop="description"]')
        mdesc = None
        if desc_el:
            mdesc = (desc_el[0].get("content")
                     or (desc_el[0].text_content() or "").strip()
                     or None)
        # 2026-12-01 fix126: microdata brand so the overlong-brand
        # annotation covers microdata pages too (annotation only;
        # has_brand/fix94 behaviour is unchanged). Brand may be a
        # nested Brand itemscope carrying its own name.
        brand_el = node.xpath('.//*[@itemprop="brand"]')
        mbrand = None
        if brand_el:
            _be = brand_el[0]
            mbrand = (_be.get("content")
                      or None)
            if not mbrand:
                _bn_el = _be.xpath('.//*[@itemprop="name"]')
                if _bn_el:
                    mbrand = (_bn_el[0].get("content")
                              or (_bn_el[0].text_content()
                                  or "").strip() or None)
            if not mbrand:
                mbrand = ((_be.text_content() or "").strip()
                          or None)
        # 2026-12-01 fix128: microdata itemGroupID so the
        # overlong-item-group annotation covers microdata pages
        # too (annotation only).
        ig_el = node.xpath('.//*[@itemprop="itemGroupID"]')
        mig = None
        if ig_el:
            mig = (ig_el[0].get("content")
                   or (ig_el[0].text_content() or "").strip() or None)
        # 2026-12-01 fix129: microdata color so the overlong-color
        # annotation covers microdata pages too (annotation only).
        color_el = node.xpath('.//*[@itemprop="color"]')
        mcolor = None
        if color_el:
            mcolor = (color_el[0].get("content")
                      or (color_el[0].text_content() or "").strip()
                      or None)
        # 2026-12-01 fix130: microdata size so the overlong-size
        # annotation covers microdata pages too (annotation only).
        size_el = node.xpath('.//*[@itemprop="size"]')
        msize = None
        if size_el:
            msize = (size_el[0].get("content")
                     or (size_el[0].text_content() or "").strip()
                     or None)
        # 2026-12-01 fix131: microdata material so the
        # overlong-material annotation covers microdata pages
        # too (annotation only).
        material_el = node.xpath('.//*[@itemprop="material"]')
        mmat = None
        if material_el:
            mmat = (material_el[0].get("content")
                    or (material_el[0].text_content() or "").strip()
                    or None)
        # 2026-12-01 fix132: microdata pattern so the
        # overlong-pattern annotation covers microdata pages
        # too (annotation only).
        pattern_el = node.xpath('.//*[@itemprop="pattern"]')
        mpat = None
        if pattern_el:
            mpat = (pattern_el[0].get("content")
                    or (pattern_el[0].text_content() or "").strip()
                    or None)
        # 2026-12-01 fix133: microdata gender value so the
        # invalid-gender annotation covers microdata pages
        # too (annotation only).
        gender_el = node.xpath(
            './/*[@itemprop="suggestedGender" or @itemprop="gender"]')
        mgender = None
        if gender_el:
            mgender = (gender_el[0].get("content")
                       or (gender_el[0].text_content() or "").strip()
                       or None)
        # 2026-12-01 fix134: microdata age-group signal so the
        # invalid-age-group annotation covers microdata pages
        # too (annotation only).
        def _md_age(prop):
            _el = node.xpath(f'.//*[@itemprop="{prop}"]')
            if not _el:
                return None
            _v = (_el[0].get("content")
                  or (_el[0].text_content() or "").strip() or None)
            if _v is None:
                return None
            try:
                return float(str(_v).strip())
            except ValueError:
                return str(_v).strip()
        mage_min = _md_age("suggestedMinAge")
        mage_max = _md_age("suggestedMaxAge")
        _ag_el = node.xpath(
            './/*[@itemprop="age_group" or @itemprop="ageGroup"]')
        mage_group = None
        if _ag_el:
            mage_group = (_ag_el[0].get("content")
                          or (_ag_el[0].text_content() or "").strip()
                          or None)
        # 2026-12-01 fix135: microdata adult flag so the
        # invalid-adult annotation covers microdata pages
        # too (annotation only).
        adult_el = node.xpath(
            './/*[@itemprop="hasAdultconsideration" '
            'or @itemprop="hasAdultConsideration" '
            'or @itemprop="isAdult" or @itemprop="adult"]')
        madult = None
        if adult_el:
            madult = (adult_el[0].get("content")
                      or (adult_el[0].text_content() or "").strip()
                      or None)
        return {"price": normalize_number(raw),
                # 2026-12-01 fix118: microdata raw price value so
                # the invalid-price-format annotation covers
                # microdata pages too (annotation only).
                "price_raw": (raw.strip() if isinstance(raw, str)
                              else raw),
                "currency": currency,
                "availability": avail, "url": murl,
                "item_condition": mcond, "sku": msku, "mpn": mmpn,
                "availability_starts": mstart, "name": mname,
                "description": mdesc, "brand": mbrand,
                "item_group_id": mig, "color": mcolor, "size": msize,
                "material": mmat, "pattern": mpat, "gender": mgender,
                "age_group": mage_group, "age_min": mage_min,
                "age_max": mage_max, "adult": madult}
    return None

# ------------------------------------------------------------ visible ------

COMPARE_HINTS = ("compare", "was-", "was ", "rrp", "list-price", "original",
                 "retail", "crossed", "strike", "old-price", "old_price")


def _in_deleted(el):
    p = el
    for _ in range(6):
        if p is None:
            return False
        if p.tag in ("del", "s"):
            return True
        p = p.getparent()
    return False


BAD_ANCESTOR_HINTS = ("grid-item", "grid-product", "product-card",
                      "card-wrapper", "related", "recommend", "upsell",
                      "suggest", "fbt",
                      "recently", "drawer", "modal", "popup", "announcement",
                      "site-header", "site-footer", "header__", "footer__",
                      "swiper", "carousel", "resource-card", "pair-with",
                      "add-on", "mo-card")
# 2026-11-27 fix45, Fringe Sport batch-156 false price_mismatch: the
# Frequently-Bought-Together widget (<div class="fbt-widget"> with
# <span class="fbt-price">$149</span> for the Low Row Foot Plate
# add-on) sits inside the product-single sticky column; the $149
# add-on leaf outscored the real $1,499 buy-box price (two-amount
# block) and was read as the product's own price. FBT prices are
# cross-sell prices (same family as "pair-with"), never the main
# product's price; the main price always also exists in the buy box.
# "fbt" joins the bad-ancestor hints, and visible_price also checks
# the element's own class (fbt-price) like fix32 "suggest".
# 2026-11-27 fix32, Tru Earth batch-93 false price_mismatch (#21-1):
# the recommendation carousel price (<span class="mbf-suggest__price">)
# was read as the product's own price. "suggest" was missing from the
# bad-ancestor hints ("recommend" did not match "mbf-suggest"), and the
# price element itself carries the class, so visible_price must also
# check the element's own class for "suggest" (see below).
# 2026-11-17, Wild Earth batch-36 false price_mismatch: a cross-sell
# card for a DIFFERENT product (Superfood Dog Treats, "From $10.00",
# <div class="mo-card-product-page-wrapper"> with an Add button to
# /products/superfood-dog-treats-with-koji-single) sits below the
# Maintenance Formula page; $10.00 was read as that product's price
# (real price $24.99+ / LD $125). "mo-card" wrappers are cross-sell
# cards, never the main product's price block.
# 2026-11-16, Glossier batch-30 false price_mismatch: the Balm Dotcom
# Trio page carries an add-on/upsell card for the Balm Dotcom Keychain
# (<form class="pv-add-on__form ...">, price span
# "pv-price js-price-product-add-on" showing $18.00) while the Trio
# itself is $30.00 (variant API + JSON-LD agree). $18 was read as the
# Trio's visible price. Any price inside an "add-on" container is a
# different product's price, never this product's.
# 2026-11-16, Westman Atelier batch-29 false price_mismatch: the
# "Pair with" (frequently-bought-together) card for Suprême C Serum
# carries <p class="product-price">$275.00</p> inside
# <div class="pair-with-item">; $275 was read as the Petite Activator
# Duo's own price (real price $98, variant API + Klaviyo agree).
# 2026-11-16, The INKEY List batch-27 false price_mismatch: a related
# "Beginners Retinol Duo" resource card carries
# <span class="boost-pfs-filter-product-item-sale-price">£24.70</span>
# inside <div class="resource-card__content">; the same £24.70 was read as
# the visible price on all three product pages (real prices £16/£17/£18).
# Bundle / set recommendation listings (e.g. Quip's
# "pdp-bundle-listing__price-amount" — "Starting at $90.10" for a
# brush+flosser bundle shown below the product) are not THIS product's
# price. Kept narrow on purpose: a generic "bundle" hint would also hit a
# bundle product's own main price block.
BUNDLE_LISTING_HINTS = ("bundle-listing", "bundle-item", "bundle-option")
# 2026-11-17, Wild Earth batch-36 false price_mismatch: the subscription
# widget shows a discounted sale price (<span class="sale-price"
# data-subscribe-sale-price>$79.00</span> inside
# <div class="subscribe-pricing">, compare $99.00) while JSON-LD lists
# the one-time price. A subscription price is a different purchase mode,
# not the product's price for Google; skip prices inside subscription
# widgets so the one-time price element (if any) is picked instead.
SUBSCRIBE_HINTS = ("subscribe", "subscription", "selling-plan",
                    "mo-product-row")
MAIN_HINTS = ("product-single", "product__info", "product-info",
              "product-summary", "entry-summary", "product__meta",
              "product-meta", "product-details", "product-block",
              "main-product", "buy-buttons", "product-form", "summary")


def _ancestors(el, limit=10):
    out = []
    p = el.getparent()
    while p is not None and len(out) < limit:
        out.append(p)
        p = p.getparent()
    return out


def _is_hidden(el):
    """Hidden / screen-reader-only elements don't count as 'visible'."""
    p = el
    for _ in range(6):
        if p is None:
            return False
        if p.get("hidden") is not None:
            return True
        style = (p.get("style") or "").replace(" ", "").lower()
        if "display:none" in style or "visibility:hidden" in style:
            return True
        cls = (p.get("class") or "").lower().split()
        if any(c in ("hidden", "hide", "visually-hidden", "is-hidden")
               for c in cls):
            return True
        p = p.getparent()
    return False


def _links_to_other_product(el, page_path):
    """True when the price sits inside a card linking to a DIFFERENT product
    (related-products / collection grids) — the classic false positive."""
    for anc in _ancestors(el):
        if anc.tag == "a":
            path = urlparse(anc.get("href") or "").path
            if ("/products/" in path or "/product/" in path) \
                    and path.rstrip("/") != page_path.rstrip("/"):
                return True
    return False


def _amounts_in_text(text):
    out = []
    for m in MONEY_RE.finditer(text or ""):
        amt = normalize_number(m.group(2) if m.group(2) is not None
                               else m.group(3))
        if amt is not None:
            out.append(amt)
    return out


def _labelled_amount(text, label):
    """Amount right after a label like 'Sale price' / 'Regular price'."""
    low = (text or "").lower()
    i = low.find(label)
    if i == -1:
        return None
    amt, _ = money_from_text(text[i + len(label): i + len(label) + 42])
    return amt


def _prev_sibling_label(el):
    """Text of the immediately preceding element sibling, lowercased and
    stripped — e.g. the sr-only 'Sale price' / 'Regular price' label that
    Dawn-family themes put before each amount span. None when there is no
    such sibling or its text is not a bare label."""
    prev = el.getprevious()
    while prev is not None and not isinstance(prev.tag, str):
        prev = prev.getprevious()
    if prev is None:
        return None
    t = " ".join((prev.text_content() or "").split()).lower()
    return t if t in ("sale price", "regular price") else None


PROMO_HINTS = ("shipping", "spend", "% off", "discount", "orders over",
               "order over", "free gift", "promo", "coupon", "review",
               "as low as", "first order", "with code")


def _is_struck_node(node, top):
    """True when node (or an ancestor up to `top`) is <del>/<s> or carries a
    compare-at class hint — an amount inside it is a struck-through
    compare-at price, not the current selling price."""
    p = node
    while p is not None:
        if p.tag in ("del", "s"):
            return True
        cls = (p.get("class") or "").lower()
        if any(h in cls for h in COMPARE_HINTS):
            return True
        if p is top:
            break
        p = p.getparent()
    return False


def _split_struck_amounts(el):
    """Amounts inside `el`, split into (live, struck).

    An amount is struck when it sits inside <del>/<s> or a compare-at
    classed element. A node's tail text belongs to its parent, so tails are
    classified by the parent, not the node they follow.
    """
    live, struck = [], []
    for node in el.iter():
        if node.tag in _SKIP_TAGS:
            continue
        if node.text:
            bucket = struck if _is_struck_node(node, el) else live
            bucket.extend(_amounts_in_text(node.text))
        if node.tail:
            parent = node.getparent()
            bucket = (struck if parent is not None
                      and _is_struck_node(parent, el) else live)
            bucket.extend(_amounts_in_text(node.tail))
    return live, struck


def visible_price(doc, page_url=""):
    """Heuristic main-product price: best 'price-class' element that belongs
    to THIS product (not to a related-product card).

    Returns dict(amount, currency_token, snippet, compare_at, _el) or None.
    Known limitation: themes that render the main price only via JS, or
    exotic variant pricing, can still fool it; _el lets callers scope the
    availability search to the same region.
    """
    page_path = urlparse(page_url).path if page_url else ""
    candidates = []
    for el in doc.xpath('//*[contains(translate(@class,"PRICE","price"),"price")]'):
        cls = el.get("class") or ""
        cl = cls.lower()
        if _in_deleted(el):
            continue
        if _is_hidden(el):
            continue
        text = _visible_text(el)
        if not text or len(text) > 80:
            continue
        amount, cur = money_from_text(text)
        if amount is None or amount == 0:
            continue
        # promo banners ("FREE SHIPPING over $69!") are not product prices
        if any(h in text.lower() for h in PROMO_HINTS):
            continue
        # per-unit prices ("$1.00/oz.", "$17 per pound") are not the price
        # 2026-11-17, Momentous batch-39 false price_mismatch: the
        # per-serving display "$ 0.35 /Serving" was read as the product
        # price while the real one-time price $42.99 (= JSON-LD) sits
        # elsewhere. A per-serving / per-dose figure is a different unit,
        # not the product's price for Google.
        if "unit" in cl or re.search(
                r"/\s*(oz|lb|kg|g|ml|l|ea|each|ct|count|serving|dose|day)\b"
                r"|per\s+(pound|ounce|oz|lb|kg|gram|litre|liter|serving|dose|day)\b",
                text.lower()):
            continue
        # add-on increments ("+ $10") and range floors ("From $375",
        # "Starting at $90.10") are not the product's definite price
        low_text = text.lower()
        if text.startswith("+") or low_text.startswith("from ") \
                or low_text.startswith("starting at"):
            continue
        anc = _ancestors(el)
        if any(a.tag in ("header", "footer", "nav") for a in anc):
            continue
        if page_path and _links_to_other_product(el, page_path):
            continue
        anc_classes = " ".join((a.get("class") or "").lower() for a in anc)
        if any(h in anc_classes for h in BAD_ANCESTOR_HINTS):
            continue
        # fix32: the price element itself can carry the recommendation
        # marker (mbf-suggest__price) with clean ancestors; a "suggest"
        # price is another product's price, never this product's.
        if "suggest" in cl:
            continue
        # fix45: same for the FBT add-on price span (fbt-price) whose
        # ancestors may be clean on some themes; an "fbt" price belongs
        # to the frequently-bought-together widget, never the buy box.
        if "fbt" in cl:
            continue
        # fix46: Magento old-price (old-price-8032) is the struck
        # compare-at price; COMPARE_HINTS only deducted score, so an
        # old-price leaf inside the main region could still win over
        # the special-price leaf (All-Clad batch-157: visible $79.99
        # old-price vs live $64.99 = JSON-LD). Hard-skip old-price
        # elements and anything inside an old-price ancestor.
        if "old-price" in cl or "old_price" in cl or \
                "old-price" in anc_classes or "old_price" in anc_classes:
            continue
        # fix65: savings-badge amount is the discount, not the price
        # (Retrospec batch-176 remi helmet: visible $12.00 read from
        # <span class="product__price-savings">Save $12.00</span> while
        # the live price and JSON-LD both say $24.99; .js variants all
        # $24.99). A "Save $X" / *-savings element states how much is
        # saved, never what is paid; the live price always also exists
        # in the buy box. Hard-skip savings elements and anything
        # inside a savings ancestor, plus a leading "Save $" text.
        if "savings" in cl or "savings" in anc_classes or \
                re.match(r"save\s+[$£€¥]", low_text):
            continue
        # fix66: installment amount is a slice, not the price
        # (same family as fix65 savings: "or 4 payments of $6.25 with
        # Afterpay" / *-installment / afterpay / klarna / affirm
        # elements state one instalment, never the total paid; the
        # live total always also exists in the buy box. Hard-skip
        # instalment elements and anything inside an instalment
        # ancestor, plus payment-slice text. Kept narrow: requires
        # an explicit slice marker, never a bare amount.)
        if any(h in cl or h in anc_classes for h in
               ("installment", "instalment", "afterpay", "klarna",
                "affirm", "sezzle", "shop-pay-installment",
                "shoppay-installment")) or \
                re.search(r"payments?\s+of\s+[$£€¥]|pay\s+in\s+\d+\b|"
                          r"interest[-\s]?free|installments?\s+of\s+[$£€¥]",
                          low_text):
            continue
        # bundle / set recommendation listings are not this product's price
        # (2026-11-16, Quip batch-15 regression: bundle-listing prices
        # $90.10/$91.80 were read as the product's own $65.00/$55.00)
        if any(h in cl for h in BUNDLE_LISTING_HINTS) or \
                any(h in anc_classes for h in BUNDLE_LISTING_HINTS):
            continue
        # 2026-11-27 fix35, Branch Furniture batch-145 false
        # price_mismatch: an upsell block below the buy box shows
        # "The Monochrome Bundle $1,248 $1,053 +" (bundle name + two
        # amounts + add marker) with no bundle-* class on the price
        # element or its ancestors, so the class hints above missed it
        # and $1,053 was read as the chair's own price (real $499).
        # Text-level rule, kept narrow: skip only when the element's
        # own text names a bundle AND carries an add marker ("+"),
        # and the element sits outside the product form / main-info
        # region — a bundle product's OWN main price (inside the
        # form) is never skipped by this rule.
        if re.search(r"\bbundle\b", low_text) and "+" in text and \
                not any(a.tag == "form" for a in anc) and \
                not any(h in anc_classes for h in MAIN_HINTS):
            continue
        # subscription-widget prices are a different purchase mode, not
        # the product's one-time price (see SUBSCRIBE_HINTS above)
        if el.get("data-subscribe-sale-price") is not None or \
                el.get("data-subscribe-compare-price") is not None or \
                any(h in cl for h in SUBSCRIBE_HINTS) or \
                any(h in anc_classes for h in SUBSCRIBE_HINTS):
            continue
        # 2026-11-17, Open Farm batch-36 false price_mismatch: a "shop
        # the collection" promo card inside the product template shows
        # the collection's entry price ($23.99, theme block
        # `block-…__price_…`, heading "Ancient Grains Kibble", button to
        # /collections/ancient-grains-dry-dog-food) while the product
        # itself sells at $34.99 (variant API + JSON-LD agree). A
        # theme-block price wrapper that shares a section with a
        # collection link is a collection card price, never this
        # product's own price.
        if re.match(r"block-[a-z0-9]+__price", cl):
            shares_collection_link = any(
                a.xpath('.//a[contains(@href,"/collections/")]')
                for a in _ancestors(el, limit=8))
            if shares_collection_link:
                continue
        # compare-at prices and (configurator/cart) subtotals are never the
        # product's current selling price
        if "compare" in cl or "subtotal" in cl or "subtotal" in anc_classes:
            continue
        # 2026-11-26 fix22, Nanit batch-129: this theme family inverts the
        # class names vs the Fly By Jing family — the sr-only label before
        # each amount is authoritative: <span class="sr-only">Sale price
        # </span><span class="price__regular">$199.99</span> (live sale
        # price) vs <span class="sr-only">Regular price</span><span
        # class="price__sale">$289.99</span> (struck regular price). Trust
        # the label over the class: a "Regular price" amount is compare-at
        # and never the current price; a "Sale price" amount is the live one.
        prev_label = _prev_sibling_label(el)
        if prev_label == "regular price":
            continue
        # 2026-11-16, Fly By Jing batch-21 false price_mismatch: the
        # compare-at price sits in a literal <span class="price-regular">
        # ($120.00) next to the live price in a sibling
        # <span class="price-sale"> ($84.00). "price-regular" alone is a
        # normal price on no-sale themes, so only skip it when a price-sale
        # sibling exists in the same parent — UNLESS the sr-only label
        # before it says "Sale price" (fix22: Nanit family, the
        # price__regular span IS the sale price).
        parent = el.getparent()
        if "regular" in cl and parent is not None and prev_label != "sale price":
            sibs = [ (s.get("class") or "") for s in parent.iterchildren()
                     if isinstance(s.tag, str) ]
            if any("price-sale" in (s or "").lower() or "sale" in (s or "").lower()
                   and "price" in (s or "").lower() for s in sibs):
                continue
        score = 0
        if prev_label == "sale price":
            score += 6
        if "price-item--sale" in cl:
            score += 5
        if "price-item--regular" in cl:
            score += 4
        if "woocommerce-price-amount" in cl:
            score += 4
        if "--current" in cl:
            score += 3
        if "amount" in cl:
            score += 2
        if "--original" in cl or "--compare" in cl:
            score -= 8
        if any(h in cl for h in COMPARE_HINTS):
            score -= 6
        if any(h in anc_classes for h in MAIN_HINTS):
            score += 6
        if any(a.tag == "form" for a in anc):
            score += 3
        # a leaf showing ONE amount beats a block mixing sale+regular prices
        distinct = set(_amounts_in_text(text))
        if len(distinct) == 1:
            score += 5
        elif len(distinct) >= 2:
            score -= 5
        candidates.append((score, el, amount, cur, text))
    if not candidates:
        return None
    candidates.sort(key=lambda c: -c[0])
    _, el, amount, cur, text = candidates[0]
    compare_at = None
    # labelled block ("Regular price $30 / Sale price $25") -> current = sale
    sale_amt = _labelled_amount(text, "sale price")
    reg_amt = _labelled_amount(text, "regular price")
    if sale_amt is not None:
        amount = sale_amt
        if reg_amt is not None and reg_amt != sale_amt:
            compare_at = reg_amt
    # two+ different amounts with no sale label (e.g. one-time vs subscribe
    # prices side by side) -> which one Google "should" match is ambiguous;
    # flag it so judge() stays silent instead of crying wolf.
    # EXCEPT: when exactly one amount is live and the rest are struck-through
    # compare-at prices, the live one IS the current price (2026-11-15,
    # Bocce's "$16.00 $14.40" — compare-at first, sale second — was read as
    # $16.00). Without such markup we still cannot tell them apart.
    ambiguous = len(set(_amounts_in_text(text))) >= 2 and sale_amt is None
    if ambiguous:
        live, struck = _split_struck_amounts(el)
        live_set = set(live)
        if len(live_set) == 1 and struck:
            live_amt = live_set.pop()
            if max(struck) != live_amt:
                amount = live_amt
                compare_at = max(struck)
                ambiguous = False
    parent = el.getparent()
    if parent is not None and compare_at is None:
        for d in parent.xpath('.//del//*[contains(@class,"amount")] | .//del'):
            amt, _ = money_from_text(" ".join((d.text_content() or "").split()))
            if amt:
                compare_at = amt
                break
    if parent is not None and compare_at is None:
        # fix22: the struck regular price is a sibling labelled
        # "Regular price" (Nanit family) — record it as compare_at so the
        # live sale price is not mistaken for the only price on the page.
        for sib in parent.iterchildren():
            if not isinstance(sib.tag, str):
                continue
            if _prev_sibling_label(sib) == "regular price":
                amt, _ = money_from_text(
                    " ".join((sib.text_content() or "").split()))
                if amt and amt != amount:
                    compare_at = amt
                    break
    return {"amount": amount, "currency_token": cur, "snippet": text[:80],
            "compare_at": compare_at, "ambiguous": ambiguous, "_el": el}


def _main_region(doc, price_el):
    """Container of the main product block: climb from the price element to
    the first ancestor holding the buy form / add-to-cart button."""
    if price_el is not None:
        for anc in _ancestors(price_el, 8):
            txt = _visible_text(anc).lower()
            if "add to cart" in txt or "add to basket" in txt \
                    or anc.xpath('.//form[contains(@action,"cart")]'):
                return anc
        parent = price_el.getparent()
        if parent is not None:
            return parent
    for xp in ('//*[contains(@class,"product-single")]',
               '//*[contains(@class,"product__info")]',
               '//*[contains(@class,"entry-summary")]',
               '//main'):
        nodes = doc.xpath(xp)
        if nodes:
            return nodes[0]
    return doc


def _is_waitlist_cta(text):
    """True when a buy-box control is really a waitlist / notify-me signup,
    not a purchase: 'Sign up for waitlist', 'Notify me when available'.
    Such a button must never count as 'this product is buyable now'."""
    t = (text or "").lower()
    return any(p in t for p in (
        "waitlist", "wait list", "notify me", "notify when",
        "email me when", "back in stock", "let me know when"))


def _in_related_container(el):
    """True when the element sits inside a related / recommended-products
    container: another product's buy control must never feed this page's
    availability verdict (Hero Cosmetics fix9: a related card's visible
    'Add to Cart' made a sold-out product look buyable)."""
    p = el
    for _ in range(8):
        if p is None:
            return False
        cls = (p.get("class") or "").lower()
        if any(k in cls for k in (
                "related", "recommend", "suggest", "you-may-also",
                "you-may-like",
                "upsell", "cross-sell", "also-like", "complete-the-look",
                "pair-with")):
            return True
        p = p.getparent()
    return False


def _visible_text_strict(el):
    """_visible_text minus hidden subtrees and related-product subtrees:
    hidden theme templates, JS strings and other products' buy controls
    otherwise pollute availability extraction."""
    parts = []
    for node in el.iter():
        if node.tag in _SKIP_TAGS:
            continue
        if _is_hidden(node) or _in_related_container(node):
            continue
        # 2026-11-16 fix13c: Dawn price badges (price__badge-sale /
        # price__badge-sold-out) are always in the DOM; their text is
        # state decoration, not readable stock wording. Step 1 judges
        # them explicitly with the ancestor state-class gate; letting
        # the fallback text scan see "Sold out" here would re-introduce
        # the same false OutOfStock.
        if "price__badge-" in (node.get("class") or ""):
            continue
        if node.text:
            parts.append(node.text)
        if node.tail:
            parts.append(node.tail)
    return " ".join(" ".join(parts).split())


def doc_purchasable(doc):
    """Any enabled add-to-cart control anywhere on the page (sticky bars and
    buy sections included) means a shopper can buy this product now."""
    for el in doc.xpath('//button | //a | //input'):
        if _is_hidden(el):
            continue
        t = (_visible_text(el) or el.get("value") or "").strip().lower()
        if (t.startswith("add to cart") or t.startswith("add to basket")
                or t.startswith("add to bag") or t.startswith("subscribe now")) \
                and el.get("disabled") is None:
            return True
    return False


def meta_availability(doc):
    """Page-level product availability meta: <meta property=
    "product:availability"> (Open Graph) or <meta itemprop="availability">
    (microdata). These describe THIS page's product — unlike add-to-cart
    buttons, they are never polluted by related-product cards on the same
    page. Returns "InStock" / "OutOfStock" / "PreOrder" / None."""
    for xp in ('//meta[@property="product:availability"]/@content',
               '//meta[@itemprop="availability"]/@content'):
        vals = doc.xpath(xp)
        if not vals:
            continue
        v = (vals[0] or "").strip().lower().replace(" ", "")
        if v in ("outofstock", "oos", "out-of-stock"):
            return "OutOfStock"
        if v in ("instock", "in-stock"):
            return "InStock"
        if v in ("preorder", "pre-order"):
            return "PreOrder"
        return None
    return None


def _is_pickup_scoped(text):
    """True when a stock phrase is about in-store PICKUP availability,
    not the product's own online stock. 2026-11-15, Mejuri false
    positive: the BOPIS widget says "Out of stock at all stores"
    (pick-up availability) while the product itself is buyable online
    (JSON-LD InStock, variants in stock). Such phrases must never feed
    the product-level OutOfStock verdict."""
    t = (text or "").lower()
    return any(p in t for p in (
        "pick up in-store", "pick up in store", "pickup in-store",
        "pickup in store", "in-store availability", "in store availability",
        "store availability", "at all stores", "store pickup",
        "pickup availability", "available for pickup", "bopis",
        "pick up availability"))


def _is_marketplace_scoped(text):
    """True when a stock phrase is about a MARKETPLACE's stock, not the
    product's own stock on this store. 2026-11-17, Sunwink batch-47
    false positive: the sold-out product page carries an Amazon buy-box
    blurb "Always in stock on Amazon" while the product itself is sold
    out here (page "Sold Out" + variant available=false + JSON-LD
    OutOfStock). The fallback "in stock" hit must never feed the
    product-level InStock verdict when it is marketplace-scoped."""
    t = (text or "").lower()
    return any(p in t for p in (
        "on amazon", "at amazon", "via amazon", "amazon prime",
        "on walmart", "at walmart", "on ebay", "at ebay",
        "on target", "at target"))


def _is_feature_scoped(text):
    """True when an "unavailable" phrase is about a FEATURE / software
    capability, not the product's own stock. 2026-11-28 fix70 (Reolink
    batch-182 false availability_mismatch): the spec/support copy says
    "PC Client: Auto Framing is currently unavailable. Support is
    expected to be added..." — the fallback text scan read that feature
    note as product OutOfStock while the page is buyable. Such phrases
    must never feed the product-level OutOfStock verdict; only the
    ambiguous "currently unavailable" / "no longer available" forms are
    guarded (literal "sold out" / "out of stock" stay unambiguous)."""
    t = (text or "").lower()
    return any(p in t for p in (
        "firmware", "pc client", "software", "app version",
        "support is expected", "expected to be added",
        "will be added", "future update", "feature is",
        "function is", "not yet supported", "coming soon in"))


def visible_availability(doc, region=None, purchasable=False):
    """Stock wording inside the main product region only (whole-page text
    would false-positive on related products' sold-out badges).
    Returns (state, evidence_snippet).

    Priority fix (2026-11-15, Beardbrand Worn Denim false positive):
    page-level availability META outranks add-to-cart text. A sold-out
    product page can still carry enabled Add to cart buttons from sibling
    / related products, so `purchasable` (whole-doc) must not overrule an
    explicit out-of-stock meta for this product.
    """
    meta_avail = meta_availability(doc)
    if meta_avail == "OutOfStock":
        return "OutOfStock", "meta product:availability = out of stock"
    if purchasable:
        return "InStock", None
    if region is None:
        region = _main_region(doc, None)
    # 2026-11-16, Fly By Jing batch-21 false availability_mismatch: the
    # buy button is Alpine-bound (:disabled="!currentVariantAvailable",
    # label via x-text="addToCartText") and ships static placeholder text
    # "Sold Out" + a static disabled attribute in the HTML snapshot,
    # whatever the live state is (variant API says available=true).
    # Static HTML cannot determine availability for such a button, so
    # stay silent instead of crying wolf: return unknown.
    for btn in region.xpath('.//button | .//input[@type="submit"]'):
        bound = (btn.get(":disabled") is not None
                 or btn.get("x-bind:disabled") is not None)
        if not bound:
            bound = bool(btn.xpath('.//*[@x-text or @v-text or '
                                   '@data-bind]'))
        if bound:
            return None, None
    # 0) buy-button state inside the region: collect first, then decide.
    #    (A sold-out badge/link may precede the real button in the DOM.)
    atc_enabled = atc_disabled = False
    soldout_btn = None
    for el in region.xpath('.//button | .//a | .//input'):
        if _is_hidden(el):
            continue
        t = (_visible_text(el) or el.get("value") or "").strip().lower()
        if t in ("sold out", "out of stock", "unavailable"):
            soldout_btn = _visible_text(el) or el.get("value")
        elif t.startswith("add to cart") or t.startswith("add to basket") \
                or t.startswith("add to bag"):
            if el.get("disabled") is None:
                atc_enabled = True
            else:
                atc_disabled = True
        elif t.startswith("subscribe") and (
                "button" in (el.get("class") or "").lower()
                or "btn" in (el.get("class") or "").lower()):
            atc_enabled = True  # subscription CTA = purchasable
    if atc_enabled:
        return "InStock", None
    if soldout_btn:
        return "OutOfStock", soldout_btn
    if atc_disabled:
        # 2026-11-15, Catbird bundle-product false positive: a disabled
        # buy button on a configurable / bundle product usually means
        # "options not selected yet" (ring sizes, bundle choices), not
        # "sold out". Only trust disabled-ATC as OutOfStock when the
        # region has no unselected option controls.
        has_options = bool(region.xpath(
            './/select | .//input[@type="radio" or @type="checkbox"] | '
            './/*[contains(@class,"swatch-option") or '
            'contains(@class,"swatch-attribute")]'))
        if not has_options:
            return "OutOfStock", "Add to cart button disabled"
        # fall through: availability unknown from static HTML
    # 0.5) an enabled submit inside a product/cart form means at least one
    #    variant is buyable — but ONLY when its label is actually a buy
    #    action. 2026-11-16 fix9 (Hero Cosmetics): the same form also holds
    #    quantity steppers ("Add 1 ... to cart"), media buttons ("Play
    #    video") and waitlist signups, none of which means the product is
    #    buyable; a sold-out product can carry all three. Whitelist buy
    #    labels; anything else stays silent (unknown beats a false InStock).
    for form in doc.xpath('//form[contains(@class,"product-form") or '
                          'contains(@class,"product_form") or '
                          'contains(@action,"/cart/add") or '
                          'contains(@class,"cart")]'):
        for btn in form.xpath('.//button | .//input[@type="submit"]'):
            if _is_hidden(btn):
                continue
            bt = (_visible_text(btn) or btn.get("value") or "") \
                .strip().lower()
            if _is_waitlist_cta(bt):
                continue
            if btn.get("disabled") is None and any(
                    bt.startswith(p) for p in (
                        "add to cart", "add to bag", "add to basket",
                        "buy now", "buy it now", "add to order",
                        "add to box", "add to bundle", "select this plan",
                        "send a gift", "subscribe")):
                return "InStock", None
    # 1) dedicated stock / sold-out elements inside the region
    for el in region.xpath('.//*[contains(@class,"sold-out") or '
                           'contains(@class,"out-of-stock") or '
                           'contains(@class,"stock") or '
                           'contains(@class,"availab")]'):
        if _is_hidden(el):
            continue
        # 2026-11-16 fix13c (Mario Badescu batch-29): Shopify Dawn
        # renders BOTH badges statically — <span class="badge
        # price__badge-sale">Sale</span> and <span class="badge
        # price__badge-sold-out">Sold out</span> — and shows the right
        # one by adding a state class to the price container
        # (price--sold-out) server-side. A bare sold-out badge with no
        # price--sold-out ancestor is decoration, not evidence: the
        # Custom Gift Certificate page carries it while all 100+
        # variants are available=true and JSON-LD says InStock.
        # Other badges (plain class="badge") are unaffected.
        if "price__badge-sold-out" in (el.get("class") or ""):
            if not any("price--sold-out" in (a.get("class") or "")
                       for a in _ancestors(el, 6)):
                continue
        t = _visible_text(el)
        if t and len(t) < 120 and re.search(
                r"sold out|out of stock|unavailable", t.lower()) \
                and not _is_pickup_scoped(t):
            return "OutOfStock", t
    # 2) fallback: region text scan (script/template noise already stripped);
    #    only trust the OOS direction when no add-to-cart wording exists.
    #    Pickup-scoped phrases ("Out of stock at all stores") are skipped:
    #    they describe store pickup, not online product stock (Mejuri fix).
    #    2026-11-16 fix9: use strict text — hidden subtrees (a sold-out
    #    product's hidden 'Add to Cart') and related-product cards must
    #    not feed this page's verdict.
    raw = _visible_text_strict(region)
    joined = raw.lower()
    for m in re.finditer(
            r"sold out|out of stock|out-of-stock|currently unavailable|"
            r"no longer available", joined):
        window = joined[max(0, m.start() - 100):m.end() + 100]
        if _is_pickup_scoped(window):
            continue
        # fix70: feature-scoped "currently unavailable" (firmware /
        # client / future-update copy) is not product stock.
        if m.group(0) in ("currently unavailable",
                          "no longer available") \
                and _is_feature_scoped(window):
            continue
        if "add to cart" not in joined and "add to basket" not in joined:
            s = max(0, m.start() - 60)
            return "OutOfStock", raw[s:m.end() + 60]
        break
    # 2026-11-17 fix20 (Sunwink batch-47): an "in stock" hit that is
    # marketplace-scoped ("Always in stock on Amazon") describes the
    # marketplace, not this store's stock — skip it, same spirit as the
    # pickup-scoped exclusion above. Only an unscoped hit counts.
    for m in re.finditer(r"in stock", joined):
        window = joined[max(0, m.start() - 100):m.end() + 100]
        if _is_marketplace_scoped(window):
            continue
        return "InStock", None
    if "add to cart" in joined or "add to basket" in joined:
        return "InStock", None
    return None, None


def page_title_product(doc):
    for xp in ('//meta[@property="og:title"]/@content',):
        v = doc.xpath(xp)
        if v:
            return v[0].strip()
    h1 = doc.xpath('//h1')
    if h1:
        return " ".join((h1[0].text_content() or "").split()).strip()
    t = doc.xpath('//title')
    if t:
        return " ".join((t[0].text_content() or "").split()).strip()
    return None

# ------------------------------------------------------------- emails ------

EMAIL_PREF = ("contact@", "hello@", "support@", "info@", "sales@", "help@",
              "orders@", "shop@", "team@", "hi@")
EMAIL_JUNK = ("example.", "sentry", "wixpress", "godaddy", "domain", ".png",
              ".jpg", ".webp", ".heic", ".gif", ".svg", "@2x", "@3x",
              "your-email", "email@", "name@", "wordpress", "schema",
              "noreply", "no-reply", "donotreply", "mailer-daemon", "xxx")

# fix31 (batch-141 Kinn Studio): JS filenames like
# "es-module-shims@1.8.2.min.js" match EMAIL_RE (domain "1.8.2.min.js"
# ends in a 2+ letter TLD). Reject addresses whose domain ends in a
# file extension — no real mailbox domain does.
EMAIL_FILE_EXTS = (".js", ".css", ".json", ".map", ".woff", ".woff2",
                   ".ttf", ".eot", ".ico", ".txt", ".xml", ".pdf",
                   ".zip", ".min.js", ".min.css")


def _is_file_artifact(email):
    domain = email.rpartition("@")[2]
    return any(domain.endswith(ext) for ext in EMAIL_FILE_EXTS)


# fix33 (batch-143 Diptyque): template placeholder domains like
# "nom@exemple.com" slipped through EMAIL_JUNK ("example." does not
# match the French "exemple"). Reject reserved/example domains —
# no real merchant mailbox lives there, and a send to one is wasted.
EMAIL_PLACEHOLDER_DOMAINS = (
    "example.com", "example.org", "example.net", "example.fr",
    "exemple.com", "exemple.fr", "exemple.org", "exemple.net",
    "domain.com", "yourdomain.com", "yoursite.com", "mysite.com",
    "test.com", "localhost",
)
EMAIL_PLACEHOLDER_TLDS = (".example", ".test", ".invalid", ".localhost")


def _is_placeholder_domain(email):
    domain = email.rpartition("@")[2]
    if domain in EMAIL_PLACEHOLDER_DOMAINS:
        return True
    if any(domain.endswith("." + d) for d in EMAIL_PLACEHOLDER_DOMAINS):
        return True
    return any(domain.endswith(t) for t in EMAIL_PLACEHOLDER_TLDS)


# fix41 (batch-151 July): template placeholder mailboxes like
# "your@email.com" pair a placeholder local part with a generic
# domain. fix33 only rejected placeholder *domains*, so these
# slipped into the mailbox pool (also seen in batches 29/34/40/
# 43/45/60/70). Reject only when BOTH sides look templated —
# a real "test@realstore.com" or "yourname@shop.com" stays.
# fix50 (batch-161 Logee's): form-template residue "you@email.com"
# — local "you" was not in the set, so it slipped through as
# other_domain. Same both-sides rule: "you@realstore.com" stays.
# fix64 (batch-175 Breville): privacy-template residue
# "first.last@mail.com" — dotted template local was not in the set,
# so it slipped into the mailbox pool. Same both-sides rule:
# "first.last@realstore.com" stays (generic domain required).
EMAIL_PLACEHOLDER_LOCALS = ("your", "yourname", "you", "test", "example",
                            "exemple", "nom", "name", "user", "email",
                            "first.last", "firstname.lastname",
                            "first_name.last_name", "fname.lname",
                            "first_last")
EMAIL_PLACEHOLDER_GENERIC_DOMAINS = (
    "email.com", "example.com", "exemple.com", "domain.com",
    "yourdomain.com", "yoursite.com", "mysite.com", "test.com",
    "mail.com", "website.com",
)


# fix83 (batch-194 Nanrobot): "example@gmail.com" — local "example"
# on a free-mail domain slipped through because gmail.com is not in
# the generic-domain set. The exact local "example" (and French
# "exemple") is reserved template text on ANY domain and is never
# a merchant outreach inbox, so it is rejected without the
# both-sides condition. All other placeholder locals keep the
# both-sides rule ("test@realstore.com" stays).
EMAIL_PLACEHOLDER_LOCALS_ALWAYS = ("example", "exemple")


def _is_placeholder_local(email):
    local, _, domain = email.rpartition("@")
    if local in EMAIL_PLACEHOLDER_LOCALS_ALWAYS:
        return True
    if local not in EMAIL_PLACEHOLDER_LOCALS:
        return False
    return domain in EMAIL_PLACEHOLDER_GENERIC_DOMAINS


# fix74 (batch-185 Blendtec): order/tracking IDs glued to a domain
# ("4525754798907392@blendtec.com") match EMAIL_RE and were counted
# as same-domain mailboxes. A pure-digit local part is never a
# merchant outreach inbox — reject it like other template residue.
# Alphanumeric locals with digits ("shop2@", "support24@") stay.
def _is_numeric_local(email):
    local = email.rpartition("@")[0]
    return bool(local) and local.isdigit()


# fix75 (batch-186 UPPAbaby): template residue "+bot@ibou.io" matched
# EMAIL_RE (plus is allowed inside a local part for plus-addressing,
# but a local part that *starts* with punctuation has no base mailbox
# and is never a merchant outreach inbox). Reject locals whose first
# character is not alphanumeric; "support+orders@" (base before +)
# stays.
def _is_punct_leading_local(email):
    local = email.rpartition("@")[0]
    return bool(local) and not local[0].isalnum()


# fix37: public suffixes that must never count as a brand parent domain
# (host shop.co.uk + mailbox @co.uk is NOT the same brand).
_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "com.au", "co.nz", "co.jp", "com.br", "co.in", "com.cn",
    "co.kr", "com.tw", "com.hk", "co.za", "com.mx", "com.sg", "co.il",
    "com.tr", "co.id", "com.my", "com.ph", "com.vn", "co.th",
})


def _same_brand_domain(mail_domain, host):
    """True when mail_domain is the host, a subdomain of it, or its
    direct parent brand domain (fix37, batch-147 Dollar Shave Club:
    final host us.dollarshaveclub.com, mailbox members@dollarshaveclub.com
    was flagged other_domain_only). Parent-company domains with no
    suffix relation (amorepacific.com vs innisfree.com) stay other."""
    if not host or not mail_domain:
        return False
    if mail_domain == host or mail_domain.endswith("." + host):
        return True
    # host is a storefront subdomain of the mailbox's brand domain:
    # only the direct parent (host minus its first label) counts, and
    # never a bare public suffix.
    if host.endswith("." + mail_domain) \
            and mail_domain not in _PUBLIC_SUFFIXES \
            and mail_domain.count(".") >= 1:
        parent = host.split(".", 1)[1]
        return parent == mail_domain
    return False


def _bare_host(host):
    """fix51 (batch-162 HelloFresh): netloc keeps an explicit port
    (www.hellofresh.com:443) and optional userinfo, which breaks the
    same-brand check. Strip both, lowercase, drop www. Annotation
    layer only — judgments untouched."""
    h = (host or "").strip().lower()
    h = h.rpartition("@")[2] if "@" in h else h
    h = h.split(":")[0].removeprefix("www.")
    return h


def email_domain_status(emails, host):
    """fix34 (problem #16, batches 88/142/143/144): an extracted mailbox
    on another brand's domain (jared@williamhenry.com on Tanner Goods,
    contact@anecdotecandle.com on anecdotecandles.com, parent-company
    domains like amorepacific.com) is not a sendable route until a human
    verifies it on the contact page. Annotation only — `emails` is
    unchanged; counters must use `same_domain` to call a store sendable.
    Returns (status, same_domain, other_domain)."""
    host = _bare_host(host)
    same, other = [], []
    for e in emails:
        d = e.rpartition("@")[2].lower()
        if _same_brand_domain(d, host):
            same.append(e)
        else:
            other.append(e)
    if same:
        return "same_domain", same, other
    if other:
        return "other_domain_only", same, other
    return "none", same, other


# fix71 (batch-182 SimpliSafe): compliance-role mailboxes (privacy@,
# legal@, tos@, dpo@...) are legal/regulatory inboxes, not merchant
# outreach routes — a store whose only same-domain mailboxes are
# compliance roles must not be counted sendable without a human
# check. Annotation only: `emails` and `email_domain_status` are
# unchanged; counters must exclude `emails_compliance` from the
# sendable set. Prefixed forms (privacy-team@) count via the first
# hyphen segment.
EMAIL_COMPLIANCE_LOCALS = ("privacy", "legal", "tos", "dpo",
                           "compliance", "abuse", "copyright",
                           "dmca", "accessibility")


def compliance_email_annotation(emails):
    """Return the compliance-role subset of `emails`, or None when
    none match (silent default, same convention as other *_annotation
    helpers)."""
    hits = []
    for e in emails:
        local = e.rpartition("@")[0].lower()
        head = local.split("-", 1)[0].split(".", 1)[0].split("_", 1)[0]
        if local in EMAIL_COMPLIANCE_LOCALS \
                or head in EMAIL_COMPLIANCE_LOCALS:
            hits.append(e)
    return hits or None


EMAIL_LOCAL_PREF = ("contact", "hello", "support", "info", "sales", "help",
                    "orders", "shop", "team", "hi", "care")


def _clean_email(raw):
    """Strip glued-prefix artifacts (fix24, batch-89 Omsom: "nsales@" for
    "sales@"). Only when the local part is exactly one extra letter glued
    onto a known mailbox name — real mailboxes like "nsales@" with a
    deliberate prefix are rare, and a wrong address wastes a send."""
    if "@" not in raw:
        return raw
    local, _, domain = raw.partition("@")
    for pref in EMAIL_LOCAL_PREF:
        if local == pref:
            return raw
        if len(local) == len(pref) + 1 and local.endswith(pref) \
                and local[0].isalpha():
            return pref + "@" + domain
    return raw


def extract_emails(html_text):
    found = []
    text = html_text or ""
    for m in EMAIL_RE.finditer(text):
        # boundary: a letter/digit glued to the left means the regex ate
        # part of a preceding word ("on sales@" -> "nsales@"); the real
        # address starts later. Skip and let _clean_email handle the rest.
        if m.start() > 0 and (text[m.start() - 1].isalnum()
                              or text[m.start() - 1] in "._%+-"):
            continue
        e = m.group(0).strip(".'\"<>").lower()
        # artifact of JSON-escaped HTML: "\u003einfo@x.com" -> "info@x.com"
        e = re.sub(r"^u00[0-9a-f]{2}", "", e)
        e = _clean_email(e)
        if _is_file_artifact(e):
            continue
        if _is_placeholder_domain(e):
            continue
        if _is_placeholder_local(e):
            continue
        if _is_numeric_local(e):
            continue
        if _is_punct_leading_local(e):
            continue
        if any(j in e for j in EMAIL_JUNK):
            continue
        if e not in found:
            found.append(e)
    found.sort(key=lambda e: next((i for i, p in enumerate(EMAIL_PREF)
                                    if e.startswith(p)), 99))
    # drop prefix-extended junk twins ("care@x.complease" when "care@x.com"
    # was also found — an artifact of adjacent page text)
    clean = []
    for e in sorted(found, key=len):
        if not any(e.startswith(k) and e != k for k in clean):
            clean.append(e)
    return [e for e in found if e in clean]

# ------------------------------------------------------------ platform -----

def detect_platform(html_text, final_url):
    low = (html_text or "").lower()
    if "cdn.shopify.com" in low or "shopify" in low and "myshopify" in low \
            or "shopify.theme" in low or "cdn.shopify" in low:
        return "Shopify"
    if "woocommerce" in low or ("wp-content" in low and "product" in low):
        return "WooCommerce"
    if "wp-content" in low:
        return "WordPress/other"
    return "unknown"


_COLLECTION_SEGMENTS = {"shop", "collections", "category"}

# fix42 sentinel: distinguishes "vis_avail not passed" (legacy
# two-arg calls) from an explicit None (availability missing).
_UNSET_AVAIL = object()


def _is_collection_path(path):
    """2026-11-27 fix25 (batch-93 Cleancult, #21): some stores nest
    collection index pages under /products/shop/* — enumerating them
    as product pages yields false missing_structured_data. A path
    whose segment right after /products/ (or /product/) is a known
    collection word is an index page, not a product."""
    segs = [s for s in (path or "").split("/") if s]
    for i, s in enumerate(segs):
        if s in ("products", "product") and i + 1 < len(segs) \
                and segs[i + 1] in _COLLECTION_SEGMENTS:
            return True
    return False


# 2026-11-27 fix43 (batch-154 Galison, #19-1): Shopify CDN image URLs
# live under /cdn/shop/products/*.jpg — they contain "/products/" so
# the enumerators accepted them as product pages, yielding false
# missing_structured_data on image files. File-extension and CDN
# paths are never product pages; exclude them in both enumerators.
# Judgment logic is unchanged; this only stops enumerating non-pages.
_NON_PRODUCT_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp",
                     ".svg", ".avif", ".css", ".js", ".json", ".xml",
                     ".pdf", ".mp4", ".woff", ".woff2", ".ttf")


def _is_non_product_url(path):
    """fix43: True when the path is a file/CDN asset, not a page."""
    p = (path or "").lower().split("?")[0].rstrip("/")
    if "/cdn/" in p or "/files/" in p:
        return True
    return p.endswith(_NON_PRODUCT_EXTS)


def manual_review_reason(vis, info, vis_avail=_UNSET_AVAIL):
    """2026-11-27 fix25 (batch-98 Stance, #24): when structured offers
    exist but no visible price could be extracted (JS-rendered price),
    the page must not silently judge clean — flag it for manual
    review. Judgment logic is unchanged; this only surfaces the gap.

    2026-11-27 fix42 (batch-93 ATTITUDE, #21-3): same gap on the
    availability side — structured offers carry availability but no
    visible availability could be extracted (page shows Sold Out in
    a form the static parser does not recognise). Flagged as
    visible_availability_missing; annotation only."""
    if info.get("offers") and vis is None:
        return "visible_price_missing"
    if vis_avail is not _UNSET_AVAIL and vis_avail is None:
        if any(o.get("availability") for o in info.get("offers", [])):
            return "visible_availability_missing"
    return None


def availability_review_reason(vis_avail, info):
    """fix42 helper: visible availability missing while structured
    offers carry availability (annotation only)."""
    if vis_avail is None and any(
            o.get("availability") for o in info.get("offers", [])):
        return "visible_availability_missing"
    return None


# 2026-11-27 fix38 (batch-147 Blind Barber, #25 family): when the
# visible availability came from template/button text alone (no
# embedded variant flags, no page-level META) and it disagrees with
# the structured availability, the mismatch rests on the weakest
# evidence class — flag it so the reviewer checks the .js variant
# data first. Annotation only; judgments unchanged.
def weak_availability_annotation(vis_avail, vis_evidence, emb_avail,
                                 structured_avail):
    if not vis_avail or not structured_avail:
        return None
    if vis_avail == structured_avail:
        return None
    if emb_avail:
        return None
    if vis_evidence and "meta product:availability" in vis_evidence:
        return None
    return "weak_visible_availability"


# 2026-11-27 fix39 (batch-136 Denik wire-o): visible $16.97 vs
# structured $16.99 — a 2-cent gap just over the 0.01 judge tolerance
# fires price_mismatch, but at this magnitude the likeliest mechanism
# is display rounding (theme rounds the buy-box price, JSON-LD keeps
# the exact variant price). Annotation only; judgments unchanged, so
# the reviewer verifies the .js variant price first instead of
# treating it as a feed error. Only fires when the closest structured
# price is within 5 cents and no exact (<=0.01) match exists.
def rounding_annotation(vis, info):
    if not vis or vis.get("ambiguous"):
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    vprice = vis["amount"]
    closest = min(abs(p - vprice) for p in prices)
    if 0.01 < closest <= 0.05:
        return "suspected_display_rounding"
    return None


# 2026-11-29 fix80 (batch-191 Mount-It): visible price is a whole
# dollar amount exactly $0.99 below a structured price (229 vs
# 229.99 on all 3 pages; .js variant prices agree with structured).
# The theme shows a truncated whole-dollar display price while the
# buy box / JSON-LD keep the .99 price. Annotation only; judgments
# unchanged — the reviewer verifies the buy-box/.js price first
# instead of treating it as a feed error. Only fires when the
# visible price has no cents, no exact (<=0.01) match exists, and
# some structured price sits 0.985..0.995 above it.
def whole_dollar_truncation_annotation(vis, info):
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis["amount"]
    if abs(vprice - round(vprice)) > 0.001:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    if any(0.985 <= (p - vprice) <= 0.995 for p in prices):
        return "suspected_whole_dollar_truncation"
    return None


def aggregate_range_annotation(vis, info):
    """fix44 (batch-91 #19-2: Positive Grid Spark 2 visible $244 vs
    AggregateOffer lowPrice $239, 4 variants $239..$244): a visible
    price that matches no single structured price but falls inside an
    AggregateOffer's [lowPrice, highPrice] range is a variant inside
    the range, not evidence the feed is wrong. Annotation only —
    judge_all is unchanged; the reviewer confirms the variant price
    on the page before any outreach. Returns
    "suspected_aggregate_range" when the visible price is strictly
    inside such a range (endpoint equality already matches in
    judge_all or is the high end itself), else None."""
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis["amount"]
    for o in info.get("offers", []):
        low, high = o.get("price"), o.get("high_price")
        if low is None or high is None or high <= low:
            continue
        if low - 0.01 <= vprice <= high + 0.01:
            return "suspected_aggregate_range"
    return None


def aggregate_offer_annotation(info):
    """fix52 (recon 2026-11-27: Debutify/AEOuse both carry Google's
    rule that variants must not be represented by an AggregateOffer
    price range in place of a single price): the mere presence of an
    AggregateOffer is itself a merchant-list risk, independent of
    whether the visible price happens to match today (fix44 only
    fires on a range-internal mismatch). Annotation only —
    judge_all is unchanged. Returns "aggregate_offer_present" when
    any priced offer is an AggregateOffer, else None."""
    for o in info.get("offers", []):
        if o.get("is_aggregate"):
            return "aggregate_offer_present"
    return None


def archive_page_annotation(title, info):
    """fix53 (batch-164 Legion Athletics): WooCommerce category
    archives live under /products/<category>/ (e.g. /products/on-sale/,
    /products/protein-supplements/) and carry the archive title
    "<Category> Archives" with no Product structured data, so the
    enumerators accept them as product pages and judge_all reports
    missing_structured_data on a listing page. A real product page
    never titles itself "... Archives" and always carries offers;
    requiring BOTH the Archives title word AND zero structured
    offers keeps the annotation silent on genuine products.
    Annotation only — judge_all is unchanged; the reviewer excludes
    flagged pages from missing-data findings instead of re-deriving
    the Woo archive shape per batch. Returns
    "suspected_archive_page" or None."""
    if not title or info.get("offers"):
        return None
    if re.search(r"\barchives?\b", title, re.I):
        return "suspected_archive_page"
    return None


_QUESTIONNAIRE_MARKERS = re.compile(
    r"\b(quiz|formula|consult\w*|questionnaire|prescription|rx)\b", re.I)


def category_index_annotation(vis, info, url, embedded_count=0):
    """fix60 (batch-171 Hario / batch-167 Little Spoon): non-Shopify
    category index pages live under /product/<category>/ (e.g.
    /product/coffee/, /product/tea/, /products/babyblends) with no
    Product structured data and no visible buy-box price, so the
    enumerators accept them as product pages and judge_all reports
    missing_structured_data on a listing page. Requiring ALL of
    (path is exactly /product|products/<single segment>, zero
    structured offers, no visible price) keeps the annotation silent
    on genuine product pages, which carry offers or a buy-box price.
    Annotation only — judge_all is unchanged; the reviewer excludes
    flagged pages from missing-data findings instead of re-deriving
    the category-index shape per batch. Returns
    "suspected_category_index" or None.

    fix78 (batch-189 Winix): Cafe24-style stores serve category lists
    under /product/list/<id> (e.g. /product/list/002) — three segments,
    so the fix60 two-segment rule stays silent while judge_all still
    reports missing_structured_data on a listing page. The same
    zero-offers + no-visible-price guard plus a literal list/category
    middle segment keeps the annotation silent on genuine product
    pages (which carry offers or a buy-box price) and on ordinary
    three-segment product URLs whose middle segment is a handle.

    fix85 (batch-196 WinkBeds): a genuine JS-rendered product page
    (fix82) also matches the two-segment shape, so both annotations
    fired on the same page and the reviewer had to re-derive which
    one wins. Embedded variant flags prove a real product page — a
    category index never embeds them — so when embedded_count > 0
    this annotation stays silent and fix82 alone routes the page to
    rendered-page verification."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    try:
        if int(embedded_count) > 0:
            return None
    except (TypeError, ValueError):
        pass
    segs = [s for s in urlparse(url or "").path.split("/") if s]
    if len(segs) == 2 and segs[0] in ("product", "products"):
        return "suspected_category_index"
    if (len(segs) == 3 and segs[0] in ("product", "products")
            and segs[1].lower() in ("list", "category", "categories")):
        return "suspected_category_index"
    return None


def visible_only_annotation(vis, info):
    """fix61 (batch-172 Owala): a genuine product page can render a
    visible buy-box price while emitting NO Product structured data
    at all (theme renders price from JS/liquid but no JSON-LD
    offers). judge_all reports missing_structured_data — the same
    verdict as a listing/category page with no price at all — but
    the two shapes need opposite reviewer handling: visible-price-
    without-structured-data is a real feed gap (Google reads the
    landing page price but has no structured offer to reconcile),
    while no-price-no-offers is usually an enumeration artifact
    (fix53/fix54/fix60 family). Fires only when a visible price was
    actually extracted AND structured offers are empty. Annotation
    only — judge_all is unchanged. Returns
    "visible_price_without_structured_data" or None."""
    if info.get("offers"):
        return None
    if not vis or vis.get("amount") is None:
        return None
    return "visible_price_without_structured_data"


_CONTENT_SEGMENTS = frozenset({
    "stories", "blog", "journal", "articles", "news", "magazine",
})


def content_page_annotation(vis, info, url):
    """fix63 (batch-174 AIAIAI): editorial content pages live under
    /stories/... (e.g. /stories/products/<story-slug>) and carry no
    Product structured data and no buy-box price by design, so the
    enumerators accept them as product pages and judge_all reports
    missing_structured_data on a story page. Requiring ALL of (first
    path segment is an editorial segment, zero structured offers, no
    visible price) keeps the annotation silent on genuine product
    pages, which carry offers or a buy-box price — including genuine
    /products/... pages that merely mention a story in the handle.
    Annotation only — judge_all is unchanged; the reviewer excludes
    flagged pages from missing-data findings instead of re-deriving
    the editorial-page shape per batch. Returns
    "suspected_content_page" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    segs = [s for s in urlparse(url or "").path.split("/") if s]
    if segs and segs[0].lower() in _CONTENT_SEGMENTS:
        return "suspected_content_page"
    return None


def html_suffix_annotation(vis, info, url):
    """fix77 (batch-187 CamelBak / batch-188 Weber Genesis): non-Shopify
    platforms such as Salesforce Commerce serve product pages under a
    .html suffix (e.g. /product/<slug>.html) where the scanner extracts
    neither a visible buy-box price nor Product structured offers, so
    judge_all reports missing_structured_data on a page whose price and
    schema render through a different stack. Requiring ALL of (path ends
    in .html, zero structured offers, no visible price) keeps the
    annotation silent on genuine Shopify product pages, which carry
    offers or a buy-box price, and on .html pages that do expose either
    signal. Annotation only — judge_all is unchanged; the reviewer
    verifies the platform shape before treating the gap as a feed
    finding. Returns "suspected_non_shopify_html_page" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    path = urlparse(url or "").path.lower()
    if path.endswith(".html"):
        return "suspected_non_shopify_html_page"
    return None


def series_landing_annotation(vis, info, url, title):
    """fix81 (batch-192 DXRacer): series landing pages live under
    /products/<category>/<series-slug> (e.g.
    /products/gaming-chairs/drifting, title "DXRACER DRIFTING Series")
    with no Product structured data and no visible buy-box price, so
    the enumerators accept them as product pages and judge_all reports
    missing_structured_data on a series index. The fix60 two-segment
    rule and the fix78 list/category middle-segment rule both stay
    silent here (three segments, middle is a category handle).
    Requiring ALL of (path is exactly /product|products/<seg>/<seg>,
    zero structured offers, no visible price, and the word "Series"
    in the title) keeps the annotation silent on genuine product
    pages, which carry offers or a buy-box price — including genuine
    products whose title mentions a series. Annotation only —
    judge_all is unchanged; the reviewer excludes flagged pages from
    missing-data findings instead of re-deriving the series shape per
    batch. Returns "suspected_series_landing_page" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    if not title or not re.search(r"\bseries\b", title, re.I):
        return None
    segs = [s for s in urlparse(url or "").path.split("/") if s]
    if len(segs) == 3 and segs[0] in ("product", "products"):
        return "suspected_series_landing_page"
    return None


def js_rendered_product_annotation(vis, info, embedded_count):
    """fix82 (batch-193 Aventon): a genuine Shopify product page can
    expose neither a visible buy-box price nor Product structured
    offers in the server HTML — both render through JS — while still
    embedding this product's variant availability flags (Aventon:
    16 variants, visible_availability InStock from embedded flags).
    judge_all reports missing_structured_data and fix60 flags the
    two-segment path as suspected_category_index, but a category
    index never embeds variant flags; their presence proves a real
    product page whose price/schema need a rendered-page check, not
    an enumeration artifact. Requiring ALL of (zero structured
    offers, no visible price, embedded variant count > 0) keeps the
    annotation silent on genuine products with offers or a buy-box
    price and on listing pages with no variant data. Annotation
    only — judge_all is unchanged; the reviewer routes flagged
    pages to rendered-page verification instead of counting them
    as category indexes. Returns
    "suspected_js_rendered_product_page" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    try:
        n = int(embedded_count)
    except (TypeError, ValueError):
        return None
    if n > 0:
        return "suspected_js_rendered_product_page"
    return None


_BUNDLE_BUILDER_HANDLES = (
    "build-your-own-bundle", "build-a-bundle", "build-your-bundle",
    "bundle-builder", "create-your-bundle", "build-your-own-box",
    "build-a-box",
)
_BUNDLE_BUILDER_TITLES = (
    "build your own bundle", "bundle builder", "build your bundle",
    "create your bundle", "build your own box",
)
# fix89 (batch-200 NuttZo / Ground Up): suffix/pack variants of the
# same configurator landing missed the exact-match sets above —
# "create-your-own-bundle-save" (promo suffix) and "build-your-pack"
# (pack instead of bundle/box). Prefix + container-word matching
# catches the family without firing on plain product handles:
# the handle must START with a builder verb phrase AND carry a
# container word (bundle/box/pack). Titles use the same two-part
# test as substrings. Exact sets stay as the fast path.
_BUNDLE_BUILDER_HANDLE_PREFIXES = (
    "build-your-", "create-your-", "build-a-", "create-a-",
)
_BUNDLE_BUILDER_CONTAINER_WORDS = ("bundle", "box", "pack")
_BUNDLE_BUILDER_TITLE_VERBS = ("build your", "create your")


def bundle_builder_page_annotation(vis, info, url, title):
    """fix88 (batch-198 Hello Products): a build-your-own-bundle
    landing page (/products/build-your-own-bundle, title "build your
    own bundle") exposes neither a visible buy-box price nor Product
    structured offers by design — the total is computed by the
    configurator after the shopper picks items — so judge_all
    reports missing_structured_data on a configurator landing page,
    and fix82 only routes it to a generic rendered-page check.
    fix30 needs a real price mismatch and stays silent here.
    Requiring ALL of (zero structured offers, no visible price, a
    bundle-builder tell in the URL handle or the page title) keeps
    the annotation silent on genuine products with offers or a
    buy-box price and on plain double-missing pages. Embedded
    variant flags do not silence it: the Hello sample carries 4
    (the pickable items), and the handle/title tell is what
    distinguishes a configurator landing from a JS-rendered
    product. Annotation only — judge_all is unchanged; the
    reviewer excludes flagged pages from missing-data findings.
    Returns "suspected_bundle_builder_page" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    handle = _product_handle(urlparse(url or "").path).lower()
    if handle in _BUNDLE_BUILDER_HANDLES:
        return "suspected_bundle_builder_page"
    # fix89: builder-prefix + container-word family match.
    if handle.startswith(_BUNDLE_BUILDER_HANDLE_PREFIXES) and any(
            w in handle for w in _BUNDLE_BUILDER_CONTAINER_WORDS):
        return "suspected_bundle_builder_page"
    low_title = (title or "").strip().lower()
    if low_title in _BUNDLE_BUILDER_TITLES:
        return "suspected_bundle_builder_page"
    if any(v in low_title for v in _BUNDLE_BUILDER_TITLE_VERBS) and any(
            w in low_title for w in _BUNDLE_BUILDER_CONTAINER_WORDS):
        return "suspected_bundle_builder_page"
    return None


def unpriced_product_annotation(vis, info):
    """fix90 (batch-201 Tiki Pets): the page carries a Product
    JSON-LD block but no priced Offer (structured_info source
    "JSON-LD (Product, no priced offers)") and no visible buy-box
    price either, so judge_all reports missing_structured_data —
    the same verdict as a page with no Product markup at all.
    The two shapes need different reviewer handling: true missing
    means the store publishes no machine-readable product data,
    while unpriced Product means the markup exists but the price
    never made it into an Offer (WooCommerce themes that emit
    Product without offers, or offers with no price). Requiring
    ALL of (Product present, no positive-priced offer, no visible
    price, not malformed) keeps the annotation silent on priced
    pages, on true-missing pages, and on malformed blocks (which
    judge_all already labels separately). Annotation only —
    judge_all is unchanged; the reviewer routes flagged pages to
    "add priced Offer" instead of "add Product markup".
    Returns "suspected_unpriced_product" or None."""
    if vis and vis.get("amount") is not None:
        return None
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if any(o.get("price") is not None and o["price"] > 0
           for o in offers):
        return None
    return "suspected_unpriced_product"


def redirected_page_annotation(requested_url, final_url):
    """fix91 (batch-202 Pupford): an enumerated product handle
    redirected to the homepage (final path "/"), so scan_store
    recorded error="redirected_to_non_product_page" but the page
    kept the default judgments ["none"] and no annotation field —
    in results it reads as a clean product page and inflates
    clean-page counts. The redirect target is not a product page,
    so there is no comparable price/availability; flag it so the
    reviewer excludes it from product-page tallies instead of
    counting it clean. Fires only when the final path is the
    homepage or a WooCommerce product-category archive (the same
    two shapes scan_store already treats as non-product) AND the
    final path differs from the requested path — a product-to-
    product handle change stays silent. Annotation only —
    judge_all is unchanged. Returns
    "suspected_redirected_non_product" or None."""
    if not requested_url or not final_url:
        return None
    req_path = urlparse(requested_url).path or "/"
    fin_path = urlparse(final_url).path or "/"
    if fin_path == req_path:
        return None
    if fin_path in ("", "/") or "/product-category/" in fin_path:
        return "suspected_redirected_non_product"
    return None


def slow_store_annotation(elapsed_seconds, budget_seconds=180):
    """fix79 (batch-183 Sabai): one store hung the batch for ~14
    minutes (CPU spin, smoke-test timeout) and had to be dropped by
    hand, because scan_store recorded no per-store elapsed time.
    Recording elapsed seconds on every store result and flagging
    stores over the budget lets the reviewer spot slow stores from
    the results file instead of discovering them by wall clock.
    Annotation only — scan flow and judge_all are unchanged; the
    budget is a flag, not a hard abort. Returns
    "suspected_slow_store" or None."""
    try:
        elapsed = float(elapsed_seconds)
    except (TypeError, ValueError):
        return None
    if elapsed > float(budget_seconds):
        return "suspected_slow_store"
    return None


def questionnaire_pricing_annotation(vis, info, url, title):
    """fix54 (batch-165 Curology): Rx / questionnaire-priced pages
    (e.g. /products/hair-formula, /products/custom-formula-acne)
    carry no Product structured data and no visible price by design
    — price is quoted only after a medical questionnaire — so
    judge_all reports missing_structured_data on a page that never
    exposes a buy-box price. Requiring ALL THREE (zero structured
    offers, no visible price, and a quiz/formula/consult marker in
    the handle or title) keeps the annotation silent on ordinary
    missing-data pages. Annotation only — judge_all is unchanged;
    the reviewer excludes flagged pages from missing-data findings
    instead of re-deriving the Rx shape per batch. Returns
    "suspected_questionnaire_pricing" or None."""
    if info.get("offers"):
        return None
    if vis and vis.get("amount") is not None:
        return None
    text = f"{url or ''} {title or ''}"
    if _QUESTIONNAIRE_MARKERS.search(text):
        return "suspected_questionnaire_pricing"
    return None


_PACK_COUNT_PATTERNS = (
    re.compile(r"(\d+)\s*[- ]?pack\b", re.I),
    re.compile(r"pack\s+of\s+(\d+)", re.I),
)


def _pack_count(url, title):
    """Pack size N from the product handle / title ("10-pack",
    "Pack of 6"), 2..48, else None. Two different counts in the
    same handle+title are ambiguous evidence — stay silent."""
    text = f"{url or ''} {title or ''}"
    found = set()
    for pat in _PACK_COUNT_PATTERNS:
        for m in pat.finditer(text):
            n = int(m.group(1))
            if 2 <= n <= 48:
                found.add(n)
    return found.pop() if len(found) == 1 else None


def per_unit_price_annotation(vis, info, url, title):
    """fix49 (batch-160 True Classic): multipack pages often display
    the PER-UNIT price ("$9.99/shirt") while JSON-LD carries the
    pack total ($99.90 for a 10-pack) — judge_all correctly reports
    price_mismatch (Google official 12159029: bulk offers must
    submit the total price matching the prominently displayed
    price, so this shape is a genuine GMC risk), but the reviewer
    should verify the per-unit display first instead of re-deriving
    it per batch. Fires only on a real mismatch where visible x N
    (N from handle/title pack count) reproduces a structured price
    within per-unit cent-rounding tolerance. Annotation only —
    judge_all is unchanged."""
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis.get("amount")
    if vprice is None or vprice <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    n = _pack_count(url, title)
    if n is None:
        return None
    tol = 0.01 + 0.005 * n
    if any(abs(vprice * n - p) <= tol for p in prices):
        return f"suspected_per_unit_price:x{n}"
    return None


def cross_product_price_annotation(products):
    """fix47 (batch-158 Burt's Bees Baby, #21-1 family): when two or
    more product pages of the same store show the IDENTICAL visible
    price while their structured prices differ from each other, the
    shared visible price is one product's price leaking into the
    others' buy boxes (JS-rendered recommendation/bundle block) —
    the page where visible == structured owns the price, the rest
    are extraction artifacts, not feed errors. Returns the set of
    product indexes to flag "suspected_cross_product_price".
    Annotation only — judge_all is unchanged; the reviewer verifies
    the .js variant prices first. Pages without both prices, or
    flagged visible_ambiguous, never take part."""
    flagged = set()
    groups = {}
    for i, p in enumerate(products or []):
        vis = p.get("visible_price")
        sp = p.get("structured_price")
        if vis is None or sp is None or p.get("visible_ambiguous"):
            continue
        groups.setdefault(round(vis, 2), []).append(i)
    for _vis_price, idxs in groups.items():
        if len(idxs) < 2:
            continue
        sps = [products[i]["structured_price"] for i in idxs]
        if max(sps) - min(sps) <= 0.01:
            continue  # same price everywhere: legit (e.g. gift cards)
        for i in idxs:
            if abs(products[i]["visible_price"]
                   - products[i]["structured_price"]) > 0.01:
                flagged.add(i)
    return flagged


def constant_mismatch_annotation(products):
    """fix86 (batch-197 LifeStraw): complement to fix47. When two or
    more product pages of the same store share the IDENTICAL visible
    price AND the IDENTICAL structured price, yet visible != structured,
    the shared visible price is a site-wide accessory / replacement-
    filter / banner price rendered into every buy box, not each
    product's own price. fix47 skips this shape as "same price
    everywhere: legit" — true only when visible == structured (e.g.
    gift cards); a constant mismatch is not legit. Returns the set of
    product indexes to flag "suspected_constant_mismatch". Annotation
    only — judge_all is unchanged; the reviewer verifies the buy box /
    .js variant prices first. Pages without both prices, or flagged
    visible_ambiguous, never take part."""
    flagged = set()
    groups = {}
    for i, p in enumerate(products or []):
        vis = p.get("visible_price")
        sp = p.get("structured_price")
        if vis is None or sp is None or p.get("visible_ambiguous"):
            continue
        groups.setdefault((round(vis, 2), round(sp, 2)), []).append(i)
    for (vis_price, sp_price), idxs in groups.items():
        if len(idxs) < 2:
            continue
        if abs(vis_price - sp_price) <= 0.01:
            continue  # constant and matching: legit
        flagged.update(idxs)
    return flagged


def nested_category_annotation(products):
    """fix87 (batch-198 Twice): nested category pages live under
    /product/<category>/<subcategory> (e.g. /product/accessories/car)
    with no Product structured data and no visible buy-box price, so
    judge_all reports missing_structured_data on a listing page. The
    fix60 two-segment rule flags only the parent /product/<category>,
    the fix78 rule needs a literal list/category middle segment, and
    the fix81 rule needs the word "Series" in the title — all three
    stay silent on nested categories. Sibling evidence is precise:
    when the parent page in the same store sample is already flagged
    suspected_category_index, a double-missing child under that
    parent (zero structured offers, no visible price, no embedded
    variant flags) is a nested category, not a product. Returns the
    set of product indexes to flag "suspected_nested_category".
    Annotation only — judge_all is unchanged; the reviewer excludes
    flagged pages from missing-data findings. A child with offers, a
    visible price, or embedded variants (fix82 JS-rendered product)
    never takes part, and without a flagged parent in the sample the
    annotation stays silent."""
    flagged = set()
    parents = set()
    for p in products or []:
        if p.get("category_index_annotation") != "suspected_category_index":
            continue
        segs = [s for s in urlparse(p.get("url") or "").path.split("/")
                if s]
        if len(segs) == 2 and segs[0] in ("product", "products"):
            parents.add((segs[0], segs[1].lower()))
    if not parents:
        return flagged
    for i, p in enumerate(products or []):
        if p.get("visible_price") is not None:
            continue
        if p.get("structured_offer_count"):
            continue
        try:
            if int(p.get("embedded_variant_count") or 0) > 0:
                continue
        except (TypeError, ValueError):
            continue
        segs = [s for s in urlparse(p.get("url") or "").path.split("/")
                if s]
        if len(segs) != 3 or segs[0] not in ("product", "products"):
            continue
        if (segs[0], segs[1].lower()) in parents:
            flagged.add(i)
    return flagged


def duplicate_gtin_annotation(products):
    """fix109 (batch-222 Cobra Golf): the same valid-format GTIN
    published on two or more DIFFERENT product pages of one store.
    Google Merchant Center requires the correct GTIN for each
    product including variants — each product and variant has its
    own GTIN — and forbids submitting multiple products that use
    the same GTIN (GTIN help 6324461, A-grade, read this round;
    About unique product identifiers, Help 160161: UPIs uniquely
    distinguish products). fix103 owns malformed GTIN values and
    gtin_gap owns check-digit / restricted-prefix defects, but a
    well-formed GTIN reused across distinct products read clean.
    Batch-222 production evidence: Cobra Golf three distinct
    product pages all carry GTIN 847111111191. Returns the set of
    product indexes to flag "suspected_duplicate_gtin".
    Annotation only — judge_all is unchanged. Only valid-length
    (8/12/13/14-digit) values take part; pages sharing one URL
    (the same page enumerated twice) never fire."""
    flagged = set()
    groups = {}
    for i, p in enumerate(products or []):
        gtin = p.get("gtin")
        if not gtin:
            continue
        cleaned = str(gtin).strip().replace(" ", "").replace("-", "")
        if not (cleaned.isdigit() and len(cleaned) in (8, 12, 13, 14)):
            continue
        groups.setdefault(cleaned, []).append(i)
    for _gtin, idxs in groups.items():
        if len(idxs) < 2:
            continue
        urls = {(products[i].get("url") or "") for i in idxs}
        if len(urls) < 2:
            continue
        flagged.update(idxs)
    return flagged


def collection_landing_annotation(products):
    """fix110 (batch-223 Tecnifibre): collection landing pages
    enumerated as product pages share ONE collection title across
    distinct handles (Tecnifibre: three pages titled "TEXTILE PRO
    COLLECTION" at /en/products/blitz|command|select, zero
    structured offers, no visible buy-box price, no embedded
    variants), so judge_all reports missing_structured_data on a
    collection index. fix81 requires the word "Series" plus a
    three-segment /products/<seg>/<seg> path and stays silent
    here (locale-prefixed two-segment path, "Collection"
    wording); fix60/fix82 also stay silent (no embedded variant
    flags prove nothing either way). Requiring ALL of (zero
    structured offers, no visible price, embedded variant count
    0, the word "Collection" in the title, and the SAME title on
    2+ distinct URLs of one store) keeps the annotation silent
    on genuine products — a real product page carries offers, a
    buy-box price, or variant flags, and distinct genuine
    products do not share one identical collection title.
    Annotation only — judge_all is unchanged; the reviewer
    excludes flagged pages from missing-data findings. Returns
    the set of product indexes to flag
    "suspected_collection_landing_page"."""
    flagged = set()
    groups = {}
    for i, p in enumerate(products or []):
        if p.get("structured_offer_count"):
            continue
        if p.get("visible_price") is not None:
            continue
        try:
            if int(p.get("embedded_variant_count") or 0) > 0:
                continue
        except (TypeError, ValueError):
            continue
        title = (p.get("title") or "").strip()
        if not title or not re.search(r"\bcollection\b", title, re.I):
            continue
        groups.setdefault(title.lower(), []).append(i)
    for _title, idxs in groups.items():
        if len(idxs) < 2:
            continue
        urls = {(products[i].get("url") or "") for i in idxs}
        if len(urls) < 2:
            continue
        flagged.update(idxs)
    return flagged


def alias_domain_annotation(seed_domain, final_host, emails):
    """fix40 (batches 148/150: Intelligentsia intelligentsiacoffee.com ->
    intelligentsia.com, Greats greats.com -> greatsbrand.com): when the
    seed domain redirects to a different final host, mailboxes on the
    seed domain are flagged other_domain_only by fix34 even though they
    belong to the same store. Annotation only — judgments and
    email_domain_status are unchanged; the reviewer verifies the alias
    mailbox on the contact page before counting it sendable. Returns
    "seed_domain_alias" when a redirect happened and at least one
    mailbox sits on the seed domain, else None."""
    seed = _bare_host(seed_domain)
    host = _bare_host(final_host)
    if not seed or not host or seed == host:
        return None
    for e in emails or []:
        d = e.rpartition("@")[2].lower()
        if d == seed or d.endswith("." + seed):
            return "seed_domain_alias"
    return None


# 2026-11-27 fix27 (batch-137 Sheets + Brivika VAT note): two known
# mechanisms make a visible price legitimately differ from the
# JSON-LD price without the store's feed being wrong — subscription
# widgets (Recharge/Seal/Appstle/Bold/Skio) rewrite the buy-box price
# to the subscribe-and-save price but leave JSON-LD at the one-time
# price, and VAT-inclusive vs VAT-exclusive display differs by a
# 1.19-1.21 ratio. Both stay price_mismatch judgments (Google reads
# the same numbers), but the annotation tells the reviewer which
# mechanism to verify first instead of re-deriving it per batch.
# 2026-11-28 fix55 (batch-166 Clean People, WooCommerce): Woo stores
# use WooCommerce Subscriptions / WCSATT instead of the Shopify apps
# above — the buy-box shows the subscription price ($12) while
# JSON-LD keeps the one-time price ($33). Vendor fingerprints only
# ("woocommerce-subscriptions" plugin slug, "wcsatt" = WooCommerce
# All Products for Subscriptions); generic "subscribe-and-save"
# copy alone never fires (same conservatism as fix27).
_SUBSCRIPTION_MARKERS = (
    ("recharge", ("rechargepayments", "recharge.com", "rc-widget",
                  "recharge-subscription")),
    ("seal", ("seal-subscriptions", "seal subscriptions",
              "sealsubscriptions")),
    ("appstle", ("appstle",)),
    ("bold", ("bold-subscriptions", "boldsubscriptions",
              "boldcommerce")),
    ("skio", ("skio.com", "skio-subscription")),
    ("woo-subscriptions", ("woocommerce-subscriptions", "wcsatt")),
)


def subscription_widget_fingerprint(html_text):
    """Vendor name when a known subscription widget's script/markers
    are present in the page HTML, else None. Selling-plan attributes
    alone are too generic (Shopify emits them natively), so only
    vendor fingerprints count."""
    low = (html_text or "").lower()
    for vendor, marks in _SUBSCRIPTION_MARKERS:
        if any(m in low for m in marks):
            return vendor
    return None


def price_mismatch_annotation(vis, info, html_text):
    """Annotation for a would-be price_mismatch: which known benign
    mechanism to check first. Returns None when prices match, when
    the visible price is ambiguous, or when neither mechanism fits.
    Judgment logic is unchanged (annotation only)."""
    if not vis or vis.get("ambiguous"):
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    vprice = vis["amount"]
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    vendor = subscription_widget_fingerprint(html_text)
    if vendor and vprice < min(prices):
        return f"suspected_subscription_price:{vendor}"
    # fix56 (2026-11-28, Yumi batch-167): multi-variant pages carry low
    # variant prices below the subscribe price, so vprice < min(prices)
    # misses a real subscription discount (visible $28.90 = 85% of the
    # $34 one-time price, offers also $20/$24) and the VAT branch then
    # mislabels it (28.90/24 = 1.204). With a vendor fingerprint, a
    # visible price sitting at 50-99% of the nearest higher structured
    # price is the subscription mechanism to check first.
    if vendor:
        higher = [p for p in prices if p > vprice + 0.01]
        if higher and 0.5 <= vprice / min(higher) < 0.99:
            return f"suspected_subscription_price:{vendor}"
    for p in prices:
        for ratio in (p / vprice, vprice / p):
            if 1.185 <= ratio <= 1.215:
                return "suspected_vat_display"
    return None


def promo_display_annotation(vis, info):
    """2026-11-28 fix67: promo display price missing from structured
    data (Bobbie batch-167/14:0x browser read: buy box shows Trial
    $28 with struck $56 and 50% OFF badge, structured price stays
    $56 regular — the prominently displayed sale price is invisible
    to crawlers; Google Merchant Center Help 7331077 requires the
    sale price in structured data, A-level). Fires only when the
    visible price is below its struck compare-at, the compare-at
    equals a structured price, and the visible promo price itself
    is absent from structured prices. Annotation only, judgments
    unchanged (a promo-shaped gap is checked as promo first, never
    auto-cleared)."""
    if not vis or vis.get("ambiguous"):
        return None
    compare_at = vis.get("compare_at")
    if compare_at is None:
        return None
    vprice = vis["amount"]
    if not vprice < compare_at - 0.01:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    if any(abs(p - compare_at) <= 0.01 for p in prices):
        return "suspected_promo_display"
    return None


def structured_discount_annotation(vis, info):
    """2026-11-29 fix72: structured price sits at a round discount
    below the visible price (Poly & Bark batch-183: visible $799 /
    $4,494 vs structured $639.2 / $3,595.2, both exactly visible x0.8).
    Mirror image of fix67 promo_display: here the discount lives only
    in structured data while the buy box still shows full price, so
    crawlers read a sale price the shopper never sees. Fires only
    when no structured price matches the visible price and some
    structured price is 50-95% of visible within 0.2% of a 5-point
    discount step (0.50/0.55/.../0.95). The VAT zone (structured/
    visible 0.823-0.844) never lands on a step, so tax-display gaps
    stay with fix27's VAT annotation. Annotation only, judgments
    unchanged (checked as discount-in-structured first, never
    auto-cleared)."""
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis["amount"]
    if not vprice or vprice <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    for p in prices:
        if p >= vprice - 0.01:
            continue
        ratio = p / vprice
        if not 0.50 <= ratio <= 0.95:
            continue
        step = round(ratio * 20) / 20
        if 0.50 <= step <= 0.95 and abs(ratio - step) <= 0.002:
            return f"suspected_structured_discount:{int(round((1 - step) * 100))}pct"
    return None


def promo_discount_ratio_annotation(vis, info):
    """2026-11-29 fix73: promo display discount is a round step
    (Outer batch-184: visible Sale $1,121.25 vs Regular $1,495 is
    exactly 75%, and $98 vs $140 is exactly 70%; both sale prices
    absent from variants and structured data while the regular
    price matches structured data — fix67 already annotates the
    shape, this quantifies the step so buy-box reads can be
    prioritised by discount depth). Fires only when fix67's shape
    holds (visible below compare-at, compare-at in structured
    prices, visible absent from structured prices) and
    visible/compare-at is 50-95% within 0.2% of a 5-point step.
    Annotation only, judgments unchanged (checked as promo first,
    never auto-cleared)."""
    if not vis or vis.get("ambiguous"):
        return None
    compare_at = vis.get("compare_at")
    if compare_at is None or compare_at <= 0:
        return None
    vprice = vis["amount"]
    if not vprice or not vprice < compare_at - 0.01:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    if not any(abs(p - compare_at) <= 0.01 for p in prices):
        return None
    ratio = vprice / compare_at
    if not 0.50 <= ratio <= 0.95:
        return None
    step = round(ratio * 20) / 20
    if 0.50 <= step <= 0.95 and abs(ratio - step) <= 0.002:
        return f"suspected_promo_discount:{int(round((1 - step) * 100))}pct"
    return None


def visible_discount_annotation(vis, info):
    """2026-11-29 fix84: visible price sits at a round discount
    below the structured price with no struck compare-at to anchor
    fix67/fix73 (Renpho batch-195: visible $160 vs structured
    $199.99 is exactly 80%, compare-at absent, .js variant price
    $199.99 matches structured data — a promo-code/activity
    display the crawler cannot see). Mirror image of fix72
    structured_discount: here the discount lives only in the buy
    box while structured data still carries full price. Fires only
    when no structured price matches the visible price and the
    visible price is 50-95% of some structured price within 0.2%
    of a 5-point discount step (0.50/0.55/.../0.95). Annotation
    only, judgments unchanged (checked as promo display first,
    never auto-cleared)."""
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis["amount"]
    if not vprice or vprice <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    for p in prices:
        if p <= vprice + 0.01:
            continue
        ratio = vprice / p
        if not 0.50 <= ratio <= 0.95:
            continue
        step = round(ratio * 20) / 20
        if 0.50 <= step <= 0.95 and abs(ratio - step) <= 0.002:
            return f"suspected_visible_discount:{int(round((1 - step) * 100))}pct"
    return None


def og_price(doc):
    """2026-11-28 fix68 helper: Open Graph / product meta price.

    Alaminko mismatched-value guide (19:0x scouting candidate):
    og:price:amount carries the DEFAULT variant's price, and Google
    checks ?variant= landing pages against the feed's per-variant
    price — a stale og price on a variant URL reads as a mismatch
    even when the base page is clean. Returns (amount, currency),
    (None, None) when no og price meta is present. Amounts go
    through normalize_number so "1,299.00" / "49,00" parse like
    every other price in this file."""
    if doc is None:
        return None, None
    amount = None
    for xp in ('//meta[@property="og:price:amount"]/@content',
               '//meta[@property="product:price:amount"]/@content',
               '//meta[@property="og:price"]/@content'):
        vals = doc.xpath(xp)
        if vals:
            amount = normalize_number(vals[0])
            if amount is not None:
                break
    if amount is None:
        return None, None
    currency = None
    for xp in ('//meta[@property="og:price:currency"]/@content',
               '//meta[@property="product:price:currency"]/@content'):
        vals = doc.xpath(xp)
        if vals and str(vals[0]).strip():
            currency = str(vals[0]).strip()
            break
    return amount, currency


def og_price_annotation(vis, info, doc, url=""):
    """2026-11-28 fix68: og price drift (Alaminko candidate).

    Two drift shapes, annotation only, judgments unchanged:
    (a) og price matches NO structured price at all ->
        "suspected_og_price_drift" (crawlers/agents reading og
        tags see a third price that is neither the buy box nor
        the JSON-LD);
    (b) og price matches a structured price (the default variant)
        but this is a ?variant= landing page whose visible price
        differs from og -> "suspected_variant_og_drift" (the
        Alaminko shape: og stays on the default variant while
        the variant URL shows another price).
    Silent when there is no og price, no structured prices to
    compare against, or og agrees with both sides."""
    og_amount, _og_cur = og_price(doc)
    if og_amount is None or og_amount <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    og_matches_structured = any(
        abs(p - og_amount) <= 0.01 for p in prices)
    if not og_matches_structured:
        return "suspected_og_price_drift"
    if "variant=" in (url or "") and vis and not vis.get("ambiguous"):
        vprice = vis.get("amount")
        if vprice is not None and abs(vprice - og_amount) > 0.01:
            return "suspected_variant_og_drift"
    return None


def price_specification_gap(info, html_text):
    """2026-11-27 fix28: vendor name when a subscription widget is on
    the page, priced offers exist, and NONE of them carries a
    priceSpecification — the subscribe vs one-time price distinction
    is then invisible to crawlers/agents. Annotation only."""
    offers = info.get("offers", [])
    if not offers:
        return None
    vendor = subscription_widget_fingerprint(html_text)
    if not vendor:
        return None
    if any(o.get("has_price_specification") for o in offers):
        return None
    return vendor


def _gtin_check_digit_ok(digits):
    """GS1 check digit: from the right (excluding the check digit itself)
    multiply alternately by 3 and 1, sum, check = (10 - sum % 10) % 10."""
    if len(digits) not in (8, 12, 13, 14):
        return None
    if not digits.isdigit():
        return None
    total = 0
    # positions from right, excluding last digit: first gets x3
    for i, ch in enumerate(reversed(digits[:-1])):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return expected == int(digits[-1])


def gtin_gap(info):
    """2026-11-28 fix57: GTIN present but failing the GS1 check digit
    (Google requires valid GTINs; a wrong check digit is treated as an
    invalid identifier and can trigger limited performance /
    disapproval). Only flags all-digit GTIN-8/12/13/14 values whose
    check digit does not verify; ISBN-10 (10 chars) and non-numeric
    values stay silent. Annotation only, judgments unchanged.
    2026-11-28 fix59: restricted-prefix GTIN (Google Merchant Center
    Help "Restricted GTIN": values must not start with '2', '02' or
    '04' — reserved range). Checked before the check digit so a
    restricted value is reported as restricted even when its check
    digit happens to verify."""
    gtin = info.get("gtin")
    if not gtin:
        return None
    norm = "".join(ch for ch in str(gtin) if ch.isdigit())
    if len(norm) not in (8, 12, 13, 14):
        return None
    if norm.startswith("2") or norm.startswith("02") \
            or norm.startswith("04"):
        return "restricted_gtin_prefix"
    ok = _gtin_check_digit_ok(norm)
    if ok is False:
        return "invalid_gtin_check_digit"
    return None


def missing_gtin_annotation(info):
    """2026-11-29 fix92: priced Product page with no GTIN at all
    (batch-203 West Paw 0/2; dozens of prior batches hand-counted
    "GTIN 0/3" candidates in manual reviews). Google Merchant
    Center requires GTINs for branded products (Help 12159029 /
    9773429, A-grade); a priced Product block that carries no
    gtin/mpn identifier at all is a distinct triage shape from a
    present-but-invalid GTIN (fix57/fix59) and from true missing
    structured data. Fires only when a Product is present, at
    least one positive-priced offer exists, the extracted GTIN is
    empty, and the block is not malformed. Annotation only —
    judge_all is unchanged; the reviewer routes flagged pages to
    "add GTIN/MPN" instead of re-counting by hand.
    Returns "suspected_missing_gtin" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    gtin = info.get("gtin")
    if gtin and str(gtin).strip():
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_gtin"


def missing_description_annotation(info):
    """2026-11-29 fix93: priced Product page whose Product block
    carries no description text at all. Google Merchant Center
    requires a product description (Help 9773429 family, A-grade);
    a priced Product with price/GTIN/image in place but no
    description is a distinct triage shape from missing structured
    data and from the unpriced shape (fix90). Fires only when a
    Product is present, at least one positive-priced offer exists,
    no description text was captured, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_description" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    if info.get("has_description"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_description"


def overlong_description_annotation(info):
    """2026-12-01 fix124: priced Product page whose structured
    Product.description exceeds the GMC description length
    limit. Google Merchant Center Description help 6324468
    (A-grade, read this round: Required for each product;
    Format Limits "Description [description]: 1-5,000
    characters"; Schema.org property Product.description;
    Minimum requirements note "If your description doesn't
    fit within the character limit, Google will truncate it
    to fit. You'll receive a warning indicating that the
    description has been truncated") and the product data
    specification Help 7052112 (A-grade: Description Syntax
    "Plain Text. Max 5000 characters"); fix93
    (missing_description) fires only when no description
    exists, so a present-but-overlong description reads
    clean while Google silently truncates it, dropping the
    trailing specifications the same help page tells
    merchants to include. Fires only when a Product is
    present, at least one positive-priced offer exists, at
    least one captured Product description exceeds 5,000
    characters after stripping surrounding whitespace, and
    the block is not malformed. Each variant description
    maps to its own feed item, so any single overlong
    description fires. Annotation only — judge_all is
    unchanged. Returns "suspected_overlong_description"
    or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("description_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 5000 for n in lengths):
        return "suspected_overlong_description"
    return None


def missing_brand_annotation(info):
    """2026-11-29 fix94: priced Product page whose Product block
    carries no brand at all. Google Merchant Center requires the
    brand attribute for each product with a clearly associated
    brand or manufacturer (Help 6324351, A-grade; schema.org
    Product.brand); a priced Product with price/GTIN/description
    in place but no brand is a distinct triage shape from missing
    structured data and from the unpriced shape (fix90). Fires
    only when a Product is present, at least one positive-priced
    offer exists, no brand text was captured, and the block is
    not malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_brand" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    if info.get("has_brand"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_brand"


def overlong_brand_annotation(info):
    """2026-12-01 fix126: priced Product page whose structured
    Product.brand exceeds the GMC brand length limit. Google
    Merchant Center Brand help 6324351 (A-grade, read this round:
    Required for each product with a clearly associated brand or
    manufacturer; Format Limits "1-70 characters"; Schema.org
    property Product.brand, Type: Brand) and the product data
    specification Help 7052112 (A-grade: Brand Syntax "Max. 70
    characters"); fix94 (missing_brand) fires only when no brand
    exists, so a present-but-overlong brand (e.g. a full legal
    entity name or a store tagline published as brand) reads
    clean while the feed brand it maps to exceeds the limit
    Google accepts. Fires only when a Product is present, at
    least one positive-priced offer exists, at least one captured
    Product brand exceeds 70 characters after stripping
    surrounding whitespace, and the block is not malformed. Each
    variant brand maps to its own feed item, so any single
    overlong brand fires. Annotation only - judge_all is
    unchanged. Returns "suspected_overlong_brand" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("brand_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 70 for n in lengths):
        return "suspected_overlong_brand"
    return None


MPN_PLACEHOLDER_VALUES = frozenset((
    "n/a", "na", "-", "none", "null", "tbd", "unknown",
    "not applicable", "not-applicable", "not_available",
    "no mpn", "no sku", "0", "00", "000",
))


def _is_placeholder_mpn(value):
    """2026-11-30 fix96: placeholder MPN/SKU values (batch-207
    Canada Pooch sku="N/A") must not count as identifiers for
    fix95. Case-insensitive exact match after strip, plus
    punctuation-only values. Annotation-layer only."""
    if value is None:
        return True
    s = str(value).strip()
    if not s:
        return True
    if s.lower() in MPN_PLACEHOLDER_VALUES:
        return True
    if all(ch in "-_./" for ch in s):
        return True
    return False


def missing_mpn_annotation(info):
    """2026-11-30 fix95: priced Product page carrying neither a
    GTIN nor an MPN/SKU identifier. Google Merchant Center
    requires the MPN attribute for all products without a
    manufacturer-assigned GTIN (Help 6324482, A-grade;
    schema.org Product.mpn / Product.sku); a priced Product
    with no GTIN (fix92 shape) and no MPN/SKU fallback has no
    unique product identifier at all, a distinct triage shape
    from a GTIN-present page where MPN is optional. Fires only
    when a Product is present, at least one positive-priced
    offer exists, the extracted GTIN is empty, no MPN/SKU was
    captured, and the block is not malformed. Annotation only
    — judge_all is unchanged.
    Returns "suspected_missing_mpn" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    gtin = info.get("gtin")
    if gtin and str(gtin).strip():
        return None
    if info.get("has_mpn"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_mpn"


def overlong_mpn_annotation(info):
    """2026-12-01 fix127: priced Product page whose structured
    Product/Offer MPN exceeds the GMC MPN length limit. Google
    Merchant Center MPN help 6324482 (A-grade, read this round:
    Required for all products without a manufacturer-assigned
    GTIN; Format Limits "1-70 characters"; Schema.org property
    Product.mpn, Type: Text) and the product data specification
    Help 7052112 (A-grade, read this round: MPN Syntax "Max 70
    alphanumeric characters"); fix95 (missing_mpn) fires only
    when no MPN/SKU identifier exists, so a present-but-overlong
    MPN reads clean while the feed MPN it maps to exceeds the
    limit Google accepts. Fires only when a Product is present,
    at least one positive-priced offer exists, at least one
    captured non-placeholder MPN exceeds 70 characters after
    stripping surrounding whitespace, and the block is not
    malformed. Each variant MPN maps to its own feed item, so
    any single overlong MPN fires. Only the mpn key feeds this
    check; SKU maps to the GMC ID limit (fix125). Annotation
    only — judge_all is unchanged.
    Returns "suspected_overlong_mpn" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("mpn_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 70 for n in lengths):
        return "suspected_overlong_mpn"
    return None


def overlong_item_group_id_annotation(info):
    """2026-12-01 fix128: priced Product page whose structured
    Product/Offer itemGroupID exceeds the GMC item_group_id
    length limit. Google Merchant Center Item group ID help
    6324507 (A-grade, read this round: Limits "1-50
    characters", Type alphanumeric/underscores/dashes;
    schema.org Product.itemGroupID); variants sharing an
    overlong group ID cannot be grouped by Google as submitted,
    yet no prior annotation covered the group ID at all, so a
    present-but-overlong value read clean. Fires only when a
    Product is present, at least one positive-priced offer
    exists, at least one captured itemGroupID exceeds 50
    characters after stripping surrounding whitespace, and the
    block is not malformed. Annotation only — judge_all is
    unchanged.
    Returns "suspected_overlong_item_group_id" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("item_group_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 50 for n in lengths):
        return "suspected_overlong_item_group_id"
    return None


def overlong_color_annotation(info):
    """2026-12-01 fix129: priced Product page whose structured
    Product.color exceeds the GMC color length limit. Google
    Merchant Center Color help 6324487 (A-grade, read this round:
    Limits "1-100 characters total (1-40 characters per color)";
    Schema.org property Product.color, Type: Text) and the
    product data specification Help 7052112 (A-grade, read this
    round: Color Syntax "Max 100 alphanumeric characters (max
    40 characters per color)"); no prior annotation covered the
    color value at all, so a present-but-overlong color (e.g. a
    full variant description published as the color name) read
    clean while the feed color it maps to exceeds the total
    limit Google accepts. Fires only when a Product is present,
    at least one positive-priced offer exists, at least one
    captured Product color exceeds 100 characters after
    stripping surrounding whitespace, and the block is not
    malformed. Each variant color maps to its own feed item,
    so any single overlong color fires. Annotation only —
    judge_all is unchanged.
    Returns "suspected_overlong_color" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("color_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 100 for n in lengths):
        return "suspected_overlong_color"
    return None


def overlong_size_annotation(info):
    """2026-12-01 fix130: priced Product page whose structured
    Product.size exceeds the GMC size length limit. Google
    Merchant Center Size help 6324492 (A-grade, read this round:
    Limits "1-100 characters"; Schema.org property Product.size,
    Type: Text); no prior annotation covered the size value at
    all, so a present-but-overlong size (e.g. a full dimension
    description published as the size value) read clean while
    the feed size it maps to exceeds the limit Google accepts.
    Fires only when a Product is present, at least one
    positive-priced offer exists, at least one captured Product
    size exceeds 100 characters after stripping surrounding
    whitespace, and the block is not malformed. Each variant
    size maps to its own feed item, so any single overlong size
    fires. Annotation only — judge_all is unchanged.
    Returns "suspected_overlong_size" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("size_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 100 for n in lengths):
        return "suspected_overlong_size"
    return None


def overlong_material_annotation(info):
    """2026-12-01 fix131: priced Product page whose structured
    Product.material exceeds the GMC material length limit.
    Google Merchant Center Material help 6324410 (A-grade,
    read this round: Limits "0-200 characters"; Schema.org
    property Product.material, Type: Text) and the product
    data specification Help 7052112 (A-grade: Material Max.
    200 characters); no prior annotation covered the material
    value at all, so a present-but-overlong material (e.g. a
    full composition description published as the material
    value) read clean while the feed material it maps to
    exceeds the limit Google accepts. Fires only when a
    Product is present, at least one positive-priced offer
    exists, at least one captured Product material exceeds
    200 characters after stripping surrounding whitespace,
    and the block is not malformed. Each variant material
    maps to its own feed item, so any single overlong
    material fires. Annotation only — judge_all is unchanged.
    Returns "suspected_overlong_material" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("material_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 200 for n in lengths):
        return "suspected_overlong_material"
    return None


def overlong_pattern_annotation(info):
    """2026-12-01 fix132: priced Product page whose structured
    Product.pattern exceeds the GMC pattern length limit.
    Google Merchant Center Pattern help 6324483 (A-grade,
    read this round: Limits "0-100 characters"; Schema.org
    property Product.pattern, Type: Text) and the product
    data specification Help 7052112 (A-grade, read this
    round: Pattern Syntax "Max 100 characters"; Schema.org
    property: Yes); no prior annotation covered the pattern
    value at all, so a present-but-overlong pattern (e.g. a
    full graphic-print description published as the pattern
    value) read clean while the feed pattern it maps to
    exceeds the limit Google accepts. Fires only when a
    Product is present, at least one positive-priced offer
    exists, at least one captured Product pattern exceeds
    100 characters after stripping surrounding whitespace,
    and the block is not malformed. Each variant pattern
    maps to its own feed item, so any single overlong
    pattern fires. Annotation only — judge_all is unchanged.
    Returns "suspected_overlong_pattern" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("pattern_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 100 for n in lengths):
        return "suspected_overlong_pattern"
    return None


def invalid_gender_annotation(info):
    """2026-12-01 fix133: priced Product page whose structured
    gender value is not a GMC supported value. Google Merchant
    Center Gender help 6324479 (A-grade, read this round:
    Supported values "male", "female", "unisex" — "Note these
    values must be submitted in English"; Schema.org property
    Product.audience.suggestedGender, Type: Text); no prior
    annotation read the gender value at all, so a present-but-
    unsupported value (e.g. "mens", "women", "kids") read
    clean while the feed gender it maps to is unusable.
    Fires only when a Product is present, at least one
    positive-priced offer exists, at least one captured
    gender value (normalized: schema.org enumeration URL
    last segment, lowercased) is outside
    {male, female, unisex}, and the block is not malformed.
    Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_gender" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    values = [str(v).strip().lower()
              for v in (info.get("gender_values") or []) if v]
    if not values:
        return None
    if any(v not in ("male", "female", "unisex") for v in values):
        return "suspected_invalid_gender"
    return None


def invalid_age_group_annotation(info):
    """2026-12-01 fix134: priced Product page whose structured
    age-group signal is not a GMC supported value / defined
    age range. Google Merchant Center Age group help
    6324463 (A-grade, read this round: Supported values
    "newborn", "infant", "toddler", "kids", "adult";
    Schema.org property Product.audience.suggestedMinAge /
    suggestedMaxAge, Type: Number, "Only use the defined
    age ranges for each supported value. Age is expressed
    in years so, for example, use 0.25 for 3 months") and
    Supported structured data help 6386198 (A-grade, read
    this round: newborn 0-0.25, infant 0.25-1.0, toddler
    1.0-5.0, kids 5.0-13.0, adult min 13 / max not
    specified); no prior annotation read the age-group
    signal at all, so a present-but-unsupported value
    (e.g. text "children"/"teen", or a numeric range
    outside the five defined ranges) read clean while the
    feed age_group it maps to is unusable. Fires only
    when a Product is present, at least one positive-
    priced offer exists, at least one age signal was
    captured, any captured signal is outside the defined
    set (text outside {newborn, infant, toddler, kids,
    adult}; min outside {0, 0.25, 1, 5, 13}; max outside
    {0.25, 1, 5, 13}; a present min/max pair not one of
    the five defined ranges; min greater than max; or a
    present-but-unparseable numeric field), and the block
    is not malformed. Annotation only — judge_all is
    unchanged. Returns "suspected_invalid_age_group" or
    None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    texts = [str(v).strip().lower()
             for v in (info.get("age_group_texts") or []) if v]
    mins = list(info.get("age_min_values") or [])
    maxs = list(info.get("age_max_values") or [])
    pairs = list(info.get("age_pairs") or [])
    if not texts and not mins and not maxs and not pairs:
        return None
    if any(t not in ("newborn", "infant", "toddler", "kids",
                     "adult") for t in texts):
        return "suspected_invalid_age_group"

    def _ok_num(v, allowed):
        if isinstance(v, bool) or v is None:
            return False
        try:
            f = float(v)
        except (TypeError, ValueError):
            return False
        return any(abs(f - a) < 1e-9 for a in allowed)

    if any(not _ok_num(v, (0, 0.25, 1.0, 5.0, 13)) for v in mins):
        return "suspected_invalid_age_group"
    if any(not _ok_num(v, (0.25, 1.0, 5.0, 13.0)) for v in maxs):
        return "suspected_invalid_age_group"
    _valid_pairs = {(0.0, 0.25), (0.25, 1.0), (1.0, 5.0),
                    (5.0, 13.0), (13.0, None)}
    for p in pairs:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            continue
        lo, hi = p
        if lo is None and hi is None:
            continue
        try:
            flo = float(lo) if lo is not None else None
            fhi = float(hi) if hi is not None else None
        except (TypeError, ValueError):
            return "suspected_invalid_age_group"
        if flo is not None and fhi is not None and flo > fhi:
            return "suspected_invalid_age_group"
        if (flo, fhi) not in _valid_pairs:
            return "suspected_invalid_age_group"
    return None


def invalid_adult_annotation(info):
    """2026-12-01 fix135: priced Product page whose structured
    adult flag value is not a GMC supported value. Google
    Merchant Center Adult help 6324508 (A-grade, read this
    round: Supported values "yes", "true", "no", "false";
    Type: Boolean; Schema.org property
    Offer.hasAdultconsideration, Type:
    AdultOrientedEnumeration, Supported value:
    SexualContentConsideration; "Submit either yes or no.
    If an individual product is not adult oriented, then
    you don't need to submit no"); no prior annotation read
    the adult flag at all, so a present-but-unsupported
    value (e.g. "maybe", "1", "18+") read clean while the
    feed adult attribute it maps to is unusable. A missing
    adult flag stays silent (GMC assumes "no"). Values are
    normalized at extraction (booleans to true/false,
    enumeration URLs to their last segment, lowercased),
    so "https://schema.org/SexualContentConsideration"
    counts as valid. Fires only when a Product is present,
    at least one positive-priced offer exists, at least
    one adult value was captured, at least one captured
    value is outside {yes, true, no, false,
    sexualcontentconsideration}, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_adult" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    values = [str(v).strip().lower()
              for v in (info.get("adult_values") or [])
              if v is not None and str(v).strip()]
    if not values:
        return None
    if any(v not in ("yes", "true", "no", "false",
                     "sexualcontentconsideration")
           for v in values):
        return "suspected_invalid_adult"
    return None


def too_many_images_annotation(info):
    """2026-12-01 fix136: priced Product page whose structured
    Product block publishes more than 11 images. Google
    Merchant Center Additional image link help 6324370
    (A-grade, read this round: Repeated field "Include up
    to 10 additional images" beyond the main image_link;
    main image_link maps to schema.org Product.image);
    image_gap (fix29) only flags a missing or sub-500px
    first image and fix104 only flags a bad first-image
    URL, so a Product publishing 12+ images read clean
    while the feed can carry at most 1 main + 10 additional
    and the extras are unusable. Count is the max image
    count on any single Product block (duplicate blocks
    do not double-count). Fires only when a Product is
    present, at least one positive-priced offer exists,
    image_count > 11, and the block is not malformed.
    Annotation only — judge_all is unchanged.
    Returns "suspected_too_many_images" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    try:
        n = int(info.get("image_count") or 0)
    except Exception:
        return None
    if n > 11:
        return "suspected_too_many_images"
    return None


def invalid_energy_efficiency_annotation(info):
    """2026-12-01 fix137: priced Product page whose structured
    energy efficiency class is not a GMC supported value.
    Google Merchant Center Energy efficiency class help
    7562785 (A-grade, read this round: Supported values
    "A+++", "A++", "A+", "A", "B", "C", "D", "E", "F", "G";
    Schema.org property Product.hasEnergyConsumptionDetails,
    Type: EnergyConsumptionDetails) and Supported structured
    data help 6386198 (hasEnergyEfficiencyCategory takes
    values from EUEnergyEfficiencyEnumeration); no prior
    annotation read the energy class at all, so a
    present-but-unsupported value (e.g. "H", "A++++",
    "efficient") read clean while the feed
    energy_efficiency_class it maps to is unusable. A
    missing class stays silent (the attribute is optional).
    Values are normalized at extraction (enumeration URLs /
    enum names to GMC text form), so
    "https://schema.org/EUEnergyEfficiencyCategoryA3Plus"
    counts as valid "A+++". Fires only when a Product is
    present, at least one positive-priced offer exists, at
    least one energy class value was captured, at least one
    captured value is outside the supported set, and the
    block is not malformed. Annotation only — judge_all is
    unchanged. Returns
    "suspected_invalid_energy_efficiency_class" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    values = [_norm_energy_class(v)
              for v in (info.get("energy_efficiency_values") or [])]
    values = [v for v in values if v]
    if not values:
        return None
    supported = ("A+++", "A++", "A+", "A", "B", "C", "D", "E",
                 "F", "G")
    if any(v not in supported for v in values):
        return "suspected_invalid_energy_efficiency_class"
    return None


def invalid_size_system_annotation(info):
    """2026-12-03 fix138: priced Product page whose structured
    size system is not a GMC supported value. Google Merchant
    Center Size system help 6324502 (A-grade, read this round:
    Supported values "AU", "BR", "CN", "DE", "EU", "FR", "IT",
    "JP", "MEX", "UK", "US"; Schema.org property Product.size,
    Type: SizeSpecification, Specify 1 value of type
    WearableSizeSystemEnumeration for property sizeSystem) and
    Supported structured data help 6386198 (size_system maps to
    size.sizeSystem; WearableSizeSystemEurope -> EU,
    WearableSizeSystemMX -> MEX); no prior annotation read the
    size system at all, so a present-but-unsupported value (e.g.
    "XX", "WearableSizeSystemXX", "international") read clean
    while the feed size_system it maps to is unusable. A missing
    size system stays silent (the attribute is optional; Google
    falls back to the target-country standard). Values are
    normalized at extraction (enumeration URLs / enum names to
    GMC feed form), so
    "https://schema.org/WearableSizeSystemEurope" counts as valid
    "EU". Fires only when a Product is present, at least one
    positive-priced offer exists, at least one size system value
    was captured, at least one captured value is outside the
    supported set, and the block is not malformed. Annotation
    only -- judge_all is unchanged. Returns
    "suspected_invalid_size_system" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    values = [_norm_size_system(v)
              for v in (info.get("size_system_values") or [])]
    values = [v for v in values if v]
    if not values:
        return None
    supported = ("AU", "BR", "CN", "DE", "EU", "FR", "IT", "JP",
                 "MEX", "UK", "US")
    if any(v not in supported for v in values):
        return "suspected_invalid_size_system"
    return None


def missing_title_annotation(info):
    """2026-11-30 fix97: priced Product page whose Product block
    carries no name/title at all. Google Merchant Center requires
    the title attribute for every product (product data
    specification, Help 7052112 family, A-grade; schema.org
    Product.name); a priced Product with price/GTIN/description
    in place but no name cannot be listed and is a distinct
    triage shape from missing structured data and from the
    unpriced shape (fix90). Fires only when a Product is present,
    at least one positive-priced offer exists, no name text was
    captured, and the block is not malformed. Annotation only
    — judge_all is unchanged.
    Returns "suspected_missing_title" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    if info.get("has_title"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_title"


def overlong_title_annotation(info):
    """2026-12-01 fix123: priced Product page whose structured
    Product.name exceeds the GMC title length limit. Google
    Merchant Center Title help 6324415 (A-grade, read this round:
    Required for each product; Format Limits "Title [title]:
    1-150 characters"; Schema.org property Product.name;
    Minimum requirements note "If your title doesn't fit within
    the maximum character limit, Google will truncate it to
    fit. You'll receive a warning indicating that the title has
    been truncated") and the product data specification Help
    7052112 (A-grade, read this round: Title Syntax "Plain text.
    Max 150 characters"); fix97 (missing_title) fires only when
    no name exists, so a present-but-overlong title reads clean
    while Google silently truncates it, dropping the trailing
    distinguishing details (variant color/size) that the same
    help pages tell merchants to put in the title. Fires only
    when a Product is present, at least one positive-priced
    offer exists, at least one captured Product name exceeds
    150 characters after stripping surrounding whitespace, and
    the block is not malformed. Each variant name maps to its
    own feed item, so any single overlong name fires. Annotation
    only — judge_all is unchanged.
    Returns "suspected_overlong_title" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    titles = [str(t).strip() for t in (info.get("title_texts") or [])
              if t and str(t).strip()]
    if not titles:
        return None
    if any(len(t) > 150 for t in titles):
        return "suspected_overlong_title"
    return None


def missing_availability_annotation(info):
    """2026-11-30 fix98: priced Product page whose offers carry no
    availability value at all. Google Merchant Center requires the
    availability attribute for every product (product data
    specification, Help 7052112 family, A-grade; schema.org
    Offer.availability); without it judge_all cannot compare stock
    state and the page reads clean, hiding a listing blocker that
    is a distinct triage shape from missing structured data and
    from the unpriced shape (fix90). Fires only when a Product is
    present, at least one positive-priced offer exists, no priced
    offer carries a non-empty availability, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_availability" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    if any((o.get("availability") or "").strip() for o in priced):
        return None
    return "suspected_missing_availability"


def missing_currency_annotation(info):
    """2026-11-30 fix99: priced Product page whose offers carry no
    priceCurrency value at all. Google Merchant Center requires the
    price attribute as amount + ISO 4217 currency for every product
    (product data specification, Help 7052112 family + Price help
    6324371, A-grade; schema.org Offer.priceCurrency); without it
    judge_all cannot compare currencies (currency_mismatch only
    fires when a structured currency exists) and the page reads
    clean, hiding a listing blocker that is a distinct triage shape
    from missing structured data and from the unpriced shape
    (fix90). Fires only when a Product is present, at least one
    positive-priced offer exists, no priced offer carries a
    non-empty currency, and the block is not malformed. Annotation
    only — judge_all is unchanged.
    Returns "suspected_missing_currency" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    if any((o.get("currency") or "").strip() for o in priced):
        return None
    return "suspected_missing_currency"


VALID_CONDITION_VALUES = (
    "NewCondition", "RefurbishedCondition",
    "UsedCondition", "DamagedCondition",
)


def invalid_condition_annotation(info):
    """2026-11-30 fix111: priced Product page whose itemCondition
    is filled but outside the official schema.org mapping set.
    Google Merchant Center's condition attribute is Optional for
    new products and Required only for used/refurbished ones
    (Condition help 6324469 + product data specification 7052112,
    A-grade, read this round), so a missing condition is NOT a
    finding and stays silent; but when a value IS filled, GMC maps
    only the exact OfferItemCondition tokens (6324469 Format
    table: new=NewCondition, refurbished=RefurbishedCondition,
    used=DamagedCondition/UsedCondition; schema.org
    Offer.itemCondition) — feed-style values ("new", "used"),
    free text ("LikeNew", "brand_new") or wrong casing cannot be
    mapped and strict parsers drop or misread them, while
    judge_all never looks at condition and the page reads clean.
    Values are normalized at extraction (URL prefixes stripped),
    so "https://schema.org/NewCondition" counts as valid. Fires
    only when a Product is present, at least one positive-priced
    offer exists, at least one itemCondition value was filled at
    Product or Offer level, at least one filled value is outside
    the valid set, and the block is not malformed. Annotation
    only — judge_all is unchanged.
    Returns "suspected_invalid_condition" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    values = [v for v in (info.get("item_conditions") or [])
              if v and str(v).strip()]
    values += [o.get("item_condition") for o in priced
               if o.get("item_condition")
               and str(o.get("item_condition")).strip()]
    if not values:
        return None
    if any(str(v).strip() not in VALID_CONDITION_VALUES
           for v in values):
        return "suspected_invalid_condition"
    return None


VALID_AVAILABILITY_VALUES = (
    "InStock", "LimitedAvailability", "OnlineOnly",
    "Discontinued", "InStoreOnly", "OutOfStock", "SoldOut",
    "PreOrder", "PreSale", "BackOrder", "BuildToOrder",
)


def expired_price_valid_until_annotation(info, today=None):
    """2026-11-30 fix112: priced Product page whose offers carry a
    priceValidUntil date that is already in the past. Google Merchant
    Center sale-price effective dates require the submitted price to
    be valid at submission time; a past priceValidUntil means the
    structured price has expired and strict parsers may drop or
    misread it, yet judge_all never looks at validity dates so the
    page reads clean. Fires only when a Product is present, at least
    one positive-priced offer exists, at least one priced offer
    carries a parseable YYYY-MM-DD date strictly before today, no
    priced offer carries a date on/after today, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_expired_price_valid_until" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    import datetime as _dt
    if today is None:
        today = _dt.date.today()
    def _parse(v):
        if not v:
            return None
        s = str(v).strip()[:10]
        try:
            return _dt.date.fromisoformat(s)
        except Exception:
            return None
    dates = [d for d in (_parse(o.get("price_valid_until"))
                         for o in priced) if d is not None]
    if not dates:
        return None
    if any(d >= today for d in dates):
        return None
    return "suspected_expired_price_valid_until"


def invalid_price_valid_until_format_annotation(info):
    """2026-11-30 fix113: priced Product page whose offers carry a
    priceValidUntil value that is not a parseable ISO date. Google's
    Merchant listing structured data requires priceValidUntil in
    ISO 8601 format; fix112 stays silent on unparseable values, so a
    malformed validity date (e.g. "12/31/2026", "soon") read clean.
    Fires only when a Product is present, at least one positive-priced
    offer carries a non-empty price_valid_until, no priced offer
    carries a parseable YYYY-MM-DD date, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_price_valid_until_format" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    vals = [str(o.get("price_valid_until")).strip()
            for o in priced if o.get("price_valid_until")]
    if not vals:
        return None
    import datetime as _dt
    def _parse(v):
        try:
            return _dt.date.fromisoformat(str(v).strip()[:10])
        except Exception:
            return None
    if any(_parse(v) is not None for v in vals):
        return None
    return "suspected_invalid_price_valid_until_format"


def invalid_availability_annotation(info):
    """2026-11-30 fix100: priced Product page whose offers carry an
    availability value that is not an exact schema.org
    ItemAvailability token. Google Merchant Center requires the
    availability attribute for every product and maps only the
    exact schema.org tokens (Availability help 6324448, A-grade:
    in_stock=InStock/LimitedAvailability/OnlineOnly,
    out_of_stock=Discontinued/InStoreOnly/OutOfStock/SoldOut,
    preorder=PreOrder/PreSale, backorder=BackOrder); production
    evidence in the accumulated batch results: 18 offers carry
    " InStock" (leading space) and 1 carries "Preorder" (wrong
    casing vs schema.org PreOrder) — judge_all has no invalid-enum
    class, so those pages read clean while strict parsers cannot
    map the value. Fires only when a Product is present, at least
    one positive-priced offer exists, at least one priced offer
    carries a non-empty availability, no priced offer carries an
    exactly-valid token, and the block is not malformed (fix98
    owns the all-missing shape; the two stay disjoint). Annotation
    only — judge_all is unchanged.
    Returns "suspected_invalid_availability" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    values = [(o.get("availability") or "") for o in priced]
    if not any(v.strip() for v in values):
        return None
    if any(v in VALID_AVAILABILITY_VALUES for v in values):
        return None
    return "suspected_invalid_availability"


def missing_availability_date_annotation(info):
    """2026-11-30 fix116: priced Product page whose offers declare
    preorder/backorder availability but carry no availability date
    at all. Google Merchant Center requires the availability date
    [availability_date] attribute whenever availability is set to
    preorder (product data specification, Help 7052112, A-grade,
    read this round: "Required if product availability is set to
    preorder"; the availability row likewise directs merchants to
    provide availability_date for preorder or backorder; schema.org
    property Offer.availabilityStarts). fix98 (missing_availability)
    fires only when no availability value exists and fix100
    (invalid_availability) only when the value is unmappable, so a
    well-formed PreOrder offer with no date reads clean while the
    feed cannot state when the product becomes available. Fires
    only when a Product is present, at least one positive-priced
    offer exists, at least one priced offer carries a preorder-family
    token (PreOrder/PreSale/BackOrder), no priced offer carries a
    non-empty availabilityStarts value, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_availability_date" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    if not any((o.get("availability") or "") in
               ("PreOrder", "PreSale", "BackOrder") for o in priced):
        return None
    if any(str(o.get("availability_starts") or "").strip()
           for o in priced):
        return None
    return "suspected_missing_availability_date"


def invalid_availability_date_format_annotation(info):
    """2026-11-30 fix117: priced Product page whose offers carry an
    availabilityStarts value that is not a parseable ISO date.
    Google's Availability date help (6324470, A-grade, read this
    round) requires the Type to be ISO 8601 compliant
    (YYYY-MM-DDThh:mm[±hhmm] or YYYY-MM-DDThh:mmZ; schema.org
    property Offer.availabilityStarts); fix116 stays silent when
    any non-empty value is present, so a malformed availability
    date (e.g. "soon", "01/15/2027") read clean. Fires only when a
    Product is present, at least one positive-priced offer carries
    a non-empty availability_starts, no priced offer carries a
    parseable YYYY-MM-DD date, and the block is not malformed.
    Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_availability_date_format" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    vals = [str(o.get("availability_starts")).strip()
            for o in priced if o.get("availability_starts")]
    if not vals:
        return None
    import datetime as _dt
    def _parse(v):
        try:
            return _dt.date.fromisoformat(str(v).strip()[:10])
        except Exception:
            return None
    if any(_parse(v) is not None for v in vals):
        return None
    return "suspected_invalid_availability_date_format"


def expired_availability_date_annotation(info, today=None):
    """2026-12-01 fix119: priced preorder/backorder Product page
    whose availabilityStarts date is already in the past. Google
    Merchant Center requires the availability date for preorder
    and backorder offers to state the future day the product
    becomes available / will be shipped (Availability help
    6324448 and Availability date help 6324470, A-grade, read
    this round: estimated date up to 1 year in the future,
    schema.org Offer.availabilityStarts); fix116 fires only when
    no date exists and fix117 only when the date is unparseable,
    so a well-formed but past date on a still-preorder offer
    reads clean while the promised ship day has already passed.
    Fires only when a Product is present, at least one
    positive-priced preorder-family offer (PreOrder/PreSale/
    BackOrder) carries a parseable YYYY-MM-DD date strictly
    before today, no priced preorder-family offer carries a
    date on/after today, and the block is not malformed.
    Annotation only — judge_all is unchanged.
    Returns "suspected_expired_availability_date" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    pre = [o for o in offers
           if o.get("price") is not None and o["price"] > 0
           and (o.get("availability") or "") in
           ("PreOrder", "PreSale", "BackOrder")]
    if not pre:
        return None
    import datetime as _dt
    if today is None:
        today = _dt.date.today()
    def _parse(v):
        if not v:
            return None
        s = str(v).strip()[:10]
        try:
            return _dt.date.fromisoformat(s)
        except Exception:
            return None
    dates = [d for d in (_parse(o.get("availability_starts"))
                         for o in pre) if d is not None]
    if not dates:
        return None
    if any(d >= today for d in dates):
        return None
    return "suspected_expired_availability_date"


def far_future_availability_date_annotation(info, today=None):
    """2026-12-01 fix120: priced preorder/backorder Product page
    whose availabilityStarts date is more than one year in the
    future. Google Merchant Center Availability date help
    6324470 (A-grade, read this round) best practice: add an
    estimated date up to 1 year in the future and update it
    once confirmed; fix116 fires only when no date exists,
    fix117 only when unparseable, fix119 only when already
    past, so a well-formed date beyond the one-year window
    (e.g. 2099-01-01 placeholder) reads clean while exceeding
    the documented window. Fires only when a Product is
    present, at least one positive-priced preorder-family
    offer (PreOrder/PreSale/BackOrder) carries a parseable
    YYYY-MM-DD date more than 366 days after today, no priced
    preorder-family offer carries a date within
    [today, today+366 days], and the block is not malformed.
    Annotation only — judge_all is unchanged.
    Returns "suspected_far_future_availability_date" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    pre = [o for o in offers
           if o.get("price") is not None and o["price"] > 0
           and (o.get("availability") or "") in
           ("PreOrder", "PreSale", "BackOrder")]
    if not pre:
        return None
    import datetime as _dt
    if today is None:
        today = _dt.date.today()
    limit = today + _dt.timedelta(days=366)
    def _parse(v):
        if not v:
            return None
        s = str(v).strip()[:10]
        try:
            return _dt.date.fromisoformat(s)
        except Exception:
            return None
    dates = [d for d in (_parse(o.get("availability_starts"))
                         for o in pre) if d is not None]
    if not dates:
        return None
    if any(today <= d <= limit for d in dates):
        return None
    if any(d > limit for d in dates):
        return "suspected_far_future_availability_date"
    return None


def availability_starts_on_non_preorder_annotation(info, today=None):
    """2026-12-01 fix122: priced non-preorder Product page whose
    offer carries a future availabilityStarts date. Google
    Merchant Center Availability date help 6324470 (A-grade,
    read this round: "Use the availability date attribute to
    tell customers when a preordered or backordered product
    will be shipped"; best practice "Submit the availability
    date attribute for products with the availability value
    set to preorder or backorder"; schema.org property
    Offer.availabilityStarts) and Availability help 6324448
    (in_stock maps to InStock/LimitedAvailability/OnlineOnly,
    out_of_stock to Discontinued/InStoreOnly/OutOfStock/
    SoldOut); fix116-120 only look at preorder-family offers,
    so an InStock offer promising availability only from a
    future date (buyable now vs available later) reads clean
    while contradicting its own availability. Fires only when
    a Product is present, at least one positive-priced
    non-preorder offer (InStock/LimitedAvailability/
    OnlineOnly/OutOfStock/SoldOut/Discontinued/InStoreOnly)
    carries a parseable YYYY-MM-DD date strictly after today,
    no positive-priced preorder-family offer exists on the
    page (mixed pages stay silent; the date may belong to a
    preorder variant), BuildToOrder is excluded (made to
    order legitimately starts later), and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_availability_starts_on_non_preorder"
    or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if any((o.get("availability") or "") in
           ("PreOrder", "PreSale", "BackOrder") for o in priced):
        return None
    nonpre = [o for o in priced
              if (o.get("availability") or "") in
              ("InStock", "LimitedAvailability", "OnlineOnly",
               "OutOfStock", "SoldOut", "Discontinued",
               "InStoreOnly")]
    if not nonpre:
        return None
    import datetime as _dt
    if today is None:
        today = _dt.date.today()
    def _parse(v):
        if not v:
            return None
        s = str(v).strip()[:10]
        try:
            return _dt.date.fromisoformat(s)
        except Exception:
            return None
    dates = [d for d in (_parse(o.get("availability_starts"))
                         for o in nonpre) if d is not None]
    if any(d > today for d in dates):
        return "suspected_availability_starts_on_non_preorder"
    return None


def zero_price_annotation(info):
    """2026-11-30 fix101: priced Product page whose offers carry a
    literal 0 price and no positive price at all. Google Merchant
    Center requires the price attribute for every product and any
    user must be able to buy at the submitted price (Price help
    6324371, A-grade, read this round: a value of 0 is only valid
    for physical-goods subscriptions, where it is ignored and not
    shown); production evidence in the accumulated batch results:
    21 pages carry all-zero offers (bundle builders such as Magic
    Spoon / Ceremonia / Cometeer plus ordinary listings such as
    Partake / Tony's) and every one reads judgments ["none"]
    because judge_all counts only positive prices (the Magic Spoon
    "price computed from selections" rule). Fires only when a
    Product is present, at least one offer carries price == 0, no
    offer carries price > 0, and the block is not malformed
    (fix90 owns the no-price-field shape; fix92-fix100 own the
    positive-price shapes; the three stay disjoint). Annotation
    only — judge_all is unchanged.
    Returns "suspected_zero_price" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not offers:
        return None
    if any(o.get("price") is not None and o["price"] > 0
           for o in offers):
        return None
    if not any(o.get("price") is not None and o["price"] == 0
               for o in offers):
        return None
    return "suspected_zero_price"



def negative_price_annotation(info):
    """2026-11-30 fix106: Product page whose offers carry a negative
    price and no positive price at all. Google Merchant Center
    requires the price attribute for every product as a non-negative
    amount any user can buy at (Price help 6324371, A-grade: price
    must be the final payable amount; a negative amount cannot be
    a buyable price and strict parsers reject it); judge_all counts
    only positive prices, so a negative-only page reads judgments
    ["none"] while the submitted price is unusable. Fires only when
    a Product is present, at least one offer carries price < 0, no
    offer carries price > 0, and the block is not malformed
    (fix90 owns the no-price-field shape; fix101 owns the all-zero
    shape; the three stay disjoint). Annotation only — judge_all
    is unchanged. Returns "suspected_negative_price" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not offers:
        return None
    if any(o.get("price") is not None and o["price"] > 0
           for o in offers):
        return None
    if not any(o.get("price") is not None and o["price"] < 0
               for o in offers):
        return None
    return "suspected_negative_price"


def missing_link_annotation(info):
    """2026-11-30 fix102: priced Product page whose Product/Offer
    blocks carry no landing-page url at all. Google Merchant
    Center requires the link attribute for every product (Link
    help 6324416, A-grade, read this round: Required for each
    product; schema.org property Offer.url); without it the
    product cannot be listed, yet judge_all never looks at url
    and the page reads clean — a distinct triage shape from
    missing structured data and from the unpriced shape
    (fix90). Production evidence (live re-fetch this round of
    the 38 priced pages in batches 208-212): 3 fetched pages
    (all Bullymake, one Product block each) carry neither a
    Product url nor an Offer url. Fires only when a Product is
    present, at least one positive-priced offer exists, no
    Product/Offer url was captured, and the block is not
    malformed. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_link" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    if info.get("has_link"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_link"


def missing_image_annotation(info):
    """2026-11-30 fix114: priced Product page whose Product block
    carries no image at all. Google Merchant Center requires the
    image_link attribute for every product (product data
    specification, Help 7052112, A-grade, read this round:
    Image link [image_link] Required, schema.org property
    Product.image; new 500x500 minimum enforcement from
    2027-01-31 noted on the same page); image_gap (fix29) flags
    any Product without an image (including unpriced and
    malformed blocks) and mixes in sub-500px dimensions, so it
    cannot route outreach triage by itself. Fires only when a
    Product is present, at least one positive-priced offer
    exists, no image URL was captured, and the block is not
    malformed — the priced, well-formed shape that needs an
    "add image" fix, disjoint from fix104 (image present but
    not an absolute URL). Annotation only — judge_all is
    unchanged. Returns "suspected_missing_image" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    img = info.get("image")
    if img and img.get("url") and str(img["url"]).strip():
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_image"


def missing_sku_annotation(info):
    """2026-11-30 fix115: priced Product page carrying no SKU at
    all. Google Merchant Center requires the ID [id] attribute
    for every product (product data specification, Help 7052112,
    A-grade, read this round: ID [id] Required, your product's
    unique identifier, use the product's SKU where possible;
    schema.org Product.sku); fix95 (missing_mpn) fires only when
    the GTIN is also empty and no MPN/SKU fallback exists, so a
    GTIN-present page with no SKU still lacks the feed ID mapping
    yet reads clean. Fires only when a Product is present, at
    least one positive-priced offer exists, no non-placeholder
    SKU was captured at Product or Offer level, and the block is
    not malformed. Distinct from fix95: fix95 means no GTIN and
    no MPN/SKU at all, fix115 means no SKU itself regardless of
    GTIN/MPN. Annotation only — judge_all is unchanged.
    Returns "suspected_missing_sku" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    if info.get("has_sku"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    return "suspected_missing_sku"


def overlong_sku_annotation(info):
    """2026-12-01 fix125: priced Product page whose structured
    Product/Offer SKU exceeds the GMC ID length limit. Google
    Merchant Center ID help 6324405 (A-grade, read this round:
    Required for each product; Format Limits "1-50 characters";
    Schema.org property Product.sku; "We recommend that you use
    your product SKU for this value") and the product data
    specification Help 7052112 (A-grade: ID Syntax "Max 50
    characters", "Use the product's SKU where possible"); fix115
    (missing_sku) fires only when no SKU exists, so a
    present-but-overlong SKU reads clean while the feed ID it
    maps to exceeds the limit Google accepts. Fires only when a
    Product is present, at least one positive-priced offer
    exists, at least one captured non-placeholder SKU exceeds 50
    characters after stripping surrounding whitespace, and the
    block is not malformed. Each variant SKU maps to its own
    feed item, so any single overlong SKU fires. Annotation
    only — judge_all is unchanged.
    Returns "suspected_overlong_sku" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    lengths = [int(n) for n in (info.get("sku_lengths")
                                or []) if n]
    if not lengths:
        return None
    if any(n > 50 for n in lengths):
        return "suspected_overlong_sku"
    return None


def invalid_gtin_format_annotation(info):
    """2026-11-30 fix103: GTIN value present but not a valid GTIN
    format at all. Google Merchant Center requires GTINs in GS1
    formats GTIN-8/12/13/14 (all digits; GTIN help 14899834
    family, A-grade); gtin_gap (fix57/fix59) only checks the
    check digit and restricted prefixes for values already in
    those lengths and stays silent otherwise, so a SKU-like
    string published in a gtin* field reads as "has GTIN" and
    passes triage as clean. Production evidence (cumulative
    batch survey this round, 4,822 offers): 8 pages carry gtin
    values outside the valid lengths — Girlfriend Collective
    "4008-JB-XXS" (11) and "0" (1), Mossery "KIT-ART-PM-AP-01"
    (16), Keap "CAN-SG-WC"/"CAN-SG-WF"/"CAN-SG-TM" (9 each) —
    all SKU-shaped strings in gtin fields. Fires only when a
    gtin value is present, the block is not malformed, and the
    digit-normalized value is not an 8/12/13/14-digit string
    (including values with no digits at all). Complementary to
    gtin_gap: valid-length values never fire here. Annotation
    only — judge_all is unchanged. Returns
    "suspected_invalid_gtin_format" or None."""
    gtin = info.get("gtin")
    if not gtin:
        return None
    if info.get("malformed_json_ld"):
        return None
    cleaned = str(gtin).strip().replace(" ", "").replace("-", "")
    if cleaned.isdigit() and len(cleaned) in (8, 12, 13, 14):
        return None
    return "suspected_invalid_gtin_format"


def invalid_image_url_annotation(info):
    """2026-11-30 fix104: Product image present but its URL is not
    an absolute http/https URL. Google Merchant Center requires
    image_link for every product as a URL including http or https
    (Image link help 6324350, A-grade, read this round; schema.org
    property Product.image); image_gap (fix29) only flags a missing
    image or sub-500px dimensions, so a relative path,
    protocol-relative // URL or data: URI published in Product.image
    reads as "has image" and passes triage as clean while strict
    parsers cannot fetch it as submitted. Fires only when a Product
    is present, an image URL is present, the block is not malformed,
    and the URL does not start with http:// or https://
    (case-insensitive). Complementary to image_gap: a missing image
    never fires here. Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_image_url" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    img = info.get("image")
    if not img or not img.get("url"):
        return None
    url = str(img["url"]).strip()
    if url.lower().startswith(("http://", "https://")):
        return None
    return "suspected_invalid_image_url"


def invalid_currency_format_annotation(info):
    """2026-11-30 fix105: priced Product page whose offers carry a
    priceCurrency value that is not a well-formed ISO 4217 code.
    Google Merchant Center requires the price attribute as amount +
    ISO 4217 currency for every product (product data specification,
    Help 7052112 family + Price help 6324371, A-grade; schema.org
    Offer.priceCurrency); fix99 owns the all-missing shape, but a
    present-but-malformed value (currency symbol "$", lowercase or
    padded code, full word) is never compared by judge_all and the
    page reads clean while strict parsers cannot map the currency.
    Fires only when a Product is present, at least one
    positive-priced offer exists, at least one priced offer carries
    a non-empty currency, no priced offer carries an exactly
    well-formed 3-letter uppercase code, and the block is not
    malformed (fix99 owns the all-missing shape; the two stay
    disjoint). Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_currency_format" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    values = [(o.get("currency") or "") for o in priced]
    if not any(v.strip() for v in values):
        return None
    if any(len(v) == 3 and v.isalpha() and v.isupper()
           for v in values):
        return None
    return "suspected_invalid_currency_format"


# 2026-12-01 fix121: ISO 4217 current alphabetic codes (active list).
# XXX ("No currency") is a formal ISO 4217 code and is counted as
# valid here to avoid false-flagging legitimate no-currency values;
# obsolete codes (e.g. HRK, replaced by EUR) are intentionally absent.
ISO_4217_CODES = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG",
    "AZN", "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND",
    "BOB", "BOV", "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD",
    "CDF", "CHE", "CHF", "CHW", "CLF", "CLP", "CNY", "COP", "COU",
    "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP",
    "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP",
    "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF", "IDR",
    "ILS", "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES",
    "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK",
    "LBP", "LKR", "LRD", "LSL", "LYD", "MAD", "MDL", "MGA", "MKD",
    "MMK", "MNT", "MOP", "MRU", "MUR", "MVR", "MWK", "MXN", "MXV",
    "MYR", "MZN", "NAD", "NGN", "NIO", "NOK", "NPR", "NZD", "OMR",
    "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RON",
    "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD",
    "SHP", "SLE", "SLL", "SOS", "SRD", "SSP", "STN", "SVC", "SYP",
    "SZL", "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD",
    "TZS", "UAH", "UGX", "USD", "USN", "UYI", "UYU", "UYW", "UZS",
    "VED", "VES", "VND", "VUV", "WST", "XAF", "XAG", "XAU", "XBA",
    "XBB", "XBC", "XBD", "XCD", "XDR", "XOF", "XPD", "XPF", "XPT",
    "XSU", "XTS", "XUA", "XXX", "YER", "ZAR", "ZMW", "ZWG", "ZWL",
})


def unknown_currency_annotation(info):
    """2026-12-01 fix121: priced Product page whose offers carry a
    priceCurrency value that is well-formed (3-letter uppercase)
    but is not a current ISO 4217 code (e.g. "ZZZ", "ABC").
    Google Merchant Center requires the price attribute as amount
    + ISO 4217 currency for every product (product data
    specification Help 7052112, Price [price] Syntax "Numeric
    ISO 4217", Example "15.00 USD", and "The currency must be in
    the ISO 4217 format. For example, USD for US dollars"; Price
    help 6324371, A-grade; schema.org Offer.priceCurrency);
    fix105 owns the malformed-format shape, but a format-valid
    yet unknown code is never compared by judge_all and the page
    reads clean while strict parsers cannot map the currency.
    Fires only when a Product is present, at least one
    positive-priced offer exists, at least one priced offer
    carries a well-formed 3-letter uppercase code, every
    well-formed code is outside ISO_4217_CODES, and the block is
    not malformed (fix105 owns the no-well-formed-code shape;
    the two stay disjoint). XXX is counted valid (formal ISO
    4217 "No currency" code) to avoid false positives.
    Annotation only — judge_all is unchanged.
    Returns "suspected_unknown_currency" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    priced = [o for o in offers
              if o.get("price") is not None and o["price"] > 0]
    if not priced:
        return None
    values = [(o.get("currency") or "") for o in priced]
    well_formed = [v for v in values
                   if len(v) == 3 and v.isalpha() and v.isupper()]
    if not well_formed:
        return None
    if any(v in ISO_4217_CODES for v in well_formed):
        return None
    return "suspected_unknown_currency"


def invalid_price_format_annotation(info):
    """2026-12-01 fix118: priced Product page whose offers carry a
    price value that is present but not in a valid numeric format.
    Google Merchant Center requires the price attribute as a
    numeric amount + ISO 4217 currency for every product (Price
    help 6324371, A-grade — same basis chain as fix99/fix105;
    schema.org Offer.price); fix99/fix105 own the currency side,
    but a malformed amount itself (thousands separator "1,299.00",
    currency symbol "$19.99", letters, empty string, or a numeric
    NaN/Infinity) is normalized away or dropped to None by
    _offer_from_dict, so the page reads clean while strict parsers
    cannot use the submitted amount. Reads the raw price value
    preserved as price_raw (fix118) so the comma case — which
    normalize_number can still parse — stays visible. Fires only
    when a Product is present, at least one offer carries a raw
    price value, no offer carries a well-formed raw price (a
    finite int/float, or a pure numeric string such as "19.99"),
    and the block is not malformed. A missing price field never
    fires (fix90 owns the no-price shape); zero/negative amounts
    are well-formed here (fix101/fix106 own those shapes).
    Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_price_format" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    raws = []
    for o in offers:
        raw = o.get("price_raw") if "price_raw" in o else o.get("price")
        if raw is not None:
            raws.append(raw)
    if not raws:
        return None
    import math as _math
    def _well_formed(v):
        if isinstance(v, bool):
            return False
        if isinstance(v, (int, float)):
            return _math.isfinite(float(v))
        if isinstance(v, str):
            s = v.strip()
            return bool(s) and re.fullmatch(
                r"[+-]?(\d+(\.\d*)?|\.\d+)", s) is not None
        return False
    if any(_well_formed(v) for v in raws):
        return None
    return "suspected_invalid_price_format"


def invalid_link_url_annotation(info):
    """2026-11-30 fix107: priced Product page whose Product/Offer
    url is present but not an absolute http/https URL. Google
    Merchant Center requires the link attribute for every product
    as a URL including http or https that starts with http or
    https and complies with RFC 3986 (Link help 6324416, A-grade,
    read this round; schema.org property Offer.url); fix102 owns
    the no-url shape, but a relative path, protocol-relative //
    URL or other non-absolute value reads as "has link" and
    passes triage as clean while strict parsers cannot use it as
    submitted. Fires only when a Product is present, at least one
    positive-priced offer exists, at least one link URL was
    captured, no captured URL starts with http:// or https://
    (case-insensitive), and the block is not malformed (fix102
    owns the all-missing shape; the two stay disjoint).
    Annotation only — judge_all is unchanged.
    Returns "suspected_invalid_link_url" or None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    urls = [str(u).strip() for u in (info.get("link_urls") or [])
            if str(u).strip()]
    if not urls:
        return None
    if any(u.lower().startswith(("http://", "https://"))
           for u in urls):
        return None
    return "suspected_invalid_link_url"


def duplicate_product_block_annotation(info):
    """2026-11-30 fix108: priced Product page carrying Product
    structured data in two or more separate ld+json scripts.
    Shopify Community evidence already on record (R32 scouting,
    2026-11-25 post): theme + review/SEO app double-injecting
    Product schema makes Google read a stale block and trigger
    GMC mismatched value rejections; the Chrome probe (R32)
    already flags duplicate Product blocks in-browser, but the
    batch scanner merged all blocks silently, so a double-
    injected page read clean whenever the merged values happened
    to match the visible ones. Fires only when a Product is
    present, at least one positive-priced offer exists, two or
    more ld+json scripts each carry a Product, and the block is
    not malformed. A ProductGroup with hasVariant variants in a
    single script never fires. Annotation only — judge_all is
    unchanged. Returns "suspected_duplicate_product_block" or
    None."""
    if not info.get("has_product"):
        return None
    if info.get("malformed_json_ld"):
        return None
    offers = info.get("offers") or []
    if not any(o.get("price") is not None and o["price"] > 0
               for o in offers):
        return None
    if (info.get("product_scripts") or 0) < 2:
        return None
    return "suspected_duplicate_product_block"


def delisted_annotation(http_status):
    """2026-11-28 fix58: enumerated product handle answering 404
    (issue list #22(2): Kyte batch-94 handle absent from all four
    product sitemaps and /products.json; Leaf & Clay batch-161 two
    404 pages). A 404 on an enumerated handle means the product was
    delisted, not that an in-sale page is broken — it must never be
    reported as a broken-link finding. Annotation only; judgments
    unchanged (404 pages already carry judgments ["none"] with an
    HTTP error). Only an explicit 404 fires; timeouts, 5xx and
    successful fetches stay silent."""
    if http_status == 404:
        return "suspected_delisted_handle"
    return None


def server_error_annotation(http_status):
    """2026-11-29 fix76: enumerated product page answering 5xx
    (batch-184 Sundays two HTTP 500 pages carried judgments ["none"]
    with no distinguishing mark, indistinguishable from clean pages
    in batch counts). Googlebot compares feed price/availability
    against the HTML the server returns (Merchant Center Help
    9773429 / 12159029); a 5xx response returns no comparable
    price or availability, so the page must be marked for a
    reachability recheck before outreach, never read as clean.
    Annotation only; judgments unchanged. Only an explicit 5xx
    fires; 404 (fix58), timeouts/None and successful fetches stay
    silent."""
    if isinstance(http_status, int) and 500 <= http_status <= 599:
        return "suspected_server_error"
    return None


def image_gap(info):
    """2026-11-27 fix29: "missing_image" when a Product block exists
    but carries no image at all, "image_below_500" when the declared
    image width AND height are both known and either is < 500 (GMC
    minimum product image 500x500 from 2027-01-31, C-grade vendor
    source). Unknown dimensions stay silent. Annotation only."""
    if not info.get("has_product"):
        return None
    img = info.get("image")
    if not img or not img.get("url"):
        return "missing_image"
    w, h = img.get("width"), img.get("height")
    if w is not None and h is not None and (w < 500 or h < 500):
        return "image_below_500"
    return None


_BUNDLE_MARKERS = (
    "bundle builder", "bundle_builder", "build your", "build-your",
    "configurator", "kit builder", "bundle-option", "bundle_option",
    "create your bundle", "build your own",
)


def bundle_configurator_annotation(vis, info, html_text):
    """2026-11-27 fix30: annotation for a would-be price_mismatch on a
    bundle/configurator page (issue list #22: HALO Swaddle Box Bundle
    batch-94 — the .js carries a single "Default Title" variant priced
    0, JSON-LD lists a base $54.98, the visible $199.99 is computed by
    the configurator JS from chosen options). The mismatch is then a
    configurator artifact to verify first, not a feed error. Fires only
    when a real mismatch exists AND a configurator tell is present
    (marker text, all-zero structured prices, or a Default Title
    zero-price embedded variant). Annotation only; judgment unchanged.
    """
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis.get("amount")
    if vprice is None or vprice <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    if all(p <= 0 for p in prices):
        return "suspected_bundle_configurator:zero_structured_price"
    low = (html_text or "").lower()
    if any(m in low for m in _BUNDLE_MARKERS):
        return "suspected_bundle_configurator:marker"
    if ('"default title"' in low
            and re.search(r'"price"\s*:\s*0(?![\d.])', low)):
        return "suspected_bundle_configurator:default_title_zero"
    return None


# 2026-11-27 fix36 (11:0x scouting candidate: DEV StorePolicyCheck
# bundle-app note, C-grade vendor source): bundle apps (Kaching
# Bundles / WideBundle / Vitals bundle feature) rewrite the buy-box
# price to the discounted bundle total via JS but leave JSON-LD at
# the single-product price — same benign-mismatch family as the
# subscription widgets in fix27. Vendor script markers only; generic
# "bundle" text is already covered by fix30/fix35.
_BUNDLE_APP_MARKERS = (
    ("kaching", ("kachingbundles", "kaching-bundles")),
    ("widebundle", ("widebundle", "wide-bundle")),
    ("vitals", ("vitals-bundle", "bundle-vitals")),
)


def bundle_app_fingerprint(html_text):
    """Vendor name when a known bundle app's script markers are
    present in the page HTML, else None."""
    low = (html_text or "").lower()
    for vendor, marks in _BUNDLE_APP_MARKERS:
        if any(m in low for m in marks):
            return vendor
    return None


def bundle_app_annotation(vis, info, html_text):
    """2026-11-27 fix36: annotation for a would-be price_mismatch on
    a page running a bundle app — the visible price is then the
    app-computed bundle total to verify first, not necessarily a
    feed error. Fires only on a real mismatch AND a vendor
    fingerprint. Annotation only; judgment unchanged."""
    if not vis or vis.get("ambiguous"):
        return None
    vprice = vis.get("amount")
    if vprice is None or vprice <= 0:
        return None
    prices = [o["price"] for o in info.get("offers", [])
              if o.get("price") is not None and o["price"] > 0]
    if not prices:
        return None
    if any(abs(p - vprice) <= 0.01 for p in prices):
        return None
    vendor = bundle_app_fingerprint(html_text)
    if vendor:
        return f"suspected_bundle_app_price:{vendor}"
    return None


def _product_handle(path):
    """2026-11-27 fix26 (batch-136 Harber, #20): the same product can
    appear under language-prefixed paths (/en-us/products/foo and
    /products/foo) or with a -1 duplicate suffix; the handle (last
    non-empty path segment) is the identity for dedup purposes."""
    segs = [s for s in (path or "").split("/") if s]
    return segs[-1] if segs else ""


def find_product_links(base_url, doc):
    host = urlparse(base_url).netloc
    links, seen, seen_handles = [], set(), set()
    for href in doc.xpath('//a/@href'):
        if not href:
            continue
        full = urljoin(base_url, href)
        p = urlparse(full)
        if p.netloc != host:
            continue
        if any(x in p.path for x in ("/product-category/", "/collections/",
                                     "/category/", "/catalog/")):
            continue
        if _is_collection_path(p.path):
            continue
        if _is_non_product_url(p.path):
            continue
        if ("/products/" in p.path and p.path.rstrip("/").split("/")[-1]
                and not p.path.rstrip("/").endswith("/products")) \
           or ("/product/" in p.path and p.path.rstrip("/").split("/")[-1]
               and not p.path.rstrip("/").endswith("/product")):
            clean = f"{p.scheme}://{p.netloc}{p.path}"
            handle = _product_handle(p.path)
            if clean not in seen and handle not in seen_handles:
                seen.add(clean)
                seen_handles.add(handle)
                links.append(clean)
    return links


def product_links_from_sitemap(base_url, delay):
    host = urlparse(base_url)
    root = f"{host.scheme}://{host.netloc}"
    urls = []
    todo = [root + "/sitemap.xml"]
    fetched = 0
    while todo and fetched < 3:
        sm = todo.pop(0)
        r = fetch(sm)
        fetched += 1
        time.sleep(delay)
        if not r["html"]:
            continue
        locs = re.findall(r"<loc>\s*([^<]+?)\s*</loc>", r["html"])
        for loc in locs:
            if "/products/" in loc or "/product/" in loc:
                if not loc.endswith(".xml") \
                        and not _is_collection_path(urlparse(loc).path) \
                        and not _is_non_product_url(urlparse(loc).path):
                    urls.append(loc)
            elif loc.endswith(".xml") and ("product" in loc or fetched < 2):
                todo.append(loc)
        if urls:
            break
    seen, seen_handles, out = set(), set(), []
    for u in urls:
        c = u.split("?")[0]
        handle = _product_handle(urlparse(c).path)
        if c not in seen and handle not in seen_handles:
            seen.add(c)
            seen_handles.add(handle)
            out.append(c)
    return out


def _products_json_handles(payload_text):
    """Handles from a Shopify /products.json body, gift cards last.

    2026-11-28 fix48 (issue list #20(3) / #15 family): homepage and
    sitemap enumeration repeatedly stalls at a single gift-card page
    (Peak Design batch-142, Pair Eyewear batch-146, Mast batch-155,
    Thursday batch-150) while /products.json lists the real catalog.
    Pure parser (no network) so tests can pin the shape: only a JSON
    object with a "products" list of {"handle": str} items counts;
    anything else (HTML error page, malformed JSON) yields [].
    Gift-card handles sort last so a supplement fills real product
    slots first; order otherwise follows the payload.
    """
    try:
        data = json.loads(payload_text or "")
    except (ValueError, TypeError):
        return []
    items = data.get("products") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    handles = []
    for item in items:
        if isinstance(item, dict):
            h = item.get("handle")
            if isinstance(h, str) and h.strip():
                handles.append(h.strip())
    gift = [h for h in handles if "gift" in h.lower()]
    real = [h for h in handles if "gift" not in h.lower()]
    return real + gift


def product_links_from_products_json(base_url, delay):
    """Product URLs from {root}/products.json?limit=250 (fix48).

    Shopify exposes the catalog as JSON even on headless/JS-heavy
    stores whose homepage carries no /products/ links. Non-Shopify
    stores answer 404 or HTML; both yield [] and the caller keeps
    its existing links, so trying is harmless. Handles are deduped
    and gift cards sort last (see _products_json_handles).

    Peak Design recheck (2026-11-28): the www storefront answers
    /products.json with HTML while the apex domain serves the real
    JSON, so both host spellings are tried (final host first, then
    the www<->apex flip) and the first JSON answer wins.
    """
    host = urlparse(base_url)
    roots = [f"{host.scheme}://{host.netloc}"]
    netloc = host.netloc
    flip = netloc[4:] if netloc.startswith("www.") else "www." + netloc
    roots.append(f"{host.scheme}://{flip}")
    handles = []
    for root in roots:
        r = fetch(root + "/products.json?limit=250")
        time.sleep(delay)
        if r["html"]:
            handles = _products_json_handles(r["html"])
            if handles:
                break
    seen, out = set(), []
    for handle in handles:
        if handle in seen:
            continue
        seen.add(handle)
        url = f"{roots[0]}/products/{handle}"
        if not _is_non_product_url(urlparse(url).path):
            out.append(url)
    return out

# ------------------------------------------------------------- compare -----

def variant_prices(html_text):
    """Distinct per-variant prices embedded in the page (Shopify themes
    embed variant data as "price":{"amount":N} / "amount":N).

    2026-11-16, Supergoop batch-24 false positives: a product with
    several size variants (0.68 fl oz $19 / 1.7 fl oz $38 / 2.5 fl oz
    $48) shows the smallest variant's price while JSON-LD lists only
    the default variant's price. A visible price that matches one of
    the embedded variant prices is a different variant, not a
    mismatch. Returns the set of distinct amounts; empty when the
    page carries no embedded variant pricing.
    """
    amounts = set()
    for m in re.finditer(r'"amount"\s*:\s*(\d+(?:\.\d+)?)', html_text or ""):
        try:
            amounts.add(float(m.group(1)))
        except ValueError:
            pass
    return amounts


def _variant_flags_in(text):
    """Variant-shaped "available" flags inside a text span (fix23 rule:
    price/title/variants nearby, so pickup/shipping fields stay out)."""
    flags = []
    for m in re.finditer(r'"available"\s*:\s*(true|false)', text):
        window = text[max(0, m.start() - 400):m.end() + 400]
        if ('"price"' in window or '"title"' in window
                or '"variants"' in window):
            flags.append(m.group(1) == "true")
    return flags


def _selected_variant_flags(text):
    """Flags from the theme's data-selected-variant JSON block — by
    definition THIS product's selected variant (fix62)."""
    idx = text.find("data-selected-variant")
    if idx < 0:
        return []
    end = text.find("</script>", idx)
    block = text[idx:end if end > 0 else idx + 3000]
    return _variant_flags_in(block)


def embedded_variant_availability(html_text, handle=None):
    """Availability from embedded Shopify variant JSON ("available": bool).

    2026-11-26, fix23 (issue list #25/#23 family: KastKing batch-101,
    Sightglass batch-96): button text in static HTML is template /
    i18n residue — a sold-out product can still carry an enabled
    "Add to Cart" label (and an in-stock one a "Sold Out" label from
    the variant picker template). The embedded variant flags are the
    store's own data: all false means nothing is buyable, any true
    means at least one variant is. Only variant-shaped JSON counts
    (the page must carry a "variants" array or variant objects with
    both "available" and "price"/"title" nearby), so unrelated
    "available" fields (pickup, shipping) cannot leak in. Returns
    ("InStock"|"OutOfStock"|None, variant_count).

    2026-11-28, fix62 (batch-173 Horizn SoFo): cross-sell sections
    embed OTHER products' full JSON (handle + variants) on the same
    page — whole-page flag pooling borrowed 17 in-stock flags from
    recommendation products and overrode this product's own
    sold-out flag. Scoping order: (1) data-selected-variant block
    (this product by definition); (2) flags inside this handle's
    embedded product spans (span = from its "handle" to the next
    "handle", capped at 8000 chars); (3) if other products' spans
    carry flags but this handle's carry none, stay silent instead
    of borrowing; (4) legacy whole-page pooling (pages without
    handle embeds, preserves the fix23 wins).
    """
    text = html_text or ""
    if '"variants"' not in text and '"available"' not in text:
        return None, 0

    def verdict(flags):
        return ("InStock" if any(flags) else "OutOfStock"), len(flags)

    sel = _selected_variant_flags(text)
    if sel:
        return verdict(sel)
    if handle:
        spans = [(m.start(), m.group(1)) for m in
                 re.finditer(r'"handle"\s*:\s*"([^"]+)"', text)]
        if spans:
            mine, other = [], []
            for i, (pos, h) in enumerate(spans):
                nxt = spans[i + 1][0] if i + 1 < len(spans) else pos + 8000
                span = text[pos:min(nxt, pos + 8000)]
                (mine if h == handle else other).extend(
                    _variant_flags_in(span))
            if mine:
                return verdict(mine)
            if other:
                return None, 0
    flags = _variant_flags_in(text)
    if not flags:
        return None, 0
    return verdict(flags)


def compare_at_prices(html_text):
    """Compare-at (struck-through) prices embedded in the page.

    Two sources, both seen in the wild on 2026-11-16 (Jones Road
    batch-29): Klaviyo onsite tracking `CompareAtPrice: "$66.00"`,
    and Shopify variant JSON `"compare_at_price": 6600` (cents) or
    `66.0` (dollars). Each numeric hit contributes both itself and
    itself/100, so either unit matches; a $6600 entry is harmless
    (no real price is $6600) and a $0.00 / null entry is ignored.
    """
    amounts = set()
    for m in re.finditer(
            r'CompareAtPrice:\s*"\$?\s*([\d,]+(?:\.\d+)?)"',
            html_text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if v > 0:
            amounts.add(v)
    for m in re.finditer(r'"compare_at_price"\s*:\s*(\d+(?:\.\d+)?)',
                         html_text or ""):
        try:
            v = float(m.group(1))
        except ValueError:
            continue
        if v > 0:
            amounts.add(v)
            amounts.add(round(v / 100, 2))
    return amounts


def ambiguous_compare_at(vis, html_text, info):
    """True when the chosen visible price is really the page's
    compare-at price, not the current selling price (Jones Road
    batch-29: a third-party app element
    <span class="phn-form-std__atc-price--sale">$66</span> shows the
    struck-through $66 while the product sells at $48 — single
    variant $48, Klaviyo Price $48.00, CompareAtPrice $66.00,
    JSON-LD $48).

    A real current price is always one of the embedded variant
    prices or one of the structured-data prices; a compare-at price
    is neither. When the visible amount matches an embedded
    compare-at amount and neither of those sets, stay silent
    instead of crying price_mismatch. Real mismatches are safe:
    ILIA $25.20 / Rhode $43 / Vessi $159 are current prices, not
    compare-ats, so none of them is in the compare-at set.
    """
    if not vis or vis.get("amount") is None:
        return False
    amt = vis["amount"]
    ld_prices = {o.get("price") for o in info.get("offers", [])
                 if o.get("price") is not None}
    if any(abs(amt - p) <= 0.01 for p in ld_prices):
        return False
    if any(abs(amt - p) <= 0.01
           for p in variant_prices(html_text)):
        return False
    return any(abs(amt - c) <= 0.01
               for c in compare_at_prices(html_text))


def _currency_consistent(tok, cur):
    """Conservative: only clear conflicts count as inconsistent."""
    if re.fullmatch(r"[A-Z]{3}", tok):
        return tok == cur
    if tok in SYMBOL_TO_ISO:
        return SYMBOL_TO_ISO[tok] == cur
    if tok == "$":
        return cur in DOLLAR_FAMILY
    if tok == "¥":
        return cur in ("JPY", "CNY")
    return True


def representative_offer(offers, vis_amount, vis_avail):
    """The offer the page's default / selected variant actually shows.

    2026-11-26, fix21 (batches 123/124): multi-variant stores list
    offers in variant order, so offers[0] is often a sold-out variant
    while the page defaults to an in-stock one. Reporting offers[0]
    as THE structured price/availability made the JSON read as a
    mismatch ("visible $65 InStock vs structured $65 OutOfStock" on
    Acaia Nova; Ember Cup $77.97 vs $59.97; Bread Hair-Wash $12 vs
    $20) and forced a manual .js re-check on every batch, even
    though judge_all() already returned no finding. Pick the offer
    that matches what the page visibly shows: price match scores
    highest, availability match second; ties keep list order. With
    no visible price, keep offers[0] (unchanged behaviour).
    """
    if not offers:
        return None
    if vis_amount is None:
        return offers[0]
    best, best_score = offers[0], -1
    for o in offers:
        score = 0
        p = o.get("price")
        if p is not None and abs(p - vis_amount) <= 0.01:
            score += 2
        if vis_avail and o.get("availability") == vis_avail:
            score += 1
        if score > best_score:
            best, best_score = o, score
    return best


def judge_all(vis, vis_avail, info):
    """Set semantics: a value is inconsistent only when it matches NONE of
    the page's structured offers (multi-variant stores publish many)."""
    offers = info["offers"]
    if not offers:
        # A block that exists but fails strict JSON is malformed, not
        # missing — the data is there, strict parsers just can't read it.
        if info.get("malformed_json_ld"):
            return ["malformed_structured_data"]
        return ["missing_structured_data"]
    judgments = []
    if vis is not None and not vis.get("ambiguous"):
        vprice = vis["amount"]
        # 2026-11-15, Magic Spoon false positive: a configurable / bundle
        # product's JSON-LD price can be literally 0.0 ("price computed
        # from selections") — that is no fixed price, not a price to
        # mismatch against. Only positive structured prices count.
        prices = [o["price"] for o in offers
                  if o.get("price") is not None and o["price"] > 0]
        matched = [o for o in offers if o.get("price") is not None
                   and o["price"] > 0
                   and abs(o["price"] - vprice) <= 0.01]
        if prices and not matched:
            judgments.append("price_mismatch")
        pool = matched if matched else offers
        curs = {o.get("currency") for o in pool if o.get("currency")}
        tok = vis.get("currency_token")
        if tok and curs and not any(_currency_consistent(tok, c) for c in curs):
            judgments.append("currency_mismatch")
    avails = {o.get("availability") for o in offers if o.get("availability")}
    if vis_avail and avails and vis_avail not in avails \
            and ({vis_avail} | avails) <= {"InStock", "OutOfStock"}:
        judgments.append("availability_mismatch")
    return judgments

# ---------------------------------------------------------------- main -----

def scan_store(seed, per_store, delay):
    name, domain, category = seed
    home = f"https://{domain}/"
    _t0 = time.time()
    out = {"seed_name": name, "domain": domain, "category": category,
           "home_url": home, "final_home_url": None, "platform": None,
           "store_name": name, "status": "pending", "error": None,
           "emails": [], "contact_via": None, "products": [],
           "findings": []}

    def _stamp_elapsed():
        # fix79: per-store elapsed seconds + slow-store flag on every
        # return path, so one hung store is visible in results.
        out["scan_elapsed_seconds"] = round(time.time() - _t0, 1)
        out["slow_store_annotation"] = slow_store_annotation(
            out["scan_elapsed_seconds"])
    r = fetch(home)
    time.sleep(delay)
    if not r["html"]:
        out["status"] = "unreachable"
        out["error"] = r["error"] or f"HTTP {r['status']}"
        _stamp_elapsed()
        return out
    out["final_home_url"] = r["final_url"]
    doc = parse_html(r["html"])
    if doc is None:
        out["status"] = "unparseable"
        _stamp_elapsed()
        return out
    out["platform"] = detect_platform(r["html"], r["final_url"])
    site_name = doc.xpath('//meta[@property="og:site_name"]/@content')
    if site_name:
        out["store_name"] = re.sub(r"\s*--\s*index$", "", site_name[0].strip(),
                                   flags=re.I)
    emails = extract_emails(r["html"])
    links = find_product_links(r["final_url"], doc)
    if len(links) < 1:
        links = product_links_from_sitemap(r["final_url"], delay)
    if len(links) < 1:
        # fallback: collection / shop index pages often carry the links
        base = urlparse(r["final_url"])
        root = f"{base.scheme}://{base.netloc}"
        for path in ("/collections/all", "/shop", "/collections"):
            cr = fetch(root + path)
            time.sleep(delay)
            if cr["html"]:
                cdoc = parse_html(cr["html"])
                if cdoc is not None:
                    links = find_product_links(cr["final_url"], cdoc)
                    if links:
                        break
    # 2026-11-28 fix48 (#20(3)): homepage/sitemap enumeration often
    # stalls below per_store (gift-card-only, headless stores).
    # Supplement from /products.json (Shopify catalog JSON) before
    # declaring no_product_links; existing links keep priority and
    # the supplement count is recorded for audit. Judgment logic
    # downstream is untouched — this only widens enumeration.
    out["products_json_supplemented"] = 0
    if len(links) < per_store:
        have = {_product_handle(urlparse(u).path) for u in links}
        for u in product_links_from_products_json(r["final_url"], delay):
            if len(links) >= per_store:
                break
            if _product_handle(urlparse(u).path) not in have:
                links.append(u)
                have.add(_product_handle(urlparse(u).path))
                out["products_json_supplemented"] += 1
    if not links:
        out["status"] = "no_product_links"
        out["emails"] = emails
        _host = urlparse(out["final_home_url"]).netloc
        (out["email_domain_status"], out["emails_same_domain"],
         out["emails_other_domain"]) = email_domain_status(emails, _host)
        out["emails_compliance"] = compliance_email_annotation(emails)
        out["alias_domain_annotation"] = alias_domain_annotation(
            domain, _host, emails)
        _stamp_elapsed()
        return out
    out["status"] = "ok"
    for link in links[:per_store]:
        pr = fetch(link)
        time.sleep(delay)
        prod = {"url": link, "final_url": pr["final_url"],
                "http_status": pr["status"], "error": pr["error"],
                "title": None, "visible_price": None,
                "visible_currency_token": None, "visible_snippet": None,
                "compare_at": None, "visible_ambiguous": False,
                "visible_availability": None,
                "visible_availability_evidence": None,
                "structured_source": None, "structured_price": None,
                "structured_currency": None, "structured_availability": None,
                "structured_offers": [], "structured_offer_count": 0,
                "gtin": None, "judgments": ["none"],
                "delisted_annotation": None,
                "server_error_annotation": None,
                "redirected_page_annotation": None,
                "missing_gtin_annotation": None,
                "missing_description_annotation": None,
                "overlong_description_annotation": None,
                "missing_brand_annotation": None,
                "overlong_brand_annotation": None,
                "missing_mpn_annotation": None,
                "overlong_mpn_annotation": None,
                "overlong_item_group_id_annotation": None,
                "overlong_color_annotation": None,
                "overlong_size_annotation": None,
                "overlong_material_annotation": None,
                "overlong_pattern_annotation": None,
                "invalid_gender_annotation": None,
                "invalid_age_group_annotation": None,
                "invalid_adult_annotation": None,
                "too_many_images_annotation": None,
                "invalid_energy_efficiency_annotation": None,
                "invalid_size_system_annotation": None,
                "missing_title_annotation": None,
                "overlong_title_annotation": None,
                "missing_availability_annotation": None,
                "missing_currency_annotation": None,
                "invalid_condition_annotation": None,
                "expired_price_valid_until_annotation": None,
                "invalid_price_valid_until_format_annotation": None,
                "missing_link_annotation": None,
                "missing_image_annotation": None,
                "missing_sku_annotation": None,
                "overlong_sku_annotation": None,
                "missing_availability_date_annotation": None,
                "invalid_availability_date_format_annotation": None,
                "expired_availability_date_annotation": None,
                "far_future_availability_date_annotation": None,
                "availability_starts_on_non_preorder_annotation": None,
                "invalid_gtin_format_annotation": None,
                "invalid_image_url_annotation": None,
                "invalid_currency_format_annotation": None,
                "unknown_currency_annotation": None,
                "invalid_price_format_annotation": None,
                "invalid_link_url_annotation": None,
                "duplicate_product_block_annotation": None}
        # 2026-11-29 fix76: 5xx on an enumerated handle = server
        # error, no comparable price/availability (annotation only,
        # judgments unchanged). Set before the html branch so a 5xx
        # error page WITH a body is marked too.
        prod["server_error_annotation"] = server_error_annotation(
            pr["status"])
        if not pr["html"]:
            prod["error"] = pr["error"] or f"HTTP {pr['status']}"
            # 2026-11-28 fix58: 404 on an enumerated handle =
            # delisted product, not a broken in-sale page
            # (annotation only, judgments unchanged).
            prod["delisted_annotation"] = delisted_annotation(
                pr["status"])
            out["products"].append(prod)
            continue
        final_path = urlparse(pr["final_url"]).path
        if final_path in ("", "/") or "/product-category/" in final_path:
            prod["error"] = "redirected_to_non_product_page"
            # 2026-11-29 fix91: redirected handle kept default
            # judgments ["none"] with no flag (batch-202 Pupford);
            # annotate so it is not counted as a clean product page.
            prod["redirected_page_annotation"] = (
                redirected_page_annotation(link, pr["final_url"]))
            out["products"].append(prod)
            continue
        emails += [e for e in extract_emails(pr["html"]) if e not in emails]
        pdoc = parse_html(pr["html"])
        if pdoc is None:
            prod["error"] = "unparseable"
            out["products"].append(prod)
            continue
        prod["title"] = page_title_product(pdoc)
        vis = visible_price(pdoc, link)
        region = None
        if vis:
            region = _main_region(pdoc, vis.pop("_el", None))
            prod["visible_price"] = vis["amount"]
            prod["visible_currency_token"] = vis["currency_token"]
            prod["visible_snippet"] = vis["snippet"]
            prod["compare_at"] = vis["compare_at"]
            prod["visible_ambiguous"] = vis.get("ambiguous", False)
        prod["visible_availability"], prod["visible_availability_evidence"] = \
            visible_availability(pdoc, region, doc_purchasable(pdoc))
        # 2026-11-26 fix23: embedded variant "available" flags outrank
        # button-text evidence (template/i18n residue, #25/#23 family).
        # Page-level out-of-stock META still wins (it is explicit for
        # this product); everything else yields to the store's own
        # variant data when present.
        # 2026-11-28 fix62: scope embedded flags to THIS product
        # (selected-variant block / own handle spans); cross-sell
        # products' flags must not override (batch-173 Horizn).
        emb_avail, emb_n = embedded_variant_availability(
            pr["html"],
            _product_handle(urlparse(pr["final_url"]).path)
            or _product_handle(urlparse(link).path))
        prod["embedded_variant_availability"] = emb_avail
        prod["embedded_variant_count"] = emb_n
        if emb_avail and prod["visible_availability_evidence"] != \
                "meta product:availability = out of stock":
            prod["visible_availability"] = emb_avail
            prod["visible_availability_evidence"] = (
                f"embedded variant available flags ({emb_n} variants)")
        info = structured_info(pdoc)
        prod["structured_source"] = info["source"]
        prod["structured_malformed"] = info.get("malformed_json_ld", False)
        prod["structured_offers"] = info["offers"]
        prod["structured_offer_count"] = len(info["offers"])
        if info["offers"]:
            # 2026-11-26 fix21: report the offer the page visibly shows
            # (default variant), not offers[0] — see representative_offer.
            o_rep = representative_offer(
                info["offers"],
                vis["amount"] if vis else None,
                prod["visible_availability"])
            prod["structured_price"] = o_rep.get("price")
            prod["structured_currency"] = o_rep.get("currency")
            prod["structured_availability"] = o_rep.get("availability")
            prod["structured_offer_matched"] = (
                o_rep is not info["offers"][0])
        prod["gtin"] = info.get("gtin")
        # 2026-11-16 fix10 (Supergoop): multi-variant page — the visible
        # price matches an embedded variant price while JSON-LD lists
        # only the default variant. That is variant ambiguity, not a
        # mismatch; judge_all already skips price when vis is ambiguous.
        vps = variant_prices(pr["html"])
        ld_prices = {o.get("price") for o in info["offers"]
                     if o.get("price") is not None}
        if (vis and len(vps) >= 2 and vis.get("amount") in vps
                and not any(abs(vis["amount"] - p) <= 0.01
                            for p in ld_prices)):
            vis["ambiguous"] = True
            prod["visible_ambiguous"] = True
            prod["multi_variant_prices"] = sorted(vps)
        # 2026-11-16 fix13a (Jones Road): the chosen visible price is
        # the page's compare-at price (third-party app element shows
        # the struck price) — it matches neither the variant prices
        # nor the structured prices. Silent, not a mismatch.
        if vis and ambiguous_compare_at(vis, pr["html"], info):
            vis["ambiguous"] = True
            prod["visible_ambiguous"] = True
            prod["compare_at_match"] = vis["amount"]
        js = judge_all(vis, prod["visible_availability"], info)
        prod["judgments"] = js if js else ["none"]
        prod["needs_manual_review"] = manual_review_reason(
            vis, info, prod["visible_availability"])
        prod["availability_review_reason"] = availability_review_reason(
            prod["visible_availability"], info)
        # 2026-11-27 fix38: availability mismatch resting on template
        # text alone (no embedded flags, no META) is weak evidence.
        prod["weak_availability_annotation"] = (
            weak_availability_annotation(
                prod["visible_availability"],
                prod["visible_availability_evidence"],
                emb_avail,
                prod.get("structured_availability")))
        # 2026-11-27 fix27: annotate price_mismatch with the benign
        # mechanism to verify first (subscription widget / VAT
        # display); annotation only, judgments unchanged.
        prod["price_mismatch_annotation"] = price_mismatch_annotation(
            vis, info, pr["html"])
        # 2026-11-28 fix67: promo display price missing from
        # structured data (annotation only, judgments unchanged).
        prod["promo_display_annotation"] = promo_display_annotation(
            vis, info)
        # 2026-11-29 fix72: structured price at a round discount
        # below visible (annotation only, judgments unchanged).
        prod["structured_discount_annotation"] = (
            structured_discount_annotation(vis, info))
        # 2026-11-29 fix73: promo display discount is a round step
        # (annotation only, judgments unchanged).
        prod["promo_discount_ratio_annotation"] = (
            promo_discount_ratio_annotation(vis, info))
        # 2026-11-29 fix84: visible price at a round discount below
        # structured with no compare-at anchor (annotation only,
        # judgments unchanged).
        prod["visible_discount_annotation"] = (
            visible_discount_annotation(vis, info))
        # 2026-11-28 fix68: og:price drift vs structured / variant
        # landing price (annotation only, judgments unchanged).
        _og_amt, _og_cur = og_price(pdoc)
        prod["og_price"] = _og_amt
        prod["og_currency"] = _og_cur
        prod["og_price_annotation"] = og_price_annotation(
            vis, info, pdoc, pr["final_url"] or link)
        # 2026-11-27 fix28: subscription store whose offers carry no
        # priceSpecification at all (annotation only).
        prod["price_specification_gap"] = price_specification_gap(
            info, pr["html"])
        # 2026-11-27 fix29: missing / sub-500px product image
        # (annotation only).
        prod["image_gap"] = image_gap(info)
        # 2026-11-28 fix57: GTIN present but check digit invalid
        # (annotation only).
        prod["gtin_gap"] = gtin_gap(info)
        # 2026-11-29 fix92: priced Product with no GTIN at all
        # (annotation only).
        prod["missing_gtin_annotation"] = missing_gtin_annotation(info)
        # 2026-11-29 fix93: priced Product with no description
        # (annotation only).
        prod["missing_description_annotation"] = (
            missing_description_annotation(info))
        # 2026-12-01 fix124: priced Product whose structured
        # description exceeds the GMC 5,000-character limit
        # (annotation only).
        prod["overlong_description_annotation"] = (
            overlong_description_annotation(info))
        # 2026-11-29 fix94: priced Product with no brand
        # (annotation only).
        prod["missing_brand_annotation"] = (
            missing_brand_annotation(info))
        # 2026-12-01 fix126: priced Product whose structured brand
        # exceeds the GMC 70-character limit (annotation only).
        prod["overlong_brand_annotation"] = (
            overlong_brand_annotation(info))
        # 2026-11-30 fix95: priced Product with neither GTIN nor
        # MPN/SKU (annotation only).
        prod["missing_mpn_annotation"] = (
            missing_mpn_annotation(info))
        # 2026-12-01 fix127: priced Product whose structured MPN
        # exceeds the GMC 70-character limit (annotation only).
        prod["overlong_mpn_annotation"] = (
            overlong_mpn_annotation(info))
        # 2026-12-01 fix128: priced Product whose structured
        # itemGroupID exceeds the GMC 50-character limit
        # (annotation only).
        prod["overlong_item_group_id_annotation"] = (
            overlong_item_group_id_annotation(info))
        # 2026-12-01 fix129: priced Product whose structured
        # color exceeds the GMC 100-character limit (annotation only).
        prod["overlong_color_annotation"] = (
            overlong_color_annotation(info))
        # 2026-12-01 fix130: priced Product whose structured
        # size exceeds the GMC 100-character limit (annotation only).
        prod["overlong_size_annotation"] = (
            overlong_size_annotation(info))
        # 2026-12-01 fix131: priced Product whose structured
        # material exceeds the GMC 200-character limit
        # (annotation only).
        prod["overlong_material_annotation"] = (
            overlong_material_annotation(info))
        # 2026-12-01 fix132: priced Product whose structured
        # pattern exceeds the GMC 100-character limit
        # (annotation only).
        prod["overlong_pattern_annotation"] = (
            overlong_pattern_annotation(info))
        # 2026-12-01 fix133: priced Product whose structured
        # gender is not a GMC supported value
        # (annotation only).
        prod["invalid_gender_annotation"] = (
            invalid_gender_annotation(info))
        # 2026-12-01 fix134: priced Product whose structured
        # age group is not a GMC supported value / defined
        # range (annotation only).
        prod["invalid_age_group_annotation"] = (
            invalid_age_group_annotation(info))
        # 2026-12-01 fix135: priced Product whose structured
        # adult flag is not a GMC supported value
        # (annotation only).
        prod["invalid_adult_annotation"] = (
            invalid_adult_annotation(info))
        # 2026-12-01 fix136: priced Product publishing more
        # than 11 images (annotation only).
        prod["too_many_images_annotation"] = (
            too_many_images_annotation(info))
        # 2026-12-01 fix137: priced Product whose energy
        # efficiency class is not a GMC supported value
        # (annotation only).
        prod["invalid_energy_efficiency_annotation"] = (
            invalid_energy_efficiency_annotation(info))
        # 2026-12-03 fix138: priced Product whose size system
        # is not a GMC supported value (annotation only).
        prod["invalid_size_system_annotation"] = (
            invalid_size_system_annotation(info))
        # 2026-11-30 fix97: priced Product with no name/title
        # (annotation only).
        prod["missing_title_annotation"] = (
            missing_title_annotation(info))
        # 2026-12-01 fix123: priced Product whose structured name
        # exceeds the GMC 150-character title limit (annotation only).
        prod["overlong_title_annotation"] = (
            overlong_title_annotation(info))
        # 2026-11-30 fix98: priced Product whose offers carry no
        # availability at all (annotation only).
        prod["missing_availability_annotation"] = (
            missing_availability_annotation(info))
        # 2026-11-30 fix99: priced Product whose offers carry no
        # priceCurrency at all (annotation only).
        prod["missing_currency_annotation"] = (
            missing_currency_annotation(info))
        # 2026-11-30 fix111: priced Product whose filled
        # itemCondition is outside the official mapping set
        # (annotation only).
        prod["invalid_condition_annotation"] = (
            invalid_condition_annotation(info))
        # 2026-11-30 fix112: priced Product whose priceValidUntil
        # is already past (annotation only).
        prod["expired_price_valid_until_annotation"] = (
            expired_price_valid_until_annotation(info))
        # 2026-11-30 fix113: priced Product whose priceValidUntil
        # is present but not a parseable ISO date (annotation only).
        prod["invalid_price_valid_until_format_annotation"] = (
            invalid_price_valid_until_format_annotation(info))
        # 2026-11-30 fix100: priced Product whose offers carry a
        # non-token availability value (annotation only).
        prod["invalid_availability_annotation"] = (
            invalid_availability_annotation(info))
        # 2026-11-30 fix101: Product whose offers are all literal
        # zero price (annotation only).
        prod["zero_price_annotation"] = (
            zero_price_annotation(info))
        # 2026-11-30 fix106: Product whose offers are negative-only
        # price (annotation only).
        prod["negative_price_annotation"] = (
            negative_price_annotation(info))
        # 2026-11-30 fix102: priced Product with no landing-page
        # url in Product/Offer blocks (annotation only).
        prod["missing_link_annotation"] = (
            missing_link_annotation(info))
        # 2026-11-30 fix114: priced Product with no image in the
        # Product block (annotation only).
        prod["missing_image_annotation"] = (
            missing_image_annotation(info))
        # 2026-11-30 fix115: priced Product with no SKU in the
        # Product/Offer blocks (annotation only).
        prod["missing_sku_annotation"] = (
            missing_sku_annotation(info))
        # 2026-12-01 fix125: priced Product whose structured SKU
        # exceeds the GMC ID 50-character limit (annotation only).
        prod["overlong_sku_annotation"] = (
            overlong_sku_annotation(info))
        # 2026-11-30 fix116: priced preorder/backorder Product with
        # no availability date (annotation only).
        prod["missing_availability_date_annotation"] = (
            missing_availability_date_annotation(info))
        # 2026-11-30 fix117: priced Product whose availabilityStarts
        # is present but not a parseable ISO date (annotation only).
        prod["invalid_availability_date_format_annotation"] = (
            invalid_availability_date_format_annotation(info))
        # 2026-12-01 fix119: priced preorder/backorder Product whose
        # availabilityStarts date is already past (annotation only).
        prod["expired_availability_date_annotation"] = (
            expired_availability_date_annotation(info))
        # 2026-12-01 fix120: priced preorder/backorder Product whose
        # availabilityStarts is beyond the one-year window (annotation only).
        prod["far_future_availability_date_annotation"] = (
            far_future_availability_date_annotation(info))
        # 2026-12-01 fix122: priced non-preorder Product whose
        # offer carries a future availabilityStarts (annotation only).
        prod["availability_starts_on_non_preorder_annotation"] = (
            availability_starts_on_non_preorder_annotation(info))
        # 2026-11-30 fix103: GTIN value present but not a valid
        # GTIN-8/12/13/14 format (annotation only).
        prod["invalid_gtin_format_annotation"] = (
            invalid_gtin_format_annotation(info))
        # 2026-11-30 fix104: Product image URL present but not an
        # absolute http/https URL (annotation only).
        prod["invalid_image_url_annotation"] = (
            invalid_image_url_annotation(info))
        # 2026-11-30 fix105: priced Product whose priceCurrency is
        # present but not a well-formed ISO 4217 code (annotation
        # only).
        prod["invalid_currency_format_annotation"] = (
            invalid_currency_format_annotation(info))
        # 2026-12-01 fix121: priced Product whose priceCurrency is
        # well-formed but not a current ISO 4217 code (annotation
        # only).
        prod["unknown_currency_annotation"] = (
            unknown_currency_annotation(info))
        # 2026-12-01 fix118: priced Product whose price amount is
        # present but not a valid numeric format (annotation only).
        prod["invalid_price_format_annotation"] = (
            invalid_price_format_annotation(info))
        # 2026-11-30 fix107: Product/Offer url present but not an
        # absolute http/https URL (annotation only).
        prod["invalid_link_url_annotation"] = (
            invalid_link_url_annotation(info))
        # 2026-11-30 fix108: Product data in 2+ ld+json scripts
        # (theme+app double injection, annotation only).
        prod["duplicate_product_block_annotation"] = (
            duplicate_product_block_annotation(info))
        # 2026-11-27 fix30: bundle/configurator price artifact
        # (annotation only, judgments unchanged).
        prod["bundle_configurator_annotation"] = (
            bundle_configurator_annotation(vis, info, pr["html"]))
        # 2026-11-27 fix36: bundle-app buy-box price artifact
        # (annotation only, judgments unchanged).
        prod["bundle_app_annotation"] = (
            bundle_app_annotation(vis, info, pr["html"]))
        # 2026-11-27 fix39: 2-5 cent price gap = display rounding
        # suspect (annotation only, judgments unchanged).
        prod["rounding_annotation"] = rounding_annotation(vis, info)
        # 2026-11-29 fix80: whole-dollar visible price $0.99 below
        # structured = truncated display suspect (annotation only).
        prod["whole_dollar_truncation_annotation"] = (
            whole_dollar_truncation_annotation(vis, info))
        # 2026-11-27 fix44: visible price inside an AggregateOffer
        # range (annotation only, judgments unchanged).
        prod["aggregate_range_annotation"] = (
            aggregate_range_annotation(vis, info))
        # 2026-11-28 fix52: AggregateOffer presence itself is a
        # merchant-list risk (annotation only, judgments unchanged).
        prod["aggregate_offer_annotation"] = (
            aggregate_offer_annotation(info))
        # 2026-11-28 fix53: Woo category archive enumerated as a
        # product page (annotation only, judgments unchanged).
        prod["archive_page_annotation"] = (
            archive_page_annotation(prod["title"], info))
        # 2026-11-28 fix49: multipack per-unit display price
        # (annotation only, judgments unchanged).
        prod["per_unit_price_annotation"] = (
            per_unit_price_annotation(vis, info, link, prod["title"]))
        # 2026-11-28 fix54: Rx / questionnaire-priced page with no
        # buy-box price by design (annotation only).
        prod["questionnaire_pricing_annotation"] = (
            questionnaire_pricing_annotation(
                vis, info, link, prod["title"]))
        # 2026-11-28 fix60: non-Shopify category index enumerated
        # as a product page (annotation only, judgments unchanged).
        # 2026-11-29 fix85: embedded variant flags prove a real
        # JS-rendered product page (fix82); stay silent then.
        prod["category_index_annotation"] = (
            category_index_annotation(vis, info, link, emb_n))
        # 2026-11-28 fix61: visible buy-box price but no structured
        # offers at all (annotation only, judgments unchanged).
        prod["visible_only_annotation"] = (
            visible_only_annotation(vis, info))
        # 2026-11-28 fix63: editorial content page enumerated as a
        # product page (annotation only, judgments unchanged).
        prod["content_page_annotation"] = (
            content_page_annotation(vis, info, link))
        # 2026-11-29 fix77: .html-suffix non-Shopify product page with
        # neither visible price nor structured offers (annotation only).
        prod["html_suffix_annotation"] = (
            html_suffix_annotation(vis, info, link))
        # 2026-11-29 fix81: series landing page enumerated as a
        # product page (annotation only, judgments unchanged).
        prod["series_landing_annotation"] = (
            series_landing_annotation(vis, info, link, prod["title"]))
        # 2026-11-29 fix82: genuine product page with JS-rendered
        # price/schema but embedded variant flags (annotation only).
        prod["js_rendered_product_annotation"] = (
            js_rendered_product_annotation(vis, info, emb_n))
        # 2026-11-29 fix88: build-your-own-bundle configurator landing
        # page with no buy-box price or offers by design (annotation
        # only, judgments unchanged).
        prod["bundle_builder_page_annotation"] = (
            bundle_builder_page_annotation(
                vis, info, link, prod["title"]))
        # 2026-11-29 fix90: Product markup present but no priced
        # Offer and no visible price (annotation only).
        prod["unpriced_product_annotation"] = (
            unpriced_product_annotation(vis, info))
        out["products"].append(prod)
    # 2026-11-27 fix47: same visible price on 2+ pages of one store
    # with differing structured prices = cross-product price leak
    # (annotation only, judgments unchanged).
    _leak = cross_product_price_annotation(out["products"])
    for _i, _p in enumerate(out["products"]):
        _p["cross_product_price_annotation"] = (
            "suspected_cross_product_price" if _i in _leak else None)
    # 2026-11-29 fix86: identical visible AND identical structured
    # prices across 2+ pages yet mismatched = site-wide accessory/
    # banner price suspect (annotation only, judgments unchanged).
    _const = constant_mismatch_annotation(out["products"])
    for _i, _p in enumerate(out["products"]):
        _p["constant_mismatch_annotation"] = (
            "suspected_constant_mismatch" if _i in _const else None)
    # 2026-11-29 fix87: double-missing child under a flagged parent
    # category = nested category page (annotation only).
    _nested = nested_category_annotation(out["products"])
    for _i, _p in enumerate(out["products"]):
        _p["nested_category_annotation"] = (
            "suspected_nested_category" if _i in _nested else None)
    # 2026-11-30 fix109: same valid GTIN on 2+ distinct product
    # pages of one store = reused identifier (annotation only).
    _dup_gtin = duplicate_gtin_annotation(out["products"])
    for _i, _p in enumerate(out["products"]):
        _p["duplicate_gtin_annotation"] = (
            "suspected_duplicate_gtin" if _i in _dup_gtin else None)
    # 2026-11-30 fix110: one "Collection" title shared by 2+
    # double-missing pages = collection landing pages enumerated
    # as products (annotation only, judgments unchanged).
    _coll = collection_landing_annotation(out["products"])
    for _i, _p in enumerate(out["products"]):
        _p["collection_landing_annotation"] = (
            "suspected_collection_landing_page" if _i in _coll else None)
    # contact page fallback for email
    if not emails:
        base = urlparse(out["final_home_url"])
        root = f"{base.scheme}://{base.netloc}"
        for path in ("/pages/contact", "/pages/contact-us", "/contact", "/contact-us"):
            cr = fetch(root + path)
            time.sleep(delay)
            if cr["html"]:
                emails = extract_emails(cr["html"])
                if emails:
                    out["contact_via"] = root + path
                    break
    # prefer mailboxes on the store's own domain
    host = urlparse(out["final_home_url"]).hostname or ""
    emails.sort(key=lambda e: 0 if e.split("@")[-1] == host else 1)
    out["emails"] = emails
    # fix34: other-domain-only mailboxes are not a sendable route
    # until human-verified (#16); annotation only.
    (out["email_domain_status"], out["emails_same_domain"],
     out["emails_other_domain"]) = email_domain_status(emails, host)
    out["emails_compliance"] = compliance_email_annotation(emails)
    out["alias_domain_annotation"] = alias_domain_annotation(
        domain, host, emails)
    findings = set()
    for p in out["products"]:
        findings.update(j for j in p["judgments"] if j != "none")
    out["findings"] = sorted(findings)
    _stamp_elapsed()
    return out


def load_stores(path):
    seeds = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 2:
                seeds.append((parts[0], parts[1],
                              parts[2] if len(parts) > 2 else ""))
    return seeds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stores", default="stores.txt")
    ap.add_argument("--out", default="results.json")
    ap.add_argument("--per-store", type=int, default=3)
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    seeds = load_stores(args.stores)
    if args.limit:
        seeds = seeds[:args.limit]
    results = []
    for i, seed in enumerate(seeds, 1):
        print(f"[{i}/{len(seeds)}] {seed[1]} ...", file=sys.stderr, flush=True)
        try:
            res = scan_store(seed, args.per_store, args.delay)
        except Exception as e:
            res = {"seed_name": seed[0], "domain": seed[1],
                   "category": seed[2], "status": "crash",
                   "error": f"{type(e).__name__}: {e}", "products": [],
                   "findings": [], "emails": []}
        print(f"    -> {res['status']} platform={res.get('platform')} "
              f"products={len(res.get('products', []))} "
              f"findings={res.get('findings')}", file=sys.stderr, flush=True)
        results.append(res)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"scan_date": date.today().isoformat(),
                       "stores": results}, f, ensure_ascii=False, indent=1)
    print(f"Done. {len(results)} stores -> {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
