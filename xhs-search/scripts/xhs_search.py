#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小红书热度搜索：按关键词搜索，采集高热度笔记，生成 HTML 清单（提炼总结 + 可点链接）。

依赖（见 SKILL.md）：
- 共享 Playwright MCP（默认 http://127.0.0.1:8931/mcp）
- 专用 Chrome（CDP 9222，且已登录小红书）
- 服务启动脚本（默认 ~/mcp/playwright/start.sh）

用法：
  python3 xhs_search.py "减脂 高蛋白 低热量"
  python3 xhs_search.py "关键词" --top 50 --time week
  python3 xhs_search.py "关键词" --no-open        # 生成后不在浏览器打开

详细参数与输出见 SKILL.md。
"""

import argparse
import datetime
import html as H
import json
import os
from pathlib import Path
from uuid import uuid4
import random
import re
import socket
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request

# ---- 可配置项（可用同名环境变量覆盖，便于公开复用） ----
MCP_URL = os.environ.get("XHS_MCP_URL", "http://127.0.0.1:8931/mcp")
CDP_HOST = os.environ.get("XHS_CDP_HOST", "127.0.0.1")
CDP_PORT = int(os.environ.get("XHS_CDP_PORT", "9222"))
MCP_HOST = os.environ.get("XHS_MCP_HOST", "127.0.0.1")
MCP_PORT = int(os.environ.get("XHS_MCP_PORT", "8931"))
START_SH = os.path.expanduser(os.environ.get("XHS_START_SH", "~/mcp/playwright/start.sh"))
CHROME_BIN = os.environ.get(
    "XHS_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)
CHROME_PROFILE = os.path.expanduser(
    os.environ.get("XHS_CHROME_PROFILE", "~/mcp/playwright/profile")
)
# 默认输出到「当前工作目录」，即启动本脚本时所在的工作区
DEFAULT_OUTDIR = os.environ.get("XHS_OUTDIR", os.getcwd())

HOME_URL = "https://www.xiaohongshu.com/"
TIME_TAGS = {"day": "一天内", "week": "一周内", "half_year": "半年内"}
COMPLETE_STOPS = {"reached-target", "no-more", "screen-limit"}
SAMPLE_METHOD = "visible-cards-v1"


def port_open(host, port, timeout=2):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_services(auto_start=True):
    mcp_ok = port_open(MCP_HOST, MCP_PORT)
    cdp_ok = port_open(CDP_HOST, CDP_PORT)
    if mcp_ok and cdp_ok:
        return
    if not auto_start:
        raise RuntimeError("共享浏览器服务未运行，请先执行 start.sh（或传 --no-autostart 检查环境）")
    print("共享浏览器服务未就绪，尝试启动 start.sh ...", flush=True)
    r = subprocess.run(["zsh", START_SH], capture_output=True, text=True)
    if r.stdout:
        print(r.stdout.strip(), flush=True)
    else:
        print(r.stderr.strip(), flush=True)
    if not (port_open(MCP_HOST, MCP_PORT) and port_open(CDP_HOST, CDP_PORT)):
        raise RuntimeError("服务启动失败，请手动检查 start.sh 与日志")


class McpClient:
    def __init__(self, url):
        self.url = url
        self.sid = None

    def _post(self, payload, timeout=90):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        resp = urllib.request.urlopen(req, timeout=timeout)
        sid = resp.headers.get("mcp-session-id")
        if sid:
            self.sid = sid
        body = resp.read().decode()
        return self._parse_sse(body)

    @staticmethod
    def _parse_sse(body):
        datas = [line[5:].lstrip() for line in body.splitlines() if line.startswith("data:")]
        if not datas:
            return None
        for d in reversed(datas):
            try:
                obj = json.loads(d)
                if isinstance(obj, dict) and ("result" in obj or "error" in obj):
                    return obj
            except json.JSONDecodeError:
                continue
        for d in datas:
            try:
                return json.loads(d)
            except json.JSONDecodeError:
                continue
        return None

    def initialize(self):
        self._post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "xhs-search", "version": "1.0"},
                },
            },
            timeout=30,
        )
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, timeout=10)

    def call_tool(self, name, args, timeout=120):
        r = self._post(
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
            timeout=timeout,
        )
        if r is None:
            raise RuntimeError("MCP 调用无响应（服务端可能被占用）")
        if "error" in r:
            raise RuntimeError("MCP 错误: " + json.dumps(r["error"], ensure_ascii=False))
        return "\n".join(
            p.get("text", "")
            for p in r.get("result", {}).get("content", [])
            if p.get("type") == "text"
        )

    def run_code(self, code, timeout=120):
        raw = self.call_tool("browser_run_code_unsafe", {"code": code}, timeout=timeout)
        return extract_result(raw)


def extract_result(raw):
    if not raw or "### Result" not in raw:
        return None
    body = raw.split("### Result", 1)[1].split("\n###", 1)[0].strip()
    try:
        v = json.loads(body)
        return json.loads(v) if isinstance(v, str) else v
    except json.JSONDecodeError:
        return body


# 搜索条件和登录状态用于确认页面就绪，笔记字段只从视口内的卡片读取。
STATE_JS = r"""
(move = false) => {
  const path = location.pathname;
  const text = (document.body?.innerText || '').slice(0, 3000);
  let blocked = '';
  if (path.startsWith('/website-login/captcha')) blocked = 'captcha';
  else if (path.startsWith('/website-login')) blocked = 'login';
  else if (/安全验证|请完成验证|访问频繁|操作频繁|异常访问|不当使用/.test(text)) blocked = 'limited';
  if (blocked) return {blocked, rows:[], url:location.href};

  const cards = [...document.querySelectorAll('section.note-item')];
  const viewport = document.scrollingElement || document.documentElement;
  let root = viewport;
  for (let el = cards[0]?.parentElement; el && el !== viewport; el = el.parentElement) {
    if (/(auto|scroll|overlay)/.test(getComputedStyle(el).overflowY) && el.clientHeight > 0 &&
        el.scrollHeight > el.clientHeight + 1) { root = el; break; }
  }
  const rect = root.getBoundingClientRect();
  const top = root === viewport ? 0 : Math.max(0, rect.top + root.clientTop);
  const bottom = root === viewport ? innerHeight : Math.min(innerHeight, rect.top + root.clientTop + root.clientHeight);
  const height = Math.max(0, bottom - top);
  if (move === true) {
    root.scrollBy({top:height, behavior:'instant'});
    return;
  }

  function visible(card) {
    const r = card.getBoundingClientRect();
    if (!card.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) return false;
    const x1 = Math.max(0, r.left), x2 = Math.min(innerWidth, r.right);
    const y1 = Math.max(top, r.top), y2 = Math.min(bottom, r.bottom);
    if (x2 <= x1 || y2 <= y1) return false;
    // 命中测试同时排除被浮层完全遮住、或被祖先裁剪掉的卡片。
    for (const y of [0.5, 0.05, 0.95]) {
      for (const x of [0.5, 0.05, 0.95]) {
        if (card.contains(document.elementFromPoint(x1 + (x2-x1)*x, y1 + (y2-y1)*y))) return true;
      }
    }
    return false;
  }

  const rows = [];
  for (const card of cards.filter(visible)) {
    let id = card.dataset.noteId || '', u = '';
    for (const a of card.querySelectorAll('a[href]')) {
      const url = new URL(a.href, location.href);
      const match = url.pathname.match(/^\/(?:explore|discovery\/item|search_result)\/([\w-]+)\/?$/);
      if (url.origin !== location.origin || !match || (id && match[1] !== id)) continue;
      id = match[1];
      // 同一卡片可能先给出不带参数的地址，标题或封面才带有可用于打开正文的参数。
      if (!url.searchParams.get('xsec_token')) continue;
      url.pathname = '/explore/' + id;
      u = url.href;
      break;
    }
    if (!id) continue;
    const value = selector => (card.querySelector(selector)?.innerText || '').trim();
    rows.push({id, u, t:value('.title'), a:value('.author-wrapper .name, .author .name'),
               l:value('.like-wrapper .count, .like-wrapper .like-count')});
  }

  const st = window.__INITIAL_STATE__ || {};
  const raw = st.search?.hasMore;
  const atBottom = root.scrollTop + root.clientHeight >= root.scrollHeight - 2;
  const end = [...document.querySelectorAll('.end-container, .empty-container, .no-more, .no-result')]
    .some(el => visible(el) && /没有更多|没有相关|没有找到|暂无|到底了|THE END/i.test(el.innerText));
  const exhausted = (raw?._rawValue ?? raw?.value ?? raw) === false;
  return {blocked, loggedIn:!!(st.user?.userPageData || st.user?.loggedIn || st.login?.loggedIn),
          rows, hasMore:!(atBottom && (end || exhausted)), atBottom, offset:root.scrollTop, url:location.href};
}
"""


def navigate_code(keyword):
    return r"""
async (page) => {
  const probe = %s;
  await page.goto(%s, {waitUntil: 'domcontentloaded', timeout: 20000});
  const field = page.locator('input#search-input:visible, input[placeholder*="搜索"]:visible, input[type="search"]:visible').first();
  const deadline = Date.now() + 15000;
  while (true) {
    const state = await page.evaluate(probe);
    if (state.blocked) return JSON.stringify(state);
    if (await field.isVisible()) break;
    if (Date.now() >= deadline) throw new Error('首页搜索框未就绪');
    await page.waitForTimeout(300);
  }
  const keyword = %s;
  await field.fill(keyword);
  await field.press('Enter');
  const submitted = Date.now();
  while (Date.now() - submitted < 15000) {
    const state = await page.evaluate(probe);
    if (state.blocked) return JSON.stringify(state);
    const url = new URL(state.url);
    let query = url.searchParams.get('keyword');
    if (query && query !== keyword) {
      // 有些结果页在查询参数中再次编码中文。仅为核对已提交的关键词解码。
      try { query = decodeURIComponent(query); } catch {}
    }
    if (url.pathname.startsWith('/search_result') && query === keyword &&
        (state.rows.length || state.hasMore === false)) return JSON.stringify(state);
    await page.waitForTimeout(300);
  }
  throw new Error('未确认当前关键词的搜索结果');
}
""" % (STATE_JS, json.dumps(HOME_URL), json.dumps(keyword))


def filter_code(tag):
    return r"""
async (page) => {
  const probe = %s, tag = %s;
  const state = () => page.evaluate(probe);
  const initial = await state();
  if (initial.blocked) return JSON.stringify(initial);
  const selected = () => page.evaluate(tag => {
    const fp = window.__INITIAL_STATE__?.search?.filterParams;
    const params = fp?._rawValue ?? fp?.value ?? fp;
    return Array.isArray(params) && params.some(p => p.type === 'filter_note_time' && p.tags?.includes(tag));
  }, tag);
  if (await selected()) return JSON.stringify(initial);
  const menu = page.locator('div.filter').filter({hasText:'筛选'}).first();
  const option = page.getByText(tag, {exact:true}).first();
  const initialFeeds = await page.evaluateHandle(() => {
    const feeds = window.__INITIAL_STATE__?.search?.feeds;
    return feeds?._rawValue ?? feeds?.value ?? feeds;
  });
  try {
    await menu.hover({timeout:3000});
    if (!(await option.isVisible())) {
      const current = await state();
      if (current.blocked) return JSON.stringify(current);
      await menu.click({timeout:3000});
    }
    const current = await state();
    if (current.blocked) return JSON.stringify(current);
    await option.click({timeout:3000});
  } catch (error) {
    const current = await state();
    if (current.blocked) return JSON.stringify(current);
    throw new Error('无法选择发布时间：' + tag);
  }
  const ids = s => s.rows.map(r => r.id).join(',');
  const before = ids(initial);
  let changed = false;
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const current = await state();
    if (current.blocked) return JSON.stringify(current);
    if (ids(current) !== before) changed = true;
    const replaced = await page.evaluate(old => {
      const feeds = window.__INITIAL_STATE__?.search?.feeds;
      return (feeds?._rawValue ?? feeds?.value ?? feeds) !== old;
    }, initialFeeds);
    if ((changed || replaced) && await selected() && (current.rows.length || current.hasMore === false)) {
      return JSON.stringify(current);
    }
    await page.waitForTimeout(300);
  }
  throw new Error('未确认筛选后的结果已更新，已停止');
}
""" % (STATE_JS, json.dumps(tag))


def scroll_code():
    return r"""
async (page) => {
  const probe = %s;
  const before = await page.evaluate(probe);
  if (before.blocked || before.hasMore === false) return JSON.stringify(before);
  await page.evaluate(probe, true);
  const deadline = Date.now() + 8000;
  let current, last = null;
  do {
    await page.waitForTimeout(200);
    current = await page.evaluate(probe);
    if (current.blocked || current.hasMore === false) break;
    // 若加载内容在页尾扩展，仍可在下一轮继续翻屏。
    const settled = JSON.stringify([current.offset, current.rows]);
    if (current.rows.length && settled === last && (current.offset !== before.offset || !current.atBottom)) break;
    last = settled;
  } while (Date.now() < deadline);
  if (!current.blocked && current.atBottom && current.offset === before.offset && current.hasMore) {
    current.stalled = true;
  }
  return JSON.stringify(current);
}
""" % STATE_JS


def like_num(s):
    s = str(s or "")
    m = re.search(r"([\d.]+)\s*万", s)
    if m:
        return int(float(m.group(1)) * 10000)
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else None


def sort_rows(rows):
    for r in rows:
        r["like"] = like_num(r["l"])
    rows.sort(key=lambda x: x["like"] if x["like"] is not None else -1, reverse=True)
    return rows


PRACTICAL_WORDS = [
    "清单", "对照", "公式", "红黑榜", "食谱", "攻略", "科普", "误区", "警报", "真相",
    "吃不吃", "热量", "蛋白", "卡路里", "做法", "外卖", "空气炸锅", "怎么吃", "怎么补",
    "多少", "推荐", "指南", "干货", "避坑", "别再", "注意",
]


def auto_summary(rows, top_n):
    if not rows:
        return None, [], []
    top = rows[: top_n]

    def norm(t):
        s = re.sub(r"[！!❕‼️🔥🚀💪😭]+", "", t)
        return re.sub(r"\s+", "", s)

    cnt = {}
    for r in rows:
        k = norm(r["t"])
        cnt[k] = cnt.get(k, 0) + 1
    dup = sorted(((k, v) for k, v in cnt.items() if v >= 2), key=lambda x: -x[1])

    known = [r["like"] for r in top if r["like"] is not None]
    distribution = "本次样本没有显示可解析的点赞数。"
    if known:
        distribution = (f"有点赞数据 {len(known)} 条，最高 {max(known)}、"
                        f"中位数 {statistics.median(known):g}，万赞以上 {sum(v >= 10000 for v in known)} 条。")

    picks = []
    for r in top:
        if any(w in r["t"] for w in PRACTICAL_WORDS):
            picks.append(r)
        if len(picks) >= 8:
            break

    lead_parts = [
        f"共采集 {len(rows)} 篇，本次列出 {len(top)} 篇。"
    ]
    if dup:
        d = dup[0]
        lead_parts.append(f" 高赞区存在明显同质化：同一标题模板「{d[0][:30]}…」出现 {d[1]} 次，需鉴别信息密度。")
    lead = "".join(lead_parts)

    sections = [distribution]
    if picks:
        sections.append(
            "· 建议优先点开（标题含实用词条）："
            + "、".join(f"{p['t'][:24]}({p['l']})" for p in picks[:6])
            + "。"
        )
    return lead, sections, picks


def render_html(keyword, date_str, rows, top_n, lead, sections, time_label):
    top = rows[: top_n]
    esc = H.escape
    L = []
    L.append('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">')
    L.append('<meta name="viewport" content="width=device-width,initial-scale=1">')
    L.append(f"<title>{esc(keyword)} · 小红书热度搜索 · {esc(date_str)}</title>")
    L.append("<style>")
    L.append(
        """*{box-sizing:border-box}
body{font-family:-apple-system,"PingFang SC","Helvetica Neue",Arial,sans-serif;margin:0;padding:28px 22px 64px;background:#fafafa;color:#1a1a1a;max-width:980px;line-height:1.6}
h1{font-size:22px;margin:0 0 6px}
h2{font-size:16px;margin:26px 0 10px}
.meta{color:#888;font-size:13px;margin-bottom:6px}
.summary{background:#fff;border:1px solid #eee;border-radius:12px;padding:16px 20px;margin:14px 0;box-shadow:0 1px 3px rgba(0,0,0,.05)}
.summary .lead{font-size:14px;color:#333;margin-bottom:10px}
.summary ul{margin:6px 0;padding-left:18px}
.summary li{font-size:13.5px;color:#444;margin:4px 0}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.07);margin-top:14px}
th,td{padding:9px 11px;text-align:left;font-size:13px;border-bottom:1px solid #f0f0f0;vertical-align:top}
th{background:#f6f6f6;font-weight:600;color:#444;font-size:12px}
tr:last-child td{border-bottom:none}tr:hover td{background:#fffaf6}
td.rank{color:#bbb;width:42px}td.title{max-width:520px}
td.author{color:#777;white-space:nowrap;max-width:130px;overflow:hidden;text-overflow:ellipsis}
td.like{font-variant-numeric:tabular-nums;color:#ff2442;font-weight:600;white-space:nowrap}
a{color:#0563c1;text-decoration:none;white-space:nowrap}a:hover{text-decoration:underline}
.top td{background:#fff6f8}
.note{margin-top:17px;color:#999;font-size:12px;line-height:1.7}
@media (prefers-color-scheme:dark){
body{background:#17181a;color:#e6e6e6}.summary{background:#202124;border-color:#2c2f33}
.summary .lead{color:#ddd}.summary li{color:#c9cdd1}
table{background:#202124;box-shadow:none}th{background:#26282b;color:#bbb}th,td{border-bottom-color:#2c2f33}
tr:hover td{background:#26282b}td.author{color:#9aa0a6}a{color:#8ab4f8}.top td{background:#2a2226}
}"""
    )
    L.append("</style></head><body>")
    L.append(f"<h1>{esc(keyword)} · 小红书热度</h1>")
    meta_time = f"· 时间：{esc(time_label)}" if time_label else ""
    L.append(
        f'<div class="meta">来源：小红书搜索「{esc(keyword)}」· {len(top)} 篇 · 按点赞降序'
        f'{meta_time} · {esc(date_str)}</div>'
    )
    L.append('<div class="summary">')
    if lead:
        L.append(f'<div class="lead">{esc(lead)}</div>')
    if sections:
        L.append("<ul>")
        for s in sections:
            L.append(f"<li>{esc(s)}</li>")
        L.append("</ul>")
    L.append("</div>")
    L.append(f"<h2>热度前 {len(top)} 列表</h2>")
    L.append(
        '<table><thead><tr><th>#</th><th>标题</th><th>作者</th><th>点赞</th><th>链接</th></tr></thead><tbody>'
    )
    for i, r in enumerate(top, 1):
        cls = ' class="top"' if i <= 5 else ""
        link = (f'<a href="{esc(r["u"], quote=True)}" target="_blank" rel="noopener">打开 ↗</a>'
                if r["u"] else "—")
        L.append(
            f'<tr{cls}><td class="rank">{i}</td><td class="title">{esc(r["t"] or "—")}</td>'
            f'<td class="author">{esc(str(r["a"]) or "—")}</td><td class="like">{esc(str(r["l"]) or "—")}</td>'
            f'<td>{link}</td></tr>'
        )
    L.append("</tbody></table>")
    L.append(
        '<div class="note">说明：热度=点赞数（搜索页不返回发布时间）。链接带 xsec_token，'
        '需在已登录的专用 Chrome 中打开；token 有时效，失效后可手动重新打开原笔记。</div></body></html>'
    )
    return "\n".join(L)


def open_in_chrome(path):
    if not os.path.exists(CHROME_BIN):
        print("未找到 Chrome，跳过自动打开。", flush=True)
        return
    subprocess.run(
        [CHROME_BIN, f"--user-data-dir={CHROME_PROFILE}", f"file://{path}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def keyword_slug(keyword, date_str):
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", keyword).strip("-")
    s = s[:24] if s else "search"
    return f"xhs-{date_str}-{s}"


def load_snapshot(log_path):
    meta = json.loads(log_path.read_text(encoding="utf-8"))
    data_path = Path(str(log_path).removesuffix(".run.json") + ".json")
    rows = json.loads(data_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or not isinstance(rows, list):
        raise ValueError("结果或运行记录格式错误")
    if any(not isinstance(r, dict) or not {"t", "a", "l", "u", "id"} <= r.keys() for r in rows):
        raise ValueError("结果字段缺失")
    return meta, rows, data_path


def find_cache(args, today):
    directory = Path(args.outdir)
    pattern = keyword_slug(args.keyword, today) + "*.run.json"
    candidates = sorted(directory.glob(pattern), key=lambda p: p.name, reverse=True)
    matches = []
    for path in candidates:
        try:
            meta, rows, data_path = load_snapshot(path)
            finished = datetime.datetime.fromisoformat(meta["finished_at"])
            if any(r["u"] and not urllib.parse.parse_qs(urllib.parse.urlsplit(r["u"]).query).get("xsec_token")
                   for r in rows):
                continue
            if (finished.date().isoformat() == today and meta.get("keyword") == args.keyword
                    and meta.get("time") == args.time and meta.get("method") == SAMPLE_METHOD
                    and meta.get("stop_reason") in COMPLETE_STOPS):
                matches.append((finished, path, meta, rows, data_path))
        except (OSError, KeyError, TypeError, ValueError):
            continue
    if matches:
        _, path, meta, rows, data_path = max(matches, key=lambda m: m[0])
        return path, meta, rows, data_path


def collect(args, log):
    ensure_services(auto_start=not args.no_autostart)
    client = McpClient(MCP_URL)
    client.initialize()
    state = client.run_code(navigate_code(args.keyword), timeout=65)
    if not isinstance(state, dict):
        raise RuntimeError("未取得首页搜索结果")
    if state.get("blocked"):
        return [], "blocked:" + state["blocked"]
    if state.get("hasMore") is not False and not state.get("loggedIn") and not state.get("rows"):
        return [], "blocked:login"
    if args.time in TIME_TAGS:
        state = client.run_code(filter_code(TIME_TAGS[args.time]), timeout=45)
        if not isinstance(state, dict):
            raise RuntimeError("未确认筛选后的结果")
    pool = {}
    for rnd in range(args.max_rounds + 1):
        if state.get("blocked"):
            return list(pool.values()), "blocked:" + state["blocked"]
        before = len(pool)
        for row in state["rows"]:
            prior = pool.setdefault(row["id"], row)
            if not prior.get("u") and row.get("u"):
                prior["u"] = row["u"]
        log["rounds"].append({"screen": rnd, "visible": len(state["rows"]),
                              "added": len(pool) - before, "total": len(pool)})
        if len(pool) >= args.top:
            stop = "reached-target"
        elif state.get("hasMore") is False:
            stop = "no-more"
        elif state.get("stalled"):
            stop = "scroll-stalled"
        elif rnd == args.max_rounds:
            stop = "screen-limit"
        else:
            time.sleep(random.uniform(args.pause_min, args.pause_max))
            log["scrolls"] += 1
            state = client.run_code(scroll_code(), timeout=40)
            if isinstance(state, dict):
                continue
            stop = "state-unreadable"
        return list(pool.values()), stop


def main():
    ap = argparse.ArgumentParser(description="小红书热度搜索")
    ap.add_argument("keyword", help="搜索关键词，带空格请用引号")
    ap.add_argument("--top", type=int, help="取前 N 条（默认样本目标在 30 至 50 条之间）")
    ap.add_argument(
        "--time",
        choices=["all", "day", "week", "month", "half_year"],
        default="all",
        help="发布时间筛选：all/day(一天内)/week(一周内)/month(不支持)/half_year(半年内)",
    )
    ap.add_argument("--max-rounds", type=int, default=5, help="最多下翻屏数（默认 5，不含首屏）")
    ap.add_argument("--pause-min", type=float, default=3.0, help="轮间停顿下限秒数（默认 3）")
    ap.add_argument("--pause-max", type=float, default=8.0, help="轮间停顿上限秒数（默认 8）")
    ap.add_argument("--outdir", default=DEFAULT_OUTDIR, help="输出目录（默认当前工作目录）")
    ap.add_argument("--no-open", action="store_true", help="生成后不在浏览器打开")
    ap.add_argument("--no-autostart", action="store_true", help="服务未运行时不自动 start.sh")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--refresh", action="store_true", help="忽略已有结果，重新搜索")
    modes.add_argument("--from-run", type=Path, help="从指定 .run.json 离线生成报告")
    args = ap.parse_args()
    if args.time == "month":
        ap.error("不支持最近一个月。可选不限、一天内、一周内或半年内。")
    if args.top is None:
        args.top = random.randint(30, 50)
    if args.top < 1 or args.max_rounds < 0 or args.pause_min < 0 or args.pause_max < 0:
        ap.error("条数须为正整数，轮数和停顿须非负")
    args.pause_max = max(args.pause_min, args.pause_max)
    args.keyword = args.keyword.strip()
    if not args.keyword:
        ap.error("关键词不能为空")
    now = datetime.datetime.now()
    today = now.date().isoformat()
    directory = Path(args.outdir).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stem = keyword_slug(args.keyword, today) + "-" + args.time + "-" + uuid4().hex
    snapshot = None
    if args.from_run:
        log_path = args.from_run.resolve()
        if not log_path.name.endswith(".run.json"):
            ap.error("离线输入应为 .run.json 运行记录")
        meta, rows, data_path = load_snapshot(log_path)
        if meta.get("keyword") != args.keyword or meta.get("time") != args.time:
            ap.error("运行记录的关键词或周期不匹配")
        snapshot = log_path, meta, rows, data_path
    elif not args.refresh:
        snapshot = find_cache(args, today)

    if snapshot:
        log_path, meta, rows, data_path = snapshot
        source = "本地已有结果"
    else:
        meta = {"keyword": args.keyword, "time": args.time, "rounds": [], "method": SAMPLE_METHOD,
                "target": args.top, "max_scrolls": args.max_rounds, "scrolls": 0,
                "started_at": now.isoformat(timespec="seconds")}
        rows, stop = collect(args, meta)
        meta.update(stop_reason=stop, finished_at=datetime.datetime.now().isoformat(timespec="microseconds"))
        sort_rows(rows)
        if stop not in COMPLETE_STOPS:
            stem += "-partial"
        data_path = directory / (stem + ".json")
        log_path = directory / (stem + ".run.json")
        data_path.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
        source = "本次搜索"

    stop = meta["stop_reason"]
    status = "完整" if stop in COMPLETE_STOPS else "未完成"
    time_label = TIME_TAGS.get(args.time, "不限")
    label = f"{source} · 采集时间 {meta['finished_at']} · {status} · {stop}"
    if meta.get("method") == SAMPLE_METHOD:
        label += (f" · 逐屏可见卡片 · 本次报告目标 {args.top} · 原采集目标 {meta['target']}"
                  f" · 原采集下翻 {meta['scrolls']}/{meta['max_scrolls']} 屏")
    else:
        label += " · 旧版已加载结果"
    sort_rows(rows)
    lead, sections, _ = auto_summary(rows, args.top)
    html = render_html(args.keyword, label, rows, args.top, lead, sections, time_label)
    html_path = directory / (stem + ".html")
    html_path.write_text(html, encoding="utf-8")
    if not snapshot:
        log_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{label}；去重 {len(rows)} 条，输出 {min(len(rows), args.top)} 条。")
    print(f"JSON: {data_path}\nHTML: {html_path}\n运行记录: {log_path}")
    if stop == "blocked:login":
        print("登录已过期，请在专用 Chrome 中手动登录。", file=sys.stderr)
        return 2
    if stop.startswith("blocked:"):
        print("遇到平台验证或限制，已停止。", file=sys.stderr)
        return 3
    if not snapshot and status == "完整" and not args.no_open:
        open_in_chrome(str(html_path))
    return 1 if stop == "state-unreadable" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"失败：{e}", file=sys.stderr)
        sys.exit(1)