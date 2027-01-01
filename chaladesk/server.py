"""Local-only dashboard: one page, no build step, no external assets.

    python -m chaladesk dashboard --port 8787   ->  http://127.0.0.1:8787

Binds to loopback only. It is a read-only view over the selected ledger plus
live mark prices; it can never place, size or close anything.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agents import Scout
from .exchange import BinanceFutures
from .ledger import Ledger
from .model_gate import TrainedGate
from .strategy import build_snapshot, rule_decision
from .util import RUNTIME, interval_ms, now_ms

INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>chalaDesk</title>
<style>
:root{
  --bg:#070b11;--bg-2:#0b1118;--panel:#0f1620;--panel-2:#121b26;--line:#1c2836;--line-2:#263547;
  --text:#e7eef6;--muted:#8191a5;--dim:#5d6c80;
  --up:#2fd07a;--down:#ff5d6c;--amber:#f5b942;--blue:#4da3ff;--violet:#9b7bff;
  --radius:14px;--mono:ui-monospace,SFMono-Regular,"Cascadia Code",Consolas,monospace;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0;color:var(--text);font:13.5px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
  background:
    radial-gradient(1100px 520px at 12% -10%,rgba(77,163,255,.10),transparent 60%),
    radial-gradient(900px 500px at 92% -12%,rgba(155,123,255,.09),transparent 58%),
    var(--bg);
  min-height:100vh;
}
.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
a{color:var(--blue);text-decoration:none}
.up{color:var(--up)}.down{color:var(--down)}.amber{color:var(--amber)}.blue{color:var(--blue)}.dim{color:var(--dim)}.muted{color:var(--muted)}
header{
  position:sticky;top:0;z-index:20;border-bottom:1px solid var(--line);
  background:rgba(7,11,17,.82);backdrop-filter:blur(12px);
}
.hwrap{max-width:1440px;margin:0 auto;padding:12px 22px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:9px;font-weight:700;letter-spacing:.16em;font-size:13px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--up);box-shadow:0 0 0 4px rgba(47,208,122,.12);animation:pulse 2s infinite}
@keyframes pulse{0%,100%{box-shadow:0 0 0 3px rgba(47,208,122,.14)}50%{box-shadow:0 0 0 7px rgba(47,208,122,0)}}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 8px;border-radius:999px;font-size:10.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase;border:1px solid transparent;white-space:nowrap}
.badge.live{color:#8ff0bd;background:rgba(47,208,122,.12);border-color:rgba(47,208,122,.28)}
.badge.testnet{color:#ffd489;background:rgba(245,185,66,.12);border-color:rgba(245,185,66,.28)}
.badge.paper{color:#b9c7da;background:rgba(129,145,165,.12);border-color:rgba(129,145,165,.28)}
.badge.ok{color:#8ff0bd;background:rgba(47,208,122,.12);border-color:rgba(47,208,122,.25)}
.badge.warn{color:#ffd489;background:rgba(245,185,66,.12);border-color:rgba(245,185,66,.25)}
.badge.bad{color:#ff9aa4;background:rgba(255,93,108,.12);border-color:rgba(255,93,108,.25)}
.badge.neutral{color:#b9c7da;background:rgba(129,145,165,.1);border-color:rgba(129,145,165,.22)}
.spacer{flex:1}
.hmeta{display:flex;align-items:center;gap:10px;color:var(--muted);font-size:11.5px;flex-wrap:wrap}
.hmeta b{color:var(--text);font-weight:600}
main{max-width:1440px;margin:0 auto;padding:20px 22px 42px}
.grid{display:grid;gap:14px}
.kpis{grid-template-columns:repeat(8,minmax(0,1fr));margin-bottom:14px}
@media(max-width:1240px){.kpis{grid-template-columns:repeat(4,minmax(0,1fr))}}
@media(max-width:680px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.kpi{background:linear-gradient(180deg,rgba(18,27,38,.96),rgba(13,20,29,.96));border:1px solid var(--line);border-radius:12px;padding:11px 13px;min-width:0}
.kpi .k{font-size:10px;letter-spacing:.11em;text-transform:uppercase;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi .v{font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:21px;font-weight:650;letter-spacing:-.01em;margin-top:3px;white-space:nowrap}
.kpi .s{font-size:10.5px;color:var(--dim);margin-top:1px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card{background:linear-gradient(180deg,rgba(15,22,32,.97),rgba(12,18,26,.97));border:1px solid var(--line);border-radius:var(--radius);overflow:hidden;min-width:0;box-shadow:0 8px 26px rgba(0,0,0,.18)}
.card-head{display:flex;align-items:center;gap:10px;padding:11px 15px;border-bottom:1px solid var(--line)}
.card-head h2{margin:0;font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);font-weight:600}
.card-head .right{margin-left:auto;display:flex;align-items:center;gap:8px;color:var(--dim);font-size:11px;flex-wrap:wrap;justify-content:flex-end}
.card-body{padding:13px 15px}
.two{grid-template-columns:minmax(0,2fr) minmax(300px,1fr)}
.two-rev{grid-template-columns:minmax(0,1.5fr) minmax(0,1fr)}
@media(max-width:1020px){.two,.two-rev{grid-template-columns:minmax(0,1fr)}}
.chart-wrap{position:relative;padding:4px 4px 0}
#spark{display:block;width:100%;height:205px}
.chart-legend{display:flex;gap:14px;align-items:center;padding:0 12px 10px;color:var(--muted);font-size:11px;flex-wrap:wrap}
.lg{display:inline-flex;align-items:center;gap:6px}.lg i{display:inline-block;width:16px;height:2px;border-radius:2px;background:var(--blue)}
.lg.dash i{background:transparent;border-top:2px dashed var(--dim);height:0}
.chart-range{display:flex;justify-content:space-between;padding:0 12px 11px;color:var(--dim);font-size:10.5px}
.bar{height:6px;border-radius:6px;background:#1a2736;overflow:hidden}
.bar>i{display:block;height:100%;border-radius:6px;background:var(--blue);transition:width .4s ease}
.bar.ok>i{background:var(--up)}.bar.warn>i{background:var(--amber)}.bar.bad>i{background:var(--down)}
.risk-row{margin-bottom:13px}.risk-row:last-child{margin-bottom:0}
.risk-top{display:flex;align-items:baseline;gap:8px;margin-bottom:5px}
.risk-top .lab{font-size:11.5px;color:var(--muted)}
.risk-top .val{margin-left:auto;font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:12px;color:var(--text)}
.risk-sub{display:flex;justify-content:space-between;color:var(--dim);font-size:10.5px;margin-top:4px;gap:8px}
.sleeves{grid-template-columns:repeat(auto-fit,minmax(270px,1fr))}
.sleeve{border:1px solid var(--line);border-radius:12px;background:linear-gradient(180deg,rgba(18,27,38,.86),rgba(13,20,29,.86));padding:13px 14px;position:relative;overflow:hidden}
.sleeve.killed{border-color:rgba(255,93,108,.34);background:linear-gradient(180deg,rgba(45,19,24,.45),rgba(15,22,32,.95))}
.sleeve .top{display:flex;align-items:flex-start;gap:8px}
.sleeve .name{font-weight:650;font-size:14px;letter-spacing:.01em}
.sleeve .sub{color:var(--dim);font-size:11px;margin-top:1px}
.sleeve .pill{margin-left:auto}
.sleeve .pnl{font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:25px;font-weight:650;margin:10px 0 2px;letter-spacing:-.02em}
.sleeve .pnlsub{color:var(--dim);font-size:11px;margin-bottom:10px}
.sleeve .stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px;border-top:1px solid var(--line);padding-top:10px}
.sleeve .stat .sl{font-size:9.5px;letter-spacing:.09em;text-transform:uppercase;color:var(--dim)}
.sleeve .stat .sv{font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:12.5px;margin-top:1px;white-space:nowrap}
.table-wrap{overflow-x:auto}
.funnel{display:flex;gap:7px;flex-wrap:wrap;align-items:center}
.fchip{border:1px solid var(--line);background:rgba(18,27,38,.72);border-radius:9px;padding:5px 10px;min-width:74px}
.fchip .fl{font-size:9px;letter-spacing:.09em;text-transform:uppercase;color:var(--dim)}
.fchip .fv{font-family:var(--mono);font-variant-numeric:tabular-nums;font-size:15px;margin-top:1px}
.farrow{color:var(--dim);font-size:11px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{padding:8px 12px;text-align:right;white-space:nowrap}
th{font-size:10px;color:var(--muted);text-transform:uppercase;letter-spacing:.08em;font-weight:600;border-bottom:1px solid var(--line);background:rgba(10,16,23,.35)}
td{border-top:1px solid rgba(28,40,54,.62);font-family:var(--mono);font-variant-numeric:tabular-nums}
tbody tr:hover td{background:rgba(77,163,255,.045)}
td.l,th.l{text-align:left}
td.wrap{white-space:normal;max-width:300px;overflow:hidden;text-overflow:ellipsis}
.sig{display:inline-flex;align-items:center;gap:4px;padding:2px 7px;border-radius:6px;font-family:var(--mono);font-size:10.5px;font-weight:700;letter-spacing:.04em;border:1px solid transparent}
.sig.long{color:#8ff0bd;background:rgba(47,208,122,.1);border-color:rgba(47,208,122,.24)}
.sig.short{color:#ff9aa4;background:rgba(255,93,108,.1);border-color:rgba(255,93,108,.24)}
.sig.flat{color:var(--dim);background:rgba(129,145,165,.08);border-color:rgba(129,145,165,.16)}
.sig.skip{color:#ffd489;background:rgba(245,185,66,.1);border-color:rgba(245,185,66,.2)}
.dot-sm{display:inline-block;width:6px;height:6px;border-radius:50%;margin-right:5px;vertical-align:middle}
.dot-sm.up{background:var(--up)}.dot-sm.down{background:var(--down)}.dot-sm.mixed{background:var(--dim)}
.empty{padding:18px 14px;text-align:center;color:var(--dim);font-size:12px}
.note{color:var(--dim);font-size:11px;line-height:1.55;margin-top:10px}
.offline{display:none;background:rgba(255,93,108,.12);border:1px solid rgba(255,93,108,.32);color:#ffb3bb;border-radius:10px;padding:8px 12px;margin-bottom:12px;font-size:12px}
.offline.show{display:block}
footer{max-width:1440px;margin:0 auto;padding:0 22px 26px;color:var(--dim);font-size:11px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
@media(max-width:680px){
  .hwrap{padding:10px 14px;gap:9px}.hmeta{font-size:10.5px;gap:7px}
  main{padding:14px 14px 32px}.kpi .v{font-size:18px}
  .sleeve .stats{grid-template-columns:repeat(2,1fr)}
  footer{padding:0 14px 20px}
}
</style></head><body>
<header>
  <div class="hwrap">
    <div class="brand"><span class="dot" id="dot"></span> chalaDesk <span class="badge live" id="env">-</span></div>
    <span class="badge ok" id="engine">engine</span>
    <span class="badge neutral" id="gatepill">model</span>
    <div class="spacer"></div>
    <div class="hmeta">
      <span>updated <b id="updated">-</b></span>
      <span>next 4h bar <b id="nextbar">-</b></span>
      <span id="age">-</span>
    </div>
  </div>
</header>
<main>
  <div class="offline" id="offline"></div>
  <div class="grid kpis" id="kpis">
    <div class="kpi"><div class="k">Equity</div><div class="v" id="k-equity">-</div><div class="s" id="k-equity-s">-</div></div>
    <div class="kpi"><div class="k">Net PnL</div><div class="v" id="k-pnl">-</div><div class="s" id="k-pnl-s">-</div></div>
    <div class="kpi"><div class="k">Balance</div><div class="v" id="k-bal">-</div><div class="s" id="k-bal-s">-</div></div>
    <div class="kpi"><div class="k">Unrealized</div><div class="v" id="k-upnl">-</div><div class="s" id="k-upnl-s">-</div></div>
    <div class="kpi"><div class="k">Drawdown</div><div class="v" id="k-dd">-</div><div class="s" id="k-dd-s">-</div></div>
    <div class="kpi"><div class="k">Win rate</div><div class="v" id="k-wr">-</div><div class="s" id="k-wr-s">-</div></div>
    <div class="kpi"><div class="k">Profit factor</div><div class="v" id="k-pf">-</div><div class="s" id="k-pf-s">-</div></div>
    <div class="kpi"><div class="k">Open positions</div><div class="v" id="k-open">-</div><div class="s" id="k-open-s">-</div></div>
  </div>

  <div class="grid two" style="margin-bottom:14px">
    <section class="card">
      <div class="card-head"><h2>Equity curve</h2><div class="right"><span id="curve-meta"></span></div></div>
      <div class="chart-wrap"><svg id="spark" viewBox="0 0 800 205" preserveAspectRatio="none"></svg></div>
      <div class="chart-legend"><span class="lg"><i></i> equity</span><span class="lg dash"><i></i> start <span class="mono" id="lg-start"></span></span><span class="lg dash"><i style="border-color:var(--amber)"></i> peak</span></div>
      <div class="chart-range"><span id="range-a">-</span><span id="range-b">-</span></div>
    </section>
    <section class="card">
      <div class="card-head"><h2>Model gate</h2><div class="right" id="gate-meta"></div></div>
      <div class="card-body" id="gate-body"></div>
    </section>
  </div>

  <section class="card" style="margin-bottom:14px">
    <div class="card-head"><h2>Strategy sleeves</h2><div class="right"><span>each sleeve max 1 open · kill switch protects the book</span></div></div>
    <div class="card-body"><div class="grid sleeves" id="sleeves"></div></div>
  </section>

  <section class="card" style="margin-bottom:14px">
    <div class="card-head"><h2>Open positions</h2><div class="right" id="pos-meta"></div></div>
    <div class="table-wrap"><table>
      <thead><tr><th class="l">Strategy</th><th class="l">Symbol</th><th class="l">Side</th><th>Qty</th><th>Entry</th><th>Mark</th><th>uPnL</th><th>R</th><th>Stop</th><th>Take</th><th>Age</th></tr></thead>
      <tbody id="pos"></tbody>
    </table></div>
  </section>

  <section class="card" style="margin-bottom:14px">
    <div class="card-head"><h2>LLM auto-scan · 6-role sleeve</h2><div class="right" id="llm-meta"></div></div>
    <div class="card-body" style="padding-bottom:6px">
      <div class="funnel" id="llm-funnel"></div>
      <div class="note" id="llm-note" style="margin-top:9px"></div>
      <div class="note" style="margin-top:6px">The <b>llm6role1h</b>, <b>llm6role30m</b> and <b>llm6role15m</b> sleeves each use this same auto-scan and each has its own one-position cap. <b>squeeze8h</b> scans the top 60 liquid coins on 8h bars; <b>swing1d</b> on 1d bars; <b>hammer1d</b> and <b>rsi4h</b> scan the top 60 on 1d and 4h bars.</div>
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th class="l">Rank</th><th class="l">Symbol</th><th>Price</th><th>1h move</th><th>24h</th><th>Vol z</th><th>ATR</th><th>Score</th><th class="l">Stage</th></tr></thead>
      <tbody id="llm-cand"></tbody>
    </table></div>
  </section>

  <div class="grid two-rev" style="margin-bottom:14px">
    <section class="card">
      <div class="card-head"><h2>Watchlist &amp; live signals</h2><div class="right" id="mkt-meta"></div></div>
      <div class="table-wrap"><table>
        <thead><tr><th class="l">Coin</th><th>Price</th><th>24h</th><th>ATR</th><th>RSI</th><th class="l">Trend</th><th>Trend</th><th>Breakout</th><th>Meanrev</th></tr></thead>
        <tbody id="market"></tbody>
      </table></div>
      <div class="note" style="padding:0 14px 12px">Signals shown for the latest closed 4h bar. <span class="amber">ATR</span> means the rule fired but the stop sits inside normal noise, so the sleeve would skip it. The <b>llm6role1h</b> sleeve auto-scans all liquid perps (6-role LLM pipeline) and is not limited to this table.</div>
    </section>
    <section class="card">
      <div class="card-head"><h2>Risk &amp; limits</h2><div class="right">test-mode</div></div>
      <div class="card-body" id="risk"></div>
    </section>
  </div>

  <section class="card" style="margin-bottom:14px">
    <div class="card-head"><h2>Recent decisions</h2><div class="right" id="dec-meta"></div></div>
    <div class="table-wrap"><table>
      <thead><tr><th class="l">Time</th><th class="l">Sleeve</th><th class="l">Symbol</th><th class="l">Action</th><th>Conf</th><th class="l">Source</th><th>Model p</th><th class="l">Outcome</th><th class="l">Reason</th></tr></thead>
      <tbody id="dec"></tbody>
    </table></div>
  </section>

  <section class="card" style="margin-bottom:14px">
    <div class="card-head"><h2>Closed trades</h2><div class="right" id="closed-meta"></div></div>
    <div class="table-wrap"><table>
      <thead><tr><th class="l">Closed</th><th class="l">Sleeve</th><th class="l">Symbol</th><th class="l">Side</th><th>Entry → Exit</th><th>PnL</th><th>PnL %</th><th class="l">Exit</th><th>Duration</th></tr></thead>
      <tbody id="closed"></tbody>
    </table></div>
  </section>

  <section class="card" id="bots-card" style="display:none;margin-bottom:14px">
    <div class="card-head"><h2>Legacy bots</h2></div>
    <div class="table-wrap"><table>
      <thead><tr><th class="l">Bot</th><th class="l">Style</th><th class="l">TF</th><th class="l">Symbols</th><th>Risk %</th><th>Trades</th><th>PnL</th></tr></thead>
      <tbody id="bots"></tbody>
    </table></div>
  </section>
</main>
<footer>
  <span>read-only · loopback only · marks via <b id="marksrc">-</b></span>
  <span id="foot">loading…</span>
</footer>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const n2=(n,d=2)=>Number(n||0).toFixed(d);
const money=(n,d=2)=>(Number(n||0)>=0?'+$':'-$')+Math.abs(Number(n||0)).toFixed(d);
const signed=(n,d=2)=>(Number(n||0)>=0?'+':'')+Number(n||0).toFixed(d);
const pct=(n,d=1)=>signed(n,d)+'%';
const cls=n=>Number(n||0)>0?'up':Number(n||0)<0?'down':'';
const tstr=ts=>ts?new Date(ts).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',second:'2-digit'}):'-';
const tm=ts=>ts?new Date(ts).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}):'-';
const duration=(a,b)=>a&&b?Math.max(0,Math.round((b-a)/60000))+'m':'-';
let last=null, tick=null;

function spark(curve,start,equity,peak){
  const svg=$('spark'); svg.innerHTML='';
  if(!curve||curve.length<2){svg.innerHTML='<text x="20" y="110" fill="#5d6c80" font-size="13">no equity snapshots yet</text>';return;}
  const W=800,H=205,L=10,R=10,T=14,B=16;
  const xs=curve.map(p=>p.ts), es=curve.map(p=>p.equity);
  const lo=Math.min(...es,start), hi=Math.max(...es,start,peak||0);
  const pad=(hi-lo)*0.08||0.02; const y0=lo-pad, y1=hi+pad;
  const x=v=>L+((v-xs[0])/Math.max(1,xs[xs.length-1]-xs[0]))*(W-L-R);
  const y=v=>T+(1-(v-y0)/Math.max(1e-9,y1-y0))*(H-T-B);
  const ns='http://www.w3.org/2000/svg';
  const add=(tag,attrs)=>{const e=document.createElementNS(ns,tag);Object.entries(attrs||{}).forEach(([k,v])=>e.setAttribute(k,v));svg.appendChild(e);return e;};
  for(let i=0;i<=4;i++){const yy=T+i*(H-T-B)/4;add('line',{x1:L,x2:W-R,y1:yy,y2:yy,stroke:'#1c2836','stroke-width':1});}
  const defs=add('defs',{}); const g=document.createElementNS(ns,'linearGradient'); g.setAttribute('id','ag');g.setAttribute('x1',0);g.setAttribute('y1',0);g.setAttribute('x2',0);g.setAttribute('y2',1);
  [['0%','rgba(77,163,255,.28)'],['100%','rgba(77,163,255,0)']].forEach(([o,c])=>{const s=document.createElementNS(ns,'stop');s.setAttribute('offset',o);s.setAttribute('stop-color',c);g.appendChild(s);}); defs.appendChild(g);
  const line=curve.map(p=>`${x(p.ts).toFixed(1)},${y(p.equity).toFixed(1)}`).join(' ');
  const area=add('path',{d:`M ${x(xs[0]).toFixed(1)} ${y(es[0]).toFixed(1)} L ${curve.map(p=>`${x(p.ts).toFixed(1)} ${y(p.equity).toFixed(1)}`).join(' L ')} L ${x(xs[xs.length-1]).toFixed(1)} ${(H-B).toFixed(1)} L ${x(xs[0]).toFixed(1)} ${(H-B).toFixed(1)} Z`,fill:'url(#ag)'});
  add('line',{x1:L,x2:W-R,y1:y(start),y2:y(start),stroke:'#6c7c91','stroke-width':1,'stroke-dasharray':'4 4'});
  if(peak)add('line',{x1:L,x2:W-R,y1:y(peak),y2:y(peak),stroke:'rgba(245,185,66,.55)','stroke-width':1,'stroke-dasharray':'2 5'});
  add('polyline',{points:line,fill:'none',stroke:'#4da3ff','stroke-width':2.2,'stroke-linejoin':'round','stroke-linecap':'round','vector-effect':'non-scaling-stroke'});
  const lp=curve[curve.length-1];
  add('circle',{cx:x(lp.ts),cy:y(lp.equity),r:4,fill:'#4da3ff',stroke:'#0b1118','stroke-width':2});
  $('lg-start').textContent='$'+n2(start);
  $('range-a').textContent=tm(xs[0])+' · low $'+n2(Math.min(...es));
  $('range-b').textContent=tm(xs[xs.length-1])+' · high $'+n2(Math.max(...es,peak||0));
  $('curve-meta').textContent=curve.length+' snapshots · last 400';
}

function renderGate(g){
  $('gate-meta').innerHTML=g.enabled?(g.eligible?'<span class="badge ok">eligible</span>':'<span class="badge warn">shadow</span>'):'<span class="badge neutral">off</span>';
  const gp=$('gatepill');
  gp.className='badge '+(g.enabled?(g.eligible?'ok':'warn'):'neutral');
  gp.textContent=g.enabled?(g.eligible?'model: eligible':'model: shadow'):'model: off';
  if(!g.enabled){$('gate-body').innerHTML='<div class="empty">Model gate is disabled in config.</div>';return;}
  const acc=g.accuracy==null?null:g.accuracy*100;
  const accBar=acc==null?0:Math.max(0,Math.min(100,(acc/(g.min_accuracy*100||50))*100));
  const accCls=acc==null?'':acc>=(g.min_accuracy*100||50)?'ok':'warn';
  const smp=g.samples==null?0:Math.min(100,(g.samples/(g.min_samples||300))*100);
  const sh=g.shadow||{predictions:0,closed:0,open:0,accuracy:null};
  $('gate-body').innerHTML=`
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:12px">
      <span class="badge ${g.eligible?'ok':'warn'}">${g.eligible?'ELIGIBLE · veto active':'SHADOW · no veto'}</span>
      <span class="muted" style="font-size:11px">threshold p &lt; ${n2(g.threshold,2)}</span>
    </div>
    <div class="risk-row">
      <div class="risk-top"><span class="lab">Offline OOS accuracy (v2)</span><span class="val ${acc==null?'dim':accCls}">${acc==null?'—':n2(acc,1)+'%'}</span></div>
      <div class="bar ${accCls}"><i style="width:${accBar.toFixed(1)}%"></i></div>
      <div class="risk-sub"><span>needs &gt; ${n2((g.min_accuracy||0.5)*100,0)}%</span><span>${acc==null?'no metric yet':(acc>=(g.min_accuracy*100||50)?'bar met':'below bar')}</span></div>
    </div>
    <div class="risk-row">
      <div class="risk-top"><span class="lab">Evaluation samples</span><span class="val">${g.samples==null?'—':g.samples}</span></div>
      <div class="bar ${g.samples!=null&&g.samples>=(g.min_samples||300)?'ok':'warn'}"><i style="width:${smp.toFixed(1)}%"></i></div>
      <div class="risk-sub"><span>needs ≥ ${g.min_samples||300}</span><span>${g.samples==null?'no metric yet':(g.samples>=(g.min_samples||300)?'met':'not met')}</span></div>
    </div>
    <div class="risk-row">
      <div class="risk-top"><span class="lab">Live shadow predictions</span><span class="val">${sh.predictions} scored · ${sh.closed} closed</span></div>
      <div class="risk-sub"><span>${sh.open} open · ${sh.closed?'live accuracy '+n2(sh.accuracy,1)+'%':'no closed live outcomes yet'}</span><span>scores only after ATR / drift checks</span></div>
    </div>
    <div class="stats" style="display:grid;grid-template-columns:1fr 1fr;gap:8px;border-top:1px solid var(--line);padding-top:11px;margin-top:12px">
      <div><div class="muted" style="font-size:10px;letter-spacing:.08em;text-transform:uppercase">OOS AUC</div><div class="mono" style="font-size:13px">${g.auc==null?'—':n2(g.auc,3)}</div></div>
      <div><div class="muted" style="font-size:10px;letter-spacing:.08em;text-transform:uppercase">Brier</div><div class="mono" style="font-size:13px">${g.brier==null?'—':n2(g.brier,4)}</div></div>
      <div><div class="muted" style="font-size:10px;letter-spacing:.08em;text-transform:uppercase">Gated avg R</div><div class="mono" style="font-size:13px">${g.gated_avg_r==null?'—':signed(g.gated_avg_r,3)}</div></div>
      <div><div class="muted" style="font-size:10px;letter-spacing:.08em;text-transform:uppercase">Gate samples</div><div class="mono" style="font-size:13px">${g.gated_n==null?'—':g.gated_n}</div></div>
    </div>
    <div class="note">Offline OOS accuracy is the frozen walk-forward result for v2; it only changes when the model is retrained (no automatic retrain). Shadow mode scores signals and logs them without vetoing; live outcomes are tracked separately above and need many more closed samples to mean anything. It flips to veto only when OOS accuracy &gt; ${n2((g.min_accuracy||0.5)*100,0)}% with ≥ ${g.min_samples||300} samples.<br><span class="mono">${esc(g.path)}</span>${g.artifact_mtime?' · file '+new Date(g.artifact_mtime).toLocaleString():''}</div>`;
}

function renderSleeves(sleeves){
  const el=$('sleeves');
  if(!sleeves||!sleeves.length){el.innerHTML='<div class="empty">No sleeves configured.</div>';return;}
  el.innerHTML=sleeves.map(s=>{
    const killed=s.status==='KILLED';
    const pnlCls=cls(s.pnl);
    return `<div class="sleeve ${killed?'killed':''}">
      <div class="top"><div><div class="name">${esc(s.name)}</div><div class="sub">${esc(s.style)} · ${esc(s.interval||'4h')} · ${s.symbols||'—'} · ${esc(s.risk_pct)}% risk</div></div>
        <span class="badge ${killed?'bad':'ok'} pill">${killed?'KILLED':'RUNNING'}</span></div>
      <div class="pnl ${pnlCls}">${money(s.pnl)}</div>
      <div class="pnlsub">${s.trades} closed · ${s.win_pct}% win · avg R ${signed(s.avg_r||0,2)} · risk $${n2(s.risk_usd||0)} per trade</div>
      <div class="stats">
        <div class="stat"><div class="sl">Open</div><div class="sv">${s.open}/${s.max_positions||1}</div></div>
        <div class="stat"><div class="sl">Loss streak</div><div class="sv ${s.streak?'amber':''}">${s.streak}/${s.kill_streak||3}</div></div>
        <div class="stat"><div class="sl">Cum PnL</div><div class="sv ${cls(s.cum)}">${money(s.cum)}</div></div>
        <div class="stat"><div class="sl">Kill at</div><div class="sv">-$${n2(s.kill_loss||1)}</div></div>
      </div>
      ${s.open_symbols&&s.open_symbols.length?`<div class="pnlsub" style="margin:9px 0 0">holding: <span class="mono">${esc(s.open_symbols.join(', '))}</span></div>`:''}
      ${s.btc_vol_block?`<div class="pnlsub amber" style="margin:9px 0 0">BTC vol block &gt; ${n2(s.btc_vol_block,1)}%</div>`:''}
      ${killed?'<div class="pnlsub down" style="margin:9px 0 0">auto-disabled — re-enable by clearing sleeve_off meta</div>':''}
    </div>`;
  }).join('');
}

function renderRisk(r){
  const rows=[
    ['Drawdown', r.drawdown, r.max_drawdown_pct, '%', 'cap '+n2(r.max_drawdown_pct,0)+'%', r.dd_room_pct+'% room'],
    ['Daily loss', Math.max(0,-r.today_pnl), r.daily_limit_usd, '$', 'today '+money(r.today_pnl), 'room $'+n2(r.daily_room_usd)],
    ['Open positions', r.open_positions, r.max_positions, '', 'max '+r.max_positions, (r.max_positions-r.open_positions)+' free'],
    ['Portfolio risk', r.open_risk_pct, r.max_total_risk_pct, '%', 'open risk $'+n2(r.open_risk_usd), 'cap '+n2(r.max_total_risk_pct,1)+'%'],
  ];
  $('risk').innerHTML=rows.map(([lab,val,max,unit,sub,sub2])=>{
    const p=max?Math.max(0,Math.min(100,(Number(val||0)/max)*100)):0;
    const c=p>=100?'bad':p>=70?'warn':'ok';
    return `<div class="risk-row"><div class="risk-top"><span class="lab">${lab}</span><span class="val">${unit==='$'?'$'+n2(val):unit==='%'?n2(val,2)+'%':val+(max?'/'+max:'')}</span></div>
      <div class="bar ${c}"><i style="width:${p.toFixed(1)}%"></i></div>
      <div class="risk-sub"><span>${sub}</span><span>${sub2}</span></div></div>`;
  }).join('')+`<div class="note">Equity floor $${n2(r.min_equity)} · room $${n2(r.equity_room)} · max notional $${n2(r.max_notional_usd)}/trade · max leverage ${r.max_leverage}x.</div>`;
}

function renderPositions(open){
  $('pos-meta').textContent=open.length?open.length+' open · $'+n2(open.reduce((a,p)=>a+p.notional,0))+' notional':'flat';
  const el=$('pos');
  if(!open.length){el.innerHTML='<tr><td colspan="11" class="empty">No open positions — sleeves are waiting for valid setups.</td></tr>';return;}
  el.innerHTML=open.map(p=>`<tr>
    <td class="l"><span class="badge ${p.strategy==='pipeline'?'neutral':'ok'}" style="font-size:9.5px">${esc(p.strategy||p.bot)}</span></td>
    <td class="l">${esc(p.symbol)}</td><td class="l ${p.side==='long'?'up':'down'}">${esc(p.side)}</td>
    <td>${n2(p.qty,4)}</td><td>${n2(p.entry,6)}</td><td>${n2(p.mark,6)}</td>
    <td class="${cls(p.upnl)}">${money(p.upnl)}</td><td class="${cls(p.r)}">${p.r==null?'—':signed(p.r,2)+'R'}</td>
    <td>${n2(p.stop,6)}</td><td>${n2(p.take,6)}</td><td>${p.age_min==null?'—':Math.round(p.age_min)+'m'}</td></tr>`).join('');
}

function renderLlmScan(scan,last){
  scan=scan||{};
  const meta=$('llm-meta');
  if(!scan.universe){
    $('llm-funnel').innerHTML='<span class="dim">auto-scan data unavailable</span>';
    $('llm-note').textContent='';
    $('llm-cand').innerHTML='<tr><td colspan="9" class="empty">No auto-scan data yet — starts with the engine/dashboard refresh.</td></tr>';
    return;
  }
  meta.textContent=`min $${n2((scan.min_quote_volume||0)/1e6,0)}M 24h vol · 1h move ≥${scan.min_move_pct}% or vol z ≥${scan.min_volume_z} · evaluates ≤${scan.max_evaluations}`;
  const chip=(l,v)=>`<div class="fchip"><div class="fl">${l}</div><div class="fv">${v}</div></div>`;
  const ar='<span class="farrow">→</span>';
  $('llm-funnel').innerHTML=chip('Coin perps',scan.universe)+ar+chip('Liquid ≥$'+n2((scan.min_quote_volume||0)/1e6,0)+'M',scan.liquid)+ar+chip('Eligible (≤20% 24h)',scan.eligible)+ar+chip('Shortlist',scan.shortlist)+ar+chip('Evaluated',scan.evaluated)+ar+chip('→ LLM / hour',scan.llm_takes||1);
  const lastTxt=last?`Last LLM run: <b>${tstr(last.ts)}</b> · <b>${esc(last.symbol)}</b> · ${esc(last.action)} · <span class="badge ${last.outcome==='OPEN'?'ok':'warn'}" style="font-size:9.5px">${esc(last.outcome)}</span>${last.reason?' · '+esc(last.reason):''}`:'No LLM run logged yet.';
  $('llm-note').innerHTML=`Scout scans every COIN USDT perpetual (stocks/commodities/index contracts excluded). The top candidate goes to the 6-role chain; the rule sleeves are watchlist-only.<br>${lastTxt}`;
  const el=$('llm-cand');
  if(!scan.candidates||!scan.candidates.length){el.innerHTML='<tr><td colspan="9" class="empty">No candidate passed the 1h move/volume/ATR filters on the latest bar.</td></tr>';return;}
  el.innerHTML=scan.candidates.map(c=>`<tr>
    <td class="l">#${c.rank}</td><td class="l"><b>${esc(c.symbol.replace('USDT',''))}</b></td>
    <td>${n2(c.price,c.price<1?5:2)}</td><td class="${cls(c.move_pct)}">${pct(c.move_pct)}</td>
    <td class="${cls(c.change_24h)}">${pct(c.change_24h)}</td><td>${n2(c.vol_z,2)}</td>
    <td>${n2(c.atr_pct,2)}%</td><td>${n2(c.score,2)}</td>
    <td class="l">${c.selected?'<span class="badge ok" style="font-size:9.5px">→ LLM</span>':'<span class="badge neutral" style="font-size:9.5px">shortlist</span>'}</td></tr>`).join('');
}

function renderMarket(m,meta){
  $('mkt-meta').textContent=meta||'';
  const el=$('market');
  if(!m||!m.length){el.innerHTML='<tr><td colspan="9" class="empty">No watchlist data yet.</td></tr>';return;}
  const sig=(x)=>{if(!x||x.action==='flat')return '<span class="sig flat">–</span>';const sk=x.skip?' <span class="sig skip">ATR</span>':'';return `<span class="sig ${x.action}">${x.action.toUpperCase()}</span>${sk}`;};
  el.innerHTML=m.map(r=>`<tr>
    <td class="l"><b>${esc(r.symbol.replace('USDT',''))}</b></td>
    <td>${n2(r.price,r.price<1?5:2)}</td>
    <td class="${cls(r.chg24h_pct)}">${pct(r.chg24h_pct)}</td>
    <td class="${r.atr_pct>3.3?'amber':''}">${n2(r.atr_pct,2)}%</td>
    <td>${n2(r.rsi14,1)}</td>
    <td class="l"><span class="dot-sm ${r.trend}"></span>${r.trend}</td>
    <td>${sig(r.signals.trend)}</td><td>${sig(r.signals.breakout)}</td><td>${sig(r.signals.meanrev)}</td></tr>`).join('');
}

function renderDecisions(dec){
  $('dec-meta').textContent=dec.length?('last '+dec.length):'';
  const el=$('dec');
  if(!dec.length){el.innerHTML='<tr><td colspan="9" class="empty">No decisions logged yet.</td></tr>';return;}
  el.innerHTML=dec.map(d=>{
    const act=d.action==='long'?'up':d.action==='short'?'down':'dim';
    const oc=d.outcome==='OPEN'?'ok':(d.outcome==='model_flat'||d.outcome==='flat'?'neutral':'warn');
    return `<tr>
      <td class="l">${tstr(d.ts)}</td><td class="l">${esc(d.sleeve||d.bot)}</td><td class="l">${esc(d.symbol)}</td>
      <td class="l ${act}">${esc(d.action||'flat')}</td><td>${d.confidence==null?'—':n2(d.confidence,2)}</td>
      <td class="l">${esc(d.source||'')}</td><td>${d.model_p==null?'—':n2(d.model_p,3)}</td>
      <td class="l"><span class="badge ${oc}" style="font-size:9.5px">${esc(d.outcome)}</span></td>
      <td class="l wrap dim" title="${esc(d.reason||'')}">${esc(d.reason||'—')}</td></tr>`;
  }).join('');
}

function renderClosed(c){
  $('closed-meta').textContent=c.length?('last '+c.length):'';
  const el=$('closed');
  if(!c.length){el.innerHTML='<tr><td colspan="9" class="empty">No closed trades yet.</td></tr>';return;}
  el.innerHTML=c.map(t=>`<tr>
    <td class="l">${tm(t.closed_at)}</td><td class="l">${esc(t.strategy||t.bot)}</td><td class="l">${esc(t.symbol)}</td>
    <td class="l ${t.side==='long'?'up':'down'}">${esc(t.side)}</td>
    <td>${n2(t.entry,t.entry<1?5:2)} → ${n2(t.exit,t.exit<1?5:2)}</td>
    <td class="${cls(t.pnl)}">${money(t.pnl)}</td><td class="${cls(t.pnl_pct)}">${pct(t.pnl_pct)}</td>
    <td class="l">${esc(t.exit_reason||'')}</td><td>${duration(t.opened_at,t.closed_at)}</td></tr>`).join('');
}

function renderBots(bots){
  const card=$('bots-card'); if(!bots||!bots.length){card.style.display='none';return;}
  card.style.display=''; $('bots').innerHTML=bots.map(b=>`<tr><td class="l">${esc(b.name)}</td><td class="l">${esc(b.style)}</td><td class="l">${esc(b.interval)}</td><td class="l">${esc(b.symbols.join(', '))}</td><td>${b.risk_pct}</td><td>${b.trades}</td><td class="${cls(b.pnl)}">${money(b.pnl)}</td></tr>`).join('');
}

function paint(s){
  last=s;
  const env=$('env'); env.textContent=s.environment||'paper'; env.className='badge '+(s.environment||'paper');
  const eng=s.engine||{};
  const ep=$('engine');
  if(eng.running&&!eng.stale){ep.className='badge ok';ep.textContent='engine: running';}
  else if(eng.running&&eng.stale){ep.className='badge warn';ep.textContent='engine: stale';}
  else{ep.className='badge bad';ep.textContent='engine: stopped';}
  $('dot').style.background=eng.running&&!eng.stale?'var(--up)':(eng.running?'var(--amber)':'var(--down)');
  $('updated').textContent=tstr(s.now)+' local';
  const nb=s.next_bar_ts;
  if(nb){$('nextbar').textContent=tm(nb)+' ('+Math.max(0,Math.ceil((nb-Date.now())/60000))+'m)';}else{$('nextbar').textContent='—';}
  $('age').textContent='';
  $('k-equity').textContent='$'+n2(s.equity,4);
  $('k-equity-s').textContent='peak $'+n2(s.peak,2)+' · start $'+n2(s.start,4);
  $('k-pnl').textContent=money(s.equity-s.start); $('k-pnl').className='v '+cls(s.equity-s.start);
  $('k-pnl-s').textContent=pct(s.pnl_pct)+' since start';
  $('k-bal').textContent='$'+n2(s.balance,4);
  $('k-bal-s').textContent='wallet balance';
  $('k-upnl').textContent=money(s.unrealized); $('k-upnl').className='v '+cls(s.unrealized);
  $('k-upnl-s').textContent=s.open.length+' open position'+(s.open.length===1?'':'s');
  $('k-dd').textContent=n2(s.drawdown,2)+'%'; $('k-dd').className='v '+(s.drawdown>10?'down':'');
  $('k-dd-s').textContent='cap '+n2(s.risk.max_drawdown_pct,0)+'% · '+n2(s.risk.dd_room_pct,1)+'% room';
  $('k-wr').textContent=n2(s.stats.win_rate,1)+'%';
  $('k-wr-s').textContent=s.stats.wins+'W / '+s.stats.losses+'L';
  $('k-pf').textContent=s.stats.profit_factor==null?'—':n2(s.stats.profit_factor,2);
  $('k-pf-s').textContent='gross win / gross loss';
  $('k-open').textContent=s.open.length+' / '+s.risk.max_positions;
  $('k-open-s').textContent='$'+n2(s.open.reduce((a,p)=>a+p.notional,0),2)+' notional';
  $('curve-meta').textContent=s.curve.length+' snapshots';
  spark(s.curve,s.start,s.equity,s.peak);
  renderGate(s.gate); renderSleeves(s.sleeves); renderRisk(s.risk); renderPositions(s.open);
  renderLlmScan(s.llm_scan,s.llm_last);
  renderMarket(s.market,s.market_meta); renderDecisions(s.decisions); renderClosed(s.closed); renderBots(s.bots);
  $('marksrc').textContent=s.mark_source||'—';
  $('foot').textContent='auto-refresh 5s · data '+s.environment+' ledger'+(s.market_updated?' · watchlist '+tstr(s.market_updated):'');
  $('offline').classList.remove('show');
}
async function refresh(){
  if(window.__busy) return;
  window.__busy=true;
  try{const r=await fetch('/api/state',{cache:'no-store'}); if(!r.ok) throw new Error('HTTP '+r.status); paint(await r.json());}
  catch(e){const o=$('offline');o.classList.add('show');o.textContent='Desk offline or ledger temporarily locked — retrying… ('+e.message+')';}
  finally{window.__busy=false;}
}
refresh(); setInterval(refresh,5000);
setInterval(()=>{if(last&&last.next_bar_ts){$('nextbar').textContent=tm(last.next_bar_ts)+' ('+Math.max(0,Math.ceil((last.next_bar_ts-Date.now())/60000))+'m)';}},1000);
</script></body></html>
"""


def _engine_status(last_cycle_ts: int | None = None) -> dict:
    """Best-effort engine liveness without touching the engine lock."""
    lock = RUNTIME / "desk.lock"
    running = False
    pid = None
    if lock.exists():
        try:
            txt = lock.read_text(encoding="utf-8").strip()
            if txt:
                pid = int(txt)
                try:
                    os.kill(pid, 0)
                    running = True
                except OSError:
                    running = False
        except PermissionError:
            # Windows refuses a read while the engine holds its byte lock.
            running = True
        except (OSError, ValueError):
            running = False
    stale = bool(running and last_cycle_ts and now_ms() - last_cycle_ts > 10 * 60_000)
    return {"running": running, "stale": stale, "pid": pid, "last_cycle_ts": last_cycle_ts}


def _llm_scan(cfg: dict, ex: BinanceFutures) -> dict:
    """Current auto-scan funnel for the six-role LLM sleeve (read-only)."""
    pcfg = cfg.get("pipeline", {})
    scout = Scout(ex, pcfg)
    universe = set(scout.universe or set())
    try:
        tickers = ex.all_24h_tickers()
    except Exception:
        tickers = []
    rows: list[tuple[str, float, float]] = []
    liquid_count = 0
    for t in tickers:
        sym = t.get("symbol", "")
        if sym not in universe:
            continue
        try:
            qv = float(t.get("quoteVolume", 0) or 0)
            chg = float(t.get("priceChangePercent", 0) or 0)
        except (TypeError, ValueError):
            continue
        if qv < scout.min_quote_volume:
            continue
        liquid_count += 1
        if scout.max_change_24h and abs(chg) > scout.max_change_24h:
            continue
        rows.append((sym, chg, qv))
    by_move = sorted(rows, key=lambda r: abs(r[1]), reverse=True)
    by_volume = sorted(rows, key=lambda r: r[2], reverse=True)
    picked: list[str] = []
    for r in by_move[: scout.shortlist] + by_volume[: scout.universe_top_volume]:
        if r[0] not in picked:
            picked.append(r[0])
    candidates = []
    try:
        for idx, c in enumerate(scout.scan(exclude=set(), cooldown={}, now=now_ms())):
            candidates.append(
                {
                    "rank": idx + 1,
                    "symbol": c.symbol,
                    "price": c.price,
                    "move_pct": c.move_pct,
                    "change_24h": c.change_24h,
                    "vol_z": c.vol_z,
                    "atr_pct": c.atr_pct,
                    "quote_volume": c.quote_volume,
                    "score": c.score,
                    "selected": idx == 0,
                }
            )
    except Exception:
        candidates = []
    return {
        "universe": len(universe),
        "with_tickers": sum(1 for t in tickers if t.get("symbol") in universe),
        "liquid": liquid_count,
        "eligible": len(rows),
        "shortlist": len(picked),
        "evaluated": min(len(picked), scout.max_evaluations),
        "candidates": candidates,
        "llm_takes": next(
            (int(s.get("max_candidates", 1)) for s in (pcfg.get("rule_sleeves") or []) if s.get("style") == "llm6"),
            1,
        ),
        "min_quote_volume": scout.min_quote_volume,
        "min_move_pct": scout.min_move_pct,
        "min_volume_z": scout.min_volume_z,
        "max_evaluations": scout.max_evaluations,
    }


def _market_rows(cfg: dict, ex: BinanceFutures) -> tuple[list[dict], str]:
    pipe = cfg.get("pipeline", {})
    symbols: list[str] = []
    interval = "4h"
    for s in pipe.get("rule_sleeves") or []:
        interval = s.get("interval", interval)
        for sym in s.get("symbols", []):
            if sym not in symbols:
                symbols.append(sym)
    if not symbols:
        symbols = list(pipe.get("rule_symbols") or [])
    rows: list[dict] = []
    for sym in symbols[:16]:
        try:
            cs = ex.closed_klines(sym, interval, 250)
            if len(cs) < 60:
                continue
            book = ex.book_ticker(sym)
            snap = build_snapshot(cs, symbol=sym, interval=interval, style="trend", book=book, funding_bps=0.0, position="flat")
            atr = float(snap.get("atr_pct") or 0.0)
            sigs = {}
            for style in ("trend", "breakout", "meanrev"):
                d = rule_decision(snap, style)
                sigs[style] = {
                    "action": d.action,
                    "stop": round(d.stop_pct, 2),
                    "take": round(d.take_pct, 2),
                    "skip": bool(d.action != "flat" and d.stop_pct < 0.9 * atr),
                }
            e9, e21, e50 = snap.get("ema9"), snap.get("ema21"), snap.get("ema50")
            trend = "up" if e9 and e21 and e50 and e9 > e21 > e50 else ("down" if e9 and e21 and e50 and e9 < e21 < e50 else "mixed")
            rows.append(
                {
                    "symbol": sym,
                    "price": float(snap.get("price") or 0.0),
                    "chg24h_pct": float(snap.get("chg24h_pct") or 0.0),
                    "atr_pct": round(atr, 2),
                    "rsi14": round(float(snap.get("rsi14") or 0.0), 1),
                    "trend": trend,
                    "signals": sigs,
                    "spread_bps": round(float((book or {}).get("spread_bps") or 0.0), 1),
                }
            )
        except Exception:
            continue
    return rows, interval


def _state(
    cfg: dict,
    ledger: Ledger,
    marks: dict[str, float],
    mark_source: str,
    environment: str = "paper",
    market: list[dict] | None = None,
    market_interval: str = "4h",
    market_updated: int | None = None,
    engine: dict | None = None,
    next_bar_ts: int | None = None,
    llm_scan: dict | None = None,
) -> dict:
    now = now_ms()
    # Live/testnet ledgers record their own start balance (actual wallet at start);
    # the paper ledger falls back to the configured account start.
    start = ledger.get_float("start_balance", float(cfg["account"]["start_balance"]))
    balance = ledger.get_float("balance", start)
    stats = ledger.stats()
    open_rows = []
    unreal = 0.0
    open_risk = 0.0
    for t in ledger.open_trades():
        mark = marks.get(t["symbol"]) or float(t["entry"])
        direction = 1 if t["side"] == "long" else -1
        upnl = (mark - float(t["entry"])) * float(t["qty"]) * direction
        risk = float(t["qty"]) * abs(float(t["entry"]) - float(t["stop"]))
        unreal += upnl
        open_risk += risk
        opened = int(t["opened_at"] or now)
        open_rows.append(
            {
                "bot": t["bot"],
                "strategy": t["strategy"] or t["bot"],
                "symbol": t["symbol"],
                "side": t["side"],
                "qty": float(t["qty"]),
                "entry": float(t["entry"]),
                "mark": mark,
                "upnl": round(upnl, 4),
                "r": round(upnl / risk, 2) if risk > 0 else None,
                "leverage": int(t["leverage"]),
                "notional": float(t["notional"] or 0.0),
                "stop": float(t["stop"]),
                "take": float(t["take"]),
                "age_min": round((now - opened) / 60_000, 1),
            }
        )

    curve = [{"ts": p["ts"], "equity": p["equity"]} for p in ledger.equity_curve(400)]
    peak = max([p["equity"] for p in curve] + [balance + unreal, ledger.peak_equity()])
    equity = balance + unreal
    per_bot = {b["bot"]: b for b in stats["per_bot"]}
    bots = []
    for b in cfg.get("bots", []):
        if not b.get("enabled", True):
            continue
        bs = per_bot.get(b["name"], {})
        bots.append(
            {
                "name": b["name"],
                "style": b["style"],
                "interval": b["interval"],
                "symbols": b["symbols"],
                "risk_pct": b["risk_pct"],
                "trades": bs.get("n", 0),
                "pnl": round(float(bs.get("pnl", 0.0)), 4),
            }
        )

    pipe = cfg.get("pipeline", {})
    if pipe.get("enabled") and pipe.get("mode") != "tournament":
        ps = per_bot.get("pipeline", {})
        bots.append(
            {
                "name": "pipeline",
                "style": "6-role",
                "interval": "1h",
                "symbols": ["auto-scan"],
                "risk_pct": pipe.get("risk_pct", 0.75),
                "trades": ps.get("n", 0),
                "pnl": round(float(ps.get("pnl", 0.0)), 4),
            }
        )

    decisions = []
    for d in ledger.recent_decisions(18):
        raw = {}
        try:
            raw = json.loads(d["raw"] or "{}")
        except ValueError:
            raw = {}
        model = raw.get("model") if isinstance(raw.get("model"), dict) else {}
        decisions.append(
            {
                "ts": d["ts"],
                "bot": d["bot"],
                "sleeve": raw.get("sleeve"),
                "symbol": d["symbol"],
                "action": d["action"] or "flat",
                "confidence": d["confidence"],
                "source": d["source"],
                "model_p": model.get("probability"),
                "outcome": "OPEN" if d["accepted"] else (d["reject_reason"] or "skip"),
                "reason": d["reason"] or "",
            }
        )

    # tournament sleeves: per-strategy PnL, kill-switch state, model gate
    per_strategy = {}
    for r in ledger.conn.execute(
        "SELECT strategy, COUNT(*) n, SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END) wins, SUM(pnl) pnl, "
        "COALESCE(AVG(CASE WHEN qty*ABS(entry-COALESCE(initial_stop,stop))>0 "
        "THEN pnl/(qty*ABS(entry-COALESCE(initial_stop,stop))) END),0) avg_r "
        "FROM trades WHERE closed_at IS NOT NULL AND strategy IS NOT NULL GROUP BY strategy"
    ).fetchall():
        per_strategy[r["strategy"]] = {
            "n": int(r["n"]),
            "wins": int(r["wins"]),
            "pnl": float(r["pnl"] or 0),
            "avg_r": float(r["avg_r"] or 0),
        }
    open_by_strategy: dict[str, list[str]] = {}
    for o in open_rows:
        open_by_strategy.setdefault(o["strategy"] or o["bot"], []).append(o["symbol"])
    sleeves = []
    risk_cfg = cfg.get("risk", {})
    for s in pipe.get("rule_sleeves", []):
        if not s.get("enabled", True):
            continue
        name = s.get("name", "sleeve")
        ps = per_strategy.get(name, {})
        n = ps.get("n", 0)
        sleeves.append(
            {
                "name": name,
                "style": s.get("style", "trend"),
                "interval": s.get("interval", "4h"),
                "symbols": "auto-scan" if s.get("style") in ("llm6", "squeeze", "swing", "hammer", "rsi_bottom") else len(s.get("symbols", [])),
                "risk_pct": s.get("risk_pct", pipe.get("risk_pct", 1.0)),
                "max_positions": int(s.get("max_positions", 1)),
                "btc_vol_block": float(s.get("btc_vol_block", 0.0) or 0.0),
                "kill_streak": int(pipe.get("sleeve_kill_streak", 3)),
                "kill_loss": float(pipe.get("sleeve_kill_loss_usd", 1.0)),
                "status": "KILLED" if ledger.get_meta(f"sleeve_off:{name}") == "1" else "RUNNING",
                "open": len(open_by_strategy.get(name, [])),
                "open_symbols": open_by_strategy.get(name, []),
                "streak": int(ledger.get_float(f"sleeve_streak:{name}", 0.0)),
                "cum": round(ledger.get_float(f"sleeve_pnl:{name}", 0.0), 4),
                "trades": n,
                "win_pct": round(ps.get("wins", 0) / n * 100, 1) if n else 0,
                "pnl": round(ps.get("pnl", 0.0), 4),
                "avg_r": round(ps.get("avg_r", 0.0), 3),
                "risk_usd": round(equity * float(s.get("risk_pct", pipe.get("risk_pct", 1.0))) / 100.0, 2),
            }
        )

    mg = pipe.get("model_gate") or {}
    gate = {
        "enabled": bool(mg.get("enabled")),
        "path": mg.get("path", "-"),
        "eligible": False,
        "threshold": float(mg.get("min_probability", 0.4)),
        "accuracy": None,
        "samples": None,
        "min_accuracy": float(mg.get("min_accuracy", 0.5)),
        "min_samples": int(mg.get("min_samples", 300)),
        "auc": None,
        "brier": None,
        "gated_avg_r": None,
        "gated_n": None,
        "eval_n": None,
    }
    if mg.get("enabled"):
        try:
            tg = TrainedGate(
                str(mg.get("path", "runtime/signal_model_v2.json")),
                min_probability=float(mg.get("min_probability", 0.4)),
                min_accuracy=float(mg.get("min_accuracy", 0.5)),
                min_samples=int(mg.get("min_samples", 300)),
            )
            gate.update(
                accuracy=tg.accuracy,
                samples=tg.samples,
                eligible=tg.eligible,
                threshold=tg.threshold,
            )
            try:
                metrics = json.loads(Path(str(mg.get("path")).replace(".json", "_metrics.json")).read_text(encoding="utf-8"))
                gate.update(
                    auc=metrics.get("auc"),
                    brier=metrics.get("brier"),
                    gated_avg_r=metrics.get("gated_avg_r"),
                    gated_n=metrics.get("gated_n"),
                    eval_n=metrics.get("n"),
                )
            except (OSError, ValueError):
                pass
        except Exception:
            pass

    # Live shadow tracker: every model-gate score is logged in decisions.raw;
    # match accepted ones to their trade to measure live accuracy separately from
    # the frozen offline walk-forward metric.
    shadow = {"predictions": 0, "closed": 0, "wins": 0, "open": 0, "accuracy": None}
    seen_trades: set[int] = set()
    for d in ledger.conn.execute(
        "SELECT ts, symbol, raw FROM decisions WHERE raw LIKE '%\"model\"%' ORDER BY id DESC LIMIT 500"
    ).fetchall():
        try:
            raw = json.loads(d["raw"] or "{}")
        except ValueError:
            continue
        m = raw.get("model") if isinstance(raw.get("model"), dict) else {}
        if m.get("probability") is None:
            continue
        shadow["predictions"] += 1
        tr = ledger.conn.execute(
            "SELECT id, pnl, closed_at FROM trades WHERE symbol=? AND opened_at BETWEEN ? AND ? ORDER BY ABS(opened_at-?) LIMIT 1",
            (d["symbol"], d["ts"] - 60_000, d["ts"] + 600_000, d["ts"]),
        ).fetchone()
        if tr is None or tr["id"] in seen_trades:
            continue
        seen_trades.add(tr["id"])
        if tr["closed_at"] is None:
            shadow["open"] += 1
        else:
            shadow["closed"] += 1
            if float(tr["pnl"] or 0) > 0:
                shadow["wins"] += 1
    if shadow["closed"]:
        shadow["accuracy"] = round(shadow["wins"] / shadow["closed"] * 100.0, 1)
    gate["shadow"] = shadow
    try:
        gate["artifact_mtime"] = int(Path(str(mg.get("path"))).stat().st_mtime * 1000) if mg.get("enabled") else None
    except OSError:
        gate["artifact_mtime"] = None

    closed = []
    for t in ledger.conn.execute(
        "SELECT symbol, side, strategy, bot, pnl, exit_reason, opened_at, closed_at, entry, exit_price, notional "
        "FROM trades WHERE closed_at IS NOT NULL ORDER BY closed_at DESC LIMIT 14"
    ).fetchall():
        closed.append(
            {
                "symbol": t["symbol"],
                "side": t["side"],
                "strategy": t["strategy"] or t["bot"],
                "pnl": float(t["pnl"] or 0.0),
                "exit_reason": t["exit_reason"],
                "opened_at": t["opened_at"],
                "closed_at": t["closed_at"],
                "entry": float(t["entry"]),
                "exit": float(t["exit_price"] or 0.0),
                "pnl_pct": (float(t["pnl"] or 0.0) / float(t["notional"]) * 100.0) if t["notional"] else 0.0,
            }
        )

    # risk state
    today_start = now - (now % 86_400_000)
    today_pnl = ledger.realized_pnl_between(today_start, now)
    day_ref = max(1e-9, equity - today_pnl)
    daily_limit = day_ref * float(risk_cfg.get("daily_loss_limit_pct", 5.0)) / 100.0
    max_dd = float(risk_cfg.get("max_drawdown_pct", 30.0))
    drawdown = round((peak - equity) / peak * 100.0, 2) if peak else 0.0
    min_equity = float(risk_cfg.get("min_equity", 10.0))
    max_positions = int(risk_cfg.get("max_positions", 2))
    risk_state = {
        "max_drawdown_pct": max_dd,
        "drawdown": drawdown,
        "dd_room_pct": round(max(0.0, max_dd - drawdown), 2),
        "min_equity": min_equity,
        "equity_room": round(max(0.0, equity - min_equity), 2),
        "daily_loss_limit_pct": float(risk_cfg.get("daily_loss_limit_pct", 5.0)),
        "today_pnl": round(today_pnl, 4),
        "daily_limit_usd": round(daily_limit, 2),
        "daily_room_usd": round(max(0.0, daily_limit + today_pnl), 2),
        "max_positions": max_positions,
        "open_positions": len(open_rows),
        "max_total_risk_pct": float(risk_cfg.get("max_total_risk_pct", 3.0)),
        "open_risk_usd": round(open_risk, 4),
        "open_risk_pct": round(open_risk / equity * 100.0, 2) if equity else 0.0,
        "max_notional_usd": float(risk_cfg.get("max_notional_usd", 6.0)),
        "max_leverage": int(risk_cfg.get("max_leverage", 3)),
    }

    fees = 0.0
    try:
        row = ledger.conn.execute(
            "SELECT COALESCE(SUM(entry_fee+COALESCE(exit_fee,0)+funding),0) f FROM trades WHERE closed_at IS NOT NULL"
        ).fetchone()
        fees = float(row["f"] or 0.0)
    except Exception:
        pass

    if engine is None:
        engine = _engine_status(curve[-1]["ts"] if curve else None)
    if next_bar_ts is None:
        step = interval_ms(market_interval or "4h")
        next_bar_ts = (now // step + 1) * step

    pnl = equity - start
    return {
        "now": now,
        "environment": environment,
        "start": start,
        "balance": balance,
        "equity": equity,
        "unrealized": round(unreal, 4),
        "pnl": round(pnl, 4),
        "pnl_pct": round(pnl / start * 100.0, 2) if start else 0.0,
        "peak": round(peak, 4),
        "drawdown": drawdown,
        "open": open_rows,
        "sleeves": sleeves,
        "gate": gate,
        "risk": risk_state,
        "engine": engine,
        "next_bar_ts": next_bar_ts,
        "llm_scan": llm_scan or {},
        "llm_last": next((d for d in decisions if (d.get("sleeve") or "").startswith("llm6")), None),
        "market": market or [],
        "market_meta": f"{len(market or [])} coins · {market_interval}" + (f" · {time.strftime('%H:%M:%S', time.localtime(market_updated / 1000))}" if market_updated else ""),
        "market_updated": market_updated,
        "closed": closed,
        "decisions": decisions,
        "bots": bots,
        "curve": curve,
        "stats": {
            "trades": stats["trades"],
            "wins": stats["wins"],
            "losses": stats["losses"],
            "win_rate": stats["win_rate"],
            "pnl": stats["pnl"],
            "profit_factor": stats["profit_factor"],
            "avg_win": stats.get("avg_win"),
            "avg_loss": stats.get("avg_loss"),
            "fees": round(fees, 4),
        },
        "mark_source": mark_source,
    }


def serve(cfg: dict, db_path=None, port: int = 8787, host: str = "127.0.0.1", environment: str | None = None) -> None:
    ex = BinanceFutures()
    if environment is None:
        s = str(db_path or "desk.db")
        environment = "live" if "trade_live" in s else ("testnet" if "trade_testnet" in s else "paper")
    cache: dict = {"ts": 0.0, "marks": {}, "source": "n/a"}
    mkt_cache: dict = {"ts": 0.0, "rows": [], "interval": "4h", "busy": False}
    llm_cache: dict = {"ts": 0.0, "data": {}, "busy": False}
    lock = threading.Lock()

    def _refresh_market() -> None:
        try:
            rows, interval = _market_rows(cfg, ex)
        except Exception:
            rows, interval = [], "4h"
        with lock:
            mkt_cache.update(ts=time.time(), rows=rows, interval=interval, busy=False)

    def _refresh_llm_scan() -> None:
        try:
            data = _llm_scan(cfg, ex)
        except Exception:
            data = {}
        with lock:
            llm_cache.update(ts=time.time(), data=data, busy=False)

    def live_marks() -> tuple[dict[str, float], str]:
        with lock:
            if time.time() - cache["ts"] < 5:
                return cache["marks"], cache["source"]
            marks: dict[str, float] = {}
            source = "live"
            probe = Ledger(db_path)
            symbols = {t["symbol"] for t in probe.open_trades()}
            probe.close()
            for sym in symbols:
                try:
                    marks[sym] = ex.mark_price(sym)["mark"]
                except Exception:
                    source = "partial"
            cache.update(ts=time.time(), marks=marks, source=source)
            return marks, source

    def live_market() -> tuple[list[dict], str, int]:
        with lock:
            fresh = time.time() - mkt_cache["ts"] < 45 and mkt_cache["rows"]
            if fresh:
                return mkt_cache["rows"], mkt_cache["interval"], int(mkt_cache["ts"] * 1000)
            # Watchlist needs 7 x (klines + book); fetch in the background so the
            # page/API never blocks on it. The panel fills on the next refresh.
            if not mkt_cache["busy"]:
                mkt_cache["busy"] = True
                threading.Thread(target=_refresh_market, daemon=True).start()
            return mkt_cache["rows"], mkt_cache["interval"], (int(mkt_cache["ts"] * 1000) if mkt_cache["ts"] else 0)

    def live_llm_scan() -> dict:
        with lock:
            fresh = time.time() - llm_cache["ts"] < 60 and llm_cache["data"]
            if fresh:
                return llm_cache["data"]
            # The scout evaluates ~30 symbols (3 REST calls each); keep the API
            # responsive by refreshing in the background and serving last data.
            if not llm_cache["busy"]:
                llm_cache["busy"] = True
                threading.Thread(target=_refresh_llm_scan, daemon=True).start()
            return llm_cache["data"]

    class Handler(BaseHTTPRequestHandler):
        server_version = "chalaDesk/0.2"

        def log_message(self, fmt, *args):  # keep the console quiet
            return

        def _send(self, code: int, body: bytes, content_type: str) -> bool:
            """Write a response; quietly drop it if the browser already left."""
            try:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return True
            except (ConnectionError, OSError):
                return False

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/":
                self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/healthz":
                self._send(200, b"ok", "text/plain")
                return
            if path == "/api/state":
                try:
                    marks, source = live_marks()
                    rows, interval, mkt_ts = live_market()
                    llm_scan = live_llm_scan()
                    ledger = Ledger(db_path)
                    last_cycle = None
                    try:
                        eq = ledger.equity_curve(1)
                        last_cycle = eq[-1]["ts"] if eq else None
                    except Exception:
                        pass
                    state = _state(
                        cfg, ledger, marks, source, environment,
                        market=rows, market_interval=interval, market_updated=mkt_ts,
                        engine=_engine_status(last_cycle), llm_scan=llm_scan,
                    )
                    ledger.close()
                    self._send(200, json.dumps(state).encode("utf-8"), "application/json")
                except Exception as exc:
                    self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")
                return
            self._send(404, b"not found", "text/plain")

    class DashboardServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def handle_error(self, request, client_address):
            exc = sys.exc_info()[1]
            if isinstance(exc, (ConnectionError, OSError)):
                return  # browser navigated away / aborted; not an error
            super().handle_error(request, client_address)

    httpd = DashboardServer((host, port), Handler)
    print(f"chalaDesk dashboard -> http://{host}:{port}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
