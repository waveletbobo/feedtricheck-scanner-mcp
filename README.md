# FeedTriCheck Scanner MCP（本地 stdio 版）

把 Scanner API 接进 Claude / Codex 等 AI 客户端：在对话里直接让 AI 查自己店的机器可读性问题（价格/库存/退货/发货/评分五字段）。给 agent 在动手改店之前先量一遍机器可读性，改完复测验证。计费：$17/月 100 次（Creem 订阅），**只有扫描成功（status=ok）才扣次，失败不扣**。

## 托管 API（Hosted API）

无需本地部署，直接调用线上服务：

- 服务地址：`https://feedtricheck-scanner-api.onrender.com`
- `GET /health` — 存活检查，返回 `{"ok": true}`
- `GET /pricing` — 定价（$17/月含 100 次）
- `GET /stats` — 公开计数：实测店家数、可发家数、已扣费扫描数、已付订单数（无隐私数据）
- `GET /scan?url=<域名或网址>&per_store=3` — 扫描一店，需 `X-API-Key: <Creem license key>`

网页版自查入口：`https://gate.wuqiongzhiwai.com/store-score`

## 安装

```bash
cd feedtricheck-scanner-mcp
python3 -m venv .venv-mcp
.venv-mcp/bin/pip install -r requirements-mcp.txt
```

## 客户端配置

把下面片段里的路径换成本机 `feedtricheck-scanner-mcp` 目录的绝对路径，`SCANNER_API_KEY` 换成你的 Creem license key。

### Claude Desktop（claude_desktop_config.json）

```json
{
  "mcpServers": {
    "feedtricheck-scanner": {
      "command": "/ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python",
      "args": ["/ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py"],
      "env": { "SCANNER_API_KEY": "YOUR-CREEM-LICENSE-KEY" }
    }
  }
}
```

### Claude Code

```bash
claude mcp add feedtricheck-scanner \
  --env SCANNER_API_KEY=YOUR-CREEM-LICENSE-KEY \
  -- /ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python /ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py
```

### Codex（~/.codex/config.toml）

```toml
[mcp_servers.feedtricheck-scanner]
command = "/ABS/PATH/feedtricheck-scanner-mcp/.venv-mcp/bin/python"
args = ["/ABS/PATH/feedtricheck-scanner-mcp/mcp_server.py"]
env = { SCANNER_API_KEY = "YOUR-CREEM-LICENSE-KEY" }
```

## 工具

| tool | 说明 |
|---|---|
| `scan_store(url, per_store=3, idempotency_key="")` | 五字段扫描，约 30–90 秒/店；成功才扣 1 次 |
| `get_pricing()` | 价格表 JSON（免鉴权） |
| `get_balance()` | 剩余次数（只读不扣） |

没配 `SCANNER_API_KEY` 时 `scan_store` 返回购买引导，不会裸奔扫描。

## 本地验收

```bash
.venv-mcp/bin/python test_mcp.py
```

验收项：列出 3 个 tool、实扫扣次、失败不扣、幂等键重复不扣、无 key 购买引导。
