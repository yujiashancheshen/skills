#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公司/内部系统/人名 检测：种子 -> 变体展开 -> 归一化匹配 -> 分级。

设计要点（避免"白名单式硬编码"的维护地狱）：
- 只需维护种子；大小写、分隔符、域名后缀等机械变体由本脚本展开。
- 短种子（归一化后 < short_seed_min_length）只做词边界匹配并降级为 warn，压误报。

用法：
  python3 sensitive_scan.py --manifest manifest.json --out sensitive.json
  python3 sensitive_scan.py --manifest manifest.json --config config.json --out x.json
"""

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys

# 归一化时丢弃的分隔符
SEP_RE = re.compile(r"[-_.\s/\\]+")
# 短种子匹配的词边界：前后不能是字母数字
BOUNDARY = ("(?<![A-Za-z0-9])", "(?![A-Za-z0-9])")

DOMAIN_SUFFIXES = [".com", ".com.cn", ".cn", ".cc", ".internal", ".local", ".corp", ".io"]
# 生成域名变体时用的前缀（避免为中文种子生成无意义域名）
ASCII_SEED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def normalize(s):
    return SEP_RE.sub("", s).lower()


def expand_variants(item):
    """把一条配置展开成变体集合：{变体字符串: 是否短种子}。"""
    seed = (item.get("seed") or "").strip()
    if not seed:
        return {}
    out = {}

    def add(v):
        v = v.strip()
        if v:
            out[v] = len(normalize(v)) < 4

    base_forms = [seed] + list(item.get("aliases") or [])
    for b in base_forms:
        add(b)
        add(b.lower())
        add(b.upper())
        # 分隔符变体
        if re.search(r"[-_.]", b):
            add(re.sub(r"[-_.]", "", b))
            add(re.sub(r"[-_.]", "-", b))
            add(re.sub(r"[-_.]", "_", b))
        # 域名后缀（仅 ASCII 种子，避免中文 + .com 的噪音）
        if ASCII_SEED.match(b) and "." not in b:
            for suf in DOMAIN_SUFFIXES:
                add(b + suf)
    return out


def read_content(root, rel, source):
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
        return None


def build_matchers(config, min_short):
    """按类别构建匹配器列表：[(category, item_level, 正则, 显示名)]。"""
    matchers = []
    opts = config.get("options") or {}
    min_short = int(opts.get("short_seed_min_length", min_short))

    for cat in ("org", "internal", "person", "domain"):
        for item in config.get(cat) or []:
            variants = expand_variants(item)
            if not variants:
                continue
            level = item.get("level") or ("warn" if cat == "person" else "block")
            for variant, is_short in variants.items():
                norm_v = normalize(variant)
                if not norm_v:
                    continue
                # 短变体：加词边界
                if is_short:
                    pat = re.compile(BOUNDARY[0] + re.escape(variant) + BOUNDARY[1], re.I)
                    eff_level = "warn"  # 短词一律降级
                else:
                    pat = re.compile(re.escape(variant), re.I)
                    eff_level = level
                matchers.append({
                    "category": cat, "level": eff_level,
                    "pattern": pat, "show": item.get("seed") or variant,
                    "variant": variant,
                })

    email_domains = []
    for item in config.get("email_domain") or []:
        seed = (item.get("seed") or "").strip().lower()
        if not seed:
            continue
        email_domains.append({
            "category": "email_domain",
            "level": item.get("level") or "warn",
            "pattern": re.compile(r"@[A-Za-z0-9.-]*" + re.escape(seed), re.I),
            "show": seed, "variant": seed,
        })

    return matchers + email_domains


def ip_matchers(config):
    out = []
    for cidr in config.get("ip_ranges") or []:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        out.append({
            "category": "ip", "level": "warn",
            "net": net, "show": cidr,
            "pattern": re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
        })
    return out


def allowed(snippet, allow_patterns):
    for p in allow_patterns:
        try:
            if re.search(p, snippet, re.I):
                return True
        except re.error:
            if p.lower() in snippet.lower():
                return True
    return False


def scan_text(text, matchers, ip_m, allow_patterns):
    hits = []
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        if len(line) > 4000:
            line = line[:4000]
        for m in matchers:
            found = m["pattern"].search(line)
            if not found:
                continue
            snippet = found.group(0)
            if allowed(snippet, allow_patterns):
                continue
            hits.append({
                "category": m["category"], "level": m["level"],
                "seed": m["show"], "variant": m["variant"],
                "line": lineno, "snippet": snippet[:120],
            })
        for im in ip_m:
            for found in im["pattern"].finditer(line):
                try:
                    ip = ipaddress.ip_address(found.group(0))
                except ValueError:
                    continue
                if ip in im["net"]:
                    hits.append({
                        "category": "ip", "level": "warn", "seed": im["show"],
                        "variant": found.group(0), "line": lineno,
                        "snippet": found.group(0),
                    })
    return hits


def main():
    ap = argparse.ArgumentParser(description="公司/人名敏感信息检测")
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--out", default="sensitive.json")
    args = ap.parse_args()

    with open(args.manifest, encoding="utf-8") as f:
        man = json.load(f)
    root, files = man["root"], man["files"]

    if not os.path.exists(args.config):
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump({"skipped": "no config.json", "candidates": []}, f, ensure_ascii=False)
        print("[敏感词] 未找到 config.json，跳过（先运行 --init 生成）")
        return 0

    with open(args.config, encoding="utf-8") as f:
        config = json.load(f)

    matchers = build_matchers(config, 4)
    ip_m = ip_matchers(config)
    allow = ((config.get("allowlist") or {}).get("patterns")) or []

    candidates = []
    for item in files:
        text = read_content(root, item["path"], item["source"])
        if text is None:
            continue
        for h in scan_text(text, matchers, ip_m, allow):
            h["file"] = item["path"]
            candidates.append(h)

    # 去重
    seen, unique = set(), []
    for c in candidates:
        key = (c["file"], c["line"], c["category"], c["seed"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(c)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"candidates": unique}, f, ensure_ascii=False, indent=2)

    blocks = [c for c in unique if c["level"] == "block"]
    warns = [c for c in unique if c["level"] == "warn"]
    print(f"[敏感词] 种子 {len(matchers) + len(ip_m)} 条匹配器，阻断={len(blocks)} 警告={len(warns)}")


if __name__ == "__main__":
    sys.exit(main())