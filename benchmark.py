#!/usr/bin/env python3
"""AEO benchmark: percentile lookup against our measured store sample.

Sample caliber (2026-12-09, stated honestly, no rebasing):
- 1,260 stores entered into the sample library (including unmeasurable
  stores with score=null).
- Distribution below is computed from 1,005 unique scored stores found
  in the batch results files on 2026-12-09 (deduped by domain).
- Percentiles are read off this frozen snapshot; update the snapshot
  only with a new dated recomputation.
"""

SAMPLE_ENTERED = 1260
SAMPLE_SCORED_UNIQUE = 1005
SNAPSHOT_DATE = "2026-12-09"

# score band lower bound -> count of scored stores in band (snapshot)
BANDS = [(0, 78), (10, 28), (20, 24), (30, 35), (40, 49),
         (50, 120), (60, 61), (70, 211), (80, 19), (90, 380)]
PERCENTILES = {10: 14, 25: 50, 50: 70, 75: 90, 90: 92}
MEAN = 65.9

FIXES = {
    "llms_txt": "Add /llms.txt listing canonical product/policy pages",
    "structured_data": "Add Product/Offer JSON-LD (price, availability, aggregateRating)",
    "server_rendering": "Server-render price/stock/policy facts (no JS-only content)",
    "returns_policy": "Publish a reachable returns policy page linked from footer",
    "shipping_policy": "Publish a reachable shipping policy page linked from footer",
    "reviews": "Expose aggregateRating structured data from real reviews",
    "price_consistency": "Make structured price match the visible price",
    "stock_consistency": "Make structured availability match visible stock state",
}


def percentile_of(score):
    """Share of scored sample stores scoring at or below `score` (%)."""
    score = max(0.0, min(100.0, float(score)))
    below = 0
    for lo, count in BANDS:
        hi = lo + 10
        if score >= hi:
            below += count
        elif score >= lo:
            below += count * (score - lo + 1) / 10.0
            break
        else:
            break
    return round(100.0 * below / SAMPLE_SCORED_UNIQUE, 1)


def aeo_benchmark(score, missing=None):
    """Return percentile + band + fix checklist for a store AEO score."""
    score = max(0.0, min(100.0, float(score)))
    pct = percentile_of(score)
    if score < PERCENTILES[25]:
        band = "bottom quartile"
    elif score < PERCENTILES[50]:
        band = "below median"
    elif score < PERCENTILES[75]:
        band = "above median"
    else:
        band = "top quartile"
    fixes = []
    for key in (missing or []):
        if key in FIXES:
            fixes.append({"issue": key, "fix": FIXES[key]})
    if not fixes:
        # Generic ladder by band when caller gives no issue list.
        ladder = ["llms_txt", "structured_data", "server_rendering",
                  "returns_policy", "shipping_policy", "reviews"]
        take = 5 if score < 50 else 3 if score < 75 else 2
        fixes = [{"issue": k, "fix": FIXES[k]} for k in ladder[:take]]
    return {
        "ok": True,
        "score": score,
        "percentile": pct,
        "band": band,
        "sample": {
            "entered": SAMPLE_ENTERED,
            "scored_unique": SAMPLE_SCORED_UNIQUE,
            "snapshot_date": SNAPSHOT_DATE,
            "mean": MEAN,
            "percentiles": PERCENTILES,
            "note": "entered includes unmeasurable stores (score=null); "
                    "distribution from unique scored stores, frozen snapshot",
        },
        "fix_checklist": fixes,
        "next_step": "Free self-check: https://gate.wuqiongzhiwai.com/store-score"
                     " | $19/mo monitoring: https://gate.wuqiongzhiwai.com/aeo-audit",
        "source": "FeedTriCheck Scanner (gate.wuqiongzhiwai.com)",
    }


if __name__ == "__main__":
    import json, sys
    s = float(sys.argv[1]) if len(sys.argv) > 1 else 58
    print(json.dumps(aeo_benchmark(s), ensure_ascii=False, indent=2))
