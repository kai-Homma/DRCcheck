"""
ui_components.py
================
検査画面（app.py / viewer.py）・履歴画面（pages/1_history.py）・
ガーバービューワー（gerber_viewer.py）・実装図（assembly/ui.py）で
共通利用するUIデザインシステム・ナビゲーション・図面描画・レビューパネル・
上限付きセッションLRUキャッシュモジュール
"""

from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple
import streamlit as st

# =====================================================================
# 共通定数・デザインシステムトークン
# =====================================================================
JUDGMENT_LABELS: Dict[str, str] = {
    "UNREVIEWED": "未確認",
    "MUST_FIX": "要修正 (真のNG)",
    "FALSE_POSITIVE": "許容 (誤検知・仕様通り)",
    "WAIVED": "特採 (今回のみ許容)",
    "FIXED": "修正済",
}

UI_COLORS: Dict[str, str] = {
    "pass": "#16A34A",
    "pass_bg": "#DCFCE7",
    "fail": "#DC2626",
    "fail_bg": "#FEE2E2",
    "skip": "#64748B",
    "skip_bg": "#F1F5F9",
    "accent": "#0052CC",
    "accent_bg": "#E6F4FF",
    "border": "#E2E8F0",
    "surface": "#F8FAFC",
}

UNIFIED_MAP_HEIGHT: int = 640
UNIFIED_PANE_RATIO: List[float] = [7.0, 3.0]

COMMON_LEGEND_LAYOUT: Dict[str, Any] = dict(
    orientation="h",
    yanchor="bottom",
    y=1.02,
    xanchor="left",
    x=0,
    font=dict(size=11, color="#FFFFFF"),
    bgcolor="rgba(0,0,0,0)",
)

COMMON_LIGHT_LEGEND_LAYOUT: Dict[str, Any] = dict(
    orientation="h",
    yanchor="bottom",
    y=1.02,
    xanchor="left",
    x=0,
    font=dict(size=11, color="#111827"),
    bgcolor="rgba(255,255,255,0)",
)


# =====================================================================
# 上限付きセッション LRU キャッシュヘルパー
# =====================================================================
def get_session_lru_cache(state_key: str) -> OrderedDict:
    """
    st.session_state[state_key] を OrderedDict として安全に取得・初期化する。
    既存の通常 dict が入っている場合も OrderedDict へ変換して互換性を維持する。
    """
    existing = st.session_state.get(state_key)
    if isinstance(existing, OrderedDict):
        return existing
    if isinstance(existing, dict):
        od = OrderedDict(existing)
        st.session_state[state_key] = od
        return od
    od = OrderedDict()
    st.session_state[state_key] = od
    return od


def lru_cache_get(state_key: str, item_key: Any, default: Any = None) -> Any:
    """LRU キャッシュから値を取得し、ヒット時は最新使用位置へ移動する。"""
    cache = get_session_lru_cache(state_key)
    if item_key in cache:
        cache.move_to_end(item_key)
        return cache[item_key]
    return default


def lru_cache_set(state_key: str, item_key: Any, value: Any, max_items: int) -> None:
    """LRU キャッシュへ値を格納し、max_items を超過した最古エントリを自動破棄する。"""
    cache = get_session_lru_cache(state_key)
    if item_key in cache:
        cache.move_to_end(item_key)
    cache[item_key] = value
    limit = max(1, int(max_items))
    while len(cache) > limit:
        cache.popitem(last=False)


# =====================================================================
# 共通ナビゲーション・タブ見出し・互換KPIバー
# =====================================================================
def format_category_tab_label(base_label: str, rule_results: Optional[List[Dict[str, Any]]]) -> str:
    """検査カテゴリの結果に応じてタブ名にステータスアイコンとNG件数を自動付与する"""
    if not rule_results:
        return base_label
    fail_rules = [r for r in rule_results if str(r.get("status", "")).upper() == "FAIL"]
    pass_rules = [r for r in rule_results if str(r.get("status", "")).upper() == "PASS"]
    if fail_rules:
        err_items = sum(len(r.get("errors") or []) for r in fail_rules)
        cnt = err_items if err_items > 0 else len(fail_rules)
        return f"{base_label} ❌ ({cnt})"
    if pass_rules:
        return f"{base_label} ✅"
    return f"{base_label} ⏭️"


def render_top_nav_header(active_page: str = "inspect", page_subtitle: str = "") -> None:
    """
    サイドバーを廃止し、画面最上部に統一デザインCSSと「検査」「履歴」切替ヘッダーバーを描画する。
    """
    st.markdown(
        """
        <style>
        /* サイドバーおよび開閉ボタンを完全に非表示 */
        [data-testid="stSidebar"],
        [data-testid="collapsedControl"],
        [data-testid="stSidebarCollapsedControl"] {
            display: none !important;
        }
        /* メインエリア余白の最適化 */
        .block-container {
            padding-top: 4.0rem !important;
            padding-bottom: 2.0rem !important;
            max-width: 100% !important;
        }
        /* アップロード枠のコンパクト化 */
        [data-testid="stFileUploader"] section {
            padding: 0.65rem 0.85rem !important;
        }
        /* KPIメトリクスカードの視認性統一 */
        [data-testid="stMetricValue"] {
            font-size: 1.35rem !important;
            font-weight: 700 !important;
        }
        [data-testid="stMetricLabel"] p {
            font-size: 0.82rem !important;
            font-weight: 600 !important;
        }
        /* タブ見出しの視認性向上 */
        button[data-baseweb="tab"] p {
            font-weight: 600 !important;
            font-size: 0.92rem !important;
        }
        /* ピル型ステータスバッジ */
        .drc-badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 999px;
            font-size: 0.76rem;
            font-weight: 700;
            line-height: 1.4;
            vertical-align: middle;
        }
        .drc-badge-pass { background: #DCFCE7; color: #166534; border: 1px solid #86EFAC; }
        .drc-badge-fail { background: #FEE2E2; color: #991B1B; border: 1px solid #FCA5A5; }
        .drc-badge-skip { background: #F1F5F9; color: #475569; border: 1px solid #CBD5E1; }
        /* 共通タブ風切替バー (render_tab_nav_bar 用: 枠線なし・選択中のみ赤下線) */
        .element-container:has(.drc-tab-bar-anchor),
        .stElementContainer:has(.drc-tab-bar-anchor) {
            display: none !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div,
        .stElementContainer:has(.drc-tab-bar-anchor) + div {
            border-bottom: 1px solid rgba(128, 128, 128, 0.28) !important;
            margin-bottom: 0.65rem !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div [data-testid="stHorizontalBlock"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div [data-testid="stHorizontalBlock"],
        .element-container:has(.drc-tab-bar-anchor) + div[data-testid="stHorizontalBlock"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div[data-testid="stHorizontalBlock"] {
            gap: 0.2rem !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div button,
        .stElementContainer:has(.drc-tab-bar-anchor) + div button {
            background: transparent !important;
            border: none !important;
            border-bottom: 2px solid transparent !important;
            border-radius: 0 !important;
            box-shadow: none !important;
            padding: 0.35rem 0.25rem 0.5rem 0.25rem !important;
            min-height: 0 !important;
            margin-bottom: -1px !important;
            transition: color 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
        }
        .element-container:has(.drc-tab-bar-anchor) + div button p,
        .stElementContainer:has(.drc-tab-bar-anchor) + div button p {
            font-weight: 600 !important;
            font-size: 0.90rem !important;
            white-space: nowrap !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-secondary"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-secondary"],
        .element-container:has(.drc-tab-bar-anchor) + div button[kind="secondary"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[kind="secondary"] {
            color: inherit !important;
            opacity: 0.72 !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-secondary"]:hover,
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-secondary"]:hover,
        .element-container:has(.drc-tab-bar-anchor) + div button[kind="secondary"]:hover,
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[kind="secondary"]:hover {
            color: #FF4B4B !important;
            opacity: 1 !important;
        }
        .element-container:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-primary"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[data-testid$="Button-primary"],
        .element-container:has(.drc-tab-bar-anchor) + div button[kind="primary"],
        .stElementContainer:has(.drc-tab-bar-anchor) + div button[kind="primary"] {
            color: #FF4B4B !important;
            opacity: 1 !important;
            border-bottom: 2px solid #FF4B4B !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    h1, h2, h3 = st.columns([4.2, 0.9, 0.9])
    with h1:
        sub_html = (
            f"<span style='font-size:0.9rem; font-weight:500; color:#64748B; margin-left:0.6rem;'>{page_subtitle}</span>"
            if page_subtitle else ""
        )
        st.markdown(
            f"<div style='font-size:1.55rem; font-weight:800; line-height:1.3; padding-top:0.15rem;'>"
            f"基板 DRC システム{sub_html}</div>",
            unsafe_allow_html=True,
        )
    with h2:
        if st.button(
            "検査",
            type="primary" if active_page == "inspect" else "secondary",
            use_container_width=True,
            key=f"_top_nav_inspect_{active_page}",
        ):
            if active_page != "inspect" and hasattr(st, "switch_page"):
                st.switch_page("app.py")
    with h3:
        if st.button(
            "履歴",
            type="primary" if active_page == "history" else "secondary",
            use_container_width=True,
            key=f"_top_nav_history_{active_page}",
        ):
            if active_page != "history" and hasattr(st, "switch_page"):
                st.switch_page("pages/1_history.py")

    st.markdown("<hr style='margin:0.4rem 0 0.75rem 0;'>", unsafe_allow_html=True)


def _estimate_tab_label_weight(label: str) -> float:
    """日本語全角文字・絵文字・半角文字の表示幅比からカラム比率を見積もる"""
    w = 0.0
    for ch in str(label or ""):
        w += 1.0 if ord(ch) < 128 else 1.85
    return max(w + 2.5, 8.0)


def render_tab_nav_bar(
    items: List[Tuple[str, str]],
    state_key: str,
    btn_prefix: str,
    default_key: Optional[str] = None,
    compact_left: bool = False,
) -> str:
    """
    検査完了後画面・履歴詳細画面で共通使用する、st.tabs() 風の遅延切替バー。
    選択中の1タブのみを後続処理で描画することで、大容量基板での全タブ一括送信・
    ブラウザ詰まりを防ぎつつ、検査側と履歴側で統一された下線タブUIを提供する。
    """
    if not items:
        return ""

    keys = [k for k, _ in items]
    cur_key = st.session_state.get(state_key)
    if cur_key not in keys:
        cur_key = default_key if (default_key in keys) else keys[0]
        st.session_state[state_key] = cur_key

    st.markdown('<div class="drc-tab-bar-anchor"></div>', unsafe_allow_html=True)

    weights = [_estimate_tab_label_weight(lbl) for _, lbl in items]
    if compact_left:
        total_w = sum(weights)
        spacer_w = max(total_w * 1.4, 38.0)
        cols = st.columns(weights + [spacer_w])
    else:
        cols = st.columns(weights)

    for col_t, (k, lbl) in zip(cols, items):
        with col_t:
            if st.button(
                lbl,
                type="primary" if cur_key == k else "secondary",
                use_container_width=True,
                key=f"{btn_prefix}_{k}",
            ):
                if cur_key != k:
                    st.session_state[state_key] = k
                    st.rerun()

    return cur_key


def apply_common_sidebar_style_and_nav(active_page: str = "inspect") -> None:
    """後方互換用ラッパー（上部ナビゲーションバーを描画）"""
    render_top_nav_header(active_page=active_page)


def render_unified_kpi_bar(
    overall_status: str,
    fail_rules: int,
    total_err_items: int,
    pass_rules: int,
    skip_rules: int,
    board_width: float = 0.0,
    board_height: float = 0.0,
    panels_x: int = 1,
    panels_y: int = 1,
    prev_summary: Optional[Dict[str, Any]] = None,
    prev_label: str = "前回",
) -> None:
    """後方互換用KPIサマリーカード描画関数（必要に応じて利用可能）"""
    status_disp = "🟢 PASS" if str(overall_status).upper() == "PASS" else "🔴 FAIL"
    size_disp = (
        f"{board_width:.1f} × {board_height:.1f} mm"
        if (board_width > 0 and board_height > 0)
        else "-"
    )
    panel_sub = f"面付け: {panels_x} × {panels_y}" if (panels_x > 1 or panels_y > 1) else "単品（面付けなし）"

    with st.container(border=True):
        c1, c2, c3, c4, c5 = st.columns([1.15, 1.15, 1.15, 1.15, 1.4])
        if prev_summary:
            p_status = prev_summary.get("overall_status", "-")
            p_fail = int(prev_summary.get("fail_count", 0))
            p_items = int(prev_summary.get("total_error_items", 0))
            d_fail = fail_rules - p_fail
            d_items = total_err_items - p_items

            c1.metric("総合判定", status_disp, delta=f"{prev_label}: {p_status}", delta_color="off")
            c2.metric(
                "NGルール数",
                f"{fail_rules} 件",
                delta=f"{d_fail:+d} 件 ({prev_label}: {p_fail})",
                delta_color="inverse",
            )
            c3.metric(
                "NG箇所数 (合計)",
                f"{total_err_items} 箇所",
                delta=f"{d_items:+d} 箇所 ({prev_label}: {p_items})",
                delta_color="inverse",
            )
            c4.metric("PASS / SKIP", f"{pass_rules} / {skip_rules} 件")
            c5.metric("基板サイズ", size_disp, delta=panel_sub, delta_color="off")
        else:
            c1.metric("総合判定", status_disp)
            c2.metric("NGルール数", f"{fail_rules} 件")
            c3.metric("NG箇所数 (合計)", f"{total_err_items} 箇所")
            c4.metric("PASS / SKIP", f"{pass_rules} / {skip_rules} 件")
            c5.metric("基板サイズ", size_disp, delta=panel_sub, delta_color="off")


# =====================================================================
# 共通Plotly図面描画 ＆ 面判定ヘルパー
# =====================================================================
def render_plotly_map(
    fig: Any,
    chart_key: str,
    height: int = UNIFIED_MAP_HEIGHT,
    apply_cad_dark_style: bool = True,
) -> None:
    """
    検査画面・履歴画面・ガーバービューワーで共通のPlotly図面レイアウトを適用し描画する。
    Streamlit の Light / Dark テーマ切替による文字色・凡例色の自動上書きを防ぐため、
    CAD黒背景時は plotly_dark テンプレート＋白文字を明示し theme=None で描画する。
    ※ st.plotly_chart を直接呼び出すため capture_plotly_figs() フックがそのまま機能する。
    """
    if apply_cad_dark_style:
        fig.update_layout(
            template="plotly_dark",
            xaxis_title="X (mm)",
            yaxis_title="Y (mm)",
            yaxis=dict(scaleanchor="x", scaleratio=1),
            plot_bgcolor="black",
            paper_bgcolor="black",
            font=dict(color="#FFFFFF"),
            height=height,
            margin=dict(l=0, r=0, t=55, b=0),
            dragmode="pan",
            legend=COMMON_LEGEND_LAYOUT,
        )
    else:
        paper_bg = str(getattr(getattr(fig, "layout", None), "paper_bgcolor", "") or "").strip().lower()
        is_light_bg = paper_bg in ("white", "#fff", "#ffffff", "rgb(255,255,255)")
        if is_light_bg:
            fig.update_layout(
                height=height,
                margin=dict(l=0, r=0, t=55, b=0),
                font=dict(color="#111827"),
                legend=COMMON_LIGHT_LEGEND_LAYOUT,
            )
        else:
            fig.update_layout(
                template="plotly_dark",
                plot_bgcolor="black",
                paper_bgcolor="black",
                font=dict(color="#FFFFFF"),
                height=height,
                margin=dict(l=0, r=0, t=55, b=0),
                legend=COMMON_LEGEND_LAYOUT,
            )

    st.plotly_chart(
        fig,
        use_container_width=True,
        theme=None,
        config={"scrollZoom": True, "displaylogo": False},
        key=chart_key,
    )


def infer_fig_side(fig_obj: Any, idx: int, total_figs: int) -> Optional[str]:
    """
    保存済みPlotly Figureから対象面（"Top" / "Bottom" / None）を推定する。
    - 1枚のみのカテゴリ（outline / placement 等）は None（全面表示）
    - 2枚以上のカテゴリ（silk / mask / pattern 等）はトレース名から判定し、不明時は順番で推定
    """
    if total_figs < 2:
        return None
    traces = getattr(fig_obj, "data", None) or []
    has_top = False
    has_bot = False
    for tr in traces:
        t_name = str(getattr(tr, "name", "") or "")
        if "Top " in t_name or "Top面" in t_name:
            has_top = True
        if "Bottom " in t_name or "Bottom面" in t_name:
            has_bot = True
    if has_top and not has_bot:
        return "Top"
    if has_bot and not has_top:
        return "Bottom"
    if idx == 0:
        return "Top"
    if idx == 1:
        return "Bottom"
    return None


def extract_rule_error_entries(rule: Dict[str, Any], side: Optional[str] = None) -> List[Tuple[int, str]]:
    """
    ルール辞書から (元インデックス, エラー文言) のリストを抽出する。
    元インデックスを保持することで、DB保存時の error_index と完全に一致させる。
    """
    all_errs = rule.get("errors") or []
    if side:
        side_prefix = f"【{side}面】"
        other_prefix = "【Bottom面】" if side == "Top" else "【Top面】"
        return [
            (idx, e)
            for idx, e in enumerate(all_errs)
            if side_prefix in str(e) or other_prefix not in str(e)
        ]
    return list(enumerate(all_errs))


def _build_inherit_badge_html(review_info: Dict[str, Any]) -> str:
    """引き継ぎ・前回修正済再検出のインラインバッジHTMLを生成する"""
    inh_raw = str(review_info.get("inherited_from") or "").strip()
    reappeared = bool(review_info.get("reappeared_after_fix", False))
    if inh_raw.startswith("REAPPEARED:"):
        reappeared = True
        inh_raw = inh_raw.split(":", 1)[1].strip()

    if not inh_raw:
        return ""
    if reappeared:
        return (
            f" <span style='font-size:0.74rem; color:#D97706; font-weight:600;'>"
            f"⚠️ {inh_raw}で修正済だが再検出</span>"
        )
    return (
        f" <span style='font-size:0.74rem; color:#0284C7; font-weight:600;'>"
        f"🔄 {inh_raw}から引継</span>"
    )


# =====================================================================
# 検査・履歴 共通レビューパネル ＆ 2ペインレイアウト枠
# =====================================================================
def render_review_panel(
    cat_key: str,
    rules_in_cat: Optional[List[Dict[str, Any]]],
    get_review_fn: Callable[[str, str, int], Optional[Dict[str, Any]]],
    on_submit_fn: Callable[[List[Dict[str, Any]]], None],
    scope_id: str,
    pane_key: str,
    side: Optional[str] = None,
    submit_label: str = "このタブのレビュー判定をまとめて保存",
    toast_message: str = "レビュー判定を保存しました",
    ver_state_key: str = "_review_panel_ver",
) -> None:
    """
    検査画面・履歴画面で共通使用する右ペイン「ルール判定・レビュー」パネル。
    - 「NGのみ表示」「未確認のみ表示」の2フィルタに対応
    - st.form により複数件の編集・一括反映時の不要な再描画を防止
    - フィルタで非表示の項目を上書きしない差分更新方式を採用
    """
    rev_ver = int(st.session_state.get(ver_state_key, 0))
    rules_list = rules_in_cat or []
    has_any_fail = any(str(r.get("status", "")).upper() == "FAIL" for r in rules_list)

    total_err_cnt = 0
    unreviewed_cnt = 0
    for rule in rules_list:
        if str(rule.get("status", "")).upper() != "FAIL":
            continue
        r_name = rule.get("name", "")
        for orig_idx, _ in extract_rule_error_entries(rule, side=side):
            total_err_cnt += 1
            cur_info = get_review_fn(cat_key, r_name, orig_idx) or {}
            if cur_info.get("judgment", "UNREVIEWED") == "UNREVIEWED":
                unreviewed_cnt += 1

    hdr_sub = f"（未確認: {unreviewed_cnt} / 全{total_err_cnt}件）" if total_err_cnt > 0 else ""
    st.markdown(
        f"**ルール判定・レビュー** <span style='font-size:0.8rem; color:#64748B;'>{hdr_sub}</span>",
        unsafe_allow_html=True,
    )

    f_c1, f_c2 = st.columns(2)
    with f_c1:
        only_fail = st.checkbox(
            "NGのみ表示",
            value=has_any_fail,
            key=f"rev_only_fail_{scope_id}_{cat_key}_{pane_key}",
        )
    with f_c2:
        only_unreviewed = st.checkbox(
            "未確認のみ表示",
            value=False,
            key=f"rev_only_unrev_{scope_id}_{cat_key}_{pane_key}",
        )

    opts = list(JUDGMENT_LABELS.keys())
    form_key = f"form_rev_{scope_id}_{cat_key}_{pane_key}_{rev_ver}"

    with st.form(key=form_key, border=False):
        editable_items: List[Tuple[str, str, int, Dict[str, Any], str, str]] = []
        with st.container(height=UNIFIED_MAP_HEIGHT - 95, border=True):
            shown_count = 0
            for r_idx, rule in enumerate(rules_list):
                status = str(rule.get("status", "FAIL")).upper()
                if (only_fail or only_unreviewed) and status != "FAIL":
                    continue

                r_name = rule.get("name", "")
                summary = rule.get("summary", "")
                entries = extract_rule_error_entries(rule, side=side)

                if only_unreviewed:
                    visible_entries = [
                        (orig_idx, msg)
                        for orig_idx, msg in entries
                        if (get_review_fn(cat_key, r_name, orig_idx) or {}).get("judgment", "UNREVIEWED") == "UNREVIEWED"
                    ]
                    if not visible_entries:
                        continue
                else:
                    visible_entries = entries

                shown_count += 1

                if status == "PASS":
                    badge_html = '<span class="drc-badge drc-badge-pass">PASS</span>'
                elif status == "SKIP":
                    badge_html = '<span class="drc-badge drc-badge-skip">SKIP</span>'
                else:
                    badge_html = f'<span class="drc-badge drc-badge-fail">FAIL ({len(visible_entries)}件)</span>'

                st.markdown(f"{badge_html} **{r_name}**", unsafe_allow_html=True)
                if summary:
                    st.caption(summary)

                if status == "FAIL" and visible_entries:
                    for orig_idx, msg in visible_entries:
                        disp_msg = str(msg)
                        if side:
                            disp_msg = disp_msg.replace("【Top面】", "").replace("【Bottom面】", "").strip()

                        cur_info = get_review_fn(cat_key, r_name, orig_idx)
                        info_dict = cur_info or {}
                        tag_html = _build_inherit_badge_html(info_dict)

                        st.markdown(
                            f"<div style='font-size:0.83rem; color:#B91C1C; line-height:1.38; margin-top:4px;'>"
                            f"<b>[{orig_idx + 1}]</b> {disp_msg}{tag_html}</div>",
                            unsafe_allow_html=True,
                        )

                        if cur_info is not None and info_dict.get("editable", True):
                            cur_j = info_dict.get("judgment", "UNREVIEWED")
                            if cur_j not in opts:
                                cur_j = "UNREVIEWED"
                            cur_c = str(info_dict.get("comment") or "")

                            rc1, rc2 = st.columns([1.15, 1.35])
                            with rc1:
                                sel_j = st.selectbox(
                                    "判定",
                                    options=opts,
                                    index=opts.index(cur_j),
                                    format_func=lambda k: JUDGMENT_LABELS[k],
                                    key=f"rev_j_{scope_id}_{cat_key}_{pane_key}_{r_idx}_{orig_idx}_{rev_ver}",
                                    label_visibility="collapsed",
                                )
                            with rc2:
                                sel_c = st.text_input(
                                    "コメント",
                                    value=cur_c,
                                    placeholder="対策・判定メモ",
                                    key=f"rev_c_{scope_id}_{cat_key}_{pane_key}_{r_idx}_{orig_idx}_{rev_ver}",
                                    label_visibility="collapsed",
                                )
                            editable_items.append((cat_key, r_name, orig_idx, info_dict, sel_j, sel_c))

                st.markdown("<hr style='margin:0.45rem 0;'>", unsafe_allow_html=True)

            if shown_count == 0:
                if only_unreviewed and total_err_cnt > 0:
                    st.success("✅ 未確認のNG項目はありません（すべて確認済みです）。")
                elif only_fail or only_unreviewed:
                    st.success("🟢 このカテゴリにNG項目はありません。")
                else:
                    st.info("表示可能なルール結果がありません。")

        submitted = st.form_submit_button(
            submit_label,
            type="primary",
            use_container_width=True,
            disabled=(len(editable_items) == 0),
        )

    if submitted and editable_items:
        changed_items: List[Dict[str, Any]] = []
        for c_key, r_name, orig_idx, prev_info, new_j, new_c in editable_items:
            prev_j = prev_info.get("judgment", "UNREVIEWED")
            prev_c = str(prev_info.get("comment") or "").strip()
            if new_j != prev_j or new_c.strip() != prev_c:
                changed_items.append(
                    {
                        "cat_key": c_key,
                        "rule_name": r_name,
                        "error_index": orig_idx,
                        "judgment": new_j,
                        "comment": new_c.strip(),
                        "meta": prev_info.get("meta"),
                    }
                )
        if changed_items:
            on_submit_fn(changed_items)
        st.session_state[ver_state_key] = rev_ver + 1
        st.toast(toast_message)
        st.rerun()


def render_drc_two_pane(
    render_left_fn: Callable[[], None],
    render_right_fn: Callable[[], None],
) -> None:
    """左ペイン（図面）＋右ペイン（判定・レビュー）の統一2ペイン枠を描画する"""
    col_map, col_panel = st.columns(UNIFIED_PANE_RATIO)
    with col_map:
        render_left_fn()
    with col_panel:
        render_right_fn()
