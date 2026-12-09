#!/usr/bin/env python3
"""Weekday 21:00 BCP sync, missed-slot/reboot detector, double backup, and mail alert runner.

Responsibilities:
1. Detect macOS reboot (kern.boottime change) and missed weekday 21:00 sync slots.
2. When scheduled (weekday >=20:50), forced, rebooted, missed-slot, or recovering from error:
   - Wait for SMB/external volumes if just rebooted.
   - Run scripts/sync_karte2.sh --reindex (incremental Karte2 sync + SQLite FTS5 update).
   - Verify zero missed diffs across source NAS, local karte2/, and bcp_search_index.db.
   - Run double backup via scripts/sync_to_nas.sh to NAS (/Volumes/Backup) and HDD (/Volumes/篠永安秀).
   - Check local search server health on http://127.0.0.1:8420/api/stats (bypassing proxies).
3. Send PII-free reminder/failure email via scripts/notify_mail.py on reboot, missed slots,
   any step failure/mismatch, or recovery from prior error.
"""

import argparse
import datetime
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from notify_mail import send_alert_email  # noqa: E402

KARTE_SRC = Path(os.environ.get("KARTE2_SRC", "/Volumes/ファイル/カルテ"))
KARTE_LOCAL = Path(os.environ.get("KARTE2_DEST", str(REPO_DIR / "karte2")))
NAS_DEST = os.environ.get("BCP_NAS_DEST", "/Volumes/Backup/Karte-BCP-Local")
HDD_DEST = os.environ.get("BCP_HDD_DEST", "/Volumes/篠永安秀/Karte-BCP-Local")
DB_PATH = Path(os.environ.get("BCP_DB_PATH", str(REPO_DIR / "bcp_search_index.db")))
LOG_DIR = REPO_DIR / "logs"
STATE_PATH = LOG_DIR / "sync_state.json"
LOCK_DIR = LOG_DIR / "daily_bcp_sync.lock"
SERVER_PORT = int(os.environ.get("BCP_PORT", "8420"))

SLOT_TOLERANCE = datetime.timedelta(minutes=10)


def local_now() -> datetime.datetime:
    return datetime.datetime.now().astimezone()


def parse_iso(ts: Optional[str]) -> Optional[datetime.datetime]:
    if not ts:
        return None
    try:
        dt = datetime.datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=local_now().tzinfo)
        return dt
    except Exception:
        return None


def get_boot_time() -> Tuple[Optional[int], str]:
    try:
        proc = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        m = re.search(r"sec\s*=\s*(\d+)", proc.stdout or "")
        if m:
            epoch = int(m.group(1))
            iso = datetime.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")
            return epoch, iso
    except Exception:
        pass
    return None, ""


def compute_missed_slots(
    last_success_dt: Optional[datetime.datetime],
    now_dt: datetime.datetime,
) -> List[str]:
    """Return weekday (Mon-Fri) 21:00 slots strictly between last_success_dt+10m and now_dt-10m."""
    if last_success_dt is None:
        return []
    tz = now_dt.tzinfo
    if last_success_dt.tzinfo is None:
        last_success_dt = last_success_dt.replace(tzinfo=tz)
    else:
        last_success_dt = last_success_dt.astimezone(tz)

    start_bound = last_success_dt + SLOT_TOLERANCE
    end_bound = now_dt - SLOT_TOLERANCE
    if end_bound <= start_bound:
        return []

    missed: List[str] = []
    cur_date = start_bound.date()
    end_date = end_bound.date()
    while cur_date <= end_date:
        if cur_date.weekday() < 5:  # Mon=0 .. Fri=4
            slot_dt = datetime.datetime(
                cur_date.year,
                cur_date.month,
                cur_date.day,
                21,
                0,
                0,
                tzinfo=tz,
            )
            if start_bound < slot_dt < end_bound:
                missed.append(slot_dt.strftime("%Y-%m-%d 21:00"))
        cur_date += datetime.timedelta(days=1)
    return missed


def is_scheduled_window_due(
    last_success_dt: Optional[datetime.datetime],
    now_dt: datetime.datetime,
) -> bool:
    """True on weekday >=20:50 if today's 21:00 sync has not succeeded yet."""
    if now_dt.weekday() >= 5:
        return False
    tz = now_dt.tzinfo
    window_start = datetime.datetime(
        now_dt.year, now_dt.month, now_dt.day, 20, 50, 0, tzinfo=tz
    )
    if now_dt < window_start:
        return False
    if last_success_dt is None:
        return True
    last_local = last_success_dt.astimezone(tz) if last_success_dt.tzinfo else last_success_dt.replace(tzinfo=tz)
    return last_local < window_start


def should_run_sync(
    state: Dict[str, Any],
    now_dt: datetime.datetime,
    curr_boot_epoch: Optional[int],
    force: bool = False,
) -> Tuple[bool, bool, List[str], str]:
    """Determine whether to run sync and return (should_run, reboot_detected, missed_slots, reason)."""
    last_success_dt = parse_iso(state.get("last_success_at"))
    prev_boot_epoch = state.get("last_boot_epoch")
    reboot_detected = (
        curr_boot_epoch is not None
        and isinstance(prev_boot_epoch, int)
        and abs(curr_boot_epoch - prev_boot_epoch) > 5
    )
    missed_slots = compute_missed_slots(last_success_dt, now_dt)
    prev_failed = bool(state) and state.get("last_status") != "ok"
    scheduled_due = is_scheduled_window_due(last_success_dt, now_dt)
    first_run = last_success_dt is None

    reasons: List[str] = []
    if force:
        reasons.append("manual_force")
    if reboot_detected:
        reasons.append("reboot_detected")
    if missed_slots:
        reasons.append(f"missed_slots({len(missed_slots)})")
    if prev_failed:
        reasons.append("recover_previous_error")
    if scheduled_due:
        reasons.append("weekday_21_schedule")
    if first_run:
        reasons.append("initial_run")

    return (len(reasons) > 0), reboot_detected, missed_slots, ", ".join(reasons) if reasons else "up_to_date"


def acquire_lock() -> bool:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        LOCK_DIR.mkdir()
    except FileExistsError:
        pid_file = LOCK_DIR / "pid"
        prev_pid: Optional[int] = None
        try:
            prev_pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            prev_pid = None
        if prev_pid:
            try:
                os.kill(prev_pid, 0)
                return False
            except OSError:
                pass
        else:
            try:
                if (time.time() - LOCK_DIR.stat().st_mtime) < 10.0:
                    return False
            except OSError:
                pass
        shutil.rmtree(LOCK_DIR, ignore_errors=True)
        try:
            LOCK_DIR.mkdir()
        except FileExistsError:
            return False
    (LOCK_DIR / "pid").write_text(str(os.getpid()), encoding="utf-8")
    return True


def release_lock() -> None:
    shutil.rmtree(LOCK_DIR, ignore_errors=True)


def load_state() -> Dict[str, Any]:
    if not STATE_PATH.is_file():
        return {}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state: Dict[str, Any]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = LOG_DIR / "sync_state.json.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, STATE_PATH)


def count_karte2_pdfs(root: Path) -> Optional[int]:
    if not root.is_dir():
        return None
    count = 0
    try:
        for e1 in os.scandir(root):
            if not e1.is_dir() or e1.name.startswith("."):
                continue
            for e2 in os.scandir(e1.path):
                if not e2.is_dir() or e2.name.startswith("."):
                    continue
                for e3 in os.scandir(e2.path):
                    if not e3.is_dir() or e3.name.startswith("."):
                        continue
                    for f in os.scandir(e3.path):
                        if f.is_file() and f.name.lower().endswith(".pdf") and not f.name.startswith("."):
                            count += 1
        return count
    except OSError:
        return None


def get_db_counts(db_path: Path) -> Tuple[Optional[int], Optional[int], str]:
    if not db_path.is_file():
        return None, None, "DB file not found"
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            k_cnt = conn.execute("SELECT COUNT(*) FROM karte2_docs").fetchone()[0]
            r_cnt = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
            return int(k_cnt), int(r_cnt), "ok"
        finally:
            conn.close()
    except Exception as exc:
        return None, None, f"DB read error: {exc}"


def check_mount_readable(path: Path) -> bool:
    try:
        if not path.is_dir():
            return False
        with os.scandir(path) as it:
            next(it, None)
        return True
    except OSError:
        return False


def volume_root_for(dest_path: str) -> Optional[Path]:
    parts = Path(dest_path).parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        return Path("/Volumes") / parts[2]
    return None


def wait_for_volumes(timeout_sec: int) -> None:
    if timeout_sec <= 0:
        return
    targets: List[Path] = [KARTE_SRC]
    for dest in (NAS_DEST, HDD_DEST):
        v_root = volume_root_for(dest)
        if v_root and v_root not in targets:
            targets.append(v_root)
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if all(check_mount_readable(t) for t in targets):
            return
        time.sleep(5)


def run_cmd_capture(cmd: List[str], timeout_sec: int = 1800) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_DIR),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        return proc.returncode, combined
    except subprocess.TimeoutExpired:
        return 124, f"ERROR: Command timed out after {timeout_sec}s"


def filter_safe_summary_lines(output: str, patterns: Tuple[str, ...]) -> List[str]:
    """Extract only known non-PII statistical/status lines from script output."""
    lines: List[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if any(p in line for p in patterns):
            lines.append(line)
    return lines


def check_search_server(port: int) -> Tuple[bool, str]:
    url = f"http://127.0.0.1:{port}/api/stats"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as resp:
            status = resp.getcode()
            payload = json.loads(resp.read().decode("utf-8"))
        if status != 200:
            return False, f"HTTP {status}"
        if not payload.get("read_only"):
            return False, "read_only flag missing"
        meta = payload.get("meta", {})
        return True, (
            f"HTTP 200 (patients={meta.get('total_patients', '?')}, "
            f"receipts={meta.get('total_files', '?')}, "
            f"karte2={meta.get('total_karte_files', '?')}, "
            f"karte_live={payload.get('karte_live_available')})"
        )
    except Exception as exc:
        return False, f"unreachable ({type(exc).__name__}: {exc})"


def build_mail_content(
    host: str,
    now_dt: datetime.datetime,
    reboot_detected: bool,
    prev_boot_iso: str,
    curr_boot_iso: str,
    missed_slots: List[str],
    last_success_prev: Optional[str],
    prev_status: str,
    step_results: Dict[str, Any],
    overall_ok: bool,
) -> Tuple[str, str]:
    if not overall_ok:
        subject = f"[Karte-BCP 障害アラート] 同期・バックアップ異常検知 ({host})"
    elif reboot_detected or missed_slots:
        subject = f"[Karte-BCP 再起動・同期復旧リマインド] ({host})"
    else:
        subject = f"[Karte-BCP 復旧通知] 同期・ダブルバックアップ正常完了 ({host})"

    lines = [
        "Karte-BCP-Local 自動同期・バックアップ監視レポート",
        f"実行時刻        : {now_dt.isoformat(timespec='seconds')}",
        f"稼働ホスト      : {host}",
        f"総合判定        : {'正常復旧 / 完了 (OK)' if overall_ok else '異常検知 (要確認)'}",
        f"前回成功日時    : {last_success_prev or '(初回または未記録)'}",
        "",
        "【1. 電源断・再起動・取りこぼし検知】",
        f"- PC再起動検知  : {'あり' if reboot_detected else 'なし'}"
        + (f" (前回起動: {prev_boot_iso or '不明'} -> 今回起動: {curr_boot_iso or '不明'})" if reboot_detected else ""),
        f"- 平日21:00欠損 : {len(missed_slots)} 件"
        + (f" ({', '.join(missed_slots)})" if missed_slots else ""),
        f"- 前回実行状態  : {prev_status or '初回'}",
        "",
        "【2. 各ステップ実行結果（件数・統計のみ / PII非含有）】",
        f"- カルテ2号同期＆Index更新 : {'OK' if step_results['karte2_sync_ok'] else 'NG'} ({step_results['karte2_sync_detail']})",
        f"- 差分取りこぼし照合       : {'OK' if step_results['verify_ok'] else 'NG'} "
        f"(NAS原本={step_results['src_pdfs']}件 / ローカル={step_results['local_pdfs']}件 / "
        f"DB={step_results['db_karte_docs']}件 / 抽出エラー={step_results['extract_errors']}件 / レセプト={step_results['db_receipts']}件)",
        f"- NAS同期 ({NAS_DEST}) : {'OK' if step_results['nas_ok'] else 'NG'} ({step_results['nas_detail']})",
        f"- HDD同期 ({HDD_DEST}) : {'OK' if step_results['hdd_ok'] else 'NG'} ({step_results['hdd_detail']})",
        f"- 検索サーバ (:{SERVER_PORT})        : {'OK' if step_results['server_ok'] else 'NG'} ({step_results['server_detail']})",
    ]

    if not overall_ok:
        nas_vol = volume_root_for(NAS_DEST) or Path(NAS_DEST)
        hdd_vol = volume_root_for(HDD_DEST) or Path(HDD_DEST)
        lines.extend([
            "",
            "【3. 推奨される復旧アクション】",
            f"1) ホスト ({host}) で {KARTE_SRC}・{nas_vol}・{hdd_vol} がマウントされているか確認してください。",
            "2) 検索サーバ停止時は `./scripts/manage_server.sh restart` を実行してください。",
            "3) 再同期を実行してください: `/bin/bash scripts/daily_bcp_sync.sh --force`",
        ])

    lines.extend([
        "",
        "※この通知メールには患者個人情報（PII/PHI）は一切含まれていません。",
    ])
    return subject, "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Karte-BCP-Local daily weekday 21:00 sync & alert runner")
    parser.add_argument("--force", action="store_true", help="Force sync execution regardless of schedule window")
    parser.add_argument("--no-mail", action="store_true", help="Suppress email notifications")
    parser.add_argument("--boot-wait-sec", type=int, default=60, help="Seconds to wait for SMB/HDD mounts on reboot (default: 60)")
    args = parser.parse_args()

    now_dt = local_now()
    now_iso = now_dt.isoformat(timespec="seconds")
    host = socket.gethostname()

    if not acquire_lock():
        print(f"[{now_iso}] Another daily_bcp_sync is already running. Skipping.")
        return 0

    try:
        state = load_state()
        curr_boot_epoch, curr_boot_iso = get_boot_time()
        run_needed, reboot_detected, missed_slots, reason = should_run_sync(
            state, now_dt, curr_boot_epoch, force=args.force
        )

        if not run_needed:
            print(
                f"[{now_iso}] No sync required (reason={reason}, "
                f"last_success={state.get('last_success_at')}, last_status={state.get('last_status')})."
            )
            return 0

        print(
            f"[{now_iso}] Starting BCP daily sync (reason={reason}, "
            f"reboot_detected={reboot_detected}, missed_slots={len(missed_slots)})"
        )

        if reboot_detected:
            wait_for_volumes(args.boot_wait_sec)

        # 1. カルテ2号ローカル同期 + 検索インデックス更新
        rc_sync, out_sync = run_cmd_capture(
            ["/bin/bash", str(SCRIPT_DIR / "sync_karte2.sh"), "--reindex"],
            timeout_sec=3600,
        )
        safe_sync_lines = filter_safe_summary_lines(
            out_sync,
            (
                "Number of files:",
                "Number of regular files transferred:",
                "Total file size:",
                "Total transferred file size:",
                "Verified karte2 local mirror:",
                "[Index]",
                "-> Karte2 extracted:",
                "Karte2 sync completed.",
                "ERROR:",
            ),
        )
        extract_errors = 0
        m_err = re.search(r"->\s*Karte2 extracted:.*errors=(\d+)", out_sync)
        if m_err:
            extract_errors = int(m_err.group(1))
        karte2_sync_ok = (rc_sync == 0) and (extract_errors == 0)
        karte2_sync_detail = "; ".join(safe_sync_lines[-3:]) if safe_sync_lines else f"exit={rc_sync}"

        # 2. 差分取りこぼしゼロ照合
        src_pdfs = count_karte2_pdfs(KARTE_SRC)
        local_pdfs = count_karte2_pdfs(KARTE_LOCAL)
        db_karte_docs, db_receipts, db_msg = get_db_counts(DB_PATH)
        verify_ok = (
            src_pdfs is not None
            and local_pdfs is not None
            and db_karte_docs is not None
            and db_receipts is not None
            and db_receipts > 0
            and local_pdfs >= src_pdfs
            and db_karte_docs == local_pdfs
            and extract_errors == 0
        )

        # 3. ダブルバックアップ (NAS + 外付けHDD)
        rc_nas, out_nas = run_cmd_capture(
            ["/bin/bash", str(SCRIPT_DIR / "sync_to_nas.sh"), NAS_DEST],
            timeout_sec=3600,
        )
        nas_lines = filter_safe_summary_lines(out_nas, ("Verified destination:", "ERROR:", "Sync completed:"))
        nas_ok = rc_nas == 0
        nas_detail = nas_lines[-1] if nas_lines else f"exit={rc_nas}"

        rc_hdd, out_hdd = run_cmd_capture(
            ["/bin/bash", str(SCRIPT_DIR / "sync_to_nas.sh"), HDD_DEST],
            timeout_sec=3600,
        )
        hdd_lines = filter_safe_summary_lines(out_hdd, ("Verified destination:", "ERROR:", "Sync completed:"))
        hdd_ok = rc_hdd == 0
        hdd_detail = hdd_lines[-1] if hdd_lines else f"exit={rc_hdd}"

        # 4. 検索サーバヘルスチェック
        server_ok, server_detail = check_search_server(SERVER_PORT)

        overall_ok = karte2_sync_ok and verify_ok and nas_ok and hdd_ok and server_ok

        step_results = {
            "karte2_sync_ok": karte2_sync_ok,
            "karte2_sync_detail": karte2_sync_detail,
            "verify_ok": verify_ok,
            "src_pdfs": src_pdfs if src_pdfs is not None else -1,
            "local_pdfs": local_pdfs if local_pdfs is not None else -1,
            "db_karte_docs": db_karte_docs if db_karte_docs is not None else -1,
            "db_receipts": db_receipts if db_receipts is not None else -1,
            "extract_errors": extract_errors,
            "db_msg": db_msg,
            "nas_ok": nas_ok,
            "nas_detail": nas_detail,
            "hdd_ok": hdd_ok,
            "hdd_detail": hdd_detail,
            "server_ok": server_ok,
            "server_detail": server_detail,
        }

        print(
            f"[{now_iso}] Summary: overall_ok={overall_ok}, "
            f"karte2_sync={karte2_sync_ok}, verify={verify_ok} "
            f"(src={src_pdfs}, local={local_pdfs}, db={db_karte_docs}, err={extract_errors}), "
            f"nas={nas_ok}, hdd={hdd_ok}, server={server_ok}"
        )

        prev_status = str(state.get("last_status", ""))
        prev_boot_iso = str(state.get("last_boot_iso", ""))
        last_success_prev = state.get("last_success_at")
        recovered_from_error = bool(state) and prev_status != "ok" and overall_ok
        should_notify = reboot_detected or bool(missed_slots) or (not overall_ok) or recovered_from_error

        alert_sent = False
        alert_detail = "not_needed"
        if should_notify:
            subject, body = build_mail_content(
                host=host,
                now_dt=now_dt,
                reboot_detected=reboot_detected,
                prev_boot_iso=prev_boot_iso,
                curr_boot_iso=curr_boot_iso,
                missed_slots=missed_slots,
                last_success_prev=last_success_prev,
                prev_status=prev_status,
                step_results=step_results,
                overall_ok=overall_ok,
            )
            if args.no_mail:
                alert_detail = "suppressed(--no-mail)"
                print(f"[{now_iso}] Alert mail suppressed (--no-mail): {subject}")
            else:
                alert_sent, alert_detail = send_alert_email(subject, body)
                print(f"[{now_iso}] Alert mail result: sent={alert_sent}, detail={alert_detail}")

        new_state: Dict[str, Any] = {
            "last_success_at": now_iso if overall_ok else last_success_prev,
            "last_attempt_at": now_iso,
            "last_boot_epoch": curr_boot_epoch if curr_boot_epoch is not None else state.get("last_boot_epoch"),
            "last_boot_iso": curr_boot_iso or state.get("last_boot_iso", ""),
            "last_status": "ok" if overall_ok else "error",
            "consecutive_failures": 0 if overall_ok else int(state.get("consecutive_failures", 0)) + 1,
            "last_reason": reason,
            "last_counts": {
                "source_karte_pdfs": src_pdfs,
                "local_karte_pdfs": local_pdfs,
                "db_karte_docs": db_karte_docs,
                "db_receipts": db_receipts,
                "nas_ok": nas_ok,
                "hdd_ok": hdd_ok,
                "server_ok": server_ok,
            },
            "last_alert_at": now_iso if alert_sent else state.get("last_alert_at"),
            "last_alert_reason": reason if should_notify else state.get("last_alert_reason"),
            "last_alert_detail": alert_detail if should_notify else state.get("last_alert_detail"),
        }
        save_state(new_state)
        return 0 if overall_ok else 1
    finally:
        release_lock()


if __name__ == "__main__":
    raise SystemExit(main())
