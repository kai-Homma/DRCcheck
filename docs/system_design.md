# 基板 DRC (Design Rule Check) システム 設計書

## 1. システム概要
本システムは、基板の設計データ（Gerberファイル、Excellonドリルファイル、PADS ASCファイル）を読み込み、幾何学演算を用いてデザインルールチェック（DRC）を自動実行する社内向けWebアプリケーションです。製造上の歩留まり低下や不良要因（ティアドロップ未成形、アシッドトラップ、マスク開口異常、部品配置・シルク違反など）を抽出し、ブラウザ上でCADライクに視覚的フィードバックを行います。

また、検査結果・生データ・エンジニアによるレビュー判定をバージョン管理付きでデータベースに蓄積し、社内メンバー間のURL共有・過去機種からの改訂版／流用検査（Rev.1 → Rev.2 等）・Revアップ時のレビュー自動引き継ぎ・バージョン間ガーバーオーバーレイ差分比較・2D CAD用実装指示図（DXF）および変更ハイライト付き部品リストの出力に対応しています。さらに、蓄積された修正前後データと人間判定は将来的なAI活用（誤検知自動仕分け、過去トラブル警告、自動配置・自動配線モデルの学習）の基盤として機能します。

### 1.1. 技術スタック
* **フロントエンド / UI:** Streamlit (Python / マルチページ構成・サイドバー廃止の上部ナビゲーションUI)
* **グラフ描画 / ビューワー:** Plotly (WebGL高速描画、ホイールズーム・ドラッグパン対応)
* **バックエンド / 幾何学演算:** Python, Shapely (GEOSエンジン), gerber-python
* **空間インデックス:** STRtree (Shapely内蔵) による交差判定の高速化
* **シルク文字認識 (OCR):** NumPy / Pillow による ZNCC テンプレートマッチング ＋ ベクター幾何特徴解析
* **CAD図面出力 (DXF):** Python標準実装による AutoCAD R12 (`AC1009`) 互換DXFビルダー（外部CADライブラリ不要）
* **データ永続化 / 履歴管理:** SQLite (WALモード) ＋ ローカルファイルストレージ (`data_store/` 内 ZIP / gzip 圧縮保存)

---

## 2. システムアーキテクチャ
システムは「設定・共通基盤層」「データ解析層」「ルール評価層」「ビューワー・実装図出力層」「履歴・永続化層」の5つのモジュール群で構成されています。

### 2.1. モジュール構成
```text
project_root/
├── app.py                     # 検査実行ページ（新規/改訂版/流用検査・ファイル自動認識・レビュー下書き・保存）
├── pages/
│   └── 1_history.py           # 検査履歴・バージョン管理ページ（機種集約一覧/詳細2画面切替・差分比較・実装図作成）
├── config.py                  # 複数モジュール共有のマスタ・アプリ基本設定（工場・除外部品・層トークン・キャッシュ上限）
├── ui_components.py           # 共通UIデザインシステム（上部ナビ・2ペイン枠・Plotly共通描画・レビューパネル・LRUキャッシュ）
├── geom_utils.py              # 共通幾何演算（ポリゴン展開・Plotly配列変換・PADS裏面座標変換の統一実装）
├── history_manager.py         # 履歴管理・SQLite(WAL)・無制限高速クエリ・3層圧縮保存・パターンB自動引継
├── data_model.py              # データモデル（BoardData クラスによる基板全体の状態管理）
├── asc_parser.py              # PADS ASC 単一パス統合パーサー（部品・デカール・表裏別パッド・寸法線・VIA定義/実径・*MISC*属性）
├── data_parser.py             # Gerberポリゴン/外形円弧パーサー・Vカット推定・BoardData組み立て窓口
├── silk_recognizer.py         # シルク文字認識モジュール（Gerber線分クラスタ抽出、ハイブリッド認識）
├── pads_font_template.json    # PADS標準ストロークフォント（Romansim）の実測テンプレート辞書
├── viewer.py                  # 描画モジュール（DRC結果のPlotly Figure生成・抽出データ確認）
├── gerber_viewer.py           # レイヤー別ガーバービューワー ＆ バージョン間ガーバーオーバーレイ差分比較
├── assembly/                  # 子基板実装指示図（DXF R12）＆ 部品リスト生成パッケージ
│   ├── __init__.py            # パッケージ公開インターフェース（display_assembly_dxf_tab 等）
│   ├── dxf_builder.py         # AutoCAD R12 (AC1009) 互換 DXF エンティティ出力ビルダー
│   ├── gerber_centerline.py   # RS-274X ガーバー中心線（1本線・円弧 G02/G03, G74/G75）パーサー
│   ├── asc_parser.py          # 共通 asc_parser 結果から実装図用ポリゴン・未実装判定を構築する専用アダプタ
│   ├── diff_bom.py            # 前回バージョンとの線分差分・関連シルク抽出・部品変更判定・12列BOM差分
│   ├── builder.py             # 子基板切り出し・陰線トリミング・表裏展開・DXF/BOMバンドル生成
│   └── ui.py                  # 履歴画面「実装図作成」タブUI・Plotlyプレビュー・部品リスト表示
├── rules/                     # 検査ルール群ディレクトリ（各ルール固有の規定値は各ファイル先頭に配置）
│   ├── rule_outline.py        # 外形・Vカット・隙間補間関連ルール
│   ├── rule_placement.py      # 部品配置関連ルール
│   ├── rule_silk.py           # シルク関連ルール
│   ├── rule_mask.py           # メタルマスク（ペースト）関連ルール
│   └── rule_pattern.py        # パターン（銅箔）関連ルール
└── data_store/                # 自動生成される永続化データ領域（.gitignore対象）
    ├── drc_history.db         # SQLite データベース（ジョブメタデータ・人間レビュー結果）
    ├── raw_blobs/             # SHA-256ハッシュで重複排除された生データZIP群
    └── jobs/<job_id>/         # ジョブごとの構造化JSON・Plotly図面キャッシュ・ガーバー座標キャッシュ
        ├── structured.json.gz
        ├── plots/*.json.gz
        └── gerber_xy_cache/*.json.gz
```

### 2.2. データフローと遅延評価 (Progressive Rendering)
計算負荷の高い幾何学演算による待ち時間を隠蔽しつつ、保存時や履歴閲覧時の再計算を防ぐため、プログレッシブ・レンダリングと多段階キャッシュを併用しています。
1. **ファイル自動認識とベース機種流用 (`app.py`):**
   * アップロードされたファイル名の末尾・区切り文字（`_` / `-`）単位のトークン照合（`config.LAYER_FILE_TOKENS` 利用）により、派生図面（`mm1dm` 等）を誤認識せず各層へ自動振り分け。
   * 過去機種をベースに選択（改訂版／流用）した場合、前回の条件設定を自動適用し、未投入の層は確認操作なしで前回バージョンのファイルを自動流用。
2. **初期パース（ASC単一パス＋外形解析）:** `data_parser.build_board_data()` から `asc_parser.apply_asc_to_board()` を1回だけ呼び出し、全ルール・実装図で共用する `BoardData.asc_parsed` を構築。あわせて外形ガーバーをパース。
3. **順次評価・自動引き継ぎ・描画:** UIのタブごとに各ルールの実行と描画を直列で実行。
   * 抽出データ → 外形 → 部品配置 → シルク → メタルマスク の順に結果をUIへ返却。
   * 改訂版／流用モード時は、各カテゴリのルール実行直後に親ジョブからのレビュー自動引き継ぎ（パターンB）を計算して `st.session_state["draft_reviews"]` に格納したうえで右ペインを描画。
   * 描画時に `capture_plotly_figs()`（スレッドセーフなフック）を介して各タブのPlotly Figureを自動収集。
   * シルク文字認識処理もシルク検査実行時に遅延評価され、`board._cached_gerber_silk_texts` にキャッシュして `rule_silk.py` と `viewer.py` で共有。
4. **遅延評価 (Lazy Evaluation):**
   * 最も重い「パターン層のGerberパース処理」は、`rule_pattern.py` 実行時に初めて実行。
   * 「ガーバービューワー」タブでは、検査時にパース済みの層キャッシュを再利用し、未パースの層（内層 `pt2`/`pt3` やドリル `.drl` 等）はチェックボックスをONにしたタイミングで初めてパースして座標配列をキャッシュ。
5. **検査中レビュー反映と手動確定保存:** 全検査完了後、解析結果・図面・入力ファイルスナップショットを `st.session_state["inspection_cache"]` に保持し、即座に履歴側と共通の遅延タブ風切替UI（`render_tab_nav_bar`）へ切り替える。検査画面の各タブから入力したレビュー判定・メモは `draft_reviews` に保持され、「結果確認・保存」タブ最上部の保存フォーム（層数は ASC `MAXIMUMLAYER` およびパターン層から自動検出）で保存ボタンを押したタイミングでDBへ一括登録される（保存操作時の再計算を防止）。
6. **履歴ページでのセクション単位遅延読込とLRUキャッシュ:** 履歴詳細ページでは選択中の1セクション（および2面カテゴリの選択中の1面）のみをオンデマンドで読み込み・描画し、保存済みPlotly図面の全カテゴリ一括展開・一括送信を回避する。「ガーバー差分比較」および「実装図作成（DXF）」もユーザーが明示的に実行した時のみ動作し、生成結果・展開済み図面は上限付きセッションLRUキャッシュ（およびディスクキャッシュ）で管理してメモリ肥大化を防止。

---

## 3. 主要モジュールの仕様詳細

### 3.1. 共有設定・マスタモジュール (`config.py`)
**複数モジュール間で共有するマスタ・アプリ基本設定のみ**を一元管理します（特定ルール専用の数値やアルゴリズム内部定数は各 `rules/rule_*.py` 等の先頭に配置し、1ファイル完結性を維持）。
* **アプリ基本設定・工場マスタ:** `DEFAULT_DATA_STORE_DIR`, `FACTORIES`, `DEFAULT_FACTORY`, `FACTORY_MASK_SHAPE_RULES`, 層数選択肢（`LAYER_COUNT_OPTIONS`）、基板種別選択肢（`BOARD_CATEGORY_OPTIONS`: 制御 / 表示 / IF / アナログ / LED / SW / メイン / その他）、デフォルトオフセット／面付け値。
* **ファイル認識定義:** `UPLOAD_ALLOWED_EXTENSIONS`, `LAYER_FILE_TOKENS`。
* **特殊・除外部品マスタ:** `NON_MOUNT_CATEGORIES`, `NON_INSPECT_PART_TYPES`, `TOOLING_PART_TYPES`, `RCGMARK_PREFIX`, 未実装判定定義（`UNMOUNTED_ATTR_KEYS`, `UNMOUNTED_KEYWORD`）。
* **横断共有寸法・仕様:** 部品配置・メタルマスク共通のSMD禁止エリア（`SMD_KEEPOUT_BL_MM`, `SMD_KEEPOUT_BR_MM`）、PADS基本単位倍率、`ASC_CANONICAL_ATTR_KEYS`、`PART_LIST_COLUMNS`。
* **セッションLRUキャッシュ上限:** `SESSION_CACHE_MAX_DIFF_ZIPS = 6`, `SESSION_CACHE_MAX_DIFF_XY = 24`, `SESSION_CACHE_MAX_ASSY_DXF = 6`。

### 3.2. 共通幾何・座標変換モジュール (`geom_utils.py`)
システム全体で重複しやすい幾何展開処理およびPADS裏面座標変換を1箇所へ集約し、モジュール間の座標ズレやジオメトリ種別エラーを構造的に防止します。
* **ジオメトリ展開・Plotly配列変換:**
  * `iter_flat_polygons()` / `iter_linestrings()`: `Polygon`・`MultiPolygon`・`GeometryCollection` を安全に単一ポリゴン／線分リストへ展開（不正ポリゴンの `buffer(0)` 修復オプション対応）。
  * `geom_to_xy_arrays()` / `geoms_to_xy_arrays()`: Shapelyポリゴン（外周・穴）を Plotly `go.Scatter(fill="toself")` 用の `None` 区切り `(x, y)` 配列へ変換。
* **PADS Layout ASCII 準拠の裏面座標変換統一:**
  * `transform_pads_point()` / `transform_pads_points()` / `transform_pads_geom()` / `effective_pads_angle()` / `is_bottom_layer()` により、裏面部品（`MIRROR='M'` / Bottom面）のローカル座標変換を **「部品角度で回転（Rotate）→ X軸反転（MirrorX）→ 基板座標へ平行移動（Translate）」** の順序で全モジュール（`asc_parser.py` / `rules/` / `assembly/`）に統一適用。

### 3.3. PADS ASC 統合パーサー (`asc_parser.py`) ＆ Gerberパーサー (`data_parser.py`)
* **PADS ASC 単一パス統合パーサー (`asc_parser.py`):**
  * 従来4箇所に分散していた `.asc` 解析を `parse_pads_asc_text()` に完全統合し、`apply_asc_to_board()` で `BoardData` へ格納（単体テスト等で生テキストのみ設定された場合は `ensure_asc_parsed()` が遅延解析）。
  * 1回の走査で単位倍率（BASIC / MILS / INCHES / METRIC）、`*PCB*`（`MAXIMUMLAYER` による基板層数 `max_layer`）、`*LINES*`（Vカット／プレスガイド寸法線・Vcutテキスト指示数）、`*VIA*`（VIA名ごとのドリル径・Top(`-2`)/Inner(`-1`)/Bottom(`0`) 実ランド径および形状 `via_defs`）、`*PARTDECAL*`（外形プリミティブ・端子・PADスタック・実装面/反対面の厳密銅箔分離 `mounted_copper_pads` / `opposite_copper_pads`・SMD/TH判定・ラベル）、`*PARTTYPE*`、`*PART*`（`T` 始まり部品や数字始まりPartType対応・RefDesシルク座標展開）、`*TEXT*`、`*ROUTE*`（`*SIGNAL*` サブヘッダを含むVIA座標 `via_coords` および `via_defs` と紐付けた実径付きVIA一覧 `vias` の抽出）、`*MISC*`（引用符あり／なし両対応の全部品属性）を漏れなく構造化。
* **Gerber・外形パーサー (`data_parser.py`):**
  * `build_board_data()` を入口とし、ASC解析は `asc_parser.apply_asc_to_board()` へ委譲。
  * **Gerberポリゴン変換 (`parse_gerber_to_polygons`):** 描画精度（`resolution=32`）を維持しつつ、ネガ抜き（`clear`）時のみ結合演算を行う高速変換。
  * **外形ガーバーの円弧復元とシート外注記の自動除外 (`parse_outline`):** `_sample_outline_arc_primitive()` で開いた円弧を5°刻み復元（フルサークルは基準穴・丸穴として `board.circles` へ分離）、`_filter_external_vcut_annotations()` でシート外のVカット引き出し線・文字を自動除外。微小隙間は 0.05mm バッファで自動補間し `board.interpolated_polys` に記録。
  * **Vカット推定ロジック（3段階ハイブリッド）:** ①ASC寸法線（最優先）→ ②子基板×子基板／捨て基板の共有エッジ再確定 → ③外形内側の垂直・水平線分長さ上位フォールバック。

### 3.4. シルク文字認識エンジン (`silk_recognizer.py`)
古いライブラリ情報や非表示設定によるASCデータの乖離を排除するため、シルクGerberデータをマスターとして文字領域と文字列を直接抽出・認識します。
* **クラスタ抽出:** Gerber線分から `STRtree` と `polygonize` で部品外形枠を除外し、近接線分の結合・空間再グルーピングにより単語および1文字単位の厳密なストローク領域を抽出。
* **ハイブリッド認識:** `pads_font_template.json` を用いた画像ベースの ZNCC（ゼロ平均正規化相互相関）に、ベクター線分の幾何特徴（閉ループ有無・斜め線本数）を組み合わせ、紛らわしい文字を高精度・高速に識別し、図形ノイズ（三角マーク等）を自動除外。
* **裏面ミラー対応:** 透過図（文字のみ左右反転）で出力されるBottom面Gerberに対し、クラスタ中心での左右反転認識を実行。

### 3.5. 共通UIデザインシステム (`ui_components.py`) ＆ 描画モジュール (`viewer.py`)
* **統一上部ナビゲーション (`render_top_nav_header`) ＆ 共通タブ風切替バー (`render_tab_nav_bar`):** サイドバーおよび画面上部の総合判定KPI枠を廃止し、最上部の「検査」「履歴」切替ヘッダーと各カテゴリタブ見出しのステータスバッジ（`❌ (件数)` / `✅`）に情報を集約。検査完了後画面および履歴詳細画面のカテゴリ・表裏切替は `render_tab_nav_bar()`（枠なし・選択中赤下線、選択中の1画面のみ遅延描画）で見た目と挙動を統一。
* **共通Plotly図面描画 (`render_plotly_map`) ＆ 2ペイン枠 (`render_drc_two_pane`):** 左7：図面 / 右3：ルール判定・レビューパネル（高さ `640px`）の2ペイン構成と、`dragmode='pan'`・`scrollZoom=True`・共通凡例レイアウトを統一適用。
* **検査・履歴 共通レビューパネル (`render_review_panel`):**
  * 検査側（`draft_reviews` 下書き保存）と履歴側（SQLite `error_feedback` 即時保存）をコールバック差し替えで1本化。
  * 未確認件数表示、「NGのみ表示」「未確認のみ表示」の2フィルタ、`st.form` 差分更新一括保存、自動引き継ぎ／修正済再検出バッジ表示に対応。
  * 履歴画面の2面カテゴリ（シルク・メタルマスク・パターン）では `infer_fig_side()` により図面トレースから Top/Bottom 面を自動判定し、該当面のエラーのみを表示。
* **上限付きセッションLRUキャッシュ (`lru_cache_get` / `lru_cache_set`):** `OrderedDict` により上限件数を超えた最古エントリを自動破棄し、長期セッションでのサーバーメモリ枯渇を防止。
* **検査図面生成 (`viewer.py`):** `geom_utils.geom_to_xy_arrays()` / `geoms_to_xy_arrays()` を利用。メタルマスクビューワーではレジストガーバー全体を背景重畳し、部品配置ビューワーでは `error_pt_texts` で同一座標の複数エラーをまとめてホバー表示。

### 3.6. 履歴・バージョン管理・自動引き継ぎモジュール (`history_manager.py`) ＆ 履歴画面 (`pages/1_history.py`)
* **同時アクセス耐性と無制限高速クエリ:**
  * SQLiteを `WAL` モード＋`busy_timeout=30秒` で運用。
  * `list_jobs(limit=None, include_review_counts=True)` により件数上限（旧1,000件制限）を撤廃。レビュー件数集計は相関サブクエリを廃して `LEFT JOIN (... GROUP BY job_id)` へ最適化し、プルダウン用途では `include_review_counts=False` でさらに高速取得。
* **2画面モード切替・機種集約一覧・遅延セクション描画 (`pages/1_history.py`):**
  * 上部切替で **「履歴一覧」** と **「詳細・図面」** の2画面を切り替え。共有URL（`?job_id=...`）アクセス時や保存直後は詳細画面をダイレクトに表示。
  * 履歴一覧は `group_jobs_by_board()` によりデフォルトで **1機種＝最新Revの1行** に集約表示し、「全バージョン表示」チェックで全版展開も可能。
  * 詳細画面では `hm.load_plotly_figs(job_id, category=...)` により選択中の1カテゴリのみをオンデマンド展開してセッションLRUキャッシュで保持し、「ガーバー差分比較」「実装図作成」表示時は保存済みPlotly図面を一切読み込まない構成とする。
* **過去機種からの改訂版／流用開始（2段階選択）:**
  * 履歴詳細の「修正版を再検査」ボタンだけでなく、検査画面（`app.py`）からも **「機種 → バージョン」** の2段階プルダウンで「改訂版（同型番・次Rev）」「流用（別型番・Rev.1）」を選択でき、未投入層のファイルを自動流用。
* **Revアップ時のレビュー自動引き継ぎ（パターンB）:**
  * 対象層のファイル（SHA-256）が未変更、またはファイル更新後でも同一エラー（文言一致または座標差 0.02mm 以内）かつ対象部品に変化がない場合に引き継ぐ。
  * 前回 `FIXED`（修正済）だった箇所が再検出された場合は `UNREVIEWED` へ戻し、コメント保持＋ `REAPPEARED:<親Rev>` 警告を付与。
* **3層＋座標ディスクキャッシュ永続化:** 生データZIP（SHA-256重複排除）・構造化JSON（gzip）・Plotly図面JSON（gzip）・ガーバー座標キャッシュ（gzip）の4層で高速復元と省容量を両立。`export_ai_training_jsonl()` でAI学習用JSONLを出力可能。

### 3.7. ガーバービューワー・差分比較モジュール (`gerber_viewer.py`)
* **レイヤー別ガーバービューワー（検査ページ用 `display_gerber_viewer`）:** 外形・表裏パターン・内層パターン・レジスト・シルク・メタルマスク・ドリル（`.drl`）をチェックボックスおよびプリセットで表示切替。
* **バージョン間ガーバーオーバーレイ差分比較（履歴ページ用 `display_gerber_overlay_diff`）:** 比較元（Before）を「機種 → バージョン」の2段階プルダウン（全件取得対応）で選択し、Before（赤）とAfter（シアン）を重ね合わせ表示。ZIP展開結果（上限6件）およびメモリXY座標（上限24件）はセッションLRUキャッシュで管理し、押し出された層もディスクキャッシュ（`gerber_xy_cache/`）から即座に復元。

### 3.8. 実装指示図（DXF）生成パッケージ (`assembly/`)
履歴ページの「実装図作成」タブ（`from assembly import display_assembly_dxf_tab`）からオンデマンドで2D CAD用実装指示図と部品リストを生成します。
* **`assembly/dxf_builder.py`:** AutoCAD R12 (`AC1009`) 形式で `LINE` / `CIRCLE` / `TEXT`・レイヤー定義（通常黒 ACI `7` / 差分青 ACI `5`）を出力。
* **`assembly/gerber_centerline.py`:** 外形・シルクガーバー（RS-274X）から中心線（1本線）および円弧（`G02`/`G03`, `G74`/`G75`）を抽出。
* **`assembly/asc_parser.py`:** `BoardData.asc_parsed` を直接受け取り（ASC再パースなし）、Layer 1 部品外形・ピン別パッドスタックポリゴン・補助銅箔パッド（`COPCLS` 等）・シルクRefDesラベル領域・未実装（`open`）判定を構築。座標変換は `geom_utils` へ委譲。
* **`assembly/diff_bom.py`:** 比較元バージョンからの変更部品判定・関連パッド／シルククラスタ抽出・12列BOM（`config.PART_LIST_COLUMNS`）のハイライト列特定を担当（差分許容誤差は同ファイル先頭で管理）。
* **`assembly/builder.py`:** 基準子基板を左下原点 `(0, 0)` で切り出し、Bottom面はデフォルトで裏面視（$x' = W - x$）へ変換。部品外形閉領域の内側と重なるパッド線・シルク線を陰線トリムし、通常線（黒）と更新箇所（青、`*_DIFF` レイヤー）を分離した `Top面単体` / `Bottom面単体` / `表裏横並び統合` の3種 `.dxf` とプレビュー用バンドルを生成。
* **`assembly/ui.py`:** 比較元の「機種 → バージョン」2段階選択（全件取得対応、同一プロジェクトの過去Rev違いがある場合のみ自動選択）、白背景のPlotlyプレビュー、12列部品リスト（変化セル水色 `#38BDF8` 強調・Excelコピー用色分けON/OFF・変更部品フィルタ）、生成バンドルのセッションLRUキャッシュ（上限6件）を提供。

---

## 4. 検査ルール詳細

### 4.1. 外形・Vカット関連ルール (`rules/rule_outline.py`)
シート外のVカット注記・引き出し線がある場合は `_sanitize_outline_annotations()` で自動除外したうえで評価します（固有規定値はファイル先頭に配置）。
* **寸法・個片チェック:** シートサイズ（定尺 240x191 または 189x119）の照合、子片寸法の0.25mmステップ判定。
* **基準穴チェック:** 主基準穴（5, 5）および副基準穴の位置に $\phi 4$ が存在するか判定。
* **Vカット加工ルール:** ASC内のVcutテキスト指示数（`asc_parsed["vcut_text_count"]` 利用）、Vカット交点部の面取り（最外周C1.0 / 内部C0.5）および逃げ欠き（0.5mm）の判定。
* **捨て基板・シート端:** 捨て基板幅の最小規定（8.0mm）、シート四隅の面取り（C1.5〜2.0mm）の判定。
* **鋭角・スリット・隙間チェック:** 外形線の鋭角（88度未満）、スリット幅（1.0mm以上）、0.1mm以下の微小隙間による自動補間箇所の検出。

### 4.2. 部品配置関連ルール (`rules/rule_placement.py`)
`asc_parser.ensure_asc_parsed(board)` の結果と外形データを組み合わせて面付け仮想展開を行い、配置ルールを検査します（裏面部品は `geom_utils.transform_pads_geom()` で統一変換）。部品外形ポリゴンは部品面層（Layer 0 / 1 / 11、レジスト層 Level 21 は除外）から構築し、`_filter_external_aux_marks()` により本体外側に分離配置された1ピンマーク等の微小補助図形（長辺 1.5mm 以下・最大本体面積の 25% 以下・端子非内包）を自動除外します。
* **特殊部品チェック:** プレスガイド (`PG`、端4〜50mm・対角非点対称・寸法線2箇所)、認識マーク (`RCGMARK1`、純粋なSMD実装面に対し上下7mm以上内側・子基板ごと対角非点対称)、Vカットテスト部品 (`TEST-VCUT`、片面で全Vカット線上に規定角度配置)、テストポイント (`TEST`、片面集約・同一面内2.5mm以上間隔)。
* **物理的配置チェック:** 小型2パッド部品（長辺2.1mm以下）の縦向き配置、0.05mmグリッド、シート端5mm離隔および左右下SMD禁止エリア（`config.SMD_KEEPOUT_*`、`TEST-VCUT` 除外）。
* **クリアランス・外形チェック:** 部品とVカット線間の直交距離（通常1.5mm / 抵抗縦横5.0mm / コンデンサ縦5.0mm・横10.0mm）、部品間距離（通常0.5mm / シールドペア0.3mm、`TEST-VCUT` 除外）、部品面層の外形線存在チェック。

### 4.3. シルク関連ルール (`rules/rule_silk.py`)
シルクGerberから認識されたテキスト・厳密ポリゴンをマスターとして各ルールを判定します。
* **Ref.Des記載・角度:** 全実装部品（DIPは両面）のRef.Des記載、各面の最頻2方向統一角度チェック。
* **線幅・ロゴ・ベタ領域:** 文字線幅（0.2mm）、TANITAロゴの子基板内配置、ベタ塗り領域（ロット用 4x10mm / QR用 8x8mm）。
* **干渉・コンデンサ排他ペア:** `STRtree` によるレジスト開口との文字・外形線干渉分離判定、`C**` / `C**S` ペアの3辺以上シルク囲み（`geom_utils.transform_pads_geom()` による表裏両面対応）。

### 4.4. メタルマスク関連ルール (`rules/rule_mask.py`)
ASCのSMD端子座標（`geom_utils.transform_pads_geom()` 統一）を検索枠として、レジストガーバー上の実測開口ポリゴンをマスター抽出するハイブリッド方式で検査します。
* **開口抜け・形状チェック:** SMDレジスト開口に対するマスク開口存在確認、`config.FACTORY_MASK_SHAPE_RULES`（秋田=長丸 / 東莞=角型）に基づく形状判定。
* **クリアランス・禁止領域・フレーム:** 開口間クリアランス（0.2mm以上）、シート上下端4mmおよび左右下SMD禁止帯（`config.SMD_KEEPOUT_*`）への侵入、最外周フレーム存在確認。

### 4.5. パターン（銅箔）関連ルール (`rules/rule_pattern.py`)
パッド外周 `+0.02mm` / `+0.05mm` の2本の1D境界ライン（ベタ被覆85%以上はスキップ）を用いて一括評価します。VIAは `board.vias` から表裏それぞれの実ランド径を参照（未定義時はデフォルト値へフォールバック）し、部品パッドは実装面・反対面の厳密銅箔分離（`mounted_copper_pads` / `opposite_copper_pads`）と実銅箔ガーバー照合（被覆率50%未満はスキップ）により非スルー穴や銅箔なしピンを除外します。長丸（`OF`）パッドはカプセル形状で境界リングを展開します。
* **2ピン部品 配線引き出し本数チェック:** 1005以下チップは2本以内、1005超は両ピン本数差1本以内。
* **配線引き出し幅チェック:** 角形SMDパッドにおいて有効パッド幅を超える太い配線（または準ベタ包み込み引き出し）をNG。
* **ティアドロップ検査（丸形・長丸パッド / DIP / VIA）:** 根元が0.05mm先より0.01mm以上太いテーパー形状、根元幅がパッド径の0.65倍以上（許容誤差0.015mm）、またはリング半周（50%）以上のベタ／広幅接続であれば合格。
* **鋭角・クリアランス・捨て基板:** 銅箔凹角の60度未満（アシッドトラップ）、子基板外形（0.5mm）・Vカット（1.0mm）へのパターン侵入、捨て基板の銅箔残存率（30%以上）と2領域以上への分割。

---

## 5. データ構造

### 5.1. 検査ルール出力フォーマット (`_fmt`)
```python
{
    "name": "ルール名 (例: 1. メタルマスク開口抜けチェック (Top/Bottom面))",
    "status": "PASS" | "FAIL" | "SKIP",
    "summary": "画面に表示する概要テキスト",
    "errors": ["【Top面】エラー詳細1", "【Bottom面】エラー詳細2"],
    "error_pts": [(x1, y1), (x2, y2)],         # エラー座標リスト
    "error_pt_texts": ["詳細1", "詳細2"],       # 任意: 座標ごとのホバー表示テキスト
    "debug_polys": [Polygon(), ...],           # ハイライト描画用図形（DB保存時は自動除外）
    "layer_data": {                            # UIの面別タブ描画用の詳細データ
        "Top": {"error_pts": [(x1, y1)], "debug_polys": [Polygon()]},
        "Bottom": {"error_pts": [(x2, y2)], "debug_polys": [Polygon()]}
    },
    "details_df": None                         # 任意: テーブル形式の詳細出力用
}
```

### 5.2. データベーススキーマ (`data_store/drc_history.db`)
SQLite上に以下の2テーブルを自動生成して管理します（既存DB起動時は不足カラムを `ALTER TABLE` で自動マイグレーション）。
* **`jobs` テーブル:** `job_id` (PK), `parent_job_id`, `created_at`, `board_code`, `revision`, `operator`, `factory`, `layer_count`, `board_category`, `note`, 集計・寸法列, `input_hash`, `raw_zip_relpath`, `job_relpath`
* **`error_feedback` テーブル:** `id` (PK), `job_id` (FK `ON DELETE CASCADE`), `category`, `rule_name`, `error_index`, `error_text`, `error_x`, `error_y`, `judgment` (`UNREVIEWED` / `MUST_FIX` / `FALSE_POSITIVE` / `WAIVED` / `FIXED`), `reviewer`, `comment`, `inherited_from`, `updated_at`

---

## 6. 設計方針・保守規約（アーキテクチャ規約）
1. **定数の配置ルール:** 複数ファイルから参照されるマスタ・アプリ設定・共通禁止帯のみを `config.py` に置く。単一ルール固有のしきい値やアルゴリズム内部定数は各 `rules/rule_*.py` 等の先頭に置き、ルール追加・修正が1ファイルで完結するようにする。
2. **PADS裏面座標変換の統一:** 裏面配置部品（`MIRROR='M'` / Bottom面）の座標・図形変換は独自実装せず、必ず `geom_utils.py` の `transform_pads_point()` / `transform_pads_geom()`（`Rotate → MirrorX → Translate`）を使用する。
3. **ASC解析の単一化:** `.asc` ファイルのテキスト走査は `asc_parser.py` のみに集約し、各ルールや実装図モジュールは `BoardData.asc_parsed`（未生成時は `ensure_asc_parsed(board)`）を参照する。
4. **共通UIとキャッシュ管理:** 検査・履歴共通のナビ・レビューパネル・Plotlyレイアウトは `ui_components.py` 経由で描画し、サイズが大きいセッションキャッシュには必ず `lru_cache_get()` / `lru_cache_set()` で上限を設ける。
5. **履歴取得の上限ルール:** 機種一覧・比較元プルダウン等で全履歴が必要な箇所は `hm.list_jobs(limit=None)` を使用し、レビュー件数が不要な箇所では `include_review_counts=False` を指定する。

---

## 7. AI協働開発・改修運用ルール（チャット引き継ぎ用）
本リポジトリの開発・保守をAIと進める際は、以下の運用ルールを厳守し、変更に応じて本節および本書全体を随時最新化する。

### 7.1. 憶測の禁止と事前確認
* 未添付のファイル内容・関数名・引数・データ構造が不明な場合は、**憶測でコードを書かず、必要なファイル名を明示して添付を要求する**。
* 仕様に曖昧な点がある場合、または複数ファイルにまたがる改修・設計判断が必要な場合は、先に「変更方針・影響ファイル一覧・懸念点」を簡潔に提示し、合意してから実装する。

### 7.2. コード出力形式
* 修正コードは原則 **ファイル丸ごと（省略なし）** で出力する（`# ...省略...` 等の中略は禁止）。
* **1ファイルのみの変更:** チャット本文に全文を出力するか、単体ファイルで出力する。
* **2ファイル以上の変更・新規追加:** プロジェクトのディレクトリ構成（`rules/`, `assembly/`, `pages/` 等）を維持した **ZIPファイル** で出力し、チャット本文に変更点の要約と確認ポイントを記載する。

### 7.3. 品質・スコープ管理
* 依頼された範囲外の既存機能・UIレイアウト・ロジックを無断で変更しない。
* コード出力前に Python の構文チェック（`compile`）および可能な範囲の簡易テスト（境界値・裏面座標変換・既存互換など）を実行し、エラーがない状態で提示する。
* ローカル環境（Windows / `C:\git\DRC\`）への反映時は、上書き前にGitコミットを行い、適用後に `git diff` で差分確認を行う運用を前提とする。

### 7.4. 設計書の随時更新
* モジュール構成・主要仕様・ルール基準・運用ルールに変更が入った場合は、作業完了時に本書（`system_design.md`）の更新要否を案内し、随時最新状態を維持する。
