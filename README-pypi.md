# FeedTriCheck Scanner MCP Server

mcp-name: io.github.waveletbobo/feedtricheck-scanner

Scan Shopify/WooCommerce stores for AI-search readiness from your AI client
(Claude Desktop / Claude Code / Cursor / Codex). The scanner checks whether
AI search engines and shopping assistants can read product pages: structured
data (JSON-LD), GTIN coverage, and price/stock consistency, then returns a
score with an item-by-item fix list.

## Tools

| Tool | Description |
|---|---|
| `scan_store(url, per_store=3, idempotency_key="")` | Five-field machine-readability scan. Charges 1 credit **only** when the scan succeeds (`status == "ok"`); failed scans are free. |
| `get_pricing()` | Current pricing tiers as JSON (no auth). |
| `get_balance()` | Remaining scan credits/quota for your key (read-only). |

## Pricing

- Credit pack: **$5 / 10 scans** (one-time)
- Subscription: **$19/month / 100 scans**

Buy at https://gate.wuqiongzhiwai.com/pricing — you receive a Creem license
key by email. Free web check (no key): https://gate.wuqiongzhiwai.com/store-score

## Install & run

```bash
pip install feedtricheck-scanner-mcp
SCANNER_API_KEY=<your-creem-license-key> feedtricheck-scanner-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "feedtricheck-scanner": {
      "command": "feedtricheck-scanner-mcp",
      "env": { "SCANNER_API_KEY": "YOUR-CREEM-LICENSE-KEY" }
    }
  }
}
```

Without `SCANNER_API_KEY`, `scan_store` returns purchase guidance and never scans.
Support: hello@wuqiongzhiwai.com
