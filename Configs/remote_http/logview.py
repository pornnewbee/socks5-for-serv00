#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
logview.py — xray access.log 的轻量 HTTP 查看器（纯标准库，无第三方依赖）

用法:
  python3 logview.py --host 127.0.0.1 --port 8899 --log /var/log/v2ray/access.log

端点:
  GET /            可视化页面（3 秒自动刷新 / 搜索 / 按 IP、域名筛选），无鉴权，直接打开
  GET /api/data    页面使用的 JSON 数据
  GET /raw         纯文本尾部（可直接 curl）
  GET /health      健康检查
"""

import argparse
import itertools
import json
import os
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

MAX_KEEP = 100000
REFRESH_HINT = 3000

LINE_RE = re.compile(
    r"^(?P<date>\d{4}/\d{2}/\d{2})\s+(?P<time>\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+"
    r"from\s+(?P<src>(?:tcp:)?\[?[0-9A-Fa-f:.]+\]?):\d+\s+accepted\s+"
    r"(?P<proto>[a-z]+):(?P<target>.+?):(?P<port>\d+)\s*$"
)


class LogStore:
    """增量解析 access.log，统计全局分布并保留最近 MAX_KEEP 条记录"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self._reset()

    def _reset(self):
        self.offset = 0
        self.partial = b""
        self.records = deque(maxlen=MAX_KEEP)
        self.total = 0
        self.unparsed = 0
        self.ip_counts = {}
        self.domain_counts = {}
        self.first_ts = ""
        self.last_ts = ""
        self.size = 0
        self.mtime = 0.0
        self._dirty = True
        self._top_ips = []
        self._top_domains = []

    def refresh(self):
        with self.lock:
            try:
                st = os.stat(self.path)
            except OSError:
                self._reset()
                return
            if st.st_size < self.offset:          # 日志被截断或重建
                self._reset()
            self.size = st.st_size
            self.mtime = st.st_mtime
            if st.st_size == self.offset:
                return
            try:
                with open(self.path, "rb") as fh:
                    fh.seek(self.offset)
                    data = fh.read()
            except OSError:
                return
            self.offset += len(data)
            if self.partial:
                data = self.partial + data
                self.partial = b""
            chunks = data.split(b"\n")
            self.partial = chunks.pop() if chunks else b""
            for raw in chunks:
                if raw.strip():
                    self._add(raw.decode("utf-8", "replace").rstrip("\r"))

    def _add(self, raw):
        self.total += 1
        m = LINE_RE.match(raw)
        if not m:
            self.unparsed += 1
            return
        ts = m.group("date") + " " + m.group("time")
        ip = m.group("src").replace("tcp:", "").strip("[]")
        proto = m.group("proto")
        target = m.group("target").strip("[]")
        port = m.group("port")
        self.records.append((ts, ip, proto, target, port, raw))
        self.ip_counts[ip] = self.ip_counts.get(ip, 0) + 1
        self.domain_counts[target] = self.domain_counts.get(target, 0) + 1
        if not self.first_ts:
            self.first_ts = ts
        self.last_ts = ts
        self._dirty = True

    def _tops(self):
        if self._dirty:
            self._top_ips = sorted(self.ip_counts.items(), key=lambda kv: -kv[1])[:40]
            self._top_domains = sorted(self.domain_counts.items(), key=lambda kv: -kv[1])[:40]
            self._dirty = False
        return self._top_ips, self._top_domains

    def snapshot(self, lines, ip_filter="", keyword=""):
        with self.lock:
            top_ips, top_domains = self._tops()
            kw = keyword.lower()
            if ip_filter or kw:
                matched = []
                match_total = 0
                for rec in reversed(self.records):
                    if ip_filter and not rec[1].startswith(ip_filter):
                        continue
                    if kw and kw not in rec[5].lower():
                        continue
                    match_total += 1
                    if len(matched) < lines:
                        matched.append(rec)
                matched.reverse()
            else:
                match_total = self.total
                start = max(0, len(self.records) - lines)
                matched = list(itertools.islice(self.records, start, None))

            return {
                "now": time.time(),
                "refresh_ms": REFRESH_HINT,
                "file": {
                    "path": self.path,
                    "size": self.size,
                    "mtime": self.mtime,
                    "total": self.total,
                    "unparsed": self.unparsed,
                    "first": self.first_ts,
                    "last": self.last_ts,
                },
                "stats": {
                    "unique_ips": len(self.ip_counts),
                    "unique_domains": len(self.domain_counts),
                    "ips": top_ips,
                    "domains": top_domains,
                },
                "match_total": match_total,
                "records": [
                    {"ts": r[0], "ip": r[1], "proto": r[2], "target": r[3], "port": r[4], "raw": r[5]}
                    for r in matched
                ],
            }


PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>xray access.log · {{HOST}}</title>
<style>
:root{
  --bg:#0e1117; --panel:#161b22; --line:#242b36; --text:#e6edf3; --muted:#8b949e;
  --accent:#58a6ff; --green:#3fb950; --red:#f85149; --amber:#d29922; --purple:#bc8cff;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Noto Sans SC",sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--panel);position:sticky;top:0;z-index:5}
.brand{display:flex;align-items:center;gap:10px}
.brand h1{font-size:16px;margin:0;font-weight:600}
.brand .host{color:var(--muted);font-size:12px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
.dot{width:9px;height:9px;border-radius:50%;background:var(--muted);display:inline-block}
.dot.ok{background:var(--green);box-shadow:0 0 8px var(--green)}
.dot.err{background:var(--red)}
.tools{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
input,select,button,.btn{background:#0d1117;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:6px 10px;font-size:13px;outline:none}
input{width:260px}
input:focus{border-color:var(--accent)}
button,.btn{cursor:pointer;text-decoration:none}
button:hover,.btn:hover{border-color:var(--accent);color:var(--accent)}
button.on{border-color:var(--amber);color:var(--amber)}
main{padding:18px 20px 40px;max-width:1400px;margin:0 auto}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card label{color:var(--muted);font-size:12px}
.card .v{font-size:22px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}
.card .s{color:var(--muted);font-size:11px;margin-top:2px;font-family:ui-monospace,Menlo,monospace;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:16px;align-items:start}
.rankwrap{max-height:236px;overflow:auto;padding-right:4px}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px;min-width:0}
.panel h2{font-size:13px;margin:0 0 8px;color:var(--muted);font-weight:600;letter-spacing:.02em}
.panel h2 .muted{color:var(--muted);font-weight:400;margin-left:6px}
table{border-collapse:collapse;width:100%}
.rank td{padding:4px 6px;font-size:12.5px;border-bottom:1px solid rgba(255,255,255,.04);white-space:nowrap}
.rank tr{cursor:pointer}
.rank tr:hover td{background:rgba(88,166,255,.08)}
.rank tr.sel td{background:rgba(88,166,255,.16)}
.rank .name{font-family:ui-monospace,Menlo,monospace;max-width:260px;overflow:hidden;text-overflow:ellipsis}
.rank .num{text-align:right;color:var(--accent);font-variant-numeric:tabular-nums;width:60px}
.rank .bar{width:34%}
.rank .bar i{display:block;height:5px;border-radius:3px;background:linear-gradient(90deg,var(--accent),var(--purple));min-width:2px}
.logwrap{max-height:56vh;overflow:auto;border-top:1px solid var(--line)}
.log th{position:sticky;top:0;background:#12171f;color:var(--muted);font-weight:500;font-size:11px;text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);z-index:1}
.log th.port{text-align:right}
.log td{padding:3px 8px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;white-space:nowrap;border-bottom:1px solid rgba(255,255,255,.03)}
.log .ts{color:var(--muted);width:130px}
.log .ip{color:var(--amber)}
.log .tgt{color:var(--text)}
.log .port{color:var(--muted);text-align:right}
.log tr.new td{background:rgba(63,185,80,.10)}
.proto{font-size:10px;padding:1px 5px;border-radius:4px;border:1px solid var(--line);color:var(--muted)}
.proto.tcp{color:var(--accent);border-color:rgba(88,166,255,.4)}
.proto.udp{color:var(--purple);border-color:rgba(188,140,255,.4)}
.login{max-width:340px;margin:18vh auto;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:26px}
.login h2{margin:0 0 12px;font-size:16px}
.login p{color:var(--muted);font-size:12px;margin:0 0 14px}
.login input{width:100%}
.login button{width:100%;margin-top:10px;background:var(--accent);color:#0d1117;border-color:var(--accent);font-weight:600}
.err{color:var(--red);font-size:12px;margin-top:8px}
</style>
</head>
<body>
<header>
  <div class="brand"><span class="dot" id="dot"></span><h1>xray access.log</h1><span class="host">{{HOST}}</span></div>
  <div class="tools">
    <input id="q" placeholder="搜索 IP / 域名 / 关键字…" autocomplete="off">
    <select id="lines"><option>100</option><option selected>200</option><option>500</option><option>1000</option></select>
    <button id="pause">暂停</button>
    <button id="now">刷新</button>
    <a class="btn" href="/raw?lines=500" target="_blank">原始文本</a>
  </div>
</header>
<main>
  <section class="cards">
    <div class="card"><label>总记录</label><div class="v" id="c-total">-</div><div class="s" id="c-range">-</div></div>
    <div class="card"><label>客户端 IP</label><div class="v" id="c-ips">-</div><div class="s" id="c-domains">-</div></div>
    <div class="card"><label>日志大小</label><div class="v" id="c-size">-</div><div class="s" id="c-mtime">-</div></div>
    <div class="card"><label>当前筛选</label><div class="v" id="c-match">-</div><div class="s" id="c-filter">全部</div></div>
  </section>
  <section class="grid">
    <div class="panel"><h2>客户端 IP 排行</h2><div class="rankwrap"><table class="rank" id="t-ips"></table></div></div>
    <div class="panel"><h2>目标域名 / 地址 排行</h2><div class="rankwrap"><table class="rank" id="t-dom"></table></div></div>
  </section>
  <section class="panel">
    <h2>实时日志<span class="muted" id="live"></span></h2>
    <div class="logwrap"><table class="log">
      <thead><tr><th class="ts">时间 (UTC)</th><th>客户端 IP</th><th>协议</th><th>目标域名 / 地址</th><th class="port">端口</th></tr></thead>
      <tbody id="t-log"></tbody>
    </table></div>
  </section>
</main>
<script>
const $ = s => document.querySelector(s);
const state = {ip:'', q:'', lines:200};
let paused = false, maxTs = '', firstLoad = true, timer = null;

function esc(s){ return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmtSize(n){ if(n<1024) return n+' B'; let v=n, u=['KB','MB','GB','TB'], i=-1; do { v/=1024; i++; } while(v>=1024 && i<u.length-1); return v.toFixed(1)+' '+u[i]; }

function renderRank(el, rows, total, kind){
  el.innerHTML = '';
  if(!rows.length){ el.innerHTML = '<tr><td class="name" style="color:var(--muted)">暂无数据</td></tr>'; return; }
  for(const [name, count] of rows){
    const tr = document.createElement('tr');
    const selected = (kind === 'ip' && state.ip === name) || (kind === 'domain' && state.q === name);
    if(selected) tr.className = 'sel';
    const pct = total ? Math.max(1, count / total * 100) : 0;
    tr.innerHTML = '<td class="name">' + esc(name) + '</td><td class="num">' + count +
      '</td><td class="bar"><i style="width:' + pct.toFixed(1) + '%"></i></td>';
    tr.onclick = () => {
      if(kind === 'ip'){ state.ip = (state.ip === name ? '' : name); }
      else { state.q = (state.q === name ? '' : name); $('#q').value = state.q; state.ip = ''; }
      refresh(true);
    };
    el.appendChild(tr);
  }
}

function renderLog(d){
  const wrap = document.querySelector('.logwrap');
  const tb = $('#t-log');
  const nearBottom = wrap.scrollHeight - wrap.scrollTop - wrap.clientHeight < 80;
  const prevMax = maxTs;
  const rows = d.records;
  let html = '';
  for(const r of rows){
    const isNew = prevMax && r.ts > prevMax;
    html += '<tr class="' + (isNew ? 'new' : '') + '"><td class="ts">' + esc(r.ts.slice(5, 19)) +
      '</td><td class="ip">' + esc(r.ip) + '</td><td><span class="proto ' + esc(r.proto) + '">' + esc(r.proto) +
      '</span></td><td class="tgt">' + esc(r.target) + '</td><td class="port">' + esc(r.port) + '</td></tr>';
  }
  tb.innerHTML = html;
  if(rows.length) maxTs = rows[rows.length - 1].ts;
  if(nearBottom || firstLoad) wrap.scrollTop = wrap.scrollHeight;
  firstLoad = false;
  $('#live').textContent = ' · 显示最近 ' + rows.length + ' 条' +
    (d.match_total > rows.length ? '（匹配共 ' + d.match_total + ' 条）' : '');
}

function render(d){
  const f = d.file, s = d.stats;
  $('#c-total').textContent = f.total.toLocaleString();
  $('#c-range').textContent = (f.first ? f.first.slice(5, 16) : '-') + ' → ' + (f.last ? f.last.slice(5, 16) : '-');
  $('#c-ips').textContent = s.unique_ips;
  $('#c-domains').textContent = s.unique_domains + ' 个不同目标';
  $('#c-size').textContent = fmtSize(f.size);
  $('#c-mtime').textContent = '更新于 ' + new Date(f.mtime * 1000).toLocaleTimeString();
  $('#c-match').textContent = d.match_total.toLocaleString();
  $('#c-filter').textContent = state.ip ? ('IP: ' + state.ip) : (state.q ? ('搜索: ' + state.q) : '全部');
  renderRank($('#t-ips'), s.ips, f.total, 'ip');
  renderRank($('#t-dom'), s.domains, f.total, 'domain');
  renderLog(d);
}

async function refresh(force){
  if(paused && !force) return;
  const p = new URLSearchParams({lines: state.lines});
  if(state.ip) p.set('ip', state.ip);
  if(state.q) p.set('q', state.q);
  try{
    const r = await fetch('/api/data?' + p.toString(), {cache: 'no-store'});
    if(r.status === 401){ location.href = '/'; return; }
    render(await r.json());
    $('#dot').className = 'dot ok';
  }catch(e){
    $('#dot').className = 'dot err';
  }
}

let deb = null;
$('#q').addEventListener('input', e => {
  clearTimeout(deb);
  deb = setTimeout(() => { state.q = e.target.value.trim(); state.ip = ''; refresh(true); }, 280);
});
$('#lines').addEventListener('change', e => { state.lines = parseInt(e.target.value, 10); refresh(true); });
$('#pause').addEventListener('click', () => {
  paused = !paused;
  $('#pause').textContent = paused ? '继续' : '暂停';
  $('#pause').className = paused ? 'on' : '';
  $('#dot').className = paused ? 'dot' : 'dot ok';
});
$('#now').addEventListener('click', () => refresh(true));

refresh(true);
timer = setInterval(refresh, {{REFRESH_MS}});
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "logview/1.0"

    def log_message(self, fmt, *args):   # 静默，避免刷屏 journal
        pass

    # ---------- 响应工具 ----------
    def _send(self, code, body, ctype, headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _html(self, code, text):
        self._send(code, text, "text/html; charset=utf-8")

    def _redirect(self, location, headers=None):
        h = {"Location": location}
        h.update(headers or {})
        self._send(302, b"", "text/plain; charset=utf-8", h)

    # ---------- 路由 ----------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        q = parse_qs(u.query)

        if path == "/health":
            return self._json(200, {"ok": True, "lines": self.server.store.total})

        if path == "/api/data":
            self.server.store.refresh()
            try:
                lines = int(q.get("lines", ["200"])[0])
            except ValueError:
                lines = 200
            lines = max(1, min(lines, 5000))
            data = self.server.store.snapshot(
                lines,
                q.get("ip", [""])[0].strip(),
                q.get("q", [""])[0].strip(),
            )
            return self._json(200, data)

        if path == "/raw":
            self.server.store.refresh()
            try:
                lines = int(q.get("lines", ["200"])[0])
            except ValueError:
                lines = 200
            lines = max(1, min(lines, 5000))
            data = self.server.store.snapshot(
                lines,
                q.get("ip", [""])[0].strip(),
                q.get("q", [""])[0].strip(),
            )
            body = "\n".join(r["raw"] for r in data["records"])
            if body:
                body += "\n"
            return self._send(200, body, "text/plain; charset=utf-8")

        if path in ("/", "/index.html"):
            host = self.server.hostname
            page = (
                PAGE_HTML.replace("{{HOST}}", host)
                .replace("{{REFRESH_MS}}", str(REFRESH_HINT))
            )
            return self._html(200, page)

        return self._json(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser(description="xray access.log HTTP 查看器")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--log", default="/var/log/v2ray/access.log")
    args = ap.parse_args()

    store = LogStore(args.log)
    store.refresh()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    httpd.store = store
    httpd.hostname = os.uname().nodename

    print(
        "logview listening on http://%s:%d  log=%s" % (args.host, args.port, args.log),
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
