# FeedTriCheck Scanner MCP（本地 stdio 版）

把 Scanner API 接进 Claude / Codex 等 AI 客户端：在对话里直接让 AI 查自己店的机器可读性问题（价格/库存/退货/发货/评分五字段）。这是给 agent 调用的评估尺子：动手改店之前，先用 1260 店实测样本量出分位，改完复测验证涨没涨。计费与网页版一致：$5/10 次信用包或 $17/月 100 次，**只有扫描成功（status=ok）才扣次，失败不扣**。

## 托管 API（Hosted API）

无需本地部署，直接调用线上服务：

- 服务地址：`https://feedtricheck-scanner-api.onrender.com`
- `GET /health` — 存活检查，返回 `{"ok": true}`
- `GET /pricing` — 定价（$0.50/次、$17/月含 100 次）
- `GET /stats` — 公开计数：实测店家数、可发家数、已扣费扫描数、已付订单数（无隐私数据）
- `GET /scan?url=<域名或网址>&per_store=3` — 扫描一店，需 `X-API-Key: <Creem license key>`

网页版自查入口：`https://gate.wuqiongzhiwai.com/store-score`

## 安装

```bash
cd scanner-api
python3 -m venv .venv-mcp
.venv-mcp/bin/pip install -r requirements-mcp.txt
```

## 客户端配置

把下面片段里的路径换成本机 `scanner-api` 目录的绝对路径，`SCANNER_API_KEY` 换成你的 Creem license key。

### Claude Desktop（claude_desktop_config.json）

```json
{
  "mcpServers": {
    "feedtricheck-scanner": {
      "command": "/ABS/PATH/scanner-api/.venv-mcp/bin/python",
      "args": ["/ABS/PATH/scanner-api/mcp_server.py"],
      "env": { "SCANNER_API_KEY": "YOUR-CREEM-LICENSE-KEY" }
    }
  }
}
```

### Claude Code

```bash
claude mcp add feedtricheck-scanner \
  --env SCANNER_API_KEY=YOUR-CREEM-LICENSE-KEY \
  -- /ABS/PATH/scanner-api/.venv-mcp/bin/python /ABS/PATH/scanner-api/mcp_server.py
```

### Codex（~/.codex/config.toml）

```toml
[mcp_servers.feedtricheck-scanner]
command = "/ABS/PATH/scanner-api/.venv-mcp/bin/python"
args = ["/ABS/PATH/scanner-api/mcp_server.py"]
env = { SCANNER_API_KEY = "YOUR-CREEM-LICENSE-KEY" }
```

## 工具

| tool | 说明 |
|---|---|
| `scan_store(url, per_store=3, idempotency_key="")` | 五字段扫描，约 30–90 秒/店；成功才扣 1 次 |
| `aeo_benchmark(score, missing="")` | AEO 分位查询：样本库 1,260 店（入批口径，含不可测），分布取 1,005 家唯一出分店冻结快照（2026-12-09），返回分位+修复清单，免费免鉴权 |
| `get_pricing()` | 价格表 JSON（免鉴权） |
| `get_balance()` | 剩余次数（只读不扣） |

没配 `SCANNER_API_KEY` 时 `scan_store` 返回购买引导，不会裸奔扫描。

## 本地验收

```bash
.venv-mcp/bin/python test_mcp.py
```

验收项：列出 3 个 tool、实扫扣次、失败不扣、幂等键重复不扣、无 key 购买引导。
