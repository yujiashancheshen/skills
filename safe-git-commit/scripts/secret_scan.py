#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""密钥/凭据扫描：优先用 gitleaks，缺失时用内置「规则 + 香农熵」兜底。

为什么需要熵检测：正则只能命中已知格式；只要有高随机性的长串，熵就能发现
从未见过的密钥格式。这是本地 grep 做不到的部分。

用法：
  python3 secret_scan.py --manifest manifest.json --out secret.json
  python3 secret_scan.py --manifest manifest.json --no-gitleaks   # 强制内置
"""

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys

# ---- 已知格式规则：命中即与规则同等可信 ----
RULES = [
    ("私钥", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "block"),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "block"),
    ("AWS Secret", re.compile(r"(?i)aws.{0,20}secret.{0,20}['\"]([0-9a-zA-Z/+]{40})['\"]"), "block"),
    ("GitHub Token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "block"),
    ("GitHub Fine-grained", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"), "block"),
    ("Slack Token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "block"),
    ("OpenAI/GPT Key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "block"),
    ("Anthropic Key", re.compile(r"\bsk-ant-[A-Za-z0-9-]{20,}\b"), "block"),
    ("Google API Key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "block"),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "warn"),
    ("URL 内嵌凭据", re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]{4,}@"), "block"),
    ("赋值式 api_key/secret", re.compile(
        r"(?i)\b(api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|password|passwd)\b"
        r"\s*[:=]\s*['\"]([^'\"\s]{8,})['\"]"), "block"),
    ("公司内网明文口令", re.compile(r"(?i)\b(pwd|pass)\s*[:=]\s*['\"]([^'\"\s]{6,})['\"]"), "warn"),
]

# 熵检测：候选 token 的字符集与阈值
ENTROPY_TOKEN = re.compile(r"[A-Za-z0-9+/=_\-]{20,120}")
B64_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
ENTROPY_BLOCK = 4.5   # 高于此值视为高置信随机串
ENTROPY_WARN = 4.0    # 高于此值且含大小写混合视为可疑

# 明显不是密钥的常见形态，用于降噪
NOISE = [
    re.compile(r"^[0-9a-f]{32}$"),                      # md5
    re.compile(r"^[0-9a-f]{40}$"),                      # sha1
    re.compile(r"^[0-9a-f]{64}$"),                      # sha256
    re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I),     # uuid
    re.compile(r"^(?:[A-Za-z]+-)+[A-Za-z]+$"),          # 连字符单词
    re.compile(r"^https?://"),                          # url 片段
]


def shannon(s):
    if not s:
        return 0.0
    counts = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def is_noise(tok):
    return any(p.search(tok) for p in NOISE)


def read_manifest(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def read_content(root, rel, source):
    """按来源读取内容：staged 用 git show，worktree 直接读；二进制返回 None。"""
    if source == "staged":
        try:
            r = subprocess.run(
                ["git", "show", f":{rel}"], cwd=root, capture_output=True, timeout=30
            )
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
        return None  # 二进制不在此层审查


def is_allowed(snippet, allow_patterns):
    """命中 allowlist 则跳过：先按正则，失败按字面量。"""
    for p in allow_patterns:
        try:
            if re.search(p, snippet, re.I):
                return True
        except re.error:
            if str(p).lower() in snippet.lower():
                return True
    return False


def scan_text(text):
    """内置扫描：规则 + 熵。返回候选列表。"""
    hits = []
    for name, pattern, level in RULES:
        for m in pattern.finditer(text):
            snippet = m.group(0)
            if any(p.search(snippet) for p in NOISE_SNIPPETS):
                continue
            hits.append({"rule": name, "level": level, "snippet": snippet[:120]})

    for m in ENTROPY_TOKEN.finditer(text):
        tok = m.group(0)
        if is_noise(tok):
            continue
        if not (set(tok) & B64_CHARS):
            continue
        if not re.search(r"[A-Za-z]", tok):
            continue
        entropy = shannon(tok)
        if entropy >= ENTROPY_BLOCK:
            hits.append({"rule": "高熵随机串", "level": "block",
                         "snippet": tok[:120], "entropy": round(entropy, 2)})
        elif entropy >= ENTROPY_WARN and re.search(r"[a-z]", tok) and re.search(r"[A-Z]", tok):
            hits.append({"rule": "疑似随机串", "level": "warn",
                         "snippet": tok[:120], "entropy": round(entropy, 2)})
    return hits


# 片段级噪音（避免把示例占位符当密钥）
NOISE_SNIPPETS = [
    re.compile(r"(?i)example|dummy|placeholder|your[_-]?key|xxx{3,}|<[^>]+>"),
    re.compile(r"(?i)test[_-]?token|fake[_-]?key"),
]


def run_gitleaks(root, files):
    """用 gitleaks 扫描给定文件（仅本地文件，需存在于工作区）。"""
    if not shutil.which("gitleaks") or not files:
        return None
    local = [f for f in files if os.path.exists(os.path.join(root, f))]
    if not local:
        return None
    try:
        r = subprocess.run(
            ["gitleaks", "detect", "--no-banner", "--redact", "--report-format", "json",
             "--report-path", "-", "--source", "."],
            cwd=root, capture_output=True, text=True, timeout=180,
        )
        payload = r.stdout.strip()
        if not payload:
            return []
        data = json.loads(payload)
        out = []
        for item in data if isinstance(data, list) else []:
            f = (item.get("File") or "").lstrip("./")
            if f not in local:
                continue
            out.append({
                "rule": item.get("RuleID") or "gitleaks",
                "level": "block",
                "snippet": (item.get("Match") or "")[:120],
                "file": f,
                "line": item.get("StartLine"),
            })
        return out
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None


def main():
    ap = argparse.ArgumentParser(description="密钥扫描")
    ap.add_argument("--manifest", required=True, help="文件清单 JSON")
    ap.add_argument("--out", default="secret.json", help="输出 JSON")
    ap.add_argument("--no-gitleaks", action="store_true", help="禁用 gitleaks")
    args = ap.parse_args()

    man = read_manifest(args.manifest)
    root, files = man["root"], man["files"]

    engine = "builtin"
    candidates = []

    gl = None if args.no_gitleaks else run_gitleaks(root, [f["path"] for f in files])
    if gl is not None:
        engine = "gitleaks+builtin"
        candidates.extend(gl)

    for item in files:
        text = read_content(root, item["path"], item["source"])
        if text is None:
            continue
        for h in scan_text(text):
            h.setdefault("file", item["path"])
            candidates.extend([h])

    # allowlist：读被检查仓库根目录的 config.json，过滤已确认的误报
    allow = []
    cfg_path = os.path.join(root, "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
            allow = ((cfg.get("allowlist") or {}).get("patterns")) or []
        except (json.JSONDecodeError, OSError):
            allow = []
    if allow:
        candidates = [c for c in candidates if not is_allowed(c.get("snippet", ""), allow)]

    # 去重：同文件同片段只留一条
    seen, unique = set(), []
    for c in candidates:
        key = (c.get("file", ""), c.get("snippet", ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)

    for c in unique:
        c.setdefault("line", None)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"engine": engine, "candidates": unique}, f, ensure_ascii=False, indent=2)

    blocks = [c for c in unique if c["level"] == "block"]
    warns = [c for c in unique if c["level"] == "warn"]
    print(f"[密钥] 引擎={engine} 阻断={len(blocks)} 警告={len(warns)}")
    if not shutil.which("gitleaks"):
        print("  提示：未安装 gitleaks，当前用内置熵检测兜底；可选 brew install gitleaks 增强")


if __name__ == "__main__":
    sys.exit(main())