# Gate MCP — can AI search crawlers read your store?

An MCP server that answers one question inside your own AI assistant:
**are ChatGPT, Perplexity and Claude search crawlers blocked from your store pages?**

## Tools (read-only)
- `check_ai_crawler(url)` — dated robots.txt verdict for OAI-SearchBot, PerplexityBot and
  Claude-SearchBot, with the exact blocking rules per bot. Fetch failure is reported as
  `unverified`, never as blocked.
- `check_store(url)` — the crawler verdict plus llms.txt presence and homepage signals
  (title, meta description, JSON-LD, sitemap declaration).

No AI answer is sampled. This does not guarantee ranking, citation, or sales.
A CDN or firewall can still refuse a crawler that robots.txt allows — confirm in CDN logs.

## Run
```bash
node server.cjs   # stdio transport, Node >= 18, zero dependencies
node test-client.cjs allbirds.com   # real-run smoke test
```

## Client config (example)
```json
{ "mcpServers": { "gate": { "command": "node", "args": ["/path/to/gate-mcp/server.cjs"] } } }
```

## Example output (allbirds.com, 2026-12-14)
`verdict: "allowed"` — all three search crawlers allowed on `/`, a product page and a
collection page; llms.txt present (5,767 bytes); title/meta present; JSON-LD not detected
on the homepage. Full output: `real-run-20261214.txt`.

## Pricing test (not yet live)
Free local use. Hosted plan under test: US$49/mo (5 stores) / US$97/mo (30 stores),
7-day trial. No income or result is promised; the trial exists to measure real demand.
Kill line: if a 14-day listing window produces zero card-bound trials, the hosted MCP
line stops and the free checker stays.
