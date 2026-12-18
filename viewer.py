import math
import streamlit as st
import pandas as pd
from collections import defaultdict
import plotly.graph_objects as go
from shapely.geometry import Polygon, MultiPolygon, Point, box
from shapely.affinity import translate, rotate
from shapely.ops import unary_union
from shapely.strtree import STRtree

from data_parser import parse_gerber_to_polygons
from geom_utils import (
    iter_flat_polygons,
    geom_to_xy_arrays,
    geoms_to_xy_arrays,
)
from ui_components import (
    render_plotly_map,
    render_review_panel,
    render_drc_two_pane,
    render_tab_nav_bar,
)

try:
    from silk_recognizer import extract_gerber_silk_texts
except ImportError:
    from rules.silk_recognizer import extract_gerber_silk_texts


def _get_or_build_gerber_silk_texts(board):
    """rule_silk 側でキャッシュ済みのガーバー文字認識結果を取得（未実行ならここで生成）"""
    attr = "_cached_gerber_silk_texts"
    if hasattr(board, attr):
        return getattr(board, attr)

    texts = []
    if getattr(board, 'top_silk_file', None):
        texts.extend(extract_gerber_silk_texts(
            board.top_silk_file, layer_code='26',
            offset_x=board.offset_x, offset_y=board.offset_y,
            is_mirrored=False,
            asc_components=board.components, asc_silk_texts=board.silk_texts
        ))
    if getattr(board, 'bot_silk_file', None):
        texts.extend(extract_gerber_silk_texts(
            board.bot_silk_file, layer_code='29',
            offset_x=board.offset_x, offset_y=board.offset_y,
            is_mirrored=True,
            asc_components=board.components, asc_silk_texts=board.silk_texts
        ))
    setattr(board, attr, texts)
    return texts


def _render_rule_navigator_panel(results_list, pane_key: str, cat_key: str = "", side: str = None):
    """
    共通レビューパネル（ui_components.render_review_panel）の検査画面下書き連携ラッパー。
    """
    if "draft_reviews" not in st.session_state:
        st.session_state["draft_reviews"] = {}
    draft_reviews = st.session_state["draft_reviews"]
    run_id = st.session_state.get("insp_run_id", "cur")

    def _get_review(c_key: str, r_name: str, orig_idx: int):
        cur_fb = draft_reviews.get((c_key, r_name, orig_idx), {})
        return {
            "judgment": cur_fb.get("judgment", "UNREVIEWED"),
            "comment": cur_fb.get("comment", ""),
            "inherited_from": cur_fb.get("inherited_from", ""),
            "reappeared_after_fix": bool(cur_fb.get("reappeared_after_fix", False)),
            "editable": True,
        }

    def _on_submit(changed_items: list):
        rev_user = st.session_state.get("last_operator_name", "")
        for item in changed_items:
            draft_key = (item["cat_key"], item["rule_name"], item["error_index"])
            draft_reviews[draft_key] = {
                "judgment": item["judgment"],
                "comment": item["comment"],
                "reviewer": rev_user,
                "inherited_from": "",
                "reappeared_after_fix": False,
            }

    render_review_panel(
        cat_key=cat_key,
        rules_in_cat=results_list,
        get_review_fn=_get_review,
        on_submit_fn=_on_submit,
        scope_id=run_id,
        pane_key=pane_key,
        side=side,
        submit_label="このタブのレビュー判定を反映",
        toast_message="レビュー判定を反映しました（「結果確認・保存」タブでDBへ保存されます）",
        ver_state_key="_insp_review_ver",
    )


def display_extracted_data(board_data):
    st.subheader("抽出データ確認")

    comp_dict = board_data.components or {}
    comp_list = []
    open_count = 0
    top_count = 0
    bot_count = 0

    for c in comp_dict.values():
        row = c.copy()
        attrs = row.pop('Attributes', {})
        row.update(attrs)

        layer_v = str(row.get("Layer") or "").strip().lower()
        if layer_v == "bottom":
            bot_count += 1
        else:
            top_count += 1

        val_s = str(row.get("Value") or "").lower()
        rem_s = str(row.get("REMARK") or "").lower()
        is_open = ("open" in val_s) or ("open" in rem_s)
        if is_open:
            open_count += 1

        row["実装状態"] = "未実装 (OPEN)" if is_open else "実装"
        comp_list.append(row)

    with st.container(border=True):
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("面付け数", f"{board_data.panels_x} × {board_data.panels_y}", delta=f"子基板数: {len(board_data.child_polys)} 枚", delta_color="off")
        col2.metric("Vカット本数 (縦 / 横)", f"{len(board_data.v_cuts)} / {len(board_data.h_cuts)} 本")
        col3.metric("抽出部品数 (合計)", f"{len(comp_list)} 点", delta=f"Top: {top_count} / Bottom: {bot_count}", delta_color="off")
        col4.metric("未実装 (OPEN) 部品", f"{open_count} 点", delta=f"実装対象: {len(comp_list) - open_count} 点", delta_color="off")

    if comp_list:
        df_comp = pd.DataFrame(comp_list)
        desired_order = [
            'RefDes', '実装状態', 'PART CODE', 'PART NAME', 'PART DESC',
            'Value', 'MAKER', 'SIZE', 'X', 'Y', 'Ori',
            'Layer', 'REMARK', 'PartType', 'Decal', 'HasSilk'
        ]
        for col in desired_order:
            if col not in df_comp.columns:
                df_comp[col] = ""
        other_cols = [c for c in df_comp.columns if c not in desired_order]
        df_comp = df_comp[desired_order + other_cols].fillna("")

        f1, f2, f3 = st.columns([2.4, 1.2, 1.2])
        with f1:
            q_txt = st.text_input(
                "部品フィルタ（RefDes / PART CODE / Value / PartType）",
                placeholder="例: R1 / 10k / TSSOP",
                key="ext_comp_search",
            )
        with f2:
            f_layer = st.selectbox("実装面", ["ALL", "Top", "Bottom"], key="ext_comp_layer")
        with f3:
            st.write("")
            only_open = st.checkbox("未実装 (OPEN) のみ", value=False, key="ext_comp_only_open")

        filtered_df = df_comp
        if f_layer != "ALL":
            filtered_df = filtered_df[filtered_df["Layer"].astype(str).str.lower() == f_layer.lower()]
        if only_open:
            filtered_df = filtered_df[filtered_df["実装状態"] != "実装"]
        if q_txt.strip():
            q_low = q_txt.strip().lower()
            mask_q = (
                filtered_df["RefDes"].astype(str).str.lower().str.contains(q_low, na=False)
                | filtered_df["PART CODE"].astype(str).str.lower().str.contains(q_low, na=False)
                | filtered_df["Value"].astype(str).str.lower().str.contains(q_low, na=False)
                | filtered_df["PartType"].astype(str).str.lower().str.contains(q_low, na=False)
            )
            filtered_df = filtered_df[mask_q]

        st.dataframe(
            filtered_df,
            use_container_width=True,
            hide_index=True,
            height=520,
        )
    else:
        st.write("部品データが抽出されていません。")


def _circles_to_xy_arrays(circles, steps: int = 36):
    """(cx, cy, r) の丸穴リストを Plotly 描画用の None 区切り (x, y) 配列へ変換する"""
    xs, ys = [], []
    for cx, cy, r in (circles or []):
        if r <= 1e-5:
            continue
        for i in range(steps + 1):
            ang = (2.0 * math.pi * i) / steps
            xs.append(cx + r * math.cos(ang))
            ys.append(cy + r * math.sin(ang))
        xs.append(None)
        ys.append(None)
    return xs, ys


def _add_outline_trace(fig, board, line_color: str, line_width: float = 1.0, name: str = 'Outline', include_circles: bool = True):
    """外形線 (board.outline_lines) および丸穴・基準穴 (board.circles) を背景Outlineトレースとして描画する"""
    x_lines, y_lines = [], []
    for line in (getattr(board, 'outline_lines', None) or []):
        x, y = line.xy
        x_lines.extend(list(x) + [None])
        y_lines.extend(list(y) + [None])
    if include_circles:
        cx_arr, cy_arr = _circles_to_xy_arrays(getattr(board, 'circles', None))
        x_lines.extend(cx_arr)
        y_lines.extend(cy_arr)
    if x_lines and y_lines:
        fig.add_trace(go.Scatter(
            x=x_lines, y=y_lines, mode='lines',
            line=dict(color=line_color, width=line_width),
            name=name, hoverinfo='skip'
        ))


def _add_outline_holes_trace(fig, board):
    """外形チェックマップ用に、基準穴・丸穴 (board.circles) を視認性高く描画しホバーで径・中心を表示する"""
    circles = getattr(board, 'circles', None) or []
    valid_circles = [(cx, cy, r) for cx, cy, r in circles if r > 1e-5]
    if not valid_circles:
        return

    hx, hy = _circles_to_xy_arrays(valid_circles, steps=36)
    fig.add_trace(go.Scatter(
        x=hx, y=hy,
        fill='toself',
        fillcolor='rgba(0, 0, 0, 0.70)',
        mode='lines',
        line=dict(color='rgba(255, 255, 255, 0.90)', width=1.4),
        name='Holes / Circles',
        hoverinfo='skip',
    ))

    fig.add_trace(go.Scatter(
        x=[cx for cx, _, _ in valid_circles],
        y=[cy for _, cy, _ in valid_circles],
        mode='markers',
        marker=dict(size=7, color='rgba(255, 255, 255, 0.01)'),
        name='Hole Info',
        showlegend=False,
        hoverinfo='text',
        hovertext=[
            f"<b>丸穴 / 基準穴</b><br>直径: φ{r * 2.0:.2f}mm (r={r:.2f}mm)<br>中心: (X={cx:.2f}, Y={cy:.2f})"
            for cx, cy, r in valid_circles
        ],
    ))


def add_poly_trace(fig, poly, fillcolor, name, line_color, showlegend=True):
    x_all, y_all = geom_to_xy_arrays(poly, tolerance=0.01)
    if x_all and y_all:
        fig.add_trace(go.Scatter(
            x=x_all, y=y_all, fill='toself', fillcolor=fillcolor,
            mode='lines', line=dict(color=line_color, width=1),
            name=name, showlegend=showlegend, hoverinfo='name'
        ))


def add_multi_poly_trace(fig, polys, fillcolor, name, line_color, showlegend=True):
    x_all, y_all = geoms_to_xy_arrays(polys, tolerance=0.01)
    if x_all and y_all:
        fig.add_trace(go.Scatter(
            x=x_all, y=y_all, fill='toself', fillcolor=fillcolor,
            mode='lines', line=dict(color=line_color, width=1),
            name=name, showlegend=showlegend, hoverinfo='name'
        ))


def display_outline_results(results_list, board):
    if not results_list or not board.outline_lines:
        st.info("外形データ (ol) がないためスキップしました。")
        return

    pane_key = "outline_main"

    def _render_map():
        fig = go.Figure()
        _add_outline_trace(fig, board, line_color='rgba(255,255,255,0.5)', line_width=1, name='Gerber Lines', include_circles=False)

        for i, vx in enumerate(board.v_cuts):
            fig.add_trace(go.Scatter(x=[vx, vx], y=[board.min_y - 5, board.max_y + 5], mode='lines', line=dict(color='magenta', width=2, dash='dash'), name='V-cut', showlegend=(i == 0 and not board.h_cuts)))
        for i, hy in enumerate(board.h_cuts):
            fig.add_trace(go.Scatter(x=[board.min_x - 5, board.max_x + 5], y=[hy, hy], mode='lines', line=dict(color='magenta', width=2, dash='dash'), name='V-cut', showlegend=(i == 0)))

        add_multi_poly_trace(fig, board.waste_polys, 'rgba(128, 128, 128, 0.4)', 'Waste', 'rgba(128,128,128,0.8)')
        add_multi_poly_trace(fig, board.slit_polys, 'rgba(255, 165, 0, 0.4)', 'Slit', 'rgba(255,165,0,0.8)')
        add_multi_poly_trace(fig, board.child_polys, 'rgba(65, 105, 225, 0.4)', 'Child Board', 'rgba(65,105,225,0.8)')
        _add_outline_holes_trace(fig, board)

        error_colors = ['red', 'cyan', 'yellow', 'orange', 'purple']
        color_idx = 0
        for r in results_list:
            if r.get('error_pts'):
                c = error_colors[color_idx % len(error_colors)]
                xs = [p[0] for p in r['error_pts']]
                ys = [p[1] for p in r['error_pts']]
                fig.add_trace(go.Scatter(
                    x=xs, y=ys, mode='markers',
                    marker=dict(color=c, size=12, symbol='x', line=dict(width=2, color=c)),
                    name=r['name']
                ))
                color_idx += 1

        render_plotly_map(fig, chart_key=f"chart_{pane_key}")

    render_drc_two_pane(
        _render_map,
        lambda: _render_rule_navigator_panel(results_list, pane_key=pane_key, cat_key="outline"),
    )


def display_placement_results(results_list, board):
    if not results_list:
        st.info("配置チェックが実行されていません。")
        return

    pane_key = "placement_main"

    def _render_map():
        fig = go.Figure()
        _add_outline_trace(fig, board, line_color='rgba(255,255,255,0.4)', line_width=1, name='Outline', include_circles=True)

        for vx in board.v_cuts:
            fig.add_trace(go.Scatter(x=[vx, vx], y=[board.min_y - 5, board.max_y + 5], mode='lines', line=dict(color='magenta', width=1.5, dash='dash'), name='V-cut', showlegend=False))
        for hy in board.h_cuts:
            fig.add_trace(go.Scatter(x=[board.min_x - 5, board.max_x + 5], y=[hy, hy], mode='lines', line=dict(color='magenta', width=1.5, dash='dash'), name='V-cut', showlegend=False))

        if hasattr(board, '_placement_context'):
            ctx = board._placement_context
            top_polys = [d['poly'] for d in ctx['panelized_top'].values()]
            bot_polys = [d['poly'] for d in ctx['panelized_bot'].values()]
            add_multi_poly_trace(fig, top_polys, 'rgba(255, 69, 0, 0.4)', 'Top Layer Parts', 'rgba(255, 69, 0, 0.8)')
            add_multi_poly_trace(fig, bot_polys, 'rgba(30, 144, 255, 0.4)', 'Bottom Layer Parts', 'rgba(30, 144, 255, 0.8)')

        coord_msgs = defaultdict(list)
        for r in results_list:
            pts = r.get('error_pts', [])
            if not pts:
                continue
            r_name = r.get('name', '配置違反')
            pt_texts = r.get('error_pt_texts')
            errs = r.get('errors', [])

            for idx, pt in enumerate(pts):
                if pt_texts and idx < len(pt_texts):
                    msg = pt_texts[idx]
                elif len(pts) == len(errs):
                    msg = errs[idx]
                elif errs:
                    msg = errs[0]
                else:
                    msg = r.get('summary', r_name)

                key = (round(pt[0], 2), round(pt[1], 2))
                entry = f"<b>[{r_name}]</b><br>{msg}"
                if entry not in coord_msgs[key]:
                    coord_msgs[key].append(entry)

        if coord_msgs:
            err_xs, err_ys, hover_texts = [], [], []
            for (ex, ey), msgs in coord_msgs.items():
                err_xs.append(ex)
                err_ys.append(ey)
                hover_texts.append(
                    "<br>".join(msgs) + f"<br><span style='color:#ccc'>(X={ex:.2f}, Y={ey:.2f})</span>"
                )

            fig.add_trace(go.Scatter(
                x=err_xs, y=err_ys, mode='markers',
                marker=dict(color='gold', size=11, symbol='x', line=dict(width=2, color='gold')),
                name='Placement Violation',
                hoverinfo='text',
                hovertext=hover_texts
            ))

        render_plotly_map(fig, chart_key=f"chart_{pane_key}")

    render_drc_two_pane(
        _render_map,
        lambda: _render_rule_navigator_panel(results_list, pane_key=pane_key, cat_key="placement"),
    )


def _plot_silk_hybrid_view(silk_file, mask_file, side, board, results_list, pane_key: str):
    silk_cache_attr = f"_cached_silk_{side.lower()}"
    mask_cache_attr = f"_cached_mask_{side.lower()}"

    if hasattr(board, silk_cache_attr):
        silk_poly = getattr(board, silk_cache_attr)
    else:
        silk_poly = translate(parse_gerber_to_polygons(silk_file), xoff=board.offset_x, yoff=board.offset_y) if silk_file else Polygon()
        setattr(board, silk_cache_attr, silk_poly)

    if hasattr(board, mask_cache_attr):
        mask_poly = getattr(board, mask_cache_attr)
    else:
        mask_poly = translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y) if mask_file else Polygon()
        setattr(board, mask_cache_attr, mask_poly)

    target_layer_code = '26' if side == 'Top' else '29'
    gerber_texts = [
        t for t in _get_or_build_gerber_silk_texts(board)
        if t.get('Layer') == target_layer_code
    ]

    zone_boxes = []
    zone_hover_pts_x, zone_hover_pts_y, zone_hover_texts = [], [], []
    for t in gerber_texts:
        if 'Bounds' in t:
            min_x, min_y, max_x, max_y = t['Bounds']
            zone_boxes.append(box(min_x, min_y, max_x, max_y).buffer(0.08, join_style=1, resolution=4))
            zone_hover_pts_x.append(t['X'])
            zone_hover_pts_y.append(t['Y'])
            zone_hover_texts.append(
                f"<b>{t['TextStr']}</b> ({t['Type']})<br>角度: {t['Ori']:.1f}° / 線幅: {t['LineWidth']:.2f}mm<br>類似度: {t.get('Score', 1.0):.2f}"
            )

    silk_polys = iter_flat_polygons(silk_poly)
    mask_polys = iter_flat_polygons(mask_poly)

    text_conflict_x, text_conflict_y = [], []
    line_conflict_x, line_conflict_y = [], []

    if silk_polys and mask_polys:
        mask_tree = STRtree(mask_polys)
        raw_inter_polys = []
        for sp in silk_polys:
            for idx in mask_tree.query(sp, predicate='intersects'):
                inter = sp.intersection(mask_polys[int(idx)])
                if not inter.is_empty:
                    raw_inter_polys.extend(iter_flat_polygons(inter))

        if raw_inter_polys:
            merged_inter = unary_union(raw_inter_polys)
            strict_text_polys = [t['Polygon'].buffer(0.01) for t in gerber_texts if t.get('Polygon') is not None]
            text_tree = STRtree(strict_text_polys) if strict_text_polys else None

            for geom in iter_flat_polygons(merged_inter):
                if geom.area < 0.001:
                    continue
                cx, cy = geom.centroid.x, geom.centroid.y
                if text_tree is not None and len(text_tree.query(geom, predicate='intersects')) > 0:
                    text_conflict_x.append(cx)
                    text_conflict_y.append(cy)
                else:
                    line_conflict_x.append(cx)
                    line_conflict_y.append(cy)

    other_err_pts = []
    angle_err_pts = []
    pair_err_pts = []
    extra_debug_polys = []

    for r in (results_list or []):
        r_name = r.get('name', '')
        if r_name.startswith(('5.', '6.')):
            continue
        layer_info = r.get('layer_data', {}).get(side, {})
        pts = layer_info.get('error_pts', [])
        dps = layer_info.get('debug_polys', [])
        if dps:
            extra_debug_polys.extend(dps)
        if not pts:
            continue
        if r_name.startswith('2.'):
            angle_err_pts.extend(pts)
        elif 'コンデンサ排他ペア' in r_name:
            pair_err_pts.extend(pts)
        else:
            other_err_pts.extend(pts)

    fig = go.Figure()
    _add_outline_trace(fig, board, line_color='rgba(255,255,255,0.3)', line_width=1, name='Outline', include_circles=True)

    add_poly_trace(fig, silk_poly, 'rgba(200, 200, 200, 0.4)', f'{side} Silk', 'rgba(200, 200, 200, 0.6)')
    if not mask_poly.is_empty:
        add_poly_trace(fig, mask_poly, 'rgba(0, 150, 0, 0.3)', f'{side} Mask', 'rgba(0, 150, 0, 0.5)')

    if zone_boxes:
        add_multi_poly_trace(fig, zone_boxes, 'rgba(0, 100, 255, 0.12)', f'{side} Gerber Text Zones', 'rgba(0, 150, 255, 0.85)')
        fig.add_trace(go.Scatter(
            x=zone_hover_pts_x, y=zone_hover_pts_y, mode='markers',
            marker=dict(size=8, color='rgba(0, 150, 255, 0.01)'),
            name=f'{side} 認識テキスト情報', showlegend=False,
            hoverinfo='text', hovertext=zone_hover_texts
        ))

    if extra_debug_polys:
        add_multi_poly_trace(fig, extra_debug_polys, 'rgba(255, 0, 255, 0.2)', 'ルール違反ハイライト', 'magenta')

    if text_conflict_x:
        fig.add_trace(go.Scatter(x=text_conflict_x, y=text_conflict_y, mode='markers', marker=dict(color='red', size=12, symbol='x', line=dict(width=2, color='red')), name='文字被りエラー', hoverinfo='x+y'))
    if line_conflict_x:
        fig.add_trace(go.Scatter(x=line_conflict_x, y=line_conflict_y, mode='markers', marker=dict(color='orange', size=10, symbol='triangle-up', line=dict(width=1, color='orange')), name='外形線等の干渉', hoverinfo='x+y'))

    if angle_err_pts:
        fig.add_trace(go.Scatter(x=[p[0] for p in angle_err_pts], y=[p[1] for p in angle_err_pts], mode='markers', marker=dict(color='cyan', size=12, symbol='diamond', line=dict(width=2, color='white')), name='角度異常文字', hoverinfo='x+y'))
    if other_err_pts:
        fig.add_trace(go.Scatter(x=[p[0] for p in other_err_pts], y=[p[1] for p in other_err_pts], mode='markers', marker=dict(color='yellow', size=12, symbol='circle-open', line=dict(width=3, color='yellow')), name='シルク抜け/線幅/ロゴ異常', hoverinfo='x+y'))
    if pair_err_pts:
        fig.add_trace(go.Scatter(x=[p[0] for p in pair_err_pts], y=[p[1] for p in pair_err_pts], mode='markers', marker=dict(color='magenta', size=14, symbol='square-open', line=dict(width=3, color='magenta')), name='C**/C**S シルク囲み不足', hoverinfo='x+y'))

    render_plotly_map(fig, chart_key=f"chart_{pane_key}")


def display_silk_results(results_list, board, lazy_tabs: bool = False):
    if not results_list:
        return

    def _render_side(side: str):
        pane_key = f"silk_{'top' if side == 'Top' else 'bot'}"
        silk_f = board.top_silk_file if side == "Top" else board.bot_silk_file
        mask_f = board.top_mask_file if side == "Top" else board.bot_mask_file
        render_drc_two_pane(
            lambda: (
                _plot_silk_hybrid_view(silk_f, mask_f, side, board, results_list, pane_key)
                if silk_f
                else st.info(f"{side}面のシルクデータがありません。")
            ),
            lambda: _render_rule_navigator_panel(results_list, pane_key=pane_key, cat_key="silk", side=side),
        )

    if lazy_tabs:
        run_id = st.session_state.get("insp_run_id", "cur")
        active_side = render_tab_nav_bar(
            [("Top", "Top面 マップ"), ("Bottom", "Bottom面 マップ")],
            state_key=f"insp_side_{run_id}_silk",
            btn_prefix=f"insp_side_btn_{run_id}_silk",
            compact_left=True,
        )
        _render_side(active_side)
    else:
        tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
        with tab_top:
            _render_side("Top")
        with tab_bot:
            _render_side("Bottom")


def display_mask_results(results_list, board, lazy_tabs: bool = False):
    if not results_list:
        st.info("メタルマスクチェックが実行されていません。")
        return

    from rules.rule_mask import _get_cached_mm_polys, _extract_smd_pads_for_layer

    def _plot_mask_layer(side, pane_key: str):
        mm_file = board.top_mm_file if side == 'Top' else board.bot_mm_file
        if not mm_file:
            st.info(f"{side}面のメタルマスクがありません。")
            return

        mask_file = board.top_mask_file if side == 'Top' else board.bot_mask_file
        mask_cache_attr = f"_cached_mask_{side.lower()}"
        if hasattr(board, mask_cache_attr):
            resist_gerber_poly = getattr(board, mask_cache_attr)
        else:
            resist_gerber_poly = (
                translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y)
                if mask_file else Polygon()
            )
            setattr(board, mask_cache_attr, resist_gerber_poly)

        pads_poly, frames_poly = _get_cached_mm_polys(board, side)
        pads = _extract_smd_pads_for_layer(board, side)

        all_pad_polys = []
        all_mm_polys = []

        base_poly = None
        if board.child_polys:
            if pads:
                ref_geom = pads[0]['poly']
                base_poly = min(board.child_polys, key=lambda cp: cp.distance(ref_geom))
            else:
                base_poly = board.child_polys[0]

        if base_poly:
            bcx, bcy = base_poly.centroid.x, base_poly.centroid.y
            offsets = [(cp.centroid.x - bcx, cp.centroid.y - bcy) for cp in board.child_polys]

            clip_area = base_poly.buffer(1.0)

            inside_pads = [p['poly'] for p in pads if p['poly'].intersects(clip_area)]
            inside_mm = pads_poly.intersection(clip_area)

            outside_pads = [p['poly'] for p in pads if not p['poly'].intersects(clip_area)]
            outside_mm = pads_poly.difference(clip_area)

            for dx, dy in offsets:
                for p_geom in inside_pads:
                    all_pad_polys.append(translate(p_geom, xoff=dx, yoff=dy))
                if not inside_mm.is_empty:
                    all_mm_polys.append(translate(inside_mm, xoff=dx, yoff=dy))

            for p_geom in outside_pads:
                all_pad_polys.append(p_geom)
            if not outside_mm.is_empty:
                all_mm_polys.append(outside_mm)
        else:
            all_pad_polys = [p['poly'] for p in pads]
            all_mm_polys = [pads_poly] if not pads_poly.is_empty else []

        if frames_poly and not frames_poly.is_empty:
            all_mm_polys.append(frames_poly)

        fig = go.Figure()

        _add_outline_trace(fig, board, line_color='rgba(255,255,255,0.3)', line_width=1, name='Outline', include_circles=True)

        if resist_gerber_poly and not resist_gerber_poly.is_empty:
            add_poly_trace(fig, resist_gerber_poly, 'rgba(0, 160, 0, 0.28)', f'{side} Solder Mask (Gerber)', 'rgba(0, 210, 0, 0.65)')

        add_multi_poly_trace(fig, all_pad_polys, 'rgba(0, 200, 255, 0.2)', f'{side} SMD Pad (Detected)', 'rgba(0, 200, 255, 0.7)')
        add_multi_poly_trace(fig, all_mm_polys, 'rgba(220, 220, 220, 0.5)', f'{side} Paste Mask Raw/Panel', 'rgba(255, 255, 255, 0.9)')

        debug_polys_all = []
        err_xs, err_ys, err_texts = [], [], []

        for r in results_list:
            layer_info = r.get('layer_data', {}).get(side, {})

            dps = layer_info.get('debug_polys', [])
            if dps:
                debug_polys_all.extend(dps)

            pts = layer_info.get('error_pts', [])
            all_errs = r.get('errors', [])
            side_prefix = f"【{side}面】"

            if pts:
                side_errs = [e for e in all_errs if side_prefix in e]
                if len(pts) == len(side_errs):
                    for pt, txt in zip(pts, side_errs):
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(txt)
                else:
                    for pt in pts:
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(f"{side}面エラー (詳細: 右側パネル参照)")

        add_multi_poly_trace(fig, debug_polys_all, 'rgba(255, 0, 255, 0.2)', 'エラー検出領域/禁止帯', 'magenta')

        if err_xs:
            fig.add_trace(go.Scatter(
                x=err_xs, y=err_ys, mode='markers',
                marker=dict(color='red', size=14, symbol='x', line=dict(width=3, color='red')),
                name='メタルマスクエラー', hoverinfo='text', hovertext=err_texts
            ))

        render_plotly_map(fig, chart_key=f"chart_{pane_key}")

    def _render_side(side: str):
        pane_key = f"mask_{'top' if side == 'Top' else 'bot'}"
        render_drc_two_pane(
            lambda: _plot_mask_layer(side, pane_key),
            lambda: _render_rule_navigator_panel(results_list, pane_key=pane_key, cat_key="mask", side=side),
        )

    if lazy_tabs:
        run_id = st.session_state.get("insp_run_id", "cur")
        active_side = render_tab_nav_bar(
            [("Top", "Top面 マップ"), ("Bottom", "Bottom面 マップ")],
            state_key=f"insp_side_{run_id}_mask",
            btn_prefix=f"insp_side_btn_{run_id}_mask",
            compact_left=True,
        )
        _render_side(active_side)
    else:
        tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
        with tab_top:
            _render_side("Top")
        with tab_bot:
            _render_side("Bottom")


def display_pattern_results(results_list, board, lazy_tabs: bool = False):
    if not results_list:
        return

    def _render_side(side: str):
        pane_key = f"pattern_{side.lower()}"

        def _render_map(cur_side=side, cur_pane_key=pane_key):
            fig = go.Figure()

            _add_outline_trace(fig, board, line_color='rgba(255,255,255,0.4)', line_width=1, name='Outline', include_circles=True)

            pt_poly = getattr(board, f"_cached_pt_{cur_side.lower()}", None)
            if pt_poly and not pt_poly.is_empty:
                add_poly_trace(fig, pt_poly, 'rgba(210, 105, 30, 0.5)', f'{cur_side} Pattern', 'rgba(210, 105, 30, 0.8)')

            debug_polys_all = []
            err_xs, err_ys, err_texts = [], [], []

            for r in results_list:
                layer_info = r.get('layer_data', {}).get(cur_side, {})

                dps = layer_info.get('debug_polys', [])
                if dps:
                    debug_polys_all.extend(dps)

                pts = layer_info.get('error_pts', [])
                all_errs = r.get('errors', [])
                side_prefix = f"【{cur_side}面】"

                if pts and len(pts) == len([e for e in all_errs if side_prefix in e]):
                    side_errs = [e for e in all_errs if side_prefix in e]
                    for pt, txt in zip(pts, side_errs):
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(txt)
                elif pts:
                    for pt in pts:
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(f"{cur_side}面エラー (詳細: 右側パネル参照)")

            if debug_polys_all:
                add_multi_poly_trace(fig, debug_polys_all, 'rgba(255, 0, 255, 0.4)', '判定領域 (デバッグ用)', 'magenta')

            if err_xs:
                fig.add_trace(go.Scatter(
                    x=err_xs, y=err_ys, mode='markers',
                    marker=dict(color='red', size=14, symbol='x', line=dict(width=3, color='red')),
                    name='パターンエラー', hoverinfo='text', hovertext=err_texts
                ))

            render_plotly_map(fig, chart_key=f"chart_{cur_pane_key}")

        render_drc_two_pane(
            _render_map,
            lambda cur_side=side, cur_pane_key=pane_key: _render_rule_navigator_panel(
                results_list, pane_key=cur_pane_key, cat_key="pattern", side=cur_side
            ),
        )

    if lazy_tabs:
        run_id = st.session_state.get("insp_run_id", "cur")
        active_side = render_tab_nav_bar(
            [("Top", "Top面 マップ"), ("Bottom", "Bottom面 マップ")],
            state_key=f"insp_side_{run_id}_pattern",
            btn_prefix=f"insp_side_btn_{run_id}_pattern",
            compact_left=True,
        )
        _render_side(active_side)
    else:
        tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
        for side, tab in zip(["Top", "Bottom"], [tab_top, tab_bot]):
            with tab:
                _render_side(side)
