#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEFAULT_VOL="/Volumes/Backup"
DEST="${BCP_NAS_DEST:-$DEFAULT_VOL/Karte-BCP-Local}"
DRY_RUN=""
DELETE_FLAG=""
PROGRESS_FLAG=""

usage() {
  cat <<EOF
Usage: $0 [OPTIONS] [DEST_PATH]

作成元Macから院内NAS（SMBマウント先）または外付けHDDへレセプトPDF・マニフェスト・検索DBを片方向同期します。
既定の同期先: $DEST

Options:
  --dry-run    実コピーを行わず転送予定ファイルのみ表示
  --mirror     同期元で削除されたファイルも同期先から削除 (rsync --delete)
  --progress   転送中の進捗表示を有効化
  -h, --help   このヘルプを表示
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN="--dry-run"
      shift
      ;;
    --mirror)
      DELETE_FLAG="--delete"
      shift
      ;;
    --progress)
      PROGRESS_FLAG="--progress"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      DEST="$1"
      shift
      ;;
  esac
done

# /Volumes/<ShareName>/... への書き込み時に、対象ボリュームが実際にマウントされているか検証
if [[ "$DEST" == /Volumes/* ]]; then
  VOL_NAME="$(echo "$DEST" | awk -F/ '{print $3}')"
  VOL_ROOT="/Volumes/$VOL_NAME"
  if ! mount | grep -Fq " on $VOL_ROOT ("; then
    echo "ERROR: Target volume '$VOL_ROOT' is NOT mounted! Aborting to prevent writing to local disk." >&2
    echo "Mounted volumes:" >&2
    mount | grep "/Volumes/" >&2 || true
    exit 1
  fi
fi

# SQLite WAL チェックポイントを実行し、DB単体で整合性が取れた状態にする
DB_PATH="$REPO_DIR/bcp_search_index.db"
if [[ -f "$DB_PATH" && -z "$DRY_RUN" ]]; then
  /usr/bin/python3 -c "
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=15.0)
conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
conn.close()
" "$DB_PATH"
fi

if [[ -z "$DRY_RUN" ]]; then
  mkdir -p "$DEST"
fi

echo "Syncing Karte-BCP-Local -> $DEST ${DRY_RUN:+(DRY RUN)}"
RSYNC_OPTS=(-rlptDh --modify-window=2 --stats)
[[ -n "$PROGRESS_FLAG" ]] && RSYNC_OPTS+=("$PROGRESS_FLAG")
[[ -n "$DRY_RUN" ]] && RSYNC_OPTS+=("$DRY_RUN")
[[ -n "$DELETE_FLAG" ]] && RSYNC_OPTS+=("$DELETE_FLAG")

rsync "${RSYNC_OPTS[@]}" \
  --exclude '.git/' \
  --exclude 'logs/' \
  --exclude 'sync_state.json' \
  --exclude '.env*' \
  --exclude '*.secret' \
  --exclude '*mail_config*.json' \
  --exclude '*mail*.conf' \
  --exclude '*.pid' \
  --exclude '*.tmp' \
  --exclude '*.db-wal' \
  --exclude '*.db-shm' \
  --exclude '*.db-journal' \
  --exclude '.DS_Store' \
  --exclude '._*' \
  --exclude '__pycache__/' \
  --exclude '*.pyc' \
  --exclude 'scripts/pdf_tool' \
  --exclude '.agents/skills/**/pdf_tool' \
  "$REPO_DIR/" "$DEST/"

if [[ -z "$DRY_RUN" ]]; then
  /usr/bin/python3 - "$DEST" <<'PY'
import os, re, sys
dest = sys.argv[1]
months = [
    d for d in os.listdir(dest)
    if os.path.isdir(os.path.join(dest, d)) and re.fullmatch(r"[A-Za-z]+\d+\.\d+", d)
]
pdf_count = 0
for m in months:
    mdir = os.path.join(dest, m)
    pdf_count += sum(1 for f in os.listdir(mdir) if not f.startswith(".") and f.lower().endswith(".pdf"))
db_path = os.path.join(dest, "bcp_search_index.db")
db_size = os.path.getsize(db_path) if os.path.isfile(db_path) else 0
karte_dir = os.path.join(dest, "karte2")
karte_pts = 0
karte_pdfs = 0
if os.path.isdir(karte_dir):
    for e1 in os.scandir(karte_dir):
        if not e1.is_dir() or e1.name.startswith("."):
            continue
        for e2 in os.scandir(e1.path):
            if not e2.is_dir() or e2.name.startswith("."):
                continue
            for e3 in os.scandir(e2.path):
                if not e3.is_dir() or e3.name.startswith("."):
                    continue
                karte_pts += 1
                karte_pdfs += sum(1 for f in os.scandir(e3.path) if f.is_file() and f.name.lower().endswith(".pdf") and not f.name.startswith("."))
print(f"Verified destination: {len(months)} month folders, {pdf_count} receipt PDFs, {karte_pts} karte2 patients ({karte_pdfs} PDFs), DB={db_size:,} bytes")
PY
fi

echo "Sync completed: $DEST"
