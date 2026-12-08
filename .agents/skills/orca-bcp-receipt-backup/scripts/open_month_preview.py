#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebORCA 42 明細書「2 点検用レセプト（院外処方含）」作成・再印刷 →「F10:プレビュー」自動遷移スクリプト

指定の診療年月（例: "R 8.10", "R 8. 9"）について、
--tenken-create 指定時は R03 で「レセプト新規作成」＋「2 点検用レセプト（院外処方含）」を厳密に選択して一括作成し、
R02 の FILEKBN に「【点検用】」が含まれることを検証した上で、
物理印刷ではなく必ず「F10:プレビュー」のみを実行して XC01 に1ページ目を表示する。
"""

import argparse
import json
import re
import time

from export_xc01 import normalize_sryym, run_chrome_js


TENKEN_OPTION = "2 点検用レセプト（院外処方含）"


def to_orca_sryym_input(target_sryym: str) -> str:
    """'R8.9', 'R 8. 9', 'R8.12' などをORCA入力欄形式 ('R 8. 9', 'R 8.12') へ正規化する。"""
    norm = normalize_sryym(target_sryym)
    m = re.fullmatch(r"([A-Za-z]+)(\d+)\.(\d+)", norm)
    if not m:
        raise ValueError(f"Unsupported sryym format: {target_sryym}")
    era = m.group(1).upper()
    yr = int(m.group(2))
    mo = int(m.group(3))
    if not (1 <= mo <= 12):
        raise ValueError(f"Month out of range in sryym: {target_sryym}")
    return f"{era}{yr:2d}.{mo:2d}"


def to_fullwidth_month_label(target_sryym: str) -> str:
    """'R 8.10' -> '令和　８年１０月', 'R 8. 9' -> '令和　８年　９月' を返す。"""
    norm = normalize_sryym(target_sryym)
    m = re.fullmatch(r"R(\d+)\.(\d+)", norm)
    if not m:
        raise ValueError(f"Unsupported sryym format: {target_sryym}")
    yr = int(m.group(1))
    mo = int(m.group(2))
    fw_digits = str.maketrans("0123456789", "０１２３４５６７８９")
    yr_str = (f"{yr:2d}".replace(" ", "　")).translate(fw_digits)
    mo_str = (f"{mo:2d}".replace(" ", "　")).translate(fw_digits)
    return f"令和{yr_str}年{mo_str}月"


def get_visible_windows() -> list:
    js = r'''
    (function() {
      return JSON.stringify(
        Array.from(document.querySelectorAll("[data-class=GtkWindow], .gtk-window"))
          .filter(w => getComputedStyle(w).display !== "none")
          .map(w => w.id)
      );
    })()
    '''
    return json.loads(run_chrome_js(js))


def wait_for_window(target_id: str, timeout: float = 15.0) -> list:
    t0 = time.time()
    while time.time() - t0 < timeout:
        wins = get_visible_windows()
        if target_id in wins:
            return wins
        time.sleep(0.3)
    raise TimeoutError(f"Timed out waiting for window {target_id}; visible={get_visible_windows()}")


def open_month_preview(target_sryym: str, tenken_create: bool = False):
    expected_norm = normalize_sryym(target_sryym)
    orca_sryym = to_orca_sryym_input(target_sryym)
    expected_jp_ym = to_fullwidth_month_label(target_sryym)
    wins = get_visible_windows()
    print(f"[Nav] Initial visible windows: {wins}, target={orca_sryym} ({expected_jp_ym}), tenken_create={tenken_create}")

    skip_create = False
    if tenken_create and "R02" in wins and len(wins) == 1:
        cur_filekbn = run_chrome_js('document.getElementById("R02.fi6.FILEKBN")?.value || ""')
        if cur_filekbn.startswith("【点検用】") and expected_jp_ym in cur_filekbn:
            print(f"[Nav] Already on R02 with matching 【点検用】 batch: '{cur_filekbn}'")
            skip_create = True

    if not skip_create:
        if "RID1" in wins:
            print("[Nav] Clearing existing RID1 dialog (clicking B01 戻る)...")
            run_chrome_js('document.getElementById("RID1.fixed1.B01")?.click(); "ok";')
            time.sleep(0.8)
            wins = get_visible_windows()

        if "XC01" in wins:
            print("[Nav] Clicking XC01.fixed32.B01 (戻る)...")
            run_chrome_js('document.getElementById("XC01.fixed32.B01").click(); "ok";')
            wins = wait_for_window("R02", timeout=15.0)

        if "R02" in wins:
            print("[Nav] Clicking R02.fi6.B01 (戻る)...")
            run_chrome_js('document.getElementById("R02.fi6.B01").click(); "ok";')
            wins = wait_for_window("R03", timeout=15.0)

        if "R03" not in wins:
            raise RuntimeError(f"Expected R03 window, got: {wins}")

        mode_js = r'''
        (function() {
          const syokbn = document.getElementById("R03.fixed6.SYOKBN");
          return syokbn && syokbn.nextElementSibling ? syokbn.nextElementSibling.innerText.trim() : "";
        })()
        '''
        lbl = run_chrome_js(mode_js)
        desired_lbl = "レセプト新規作成" if tenken_create else "作成済レセプト再印刷"
        if lbl != desired_lbl:
            print(f"[Nav] Current R03 mode='{lbl}', clicking R03.fixed6.B07 (印刷区分)...")
            run_chrome_js('document.getElementById("R03.fixed6.B07").click(); "ok";')
            time.sleep(0.6)
            lbl = run_chrome_js(mode_js)
        if lbl != desired_lbl:
            raise RuntimeError(f"Failed to switch R03 mode to '{desired_lbl}'; actual='{lbl}'")
        print(f"[Nav] Verified R03 mode='{lbl}'")

        if tenken_create:
            set_prtkbn_js = f'''
            (function() {{
              const inp = document.getElementById("R03.fixed6.PRTKBNCOMBO.PRTKBN");
              inp.focus();
              inp.value = {json.dumps(TENKEN_OPTION)};
              inp.dispatchEvent(new Event("input", {{bubbles: true}}));
              inp.dispatchEvent(new Event("change", {{bubbles: true}}));
              inp.dispatchEvent(new KeyboardEvent("keydown", {{key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}}));
              inp.dispatchEvent(new KeyboardEvent("keyup", {{key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}}));
              return inp.value;
            }})()
            '''
            prt_val = run_chrome_js(set_prtkbn_js)
            time.sleep(0.4)
            prt_check = run_chrome_js('document.getElementById("R03.fixed6.PRTKBNCOMBO.PRTKBN")?.value || ""')
            if prt_check != TENKEN_OPTION:
                raise RuntimeError(f"SAFETY ABORT: PRTKBN is '{prt_check}', expected '{TENKEN_OPTION}'")
            print(f"[Nav] Verified PRTKBN='{prt_check}'")

        # 診療年月を設定して確定
        set_sryym_js = f'''
        (function() {{
          const el = document.getElementById("R03.fixed6.SRYYM");
          el.focus();
          el.value = {json.dumps(orca_sryym)};
          el.dispatchEvent(new Event("input", {{bubbles: true}}));
          el.dispatchEvent(new Event("change", {{bubbles: true}}));
          el.dispatchEvent(new KeyboardEvent("keydown", {{key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}}));
          el.dispatchEvent(new KeyboardEvent("keyup", {{key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true}}));
          return el.value;
        }})()
        '''
        actual_val = run_chrome_js(set_sryym_js)
        time.sleep(0.5)

        if tenken_create:
            # 確定直前の最終安全確認
            precheck = json.loads(run_chrome_js(r'''
            (function() {
              const syokbn = document.getElementById("R03.fixed6.SYOKBN");
              return JSON.stringify({
                mode: syokbn && syokbn.nextElementSibling ? syokbn.nextElementSibling.innerText.trim() : "",
                nyugai: document.getElementById("R03.fixed6.NYUGAIKBNCOMBO.NYUGAIKBN")?.value || "",
                prtkbn: document.getElementById("R03.fixed6.PRTKBNCOMBO.PRTKBN")?.value || "",
                ikkatu: !!document.getElementById("R03.fixed6.IKKATU")?.checked,
                datakbn1: !!document.getElementById("R03.fixed6.DATAKBN1")?.checked,
                sryym: document.getElementById("R03.fixed6.SRYYM")?.value || ""
              });
            })()
            '''))
            if (
                precheck["mode"] != "レセプト新規作成"
                or precheck["prtkbn"] != TENKEN_OPTION
                or not precheck["ikkatu"]
                or not precheck["datakbn1"]
                or normalize_sryym(precheck["sryym"]) != expected_norm
            ):
                raise RuntimeError(f"SAFETY ABORT before R03 B12: {precheck}")

        print(f"[Nav] Set R03.fixed6.SRYYM='{actual_val}', clicking R03.fixed6.B12 (確定)...")
        run_chrome_js('document.getElementById("R03.fixed6.B12").click(); "ok";')

        # (RID1)確認画面の確認（1年以上前の月は 1030 → 1001/1002 の順に最大2回確認が出る場合がある）
        for step_idx in range(3):
            t_dlg = time.time()
            cur_wins = get_visible_windows()
            while "RID1" not in cur_wins and "R99" not in cur_wins and "R02" not in cur_wins:
                if time.time() - t_dlg > 15.0:
                    raise TimeoutError(f"Timed out waiting for RID1/R99/R02; visible={cur_wins}")
                time.sleep(0.3)
                cur_wins = get_visible_windows()

            if "RID1" not in cur_wins:
                break

            rid1_info = json.loads(run_chrome_js(r'''
            (function() {
              return JSON.stringify({
                code: document.getElementById("RID1.fixed1.ID1CODE")?.value?.trim() || "",
                msg: document.getElementById("RID1.fixed1.ID1MSG")?.value?.trim() || ""
              });
            })()
            '''))
            print(f"[Nav] RID1 dialog ({step_idx + 1}): code={rid1_info['code']} msg={rid1_info['msg']}")
            if rid1_info["code"] == "1030" and "一年以上前" in rid1_info["msg"]:
                run_chrome_js('document.getElementById("RID1.fixed1.B12").click(); "ok";')
                time.sleep(0.8)
                continue
            elif tenken_create and rid1_info["code"] == "1001" and "新規作成処理" in rid1_info["msg"]:
                run_chrome_js('document.getElementById("RID1.fixed1.B12").click(); "ok";')
                break
            elif not tenken_create and rid1_info["code"] == "1002" and "再印刷" in rid1_info["msg"]:
                run_chrome_js('document.getElementById("RID1.fixed1.B12").click(); "ok";')
                break
            else:
                raise RuntimeError(f"Unexpected RID1 dialog: {rid1_info}")

        # tenken_create 時は R99(一括作成ジョブ) 完了を待って R02 へ遷移、reprint 時は直接 R02 待機
        t0 = time.time()
        while time.time() - t0 < 180.0:
            r99_state = json.loads(run_chrome_js(r'''
            (function() {
              const wins = Array.from(document.querySelectorAll("[data-class=GtkWindow], .gtk-window"))
                .filter(w => getComputedStyle(w).display !== "none")
                .map(w => w.id);
              const b12 = document.getElementById("R99.fixed6.B12");
              const r99 = document.getElementById("R99");
              const rows = r99 ? Array.from(r99.querySelectorAll("table tr")).map(r => Array.from(r.cells).map(c => c.innerText.trim())) : [];
              return JSON.stringify({
                wins,
                b12Disabled: b12 ? b12.disabled : true,
                row1: rows[1] || null
              });
            })()
            '''))
            cur_wins = r99_state["wins"]
            if "R02" in cur_wins and "R99" not in cur_wins and "RID1" not in cur_wins:
                break
            if "RERR" in cur_wins:
                err = run_chrome_js('document.getElementById("RERR")?.innerText || ""')
                raise RuntimeError(f"Error dialog during R03->R02: {err}")
            if "R99" in cur_wins:
                if r99_state["row1"] and r99_state["row1"][4]:
                    raise RuntimeError(f"ORCA batch error in R99: {r99_state['row1']}")
                if not r99_state["b12Disabled"]:
                    print(f"[Nav] Batch finished ({r99_state['row1']}), clicking R99.fixed6.B12...")
                    run_chrome_js('document.getElementById("R99.fixed6.B12").click(); "ok";')
                else:
                    run_chrome_js('document.getElementById("R99.fixed6.B11")?.click(); "ok";')
            time.sleep(2.0)
        else:
            raise TimeoutError(f"Timed out waiting for R02; visible={get_visible_windows()}")

    r02_info = json.loads(run_chrome_js(r'''
    (function() {
      return JSON.stringify({
        filekbn: document.getElementById("R02.fi6.FILEKBN")?.value || "",
        creymd: document.getElementById("R02.fi6.CREYMD")?.value || "",
        kensu: document.getElementById("R02.fi6.KENSU")?.value || "",
        page: document.getElementById("R02.fi6.PAGE")?.value || "",
        chk35: !!document.getElementById("R02.fi6.scroll2.view1.fi3.CHK35")?.checked,
        page35: document.getElementById("R02.fi6.scroll2.view1.fi3.PAGE35")?.value || ""
      });
    })()
    '''))
    print(f"[Nav] R02 loaded: {r02_info}")

    if tenken_create:
        if not r02_info["filekbn"].startswith("【点検用】") or expected_jp_ym not in r02_info["filekbn"]:
            raise RuntimeError(f"SAFETY ABORT: R02 FILEKBN is NOT 点検用 for {expected_jp_ym}: {r02_info}")

    # 印刷ボタン(R02.fi6.B12) → RID3では必ず F10:プレビュー(B10) のみを押す
    run_chrome_js('document.getElementById("R02.fi6.B12").click(); "ok";')
    wait_for_window("RID3", timeout=15.0)
    b10_text = run_chrome_js('document.getElementById("RID3.fixed1.B10")?.innerText?.trim() || ""')
    if "プレビュー" not in b10_text:
        raise RuntimeError(f"RID3.fixed1.B10 is not preview button: '{b10_text}'")
    print(f"[Nav] Clicking RID3.fixed1.B10 ('{b10_text}') — NO physical printing...")
    run_chrome_js('document.getElementById("RID3.fixed1.B10").click(); "ok";')

    # R99処理完了およびXC01表示・1行目blob準備待機
    time.sleep(2.0)
    t1 = time.time()
    while time.time() - t1 < 90.0:
        state = json.loads(run_chrome_js(r'''
        (function() {
          const wins = Array.from(document.querySelectorAll("[data-class=GtkWindow], .gtk-window"))
            .filter(w => getComputedStyle(w).display !== "none")
            .map(w => w.id);
          const r99B12 = document.getElementById("R99.fixed6.B12");
          const clist = document.getElementById("XC01.fixed32.scrolledwindow26.CLIST");
          const ps = document.getElementById("XC01.fixed32.PSAREA");
          const errmsg = document.getElementById("XC01.fixed32.ERRMSG");
          let firstRow = null;
          let nonEmpty = 0;
          if (clist) {
            for (let j = 1; j < clist.rows.length; j++) {
              const cells = Array.from(clist.rows[j].cells).map(c => c.innerText.trim());
              if (cells.some(x => x !== "")) {
                nonEmpty++;
                if (!firstRow) firstRow = cells;
              }
            }
          }
          return JSON.stringify({
            wins,
            r99B12Disabled: r99B12 ? r99B12.disabled : true,
            nonEmpty,
            firstRow,
            errmsg: errmsg ? errmsg.innerText.trim() : "",
            psData: ps ? (ps.data || "") : ""
          });
        })()
        '''))

        wins = state["wins"]
        if "R99" in wins:
            if not state["r99B12Disabled"]:
                print("[Nav] R99 finished, clicking F12:プレビュー...")
                run_chrome_js('document.getElementById("R99.fixed6.B12").click(); "ok";')
            else:
                run_chrome_js('document.getElementById("R99.fixed6.B11")?.click(); "ok";')
        elif "XC01" in wins:
            fr = state["firstRow"]
            if (
                state["nonEmpty"] > 0
                and fr
                and fr[0] == "1"
                and normalize_sryym(fr[3]) == expected_norm
                and state["psData"].startswith("blob:")
            ):
                print(f"[Nav] XC01 ready for {expected_norm}: rows={state['nonEmpty']}, firstRow={fr}")
                return
            run_chrome_js('document.getElementById("XC01.fixed32.B02")?.click(); "ok";')
        else:
            raise RuntimeError(f"Unexpected windows while waiting for XC01: {state}")

        time.sleep(2.0)

    raise TimeoutError(f"Timed out waiting for XC01 preview for {target_sryym}")


def main():
    parser = argparse.ArgumentParser(description="Open WebORCA XC01 preview for a target month")
    parser.add_argument("sryym", help='Target SRYYM string, e.g. "R8.12", "R 8.12", "R8.9", or "R 8. 9"')
    parser.add_argument("--tenken-create", action="store_true", help="Create new 点検用レセプト（院外処方含） batch before preview")
    args = parser.parse_args()
    open_month_preview(args.sryym, tenken_create=args.tenken_create)


if __name__ == "__main__":
    main()
