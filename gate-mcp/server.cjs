'use strict';
/* Gate MCP server v0.1.0 — read-only tools over the existing checker API logic.
 * Zero dependencies. stdio transport, JSON-RPC 2.0, MCP protocol 2024-11-05.
 * Tools: check_ai_crawler(url), check_store(url). No writes, no credentials,
 * no AI answer is sampled: verdicts come from robots.txt + homepage signals only. */
const { check } = require('./crawler-check.cjs');
const readline = require('readline');

const TOOLS = [
  {
    name: 'check_ai_crawler',
    description: 'Check whether AI search crawlers (OAI-SearchBot, PerplexityBot, Claude-SearchBot) are blocked by a store\'s robots.txt. Returns a dated verdict with the exact rules that block each bot. Fetch failure is reported as unverified, never as blocked. No AI answer is sampled.',
    inputSchema: { type: 'object', properties: { url: { type: 'string', description: 'Store URL or bare domain, e.g. allbirds.com' } }, required: ['url'] }
  },
  {
    name: 'check_store',
    description: 'Store AI-readiness snapshot: AI search crawler verdict plus llms.txt presence and homepage signals (title, meta description, JSON-LD schema, sitemap declaration). Read-only evidence, no score guarantee and no ranking or citation promise.',
    inputSchema: { type: 'object', properties: { url: { type: 'string', description: 'Store URL or bare domain, e.g. allbirds.com' } }, required: ['url'] }
  }
];

async function grab(url, ms = 15000) {
  try {
    const r = await fetch(url, { redirect: 'follow', signal: AbortSignal.timeout(ms),
      headers: { 'user-agent': 'Mozilla/5.0 (compatible; FeedTriCheck/1.0; +https://gate.wuqiongzhiwai.com)' } });
    return { status: r.status, body: (await r.text()).slice(0, 600000) };
  } catch (e) { return { status: 0, body: '', error: String(e && e.name || e) }; }
}

async function checkStore(raw) {
  const base = await check(raw);
  const origin = base.origin;
  const [llms, home] = await Promise.all([grab(origin + '/llms.txt'), grab(origin + '/')]);
  const html = home.body || '';
  return {
    tool: 'gate-check-store', version: 'v0.1.0', checked_at: new Date().toISOString(),
    input: raw, origin,
    crawler_verdict: base.verdict, crawler_summary: base.summary,
    search_crawlers: base.search || null,
    llms_txt: { http: llms.status, present: llms.status === 200 && !/^\s*(<!doctype|<html)/i.test(llms.body), bytes: llms.body.length },
    homepage: {
      http: home.status,
      title_present: /<title[^>]*>[^<]{3,}<\/title>/i.test(html),
      meta_description_present: /<meta[^>]+name=["']description["'][^>]+content=["'][^"']{10,}/i.test(html),
      json_ld_present: /application\/ld\+json/i.test(html),
      sitemap_declared_in_robots: !!(base.robots && base.robots.sitemap_declared)
    },
    note: 'Read-only snapshot of public files. No AI answer was sampled; this does not guarantee ranking, citation, or sales.'
  };
}

async function callTool(name, args) {
  const url = args && args.url;
  if (!url || typeof url !== 'string') throw new Error('url (string) is required');
  if (name === 'check_ai_crawler') return check(url);
  if (name === 'check_store') return checkStore(url);
  throw new Error('unknown tool: ' + name);
}

function send(obj) { process.stdout.write(JSON.stringify(obj) + '\n'); }

const rl = readline.createInterface({ input: process.stdin });
rl.on('line', async (line) => {
  if (!line.trim()) return;
  let msg; try { msg = JSON.parse(line); } catch { return; }
  const { id, method, params } = msg;
  if (id === undefined || id === null) return; // notification
  try {
    let result;
    if (method === 'initialize') {
      result = { protocolVersion: '2024-11-05', capabilities: { tools: {} },
        serverInfo: { name: 'gate-mcp', version: '0.1.0' } };
    } else if (method === 'tools/list') {
      result = { tools: TOOLS };
    } else if (method === 'tools/call') {
      const data = await callTool(params && params.name, params && params.arguments);
      result = { content: [{ type: 'text', text: JSON.stringify(data, null, 1) }], isError: false };
    } else if (method === 'ping') {
      result = {};
    } else {
      send({ jsonrpc: '2.0', id, error: { code: -32601, message: 'method not found: ' + method } });
      return;
    }
    send({ jsonrpc: '2.0', id, result });
  } catch (e) {
    send({ jsonrpc: '2.0', id, result: { content: [{ type: 'text', text: 'Error: ' + String(e.message || e) }], isError: true } });
  }
});
