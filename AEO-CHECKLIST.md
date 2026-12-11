# Can ChatGPT recommend your store? Free AEO checklist

Most stores we check fail on machine-readability, not on product: the price, stock or policy a crawler needs is missing, script-only, or contradicts another source on the same site.

## 10-minute checklist

1. **llms.txt** at site root: H1 brand name, one-line summary, links to key pages.
2. **Structured data**: Product/Offer JSON-LD with price, availability, shipping, returns, rating.
3. **No JS-only content**: price/stock must exist in server-rendered HTML (crawlers often skip JS).
4. **robots.txt**: do not block GPTBot / OAI-SearchBot / PerplexityBot unless intentional.
5. **Answer pages**: budget and occasion questions ("gift under $50", "for beginners") — these are the questions shoppers actually ask assistants.
6. **Consistent facts**: price, shipping time, return window identical on product page, policy page, and JSON-LD.
7. **Freshness**: sitemap lastmod updated; stale feeds get dropped.

## Free self-check (no signup)

- Free store check: https://gate.wuqiongzhiwai.com/store-score
- AEO self-check: https://gate.wuqiongzhiwai.com/aeo-selfcheck
- Dated Trace Report US$49 / Human-Reviewed Audit US$69 / Monthly Re-check US$17/mo, item-by-item with no total score: https://gate.wuqiongzhiwai.com/pricing

Disclosure: links above are our own products. The checklist is free to use and share with attribution.

## MCP scanner

See README.md in this repo: scan price/stock/returns/shipping/rating machine-readability from Claude/Codex. Only successful scans are charged.
