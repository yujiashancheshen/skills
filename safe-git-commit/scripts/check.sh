#!/usr/bin/env bash
# 提交前安全检查入口。
#
# 用法：
#   bash scripts/check.sh                 # 默认：仅本次提交范围（staged，空则回退工作区）
#   bash scripts/check.sh --scope repo    # 全局：所有会被 git 管理/推送的内容
#   bash scripts/check.sh --init          # 首次：从 git 元数据挖掘敏感种子
#
# 产出：candidates.json（供模型/人复核）+ 控制台报告。
# 退出码：0=无阻断项；1=存在阻断项；2=环境问题。

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || {
  echo "错误：当前目录不在 git 仓库内" >&2
  exit 2
}

SCOPE="staged"
DO_INIT=0
NO_GITLEAKS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --scope=*)     SCOPE="${1#--scope=}"; shift ;;
    --scope)
      if [ $# -ge 2 ] && [ -n "${2:-}" ]; then
        SCOPE="$2"; shift 2
      else
        echo "错误：--scope 需要值，例如 --scope repo" >&2; exit 2
      fi ;;
    --init)        DO_INIT=1; shift ;;
    --no-gitleaks) NO_GITLEAKS=1; shift ;;
    -h|--help)
      sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "未知参数：${1}（可用 --scope=staged|repo、--init）" >&2; exit 2 ;;
  esac
done

TMP="$(mktemp -d "${TMPDIR:-/tmp}/safe-git-commit.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

# ---- 首次初始化：挖掘种子 ----
if [ "$DO_INIT" -eq 1 ]; then
  python3 "$SCRIPT_DIR/mine_seeds.py" --root "$ROOT" --out "$ROOT/config.suggested.json"
  echo
  echo "请编辑 config.suggested.json：删除误报、补充公司名（org/internal），另存为 config.json"
  exit 0
fi

case "$SCOPE" in
  staged|repo) ;;
  *) echo "错误：--scope 只支持 staged 或 repo" >&2; exit 2 ;;
esac

if [ ! -f "$ROOT/config.json" ] && [ -f "$ROOT/config.example.json" ]; then
  echo "提示：未找到 config.json，敏感词检查将跳过（bash scripts/check.sh --init 可生成）"
fi

# ---- 生成文件清单 ----
python3 - "$ROOT" "$SCOPE" "$TMP/manifest.json" <<'PY'
import json, os, subprocess, sys
root, scope, out = sys.argv[1], sys.argv[2], sys.argv[3]

def git(*args):
    r = subprocess.run(["git", *args], cwd=root, capture_output=True)
    if r.returncode != 0:
        return []
    return [p.decode() for p in r.stdout.split(b"\0") if p.strip()]

files = []
note = ""
if scope == "staged":
    staged = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    if staged:
        files = [{"path": p, "source": "staged"} for p in staged]
        note = "本次暂存内容"
    else:
        wt = git("ls-files", "-m", "-o", "--exclude-standard", "-z")
        files = [{"path": p, "source": "worktree"} for p in wt]
        note = "暂存区为空，改查工作区未提交内容"
else:
    tracked = git("ls-files", "-z")
    untracked = git("ls-files", "-o", "--exclude-standard", "-z")
    seen, merged = set(), []
    for p in tracked + untracked:
        if p in seen:
            continue
        seen.add(p)
        merged.append(p)
    files = [{"path": p, "source": "worktree"} for p in merged]
    note = "全仓库已跟踪 + 未忽略的未跟踪文件"

# 排除配置与检查产物本身，避免自我命中
EXCLUDE_NAMES = {"config.json", "config.suggested.json", "candidates.json"}
files = [f for f in files
         if os.path.basename(f["path"]) not in EXCLUDE_NAMES
         and not f["path"].startswith(".git/")]

json.dump({"root": root, "scope": scope, "note": note, "files": files},
          open(out, "w", encoding="utf-8"), ensure_ascii=False)
PY
FILE_COUNT="$(python3 -c "import json,sys;print(len(json.load(open('$TMP/manifest.json'))['files']))")"

echo "=== 提交前检查 ==="
echo "仓库：$ROOT"
echo "范围：${SCOPE}（${FILE_COUNT} 个文件）"
echo

# ---- 密钥扫描 ----
SECRET_ARGS=(--manifest "$TMP/manifest.json" --out "$TMP/secret.json")
[ "$NO_GITLEAKS" -eq 1 ] && SECRET_ARGS+=(--no-gitleaks)
python3 "$SCRIPT_DIR/secret_scan.py" "${SECRET_ARGS[@]}" || echo "  （密钥扫描异常，结果可能不完整）"

# ---- 敏感词扫描 ----
python3 "$SCRIPT_DIR/sensitive_scan.py" \
  --manifest "$TMP/manifest.json" --config "$ROOT/config.json" --out "$TMP/sensitive.json" \
  || echo "  （敏感词扫描异常，结果可能不完整）"

# ---- 路径/本地目录扫描 ----
python3 "$SCRIPT_DIR/path_scan.py" \
  --manifest "$TMP/manifest.json" --config "$ROOT/config.json" --out "$TMP/path.json" \
  || echo "  （路径扫描异常，结果可能不完整）"
echo

# ---- 规范检查 ----
REG_ISSUES="$TMP/regular.json"
python3 - "$ROOT" "$TMP/manifest.json" "$REG_ISSUES" <<'PY'
import json, os, subprocess, sys
root, manifest_path, out = sys.argv[1], sys.argv[2], sys.argv[3]
man = json.load(open(manifest_path, encoding="utf-8"))
issues = []
for item in man["files"]:
    p = item["path"]
    low = p.lower()
    if low.endswith((".env", ".env.local", ".env.production")) or os.path.basename(low).startswith(".env."):
        issues.append({"kind": "环境文件", "level": "block", "file": p})
    if "__pycache__" in p or low.endswith((".pyc", ".pyo")):
        issues.append({"kind": "缓存产物", "level": "warn", "file": p})
    if low.endswith((".map",)) and "/dist/" in low:
        issues.append({"kind": "构建产物", "level": "warn", "file": p})
    full = os.path.join(root, p)
    if os.path.exists(full) and os.path.isfile(full):
        size = os.path.getsize(full)
        if size > 5 * 1024 * 1024:
            issues.append({"kind": "大文件", "level": "warn", "file": p,
                           "note": f"{size/1024/1024:.1f} MB"})
        try:
            with open(full, "rb") as fh:
                fh.read(8000).decode("utf-8")
        except UnicodeDecodeError:
            issues.append({"kind": "二进制文件", "level": "warn", "file": p})
        except OSError:
            pass
json.dump({"issues": issues}, open(out, "w", encoding="utf-8"), ensure_ascii=False)
PY

WHITESPACE="$(git -C "$ROOT" diff --cached --check 2>&1 | head -20 || true)"
REG_COUNT="$(python3 -c "import json;print(len(json.load(open('$REG_ISSUES'))['issues']))")"
echo "[规范] 文件属性问题=$REG_COUNT"

# ---- 合并与报告 ----
python3 - "$TMP" "$ROOT" "$SCOPE" "$FILE_COUNT" "$REG_ISSUES" "$ROOT/candidates.json" <<'PY'
import json, os, sys
tmp, root, scope, count, reg_path, out_path = sys.argv[1:7]
secret = json.load(open(os.path.join(tmp, "secret.json"), encoding="utf-8"))
sensitive = json.load(open(os.path.join(tmp, "sensitive.json"), encoding="utf-8"))
pathfile = os.path.join(tmp, "path.json")
paths = json.load(open(pathfile, encoding="utf-8")) if os.path.exists(pathfile) else {"candidates": []}
regular = json.load(open(reg_path, encoding="utf-8"))

blocks, warns = [], []
for c in secret.get("candidates", []):
    c.setdefault("category", "secret")
    (blocks if c.get("level") == "block" else warns).append(c)
for c in sensitive.get("candidates", []):
    (blocks if c.get("level") == "block" else warns).append(c)
for c in paths.get("candidates", []):
    (blocks if c.get("level") == "block" else warns).append(c)
for c in regular.get("issues", []):
    c.setdefault("category", "regular")
    (blocks if c.get("level") == "block" else warns).append(c)

result = {
    "scope": scope, "file_count": int(count),
    "engine": secret.get("engine"),
    "blocks": blocks, "warns": warns,
}
json.dump(result, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

print()
if blocks:
    print(f"✗ 存在 {len(blocks)} 个阻断项，需处理：")
    for b in blocks[:20]:
        loc = f"{b.get('file','')}:{b['line']}" if b.get("line") else b.get("file", "")
        label = b.get("rule") or b.get("seed") or b.get("kind")
        print(f"  - [{label}] {loc}  {b.get('snippet','')[:60]}")
    if len(blocks) > 20:
        print(f"  …… 其余 {len(blocks)-20} 项见 candidates.json")
else:
    print("✓ 无阻断项")
if warns:
    print(f"! 警告 {len(warns)} 项（不阻断，建议复核）：")
    for w in warns[:10]:
        loc = f"{w.get('file','')}:{w['line']}" if w.get("line") else w.get("file", "")
        label = w.get("rule") or w.get("seed") or w.get("kind")
        print(f"  - [{label}] {loc}")
    if len(warns) > 10:
        print(f"  …… 其余 {len(warns)-10} 项见 candidates.json")
print()
print(f"明细：{out_path}")
sys.exit(1 if blocks else 0)
PY
RC=$?

if [ -n "$WHITESPACE" ]; then
  echo
  echo "! git diff --cached --check 发现空白问题："
  echo "$WHITESPACE" | sed 's/^/  /'
fi

exit $RC