#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebORCA (XC01) プレビュー選択画面 全件PDF取得・患者別結合スクリプト

Chromeのアクティブタブ（WebORCA）からDOM経由で一覧行を順次選択し、
PSAREAのblob URLからPDFバイナリを直接取得して、
<out_root>/<診療年月>/<患者ID>_<診療年月>.pdf として保存する。
同一患者の複数枚レセプト（患者番号が空欄の続紙行）はpdf_toolで1つのPDFに結合する。
"""

import argparse
import base64
import csv
import json
import os
import subprocess
import sys
import tempfile
import time


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PARENT = os.path.dirname(SCRIPT_DIR)
REPO_ROOT = os.getcwd() if ("/skills/" in SCRIPT_DIR or os.path.basename(os.path.dirname(_PARENT)) == "skills") else _PARENT
PDF_TOOL = os.path.join(SCRIPT_DIR, "pdf_tool")


def ensure_pdf_tool() -> str:
    """pdf_toolバイナリが未ビルドまたは古い場合はswiftcで自動コンパイルする。"""
    swift_src = os.path.join(SCRIPT_DIR, "pdf_tool.swift")
    if (not os.path.exists(PDF_TOOL) or (os.path.exists(swift_src) and os.path.getmtime(swift_src) > os.path.getmtime(PDF_TOOL))):
        tmp_bin = f"{PDF_TOOL}.{os.getpid()}.tmp"
        try:
            subprocess.run(["swiftc", "-O", swift_src, "-o", tmp_bin], check=True)
            os.replace(tmp_bin, PDF_TOOL)
        except Exception:
            if os.path.exists(tmp_bin):
                os.remove(tmp_bin)
            raise
    return PDF_TOOL


def run_chrome_js(js_code: str) -> str:
    """Google ChromeのアクティブタブでJavaScriptを実行して結果を返す。"""
    # AppleScript文字列リテラルではなく、stdin経由で渡すことでエスケープ問題を回避する
    applescript = '''on run argv
    set jsCode to item 1 of argv
    tell application "Google Chrome"
        execute active tab of first window javascript jsCode
    end tell
end run'''
    res = subprocess.run(
        ["osascript", "-", js_code],
        input=applescript,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(f"osascript error: {res.stderr.strip()}")
    out = res.stdout.rstrip("\n")
    if out == "missing value":
        return ""
    return out


def install_helper_js():
    """ChromeのWebORCAタブにXC01操作・取得用のJSヘルパーを登録する。"""
    js = r'''
(function() {
  function abToBase64(buf) {
    const bytes = new Uint8Array(buf);
    const chunkSize = 0x8000;
    const parts = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize)));
    }
    return btoa(parts.join(""));
  }

  function getVisibleDialogs() {
    const dialogs = [];
    document.querySelectorAll(".gtk-window-dialog").forEach(el => {
      if (getComputedStyle(el).display !== "none") {
        const titleEl = el.querySelector(".gtk-window-title");
        const msgEl = el.querySelector("[id$='ID1MSG'], .message");
        dialogs.push({
          id: el.id || "",
          title: titleEl ? titleEl.innerText.trim() : "",
          message: msgEl ? (msgEl.value || msgEl.innerText || "").trim() : el.innerText.trim().slice(0, 200)
        });
      }
    });
    const serverDlg = document.querySelector(".server-state-dialog-back");
    if (serverDlg && getComputedStyle(serverDlg).display !== "none") {
      dialogs.push({ id: "server-state", title: "server-state", message: serverDlg.innerText.trim().slice(0, 200) });
    }
    return dialogs;
  }

  function readRows() {
    const clist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
    if (!clist) return null;
    const rows = [];
    let selectedIdx = -1;
    for (let i = 1; i < clist.rows.length; i++) {
      const tr = clist.rows[i];
      const cells = Array.from(tr.cells).map(c => c.innerText.trim());
      if (cells.some(x => x !== "")) {
        const isSel = tr.classList.contains("selected");
        if (isSel) selectedIdx = i;
        rows.push({
          domIdx: i,
          rowNum: cells[0] || "",
          title: cells[1] || "",
          ptNum: cells[2] || "",
          sryym: cells[3] || "",
          zumi: cells[4] || "",
          shu: cells[5] || "",
          formId: cells[6] || "",
          selected: isSel
        });
      }
    }
    return {
      totalSlots: Math.max(0, clist.rows.length - 1),
      rows,
      selectedIdx
    };
  }

  function sleep(ms) {
    return new Promise(r => setTimeout(r, ms));
  }

  window.__xc01 = {
    getState() {
      const xc = document.getElementById("XC01");
      const ps = document.getElementById("XC01.fixed32.PSAREA");
      const sel = document.getElementById("XC01.fixed32.SELNUM");
      const b07 = document.getElementById("XC01.fixed32.B07");
      const tableInfo = readRows();
      return JSON.stringify({
        xcVisible: !!(xc && xc.style.display !== "none"),
        selnum: sel ? sel.value.trim() : "",
        psData: ps ? (ps.data || "") : "",
        b07Disabled: !!(b07 && b07.disabled),
        dialogs: getVisibleDialogs(),
        table: tableInfo
      });
    },

    startBatch(startDomIdx, count) {
      window.__xc01BatchStatus = "running";
      window.__xc01BatchResult = null;
      (async () => {
        const results = [];
        try {
          const clist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
          if (!clist) throw new Error("CLIST not found");

          const endDomIdx = Math.min(startDomIdx + count - 1, clist.rows.length - 1);
          for (let i = startDomIdx; i <= endDomIdx; i++) {
            const tr = clist.rows[i];
            if (!tr) break;
            const cells = Array.from(tr.cells).map(c => c.innerText.trim());
            if (!cells.some(x => x !== "")) break;

            const rowNum = cells[0] || "";
            const psBefore = document.getElementById("XC01.fixed32.PSAREA");
            const oldBlob = psBefore ? (psBefore.data || "") : "";
            const selInput = document.getElementById("XC01.fixed32.SELNUM");
            const curSel = selInput ? selInput.value.trim() : "";

            const needMove = (!tr.classList.contains("selected") || curSel !== rowNum);
            if (needMove) {
              // 前の行の次ならB08（次行）、それ以外は直接行セルをクリック
              const prevTr = clist.rows[i - 1];
              if (prevTr && prevTr.classList.contains("selected")) {
                document.getElementById("XC01.fixed32.B08").click();
              } else {
                tr.cells[0].click();
              }

              const t0 = Date.now();
              let ready = false;
              while (Date.now() - t0 < 20000) {
                const dlgs = getVisibleDialogs();
                if (dlgs.length > 0) {
                  throw new Error("Dialog appeared: " + JSON.stringify(dlgs));
                }
                const psNow = document.getElementById("XC01.fixed32.PSAREA");
                const selNow = document.getElementById("XC01.fixed32.SELNUM");
                const newBlob = psNow ? (psNow.data || "") : "";
                const newSel = selNow ? selNow.value.trim() : "";
                if (
                  newSel === rowNum &&
                  tr.classList.contains("selected") &&
                  newBlob.startsWith("blob:") &&
                  newBlob !== oldBlob
                ) {
                  ready = true;
                  break;
                }
                await sleep(30);
              }
              if (!ready) {
                const psNow = document.getElementById("XC01.fixed32.PSAREA");
                const selNow = document.getElementById("XC01.fixed32.SELNUM");
                throw new Error(
                  `Timeout waiting for row ${rowNum} (domIdx=${i}): sel=${selNow ? selNow.value : ""}, trSel=${tr.classList.contains("selected")}, blob=${psNow ? psNow.data : ""}, oldBlob=${oldBlob}`
                );
              }
            }

            // blob URLが有効か確認してfetch
            const psFinal = document.getElementById("XC01.fixed32.PSAREA");
            const blobUrl = psFinal ? (psFinal.data || "") : "";
            if (!blobUrl.startsWith("blob:")) {
              throw new Error(`Invalid blobUrl at row ${rowNum}: ${blobUrl}`);
            }
            const resp = await fetch(blobUrl);
            const buf = await resp.arrayBuffer();
            const u8 = new Uint8Array(buf);
            if (u8.length < 10 || u8[0] !== 0x25 || u8[1] !== 0x50 || u8[2] !== 0x44 || u8[3] !== 0x46) {
              throw new Error(`Not a valid PDF at row ${rowNum}, len=${u8.length}`);
            }

            results.push({
              domIdx: i,
              rowNum,
              title: cells[1] || "",
              ptNum: cells[2] || "",
              sryym: cells[3] || "",
              zumi: cells[4] || "",
              shu: cells[5] || "",
              formId: cells[6] || "",
              b64: abToBase64(buf)
            });
          }

          window.__xc01BatchResult = JSON.stringify({ status: "done", results, error: null });
          window.__xc01BatchStatus = "done";
        } catch (err) {
          window.__xc01BatchResult = JSON.stringify({
            status: "error",
            results,
            error: err && err.message ? err.message : String(err)
          });
          window.__xc01BatchStatus = "error";
        }
      })();
      return "started";
    },

    startNextPage() {
      window.__xc01PageStatus = "running";
      window.__xc01PageResult = null;
      (async () => {
        try {
          function pageSig(cl) {
            if (!cl) return "";
            const arr = [];
            for (let k = 1; k <= Math.min(3, cl.rows.length - 1); k++) {
              arr.push(Array.from(cl.rows[k].cells).map(c => c.innerText.trim()).join("|"));
            }
            return arr.join("||");
          }

          const clist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
          const ps = document.getElementById("XC01.fixed32.PSAREA");
          const oldBlob = ps ? (ps.data || "") : "";
          const oldSig = pageSig(clist);

          const b07 = document.getElementById("XC01.fixed32.B07");
          if (!b07) throw new Error("B07 button not found");
          b07.click();

          const t0 = Date.now();
          let lastB02 = 0;
          let changed = false;
          let sawCreating = false;
          while (Date.now() - t0 < (sawCreating ? 60000 : 10000)) {
            const dlgs = getVisibleDialogs();
            if (dlgs.length > 0) {
              window.__xc01PageResult = JSON.stringify({ status: "dialog", dialogs: dlgs });
              window.__xc01PageStatus = "done";
              return;
            }
            const errEl = document.getElementById("XC01.fixed32.ERRMSG");
            const errText = errEl ? errEl.innerText.trim() : "";
            const curClist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
            const curSig = pageSig(curClist);
            const hasRows = curClist && curClist.rows.length > 1 && curSig !== "";

            if (errText.includes("帳票データ作成中") || !hasRows) {
              sawCreating = true;
              if (Date.now() - lastB02 >= 3000) {
                lastB02 = Date.now();
                const b02 = document.getElementById("XC01.fixed32.B02");
                if (b02) b02.click();
              }
            } else if (hasRows && curSig !== oldSig) {
              changed = true;
              break;
            }
            await sleep(100);
          }

          if (!changed) {
            window.__xc01PageResult = JSON.stringify({
              status: sawCreating ? "creating_timeout" : "no_change"
            });
            window.__xc01PageStatus = "done";
            return;
          }

          // テーブル描画後に自動選択・PSAREA更新が行われるか最大600ms確認し、未選択なら1行目をクリック
          const tWaitAuto = Date.now();
          let autoReady = false;
          while (Date.now() - tWaitAuto < 600) {
            const curClist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
            const firstTr = curClist && curClist.rows[1];
            const firstRowNum = firstTr ? firstTr.cells[0].innerText.trim() : "";
            const selCheck = document.getElementById("XC01.fixed32.SELNUM");
            const psCheck = document.getElementById("XC01.fixed32.PSAREA");
            const b = psCheck ? (psCheck.data || "") : "";
            if (
              firstTr &&
              firstTr.classList.contains("selected") &&
              selCheck && selCheck.value.trim() === firstRowNum &&
              b.startsWith("blob:") &&
              b !== oldBlob
            ) {
              autoReady = true;
              break;
            }
            await sleep(50);
          }

          if (!autoReady) {
            const curClist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
            const firstTr = curClist.rows[1];
            const firstRowNum = firstTr.cells[0].innerText.trim();
            firstTr.cells[0].click();

            const t1 = Date.now();
            while (Date.now() - t1 < 15000) {
              const psCheck = document.getElementById("XC01.fixed32.PSAREA");
              const selCheck = document.getElementById("XC01.fixed32.SELNUM");
              const b = psCheck ? (psCheck.data || "") : "";
              if (
                firstTr.classList.contains("selected") &&
                selCheck && selCheck.value.trim() === firstRowNum &&
                b.startsWith("blob:") &&
                b !== oldBlob
              ) {
                break;
              }
              await sleep(40);
            }
          }

          window.__xc01PageResult = JSON.stringify({ status: "changed", table: readRows() });
          window.__xc01PageStatus = "done";
        } catch (err) {
          window.__xc01PageResult = JSON.stringify({ status: "error", error: err.message || String(err) });
          window.__xc01PageStatus = "error";
        }
      })();
      return "started";
    }
  };
  return "installed";
})()
'''
    out = run_chrome_js(js)
    if out != "installed":
        raise RuntimeError(f"Failed to install helper JS: {out}")


def normalize_sryym(raw: str) -> str:
    """'R 8.11' や 'R 8. 9' などを 'R8.11' / 'R8.9' に正規化する。"""
    return "".join(raw.split())


def append_pdf(target_path: str, pdf_bytes: bytes) -> int:
    """既存PDFの末尾にpdf_bytesを追加して総ページ数を返す。"""
    fd, tmp_add = tempfile.mkstemp(suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pdf_bytes)
        res = subprocess.run(
            [PDF_TOOL, "append", target_path, tmp_add],
            capture_output=True,
            text=True,
            check=True,
        )
        return int(res.stdout.strip())
    finally:
        if os.path.exists(tmp_add):
            os.remove(tmp_add)


def count_dir(dir_path: str) -> dict:
    """ディレクトリ内のPDFファイル数と総ページ数を集計する。"""
    res = subprocess.run(
        [PDF_TOOL, "count_dir", dir_path],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout.strip())


def wait_for_js_var(status_var: str, result_var: str, timeout: float = 120.0) -> dict:
    """Chrome上の非同期処理完了をポーリング待機して結果JSONを返す。"""
    js = f'''(function() {{
      const st = window[{json.dumps(status_var)}] || "";
      if (st !== "done" && st !== "error") return "";
      const raw = window[{json.dumps(result_var)}] || "";
      window[{json.dumps(result_var)}] = null;
      window[{json.dumps(status_var)}] = null;
      return JSON.stringify({{ st, raw }});
    }})()'''
    t0 = time.time()
    while time.time() - t0 < timeout:
        out = run_chrome_js(js)
        if out:
            payload = json.loads(out)
            if not payload.get("raw"):
                raise RuntimeError(f"{result_var} was empty despite status={payload.get('st')}")
            return json.loads(payload["raw"])
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {status_var}")


def save_manifest(manifest_path: str, manifest_rows: list):
    fieldnames = [
        "seq", "list_page", "row_num", "pt_num", "is_continuation",
        "sryym", "title", "form_id", "filename", "pdf_pages_so_far", "bytes"
    ]
    tmp_path = f"{manifest_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(manifest_rows)
    os.replace(tmp_path, manifest_path)


def export_all(out_root: str, batch_size: int = 15, expected_sryym: str = ""):
    ensure_pdf_tool()
    install_helper_js()
    state = json.loads(run_chrome_js("window.__xc01.getState()"))
    if not state["xcVisible"]:
        raise RuntimeError("XC01 window is not visible")
    if state["dialogs"]:
        raise RuntimeError(f"Unexpected dialogs on XC01: {state['dialogs']}")
    if not state["table"] or not state["table"]["rows"]:
        raise RuntimeError("No rows found in XC01 CLIST")

    current_title = ""
    current_pt_num = ""
    current_sryym = expected_sryym
    seen_files = set()
    manifest_rows = []
    global_seq = 0
    page_no = 1
    detected_sryym = expected_sryym

    first_row = state["table"]["rows"][0]
    if not detected_sryym and first_row.get("sryym"):
        detected_sryym = normalize_sryym(first_row["sryym"])
        current_sryym = detected_sryym

    done_row_nums = set()
    first_row_num = int(first_row["rowNum"])
    if first_row_num > 1 and not detected_sryym:
        raise RuntimeError("Cannot resume from row > 1 without sryym")

    if detected_sryym:
        manifest_path = os.path.join(out_root, f"{detected_sryym}_manifest.csv")
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    rnum = int(r["row_num"])
                    pdf_path = os.path.join(out_root, r["sryym"], r["filename"])
                    if os.path.exists(pdf_path):
                        manifest_rows.append(r)
                        seen_files.add(pdf_path)
                        done_row_nums.add(rnum)
            if manifest_rows:
                global_seq = len(manifest_rows)
                prior = [r for r in manifest_rows if int(r["row_num"]) < first_row_num]
                last_r = prior[-1] if prior else manifest_rows[-1]
                current_title = last_r.get("title", "")
                current_pt_num = last_r.get("pt_num", "")
                current_sryym = last_r.get("sryym", detected_sryym)
                page_no = (first_row_num - 1) // 100 + 1
                print(
                    f"[Resume] Starting from row {first_row_num} (Page {page_no}), "
                    f"loaded {global_seq} prior rows ({len(seen_files)} patient PDFs)."
                )
    if first_row_num > 1:
        page_no = (first_row_num - 1) // 100 + 1

    start_time = time.time()

    while True:
        table = state["table"]
        rows = table["rows"]
        total_slots = table["totalSlots"]
        n_rows = len(rows)
        print(f"[Page {page_no}] nonEmptyRows={n_rows}, totalSlots={total_slots}, firstRowNum={rows[0]['rowNum']}")

        # すでにマニフェスト記録済みの先頭行をスキップして開始位置を決める
        start_idx = 1
        while start_idx <= n_rows and int(rows[start_idx - 1]["rowNum"]) in done_row_nums:
            start_idx += 1
        if start_idx > 1:
            print(f"  [Resume] Skipping {start_idx - 1} already-saved rows on page {page_no} (resuming at domIdx={start_idx}).")

        while start_idx <= n_rows:
            cur_batch = min(batch_size, n_rows - start_idx + 1)
            run_chrome_js(f"window.__xc01.startBatch({start_idx}, {cur_batch})")
            res = wait_for_js_var("__xc01BatchStatus", "__xc01BatchResult", timeout=180.0)

            for item in res.get("results", []):
                rnum = int(item["rowNum"])
                if rnum in done_row_nums:
                    continue
                global_seq += 1
                if item["title"]:
                    current_title = item["title"]
                if item["ptNum"]:
                    current_pt_num = item["ptNum"]
                if item["sryym"]:
                    current_sryym = normalize_sryym(item["sryym"])
                    if not detected_sryym:
                        detected_sryym = current_sryym

                if not current_pt_num:
                    raise RuntimeError(f"Missing patient ID at globalSeq={global_seq}, row={item['rowNum']}")
                if not current_sryym:
                    raise RuntimeError(f"Missing sryym at globalSeq={global_seq}, row={item['rowNum']}")

                month_dir = os.path.join(out_root, current_sryym)
                os.makedirs(month_dir, exist_ok=True)
                filename = f"{current_pt_num}_{current_sryym}.pdf"
                out_path = os.path.join(month_dir, filename)
                pdf_bytes = base64.b64decode(item["b64"])

                if not pdf_bytes.startswith(b"%PDF-"):
                    raise RuntimeError(f"Decoded bytes not PDF at row={item['rowNum']}")

                if out_path not in seen_files:
                    tmp_pdf = f"{out_path}.{os.getpid()}.tmp"
                    with open(tmp_pdf, "wb") as f:
                        f.write(pdf_bytes)
                    os.replace(tmp_pdf, out_path)
                    seen_files.add(out_path)
                    page_in_pdf = 1
                else:
                    page_in_pdf = append_pdf(out_path, pdf_bytes)

                done_row_nums.add(rnum)
                manifest_rows.append({
                    "seq": global_seq,
                    "list_page": page_no,
                    "row_num": item["rowNum"],
                    "pt_num": current_pt_num,
                    "is_continuation": "1" if item["ptNum"] == "" else "0",
                    "sryym": current_sryym,
                    "title": current_title,
                    "form_id": item["formId"],
                    "filename": filename,
                    "pdf_pages_so_far": page_in_pdf,
                    "bytes": len(pdf_bytes),
                })

            if detected_sryym and manifest_rows:
                save_manifest(os.path.join(out_root, f"{detected_sryym}_manifest.csv"), manifest_rows)

            if res.get("status") != "done" or res.get("error"):
                raise RuntimeError(f"Batch failed on page {page_no} at startDomIdx={start_idx}: {res.get('error')}")

            start_idx += cur_batch
            elapsed = time.time() - start_time
            print(f"  -> Saved {global_seq} sheets ({len(seen_files)} patient PDFs) in {elapsed:.1f}s")

        if detected_sryym:
            save_manifest(os.path.join(out_root, f"{detected_sryym}_manifest.csv"), manifest_rows)

        # ページ終端判定: 行数が100未満またはスロット総数未満なら最終ページ
        if n_rows < total_slots or n_rows < 100:
            print(f"[Page {page_no}] n_rows={n_rows}, totalSlots={total_slots} -> Reached final page.")
            break

        # 次頁へ移動
        if state.get("b07Disabled"):
            print(f"[Page {page_no}] B07 is disabled -> Reached final page.")
            break

        print(f"[Page {page_no}] Clicking B07 (次頁)...")
        run_chrome_js("window.__xc01.startNextPage()")
        page_res = wait_for_js_var("__xc01PageStatus", "__xc01PageResult", timeout=90.0)
        if page_res["status"] == "creating_timeout":
            raise RuntimeError(f"Timed out waiting for 帳票データ作成中 after B07 on page {page_no}")
        elif page_res["status"] == "no_change":
            print(f"[Page {page_no}] No table change after B07 -> Reached final page.")
            break
        elif page_res["status"] == "dialog":
            raise RuntimeError(f"Dialog appeared on B07 (次頁): {page_res['dialogs']}")
        elif page_res["status"] != "changed":
            raise RuntimeError(f"Error on B07 (次頁): {page_res}")

        page_no += 1
        state = json.loads(run_chrome_js("window.__xc01.getState()"))

    if not detected_sryym:
        raise RuntimeError("Could not determine sryym")

    manifest_path = os.path.join(out_root, f"{detected_sryym}_manifest.csv")
    save_manifest(manifest_path, manifest_rows)

    month_dir = os.path.join(out_root, detected_sryym)
    summary = count_dir(month_dir)
    elapsed = time.time() - start_time
    print("=" * 60)
    print(f"COMPLETED {detected_sryym} in {elapsed:.1f}s")
    print(f"  Sheets exported : {global_seq}")
    print(f"  Unique patients : {len(seen_files)}")
    print(f"  PDF file count  : {summary['fileCount']}")
    print(f"  PDF total pages : {summary['totalPages']}")
    print(f"  Multi-page PDFs : {len(summary['multiPageFiles'])}")
    print(f"  Manifest CSV    : {manifest_path}")
    print("=" * 60)

    if summary["totalPages"] != global_seq:
        raise RuntimeError(
            f"Page count mismatch! Exported {global_seq} sheets but PDF totalPages={summary['totalPages']}"
        )
    if summary["fileCount"] != len(seen_files):
        raise RuntimeError(
            f"File count mismatch! Seen {len(seen_files)} unique patients but dir has {summary['fileCount']} files"
        )


def main():
    parser = argparse.ArgumentParser(description="Export all receipt PDFs from WebORCA XC01 screen")
    parser.add_argument("--out-root", default=REPO_ROOT, help="Output root directory")
    parser.add_argument("--batch-size", type=int, default=15, help="Rows per JS batch")
    parser.add_argument("--sryym", default="", help="Fallback sryym if blank (e.g. R8.11)")
    args = parser.parse_args()

    export_all(args.out_root, batch_size=args.batch_size, expected_sryym=args.sryym)


if __name__ == "__main__":
    main()
