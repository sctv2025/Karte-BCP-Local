# Karte-BCP-Local

電子カルテ停止時（サイバーセキュリティインシデント・システム障害・通信断等）の **BCP（事業継続計画）対策** として、WebORCA（ORCAクラウド）の入院外レセプトを月別・患者ID別のPDFファイルとしてローカルへオフラインバックアップし、院内同一ネットワーク（LAN）から検索・閲覧するためのリポジトリです。

## 趣旨と設計方針

- **必ず「2 点検用レセプト（院外処方含）」を使用**:
  - BCP時に医師・スタッフが患者の過去の処方薬・用法用量を即座に確認できるよう、院外処方薬剤一覧が印字される「点検用レセプト（院外処方含）」で作成・保存しています（「1 提出用レセプト」では院外処方薬が印字されません）。
- **患者ID別ファイル命名と続紙の自動結合**:
  - 各月フォルダ（`R6.1/` 〜 `R8.11/`）を同一ルート直下に配置し、配下に `<患者ID>_<診療年月>.pdf`（例: `999999_R8.11.pdf`）として保存しています。
  - 1人の患者で複数枚にわたるレセプト（続紙）は、患者ごとに1つの複数ページPDFへ結合済みです。
- **物理印刷なし（完全オンラインプレビュー経由PDF取得）**:
  - ORCAの印刷確認画面では必ず `F10:プレビュー` のみを選択し、ブラウザ上で描画されたPDF Blobを直接保存しています。
- **院内LAN情報検索・閲覧システム（読み取り専用・完全オフライン対応）**:
  - 保存された全レセプトPDFおよびカルテ2号用紙PDFをSQLite FTS5へインデックス化し、同一ネットワーク内のPC・タブレットからWebブラウザ（既定ポート `8420`、`8080` は使用禁止）で患者番号・氏名（ひらがな可）・生年月日・処方薬名・傷病名・診療項目・カルテ2号経過記録を横断検索し、時系列処方履歴・カルテ2号用紙・原本PDFを即時閲覧できます。
  - **カルテ2号用紙の連携と動的差分上書き対策（2026年12月8日追加）**:
    - 電子カルテ4台（`SCTV02`, `SCTV03`, `SCTV04`, `MacMini_M1`）から共有フォルダ（`/Volumes/ファイル/カルテ/`）へ過去2年分〜今後自動出力・上書き保存される「カルテ2号用紙」PDFをローカル `karte2/` へ片方向増分同期し、6桁患者IDでレセプトと統合閲覧できます（レセプト未収録の2号のみ患者408名も検索・閲覧可能）。
    - **ハイブリッド配信＋平日21時自動同期・再起動/欠損監視＋ダブルバックアップ**: `bcp_search_server.py` は `/Volumes/ファイル/カルテ` が読み取り可能な場合は `mtime`・サイズ比較＋サイズ付きキャッシュバスター（`?v=<mtime>_<bytes>`）で最新版を直接配信（`Cache-Control: no-store`）し、NAS停止時・未許可時はローカル `karte2/` から無停止でオフライン配信します。あわせて `Karte2SyncAgent` により **平日（月〜金）21:00の1日1回＋PC再起動時（`RunAtLoad`）** に `daily_bcp_sync.sh` を自動実行し、カルテ2号の増分同期・SQLiteインデックス更新・非破壊件数照合（原本件数 ≦ ローカル件数 ＝ DB件数）・院内NAS（`/Volumes/Backup`）＆外付けHDD（`/Volumes/篠永安秀`）へのダブルバックアップを一括実行します。PC停止・再起動や前回分の取りこぼし・同期異常を検知した場合は、macOS Keychain連携のGmail SMTP（`notify_mail.py`）によりPII非含有のリマインド／障害アラートメールを自動送付します（launchd経由で `/Volumes/ファイル` を読むにはmacOS「システム設定 ＞ プライバシーとセキュリティ ＞ フルディスクアクセス」への許可が必要です）。
  - **操作性・UI設計（2026年11月17日更新）**:
    - **3ペインリサイザブル構成**: 左（検索・患者一覧）⇔ 中央（処方・傷病名・診療項目）⇔ 右（PDF原本）の境界にドラッグ可能なリサイザー（スプリッター）を備え、幅比率を `localStorage` に自動保存・ダブルクリックで初期値リセット可能。ブラウザ幅 `1024px` 超の3ペイン表示〜`1024px` 以下の3タブ切替表示まで、カードや受診月ボタンの重複・潰れなくリサイズ追従します。
    - **受診月タブ折りたたみ＆タイムライン表示**: 中央ペインの受診月チップ一覧を展開／折りたたみで切り替え可能。全受診月の処方履歴一括表示にも対応します。
    - **非HTTPS院内LAN対応ワンクリックコピー＆トースト通知**: `http://192.168.72.10:8420/` 等のHTTP接続（非Secure Context）でも `execCommand("copy")` フォールバックにより確実にクリップボードへコピーでき、院外処方薬一覧・傷病名一覧・診療項目・全月処方タイムライン各月・接続URL一覧からコピー＋トースト通知が可能です。
    - **HTML配信キャッシュ無効化**: `bcp_search_server.py` がHTML配信時に `Cache-Control: no-store, no-cache, must-revalidate, max-age=0` を返すため、`web/index.html` のみの更新時はサーバ再起動不要でブラウザ再読込だけで最新UIが即時反映されます（バックエンド更新時のみ `./scripts/manage_server.sh restart` が必要）。
- **門外不出のPII/PHI保護とローカルLLM限定方針**:
  - レセプトPDF・マニフェストCSV・`bcp_search_index.db`・検索画面には患者個人情報が含まれるため `.gitignore` によりGit追跡から完全除外しています。また患者データは門外不出とし、クラウドLLMへの読込・出力・画面閲覧を厳禁とし、LLM処理を行う場合も院内オフラインの**ローカルLLM**のみを使用します。

## ディレクトリ構成

- `AGENTS.md`: 運用ルール（既定ポート `8420`、PIIのGitコミット禁止・クラウドLLM露出禁止・ローカルLLM限定、セッション管理）
- `引継書.md`: システム構築実績・検証結果・セキュリティ設計・運用保守マニュアル（[引継書.md](./引継書.md)）
- `R6.1/` 〜 `R6.12/`: 2024年（令和6年）1月〜12月の点検用レセプトPDF（`5,132` ファイル・`6,195` ページ・複数枚結合 `1,025` 件）
- `R7.1/` 〜 `R7.12/`: 2025年（令和7年）1月〜12月の点検用レセプトPDF（`4,836` ファイル・`6,030` ページ・複数枚結合 `1,132` 件）
- `R8.1/` 〜 `R8.11/`: 2026年（令和8年）1月〜11月の点検用レセプトPDF（`4,032` ファイル・`5,131` ページ・複数枚結合 `1,062` 件）
- **総計（レセプト35ヶ月分 + カルテ2号用紙）**:
  - **点検用レセプト**: **`14,000` ファイル・`17,356` ページ**（レセプト収録患者 **`2,256` 名**、すべて「点検用レセプト」100%確認済み、PDF一式 `1,745,007,803` バイト）
  - **カルテ2号用紙（`karte2/`）**: **`22,664` ファイル・`28,498` ページ**（対象患者 **`2,664` 名**＝レセプト患者2,256名と100%一致＋2号のみ408名、PDF一式 `1,435,231,069` バイト）
  - **統合ユニーク患者数**: **`2,664` 名**
- `R6.1_manifest.csv` 〜 `R8.11_manifest.csv`: 各月の取得全シートの監査ログCSV
- `web/index.html`: 院内LAN検索・PDF閲覧用Web UI（外部依存なし・リサイザブル3ペイン・1024pxレスポンシブ・受診月折りたたみ・レセプト/カルテ2号タブ切替・カルテ2号のSOAP/診療報酬セクション別整形表示＆整形/原本切替トグル＆折りたたみ時 `S` 先頭2行プレビュー・年月/キーワード絞込・非HTTPSコピー＆トースト・全角/半角/かな正規化ハイライト対応）
- `scripts/`:
  - `open_month_preview.py`: `42 明細書` で「2 点検用レセプト（院外処方含）」を作成しプレビューを開く（診療年月の空白正規化に対応）
  - `export_xc01.py`: `(XC01)プレビュー選択画面` 全頁からPDFを取得・患者別結合・バッチ逐次マニフェスト保存する
  - `pdf_tool.swift` / `pdf_tool`: `PDFKit` を用いたPDF結合・集計・点検用検証・検索テキスト抽出ツール（`extract_dir` / `extract_paths` 対応）
  - `verify_tenken_backup.py`: 全件検証スクリプト（ページ数・マニフェスト一致・点検用100%・印刷キュー空確認）
  - `sync_karte2.sh`: 共有フォルダ `/Volumes/ファイル/カルテ` からローカル `karte2/` への片方向増分同期＆増分インデックス更新（`--quiet-if-unmounted --reindex` 対応）
  - `daily_bcp_sync.py` / `daily_bcp_sync.sh`: 平日21:00定期実行＆PC再起動時チェック（`kern.boottime` 変化・平日21:00取りこぼし検知・カルテ2号同期・件数照合・NAS/外付けHDDダブルバックアップ・検索サーバヘルスチェック・Gmail SMTP通知連携）
  - `notify_mail.py`: macOS Keychain（`karte-bcp-smtp`）＋ Gmail SMTP によるPII非含有アラート／リマインドメール送信ヘルパー
  - `build_search_index.py`: 全レセプトPDFおよびカルテ2号PDFからSQLite FTS5インデックス（`bcp_search_index.db`）を構築・増分更新する
  - `bcp_search_server.py`: 院内LAN向け読み取り専用HTTP検索・PDF配信サーバ（既定ポート `8420`・HTMLキャッシュ無効化 `no-store`・`/karte-pdf/` ハイブリッド配信対応）
  - `manage_server.sh`: 検索サーバの起動・停止・再起動（`restart`）・状態確認・LaunchAgent常駐管理・平日21時同期LaunchAgent管理（`install-sync-agent`）・手動即時同期（`sync-now`）スクリプト
  - `audit_karte2_local_llm.py`: 院内ローカルLLM（`gemma4:12b`）によるカルテ2号抽出品質監査スクリプト（PII非出力）
  - `sync_to_nas.sh`: SQLite WALチェックポイント後、NAS（SMBマウント先）や外付けHDDへの片方向 `rsync` バックアップ・検証スクリプト
- `.agents/skills/orca-bcp-receipt-backup/`: Antigravity用スキル一式（`SKILL.md`＋上記13スクリプト同梱、グローバル `~/.gemini/config/skills/orca-bcp-receipt-backup/` と同期構成）

## 院内LAN検索サーバの利用・管理手順

```bash
# 状態確認・起動・再起動・常駐化
./scripts/manage_server.sh status
./scripts/manage_server.sh start
./scripts/manage_server.sh restart            # UI(web/index.html)やサーバ設定更新後の即時反映
./scripts/manage_server.sh install-agent      # 検索サーバのログイン時自動起動を登録
./scripts/manage_server.sh install-sync-agent # 平日21:00定時同期＆再起動チェック＋ダブルバックアップを登録
./scripts/manage_server.sh sync-now           # 同期・件数照合・NAS/HDDダブルバックアップを即時手動実行

# Gmail SMTP＋macOS Keychain メール通知の初期設定・疎通テスト（各ホスト1回）
python3 scripts/notify_mail.py --setup
python3 scripts/notify_mail.py --test

# カルテ2号用紙の手動同期・インデックス反映（変更分のみ増分処理）
./scripts/sync_karte2.sh --quiet-if-unmounted --reindex

# 検索インデックスの手動更新・再構築
python3 -u scripts/build_search_index.py           # 変更月・変更カルテ2号のみ増分更新
python3 -u scripts/build_search_index.py --rebuild # 全件再構築

# 院内NAS・外付けHDDへの片方向同期（3拠点三重冗長化）
./scripts/sync_to_nas.sh --dry-run
./scripts/sync_to_nas.sh "/Volumes/Backup/Karte-BCP-Local"
./scripts/sync_to_nas.sh "/Volumes/篠永安秀/Karte-BCP-Local"
```

* **UIやスクリプトを更新した後**: `web/index.html` のみの更新時はサーバ再起動不要でブラウザ再読込のみで反映されます（`scripts/bcp_search_server.py` 等のバックエンド更新時は `./scripts/manage_server.sh restart` で稼働中サーバを再起動）。院内NAS・外付けHDDへの反映は通常、平日（月〜金）21:00の `Karte2SyncAgent` 定時実行へ委ね、即時反映が必要な場合のみ `./scripts/sync_to_nas.sh` を手動実行してください（スキルやスクリプト変更時は `.agents/skills/orca-bcp-receipt-backup/` と `~/.gemini/config/skills/orca-bcp-receipt-backup/` も同期）。
* **接続先URL**:
  * 有線LAN IP（固定推奨）: `http://192.168.72.10:8420/`
  * Wi-Fi IP（DHCP変動・2026年12月8日時点）: `http://192.168.72.62:8420/`
  * mDNSホスト名: `http://SCTV005.local:8420/`
  * ローカル（ホスト機上）: `http://127.0.0.1:8420/`

## 今後の月次バックアップ実行手順

1. ChromeでWebORCAにログインし、`42 明細書` を開く（Chromeメニュー「表示」＞「デベロッパー」＞「Apple Events からの JavaScript を許可」をONにしておく）。
2. 例として令和8年12月分を作成・保存・検証・インデックス反映する場合（`"R8.12"` / `"R 8.12"` / `"R9.1"` 等の表記ゆれは自動正規化されます）:
   ```bash
   python3 -u scripts/open_month_preview.py --tenken-create "R8.12"
   python3 -u scripts/export_xc01.py --batch-size 15 --sryym "R8.12"
   python3 -u scripts/verify_tenken_backup.py R8.12
   python3 -u scripts/build_search_index.py
   ```
3. 院内NAS・外付けHDDへ片方向同期する（スクリプト／UIを更新していた場合は `./scripts/manage_server.sh restart` も併せて実行）:
   ```bash
   ./scripts/sync_to_nas.sh "/Volumes/Backup/Karte-BCP-Local"
   ./scripts/sync_to_nas.sh "/Volumes/篠永安秀/Karte-BCP-Local"
   ```
4. 全月を一括再検証する場合:
   ```bash
   python3 -u scripts/verify_tenken_backup.py
   ```
