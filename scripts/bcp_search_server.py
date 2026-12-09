#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebORCA BCP 院内LAN情報検索・レセプトPDF閲覧 Webサーバ

作成元Mac（または院内ローカルサーバ）上で起動し、同一ネットワーク（LAN / VPN）内の
クライアントPC・タブレットのブラウザから全月レセプトの高速検索・処方履歴閲覧・PDF表示を提供する。
読み取り専用（GET/HEADのみ配信、POSTはローカルからのインデックス更新のみ許可）および
プライベートIP帯制限によりBCPデータを安全に保護する。
"""

import argparse
import datetime
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from build_search_index import (
    JP_ERA_BASE,
    build_index,
    make_karte_doc_key,
    normalize_for_search,
    parse_karte_filename,
)
from export_xc01 import REPO_ROOT as DEFAULT_OUT_ROOT

DEFAULT_KARTE_LIVE_DIR = "/Volumes/ファイル/カルテ"


ALLOWED_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT
]

LOOPBACK_NETWORKS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
]

MODE_COLUMNS = {
    "all": ["pt_num", "name_norm", "birth_norm", "diagnoses_norm", "prescriptions_norm", "clinical_norm"],
    "patient": ["pt_num", "name_norm", "birth_norm"],
    "rx": ["prescriptions_norm"],
    "diag": ["diagnoses_norm"],
    "karte": [],
}

KARTE_MODE_COLUMNS = {
    "all": ["pt_num", "visit_date", "name_norm", "body_norm"],
    "patient": ["pt_num", "name_norm"],
    "karte": ["pt_num", "visit_date", "name_norm", "body_norm"],
}

MONTH_RE = re.compile(r"^[A-Za-z]+\d+\.\d+$")
FILENAME_RE = re.compile(r"^[0-9A-Za-z_.-]+\.pdf$")
PT_NUM_RE = re.compile(r"^[0-9A-Za-z_-]+$")
KARTE_PT_RE = re.compile(r"^\d{1,6}$")
DOC_KEY_RE = re.compile(r"^[0-9a-z_]+$")


def parse_ip(ip_str: str):
    raw = ip_str.split("%")[0].strip()
    addr = ipaddress.ip_address(raw)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def is_ip_in(ip_str: str, networks: list) -> bool:
    try:
        addr = parse_ip(ip_str)
        return any(addr in net for net in networks)
    except ValueError:
        return False


_LAN_URLS_CACHE = {"ts": 0.0, "port": None, "urls": []}
_LAN_URLS_LOCK = threading.Lock()
_LAN_URLS_TTL_SEC = 60.0


def get_lan_urls(port: int) -> list:
    now = time.monotonic()
    with _LAN_URLS_LOCK:
        if (
            _LAN_URLS_CACHE["port"] == port
            and (now - _LAN_URLS_CACHE["ts"]) < _LAN_URLS_TTL_SEC
            and _LAN_URLS_CACHE["urls"]
        ):
            return list(_LAN_URLS_CACHE["urls"])

    urls = []
    try:
        local_host = socket.gethostname()
        if not local_host.endswith(".local"):
            local_host = f"{local_host}.local"
        urls.append(f"http://{local_host}:{port}/")
    except Exception:
        pass
    try:
        out = subprocess.check_output(["ifconfig"], text=True)
        for line in out.splitlines():
            m = re.match(r"^\s*inet\s+(\d+\.\d+\.\d+\.\d+)\s+", line)
            if m:
                ip = m.group(1)
                if not ip.startswith("127.") and not ip.startswith("169.254."):
                    urls.append(f"http://{ip}:{port}/")
    except Exception:
        pass

    with _LAN_URLS_LOCK:
        _LAN_URLS_CACHE["ts"] = now
        _LAN_URLS_CACHE["port"] = port
        _LAN_URLS_CACHE["urls"] = list(urls)
    return urls


def escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def expand_token_variants(tok: str) -> list:
    """西暦・和暦日付の表記ゆれ(1970/01/01, 1970-1-1, 昭45.01.01 等)を展開する。"""
    variants = [tok]
    m_seireki = re.fullmatch(r"(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})", tok)
    if m_seireki:
        try:
            d = datetime.date(int(m_seireki.group(1)), int(m_seireki.group(2)), int(m_seireki.group(3)))
            variants.extend([d.isoformat(), d.strftime("%Y%m%d")])
        except ValueError:
            pass
    m_wareki = re.fullmatch(r"([明大昭平令])(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{1,2})", tok)
    if m_wareki:
        era = m_wareki.group(1)
        yr, mo, day = int(m_wareki.group(2)), int(m_wareki.group(3)), int(m_wareki.group(4))
        base = JP_ERA_BASE.get(era, 0)
        if base:
            try:
                d = datetime.date(base + yr, mo, day)
                variants.extend([f"{era}{yr}.{mo}.{day}", d.isoformat(), d.strftime("%Y%m%d")])
            except ValueError:
                pass
    return list(dict.fromkeys(variants))


class BCPState:
    def __init__(
        self,
        out_root: str,
        db_path: str,
        web_dir: str,
        port: int,
        karte_dir: str = "",
        karte_live_dir: str = DEFAULT_KARTE_LIVE_DIR,
    ):
        self.out_root = os.path.realpath(out_root)
        self.db_path = os.path.abspath(db_path)
        self.web_dir = os.path.realpath(web_dir)
        self.port = port
        self.karte_local_dir = os.path.realpath(karte_dir) if karte_dir else os.path.realpath(os.path.join(self.out_root, "karte2"))
        self.karte_live_dir = os.path.realpath(karte_live_dir) if karte_live_dir else ""
        self._local = threading.local()
        self._reindex_lock = threading.Lock()

    def get_conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA temp_store = MEMORY")
            self._local.conn = conn
        return conn

    def close_thread_conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _has_karte2_tables(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('table', 'view') AND name IN ('karte2_docs', 'karte2_fts')"
        ).fetchone()
        return bool(row and row[0] == 2)

    def _is_dir_readable(self, path: str) -> bool:
        if not path or not os.path.isdir(path):
            return False
        try:
            with os.scandir(path) as it:
                next(it, None)
            return True
        except OSError:
            return False

    @staticmethod
    def _prefer_live_over_local(live_mtime: float, live_bytes: int, local_mtime: float, local_bytes: int) -> bool:
        if local_mtime > live_mtime + 1.0:
            return False
        return (live_mtime > local_mtime + 1.0) or (live_bytes != local_bytes)

    def _patient_karte_dir(self, base_dir: str, p6: str) -> str:
        if not base_dir or len(p6) != 6 or not p6.isdigit():
            return ""
        return os.path.join(base_dir, p6[4:6], p6[2:4], p6)

    def get_stats(self) -> dict:
        conn = self.get_conn()
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        months = [
            dict(r)
            for r in conn.execute(
                """
                SELECT sryym, sryym_sort, file_count, total_pages, total_bytes, rx_count, tenken_count, indexed_at
                FROM month_stats
                ORDER BY sryym_sort DESC
                """
            ).fetchall()
        ]
        karte_months = []
        if self._has_karte2_tables(conn):
            karte_months = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT visit_sryym AS sryym, MAX(visit_sort) AS sryym_sort,
                           COUNT(DISTINCT pt_num) AS patient_count, COUNT(*) AS doc_count
                    FROM karte2_docs
                    WHERE visit_sryym != ''
                    GROUP BY visit_sryym
                    ORDER BY sryym_sort DESC
                    """
                ).fetchall()
            ]
        return {
            "meta": meta,
            "months": months,
            "karte_months": karte_months,
            "karte_local_available": self._is_dir_readable(self.karte_local_dir),
            "karte_live_available": self._is_dir_readable(self.karte_live_dir),
            "lan_urls": get_lan_urls(self.port),
            "read_only": True,
        }

    def search(self, query: str, mode: str = "all", month: str = "", limit: int = 80) -> dict:
        t0 = time.time()
        conn = self.get_conn()
        mode = mode if mode in MODE_COLUMNS else "all"
        limit = max(1, min(int(limit), 300))
        month = month.strip()
        if month and not MONTH_RE.fullmatch(month):
            month = ""
        has_karte = self._has_karte2_tables(conn)

        norm_q = normalize_for_search(query)
        tokens = [t for t in re.split(r"\s+", norm_q) if t]

        if not tokens:
            total_matches, results = self._search_empty_query(conn, mode, month, limit, has_karte)
        else:
            total_matches, results = self._search_with_tokens(conn, tokens, mode, month, limit, has_karte)

        return {
            "query": query,
            "mode": mode,
            "month": month,
            "total": total_matches,
            "returned": len(results),
            "elapsed_ms": round((time.time() - t0) * 1000, 2),
            "results": results,
        }

    def _search_empty_query(self, conn: sqlite3.Connection, mode: str, month: str, limit: int, has_karte: bool) -> tuple:
        if month:
            if mode == "karte" and has_karte:
                rows = conn.execute(
                    """
                    SELECT p.*,
                           COALESCE(r.sryym, ?) AS focus_sryym,
                           COALESCE(r.page_count, 0) AS focus_pages,
                           COALESCE(r.diagnoses_text, p.latest_diagnoses) AS focus_diagnoses,
                           COALESCE(r.prescriptions_text, p.latest_prescriptions) AS focus_prescriptions,
                           COALESCE(r.clinical_text, '') AS focus_clinical
                    FROM patients p
                    LEFT JOIN receipts r ON r.pt_num = p.pt_num AND r.sryym = ?
                    WHERE p.pt_num IN (SELECT DISTINCT pt_num FROM karte2_docs WHERE visit_sryym = ?)
                    ORDER BY p.pt_num_int ASC
                    LIMIT ?
                    """,
                    (month, month, month, limit),
                ).fetchall()
                total_matches = conn.execute(
                    "SELECT COUNT(DISTINCT pt_num) FROM karte2_docs WHERE visit_sryym = ?",
                    (month,),
                ).fetchone()[0]
            elif has_karte and mode in ("all", "patient"):
                rows = conn.execute(
                    """
                    SELECT p.*,
                           COALESCE(r.sryym, ?) AS focus_sryym,
                           COALESCE(r.page_count, 0) AS focus_pages,
                           COALESCE(r.diagnoses_text, p.latest_diagnoses) AS focus_diagnoses,
                           COALESCE(r.prescriptions_text, p.latest_prescriptions) AS focus_prescriptions,
                           COALESCE(r.clinical_text, '') AS focus_clinical
                    FROM patients p
                    LEFT JOIN receipts r ON r.pt_num = p.pt_num AND r.sryym = ?
                    WHERE p.pt_num IN (
                        SELECT pt_num FROM receipts WHERE sryym = ?
                        UNION
                        SELECT pt_num FROM karte2_docs WHERE visit_sryym = ?
                    )
                    ORDER BY p.pt_num_int ASC
                    LIMIT ?
                    """,
                    (month, month, month, month, limit),
                ).fetchall()
                total_matches = conn.execute(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT pt_num FROM receipts WHERE sryym = ?
                        UNION
                        SELECT pt_num FROM karte2_docs WHERE visit_sryym = ?
                    )
                    """,
                    (month, month),
                ).fetchone()[0]
            else:
                rows = conn.execute(
                    """
                    SELECT p.*, r.sryym AS focus_sryym, r.page_count AS focus_pages,
                           r.diagnoses_text AS focus_diagnoses, r.prescriptions_text AS focus_prescriptions,
                           r.clinical_text AS focus_clinical
                    FROM receipts r
                    JOIN patients p ON p.pt_num = r.pt_num
                    WHERE r.sryym = ?
                    ORDER BY p.pt_num_int ASC
                    LIMIT ?
                    """,
                    (month, limit),
                ).fetchall()
                total_matches = conn.execute(
                    "SELECT COUNT(*) FROM receipts WHERE sryym = ?", (month,)
                ).fetchone()[0]
        else:
            if mode == "karte" and has_karte:
                rows = conn.execute(
                    """
                    SELECT p.*, p.last_sryym AS focus_sryym, 0 AS focus_pages,
                           p.latest_diagnoses AS focus_diagnoses, p.latest_prescriptions AS focus_prescriptions
                    FROM patients p
                    WHERE p.karte_count > 0
                    ORDER BY p.last_sryym_sort DESC, p.pt_num_int ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                total_matches = conn.execute("SELECT COUNT(*) FROM patients WHERE karte_count > 0").fetchone()[0]
            else:
                rows = conn.execute(
                    """
                    SELECT p.*, p.last_sryym AS focus_sryym, 0 AS focus_pages,
                           p.latest_diagnoses AS focus_diagnoses, p.latest_prescriptions AS focus_prescriptions
                    FROM patients p
                    ORDER BY p.last_sryym_sort DESC, p.pt_num_int ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                total_matches = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]

        results = [self._format_patient_hit(r, tokens=[], matched_months=[]) for r in rows]
        return total_matches, results

    def _search_with_tokens(
        self, conn: sqlite3.Connection, tokens: list, mode: str, month: str, limit: int, has_karte: bool
    ) -> tuple:
        cols = MODE_COLUMNS[mode]
        k_cols = KARTE_MODE_COLUMNS.get(mode, []) if has_karte else []
        pt_hits = None  # pt_num -> set of matching (sort_int, sryym)
        expanded_tokens = []

        for tok in tokens:
            variants = expand_token_variants(tok)
            for v in variants:
                if v not in expanded_tokens:
                    expanded_tokens.append(v)
            cur_map = {}  # pt_num -> set of (sort_int, sryym)

            for v in variants:
                if cols:
                    sql, params = self._build_fts_or_like_query(
                        "receipts_fts", "receipts", "sryym, d.sryym_sort", "sryym", v, cols, month
                    )
                    for row in conn.execute(sql, params):
                        pt, sryym, s_sort = row[0], row[1], row[2]
                        cur_map.setdefault(pt, set()).add((s_sort, sryym))
                if k_cols:
                    k_sql, k_params = self._build_fts_or_like_query(
                        "karte2_fts", "karte2_docs", "visit_sryym, d.visit_sort", "visit_sryym", v, k_cols, month
                    )
                    for row in conn.execute(k_sql, k_params):
                        pt, sryym, s_sort = row[0], row[1], row[2]
                        cur_map.setdefault(pt, set()).add((s_sort, sryym))

            if pt_hits is None:
                pt_hits = cur_map
            else:
                common_pts = set(pt_hits.keys()) & set(cur_map.keys())
                pt_hits = {pt: (pt_hits[pt] | cur_map[pt]) for pt in common_pts}

            if not pt_hits:
                break

        if not pt_hits:
            return 0, []

        all_pts = list(pt_hits.keys())
        p_rows = self._fetch_patients_by_ids(conn, all_pts)

        # ソート: 患者番号完全一致を最優先、次いで直近ヒット月・最終受診月順
        def sort_key(pr):
            pt = pr["pt_num"]
            m_set = pt_hits[pt]
            best_hit_sort = max((x[0] for x in m_set), default=0)
            exact_id = 1 if any(pt == t or pt.lstrip("0") == t.lstrip("0") for t in tokens if t.isdigit()) else 0
            return (-exact_id, -best_hit_sort, -pr["last_sryym_sort"], pr["pt_num_int"])

        p_rows.sort(key=sort_key)
        total_matches = len(p_rows)
        sliced = p_rows[:limit]

        results = []
        for pr in sliced:
            pt = pr["pt_num"]
            sorted_months = [m for _, m in sorted(pt_hits[pt], reverse=True) if m]
            seen_m = set()
            uniq_months = []
            for m in sorted_months:
                if m not in seen_m:
                    seen_m.add(m)
                    uniq_months.append(m)

            focus_month = month if month else (uniq_months[0] if uniq_months else pr["last_sryym"])
            rec = None
            if focus_month:
                rec = conn.execute(
                    """
                    SELECT sryym, page_count, diagnoses_text, prescriptions_text, clinical_text
                    FROM receipts
                    WHERE pt_num = ? AND sryym = ?
                    """,
                    (pt, focus_month),
                ).fetchone()
            has_rec = ("has_receipt" in pr.keys() and pr["has_receipt"])
            if rec is None and not month and has_rec:
                # カルテ月（例: R8.12）がヒットしレセ未作成月なら、直近のレセプトを補助表示用に取得
                rec = conn.execute(
                    """
                    SELECT sryym, page_count, diagnoses_text, prescriptions_text, clinical_text
                    FROM receipts
                    WHERE pt_num = ?
                    ORDER BY sryym_sort DESC
                    LIMIT 1
                    """,
                    (pt,),
                ).fetchone()

            karte_snippet = ""
            if has_karte and k_cols:
                karte_snippet = self._extract_karte_snippet(conn, pt, expanded_tokens, month)

            item = self._format_patient_hit(
                pr,
                tokens=expanded_tokens,
                matched_months=uniq_months[:8],
                focus_receipt=rec,
                karte_snippet=karte_snippet,
            )
            results.append(item)

        return total_matches, results

    def _extract_karte_snippet(self, conn: sqlite3.Connection, pt_num: str, tokens: list, month: str) -> str:
        sql = "SELECT visit_date, body_text FROM karte2_docs WHERE pt_num = ?"
        params = [pt_num]
        if month:
            sql += " AND visit_sryym = ?"
            params.append(month)
        sql += " ORDER BY visit_date DESC, seq DESC LIMIT 8"
        for row in conn.execute(sql, params):
            v_date, body = row[0], row[1] or ""
            for line in body.splitlines():
                s_line = line.strip()
                if not s_line:
                    continue
                norm_line = normalize_for_search(s_line)
                if any(t in norm_line for t in tokens):
                    prefix = f"[{v_date}] " if v_date else ""
                    return prefix + s_line[:110]
        return ""

    def _fetch_patients_by_ids(self, conn: sqlite3.Connection, pt_nums: list, chunk_size: int = 500) -> list:
        rows = []
        for i in range(0, len(pt_nums), chunk_size):
            chunk = pt_nums[i:i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(
                conn.execute(
                    f"SELECT * FROM patients WHERE pt_num IN ({placeholders})",
                    chunk,
                ).fetchall()
            )
        return rows

    def _build_fts_or_like_query(
        self,
        fts_table: str,
        doc_table: str,
        month_select: str,
        month_col: str,
        tok: str,
        cols: list,
        month: str,
    ) -> tuple:
        month_clause = f" AND d.{month_col} = ?" if month else ""
        if len(tok) >= 3:
            col_expr = " ".join(cols)
            fts_q = f'{{{col_expr}}} : "{tok.replace(chr(34), chr(34)*2)}"'
            sql = (
                f"SELECT d.pt_num, d.{month_select} "
                f"FROM {fts_table} f "
                f"JOIN {doc_table} d ON d.rowid = f.rowid "
                f"WHERE {fts_table} MATCH ?{month_clause}"
            )
            params = [fts_q] + ([month] if month else [])
            return sql, params

        like_pat = f"%{escape_like(tok)}%"
        or_clauses = " OR ".join(f"f.{c} LIKE ? ESCAPE '\\'" for c in cols)
        sql = (
            f"SELECT d.pt_num, d.{month_select} "
            f"FROM {fts_table} f "
            f"JOIN {doc_table} d ON d.rowid = f.rowid "
            f"WHERE ({or_clauses}){month_clause}"
        )
        params = [like_pat] * len(cols) + ([month] if month else [])
        return sql, params

    def _format_patient_hit(
        self,
        pr,
        tokens: list,
        matched_months: list,
        focus_receipt=None,
        karte_snippet: str = "",
    ) -> dict:
        if focus_receipt is not None:
            diags_raw = focus_receipt["diagnoses_text"]
            rxs_raw = focus_receipt["prescriptions_text"]
            clins_raw = focus_receipt["clinical_text"] if "clinical_text" in focus_receipt.keys() else ""
            focus_sryym = focus_receipt["sryym"]
        else:
            diags_raw = pr["latest_diagnoses"] if "latest_diagnoses" in pr.keys() else ""
            rxs_raw = pr["latest_prescriptions"] if "latest_prescriptions" in pr.keys() else ""
            clins_raw = pr["focus_clinical"] if "focus_clinical" in pr.keys() else ""
            focus_sryym = pr["focus_sryym"] if "focus_sryym" in pr.keys() else pr["last_sryym"]

        diags = [l for l in (diags_raw or "").splitlines() if l.strip()]
        rxs = [l for l in (rxs_raw or "").splitlines() if l.strip()]
        clins = [l for l in (clins_raw or "").splitlines() if l.strip()]

        matched_lines = []
        if tokens:
            for line in rxs + diags + clins:
                norm_line = normalize_for_search(line)
                if any(t in norm_line for t in tokens):
                    matched_lines.append(line)
                    if len(matched_lines) >= 3:
                        break

        keys = pr.keys()
        karte_count = pr["karte_count"] if "karte_count" in keys else 0
        last_karte_date = pr["last_karte_date"] if "last_karte_date" in keys else ""
        has_receipt = bool(pr["has_receipt"]) if "has_receipt" in keys else True

        return {
            "pt_num": pr["pt_num"],
            "name_kanji": pr["name_kanji"],
            "name_kana": pr["name_kana"],
            "birth_raw": pr["birth_raw"],
            "birth_iso": pr["birth_iso"],
            "sex": pr["sex"],
            "first_sryym": pr["first_sryym"],
            "last_sryym": pr["last_sryym"],
            "visit_count": pr["visit_count"],
            "total_pages": pr["total_pages"],
            "karte_count": karte_count,
            "last_karte_date": last_karte_date,
            "has_receipt": has_receipt,
            "focus_sryym": focus_sryym,
            "matched_months": matched_months,
            "matched_lines": matched_lines,
            "karte_snippet": karte_snippet,
            "diag_preview": diags[:3],
            "rx_count": len(rxs),
        }

    def _scan_patient_karte_dir(self, base_dir: str, p6: str) -> dict:
        """単一患者のカルテ2号フォルダをスキャンして doc_key -> メタ辞書 を返す（ファイル名は外部非露出）。"""
        out = {}
        pdir = self._patient_karte_dir(base_dir, p6)
        if not pdir or not os.path.isdir(pdir):
            return out
        try:
            for entry in os.scandir(pdir):
                if not entry.is_file() or entry.name.startswith(".") or not entry.name.lower().endswith(".pdf"):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                parsed = parse_karte_filename(entry.name, pt_num_hint=p6)
                out[parsed["doc_key"]] = {
                    "doc_key": parsed["doc_key"],
                    "visit_date": parsed["visit_date"],
                    "visit_sryym": parsed["visit_sryym"],
                    "visit_sort": parsed["visit_sort"],
                    "seq": parsed["seq"],
                    "bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
        except OSError:
            pass
        return out

    def get_patient(self, pt_num: str) -> dict:
        conn = self.get_conn()
        pt_clean = pt_num.strip()
        if not PT_NUM_RE.fullmatch(pt_clean):
            return {}

        p_row = conn.execute("SELECT * FROM patients WHERE pt_num = ?", (pt_clean,)).fetchone()
        if p_row is None and pt_clean.isdigit():
            p_row = conn.execute(
                "SELECT * FROM patients WHERE pt_num_int = ?", (int(pt_clean),)
            ).fetchone()
        if p_row is None:
            return {}

        canonical_pt = p_row["pt_num"]
        rec_rows = conn.execute(
            """
            SELECT sryym, sryym_sort, filename, rel_path, page_count, bytes,
                   tenken, has_rx, diagnoses_json, prescriptions_json, clinical_json
            FROM receipts
            WHERE pt_num = ?
            ORDER BY sryym_sort DESC
            """,
            (canonical_pt,),
        ).fetchall()

        receipts = []
        for r in rec_rows:
            receipts.append({
                "sryym": r["sryym"],
                "filename": r["filename"],
                "page_count": r["page_count"],
                "bytes": r["bytes"],
                "tenken": bool(r["tenken"]),
                "has_rx": bool(r["has_rx"]),
                "pdf_url": f"/pdf/{urllib.parse.quote(r['sryym'])}/{urllib.parse.quote(r['filename'])}",
                "diagnoses": json.loads(r["diagnoses_json"]),
                "prescriptions": json.loads(r["prescriptions_json"]),
                "clinical_items": json.loads(r["clinical_json"]),
            })

        # カルテ2号用紙: DB + ローカル複製 + 共有フォルダ(NASマウント時)のハイブリッドマージ
        p6 = canonical_pt.zfill(6) if canonical_pt.isdigit() else canonical_pt
        db_karte = {}
        if self._has_karte2_tables(conn):
            for kr in conn.execute(
                """
                SELECT doc_key, visit_date, visit_sryym, visit_sort, seq, page_count, bytes, mtime, body_text
                FROM karte2_docs
                WHERE pt_num = ?
                """,
                (canonical_pt,),
            ):
                db_karte[kr["doc_key"]] = {
                    "doc_key": kr["doc_key"],
                    "visit_date": kr["visit_date"],
                    "visit_sryym": kr["visit_sryym"],
                    "visit_sort": kr["visit_sort"],
                    "seq": kr["seq"],
                    "page_count": kr["page_count"],
                    "bytes": kr["bytes"],
                    "mtime": kr["mtime"],
                    "body_text": kr["body_text"] or "",
                }

        local_scan = self._scan_patient_karte_dir(self.karte_local_dir, p6)
        live_scan = self._scan_patient_karte_dir(self.karte_live_dir, p6) if self.karte_live_dir else {}
        all_keys = set(db_karte.keys()) | set(local_scan.keys()) | set(live_scan.keys())

        karte2_list = []
        for dk in all_keys:
            d_rec = db_karte.get(dk)
            l_rec = local_scan.get(dk)
            r_rec = live_scan.get(dk)

            # 配信元決定（共通判定で live/local の優先度を resolve_karte_pdf と一致させる）
            source = "db"
            chosen = d_rec
            if r_rec and l_rec:
                if self._prefer_live_over_local(r_rec["mtime"], r_rec["bytes"], l_rec["mtime"], l_rec["bytes"]):
                    chosen = r_rec
                    source = "live"
                else:
                    chosen = l_rec
                    source = "local"
            elif r_rec:
                chosen = r_rec
                source = "live"
            elif l_rec:
                chosen = l_rec
                source = "local"

            if not chosen:
                continue

            # ファイルが実在しない(localもliveも無い)場合はPDFリンクが404にならないよう除外
            if source == "db":
                continue

            v_date = chosen["visit_date"] or (d_rec["visit_date"] if d_rec else "")
            v_sryym = chosen["visit_sryym"] or (d_rec["visit_sryym"] if d_rec else "")
            v_sort = chosen["visit_sort"] or (d_rec["visit_sort"] if d_rec else 0)
            seq = chosen["seq"]
            body_text = d_rec["body_text"] if d_rec else ""
            is_live_newer = bool(
                d_rec is None or chosen["mtime"] > d_rec["mtime"] + 1.0 or chosen["bytes"] != d_rec["bytes"]
            )
            page_count = d_rec["page_count"] if (d_rec and not is_live_newer) else 0
            mtime_int = int(chosen["mtime"])

            karte2_list.append({
                "doc_key": dk,
                "visit_date": v_date,
                "visit_sryym": v_sryym,
                "visit_sort": v_sort,
                "seq": seq,
                "page_count": page_count,
                "bytes": chosen["bytes"],
                "mtime": mtime_int,
                "source": source,
                "is_live_newer": is_live_newer,
                "pdf_url": f"/karte-pdf/{urllib.parse.quote(p6)}/{urllib.parse.quote(dk)}?v={mtime_int}_{chosen['bytes']}",
                "body_preview": body_text[:4000],
                "body_truncated": len(body_text) > 4000,
            })

        karte2_list.sort(key=lambda x: (x["visit_date"], x["seq"], x["doc_key"]), reverse=True)
        valid_dates = [x["visit_date"] for x in karte2_list if x["visit_date"]]
        first_k_date = min(valid_dates) if valid_dates else (p_row["first_karte_date"] if "first_karte_date" in p_row.keys() else "")
        last_k_date = max(valid_dates) if valid_dates else (p_row["last_karte_date"] if "last_karte_date" in p_row.keys() else "")

        return {
            "patient": {
                "pt_num": p_row["pt_num"],
                "name_kanji": p_row["name_kanji"],
                "name_kana": p_row["name_kana"],
                "birth_raw": p_row["birth_raw"],
                "birth_iso": p_row["birth_iso"],
                "sex": p_row["sex"],
                "first_sryym": p_row["first_sryym"],
                "last_sryym": p_row["last_sryym"],
                "visit_count": p_row["visit_count"],
                "total_pages": p_row["total_pages"],
                "karte_count": len(karte2_list),
                "first_karte_date": first_k_date,
                "last_karte_date": last_k_date,
                "has_receipt": bool(p_row["has_receipt"]) if "has_receipt" in p_row.keys() else bool(receipts),
            },
            "receipts": receipts,
            "karte2": karte2_list,
        }

    def resolve_karte_pdf(self, pt_num: str, doc_key: str) -> tuple:
        """patient ID と doc_key から安全なカルテ2号PDFパスと非PIIダウンロード名を解決する。"""
        pt_clean = pt_num.strip()
        if not KARTE_PT_RE.fullmatch(pt_clean) or not DOC_KEY_RE.fullmatch(doc_key):
            return None, ""
        p6 = pt_clean.zfill(6)

        matches = {}
        for kind, root in (("live", self.karte_live_dir), ("local", self.karte_local_dir)):
            if not root:
                continue
            pdir = self._patient_karte_dir(root, p6)
            if not pdir or not os.path.isdir(pdir):
                continue
            try:
                for entry in os.scandir(pdir):
                    if not entry.is_file() or entry.name.startswith(".") or not entry.name.lower().endswith(".pdf"):
                        continue
                    if make_karte_doc_key(entry.name) != doc_key:
                        continue
                    real_p = os.path.realpath(entry.path)
                    if not real_p.startswith(root + os.sep):
                        continue
                    try:
                        st = os.stat(real_p)
                    except OSError:
                        continue
                    matches[kind] = (
                        real_p,
                        st.st_mtime,
                        st.st_size,
                        parse_karte_filename(entry.name, pt_num_hint=p6),
                    )
                    break
            except OSError:
                continue

        live_m = matches.get("live")
        local_m = matches.get("local")
        if live_m and local_m:
            chosen = live_m if self._prefer_live_over_local(live_m[1], live_m[2], local_m[1], local_m[2]) else local_m
        else:
            chosen = live_m or local_m

        if not chosen:
            return None, ""
        best_path, _, _, best_parsed = chosen
        v_tag = (best_parsed or {}).get("visit_date") or "doc"
        safe_name = f"{p6}_karte_{v_tag}.pdf"
        return best_path, safe_name


def make_handler(state: BCPState):
    class BCPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def finish(self):
            try:
                super().finish()
            finally:
                state.close_thread_conn()

        def log_message(self, format, *args):
            # 個人情報・患者IDを含む動的セグメントやクエリ文字列をマスクし、パス種別のみ出力する
            path_only = getattr(self, "path", "").split("?", 1)[0]
            if path_only.startswith("/api/patient/"):
                safe_path = "/api/patient/*"
            elif path_only.startswith("/karte-pdf/"):
                safe_path = "/karte-pdf/*"
            elif path_only.startswith("/pdf/"):
                safe_path = "/pdf/*"
            else:
                safe_path = path_only
            status = args[1] if len(args) > 1 else ""
            sys.stdout.write(f"[{self.log_date_time_string()}] {self.client_address[0]} {self.command} {safe_path} {status}\n")

        def _check_access(self) -> bool:
            client_ip = self.client_address[0]
            if not is_ip_in(client_ip, ALLOWED_NETWORKS):
                self._send_json(403, {"error": "Access denied: LAN/VPN clients only"})
                return False
            return True

        def _send_json(self, status: int, data: dict):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_file(
            self,
            filepath: str,
            content_type: str,
            inline_pdf: bool = False,
            filename: str = "",
            no_cache_pdf: bool = False,
        ):
            try:
                f = open(filepath, "rb")
                size = os.fstat(f.fileno()).st_size
            except OSError:
                self._send_json(404, {"error": "File not found"})
                return

            try:
                range_hdr = self.headers.get("Range")
                start = 0
                end = size - 1
                status = 200

                if range_hdr and range_hdr.startswith("bytes=") and size > 0:
                    spec = range_hdr[6:].split(",")[0].strip()
                    m = re.fullmatch(r"(\d*)-(\d*)", spec)
                    if m and (m.group(1) or m.group(2)):
                        s_str, e_str = m.group(1), m.group(2)
                        if s_str and e_str:
                            start = int(s_str)
                            end = min(int(e_str), size - 1)
                        elif s_str:
                            start = int(s_str)
                        elif e_str:
                            start = max(0, size - int(e_str))
                        if start > end or start >= size:
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{size}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        status = 206

                length = max(0, end - start + 1) if size > 0 else 0
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Content-Type-Options", "nosniff")
                if status == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                if inline_pdf:
                    safe_name = filename.replace('"', "")
                    self.send_header("Content-Disposition", f'inline; filename="{safe_name}"')
                    if no_cache_pdf:
                        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                    else:
                        self.send_header("Cache-Control", "private, max-age=60")
                else:
                    self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                    self.send_header("Pragma", "no-cache")
                    self.send_header("Expires", "0")
                self.end_headers()

                if self.command == "HEAD" or length == 0:
                    return

                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                f.close()

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not self._check_access():
                return

            parsed = urllib.parse.urlparse(self.path)
            path = urllib.parse.unquote(parsed.path)

            if path in ("/", "/index.html"):
                index_file = os.path.join(state.web_dir, "index.html")
                if not os.path.isfile(index_file):
                    self._send_json(404, {"error": "UI index.html not found"})
                    return
                self._send_file(index_file, "text/html; charset=utf-8")
                return

            if path == "/api/health":
                self._send_json(200, {"status": "ok"})
                return

            if path == "/api/stats":
                try:
                    self._send_json(200, state.get_stats())
                except Exception as exc:
                    self._send_json(500, {"error": f"Internal server error ({type(exc).__name__})"})
                return

            if path == "/api/search":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                q = qs.get("q", [""])[0]
                mode = qs.get("mode", ["all"])[0]
                month = qs.get("month", [""])[0]
                try:
                    limit = int(qs.get("limit", ["80"])[0])
                except ValueError:
                    limit = 80
                try:
                    res = state.search(q, mode=mode, month=month, limit=limit)
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(500, {"error": f"Internal server error ({type(exc).__name__})"})
                return

            if path.startswith("/api/patient/"):
                pt_num = path[len("/api/patient/"):]
                try:
                    res = state.get_patient(pt_num)
                    if not res:
                        self._send_json(404, {"error": "Patient not found"})
                        return
                    self._send_json(200, res)
                except Exception as exc:
                    self._send_json(500, {"error": f"Internal server error ({type(exc).__name__})"})
                return

            if path.startswith("/pdf/"):
                parts = path[len("/pdf/"):].split("/")
                if len(parts) != 2:
                    self._send_json(400, {"error": "Invalid PDF path"})
                    return
                sryym, fn = parts
                if not MONTH_RE.fullmatch(sryym) or not FILENAME_RE.fullmatch(fn):
                    self._send_json(400, {"error": "Invalid PDF identifier"})
                    return
                candidate = os.path.realpath(os.path.join(state.out_root, sryym, fn))
                if not candidate.startswith(state.out_root + os.sep) or not os.path.isfile(candidate):
                    self._send_json(404, {"error": "PDF not found"})
                    return
                self._send_file(candidate, "application/pdf", inline_pdf=True, filename=fn)
                return

            if path.startswith("/karte-pdf/"):
                parts = path[len("/karte-pdf/"):].split("/")
                if len(parts) != 2:
                    self._send_json(400, {"error": "Invalid Karte PDF path"})
                    return
                pt_num, doc_key = parts
                if not KARTE_PT_RE.fullmatch(pt_num) or not DOC_KEY_RE.fullmatch(doc_key):
                    self._send_json(400, {"error": "Invalid Karte PDF identifier"})
                    return
                filepath, safe_name = state.resolve_karte_pdf(pt_num, doc_key)
                if not filepath or not os.path.isfile(filepath):
                    self._send_json(404, {"error": "Karte PDF not found"})
                    return
                self._send_file(
                    filepath,
                    "application/pdf",
                    inline_pdf=True,
                    filename=safe_name,
                    no_cache_pdf=True,
                )
                return

            self._send_json(404, {"error": "Not found"})

        def do_POST(self):
            if not self._check_access():
                return
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/api/reindex":
                client_ip = self.client_address[0]
                if not is_ip_in(client_ip, LOOPBACK_NETWORKS):
                    self._send_json(403, {"error": "Reindex is restricted to localhost"})
                    return
                with state._reindex_lock:
                    try:
                        res = build_index(
                            state.out_root,
                            state.db_path,
                            rebuild=False,
                            karte_dir=state.karte_local_dir,
                        )
                        state.close_thread_conn()
                        self._send_json(200, {"status": "ok", "changed": res["changed"], "stats": res["stats"]})
                    except Exception as exc:
                        self._send_json(500, {"error": f"Internal server error ({type(exc).__name__})"})
                return
            self._send_json(405, {"error": "Read-only BCP server: method not allowed"})

        def do_PUT(self):
            if not self._check_access():
                return
            self._send_json(405, {"error": "Read-only BCP server"})

        def do_DELETE(self):
            if not self._check_access():
                return
            self._send_json(405, {"error": "Read-only BCP server"})

        def do_PATCH(self):
            if not self._check_access():
                return
            self._send_json(405, {"error": "Read-only BCP server"})

    return BCPHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description="Start LAN BCP Receipt Search Web Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8420, help="HTTP port (default: 8420)")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT, help="Root directory of receipt folders")
    parser.add_argument("--karte-dir", default="", help="Local Karte2 PDF mirror directory (default: <out-root>/karte2)")
    parser.add_argument(
        "--karte-live-dir",
        default=DEFAULT_KARTE_LIVE_DIR,
        help=f"Optional live shared Karte2 folder (default: {DEFAULT_KARTE_LIVE_DIR}, pass empty string for offline-only)",
    )
    parser.add_argument("--db", default="", help="SQLite DB path (default: <out-root>/bcp_search_index.db)")
    parser.add_argument("--web-dir", default="", help="Web UI directory (default: <repo>/web)")
    args = parser.parse_args()

    out_root = os.path.abspath(args.out_root)
    db_path = args.db or os.path.join(out_root, "bcp_search_index.db")
    web_dir = args.web_dir or os.path.join(os.path.dirname(SCRIPT_DIR), "web")
    karte_dir = args.karte_dir or os.path.join(out_root, "karte2")

    if not os.path.isfile(db_path):
        print(f"[Server] Index DB not found at {db_path}. Building index first...")
        build_index(out_root, db_path, karte_dir=karte_dir)

    state = BCPState(
        out_root=out_root,
        db_path=db_path,
        web_dir=web_dir,
        port=args.port,
        karte_dir=karte_dir,
        karte_live_dir=args.karte_live_dir,
    )
    server = ReusableThreadingHTTPServer((args.host, args.port), make_handler(state))

    def handle_sigterm(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sigterm)
    print(f"Karte-BCP-Local Search Server listening on http://{args.host}:{args.port}/")
    for u in get_lan_urls(args.port):
        print(f"  LAN Access: {u}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
