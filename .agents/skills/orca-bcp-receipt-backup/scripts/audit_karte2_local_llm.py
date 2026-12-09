#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
カルテ2号用紙 ローカルLLM（gemma4:12b）品質監査スクリプト

門外不出のPII/PHI保護原則に従い、実患者データ（テキスト・ID・氏名・日付等）は
すべて本プロセス内のメモリと完全オフラインのローカルOllama (gemma4:12b) との間のみで処理し、
標準出力にはPIIを一切含まない抽象スコア・合否JSONのみを出力する。
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.request


OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"


def call_local_ollama(model: str, prompt: str, timeout: int = 180) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "options": {"temperature": 0.1},
    }).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_CHAT_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("message", {}).get("content", "")


def fetch_local_json(url: str) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_json_object(raw_text: str) -> dict:
    s = raw_text.strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        raise ValueError("No JSON object in local LLM response")
    return json.loads(m.group(0))


def sanitize_eval(obj: dict) -> dict:
    """PIIが絶対に紛れ込まないよう、固定のbool/int/列挙値のみを再構築する。"""
    def as_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes")
        if isinstance(v, (int, float)):
            return v != 0
        return False

    def as_score(v):
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 0
        return max(1, min(5, n))

    allowed_issues = {
        "none",
        "garbled_text",
        "truncated_or_empty",
        "date_mismatch",
        "id_mismatch",
        "layout_broken",
        "other",
    }
    raw_issue = str(obj.get("issue_code", "none")).strip().lower()
    issue_code = raw_issue if raw_issue in allowed_issues else "other"

    return {
        "japanese_text_clean": as_bool(obj.get("japanese_text_clean")),
        "id_consistent": as_bool(obj.get("id_consistent")),
        "date_consistent": as_bool(obj.get("date_consistent")),
        "has_clinical_content": as_bool(obj.get("has_clinical_content")),
        "bcp_usability_score": as_score(obj.get("bcp_usability_score")),
        "issue_code": issue_code,
        "pass": as_bool(obj.get("pass")),
    }


def main():
    parser = argparse.ArgumentParser(description="Audit Karte2 extraction & API via local Ollama gemma4:12b (zero-PII output)")
    parser.add_argument("--db", default="bcp_search_index.db", help="Path to SQLite index DB")
    parser.add_argument("--server", default="http://127.0.0.1:8420", help="Local BCP server base URL")
    parser.add_argument("--model", default="gemma4:12b", help="Local Ollama model name")
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print(json.dumps({"error": "DB not found"}))
        sys.exit(1)

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 3パターンの患者をローカルメモリ内のみで選定（ID・氏名等は一切標準出力に出さない）
    samples = []
    try:
        row_both = conn.execute(
            """
            SELECT p.pt_num, k.doc_key, k.visit_date, k.page_count, k.body_text
            FROM patients p
            JOIN karte2_docs k ON k.pt_num = p.pt_num
            WHERE p.has_receipt = 1 AND p.karte_count > 0 AND length(k.body_text) > 100
            ORDER BY k.visit_date DESC
            LIMIT 1
            """
        ).fetchone()
        if row_both:
            samples.append(("both_receipt_and_karte2", dict(row_both)))

        row_k2only = conn.execute(
            """
            SELECT p.pt_num, k.doc_key, k.visit_date, k.page_count, k.body_text
            FROM patients p
            JOIN karte2_docs k ON k.pt_num = p.pt_num
            WHERE p.has_receipt = 0 AND p.karte_count > 0 AND length(k.body_text) > 50
            ORDER BY k.visit_date DESC
            LIMIT 1
            """
        ).fetchone()
        if row_k2only:
            samples.append(("karte2_only_patient", dict(row_k2only)))

        row_multi = conn.execute(
            """
            SELECT p.pt_num, k.doc_key, k.visit_date, k.page_count, k.body_text
            FROM patients p
            JOIN karte2_docs k ON k.pt_num = p.pt_num
            WHERE k.page_count > 1 AND length(k.body_text) > 200
            ORDER BY k.page_count DESC, k.visit_date DESC
            LIMIT 1
            """
        ).fetchone()
        if row_multi:
            samples.append(("multi_page_karte2", dict(row_multi)))
    finally:
        conn.close()

    if len(samples) < 3:
        print(json.dumps({
            "overall_pass": False,
            "error": f"Expected 3 sample patterns, found {len(samples)}",
        }))
        sys.exit(1)

    report_items = []
    all_ok = True

    for label, rec in samples:
        pt_num = rec["pt_num"]
        doc_key = rec["doc_key"]
        try:
            api_data = fetch_local_json(f"{args.server}/api/patient/{pt_num}")
        except Exception as exc:
            print(json.dumps({
                "model": args.model,
                "overall_pass": False,
                "failed_pattern": label,
                "error": f"API fetch failed: {type(exc).__name__}",
            }, ensure_ascii=False))
            sys.exit(1)

        k_match = next((x for x in api_data.get("karte2", []) if x.get("doc_key") == doc_key), None)
        api_ok = bool(
            api_data.get("patient", {}).get("pt_num") == pt_num
            and k_match is not None
            and bool(k_match.get("pdf_url"))
            and bool(k_match.get("body_preview"))
        )

        # ローカルLLMに品質評価させる（出力は厳格にbool/int/enumのみ要求）
        prompt = f"""あなたは医療システム品質監査を行うローカルAIです。
以下のカルテ2号用紙の抽出テキストとメタ整合性情報を評価し、指定されたJSONキーのみを出力してください。
個人情報（氏名・ID・生年月日・傷病名・薬剤名・日時・自由記述文字列）は一切出力に含めないでください。

メタ情報:
- API返却上の患者番号とDB患者番号の一致: {api_data.get("patient", {}).get("pt_num") == pt_num}
- 期待患者番号（フルID。出力には絶対に含めないこと）: {pt_num}
- ファイル名由来の診療日: {rec["visit_date"]}
- 抽出ページ数: {rec["page_count"]}

出力するJSONフォーマット（この7キーのみ、説明文禁止）:
{{
  "japanese_text_clean": trueまたはfalse（文字化けや不自然な制御文字の羅列がないか）,
  "id_consistent": trueまたはfalse（テキスト内のID表記が上記期待患者番号と矛盾しないか）,
  "date_consistent": trueまたはfalse（テキスト内の診療日が上記ファイル名由来診療日付近と矛盾しないか）,
  "has_clinical_content": trueまたはfalse（診察経過・処方・主訴・指示などBCP時に有用な診療内容が含まれているか）,
  "bcp_usability_score": 1〜5の整数（5が最高、電子カルテ停止時の代替閲覧に十分実用的か）,
  "issue_code": "none" | "garbled_text" | "truncated_or_empty" | "date_mismatch" | "id_mismatch" | "layout_broken" | "other",
  "pass": trueまたはfalse
}}

--- 抽出テキスト（先頭3500文字） ---
{(rec["body_text"] or "")[:3500]}
--- 終了 ---
"""
        try:
            raw_resp = call_local_ollama(args.model, prompt)
            parsed = parse_json_object(raw_resp)
        except Exception as exc:
            print(json.dumps({
                "model": args.model,
                "overall_pass": False,
                "failed_pattern": label,
                "error": f"Local LLM audit failed: {type(exc).__name__}",
            }, ensure_ascii=False))
            sys.exit(1)
        safe = sanitize_eval(parsed)
        safe["pattern"] = label
        safe["page_count"] = int(rec["page_count"])
        safe["api_structure_ok"] = api_ok
        safe["receipt_count"] = len(api_data.get("receipts", []))
        safe["karte2_count"] = len(api_data.get("karte2", []))
        if not (safe["pass"] and api_ok):
            all_ok = False
        report_items.append(safe)

    output = {
        "model": args.model,
        "overall_pass": all_ok,
        "sample_count": len(report_items),
        "samples": report_items,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    if not all_ok:
        sys.exit(2)


if __name__ == "__main__":
    main()
