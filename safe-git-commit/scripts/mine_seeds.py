#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 git 元数据与仓库文档中自动挖掘敏感种子，生成 config.suggested.json。

挖掘来源（全部本地、确定、可复现）：
1. git log 的历史作者名与邮箱 -> person / email_domain
2. git config 的当前身份       -> person / email_domain
3. git remote URL 的 host/org  -> org / domain
4. 已跟踪文档里的高频中文专名  -> org / internal（低置信，需人工确认）

用法：
  python3 mine_seeds.py [--root 仓库根] [--out config.suggested.json]
"""

import argparse
import collections
import json
import os
import re
import subprocess
import sys

# 公共邮箱域：不算公司邮箱，作为 person 线索而不是 email_domain
PUBLIC_EMAIL_DOMAINS = {
    "gmail.com", "qq.com", "163.com", "126.com", "outlook.com", "hotmail.com",
    "yahoo.com", "icloud.com", "foxmail.com", "sina.com", "sohu.com", "yeah.net",
}

# 文档挖掘用的停用词：这类词高频但不是敏感专名
STOPWORDS = {
    "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "可以", "需要", "已经",
    "如果", "因为", "所以", "但是", "并且", "或者", "不是", "没有", "一个", "这些",
    "那些", "自己", "现在", "时候", "问题", "情况", "内容", "工作", "使用", "通过",
    "进行", "提供", "支持", "实现", "生成", "检查", "提交", "文件", "目录", "配置",
    "说明", "注意", "要求", "版本", "用户", "系统", "数据", "任务", "结果", "方法",
    "时间", "方式", "信息", "功能", "项目", "团队", "设计", "开发", "测试", "上线",
    "周报", "汇总", "分析", "报告", "文档", "代码", "服务", "接口", "平台", "能力",
    "执行", "输出", "输入", "默认", "当前", "本地", "云端", "仓库", "分支", "变更",
}

# 通用技术词，避免把框架名当公司名
GENERIC_TECH = {
    "python", "javascript", "typescript", "git", "github", "gitlab", "docker",
    "kubernetes", "linux", "macos", "windows", "react", "vue", "node", "npm",
    "readme", "license", "changelog", "json", "yaml", "html", "css", "api",
}


def run(cmd, cwd):
    """执行命令，失败返回空串，不中断整体挖掘。"""
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def git_root(start):
    out = run(["git", "rev-parse", "--show-toplevel"], start).strip()
    return out or start


def mine_authors(root):
    """历史作者名与邮箱：人名与邮箱域的最可靠来源。"""
    out = run(["git", "log", "--all", "--no-merges", "--format=%an|%ae"], root)
    names = collections.Counter()
    emails = collections.Counter()
    for line in out.splitlines():
        if "|" not in line:
            continue
        name, email = line.split("|", 1)
        name, email = name.strip(), email.strip()
        if name:
            names[name] += 1
        if "@" in email:
            emails[email.split("@", 1)[1].lower()] += 1
    return names, emails


def mine_config_identity(root):
    name = run(["git", "config", "user.name"], root).strip()
    email = run(["git", "config", "user.email"], root).strip()
    return name, email


def mine_remotes(root):
    """从 remote URL 提取 host 与 path 段（org）。"""
    out = run(["git", "remote", "-v"], root)
    hosts, orgs = set(), set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        url = parts[1]
        m = re.match(r"(?:https?://|git@|ssh://git@)([^/:]+)[:/]+(.+?)(?:\.git)?$", url)
        if not m:
            continue
        host, path = m.group(1).lower(), m.group(2)
        if host:
            hosts.add(host)
        segs = [s for s in path.split("/") if s]
        if segs:
            orgs.add(segs[0])
    return hosts, orgs


def mine_docs(root, limit=400):
    """扫描已跟踪的文档，统计高频中文专名（2~6 字）。"""
    out = run(["git", "ls-files"], root)
    files = [f for f in out.splitlines() if re.search(r"\.(md|txt|rst|yaml|yml)$", f, re.I)]
    counter = collections.Counter()
    sample = {}
    for rel in files[:limit]:
        full = os.path.join(root, rel)
        try:
            if os.path.getsize(full) > 512 * 1024:
                continue
            with open(full, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
        except OSError:
            continue
        # 抓连续中文串，再切成 2~6 字窗口
        for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text):
            for n in (2, 3, 4, 5, 6):
                for i in range(len(chunk) - n + 1):
                    w = chunk[i:i + n]
                    if w in STOPWORDS:
                        continue
                    counter[w] += 1
                    sample.setdefault(w, rel)
    return counter, sample


def build(root):
    authors, email_domains = mine_authors(root)
    cur_name, cur_email = mine_config_identity(root)
    hosts, orgs = mine_remotes(root)
    words, word_src = mine_docs(root)

    person, person_seen = [], set()

    def add_person(seed, source, confidence, aliases=None):
        key = seed.strip()
        if not key or key.lower() in person_seen:
            return
        if re.fullmatch(r"[a-z0-9._-]+", key.lower()) and key.lower() in GENERIC_TECH:
            return
        person_seen.add(key.lower())
        item = {"seed": key, "source": source, "confidence": confidence, "level": "warn"}
        if aliases:
            item["aliases"] = sorted(set(aliases))
        person.append(item)

    for name, cnt in authors.most_common():
        add_person(name, "git author", "high")
    if cur_name:
        add_person(cur_name, "git config", "high")

    # 作者名与当前身份互为别名（拼音同名的情况）
    alias_pool = [p["seed"] for p in person]
    for p in person:
        others = [a for a in alias_pool if a != p["seed"] and a.lower() not in GENERIC_TECH]
        if others:
            p["aliases"] = sorted(set(p.get("aliases", []) + others))[:6]

    email_domain_items = []
    own_domain = cur_email.split("@", 1)[1].lower() if "@" in cur_email else ""
    for dom, cnt in email_domains.most_common():
        if dom in PUBLIC_EMAIL_DOMAINS:
            continue
        email_domain_items.append({
            "seed": dom, "source": "git author email", "confidence": "high",
            "level": "block" if dom == own_domain else "warn",
        })

    org_items = []
    for org in sorted(orgs):
        if org.lower() in GENERIC_TECH:
            continue
        org_items.append({"seed": org, "source": "git remote", "confidence": "medium",
                          "level": "warn"})
    for host in sorted(hosts):
        if host in {"github.com", "gitlab.com", "gitee.com", "bitbucket.org"}:
            continue
        org_items.append({"seed": host, "source": "git remote host",
                          "confidence": "medium", "level": "block"})

    # 文档高频中文词：阈值调高，只提示不阻断
    doc_items = []
    for w, cnt in words.most_common(80):
        if cnt < 3 or w in STOPWORDS:
            continue
        doc_items.append({
            "seed": w, "source": f"doc frequency ({cnt}x in {word_src.get(w, '')})",
            "confidence": "low", "level": "warn",
        })
        if len(doc_items) >= 25:
            break

    return {
        "_generated_by": "mine_seeds.py",
        "_note": "自动挖掘结果，请删除误报、补充公司名后另存为 config.json",
        "person": person,
        "org": org_items,
        "internal": [],
        "domain": [],
        "email_domain": email_domain_items,
        "ip_ranges": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
        "allowlist": {"patterns": []},
        "doc_candidates": doc_items,
        "options": {"short_seed_min_length": 4, "enable_doc_mining": True},
    }


def main():
    ap = argparse.ArgumentParser(description="挖掘敏感种子")
    ap.add_argument("--root", default=".", help="仓库路径（默认当前目录）")
    ap.add_argument("--out", default="config.suggested.json", help="输出文件")
    args = ap.parse_args()

    root = git_root(os.path.abspath(args.root))
    data = build(root)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"仓库：{root}")
    print(f"建议文件：{os.path.abspath(args.out)}")
    print(f"  人名候选 {len(data['person'])}，组织/域名 {len(data['org'])}，"
          f"邮箱域 {len(data['email_domain'])}，文档专名 {len(data['doc_candidates'])}")
    print("下一步：删除误报、补充公司名种子（org/internal），另存为 config.json")


if __name__ == "__main__":
    sys.exit(main())