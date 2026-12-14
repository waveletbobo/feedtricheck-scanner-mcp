'use strict';
/* Real-run test: spawn server.cjs, speak MCP over stdio, call both tools. */
const { spawn } = require('child_process');
const target = process.argv[2] || 'allbirds.com';
const srv = spawn('node', [__dirname + '/server.cjs'], { stdio: ['pipe', 'pipe', 'inherit'] });
let buf = ''; const pending = new Map(); let nextId = 1;
srv.stdout.on('data', d => {
  buf += d;
  let i;
  while ((i = buf.indexOf('\n')) >= 0) {
    const line = buf.slice(0, i); buf = buf.slice(i + 1);
    if (!line.trim()) continue;
    const msg = JSON.parse(line);
    if (pending.has(msg.id)) { pending.get(msg.id)(msg); pending.delete(msg.id); }
  }
});
function rpc(method, params) {
  const id = nextId++;
  return new Promise(res => { pending.set(id, res);
    srv.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n'); });
}
(async () => {
  const init = await rpc('initialize', { protocolVersion: '2024-11-05', capabilities: {}, clientInfo: { name: 'test', version: '0' } });
  console.log('initialize:', JSON.stringify(init.result.serverInfo), init.result.protocolVersion);
  srv.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n');
  const list = await rpc('tools/list', {});
  console.log('tools/list:', list.result.tools.map(t => t.name).join(', '));
  for (const name of ['check_ai_crawler', 'check_store']) {
    const t0 = Date.now();
    const r = await rpc('tools/call', { name, arguments: { url: target } });
    const data = JSON.parse(r.result.content[0].text);
    console.log(name, 'isError=' + r.result.isError, 'ms=' + (Date.now() - t0));
    console.log(JSON.stringify(data, null, 1));
  }
  srv.kill(); process.exit(0);
})().catch(e => { console.error(e); srv.kill(); process.exit(1); });
