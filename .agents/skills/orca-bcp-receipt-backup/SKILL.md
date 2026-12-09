---
name: orca-bcp-receipt-backup
description: >-
  電子カルテ停止時のBCP（事業継続計画）対策として、macOS上のGoogle Chromeで開いたWebORCA（ORCAクラウド）の
  「42 明細書」から「2 点検用レセプト（院外処方含）」を一括作成・プレビュー表示し、物理印刷を行わずに
  全ページのPDFを `<診療年月>/<患者ID>_<診療年月>.pdf`（複数枚レセプトは1ファイルへページ結合）として
  ローカルへオフライン保存・全件検証する。WebORCAでのレセプトPDFバックアップやBCP用レセプト保存を求められた際に使用する。
---

# ORCAクラウド（WebORCA）点検用レセプト BCPオフラインバックアップ

## 1. 趣旨（Purpose & Core Principles）

ランサムウェア等のサイバー攻撃やネットワーク・サーバ障害によって電子カルテが停止した際（BCP発動時）でも、来院患者の**直近の傷病名・処置・検査・院外処方薬の内容**をオフライン環境で即座に参照できるよう、WebORCA上のレセプトを月別・患者ID別のPDFファイルとしてローカル保存する。

WebORCAには全患者のレセプトを患者ID別PDFへ一括エクスポートする機能が存在しないため、ChromeのJavaScript制御とmacOS標準の`PDFKit`を組み合わせ、以下の4原則を厳守して自動保存を行う。

### 最重要原則（Must-Follow Rules）

1. **必ず「2 点検用レセプト（院外処方含）」で作成すること（「1 提出用レセプト」は不可）**
   - 院外処方を行う医療機関では、レセプト請求時に作成される「1 提出用レセプト」には処方箋料のみが印字され、**院外処方の薬剤名・用法・用量が一切記載されない**。
   - BCP対策として「患者がどの薬をどれだけ飲んでいるか」を確認するためには、`42 明細書`（`R03`）で必ず **「レセプト新規作成」＋「2 入院外」＋「2 点検用レセプト（院外処方含）」** を指定して作成する必要がある。
   - 「作成済レセプト再印刷」で過去月を呼び出すだけでは、請求時の提出用データが残っている場合があり薬が印字されないため、`R02` 画面の `FILEKBN` が **`【点検用】令和○年○月入院外一括作成分`** であることを必ず確認し、異なる場合は点検用モードで新規一括作成を行う。
2. **紙への物理印刷は絶対に行わないこと（「F10:プレビュー」のみ使用）**
   - `(RID3)確認画面` では `RID3.fixed1.B12`（`F12:印刷する`）を絶対に押さず、必ず **`RID3.fixed1.B10`（`F10:プレビュー`）** のみをクリックする。
   - 処理完了後は `lpstat -o` でmacOSの印刷キューが空（0件）であることを確認する。
3. **患者ID別の命名と続紙（複数枚レセプト）の自動結合**
   - `(XC01)プレビュー選択画面` の一覧では、同一患者の2枚目以降（続紙）の「患者番号」セルが空欄になる（または100行ページ境界をまたいで同一患者番号が出現する）。
   - 空欄時は直前の患者番号を引き継ぎ、同一患者のPDFを `PDFKit`（`pdf_tool append`）で1つの複数ページPDF `<患者ID>_<診療年月>.pdf`（例: `999999_R8.11.pdf`）へ自動結合する。
4. **門外不出のPII/PHI保護（クラウドLLM送信禁止・ローカルLLM限定）**
   - 取得したレセプトPDF・マニフェストCSV・`karte2/`・`bcp_search_index.db`・検索Web画面（`:8420`）には患者氏名・生年月日・傷病名・処方薬等の要配慮個人情報が含まれており**門外不出**である。
   - クラウドLLMのコンテキスト（ファイル読込、標準出力への実患者データ表示、`browser` サブエージェントによる実患者画面閲覧・スクリーンショット撮影）へ絶対に読み込ませないこと。
   - 患者データを対象にLLM（要約・AI検索・解析・品質監査等）を使用する場合は、必ず院内Mac上で完全オフライン稼働する**ローカルLLM（例: `gemma4:12b`）** のみを使用し、動作確認・検証時は件数・HTTPステータス・ダミーデータのみを用いること。

---

## 2. 前提条件（Prerequisites）

1. **WebORCAの画面**: macOS上のGoogle Chromeの最初のウィンドウ・アクティブタブで `https://weborca.cloud.orcamo.jp/client.html` にログインし、`42 明細書` 関連画面（`R03`, `R02`, または `XC01`）が開いていること。
2. **ChromeのJavaScript許可設定**: メニューバーの **「表示」＞「デベロッパー」＞「Apple Events からの JavaScript を許可」** がオンになっていること。
3. **macOS標準ツール**: `/usr/bin/python3`, `/usr/bin/osascript`, `/usr/bin/swiftc`（Xcode Command Line Tools）が利用可能であること。
4. **macOS TCC（フルディスクアクセス）**: `launchd` 経由で共有フォルダ（`/Volumes/ファイル/カルテ`）を同期・ライブ参照するには、システム設定「フルディスクアクセス」へ `/bin/bash`, `/usr/bin/rsync`, Python 実行ファイルを許可する。

---

## 3. スクリプト構成（Scripts：全13ソースファイル）

- [open_month_preview.py](./scripts/open_month_preview.py): `R03` で「レセプト新規作成」＋「2 点検用レセプト（院外処方含）」を選択して一括作成し、`R02` で `【点検用】` を検証した上で `F10:プレビュー` を開く。
- [export_xc01.py](./scripts/export_xc01.py): `(XC01)プレビュー選択画面` の全ページを巡回し、`XC01.fixed32.PSAREA` の `blob:` URLからPDFバイナリを直接取得し、`<out_root>/<診療年月>/<患者ID>_<診療年月>.pdf` へ保存・結合し、`<診療年月>_manifest.csv` をバッチ単位で逐次保存・生成する。
- [pdf_tool.swift](./scripts/pdf_tool.swift): macOS `PDFKit` を利用したPDF結合・ページ集計・「点検用」記載検査・検索インデックス用テキスト抽出（`extract_dir` / `extract_paths`）ヘルパー（初回実行時に `pdf_tool` バイナリへ自動コンパイルされる）。
- [verify_tenken_backup.py](./scripts/verify_tenken_backup.py): 保存された月別フォルダのPDFファイル数・総ページ数・マニフェストCSV行数一致・全件「点検用」記載100%・`lpstat -o` 印刷キュー空を一括検証する。
- [sync_karte2.sh](./scripts/sync_karte2.sh): 共有フォルダ `/Volumes/ファイル/カルテ` からローカル `karte2/` への片方向増分同期＆増分インデックス更新（`--quiet-if-unmounted --reindex` 対応、PIIファイル名非出力）。
- [daily_bcp_sync.py](./scripts/daily_bcp_sync.py) / [daily_bcp_sync.sh](./scripts/daily_bcp_sync.sh): 平日21:00の1日1回定期実行＆PC起動/再起動時チェック。`kern.boottime` による再起動検知、平日21:00スロット取りこぼし検知、カルテ2号同期＆検索DB更新＆件数一致照合、NAS（`/Volumes/Backup`）＆外付けHDD（`/Volumes/篠永安秀`）へのダブルバックアップ、検索サーバ（`:8420`）ヘルスチェック、異常・再起動・取りこぼし時のPIIゼロメール通知を統括する。
- [notify_mail.py](./scripts/notify_mail.py): `logs/mail_config.json`（chmod `0600`）＋ macOS Keychain（`karte-bcp-smtp`）を用いた Gmail SMTP 通知ヘルパー（`--setup` / `--test` / `--check-config`）。
- [build_search_index.py](./scripts/build_search_index.py): 取得済みレセプトPDFおよびカルテ2号PDFから患者番号・氏名・カナ・生年月日・傷病名・院外処方薬・診療項目・経過記録を抽出し、院内LAN検索サーバ用のSQLite FTS5インデックス（`bcp_search_index.db`）を増分更新する。
- [bcp_search_server.py](./scripts/bcp_search_server.py): 院内LAN限定・読み取り専用の検索・PDF配信Webサーバ（既定ポート `8420`、`8080` は他用途と競合するため使用禁止）。HTML配信時は `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` を返し、`/karte-pdf/` は共有フォルダとローカル `karte2/` をハイブリッド配信する。
- [manage_server.sh](./scripts/manage_server.sh): 検索Webサーバおよび平日21時同期LaunchAgentの起動・停止・再起動（`restart`）・状態確認・常駐化（`install-agent` / `install-sync-agent` / `sync-now`）を管理する（※`Karte-BCP-Local` リポジトリ配下の `./scripts/manage_server.sh` を実行すること）。
- [audit_karte2_local_llm.py](./scripts/audit_karte2_local_llm.py): 院内オフラインのローカルLLM（`gemma4:12b`）でカルテ2号のテキスト抽出品質を監査するスクリプト（PII非出力）。
- [sync_to_nas.sh](./scripts/sync_to_nas.sh): SQLite WAL チェックポイント実行後、院内NAS（既定 `/Volumes/Backup/Karte-BCP-Local`）または外付けHDD（`/Volumes/篠永安秀/Karte-BCP-Local` 等）へ片方向 `rsync` バックアップを実行・検証する（※`Karte-BCP-Local` リポジトリ配下の `./scripts/sync_to_nas.sh` を実行すること）。

---

## 4. 一連の実行手順（Workflow）

### Step 1: 対象月の「点検用レセプト」作成とプレビュー表示

対象月（例: `"R8.12"`, `"R 8.12"`, `"R9.1"`, `"R 9. 1"` — スペース有無はスクリプト内でORCA形式 `"R 9. 1"` へ自動正規化される）を指定して実行する。

```bash
python3 -u ./scripts/open_month_preview.py --tenken-create "R8.12"
```

- **すでに `XC01` に該当月の「点検用レセプト」1ページ目が表示されている場合**（または `R02` に `【点検用】` が開いている場合）：
  - `XC01` に1ページ目がすでに表示済みなら Step 1 をスキップして Step 2 へ進める（ただし取得前に1件 `blob:` を保存し `pdf_tool info` で「点検用」が含まれることを必ず確認する）。
- **安全停止機能**:
  - `R03.fixed6.PRTKBNCOMBO.PRTKBN` が `"2 点検用レセプト（院外処方含）"` でない場合、または `R02.fi6.FILEKBN` が `【点検用】` で始まらない場合は確定・印刷を行わず即時エラー終了する。
  - `(RID3)` では必ず `RID3.fixed1.B10`（`F10:プレビュー`）のみを押下する。

### Step 2: `XC01` 全ページのPDF取得・患者別結合

`XC01` に1ページ目が表示された状態で実行する（`--out-root` にバックアップ先リポジトリを指定する）。既存の提出用データを作り直す場合は、先に該当月フォルダとマニフェストを削除してから実行する。

```bash
python3 -u ./scripts/export_xc01.py --out-root "/path/to/Karte-BCP-Local" --batch-size 15 --sryym "R8.12"
```

- **出力結果**:
  - `<out_root>/R8.12/<患者ID>_R8.12.pdf`（同一患者の複数枚レセプトは1ファイルに結合）
  - `<out_root>/R8.12_manifest.csv`（全シートの取得ログ）
- **自動レジューム**:
  - 1ページ目の途中や2ページ目以降（例: 番号 `101` や `201`）から再開された場合でも、既存の `<診療年月>_manifest.csv` を読み込んで記録済み行をスキップし、同一患者の続紙が続いた場合も重複なくページ結合を行う。

### Step 3: 複数月を連続実行する場合の例

```bash
set -e
ROOT="/path/to/Karte-BCP-Local"
SCRIPTS="./scripts"

for spec in "R 8.12|R8.12" "R 8.11|R8.11"; do
  SRYYM="${spec%%|*}"
  DIR="${spec##*|}"
  rm -rf "$ROOT/$DIR" "$ROOT/${DIR}_manifest.csv"
  python3 -u "$SCRIPTS/open_month_preview.py" --tenken-create "$SRYYM"
  python3 -u "$SCRIPTS/export_xc01.py" --out-root "$ROOT" --batch-size 15 --sryym "$DIR"
done
```

### Step 4: 全件検証（必須）

取得完了後、必ず以下を実行して検証する。

```bash
python3 -u ./scripts/verify_tenken_backup.py --out-root "/path/to/Karte-BCP-Local"
```

合格基準（すべてパスすること）:
1. 各月で `pages == manifest`（PDF総ページ数とマニフェスト行数が100%一致）
2. 各月で `点検用 == files`（**全PDFファイルの100%に「点検用」が印字**されていること）
3. `Print Queue (lpstat -o): EMPTY (0 jobs)`（物理印刷キューにジョブが入っていないこと）

### Step 5: 検索インデックス更新・検索サーバ確認/再起動・ダブルバックアップ＆平日21時自動同期

新規月の保存・検証が完了したら、検索データベースを増分更新して院内LAN検索サーバ（既定ポート `8420`）の稼働を確認し、NAS・外付けHDDバックアップへ反映する。`web/index.html` のみの更新時はサーバ再起動不要でブラウザ再読込のみで即時反映されるが、`scripts/bcp_search_server.py` 等のバックエンド更新時は **`manage_server.sh restart` による再起動** を実行する（NAS・外付けHDDへの同期は通常平日21:00の `Karte2SyncAgent` に委ね、月次追加後や即時反映が必要な場合のみ `sync_to_nas.sh` を手動実行）。

```bash
cd "/path/to/Karte-BCP-Local"

python3 -u ./scripts/build_search_index.py --out-root "/path/to/Karte-BCP-Local"
# 検索サーバ（既定ポート 8420）の状態確認・再起動・平日21時同期LaunchAgent管理
./scripts/manage_server.sh status
./scripts/manage_server.sh restart
./scripts/manage_server.sh install-agent
./scripts/manage_server.sh install-sync-agent
./scripts/manage_server.sh sync-now

# メール通知の初回設定（新規環境のみ）
python3 ./scripts/notify_mail.py --setup
python3 ./scripts/notify_mail.py --test

# 院内NAS・外付けHDDへ手動片方向同期（--dry-run で事前確認可）
./scripts/sync_to_nas.sh --dry-run
./scripts/sync_to_nas.sh "/Volumes/Backup/Karte-BCP-Local"
./scripts/sync_to_nas.sh "/Volumes/篠永安秀/Karte-BCP-Local"
```

- **院内LAN検索Web UI（`web/index.html`）および配信仕様**:
  - **3ペインリサイザブル構成**: 左（検索・患者一覧）⇔ 中央（処方・傷病名・診療項目・カルテ2号用紙タブ）⇔ 右（PDF原本）の境界にドラッグ可能なリサイザー（スプリッター）を備え、幅比率を `localStorage` に保存・ダブルクリックで初期値リセット可能。ブラウザ幅 `1024px` 超の3ペイン表示〜`1024px` 以下の3タブ切替表示まで、カードや受診月ボタンの重複・潰れなく追従する。
  - **カルテ2号用紙統合閲覧**: `すべて`・`患者`・`カルテ2号` の横断検索、年月・カルテ内キーワード絞り込み、レセプト同月からの2号クイック遷移、SOAP・診療報酬セクション別整形表示／整形・原本切替トグル、折りたたみ時 `S` 先頭2行プレビュー表示、`/karte-pdf/` ハイブリッドライブ配信に対応。
  - **受診月タブ折りたたみ＆タイムライン表示**: 中央ペインの受診月チップ一覧を展開／折りたたみで切り替え可能。全月処方タイムラインの一括比較にも対応。
  - **非HTTPS院内LAN対応ワンクリックコピー＆トースト通知**: `http://192.168.72.10:8420/` 等のHTTP接続（非Secure Context）でも `execCommand("copy")` フォールバックにより確実にクリップボードへコピーでき、院外処方薬一覧・傷病名一覧・診療項目・全月処方タイムライン各月・接続URL一覧のそれぞれからコピー＋トースト通知が可能。
  - **HTML配信キャッシュ無効化**: `bcp_search_server.py` はHTML配信時に `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` を返すため、`web/index.html` のみの更新時はサーバ再起動不要でブラウザ再読込のみでUI更新が即時反映される（バックエンド更新時は再起動が必要）。

---

## 5. WebORCA DOM構造リファレンス

| 画面ID | 画面名 | 主要コントロールIDと役割 |
| :--- | :--- | :--- |
| **R03** | レセプト作成−作成指示（42 明細書） | `R03.fixed6.B07`（印刷区分トグル）, `R03.fixed6.SYOKBN`（`レセプト新規作成` / `作成済レセプト再印刷`）, `R03.fixed6.PRTKBNCOMBO.PRTKBN`（`2 点検用レセプト（院外処方含）`）, `R03.fixed6.SRYYM`（診療年月）, `R03.fixed6.B12`（確定） |
| **RID1** | 確認画面 | `RID1.fixed1.ID1CODE`（`1030`:1年以上前確認 / `1001`:新規作成 / `1002`:再印刷）, `RID1.fixed1.ID1MSG`, `RID1.fixed1.B12`（ＯＫ）, `RID1.fixed1.B01`（戻る） |
| **R99** | 処理結果 | `R99.fixed6.B11`（F11:状態更新）, `R99.fixed6.B12`（F12:印刷 / プレビュー） |
| **R02** | レセプト作成−印刷指示 | `R02.fi6.FILEKBN`（`【点検用】令和○年○月入院外一括作成分` を検証）, `R02.fi6.KENSU`, `R02.fi6.PAGE`, `R02.fi6.scroll2.view1.fi3.CHK35`（自費は既定未選択）, `R02.fi6.B12`（印刷）, `R02.fi6.B01`（戻る） |
| **RID3** | 確認画面（印刷/プレビュー） | **`RID3.fixed1.B10`（`F10:プレビュー` のみ使用）**, `RID3.fixed1.B12`（`F12:印刷する` ※使用禁止） |
| **XC01** | プレビュー選択画面 | `XC01.fixed32.scrolledwindow26.CLIST`（1頁100行テーブル）, `XC01.fixed32.SELNUM`, `XC01.fixed32.PSAREA`（`<object data="blob:...">`）, `XC01.fixed32.B08`（次行）, `XC01.fixed32.B07`（次頁）, `XC01.fixed32.B02`（状態）, `XC01.fixed32.ERRMSG`, `XC01.fixed32.B01`（戻る） |

---

## 6. よくあるトラブルと対処法

- **「AppleScript からの JavaScript の実行がオフになっています」エラーが出る**:
  - Chromeメニュー「表示」＞「デベロッパー」＞「Apple Events からの JavaScript を許可」をオンにする。
- **`XC01` で「次頁」（`B07`）押下後に「帳票データ作成中です。」が長引く場合**:
  - 長時間放置された古いプレビューセッションではサーバ側のスプール生成が止まることがある。`export_xc01.py` は `B02`（状態）を最大60秒ポーリングし、バッチ（15件）完了ごとにマニフェストを逐次保存する。画面を手動更新するか `open_month_preview.py` で開き直した後、表示されている行（例: 101行目）から `export_xc01.py` を再実行すれば記録済み行をスキップして続きから重複なく再開できる。
- **薬が印字されていないPDFが混入している**:
  - `verify_tenken_backup.py` で `点検用 < files` となった月は「1 提出用レセプト」が保存されている。該当月フォルダとマニフェストを削除し、`open_month_preview.py --tenken-create` からやり直す。
- **Web UI（`web/index.html`）や検索サーバの更新がブラウザに反映されない**:
  - `bcp_search_server.py` はHTML配信時に `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` を返却するため、`web/index.html` のみの更新はブラウザ再読込のみで反映される。バックエンド（`bcp_search_server.py` 等）を更新した場合やLaunchAgent常駐プロセスが旧コードを掴んでいる場合は `./scripts/manage_server.sh restart` を実行した上でブラウザを再読込する。NAS・外付けHDD側への反映は通常平日21:00の定時同期へ委ね、即時反映したい場合のみ `sync_to_nas.sh` を手動実行する。
- **平日21時同期で「取りこぼし」や「再起動リマインド」メールが届いた場合**:
  - `daily_bcp_sync.py` が再起動時に自動でキャッチアップ同期とNAS/HDDダブルバックアップを実施する。メール内の「総合判定」が `正常復旧 / 完了 (OK)` であれば復旧済み。`異常検知` の場合はメール記載の復旧手順に沿ってマウント状態を確認し `./scripts/manage_server.sh sync-now` を実行する。
