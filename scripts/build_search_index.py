#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebORCA BCP 点検用レセプトPDF 検索インデックス構築スクリプト

全月フォルダ (R*.*) の点検用レセプトPDFを `pdf_tool extract_dir` で並列抽出し、
院内LAN検索Webサーバ用の SQLite + FTS5 インデックス (`bcp_search_index.db`) を構築・増分更新する。
"""

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from export_xc01 import REPO_ROOT as DEFAULT_OUT_ROOT, ensure_pdf_tool


ERA_BASE = {"R": 2018, "H": 1988, "S": 1925, "T": 1911, "M": 1867}
JP_ERA_BASE = {"令": 2018, "平": 1988, "昭": 1925, "大": 1911, "明": 1867}
HIRA_TO_KATA = str.maketrans(
    {chr(c): chr(c + 0x60) for c in range(0x3041, 0x3097)}
)
KARTE_FILENAME_RE = re.compile(r"^(\d{1,6})_(.+?)_(\d{8})(?:_(\d+))?$")
FTS_BATCH_SIZE = 2000


def format_pt_token(pt_num: str) -> str:
    """ゼロ埋めIDと先頭ゼロなしIDを検索用トークン文字列へまとめる。"""
    pt_unpadded = pt_num.lstrip("0") or pt_num
    return f"{pt_num} {pt_unpadded}" if pt_unpadded != pt_num else pt_num


def seireki_to_sryym(year: int, month: int) -> str:
    """西暦年月 (2026, 12) を和暦略称 ('R8.12') へ変換する。"""
    if year > 2019 or (year == 2019 and month >= 5):
        return f"R{year - 2018}.{month}"
    if year > 1989 or (year == 1989 and month >= 1):
        return f"H{year - 1988}.{month}"
    if year >= 1926:
        return f"S{year - 1925}.{month}"
    return f"{year}.{month}"


def make_karte_doc_key(filename: str) -> str:
    """患者氏名を含まない決定論的な文書キーを生成する（URL・ログ非露出用）。"""
    h = hashlib.sha256(filename.encode("utf-8")).hexdigest()
    base = os.path.splitext(filename)[0]
    m = KARTE_FILENAME_RE.match(base)
    if m:
        ymd = m.group(3)
        seq = int(m.group(4)) if m.group(4) else 0
        try:
            datetime.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
            return f"{ymd}_{seq}_{h[:8]}"
        except ValueError:
            pass
    return f"doc_{h[:12]}"


def parse_karte_filename(filename: str, pt_num_hint: str = "") -> dict:
    """カルテ2号用紙ファイル名 '<6桁ID>_<氏名>_<YYYYMMDD>[_<連番>].pdf' を解析する。"""
    base = os.path.splitext(filename)[0]
    m = KARTE_FILENAME_RE.match(base)
    if m:
        pt_num = m.group(1).zfill(6)
        name_from_file = m.group(2).strip()
        ymd = m.group(3)
        seq = int(m.group(4)) if m.group(4) else 0
        try:
            d = datetime.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
            return {
                "pt_num": pt_num,
                "name_from_file": name_from_file,
                "visit_date": d.isoformat(),
                "visit_sryym": seireki_to_sryym(d.year, d.month),
                "visit_sort": d.year * 100 + d.month,
                "seq": seq,
                "doc_key": make_karte_doc_key(filename),
            }
        except ValueError:
            pass
    pt_num = pt_num_hint.zfill(6) if pt_num_hint and pt_num_hint.isdigit() else pt_num_hint
    return {
        "pt_num": pt_num,
        "name_from_file": "",
        "visit_date": "",
        "visit_sryym": "",
        "visit_sort": 0,
        "seq": 0,
        "doc_key": make_karte_doc_key(filename),
    }


def parse_sryym_sort(sryym: str) -> int:
    """'R8.11' -> 202611 のように時系列ソート可能な整数へ変換する。"""
    m = re.fullmatch(r"([A-Za-z]+)(\d+)\.(\d+)", sryym.strip())
    if not m:
        return 0
    era = m.group(1).upper()
    yr = int(m.group(2))
    mo = int(m.group(3))
    base = ERA_BASE.get(era, 2000)
    return (base + yr) * 100 + mo


def wareki_to_iso(birth_raw: str) -> str:
    """'昭４５． １． １' -> '1970-01-01' へ変換する。"""
    if not birth_raw:
        return ""
    norm = unicodedata.normalize("NFKC", birth_raw)
    m = re.search(r"([明大昭平令])\s*(\d+)\s*\.\s*(\d+)\s*\.\s*(\d+)", norm)
    if not m:
        return ""
    base = JP_ERA_BASE.get(m.group(1), 0)
    if not base:
        return ""
    year = base + int(m.group(2))
    month = int(m.group(3))
    day = int(m.group(4))
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return ""


def normalize_for_search(text: str, strip_spaces: bool = False) -> str:
    """NFKC正規化・ひらがな→カタカナ変換・英小文字化を行う。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).translate(HIRA_TO_KATA).lower()
    if strip_spaces:
        s = re.sub(r"\s+", "", s)
    else:
        s = re.sub(r"\s+", " ", s).strip()
    return s


def discover_months(out_root: str) -> list:
    months = [
        d for d in os.listdir(out_root)
        if os.path.isdir(os.path.join(out_root, d))
        and re.fullmatch(r"[A-Za-z]+\d+\.\d+", d)
    ]
    months.sort(key=parse_sryym_sort)
    return months


def scan_month_dir(mdir: str) -> tuple:
    """月フォルダ内のPDFファイル数・総バイト数・最大mtimeおよび各ファイルメタを返す。"""
    file_meta = {}
    total_bytes = 0
    max_mtime = 0.0
    for entry in os.scandir(mdir):
        if entry.is_file() and not entry.name.startswith(".") and entry.name.lower().endswith(".pdf"):
            st = entry.stat()
            file_meta[entry.name] = (st.st_size, st.st_mtime)
            total_bytes += st.st_size
            if st.st_mtime > max_mtime:
                max_mtime = st.st_mtime
    return len(file_meta), total_bytes, max_mtime, file_meta


def extract_month_worker(task: tuple) -> tuple:
    """1ヶ月分のPDFを `pdf_tool extract_dir` で抽出するワーカー。"""
    pdf_tool, sryym, mdir = task
    res = subprocess.run(
        [pdf_tool, "extract_dir", mdir],
        capture_output=True,
        text=True,
        check=True,
    )
    records = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return sryym, records


def scan_karte2_dir(karte_dir: str) -> dict:
    """karte2 ディレクトリ (<末尾2桁>/<中央2桁>/<6桁ID>/*.pdf) を走査し、(pt_num, doc_key) マップを返す。"""
    items = {}
    if not karte_dir or not os.path.isdir(karte_dir):
        return items
    for e1 in os.scandir(karte_dir):
        if not e1.is_dir() or e1.name.startswith("."):
            continue
        for e2 in os.scandir(e1.path):
            if not e2.is_dir() or e2.name.startswith("."):
                continue
            for e3 in os.scandir(e2.path):
                if not e3.is_dir() or e3.name.startswith("."):
                    continue
                pt_hint = e3.name.zfill(6) if e3.name.isdigit() else e3.name
                for f in os.scandir(e3.path):
                    if not f.is_file() or f.name.startswith(".") or not f.name.lower().endswith(".pdf"):
                        continue
                    try:
                        st = f.stat()
                    except OSError:
                        continue
                    parsed = parse_karte_filename(f.name, pt_num_hint=pt_hint)
                    pt_num = parsed["pt_num"] or pt_hint
                    doc_key = parsed["doc_key"]
                    rel_path = f"{e1.name}/{e2.name}/{e3.name}/{f.name}"
                    items[(pt_num, doc_key)] = {
                        "pt_num": pt_num,
                        "doc_key": doc_key,
                        "visit_date": parsed["visit_date"],
                        "visit_sryym": parsed["visit_sryym"],
                        "visit_sort": parsed["visit_sort"],
                        "seq": parsed["seq"],
                        "filename": f.name,
                        "rel_path": rel_path,
                        "full_path": f.path,
                        "bytes": st.st_size,
                        "mtime": st.st_mtime,
                        "name_from_file": parsed["name_from_file"],
                    }
    return items


def extract_karte_batch_worker(task: tuple) -> list:
    """カルテ2号PDFパス群を `pdf_tool extract_paths` で一括抽出するワーカー。"""
    pdf_tool, paths = task
    if not paths:
        return []
    res = subprocess.run(
        [pdf_tool, "extract_paths"],
        input="\n".join(paths) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    out = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def init_schema(conn: sqlite3.Connection):
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS month_stats (
            sryym TEXT PRIMARY KEY,
            sryym_sort INTEGER NOT NULL,
            file_count INTEGER NOT NULL,
            total_pages INTEGER NOT NULL,
            total_bytes INTEGER NOT NULL,
            max_mtime REAL NOT NULL,
            rx_count INTEGER NOT NULL,
            tenken_count INTEGER NOT NULL,
            indexed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS receipts (
            sryym TEXT NOT NULL,
            sryym_sort INTEGER NOT NULL,
            pt_num TEXT NOT NULL,
            filename TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            page_count INTEGER NOT NULL,
            bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            tenken INTEGER NOT NULL,
            has_rx INTEGER NOT NULL,
            name_kanji TEXT NOT NULL,
            name_kana TEXT NOT NULL,
            name_search TEXT NOT NULL,
            birth_raw TEXT NOT NULL,
            birth_iso TEXT NOT NULL,
            sex TEXT NOT NULL,
            diagnoses_json TEXT NOT NULL,
            prescriptions_json TEXT NOT NULL,
            clinical_json TEXT NOT NULL,
            diagnoses_text TEXT NOT NULL,
            prescriptions_text TEXT NOT NULL,
            clinical_text TEXT NOT NULL,
            PRIMARY KEY (sryym, pt_num)
        );

        CREATE INDEX IF NOT EXISTS idx_receipts_pt ON receipts (pt_num, sryym_sort DESC);
        CREATE INDEX IF NOT EXISTS idx_receipts_month ON receipts (sryym_sort DESC, pt_num);

        CREATE TABLE IF NOT EXISTS patients (
            pt_num TEXT PRIMARY KEY,
            pt_num_int INTEGER NOT NULL,
            name_kanji TEXT NOT NULL,
            name_kana TEXT NOT NULL,
            name_search TEXT NOT NULL,
            birth_raw TEXT NOT NULL,
            birth_iso TEXT NOT NULL,
            sex TEXT NOT NULL,
            first_sryym TEXT NOT NULL,
            last_sryym TEXT NOT NULL,
            last_sryym_sort INTEGER NOT NULL,
            visit_count INTEGER NOT NULL,
            total_pages INTEGER NOT NULL,
            latest_diagnoses TEXT NOT NULL,
            latest_prescriptions TEXT NOT NULL,
            karte_count INTEGER NOT NULL DEFAULT 0,
            first_karte_date TEXT NOT NULL DEFAULT '',
            last_karte_date TEXT NOT NULL DEFAULT '',
            has_receipt INTEGER NOT NULL DEFAULT 1
        );

        CREATE INDEX IF NOT EXISTS idx_patients_last ON patients (last_sryym_sort DESC, pt_num_int ASC);
        CREATE INDEX IF NOT EXISTS idx_patients_name ON patients (name_search);

        CREATE TABLE IF NOT EXISTS karte2_docs (
            pt_num TEXT NOT NULL,
            doc_key TEXT NOT NULL,
            visit_date TEXT NOT NULL,
            visit_sryym TEXT NOT NULL,
            visit_sort INTEGER NOT NULL,
            seq INTEGER NOT NULL,
            filename TEXT NOT NULL,
            rel_path TEXT NOT NULL,
            page_count INTEGER NOT NULL,
            bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            name_from_file TEXT NOT NULL,
            body_text TEXT NOT NULL,
            PRIMARY KEY (pt_num, doc_key)
        );

        CREATE INDEX IF NOT EXISTS idx_karte2_pt ON karte2_docs (pt_num, visit_date DESC, seq DESC);
        CREATE INDEX IF NOT EXISTS idx_karte2_sryym ON karte2_docs (visit_sryym, pt_num);
        """
    )
    # 既存DB互換: patients に追加カラムが無ければ ALTER TABLE で補完
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(patients)").fetchall()}
    compat_cols = [
        ("karte_count", "INTEGER NOT NULL DEFAULT 0"),
        ("first_karte_date", "TEXT NOT NULL DEFAULT ''"),
        ("last_karte_date", "TEXT NOT NULL DEFAULT ''"),
        ("has_receipt", "INTEGER NOT NULL DEFAULT 1"),
    ]
    for col_name, col_def in compat_cols:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE patients ADD COLUMN {col_name} {col_def}")


def _flush_fts_batch(conn: sqlite3.Connection, sql: str, batch: list):
    if batch:
        conn.executemany(sql, batch)
        batch.clear()


def rebuild_derived_tables(conn: sqlite3.Connection, out_root: str):
    """receipts と karte2_docs から patients 集約テーブルおよび FTS5 全文検索インデックスを再生成する。"""
    conn.execute("DELETE FROM patients")
    rows = conn.execute(
        """
        SELECT pt_num, sryym, sryym_sort, page_count, name_kanji, name_kana,
               name_search, birth_raw, birth_iso, sex, diagnoses_text, prescriptions_text
        FROM receipts
        ORDER BY pt_num ASC, sryym_sort DESC
        """
    ).fetchall()

    patients_map = {}

    for r in rows:
        (pt_num, sryym, sryym_sort, page_count, name_kanji, name_kana,
         name_search, birth_raw, birth_iso, sex, diag_text, rx_text) = r
        acc = patients_map.get(pt_num)
        if acc is None:
            patients_map[pt_num] = {
                "pt_num": pt_num,
                "name_kanji": name_kanji,
                "name_kana": name_kana,
                "name_search": name_search,
                "birth_raw": birth_raw,
                "birth_iso": birth_iso,
                "sex": sex,
                "first_sryym": sryym,
                "last_sryym": sryym,
                "last_sryym_sort": sryym_sort,
                "visit_count": 1,
                "total_pages": page_count,
                "latest_diagnoses": diag_text,
                "latest_prescriptions": rx_text,
                "karte_count": 0,
                "first_karte_date": "",
                "last_karte_date": "",
                "has_receipt": 1,
            }
        else:
            acc["visit_count"] += 1
            acc["total_pages"] += page_count
            acc["first_sryym"] = sryym
            if not acc["name_kanji"] and name_kanji:
                acc["name_kanji"] = name_kanji
            if not acc["name_kana"] and name_kana:
                acc["name_kana"] = name_kana
            if not acc["name_search"] and name_search:
                acc["name_search"] = name_search
            if not acc["birth_raw"] and birth_raw:
                acc["birth_raw"] = birth_raw
            if not acc["birth_iso"] and birth_iso:
                acc["birth_iso"] = birth_iso
            if not acc["sex"] and sex:
                acc["sex"] = sex

    # カルテ2号用紙の集約（既存患者への付与＋2号のみ患者の統合）
    k_rows = conn.execute(
        """
        SELECT pt_num,
               COUNT(*) AS cnt,
               MIN(CASE WHEN visit_date != '' THEN visit_date END) AS min_d,
               MAX(CASE WHEN visit_date != '' THEN visit_date END) AS max_d,
               MAX(visit_sort) AS max_sort,
               MAX(name_from_file) AS sample_name
        FROM karte2_docs
        GROUP BY pt_num
        """
    ).fetchall()

    for pt_num, k_cnt, min_d, max_d, max_sort, sample_name in k_rows:
        min_d = min_d or ""
        max_d = max_d or ""
        max_sort = max_sort or 0
        last_k_sryym = ""
        if max_d and len(max_d) >= 7:
            try:
                y, m = int(max_d[:4]), int(max_d[5:7])
                last_k_sryym = seireki_to_sryym(y, m)
            except ValueError:
                pass

        acc = patients_map.get(pt_num)
        if acc is not None:
            acc["karte_count"] = k_cnt
            acc["first_karte_date"] = min_d
            acc["last_karte_date"] = max_d
            if max_sort > acc["last_sryym_sort"]:
                acc["last_sryym_sort"] = max_sort
        else:
            disp_name = (sample_name or "").strip() or f"ID:{pt_num}"
            name_search = " ".join(filter(None, [
                normalize_for_search(disp_name, strip_spaces=True),
                format_pt_token(pt_num),
            ]))
            patients_map[pt_num] = {
                "pt_num": pt_num,
                "name_kanji": disp_name,
                "name_kana": "",
                "name_search": name_search,
                "birth_raw": "",
                "birth_iso": "",
                "sex": "",
                "first_sryym": "",
                "last_sryym": last_k_sryym,
                "last_sryym_sort": max_sort,
                "visit_count": 0,
                "total_pages": 0,
                "latest_diagnoses": "",
                "latest_prescriptions": "",
                "karte_count": k_cnt,
                "first_karte_date": min_d,
                "last_karte_date": max_d,
                "has_receipt": 0,
            }

    patient_rows = []
    for pt_num in sorted(patients_map.keys()):
        acc = patients_map[pt_num]
        try:
            pt_int = int(acc["pt_num"])
        except ValueError:
            pt_int = 0
        patient_rows.append((
            acc["pt_num"],
            pt_int,
            acc["name_kanji"],
            acc["name_kana"],
            acc["name_search"],
            acc["birth_raw"],
            acc["birth_iso"],
            acc["sex"],
            acc["first_sryym"],
            acc["last_sryym"],
            acc["last_sryym_sort"],
            acc["visit_count"],
            acc["total_pages"],
            acc["latest_diagnoses"],
            acc["latest_prescriptions"],
            acc["karte_count"],
            acc["first_karte_date"],
            acc["last_karte_date"],
            acc["has_receipt"],
        ))

    conn.executemany(
        """
        INSERT INTO patients (
            pt_num, pt_num_int, name_kanji, name_kana, name_search,
            birth_raw, birth_iso, sex, first_sryym, last_sryym,
            last_sryym_sort, visit_count, total_pages,
            latest_diagnoses, latest_prescriptions,
            karte_count, first_karte_date, last_karte_date, has_receipt
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        patient_rows,
    )

    # FTS5 トライグラムテーブルを再生成 (receipts.rowid と 1:1 対応)
    conn.execute("DROP TABLE IF EXISTS receipts_fts")
    conn.execute(
        """
        CREATE VIRTUAL TABLE receipts_fts USING fts5(
            pt_num,
            sryym,
            name_norm,
            birth_norm,
            diagnoses_norm,
            prescriptions_norm,
            clinical_norm,
            tokenize='trigram'
        )
        """
    )

    receipts_fts_sql = """
        INSERT INTO receipts_fts (
            rowid, pt_num, sryym, name_norm, birth_norm,
            diagnoses_norm, prescriptions_norm, clinical_norm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """
    fts_batch = []
    for r in conn.execute(
        """
        SELECT rowid, pt_num, sryym, name_kanji, name_kana, name_search,
               birth_raw, birth_iso, diagnoses_text, prescriptions_text, clinical_text
        FROM receipts
        """
    ):
        (rid, pt_num, sryym, name_kanji, name_kana, name_search,
         birth_raw, birth_iso, diag_text, rx_text, clin_text) = r
        pt_token = format_pt_token(pt_num)
        name_norm = f"{normalize_for_search(name_kanji)} {normalize_for_search(name_kana)} {name_search}".strip()
        birth_spaced = normalize_for_search(birth_raw)
        birth_compact = normalize_for_search(birth_raw, strip_spaces=True)
        birth_num = birth_iso.replace("-", "") if birth_iso else ""
        birth_norm = " ".join(filter(None, [birth_spaced, birth_compact, birth_iso, birth_num]))
        fts_batch.append((
            rid,
            pt_token,
            sryym.lower(),
            name_norm,
            birth_norm,
            normalize_for_search(diag_text),
            normalize_for_search(rx_text),
            normalize_for_search(clin_text),
        ))
        if len(fts_batch) >= FTS_BATCH_SIZE:
            _flush_fts_batch(conn, receipts_fts_sql, fts_batch)

    _flush_fts_batch(conn, receipts_fts_sql, fts_batch)

    # カルテ2号用紙 FTS5 トライグラムテーブルを再生成 (karte2_docs.rowid と 1:1 対応)
    conn.execute("DROP TABLE IF EXISTS karte2_fts")
    conn.execute(
        """
        CREATE VIRTUAL TABLE karte2_fts USING fts5(
            pt_num,
            visit_date,
            visit_sryym,
            name_norm,
            body_norm,
            tokenize='trigram'
        )
        """
    )

    karte2_fts_sql = """
        INSERT INTO karte2_fts (
            rowid, pt_num, visit_date, visit_sryym, name_norm, body_norm
        ) VALUES (?, ?, ?, ?, ?, ?)
    """
    k_fts_batch = []
    for r in conn.execute(
        """
        SELECT rowid, pt_num, visit_date, visit_sryym, name_from_file, body_text
        FROM karte2_docs
        """
    ):
        rid, pt_num, v_date, v_sryym, name_from_file, body_text = r
        pt_token = format_pt_token(pt_num)
        p_acc = patients_map.get(pt_num)
        if p_acc is not None:
            name_norm = " ".join(filter(None, [
                normalize_for_search(p_acc["name_kanji"]),
                normalize_for_search(p_acc["name_kana"]),
                p_acc["name_search"],
                normalize_for_search(name_from_file),
            ]))
        else:
            name_norm = normalize_for_search(name_from_file)
        v_date_compact = v_date.replace("-", "") if v_date else ""
        date_token = " ".join(filter(None, [v_date, v_date_compact]))
        k_fts_batch.append((
            rid,
            pt_token,
            date_token,
            (v_sryym or "").lower(),
            name_norm,
            normalize_for_search(body_text),
        ))
        if len(k_fts_batch) >= FTS_BATCH_SIZE:
            _flush_fts_batch(conn, karte2_fts_sql, k_fts_batch)

    _flush_fts_batch(conn, karte2_fts_sql, k_fts_batch)

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    total_files = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    total_pages = conn.execute("SELECT COALESCE(SUM(page_count), 0) FROM receipts").fetchone()[0]
    total_patients = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    total_months = conn.execute("SELECT COUNT(*) FROM month_stats").fetchone()[0]
    total_karte_files = conn.execute("SELECT COUNT(*) FROM karte2_docs").fetchone()[0]
    total_karte_pages = conn.execute("SELECT COALESCE(SUM(page_count), 0) FROM karte2_docs").fetchone()[0]
    total_karte_patients = conn.execute("SELECT COUNT(DISTINCT pt_num) FROM karte2_docs").fetchone()[0]
    meta_items = [
        ("out_root", os.path.abspath(out_root)),
        ("updated_at", now_iso),
        ("total_months", str(total_months)),
        ("total_files", str(total_files)),
        ("total_pages", str(total_pages)),
        ("total_patients", str(total_patients)),
        ("total_karte_files", str(total_karte_files)),
        ("total_karte_pages", str(total_karte_pages)),
        ("total_karte_patients", str(total_karte_patients)),
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        meta_items,
    )


def build_index(out_root: str, db_path: str, rebuild: bool = False, workers: int = 8, karte_dir: str = "") -> dict:
    t0 = time.time()
    pdf_tool = ensure_pdf_tool()
    out_root = os.path.abspath(out_root)
    karte_root = os.path.abspath(karte_dir) if karte_dir else os.path.join(out_root, "karte2")
    months = discover_months(out_root)
    if not months:
        raise RuntimeError(f"No month folders (R*.*) found under {out_root}")

    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        init_schema(conn)

        if rebuild:
            existing_months = {}
            existing_karte = {}
        else:
            existing_months = {
                row[0]: (row[1], row[2], row[3])
                for row in conn.execute("SELECT sryym, file_count, total_bytes, max_mtime FROM month_stats")
            }

        disk_scans = {}
        to_extract = []
        for m in months:
            mdir = os.path.join(out_root, m)
            fc, tb, mm, fmeta = scan_month_dir(mdir)
            disk_scans[m] = (fc, tb, mm, fmeta)
            prev = existing_months.get(m)
            if rebuild or prev is None or prev[0] != fc or prev[1] != tb or abs(prev[2] - mm) > 1e-3:
                to_extract.append((pdf_tool, m, mdir))

        removed_months = [m for m in existing_months if m not in disk_scans]

        # カルテ2号用紙の差分検出
        disk_karte = scan_karte2_dir(karte_root)
        if rebuild:
            existing_karte = {}
        else:
            existing_karte = {
                (row[0], row[1]): (row[2], row[3])
                for row in conn.execute("SELECT pt_num, doc_key, bytes, mtime FROM karte2_docs")
            }
        karte_to_remove = [k for k in existing_karte if k not in disk_karte]
        karte_to_extract = []
        for k, meta in disk_karte.items():
            prev_k = existing_karte.get(k)
            if rebuild or prev_k is None or prev_k[0] != meta["bytes"] or abs(prev_k[1] - meta["mtime"]) > 1e-3:
                karte_to_extract.append(meta)

        if not to_extract and not removed_months and not karte_to_extract and not karte_to_remove:
            stats = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            elapsed = time.time() - t0
            print(
                f"[Index] Up-to-date ({len(months)} months, {stats.get('total_files', '?')} receipts, "
                f"{stats.get('total_karte_files', '0')} karte2 docs) in {elapsed:.2f}s"
            )
            return {"changed": False, "elapsed": elapsed, "stats": stats}

        print(
            f"[Index] Receipts: extract={len(to_extract)} month(s), removed={len(removed_months)}; "
            f"Karte2: extract={len(karte_to_extract)} file(s), removed={len(karte_to_remove)}..."
        )
        extracted = {}
        if to_extract:
            max_w = min(workers, len(to_extract))
            with concurrent.futures.ProcessPoolExecutor(max_workers=max_w) as ex:
                for sryym, records in ex.map(extract_month_worker, to_extract):
                    extracted[sryym] = records
                    print(f"  -> {sryym}: {len(records)} files extracted")

        karte_extracted = {}  # full_path -> (page_count, body_text, error)
        karte_error_count = 0
        if karte_to_extract:
            all_paths = [m["full_path"] for m in karte_to_extract]
            max_w = min(max(1, workers), len(all_paths))
            chunk_size = max(1, (len(all_paths) + max_w - 1) // max_w)
            tasks = [(pdf_tool, all_paths[i:i + chunk_size]) for i in range(0, len(all_paths), chunk_size)]
            with concurrent.futures.ProcessPoolExecutor(max_workers=len(tasks)) as ex:
                done_cnt = 0
                for batch_res in ex.map(extract_karte_batch_worker, tasks):
                    for rec in batch_res:
                        is_err = bool(rec.get("error"))
                        if is_err:
                            karte_error_count += 1
                        karte_extracted[rec["path"]] = (
                            int(rec.get("pageCount", 0)),
                            rec.get("text", "") or "",
                            is_err,
                        )
                        done_cnt += 1
            print(f"  -> Karte2 extracted: {len(karte_extracted)} files (errors={karte_error_count})")

        now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        missing_names = []
        missing_births = []
        non_tenken = []

        with conn:
            if rebuild:
                conn.execute("DELETE FROM receipts")
                conn.execute("DELETE FROM month_stats")
                conn.execute("DELETE FROM karte2_docs")

            for rm in removed_months:
                conn.execute("DELETE FROM receipts WHERE sryym = ?", (rm,))
                conn.execute("DELETE FROM month_stats WHERE sryym = ?", (rm,))

            for m, records in extracted.items():
                fc, tb, mm, fmeta = disk_scans[m]
                sryym_sort = parse_sryym_sort(m)
                conn.execute("DELETE FROM receipts WHERE sryym = ?", (m,))

                receipt_rows = []
                tot_pages = 0
                rx_cnt = 0
                tenken_cnt = 0

                for rec in records:
                    fn = rec["filename"]
                    pt_num = rec["ptNum"]
                    pc = int(rec["pageCount"])
                    tenken = 1 if rec.get("tenken") else 0
                    has_rx = 1 if rec.get("zeroCross") else 0
                    name_kanji = rec.get("nameKanji", "").strip()
                    name_kana = rec.get("nameKana", "").strip()
                    birth_raw = rec.get("birthRaw", "").strip()
                    birth_iso = wareki_to_iso(birth_raw)
                    sex = rec.get("sex", "").strip()
                    diags = rec.get("diagnoses", [])
                    rxs = rec.get("prescriptions", [])
                    clins = rec.get("clinicalItems", [])

                    if not name_kanji:
                        missing_names.append(f"{m}/{fn}")
                    if not birth_raw:
                        missing_births.append(f"{m}/{fn}")
                    if not tenken:
                        non_tenken.append(f"{m}/{fn}")

                    tot_pages += pc
                    if has_rx:
                        rx_cnt += 1
                    if tenken:
                        tenken_cnt += 1

                    name_search = " ".join(filter(None, [
                        normalize_for_search(name_kanji, strip_spaces=True),
                        normalize_for_search(name_kana, strip_spaces=True),
                        format_pt_token(pt_num),
                        birth_iso,
                    ]))
                    f_size, f_mtime = fmeta.get(fn, (0, 0.0))

                    receipt_rows.append((
                        m,
                        sryym_sort,
                        pt_num,
                        fn,
                        f"{m}/{fn}",
                        pc,
                        f_size,
                        f_mtime,
                        tenken,
                        has_rx,
                        name_kanji,
                        name_kana,
                        name_search,
                        birth_raw,
                        birth_iso,
                        sex,
                        json.dumps(diags, ensure_ascii=False),
                        json.dumps(rxs, ensure_ascii=False),
                        json.dumps(clins, ensure_ascii=False),
                        "\n".join(diags),
                        "\n".join(rxs),
                        "\n".join(clins),
                    ))

                conn.executemany(
                    """
                    INSERT INTO receipts (
                        sryym, sryym_sort, pt_num, filename, rel_path,
                        page_count, bytes, mtime, tenken, has_rx,
                        name_kanji, name_kana, name_search, birth_raw, birth_iso, sex,
                        diagnoses_json, prescriptions_json, clinical_json,
                        diagnoses_text, prescriptions_text, clinical_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    receipt_rows,
                )

                conn.execute(
                    """
                    INSERT OR REPLACE INTO month_stats (
                        sryym, sryym_sort, file_count, total_pages, total_bytes,
                        max_mtime, rx_count, tenken_count, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (m, sryym_sort, fc, tot_pages, tb, mm, rx_cnt, tenken_cnt, now_iso),
                )

            if karte_to_remove:
                conn.executemany(
                    "DELETE FROM karte2_docs WHERE pt_num = ? AND doc_key = ?",
                    karte_to_remove,
                )

            if karte_to_extract:
                k_rows_ins = []
                for meta in karte_to_extract:
                    pc, body_text, _ = karte_extracted.get(meta["full_path"], (0, "", True))
                    k_rows_ins.append((
                        meta["pt_num"],
                        meta["doc_key"],
                        meta["visit_date"],
                        meta["visit_sryym"],
                        meta["visit_sort"],
                        meta["seq"],
                        meta["filename"],
                        meta["rel_path"],
                        pc,
                        meta["bytes"],
                        meta["mtime"],
                        meta["name_from_file"],
                        body_text,
                    ))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO karte2_docs (
                        pt_num, doc_key, visit_date, visit_sryym, visit_sort, seq,
                        filename, rel_path, page_count, bytes, mtime, name_from_file, body_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    k_rows_ins,
                )

            print("[Index] Building patients summary & FTS5 trigram index...")
            rebuild_derived_tables(conn, out_root)

        stats = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    finally:
        conn.close()
    elapsed = time.time() - t0
    print("=" * 60)
    print(f"INDEX COMPLETED in {elapsed:.2f}s -> {db_path}")
    print(f"  Months          : {stats.get('total_months')}")
    print(f"  Receipts (PDFs) : {stats.get('total_files')} ({stats.get('total_pages')} pages)")
    print(f"  Karte2 (PDFs)   : {stats.get('total_karte_files')} ({stats.get('total_karte_pages')} pages, {stats.get('total_karte_patients')} patients)")
    print(f"  Unique patients : {stats.get('total_patients')}")
    print(f"  Missing kanji   : {len(missing_names)}")
    print(f"  Missing birth   : {len(missing_births)}")
    print(f"  Non-tenken      : {len(non_tenken)}")
    print("=" * 60)
    return {
        "changed": True,
        "elapsed": elapsed,
        "stats": stats,
        "missing_names": missing_names,
        "missing_births": missing_births,
        "non_tenken": non_tenken,
        "karte_error_count": karte_error_count,
    }


def main():
    parser = argparse.ArgumentParser(description="Build/update SQLite FTS5 search index for Karte-BCP-Local")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT, help="Backup root directory containing R*.* folders")
    parser.add_argument("--karte-dir", default="", help="Karte2 PDF mirror directory (default: <out-root>/karte2)")
    parser.add_argument("--db", default="", help="SQLite DB output path (default: <out-root>/bcp_search_index.db)")
    parser.add_argument("--rebuild", action="store_true", help="Force full rebuild of the index")
    parser.add_argument("--workers", type=int, default=8, help="Parallel worker processes (default: 8)")
    args = parser.parse_args()

    db_path = args.db or os.path.join(os.path.abspath(args.out_root), "bcp_search_index.db")
    res = build_index(args.out_root, db_path, rebuild=args.rebuild, workers=args.workers, karte_dir=args.karte_dir)
    if res.get("missing_names") or res.get("missing_births"):
        print("WARNING: Some files had missing patient metadata!", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
