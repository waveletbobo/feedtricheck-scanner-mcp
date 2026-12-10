# Can ChatGPT recommend your store? Free AEO checklist

We measured 1,100+ stores for AI-search readiness. Mean score: 25.8/100. Most stores fail on machine-readability, not on product.

## 10-minute checklist

1. **llms.txt** at site root: H1 brand name, one-line summary, links to key pages.
2. **Structured data**: Product/Offer JSON-LD with price, availability, shipping, returns, rating.
3. **No JS-only content**: price/stock must exist in server-rendered HTML (crawlers often skip JS).
4. **robots.txt**: do not block GPTBot / OAI-SearchBot / PerplexityBot unless intentional.
5. **Answer pages**: budget and occasion questions ("gift under $50", "for beginners") — in our sample, stores scored 0 mentions on these.
6. **Consistent facts**: price, shipping time, return window identical on product page, policy page, and JSON-LD.
7. **Freshness**: sitemap lastmod updated; stale feeds get dropped.

## Free self-check (no signup)

- Store score: https://gate.wuqiongzhiwai.com/store-score
- AEO self-check: https://gate.wuqiongzhiwai.com/aeo-selfcheck
- Sample report (58/100) + monthly monitoring $17/mo: https://gate.wuqiongzhiwai.com/aeo-audit.html
- Full audit pack $49: https://wavelet12.gumroad.com/l/fpindv

Disclosure: links above are our own products. The checklist is free to use and share with attribution.

## MCP scanner

See README.md in this repo: scan price/stock/returns/shipping/rating machine-readability from Claude/Codex. Only successful scans are charged.
