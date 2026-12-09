#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${KARTE2_SRC:-/Volumes/ファイル/カルテ}"
DEST="${KARTE2_DEST:-$REPO_DIR/karte2}"
LOCK_DIR="$REPO_DIR/logs/karte2_sync.lock"
DRY_RUN=""
PROGRESS_FLAG=""
QUIET_IF_UNMOUNTED=0
REINDEX=0

usage() {
  cat <<EOF
Usage: $0 [OPTIONS]

共有フォルダ上のカルテ2号用紙PDF（$SRC）をローカル複製先（$DEST）へ片方向増分同期します。
原本側には一切書き込み・削除を行いません。

Options:
  --dry-run             実コピーを行わず転送予定の統計のみ表示
  --progress            転送中の進捗表示を有効化
  --quiet-if-unmounted  共有フォルダ未マウント時はエラー終了せずスキップ
  --reindex             同期完了後に build_search_index.py を自動増分実行
  -h, --help            このヘルプを表示
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN="--dry-run"
      shift
      ;;
    --progress)
      PROGRESS_FLAG="--progress"
      shift
      ;;
    --quiet-if-unmounted)
      QUIET_IF_UNMOUNTED=1
      shift
      ;;
    --reindex)
      REINDEX=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

mkdir -p "$REPO_DIR/logs"

# 多重起動防止ロック
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  prev_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
  if [[ -n "$prev_pid" ]] && kill -0 "$prev_pid" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Another karte2 sync is already running (PID: $prev_pid). Skipping."
    exit 0
  fi
  if [[ -z "$prev_pid" ]]; then
    lock_mtime="$(stat -f %m "$LOCK_DIR" 2>/dev/null || echo 0)"
    now_epoch="$(date +%s)"
    if [[ "$lock_mtime" -gt 0 && $((now_epoch - lock_mtime)) -lt 10 ]]; then
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] Another karte2 sync is starting up. Skipping."
      exit 0
    fi
  fi
  rm -rf "$LOCK_DIR"
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Lock acquired concurrently by another process. Skipping."
    exit 0
  fi
fi
echo "$$" > "$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

# 同期元が /Volumes/<ShareName>/... の場合、実際にマウントされているか検証
if [[ "$SRC" == /Volumes/* ]]; then
  VOL_NAME="$(echo "$SRC" | awk -F/ '{print $3}')"
  VOL_ROOT="/Volumes/$VOL_NAME"
  if ! mount | grep -Fq " on $VOL_ROOT ("; then
    if [[ "$QUIET_IF_UNMOUNTED" -eq 1 ]]; then
      echo "[$(date '+%Y-%m-%d %H:%M:%S')] Source volume '$VOL_ROOT' is not mounted. Skipped karte2 sync."
      exit 0
    fi
    echo "ERROR: Source volume '$VOL_ROOT' is NOT mounted! Aborting." >&2
    mount | grep "/Volumes/" >&2 || true
    exit 1
  fi
fi

if [[ ! -d "$SRC" ]]; then
  if [[ "$QUIET_IF_UNMOUNTED" -eq 1 ]]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Source directory '$SRC' does not exist. Skipped karte2 sync."
    exit 0
  fi
  echo "ERROR: Source directory '$SRC' does not exist!" >&2
  exit 1
fi

if ! ls -1 "$SRC" >/dev/null 2>&1; then
  if [[ "$QUIET_IF_UNMOUNTED" -eq 1 ]]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Cannot read '$SRC' (macOS Full Disk Access required for launchd: grant FDA to /bin/bash and /usr/bin/rsync, or run manually from Terminal). Skipped."
    exit 0
  fi
  echo "ERROR: Cannot read '$SRC' (permission denied / macOS TCC). Grant Full Disk Access or check share permissions." >&2
  exit 1
fi

if [[ -z "$DRY_RUN" ]]; then
  mkdir -p "$DEST"
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Syncing Karte2 PDFs -> $DEST ${DRY_RUN:+(DRY RUN)}"
# PII（患者氏名を含むファイル名・パス）を標準出力へ露出させないため -v は付けず --stats のみ使用
RSYNC_OPTS=(-rlptDh --modify-window=2 --stats)
[[ -n "$PROGRESS_FLAG" ]] && RSYNC_OPTS+=("$PROGRESS_FLAG")
[[ -n "$DRY_RUN" ]] && RSYNC_OPTS+=("$DRY_RUN")

rsync "${RSYNC_OPTS[@]}" \
  --exclude '.DS_Store' \
  --exclude '._*' \
  "$SRC/" "$DEST/"

if [[ -z "$DRY_RUN" ]]; then
  /usr/bin/python3 - "$DEST" <<'PY'
import os, sys

dest = sys.argv[1]
patient_dirs = 0
pdf_count = 0
total_bytes = 0

for e1 in os.scandir(dest):
    if not e1.is_dir() or e1.name.startswith("."):
        continue
    for e2 in os.scandir(e1.path):
        if not e2.is_dir() or e2.name.startswith("."):
            continue
        for e3 in os.scandir(e2.path):
            if not e3.is_dir() or e3.name.startswith("."):
                continue
            patient_dirs += 1
            for f in os.scandir(e3.path):
                if f.is_file() and f.name.lower().endswith(".pdf") and not f.name.startswith("."):
                    pdf_count += 1
                    try:
                        total_bytes += f.stat().st_size
                    except OSError:
                        pass

print(f"Verified karte2 local mirror: {patient_dirs:,} patient folders, {pdf_count:,} PDFs, {total_bytes:,} bytes")
PY

  if [[ "$REINDEX" -eq 1 ]]; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Running incremental search index update..."
    /usr/bin/python3 -u "$REPO_DIR/scripts/build_search_index.py" \
      --out-root "$REPO_DIR" \
      --karte-dir "$DEST" \
      --db "$REPO_DIR/bcp_search_index.db"
  fi
fi

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Karte2 sync completed."
