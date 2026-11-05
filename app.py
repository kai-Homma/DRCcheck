import streamlit as st

# 新アーキテクチャのモジュールを読み込み
from data_parser import build_board_data

# ルール層の読み込み (run_all_* で統一)
from rules.rule_outline import run_all_outline_rules
from rules.rule_placement import run_all_placement_rules
from rules.rule_silk import run_all_silk_rules
from rules.rule_mask import run_all_mask_rules
from rules.rule_pattern import run_all_pattern_rules

# 表示層の読み込み
from viewer import (
    display_extracted_data,
    display_outline_results,
    display_placement_results,
    display_silk_results,
    display_mask_results,
    display_pattern_results
)

st.set_page_config(layout="wide", page_title="DRCチェッカー")
st.title("DRCシステム")

# ★ CSSハック: アップロードされたファイル一覧が縦に伸びるのを防ぎ、スクロール枠に閉じ込める
st.markdown(
    """
    <style>
    [data-testid="stFileUploader"] section {
        max-height: 120px;
        overflow-y: auto;
    }
    </style>
    """,
    unsafe_allow_html=True
)

if 'run_inspection' not in st.session_state:
    st.session_state['run_inspection'] = False

with st.sidebar:
    st.header("ファイル設定")
    uploaded_files = st.file_uploader(
        "設計データ群", 
        type=['asc', 'art', 'gbr', 'gto', 'gts', 'gbo', 'gbs', 'gtp', 'gbp', 'pho', 'mm1', 'mm2'], 
        accept_multiple_files=True
    )
    
    st.markdown("---")
    st.header("ガーバー表示オフセット")
    offset_x = st.number_input("X軸 オフセット (mm)", value=-100.0, step=1.0)
    offset_y = st.number_input("Y軸 オフセット (mm)", value=-100.0, step=1.0)

    st.markdown("---")
    st.header("面付け・Vカット設定")
    col1, col2 = st.columns(2)
    with col1:
        panels_x = st.number_input("面付け数 (X方向)", min_value=1, value=1, step=1)
        vcut_v = st.number_input("Vカット本数 (縦線)", min_value=0, value=0, step=1)
    with col2:
        panels_y = st.number_input("面付け数 (Y方向)", min_value=1, value=1, step=1)
        vcut_h = st.number_input("Vカット本数 (横線)", min_value=0, value=0, step=1)

    st.markdown("---")
    st.header("製造拠点設定")
    # ★ 改善: セレクトボックスから横並びのラジオボタンに変更
    factory = st.radio("製造工場", ["秋田", "東莞"], horizontal=True)

    st.markdown("---")
    if st.button("検査開始", type="primary", use_container_width=True):
        st.session_state['run_inspection'] = True

# ファイルの自動振り分け
asc_file = top_silk = top_mask = bot_silk = bot_mask = None
top_pattern = bot_pattern = outline_file = None
top_mm = bot_mm = None

if uploaded_files:
    for f in uploaded_files:
        name = f.name.lower()
        if name.endswith('.asc'): asc_file = f
        elif 'mm1' in name or name.endswith('.gtp'): top_mm = f
        elif 'mm2' in name or name.endswith('.gbp'): bot_mm = f
        elif name.endswith('.gto') or any(k in name for k in ['sst', 'top_silk', 'topsilk', 'silkt', 'si1']): top_silk = f
        elif name.endswith('.gts') or any(k in name for k in ['smt', 'top_mask', 'topmask', 'maskt', 'sr1']): top_mask = f
        elif name.endswith('.gbo') or any(k in name for k in ['ssb', 'bot_silk', 'botsilk', 'silkb', 'si2']): bot_silk = f
        elif name.endswith('.gbs') or any(k in name for k in ['smb', 'bot_mask', 'botmask', 'maskb', 'sr2']): bot_mask = f
        elif 'pt1' in name: top_pattern = f
        elif 'pt2' in name: bot_pattern = f
        elif 'ol' in name: outline_file = f

    with st.sidebar:
        # ★ 改善: 認識結果を折りたたみ式にしてスペースを節約
        with st.expander("ファイル認識結果 (クリックで展開)"):
            st.write(f"- ASC: {'OK' if asc_file else '未選択'}")
            st.write(f"- Top Silk: {'OK' if top_silk else '未選択'}")
            st.write(f"- Top Mask: {'OK' if top_mask else '未選択'}")
            st.write(f"- Top Metal Mask (mm1): {'OK' if top_mm else '未選択'}")
            st.write(f"- Bot Silk: {'OK' if bot_silk else '未選択'}")
            st.write(f"- Bot Mask: {'OK' if bot_mask else '未選択'}")
            st.write(f"- Bot Metal Mask (mm2): {'OK' if bot_mm else '未選択'}")
            st.write(f"- Top Pattern (pt1): {'OK' if top_pattern else '未選択'}")
            st.write(f"- Bot Pattern (pt2): {'OK' if bot_pattern else '未選択'}")
            st.write(f"- Outline (ol): {'OK' if outline_file else '未選択'}")

if st.session_state['run_inspection']:
    if not asc_file:
        st.warning("ASCファイルをアップロードしてください。")
    else:
        # 1. データのセットアップ (ここではまだパターンの重い解析は走らない)
        with st.spinner("基本データをセットアップ中..."):
            board_data = build_board_data(
                asc_file=asc_file,
                outline_file=outline_file,
                offset_x=offset_x,
                offset_y=offset_y,
                panels_x=panels_x,
                panels_y=panels_y,
                vcut_v=vcut_v,
                vcut_h=vcut_h,
                factory=factory,
                top_silk_file=top_silk,
                top_mask_file=top_mask,
                bot_silk_file=bot_silk,
                bot_mask_file=bot_mask,
                top_pattern_file=top_pattern,
                bot_pattern_file=bot_pattern,
                top_mm_file=top_mm,
                bot_mm_file=bot_mm
            )

        # ★ プログレッシブ・レンダリング（順次処理・表示）
        # タブを先に作成し、その中で個別に処理を走らせることで、処理が終わった順から画面に表示されます。
        tab_data, tab_outline, tab_placement, tab_silk, tab_mask, tab_pattern = st.tabs([
            "抽出データ確認", 
            "外形チェック", 
            "部品配置チェック", 
            "シルクチェック", 
            "メタルマスクチェック", 
            "パターンチェック"
        ])

        with tab_data:
            display_extracted_data(board_data)
            
        with tab_outline:
            with st.spinner("外形をチェックしています..."):
                outline_results = run_all_outline_rules(board_data)
                display_outline_results(outline_results, board_data)
            
        with tab_placement:
            with st.spinner("部品配置をチェックしています..."):
                placement_results = run_all_placement_rules(board_data)
                display_placement_results(placement_results, board_data)
            
        with tab_silk:
            with st.spinner("シルク層をチェックしています..."):
                silk_results = run_all_silk_rules(board_data)
                display_silk_results(silk_results, board_data)
            
        with tab_mask:
            with st.spinner("メタルマスク層をチェックしています..."):
                mask_results = run_all_mask_rules(board_data)
                display_mask_results(mask_results, board_data)
            
        with tab_pattern:
            # ユーザーが他のタブを見ている裏で（または最後に）一番重い処理を実行する
            with st.spinner("パターン層を解析中... (データ量により10〜20秒ほどかかります)"):
                pattern_results = run_all_pattern_rules(board_data)
                display_pattern_results(pattern_results, board_data)
                
        st.success("すべての検査が完了しました！")
else:
    # ★ 追加: 初期画面（検査開始前）の使い方案内
    st.markdown("""
    ### 📌 システムの使い方

    1. **データのアップロード**
       左側のサイドバー「設計データ群」に、基板データ（`.asc`, `.pho`(pt1,pt2,si1,si2,sr1,sr2,mm1,mm2,ol)）をまとめてドラッグ＆ドロップしてください。
       *※ ファイル名から各層を自動認識します。認識状況は左下のパネルで確認できます。*

    2. **各種設定の入力**
       サイドバーで「ガーバー表示オフセット」「面付け数・Vカット本数」「製造工場」を指定してください。

    3. **検査の実行**
       準備が整ったら、サイドバー下部の **「検査開始」** ボタンをクリックします。

    ---
    💡 **ヒント**
    * 検査結果は層ごとにタブで分かれて順次表示されます（プログレッシブ・レンダリング）。
    * 最も計算の重い「パターンチェック」はバックグラウンドで実行され、他の軽量な結果を見ている間に完了します。
    * 結果タブ内のグラフは、マウス操作で拡大・縮小・移動が可能です。
    """)