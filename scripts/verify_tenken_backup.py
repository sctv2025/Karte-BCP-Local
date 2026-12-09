#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebORCA BCP 点検用レセプトPDFバックアップ 全件検証スクリプト

指定された診療年月フォルダ（省略時は --out-root 配下の R*.* をすべて自動検出）について:
  1. pdf_tool verify_tenken で全PDFの「点検用」記載100%・総ページ数・院外薬(０×)件数を検査
  2. <月>_manifest.csv の行数とPDF総ページ数の一致を確認
  3. lpstat -o でmacOSの印刷キューが空（物理印刷なし）であることを確認
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from export_xc01 import REPO_ROOT as DEFAULT_OUT_ROOT, ensure_pdf_tool


ERA_BASE = {"M": 1867, "T": 1911, "S": 1925, "H": 1988, "R": 2018}


def natural_month_key(name: str):
    m = re.fullmatch(r"([A-Za-z]+)(\d+)\.(\d+)", name)
    if m:
        era = m.group(1).upper()
        base = ERA_BASE.get(era, 2000)
        return (0, (base + int(m.group(2))) * 100 + int(m.group(3)), name)
    return (1, 0, name)


def check_print_queue() -> tuple:
    res = subprocess.run(["lpstat", "-o"], capture_output=True, text=True)
    out = res.stdout.strip()
    return (out == "", out)


def verify_months(out_root: str, months: list) -> int:
    pdf_tool = ensure_pdf_tool()
    if not months:
        months = sorted(
            [
                d for d in os.listdir(out_root)
                if os.path.isdir(os.path.join(out_root, d))
                and re.match(r"^[A-Za-z]+\d+\.\d+$", d)
            ],
            key=natural_month_key,
        )

    if not months:
        print(f"No month directories found under {out_root}", file=sys.stderr)
        return 1

    tot_files = 0
    tot_pages = 0
    tot_manifest = 0
    tot_multi = 0
    tot_tenken = 0
    tot_zero = 0
    failures = []

    for m in months:
        mdir = os.path.join(out_root, m)
        manifest_path = os.path.join(out_root, f"{m}_manifest.csv")
        if not os.path.isdir(mdir):
            failures.append(f"{m}: directory not found ({mdir})")
            continue
        if not os.path.exists(manifest_path):
            failures.append(f"{m}: manifest CSV not found ({manifest_path})")
            continue

        res = subprocess.run([pdf_tool, "verify_tenken", mdir], capture_output=True, text=True)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or f"exit={res.returncode}").strip()
            failures.append(f"{m}: verify_tenken failed ({err_msg})")
            print(f"{m:6s} | ERROR: {err_msg}")
            continue
        info = json.loads(res.stdout.strip())

        with open(manifest_path, "r", encoding="utf-8", newline="") as f:
            manifest_rows = sum(1 for _ in csv.DictReader(f))

        fc = info["fileCount"]
        tp = info["totalPages"]
        mc = info["multiPageCount"]
        tc = info["tenkenCount"]
        zc = info["zeroCrossCount"]

        tot_files += fc
        tot_pages += tp
        tot_manifest += manifest_rows
        tot_multi += mc
        tot_tenken += tc
        tot_zero += zc

        ok = (tp == manifest_rows and tc == fc and fc > 0)
        status = "OK" if ok else "NG"
        if not ok:
            failures.append(
                f"{m}: pages={tp} vs manifest={manifest_rows}, tenken={tc}/{fc}, nonTenkenCount={len(info['nonTenkenFiles'])}"
            )
        print(f"{m:6s} | files={fc:4d} | pages={tp:4d} | manifest={manifest_rows:4d} | multi={mc:4d} | 点検用={tc:4d}/{fc:<4d} | ０×={zc:4d} | {status}")

    print("-" * 86)
    print(f"{'TOTAL':6s} | files={tot_files:4d} | pages={tot_pages:4d} | manifest={tot_manifest:4d} | multi={tot_multi:4d} | 点検用={tot_tenken:4d}/{tot_files:<4d} | ０×={tot_zero:4d}")

    queue_empty, queue_out = check_print_queue()
    if not queue_empty:
        failures.append(f"Print queue is NOT empty:\n{queue_out}")
    else:
        print("Print Queue (lpstat -o): EMPTY (0 jobs)")

    if failures:
        print("\nVERIFICATION FAILED:", file=sys.stderr)
        for err in failures:
            print("  -", err, file=sys.stderr)
        return 1

    print("\nALL CHECKS PASSED (100% 点検用レセプト / マニフェスト一致 / 印刷キュー空)")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Verify WebORCA BCP 点検用レセプト PDF backups")
    parser.add_argument("months", nargs="*", help="Month folder names (e.g. R8.10 R8.11). Default: all R*.* folders")
    parser.add_argument("--out-root", default=DEFAULT_OUT_ROOT, help="Backup root directory")
    args = parser.parse_args()
    sys.exit(verify_months(args.out_root, args.months))


if __name__ == "__main__":
    main()
