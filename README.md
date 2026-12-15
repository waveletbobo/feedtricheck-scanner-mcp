# FeedTriCheck Scanner MCP server — Shopify and WooCommerce structured-data checks for AI agents

An MCP server (local stdio) that lets Claude, Codex and other MCP clients
check whether a Shopify or WooCommerce store is machine-readable before an
agent edits it: structured price against the visible price, stock status,
returns page, shipping page and `aggregateRating` reviews, reported item
by item as 1 / 0 / null per product. No total score and no ranking — the
fields an AI shopping agent or AI search crawler has to read, and whether
each one is there. Tools: `scan_store`, `get_pricing`, `get_balance`.
`scan_store` needs an existing `SCANNER_API_KEY` license and charges only
when a scan succeeds; current report, audit and re-check offers are at
https://gate.wuqiongzhiwai.com/pricing?src=github-feedtricheck-scanner-mcp

Dated check (2026-12-11): parsing `mcp_server.py` on that date listed
exactly 3 MCP tools — `scan_store`, `get_pricing`, `get_balance` — and this
README, `server.json` and the tool descriptions carry no benchmark rank, no
total score and no retired price. That is a source check, not a live store
scan; a scan needs your own existing key.

# FeedTriCheck Scanner MCP（本地 stdio 版）

把 Scanner API 接进 Claude / Codex 等 AI 客户端：在对话里直接让 AI 查自己店的机器可读性问题（价格/库存/退货/发货/评分五字段）。给 agent 在动手改店之前先量一遍机器可读性，改完复测验证。每件商品逐项报五字段（1=可读且一致 / 0=缺失或冲突 / null=未检出）加逐项计数，**无总分**。`scan_store` 需已有的 `SCANNER_API_KEY` license，**只有扫描成功（status=ok）才扣 1 次，失败不扣**；单独的扫描次数与新 scanner key 目前不售，下面的报告/审计/复查也不含 MCP scanner key，已有 key 照常可用。

## 托管 API（Hosted API）

无需本地部署，直接调用线上服务：

- 服务地址：`https://feedtricheck-scanner-api.onrender.com`
- `GET /health` — 存活检查，返回 `{"ok": true}`
- `GET /pricing` — 托管 API 自己的定价 JSON（以线上回读为准；报告/审计/复查三档见本页下方与定价页）
- `GET /stats` — 公开计数：实测店家数、可发家数、已扣费扫描数、已付订单数（无隐私数据）
- `GET /scan?url=<域名或网址>&per_store=3` — 扫描一店，需 `X-API-Key: <已有 license key>`

网页版自查入口：https://gate.wuqiongzhiwai.com/store-score?src=github-feedtricheck-scanner-mcp

## 安装

```bash
cd feedtricheck-scanner-mcp
python3 -m venv .venv-mcp
.venv-mcp/bin/pip install -r requirements-mcp.txt
```

## 客户端配置

把下面片段里的路径换成本机 `feedtricheck-scanner-mcp` 目录的绝对路径，`SCANNER_API_KEY` 换成你已有的 license key。

### Claude Desktop（claude_desktop_config.json）

```json
{
  "mcpServers": {
    "feedtricheck-scanner": {
      "command": "/ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python",
      "args": ["/ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py"],
      "env": { "SCANNER_API_KEY": "YOUR-EXISTING-LICENSE-KEY" }
    }
  }
}
```

### Claude Code

```bash
claude mcp add feedtricheck-scanner \
  --env SCANNER_API_KEY=YOUR-EXISTING-LICENSE-KEY \
  -- /ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python /ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py
```

### Codex（~/.codex/config.toml）

```toml
[mcp_servers.feedtricheck-scanner]
command = "/ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python"
args = ["/ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py"]
env = { SCANNER_API_KEY = "YOUR-EXISTING-LICENSE-KEY" }
```

## 工具

| tool | 说明 |
|---|---|
| `scan_store(url, per_store=3, idempotency_key="")` | 五字段扫描，约 30–90 秒/店；成功才扣 1 次 |
| `get_pricing()` | 现行三档 JSON（免鉴权） |
| `get_balance()` | 剩余次数（只读不扣） |

没配 `SCANNER_API_KEY` 时 `scan_store` 返回现行三档，不会裸奔扫描。

## 本地验收

```bash
.venv-mcp/bin/python test_mcp.py
```

验收项：列出 3 个 tool、实扫扣次、失败不扣、幂等键重复不扣、无 key 购买引导。

## 现行在售三档（抄自 https://gate.wuqiongzhiwai.com/pricing，2026-12-11 实读；交付物原文保留英文）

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

Order and full terms: https://gate.wuqiongzhiwai.com/pricing?src=github-feedtricheck-scanner-mcp

支持邮箱：waveletbobo@gmail.com

## Paid packs by the same maker

Two local, standard-library-only Python packs (no install, no account, no network calls):

- **ShipGate Pack — Pre-Launch Checker for AI-Built Pages (US$14.99)**: run it on your project folder before strangers see it — leaked secret patterns, placeholder copy, dead buttons, broken local links, missing title/meta/viewport/og; exit 0 means ship, exit 1 means do not ship yet. https://wavelet12.gumroad.com/l/phgcbm
- **Claude Config Pack — Generate a CLAUDE.md Built Not to Drift (US$9.99)**: 3 role templates plus a 10-point config checker (goal, audience, constraints, done_when, verify, evidence, kill_line, workflow, output_format, ask_rule). https://wavelet12.gumroad.com/l/egclfs
