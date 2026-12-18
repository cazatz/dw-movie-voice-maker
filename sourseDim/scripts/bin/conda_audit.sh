#!/usr/bin/env bash
# ============================================================================
# conda_audit.sh —— 审计 instance/envs/{web,ffmpeg,vc} 对共享 conda 的残留依赖
#
# 背景：公司清理服务器上的 anaconda / Miniconda（含共享 /home/public/miniconda3）。
#       本项目三个前缀当初用共享 conda 以 -c conda-forge 创建，需确认：
#         (a) 是否存在指向环境目录之外（尤其 miniconda3）的软链接；
#         (b) python / ffmpeg 的动态依赖是否解析到 miniconda3；
#         (c) conda-meta 中非 conda-forge 渠道包数量（应为 0）。
#
# 用法：
#   bash conda_audit.sh          # 只读审计（默认，不写任何文件）
#   bash conda_audit.sh --fix    # 实体化外部软链接：cp 到同目录临时文件后 mv 原子替换
#                                #（运行中进程持旧 inode，不受影响；不停服务）
#                                # 目录型链接：rename(2) 不允许目录覆盖软链接，故先摘掉
#                                # 链接本身再 mv 副本到位，失败自动回滚为原软链接。
#
# 退出码：0 = 无残留；1 = 仍有残留（--fix 后复检未清零）；2 = 参数错误
# 红线：只写 $INST/envs 内部；绝不改动共享 /home/public/miniconda3 与他人环境；无 sudo。
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

FIX=0
for a in "$@"; do
  case "$a" in
    --fix) FIX=1 ;;
    -h|--help) say "用法：bash conda_audit.sh [--fix]"; exit 0 ;;
    *) err "未知参数：$a"; exit 2 ;;
  esac
done

ENVS_DIR="$INST/envs"
PREFIX_NAMES=(web ffmpeg vc)

EXTERNAL=()   # "link|target"
BROKEN=()     # 目标缺失的外部软链接（无法实体化）
LDD_SHARED=() # "binary -> miniconda3 路径"
LDD_SKIPPED=0
NONFORGE=0
META_MISSING=0

collect_links() {
  local P="$1" link tgt raw
  while IFS= read -r link; do
    [ -n "$link" ] || continue
    raw="$(readlink "$link" 2>/dev/null || true)"
    tgt="$(readlink -f "$link" 2>/dev/null || true)"
    if [ -z "$tgt" ] || [ ! -e "$tgt" ]; then
      BROKEN+=("$link -> $raw")
      continue
    fi
    case "$tgt" in "$P"/*) continue ;; esac   # 前缀内部相对链接：正常
    EXTERNAL+=("$link|$tgt")
  done < <(find "$P" -type l -print 2>/dev/null)
}

collect_ldd() {
  local P="$1"; shift
  local f line path
  if ! command -v ldd >/dev/null 2>&1; then
    LDD_SKIPPED=1
    return 0
  fi
  for f in "$@"; do
    [ -e "$f" ] || continue
    while IFS= read -r line; do
      path="${line##*=> }"
      path="${path%% (*}"
      case "$path" in /*) ;; *) continue ;; esac
      case "$path" in "$P"/*) continue ;; esac
      case "$path" in
        *miniconda3*|*anaconda*|*/conda/pkgs/*) LDD_SHARED+=("$f -> $path") ;;
      esac
    done < <(ldd "$f" 2>/dev/null)
  done
}

collect_meta() {
  local out
  out="$("$PY" - "$@" <<'PY' 2>/dev/null
import json, os, sys
for p in sys.argv[1:]:
    d = os.path.join(p, "conda-meta")
    if not os.path.isdir(d):
        print("META_MISSING %s" % p); continue
    total = bad = ana = 0
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".json"):
            continue
        try:
            j = json.load(open(os.path.join(d, fn), encoding="utf-8"))
        except Exception:
            print("NONFORGE %s %s (conda-meta 不可解析)" % (p, fn)); bad += 1; continue
        total += 1
        ch = str(j.get("channel") or "")
        url = str(j.get("url") or "")
        if "conda-forge" not in ch and "conda-forge" not in url:
            bad += 1
            print("NONFORGE %s %s==%s channel=%s" % (p, j.get("name"), j.get("version"), ch or url))
        if "anaconda.org" in ch or "anaconda.org" in url:
            ana += 1
    print("META %s total=%d nonforge=%d anaconda_url=%d" % (p, total, bad, ana))
PY
)"
  printf '%s\n' "$out"
  NONFORGE=$(( NONFORGE + $(printf '%s\n' "$out" | grep -c '^NONFORGE ' || true) ))
  META_MISSING=$(( META_MISSING + $(printf '%s\n' "$out" | grep -c '^META_MISSING ' || true) ))
}

audit_all() {
  EXTERNAL=(); BROKEN=(); LDD_SHARED=(); LDD_SKIPPED=0; NONFORGE=0; META_MISSING=0
  local names=() dirs=() n P
  for n in "${PREFIX_NAMES[@]}"; do
    P="$ENVS_DIR/$n"
    if [ -d "$P" ]; then
      names+=("$n"); dirs+=("$P")
      collect_links "$P"
    else
      warn "前缀不存在，跳过：$P"
    fi
  done
  if [ "${#dirs[@]}" -eq 0 ]; then
    err "没有可审计的前缀：$ENVS_DIR"; exit 2
  fi
  # (b) 动态依赖：web 的 python3.* 与 ffmpeg 的 ffmpeg
  local f
  for P in "${dirs[@]}"; do
    case "$(basename "$P")" in
      web)
        local pys=()
        for f in "$P"/bin/python3 "$P"/bin/python3.[0-9]*; do
          case "$f" in *-config) continue ;; esac
          [ -e "$f" ] && pys+=("$f")
        done
        [ "${#pys[@]}" -gt 0 ] && collect_ldd "$P" "${pys[@]}"
        ;;
      ffmpeg)
        collect_ldd "$P" "$P/bin/ffmpeg"
        ;;
    esac
  done
  # (c) conda-meta 渠道
  collect_meta "${dirs[@]}"
}

print_findings() {
  local e
  say "-- (a) 外部软链接 --"
  if [ "${#EXTERNAL[@]}" -eq 0 ]; then
    ok "无指向环境目录之外的软链接"
  else
    for e in "${EXTERNAL[@]}"; do
      case "${e#*|}" in
        *miniconda3*|*anaconda*) err "SHARED  ${e%%|*} -> ${e#*|}" ;;
        *) warn "EXTERNAL ${e%%|*} -> ${e#*|}" ;;
      esac
    done
  fi
  if [ "${#BROKEN[@]}" -gt 0 ]; then
    for e in "${BROKEN[@]}"; do warn "BROKEN（目标缺失，无法实体化） $e"; done
  fi
  say "-- (b) 动态依赖（ldd）--"
  if [ "$LDD_SKIPPED" = "1" ]; then
    warn "ldd 不可用，本项跳过（非 Linux 或最小化系统）"
  elif [ "${#LDD_SHARED[@]}" -eq 0 ]; then
    ok "python / ffmpeg 的依赖未解析到 miniconda3"
  else
    for e in "${LDD_SHARED[@]}"; do err "LDD_SHARED $e"; done
  fi
  say "-- (c) conda-meta 渠道 --"
  if [ "$NONFORGE" -eq 0 ]; then
    ok "非 conda-forge 渠道包 = 0"
  else
    err "非 conda-forge 渠道包 = $NONFORGE（见上方 NONFORGE 行）"
  fi
  [ "$META_MISSING" -gt 0 ] && warn "有 $META_MISSING 个前缀缺 conda-meta（非 conda 创建？）"
  say "说明：conda-meta 里的 channel/url 含 conda.anaconda.org 字样属历史元数据，运行时不访问该域名。"
}

fix_links() {
  local e link tgt dir base tmp fixed=0 skipped=0
  say "-- 实体化外部软链接（cp → 同目录临时文件 → mv 原子替换）--"
  for e in ${EXTERNAL[@]+"${EXTERNAL[@]}"}; do
    link="${e%%|*}"; tgt="${e#*|}"
    case "$link" in "$ENVS_DIR"/*) ;; *) warn "越界，拒绝写入：$link"; skipped=$((skipped+1)); continue ;; esac
    if [ ! -e "$tgt" ]; then warn "目标缺失，跳过：$link"; skipped=$((skipped+1)); continue; fi
    dir="$(dirname "$link")"; base="$(basename "$link")"
    tmp="$dir/.conda-audit-fix.$base.$$"
    if [ -d "$tgt" ]; then
      # 目录链接：rename(2) 不允许用目录覆盖软链接（ENOTDIR），故先摘掉链接本身
      #（只删链接，不动共享目标），再把副本 mv 到位；失败则回滚为原软链接。
      if cp -a "$tgt" "$tmp"; then
        rm -f "$link"
        if mv -T -f "$tmp" "$link"; then
          ok "实体化目录链接 $link"; fixed=$((fixed+1))
        else
          ln -s "$tgt" "$link"; rm -rf "$tmp"
          err "实体化失败（已回滚为原软链接） $link"; skipped=$((skipped+1))
        fi
      else
        rm -rf "$tmp"; err "复制失败 $link"; skipped=$((skipped+1))
      fi
    else
      if cp -p "$tgt" "$tmp" && mv -f "$tmp" "$link"; then
        ok "实体化 $link"; fixed=$((fixed+1))
      else
        rm -f "$tmp"; err "实体化失败 $link"; skipped=$((skipped+1))
      fi
    fi
  done
  say "实体化完成：成功 $fixed，跳过 $skipped（未触碰共享 miniconda3）"
}

say "== conda 残留审计（$( [ "$FIX" = "1" ] && echo '修复模式 --fix' || echo '只读模式' )）=="
say "ENVS=$ENVS_DIR  PY=$PY"
audit_all
print_findings

if [ "$FIX" = "1" ] && [ "${#EXTERNAL[@]}" -gt 0 ]; then
  fix_links
  say "-- 修复后复检 --"
  audit_all
  print_findings
fi

LEFT=$(( ${#EXTERNAL[@]} + ${#LDD_SHARED[@]} + NONFORGE ))
say "================================================="
if [ "$LEFT" -eq 0 ]; then
  ok "审计通过：无外部软链接 / 无 miniconda3 动态依赖 / 非 conda-forge 包 = 0"
  exit 0
fi
err "仍有 $LEFT 项残留（外部软链接 ${#EXTERNAL[@]}，ldd 指向共享 ${#LDD_SHARED[@]}，非 conda-forge 包 $NONFORGE）"
[ "$FIX" = "0" ] && say "提示：软链接类残留可执行 bash $SELF_DIR/conda_audit.sh --fix（原子替换，不停服务）"
exit 1
