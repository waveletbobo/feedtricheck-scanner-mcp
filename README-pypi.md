# FeedTriCheck Scanner MCP Server

mcp-name: io.github.waveletbobo/feedtricheck-scanner

Item-by-item machine-readability checks for Shopify/WooCommerce stores,
callable from an AI client (Claude Desktop / Claude Code / Cursor / Codex).
For each scanned product the scanner reports five separate fields —
structured price vs visible price, structured stock vs visible state,
returns policy page reachable, shipping policy page reachable, and
aggregateRating present — each 1 (readable and consistent), 0 (missing or
conflicting), or null (could not be determined from the fetched pages),
with the values found. There is no total score.

## Tools

| Tool | Description |
|---|---|
| `scan_store(url, per_store=3, idempotency_key="")` | Five-field item-by-item scan. Requires an existing `SCANNER_API_KEY` license; one scan is deducted **only** when the scan succeeds (`status == "ok"`), failed scans deduct nothing. |
| `get_pricing()` | The current report / audit / monthly re-check offers as JSON (no auth). |
| `get_balance()` | Remaining scans for an existing key (read-only). |

## What is sold today

Standalone scan credits and new scanner license keys are not currently
sold, and the offers below do not include an MCP scanner key. Existing
license keys keep working with `scan_store`. The current paid offers,
copied from https://gate.wuqiongzhiwai.com/pricing (prices in USD), are:

### Dated Trace Report — US$49 one-time

What you get:

- Scope: your home page plus up to 4 public URLs you send us, with robots.txt and llms.txt
- Eight sections per page: title and meta; JSON-LD; llms.txt, reported as fact; robots access for 8 named AI crawlers; raw-HTML readability; content and trust signals; accessibility static items; shopping-agent readiness
- Fetch time and HTTP status for every page, dated
- JSON-LD block count per page, with price, currency, availability and GTIN fields read out where present
- Cross-source diff: schema price, visible price and llms.txt side by side, disagreements shown, stale side never guessed
- A dated single-source line for any page with no price in schema
- A named fix list: the page, the field, the values found, and what to change
- One re-run of the same pages and list: ask by email within 30 days after delivery; we email it within 48 hours of your request
- One dated HTML report file by email; scripts run the checks and a person assembles the file

### Human-Reviewed Audit — US$69 one-time

- The same scope, eight sections, field read-out, cross-source diff, single-source lines and dated HTML report file as the Dated Trace Report
- A person reads every finding against the fetched pages and removes false flags
- The fix list put in fix-first order, with the reason for each item
- Thirty days after delivery we re-check the same pages ourselves, without you asking, and email a before-and-after item list; this is the included re-run, scheduled by us

### Monthly Re-check — US$17/mo

- Scope: your home page plus up to 4 public URLs you register with us, with robots.txt and llms.txt
- The same eight sections and cross-source price diff as the Dated Trace Report, re-run once per paid month
- A dated item list by email each month, with every change against the previous check named, plus an updated fix list
- First re-check within 48 hours after you register your URLs by email; later months within 48 hours after each monthly payment
- Cancel anytime and future billing stops

Every tier checks public page signals only. None queries ChatGPT or Perplexity live, and no score or ranking is sold here.

After payment, email your home page and up to 4 more public URLs to waveletbobo@gmail.com. That email is the details the 48-hour clock waits for.

Delivery: by email within 48 hours after payment and your details are complete. Our order inbox is checked every day.

Order and full terms: https://gate.wuqiongzhiwai.com/pricing

Free web check (no key): https://gate.wuqiongzhiwai.com/store-score

## Install & run

```bash
pip install feedtricheck-scanner-mcp
SCANNER_API_KEY=<your existing license key> feedtricheck-scanner-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "feedtricheck-scanner": {
      "command": "feedtricheck-scanner-mcp",
      "env": { "SCANNER_API_KEY": "YOUR-EXISTING-LICENSE-KEY" }
    }
  }
}
```

Without `SCANNER_API_KEY`, `scan_store` returns the current offers above
and never scans.

Support: waveletbobo@gmail.com
