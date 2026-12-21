#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""路径/本地目录检测：绝对路径、家目录、应用包、本地专属目录名、越界相对路径。

设计要点（与 sensitive_scan.py 一致）：
- 通用路径模式不需要配置：/Users/<name>、C:\\Users\\<name>、~/、/Applications/*.app、file:///。
- 本地专属目录名需要配置：config.json 的 local 种子，按“词”或“路径段”匹配。
- 只判源码/文档里的字面量，不判运行时变量拼接；join(homedir(), '.dsh') 属于运行时行为。
- allowlist 用于文档占位符与合法默认值：/Users/...、~/.dsh。

用法：
  python3 path_scan.py --manifest manifest.json --config config.json --out path.json
"""

import argparse
import json
import os
import re
import subprocess
import sys

# 通用路径模式：与具体配置无关
HOME_PATH = re.compile(
    r"(?<![A-Za-z0-9._-])/(?:Users|home|root)/([A-Za-z0-9._-]+)(?=[/\\]|\s|$|['\"\x60:,;)\]])"
)
WIN_USER = re.compile(r"\b[A-Za-z]:\\+(?:Users|Documents and Settings)\\+([^\\\s'\"\x60]+)")
TILDE = re.compile(r"(?<![A-Za-z0-9._-])~[/\\]([^\s'\"\x60)\]}]+)")
APP_BUNDLE = re.compile(r"/Applications/([^/\s'\"\x60]+\.app)")
FILE_URL = re.compile(r"file:///([^\s'\"\x60)]+)")
REL_LITERAL = re.compile(r"(['\"])((?:\.\./|\.\.\\)[^'\"]*)\1")

# 家目录占位符：文档里常见，不算泄漏
PLACEHOLDER_USERS = {"...", "<user>", "$user", "user", "username", "your-name", "yourname", "me", "user_name"}


def read_content(root, rel, source):
    """按来源读取文本；二进制或超过 2 MB 返回 None。"""
    if source == "staged":
        try:
            r = subprocess.run(["git", "show", f":{rel}"], cwd=root, capture_output=True, timeout=30)
            if r.returncode != 0:
                return None
            data = r.stdout
        except subprocess.SubprocessError:
            return None
    else:
        try:
            full = os.path.join(root, rel)
            if os.path.getsize(full) > 2 * 1024 * 1024:
                return None
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def allowed(snippet, patterns):
    for p in patterns:
        try:
            if re.search(p, snippet, re.I):
                return True
        except re.error:
            if str(p).lower() in snippet.lower():
                return True
    return False


def build_local_matchers(config):
    out = []
    for item in config.get("local") or []:
        seed = (item.get("seed") or "").strip()
        if not seed:
            continue
        level = item.get("level") or "block"
        mode = item.get("match") or "word"
        if mode == "segment":
            pat = re.compile(r"(?:^|[\\/])" + re.escape(seed) + r"(?=[\\/]|$)", re.I)
        else:
            pat = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(seed) + r"(?![A-Za-z0-9_])", re.I)
        out.append({"seed": seed, "level": level, "pattern": pat})
    return out


def scan_text(text, rel, root, local_m, allow):
    hits = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        line = line[:4000]

        def add(level, rule, snippet):
            if allowed(snippet, allow):
                return
            hits.append({
                "category": "path", "level": level, "rule": rule,
                "file": rel, "line": lineno, "snippet": snippet[:120],
            })

        for m in HOME_PATH.finditer(line):
            user = m.group(1)
            if user.lower() in PLACEHOLDER_USERS:
                continue
            add("block", "家目录绝对路径", m.group(0))

        for m in WIN_USER.finditer(line):
            add("block", "Windows 用户目录", m.group(0))

        for m in TILDE.finditer(line):
            add("warn", "波浪号路径", m.group(0))

        for m in APP_BUNDLE.finditer(line):
            add("warn", "macOS 应用绝对路径", m.group(0))

        for m in FILE_URL.finditer(line):
            add("warn", "file:// URL", m.group(0))

        for lm in local_m:
            found = lm["pattern"].search(line)
            if found:
                add(lm["level"], f"本地目录名 {lm['seed']}", found.group(0))

        base = os.path.dirname(os.path.join(root, rel))
        for m in REL_LITERAL.finditer(line):
            lit = m.group(2)
            # 只有字面量看起来像真实路径（至少有一个名字段）才判越界
            if not re.search(r"[A-Za-z0-9_.-]", lit.replace("..", "")):
                continue
            resolved = os.path.normpath(os.path.join(base, lit.replace("\\", "/")))
            root_norm = os.path.normpath(root)
            if resolved == root_norm or resolved.startswith(root_norm + os.sep):
                continue
            add("warn", "相对路径越出仓库", lit)

    return hits


def main():
    ap = argparse.ArgumentParser(description="路径/本地目录敏感检测")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--out", default="path.json")
    args = ap.parse_args()

    with open(args.manifest, encoding="utf-8") as f:
        man = json.load(f)
    root, files = man["root"], man["files"]

    config = {}
    if os.path.exists(args.config):
        with open(args.config, encoding="utf-8") as f:
            config = json.load(f)
    allow = config.get("path_allowlist") or []
    local_m = build_local_matchers(config)

    candidates = []
    for item in files:
        text = read_content(root, item["path"], item["source"])
        if text is None:
            continue
        candidates.extend(scan_text(text, item["path"], root, local_m, allow))

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"candidates": candidates}, f, ensure_ascii=False, indent=2)

    blocks = [c for c in candidates if c["level"] == "block"]
    warns = [c for c in candidates if c["level"] == "warn"]
    print(f"[路径] 本地名种子 {len(local_m)} 条，阻断={len(blocks)} 警告={len(warns)}")
    return 1 if blocks else 0


if __name__ == "__main__":
    sys.exit(main())
