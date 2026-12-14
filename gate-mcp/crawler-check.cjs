'use strict';
/* AI crawler blocked checker — server handler (isolated candidate 2026-12-11)
 * Verdict logic ported 1:1 from scanner v3.1 check_v31.py (robots four states,
 * RFC 9309 longest-match, own group over *, representative store paths).
 * Fetch failure is NEVER reported as blocked. Training bots reported, not judged.
 * Integration: mount handle(req,res) at GET /api/crawler-check?url=... in server.cjs */
const SEARCH=['OAI-SearchBot','PerplexityBot','Claude-SearchBot'];
const TRAINING=['GPTBot','ClaudeBot','CCBot','Google-Extended'];
const FETCHERS=['ChatGPT-User','Claude-User','Perplexity-User'];
function parseRobots(text){const rules={},cur0=[];let cur=[],prev=false,sitemap=false;
 for(let line of String(text).split(/\r?\n/)){line=line.trim();if(!line||line.startsWith('#')||!line.includes(':'))continue;
  const i=line.indexOf(':');const key=line.slice(0,i).trim().toLowerCase();let val=line.slice(i+1).trim();
  if((key==='disallow'||key==='allow')&&val.includes('#'))val=val.split('#')[0].trim();
  if(key==='user-agent'){const ua=val.toLowerCase();if(prev&&cur.length){if(!cur.includes(ua))cur.push(ua)}else cur=[ua];
   rules[ua]=rules[ua]||{disallow:new Set(),allow:new Set()};prev=true;continue}
  prev=false;
  if((key==='disallow'||key==='allow')&&cur.length&&val)for(const ua of cur){rules[ua]=rules[ua]||{disallow:new Set(),allow:new Set()};rules[ua][key].add(val)}
  else if(key==='sitemap')sitemap=true}
 return{rules,sitemap}}
function matches(pat,path){if(!pat)return false;let rx=pat.replace(/[.*+?^${}()|[\]\\]/g,'\\$&').replace(/\\\*/g,'.*');
 if(rx.endsWith('\\$'))rx=rx.slice(0,-2)+'$';return new RegExp('^'+rx).test(path)}
function pathBlocked(group,path){let best={n:-1,kind:null,pat:null};
 for(const kind of['disallow','allow'])for(const pat of group[kind])if(matches(pat,path)){
  const n=pat.replace(/\$$/,'').length;if(n>best.n||(n===best.n&&kind==='allow'))best={n,kind,pat}}
 return{blocked:best.kind==='disallow',rule:best.kind?best.pat:null,kind:best.kind}}
function verdict(rules,bot,paths){const k=bot.toLowerCase();
 const group=rules[k]||rules['*']||{disallow:new Set(),allow:new Set()};
 const hits={};for(const p of paths){const r=pathBlocked(group,p);if(r.blocked)hits[p]=r.rule}
 return{bot,blocked:Object.keys(hits).length>0,sitewide:hits['/']==='/',blocked_paths:hits,
  group:rules[k]?'own':(rules['*']?'*':'none')}}
function robotsState(s){if(s===200)return'ok';if(s===404||s===410)return'missing_allow';
 if(s>=500&&s<=599)return'unverified_5xx_pending';return'unverified'}
function repPaths(html){const found=[];
 for(const kind of['products','collections','product','collection','shop','store']){
  const m=String(html||'').match(new RegExp('href=["\'](/'+kind+'/[A-Za-z0-9\\-_%]+)'));
  if(m)found.push(m[1]);if(found.length>=2)break}
 return['/',...(found.length?found:['/products/','/collections/'])]}
async function grab(url,ms=15000){try{const r=await fetch(url,{redirect:'follow',
  signal:AbortSignal.timeout(ms),headers:{'user-agent':'Mozilla/5.0 (compatible; FeedTriCheck/1.0; +https://gate.wuqiongzhiwai.com)'}});
  const body=(await r.text()).slice(0,600000);return{status:r.status,final:r.url,body,ct:r.headers.get('content-type')||''}}
 catch(e){return{status:0,final:url,body:'',error:String(e&&e.name||e)}}}
function normalize(raw){let s=String(raw||'').trim();if(!s)throw new Error('empty url');
 if(!/^https?:\/\//i.test(s))s='https://'+s;const u=new URL(s);
 if(!/^(https?):$/.test(u.protocol))throw new Error('http/https only');
 const h=u.hostname.toLowerCase();
 if(h==='localhost'||/^(127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|0\.|\[)/.test(h)||!h.includes('.'))
  throw new Error('public hostname required');
 return u}
async function check(raw){const u=normalize(raw);const origin=u.origin;
 const home=await grab(origin+'/');
 let r=await grab(origin+'/robots.txt');
 if(r.status===0)r=await grab(origin+'/robots.txt'); // one retry, still unverified if it fails
 const state=robotsState(r.status);
 const out={tool:'ai-crawler-blocked-checker',version:'v1-isolated 2026-12-11',checked_at:new Date().toISOString(),
  input:raw,origin,homepage_http:home.status,robots:{http:r.status,state,bytes:r.body.length},
  note:'robots.txt rules only. A CDN or firewall can still refuse a crawler this file allows; confirm in your CDN logs.'};
 if(state==='missing_allow'){out.verdict='allowed';out.summary='No robots.txt (HTTP '+r.status+'). Nothing is blocked by rules.';
  out.search=SEARCH.map(b=>({bot:b,blocked:false,group:'no_robots_file'}));return out}
 if(state!=='ok'){out.verdict='unverified';
  out.summary='We could not read robots.txt (HTTP '+(r.status||'timeout')+'). That is not a block and not a pass. Try again, or open '+origin+'/robots.txt yourself.';
  return out}
 if(/^\s*(<!doctype|<html)/i.test(r.body)){out.verdict='unverified';out.robots.state='html_fallback';
  out.summary='robots.txt returned an HTML page, not rules. We will not guess a verdict from that.';return out}
 const{rules,sitemap}=parseRobots(r.body);const paths=repPaths(home.body);
 out.robots.sitemap_declared=sitemap;out.paths_tested=paths;
 out.search=SEARCH.map(b=>verdict(rules,b,paths));
 out.user_fetchers=FETCHERS.map(b=>verdict(rules,b,paths));
 out.training_reported_only=TRAINING.map(b=>verdict(rules,b,paths));
 out.googlebot=verdict(rules,'Googlebot',paths);
 const blocked=out.search.filter(x=>x.blocked).map(x=>x.bot);
 out.verdict=blocked.length?'search_crawlers_blocked':'allowed';
 out.summary=blocked.length?('Blocked from your store pages: '+blocked.join(', ')+'. These build ChatGPT, Perplexity and Claude search indexes. Blocking training bots is a separate choice.')
  :'ChatGPT, Perplexity and Claude search crawlers are allowed on the store pages we tested.';
 if(blocked.length)out.fix_snippet_shopify='{% comment %} robots.txt.liquid: allow search crawlers, keep your training choice {% endcomment %}\n'
  +blocked.map(b=>'User-agent: '+b+'\nAllow: /\n').join('\n')
  +'\n# Merge with existing groups. A crawler with its own group ignores the * group, so delete any older Disallow for these names.';
 return out}
async function handle(req,res){const u=new URL(req.url,'http://x');
 try{const data=await check(u.searchParams.get('url'));
  res.writeHead(200,{'content-type':'application/json; charset=utf-8','cache-control':'no-store'});res.end(JSON.stringify(data))}
 catch(e){res.writeHead(400,{'content-type':'application/json'});res.end(JSON.stringify({error:String(e.message||e)}))}}
module.exports={check,handle,parseRobots,verdict,robotsState,repPaths};
if(require.main===module){check(process.argv[2]).then(d=>console.log(JSON.stringify(d,null,1))).catch(e=>{console.error(e.message);process.exit(1)})}
