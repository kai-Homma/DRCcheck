import streamlit as st
import pandas as pd
from collections import defaultdict
import plotly.graph_objects as go
from shapely.geometry import Polygon, MultiPolygon, Point
from shapely.affinity import translate, rotate
from shapely.ops import unary_union
from data_parser import parse_gerber_to_polygons

def _render_rule_results(results_list):
    st.markdown("---")
    for r in results_list:
        st.subheader(r['name'])
        status = r.get('status', 'FAIL')
        summary = r.get('summary', '')
        errors = r.get('errors', [])

        if status == 'PASS':
            st.markdown(f"**【合格】** {summary}")
        elif status == 'SKIP':
            st.markdown(f":gray[**【スキップ】** {summary}]")
        else:
            st.markdown(f":red[**【不合格】** {summary}]")
            if len(errors) > 20:
                st.dataframe(pd.DataFrame({'エラー詳細': errors}), use_container_width=True)
            else:
                for err in errors:
                    st.markdown(f"- :red[{err}]")
        st.markdown("---")

def display_extracted_data(board_data):
    st.header("抽出データ確認")
    st.subheader("基板・面付け情報")
    col1, col2, col3 = st.columns(3)
    col1.metric("面付け数", f"{board_data.panels_x} x {board_data.panels_y}")
    col2.metric("子基板数", len(board_data.child_polys))
    col3.metric("Vカット本数 (縦/横)", f"{len(board_data.v_cuts)} / {len(board_data.h_cuts)}")

    st.subheader("部品データ一覧")
    if board_data.components:
        comp_list = []
        for c in board_data.components.values():
            row = c.copy()
            attrs = row.pop('Attributes', {})
            row.update(attrs)
            comp_list.append(row)
            
        df_comp = pd.DataFrame(comp_list)
        desired_order = [
            'RefDes', 'PART CODE', 'PART NAME', 'PART DESC', 
            'Value', 'MAKER', 'SIZE', 'X', 'Y', 'Ori', 
            'Layer', 'REMARK', 'PartType', 'Decal', 'HasSilk'
        ]
        for col in desired_order:
            if col not in df_comp.columns:
                df_comp[col] = ""
        other_cols = [c for c in df_comp.columns if c not in desired_order]
        st.dataframe(df_comp[desired_order + other_cols], use_container_width=True)
    else:
        st.write("部品データが抽出されていません。")

def add_poly_trace(fig, poly, fillcolor, name, line_color, showlegend=True):
    if not poly or poly.is_empty: return
    
    # ★ 高速化: 描画用データのみ、0.01mmの許容誤差で頂点数を劇的に間引く
    simplified_poly = poly.simplify(0.01, preserve_topology=False)
    
    polys = [simplified_poly] if simplified_poly.geom_type == 'Polygon' else (list(simplified_poly.geoms) if hasattr(simplified_poly, 'geoms') else [])
    
    x_all, y_all = [], []
    for p in polys:
        if p.geom_type != 'Polygon': continue
        x, y = p.exterior.xy
        x_all.extend(list(x) + [None])
        y_all.extend(list(y) + [None])
        for interior in p.interiors:
            x, y = interior.xy
            x_all.extend(list(x) + [None])
            y_all.extend(list(y) + [None])
            
    fig.add_trace(go.Scatter(
        x=x_all, y=y_all, fill='toself', fillcolor=fillcolor,
        mode='lines', line=dict(color=line_color, width=1),
        name=name, showlegend=showlegend, hoverinfo='name'
    ))

def add_multi_poly_trace(fig, polys, fillcolor, name, line_color, showlegend=True):
    x_all, y_all = [], []
    for poly in polys:
        if not poly or poly.is_empty: continue
        
        # ★ 高速化: 描画用データのみ頂点数を劇的に間引く
        simplified_poly = poly.simplify(0.01, preserve_topology=False)
        
        sub_polys = [simplified_poly] if simplified_poly.geom_type == 'Polygon' else (list(simplified_poly.geoms) if hasattr(simplified_poly, 'geoms') else [])
        for p in sub_polys:
            if p.geom_type != 'Polygon': continue
            x, y = p.exterior.xy
            x_all.extend(list(x) + [None])
            y_all.extend(list(y) + [None])
            for interior in p.interiors:
                x, y = interior.xy
                x_all.extend(list(x) + [None])
                y_all.extend(list(y) + [None])
                
    if x_all and y_all:
        fig.add_trace(go.Scatter(
            x=x_all, y=y_all, fill='toself', fillcolor=fillcolor,
            mode='lines', line=dict(color=line_color, width=1),
            name=name, showlegend=showlegend, hoverinfo='name'
        ))

def display_outline_results(results_list, board):
    st.header("外形チェック")
    if not results_list or not board.outline_lines:
        st.write("外形データ (ol) がないためスキップしました。")
        return
    _render_rule_results(results_list)

    st.subheader("面付け・Vカット ビューワー")
    fig = go.Figure()
    x_lines, y_lines = [], []
    for line in board.outline_lines:
        x, y = line.xy
        x_lines.extend(list(x) + [None])
        y_lines.extend(list(y) + [None])
    fig.add_trace(go.Scatter(x=x_lines, y=y_lines, mode='lines', line=dict(color='rgba(255,255,255,0.5)', width=1), name='Gerber Lines', hoverinfo='skip'))

    for i, vx in enumerate(board.v_cuts):
        fig.add_trace(go.Scatter(x=[vx, vx], y=[board.min_y - 5, board.max_y + 5], mode='lines', line=dict(color='magenta', width=2, dash='dash'), name='V-cut', showlegend=(i==0 and not board.h_cuts)))
    for i, hy in enumerate(board.h_cuts):
        fig.add_trace(go.Scatter(x=[board.min_x - 5, board.max_x + 5], y=[hy, hy], mode='lines', line=dict(color='magenta', width=2, dash='dash'), name='V-cut', showlegend=(i==0)))

    add_multi_poly_trace(fig, board.waste_polys, 'rgba(128, 128, 128, 0.4)', 'Waste', 'rgba(128,128,128,0.8)')
    add_multi_poly_trace(fig, board.slit_polys, 'rgba(255, 165, 0, 0.4)', 'Slit', 'rgba(255,165,0,0.8)')
    add_multi_poly_trace(fig, board.child_polys, 'rgba(65, 105, 225, 0.4)', 'Child Board', 'rgba(65,105,225,0.8)')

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

    fig.update_layout(xaxis_title="X (mm)", yaxis_title="Y (mm)", yaxis=dict(scaleanchor="x", scaleratio=1), plot_bgcolor='black', paper_bgcolor='black', font=dict(color='white'), height=850, margin=dict(l=0, r=0, t=40, b=0))
    st.plotly_chart(fig, use_container_width=True)

def display_placement_results(results_list, board):
    st.header("部品配置チェック")
    if not results_list:
        st.write("配置チェックが実行されていません。")
        return
    _render_rule_results(results_list)

    if hasattr(board, '_placement_context'):
        ctx = board._placement_context
        st.subheader("面付け展開後 部品配置ビューワー")
        fig = go.Figure()
        if board.outline_lines:
            x_lines, y_lines = [], []
            for line in board.outline_lines:
                x, y = line.xy
                x_lines.extend(list(x) + [None])
                y_lines.extend(list(y) + [None])
            fig.add_trace(go.Scatter(x=x_lines, y=y_lines, mode='lines', line=dict(color='rgba(255,255,255,0.4)', width=1), name='Outline', hoverinfo='skip'))

        for vx in board.v_cuts: fig.add_trace(go.Scatter(x=[vx, vx], y=[board.min_y-5, board.max_y+5], mode='lines', line=dict(color='magenta', width=1.5, dash='dash'), name='V-cut', showlegend=False))
        for hy in board.h_cuts: fig.add_trace(go.Scatter(x=[board.min_x-5, board.max_x+5], y=[hy, hy], mode='lines', line=dict(color='magenta', width=1.5, dash='dash'), name='V-cut', showlegend=False))

        top_polys = [d['poly'] for d in ctx['panelized_top'].values()]
        bot_polys = [d['poly'] for d in ctx['panelized_bot'].values()]
        add_multi_poly_trace(fig, top_polys, 'rgba(255, 69, 0, 0.4)', 'Top Layer Parts', 'rgba(255, 69, 0, 0.8)')
        add_multi_poly_trace(fig, bot_polys, 'rgba(30, 144, 255, 0.4)', 'Bottom Layer Parts', 'rgba(30, 144, 255, 0.8)')

        all_error_pts = []
        for r in results_list:
            if r.get('error_pts'): all_error_pts.extend(r['error_pts'])
        if all_error_pts:
            fig.add_trace(go.Scatter(x=[p[0] for p in all_error_pts], y=[p[1] for p in all_error_pts], mode='markers', marker=dict(color='gold', size=11, symbol='x', line=dict(width=2, color='gold')), name='Placement Violation', hoverinfo='x+y'))

        fig.update_layout(title="Panelized Component Map", xaxis_title="X (mm)", yaxis_title="Y (mm)", yaxis=dict(scaleanchor="x", scaleratio=1), plot_bgcolor='black', paper_bgcolor='black', font=dict(color='white'), height=850, margin=dict(l=0, r=0, t=40, b=0))
        st.plotly_chart(fig, use_container_width=True)

def _generate_text_bounding_box(x, y, ori, text_str, height, hjust, vjust, is_mirrored=False, is_bottom_dip=False):
    adj_height = max(height - 0.2, 0.1)
    char_width = adj_height * 0.6
    width = len(str(text_str)) * char_width

    if is_mirrored:
        hjust = 'RIGHT' if hjust == 'LEFT' else ('LEFT' if hjust == 'RIGHT' else hjust)
    if is_bottom_dip:
        hjust = 'RIGHT' if hjust == 'LEFT' else ('LEFT' if hjust == 'RIGHT' else hjust)
        vjust = 'DOWN' if vjust == 'UP' else ('UP' if vjust == 'DOWN' else vjust)

    if hjust == 'CENTER': min_x, max_x = x - width / 2.0, x + width / 2.0
    elif hjust == 'RIGHT': min_x, max_x = x - width, x
    else: min_x, max_x = x, x + width

    if vjust == 'CENTER': min_y, max_y = y - adj_height / 2.0, y + adj_height / 2.0
    elif vjust == 'UP': min_y, max_y = y - adj_height, y
    else: min_y, max_y = y, y + adj_height

    base_box = Polygon([(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)]).buffer(0.1)
    return rotate(base_box, ori, origin=(x, y), use_radians=False)

def _plot_silk_hybrid_view(silk_file, mask_file, side, board, other_err_pts, angle_err_items, pair_err_items=None):
    silk_poly = translate(parse_gerber_to_polygons(silk_file), xoff=board.offset_x, yoff=board.offset_y)
    mask_poly = translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y)

    full_interference = silk_poly.intersection(mask_poly)
    target_layer_code = '26' if side == 'Top' else '29'
    text_polys = []
    for t in board.silk_texts:
        if t.get('Layer') == target_layer_code:
            text_polys.append(_generate_text_bounding_box(t['X'], t['Y'], t['Ori'], t['TextStr'], t['Height'], t['HJust'], t['VJust'], t.get('IsMirrored', False), t.get('IsBottomDIP', False)))

    combined_text_mask = unary_union(text_polys) if text_polys else Polygon()
    text_conflict_x, text_conflict_y = [], []
    line_conflict_x, line_conflict_y = [], []

    if not full_interference.is_empty:
        geoms = full_interference.geoms if hasattr(full_interference, 'geoms') else [full_interference]
        for geom in geoms:
            if geom.geom_type not in ('Polygon', 'MultiPolygon') or geom.area < 0.001: continue
            cx, cy = geom.centroid.x, geom.centroid.y
            if not combined_text_mask.is_empty and geom.intersects(combined_text_mask):
                text_conflict_x.append(cx); text_conflict_y.append(cy)
            else:
                line_conflict_x.append(cx); line_conflict_y.append(cy)

    fig = go.Figure()
    if board.outline_lines:
        x_lines, y_lines = [], []
        for line in board.outline_lines:
            x, y = line.xy
            x_lines.extend(list(x) + [None])
            y_lines.extend(list(y) + [None])
        fig.add_trace(go.Scatter(x=x_lines, y=y_lines, mode='lines', line=dict(color='rgba(255,255,255,0.3)', width=1), name='Outline', hoverinfo='skip'))

    add_poly_trace(fig, silk_poly, 'rgba(200, 200, 200, 0.4)', f'{side} Silk', 'rgba(200, 200, 200, 0.6)')
    add_poly_trace(fig, mask_poly, 'rgba(0, 150, 0, 0.3)', f'{side} Mask', 'rgba(0, 150, 0, 0.5)')
    if not combined_text_mask.is_empty: add_poly_trace(fig, combined_text_mask, 'rgba(0, 100, 255, 0.1)', f'{side} Text Zones', 'rgba(0, 150, 255, 0.8)')

    if text_conflict_x: fig.add_trace(go.Scatter(x=text_conflict_x, y=text_conflict_y, mode='markers', marker=dict(color='red', size=12, symbol='x', line=dict(width=2, color='red')), name='文字被りエラー', hoverinfo='x+y'))
    if line_conflict_x: fig.add_trace(go.Scatter(x=line_conflict_x, y=line_conflict_y, mode='markers', marker=dict(color='orange', size=10, symbol='triangle-up', line=dict(width=1, color='orange')), name='外形線等の干渉', hoverinfo='x+y'))
    
    if angle_err_items:
        fig.add_trace(go.Scatter(x=[item['x'] for item in angle_err_items], y=[item['y'] for item in angle_err_items], mode='markers+text', text=[item['text'] for item in angle_err_items], textposition="top center", textfont=dict(color='cyan', size=11), marker=dict(color='cyan', size=12, symbol='diamond', line=dict(width=2, color='white')), name='角度異常文字', hoverinfo='text', hovertext=[f"<b>{item['text']}</b><br>角度: {item['ori']:.1f}度<br>内容: {item['issue']}" for item in angle_err_items]))
    if other_err_pts: fig.add_trace(go.Scatter(x=[p[0] for p in other_err_pts], y=[p[1] for p in other_err_pts], mode='markers', marker=dict(color='yellow', size=12, symbol='circle-open', line=dict(width=3, color='yellow')), name='シルク抜け/線幅異常', hoverinfo='x+y'))
    if pair_err_items: fig.add_trace(go.Scatter(x=[item['x'] for item in pair_err_items], y=[item['y'] for item in pair_err_items], mode='markers', marker=dict(color='magenta', size=14, symbol='square-open', line=dict(width=3, color='magenta')), name='C**/C**S シルク囲み不足', hoverinfo='text', hovertext=[item['text'] for item in pair_err_items]))

    fig.update_layout(title=f"{side} Layer Interference", xaxis_title="X (mm)", yaxis_title="Y (mm)", yaxis=dict(scaleanchor="x", scaleratio=1), plot_bgcolor='black', paper_bgcolor='black', font=dict(color='white'), height=800, margin=dict(l=0, r=0, t=40, b=0))
    st.plotly_chart(fig, use_container_width=True)

def display_silk_results(results_list, board):
    st.header("シルクチェック")
    if not results_list: return
    _render_rule_results(results_list)
    
    st.subheader("シルク・レジスト開口干渉 ＆ エラービューワー")
    
    # ★ 改善: カラム(横並び)からタブ(Top/Bottom)に変更
    tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
    
    with tab_top:
        if board.top_silk_file and board.top_mask_file: 
            _plot_silk_hybrid_view(board.top_silk_file, board.top_mask_file, "Top", board, [], [])
        else:
            st.info("Top面のシルクまたはレジストデータがありません。")
            
    with tab_bot:
        if board.bot_silk_file and board.bot_mask_file: 
            _plot_silk_hybrid_view(board.bot_silk_file, board.bot_mask_file, "Bottom", board, [], [])
        else:
            st.info("Bottom面のシルクまたはレジストデータがありません。")


def display_mask_results(results_list, board):
    st.header("メタルマスクチェック")
    if not results_list:
        st.write("メタルマスクチェックが実行されていません。")
        return
    _render_rule_results(results_list)

    from rules.rule_mask import _get_cached_mm_polys, _extract_smd_pads_for_layer

    def _plot_mask_layer(side):
        # --- (_plot_mask_layer の中身は今まで通り変更なしのため省略せずにそのまま残してください) ---
        mm_file = board.top_mm_file if side == 'Top' else board.bot_mm_file
        if not mm_file:
            st.info(f"{side}面のメタルマスクがありません。")
            return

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

        if board.outline_lines:
            x_lines, y_lines = [], []
            for line in board.outline_lines:
                x, y = line.xy
                x_lines.extend(list(x) + [None])
                y_lines.extend(list(y) + [None])
            fig.add_trace(go.Scatter(x=x_lines, y=y_lines, mode='lines', line=dict(color='rgba(255,255,255,0.3)', width=1), name='Outline', hoverinfo='skip'))

        add_multi_poly_trace(fig, all_pad_polys, 'rgba(0, 200, 255, 0.2)', f'{side} Resist Opening', 'rgba(0, 200, 255, 0.7)')
        add_multi_poly_trace(fig, all_mm_polys, 'rgba(220, 220, 220, 0.5)', f'{side} Paste Mask Raw/Panel', 'rgba(255, 255, 255, 0.9)')

        debug_polys_all = []
        err_xs, err_ys, err_texts = [], [], []
        
        for r in results_list:
            # ★ 新しい layer_data 構造から該当レイヤーの情報を取得する
            layer_info = r.get('layer_data', {}).get(side, {})
            
            dps = layer_info.get('debug_polys', [])
            if dps:
                debug_polys_all.extend(dps)
                
            pts = layer_info.get('error_pts', [])
            all_errs = r.get('errors', [])
            side_prefix = f"【{side}面】"
            
            # 該当する面のテキストだけを抽出して座標と結びつける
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
                        err_texts.append(f"{side}面エラー (詳細: 画面上のテキスト参照)")

        add_multi_poly_trace(fig, debug_polys_all, 'rgba(255, 0, 255, 0.2)', 'エラー検出領域/禁止帯', 'magenta')

        if err_xs:
            fig.add_trace(go.Scatter(
                x=err_xs, y=err_ys, mode='markers',
                marker=dict(color='red', size=14, symbol='x', line=dict(width=3, color='red')),
                name='メタルマスクエラー', hoverinfo='text', hovertext=err_texts
            ))

        fig.update_layout(title=f"{side} Layer Resist vs Paste Map (Panelized)", xaxis_title="X (mm)", yaxis_title="Y (mm)", yaxis=dict(scaleanchor="x", scaleratio=1), plot_bgcolor='black', paper_bgcolor='black', font=dict(color='white'), height=800, margin=dict(l=0, r=0, t=40, b=0))
        st.plotly_chart(fig, use_container_width=True)

    st.subheader("レジスト開口 ＆ メタルマスク照合ビューワー")
    
    # ★ 改善: カラム(横並び)からタブ(Top/Bottom)に変更
    tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
    
    with tab_top:
        _plot_mask_layer("Top")
        
    with tab_bot:
        _plot_mask_layer("Bottom")

def display_pattern_results(results_list, board):
    st.header("パターンチェック結果")
    if not results_list: return
    _render_rule_results(results_list)

    tab_top, tab_bot = st.tabs(["Top面 マップ", "Bottom面 マップ"])
    for side, tab in zip(["Top", "Bottom"], [tab_top, tab_bot]):
        with tab:
            fig = go.Figure()
            
            # 外形線の描画
            if board.outline_lines:
                x_lines, y_lines = [], []
                for line in board.outline_lines:
                    x, y = line.xy
                    x_lines.extend(list(x) + [None])
                    y_lines.extend(list(y) + [None])
                fig.add_trace(go.Scatter(
                    x=x_lines, y=y_lines, mode='lines', 
                    line=dict(color='rgba(255,255,255,0.4)', width=1), 
                    name='Outline', hoverinfo='skip'
                ))
            
            # パターンの描画
            pt_poly = getattr(board, f"_cached_pt_{side.lower()}", None)
            if pt_poly and not pt_poly.is_empty:
                add_poly_trace(fig, pt_poly, 'rgba(210, 105, 30, 0.5)', f'{side} Pattern', 'rgba(210, 105, 30, 0.8)')

            debug_polys_all = []
            err_xs, err_ys, err_texts = [], [], []
            
            for r in results_list:
                # ★ 新規追加した layer_data から面ごとの情報を取得して描画する
                layer_info = r.get('layer_data', {}).get(side, {})
                
                # デバッグポリゴンの抽出
                dps = layer_info.get('debug_polys', [])
                if dps:
                    debug_polys_all.extend(dps)
                
                # エラー座標とテキストの抽出
                pts = layer_info.get('error_pts', [])
                # errorsは全体のリストなので、sideに合致するテキストだけを抽出する
                all_errs = r.get('errors', [])
                side_prefix = f"【{side}面】"
                
                # エラー座標とテキストは基本1対1で格納されている前提
                # ただしVカットエラーのように座標を出さない(空)設定もあるため調整
                if pts and len(pts) == len([e for e in all_errs if side_prefix in e]):
                    side_errs = [e for e in all_errs if side_prefix in e]
                    for pt, txt in zip(pts, side_errs):
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(txt)
                elif pts:
                    # テキストと座標の数が一致しない場合のフェイルセーフ
                    for pt in pts:
                        err_xs.append(pt[0])
                        err_ys.append(pt[1])
                        err_texts.append(f"{side}面エラー (詳細: 画面上のテキスト参照)")

            # デバッグ領域(ピンク)の描画
            if debug_polys_all:
                add_multi_poly_trace(fig, debug_polys_all, 'rgba(255, 0, 255, 0.4)', '判定領域 (デバッグ用)', 'magenta')

            # エラーマーカー(×)の描画
            if err_xs:
                fig.add_trace(go.Scatter(
                    x=err_xs, y=err_ys, mode='markers', 
                    marker=dict(color='red', size=14, symbol='x', line=dict(width=3, color='red')), 
                    name='パターンエラー', hoverinfo='text', hovertext=err_texts
                ))

            fig.update_layout(
                title=f"{side} Pattern Map & Error Viewer", 
                xaxis_title="X (mm)", yaxis_title="Y (mm)", 
                yaxis=dict(scaleanchor="x", scaleratio=1), 
                plot_bgcolor='black', paper_bgcolor='black', 
                font=dict(color='white'), height=800, 
                margin=dict(l=0, r=0, t=30, b=0)
            )
            st.plotly_chart(fig, use_container_width=True)