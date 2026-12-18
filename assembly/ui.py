"""
assembly/ui.py
==============
履歴画面「実装図作成」タブの Streamlit UI・Plotlyプレビュー・部品リスト表示モジュール
"""

import re
import math
import streamlit as st
import pandas as pd
import plotly.graph_objects as go

from config import SESSION_CACHE_MAX_ASSY_DXF
from ui_components import (
    UNIFIED_MAP_HEIGHT,
    lru_cache_get,
    lru_cache_set,
)
from history_manager import group_jobs_by_board, format_job_rev_label
from assembly.diff_bom import PART_LIST_COLUMNS
from assembly.builder import build_assembly_drawing_bundle


_PREVIEW_LEGEND_LAYOUT = dict(
    orientation="h",
    yanchor="bottom",
    y=1.02,
    xanchor="left",
    x=0,
    font=dict(size=11, color="black"),
    bgcolor="rgba(255,255,255,0)",
)


def _build_preview_figure(v_dict: dict, side_title: str, include_refdes: bool, has_diff: bool) -> go.Figure:
    fig = go.Figure()

    def _add_paths_trace(paths, color, width_px, name):
        xs, ys = [], []
        for path in paths:
            for px_i, py_i in path:
                xs.append(px_i)
                ys.append(py_i)
            xs.append(None)
            ys.append(None)
        if xs:
            fig.add_trace(
                go.Scatter(
                    x=xs,
                    y=ys,
                    mode="lines",
                    line=dict(color=color, width=width_px),
                    name=name,
                    hoverinfo="name",
                )
            )

    def _prims_to_paths(prims_list):
        paths = []
        for pr in prims_list:
            if pr["type"] == "POLY":
                paths.append(pr["pts"])
            elif pr["type"] == "CIRCLE":
                cx, cy, r = pr["cx"], pr["cy"], pr["r"]
                paths.append([
                    (cx + r * math.cos(2.0 * math.pi * i / 28), cy + r * math.sin(2.0 * math.pi * i / 28))
                    for i in range(29)
                ])
        return paths

    _add_paths_trace(v_dict["board_outline_same"], "rgba(0, 0, 0, 1.0)", 1.5, "基板外形 (黒)")
    _add_paths_trace(v_dict["pad_same"], "rgba(0, 0, 0, 0.85)", 1.0, "部品パッド (黒)")
    _add_paths_trace(v_dict["silk_same"], "rgba(0, 0, 0, 0.85)", 1.0, "シルク中心線 (黒)")
    _add_paths_trace(_prims_to_paths(v_dict["comp_same"]), "rgba(0, 0, 0, 1.0)", 1.4, "実装部品外形 (黒)")

    if has_diff:
        _add_paths_trace(v_dict["board_outline_diff"], "rgba(0, 90, 255, 1.0)", 2.0, "【更新】基板外形 (青)")
        _add_paths_trace(v_dict["pad_diff"], "rgba(0, 90, 255, 0.95)", 1.6, "【更新】部品パッド (青)")
        _add_paths_trace(v_dict["silk_diff"], "rgba(0, 90, 255, 0.95)", 1.5, "【更新】シルク中心線 (青)")
        _add_paths_trace(_prims_to_paths(v_dict["comp_diff"]), "rgba(0, 90, 255, 1.0)", 2.0, "【更新】実装部品外形 (青)")

    if include_refdes:
        if v_dict["refdes_same"]:
            fig.add_trace(
                go.Scatter(
                    x=[r["x"] for r in v_dict["refdes_same"]],
                    y=[r["y"] for r in v_dict["refdes_same"]],
                    mode="text",
                    text=[r["text"] for r in v_dict["refdes_same"]],
                    textfont=dict(color="black", size=10),
                    name="部品番号 (黒)",
                )
            )
        if has_diff and v_dict["refdes_diff"]:
            fig.add_trace(
                go.Scatter(
                    x=[r["x"] for r in v_dict["refdes_diff"]],
                    y=[r["y"] for r in v_dict["refdes_diff"]],
                    mode="text",
                    text=[r["text"] for r in v_dict["refdes_diff"]],
                    textfont=dict(color="rgb(0, 90, 255)", size=11),
                    name="【更新】部品番号 (青)",
                )
            )

    fig.update_layout(
        title=dict(text=side_title, font=dict(size=14, color="black")),
        xaxis=dict(title="X (mm)", gridcolor="rgba(0,0,0,0.08)", zerolinecolor="rgba(0,0,0,0.15)"),
        yaxis=dict(
            title="Y (mm)",
            scaleanchor="x",
            scaleratio=1,
            gridcolor="rgba(0,0,0,0.08)",
            zerolinecolor="rgba(0,0,0,0.15)",
        ),
        plot_bgcolor="white",
        paper_bgcolor="white",
        font=dict(color="black"),
        height=UNIFIED_MAP_HEIGHT,
        margin=dict(l=0, r=0, t=60, b=0),
        dragmode="pan",
        legend=_PREVIEW_LEGEND_LAYOUT,
    )
    return fig


def _render_part_list_section(bundle: dict, current_job_id: str, before_jid_arg):
    """実装図プレビューの下に表示する部品リスト（指定12列・未実装含む・コピー対応）"""
    st.markdown("---")
    st.subheader("部品リスト")

    part_rows = bundle.get("part_rows") or []
    if not part_rows:
        st.info("対象子基板内に部品が見つかりませんでした。")
        return

    has_diff = bundle.get("has_diff", False)
    updated_refs = bundle.get("updated_refs") or set()
    diff_cells_by_ref = bundle.get("diff_cells_by_ref") or {}

    only_changed = False
    use_color_style = True
    if has_diff:
        c_info, c_chk1, c_chk2 = st.columns([2.6, 1.2, 1.2])
        with c_info:
            st.caption("比較基板から変化があった項目は水色文字で表示（未実装部品含む）。Excelへコピーする際は色分けをOFFにするとそのままコピーできます。")
        with c_chk1:
            use_color_style = st.checkbox(
                "変化箇所の色分け表示",
                value=True,
                key=f"assy_part_color_{current_job_id}_{before_jid_arg}",
            )
        with c_chk2:
            only_changed = st.checkbox(
                "変化があった部品のみ表示",
                value=False,
                key=f"assy_part_only_diff_{current_job_id}_{before_jid_arg}",
            )
    else:
        st.caption(f"全 {len(part_rows)} 点（未実装部品含む）")

    display_rows = (
        [r for r in part_rows if r["RefDes"] in updated_refs]
        if (has_diff and only_changed)
        else part_rows
    )

    if not display_rows:
        st.info("比較基板から変化があった部品はありません。")
        return

    df_parts = pd.DataFrame(display_rows, columns=PART_LIST_COLUMNS).fillna("")

    if has_diff and use_color_style:
        def _highlight_changed_cells(data: pd.DataFrame) -> pd.DataFrame:
            styles = pd.DataFrame("", index=data.index, columns=data.columns)
            for idx, row in data.iterrows():
                ref = row["RefDes"]
                ch_cols = diff_cells_by_ref.get(ref, set())
                for col in ch_cols:
                    if col in styles.columns:
                        styles.at[idx, col] = "color: #38BDF8; font-weight: 600;"
            return styles

        styled_df = df_parts.style.apply(_highlight_changed_cells, axis=None).format(
            {"X": "{:.3f}", "Y": "{:.3f}", "Ori": "{:.1f}"}
        )
        st.dataframe(styled_df, use_container_width=True, hide_index=True)
    else:
        st.dataframe(
            df_parts,
            use_container_width=True,
            hide_index=True,
            column_config={
                "X": st.column_config.NumberColumn(format="%.3f"),
                "Y": st.column_config.NumberColumn(format="%.3f"),
                "Ori": st.column_config.NumberColumn(format="%.1f"),
            },
        )


def display_assembly_dxf_tab(hm, current_job_id: str, current_structured: dict):
    st.subheader("実装指示図（子基板 DXF）作成・ダウンロード")
    st.caption(
        "ASC内の部品外形（Layer 1）・部品パッド形状と、外形・シルクガーバー（線幅なし中心線）から子基板1枚分のDXFを生成します。"
        "比較元バージョンを選択すると、過去のデータは描画せず、最新データのうち前回から更新された箇所"
        "（位置・角度・デカール・実装/未実装・Value/PART CODE/MAKER/REMARK等の属性変更）に関連する外形・パッド・シルクを青色（ACI 5）で出力します。"
    )

    meta = (current_structured or {}).get("job_meta", {})
    cur_board_code = str(meta.get("board_code") or "").strip()
    cur_revision = str(meta.get("revision") or "").strip()
    cur_created_at = str(meta.get("created_at") or "")
    parent_jid = str(meta.get("parent_job_id") or "").strip()

    all_jobs = hm.list_jobs(limit=None, include_review_counts=False)
    board_codes, grouped = group_jobs_by_board(all_jobs, exclude_job_id=current_job_id)
    if cur_board_code in board_codes:
        board_codes.remove(cur_board_code)
        board_codes.insert(0, cur_board_code)

    # デフォルト選択：同一プロジェクトでRev違い（過去版）がある場合のみ自動選択、それ以外は「差分強調なし」
    default_board = "NONE"
    default_job_id = None
    same_proj_jobs = grouped.get(cur_board_code, [])
    same_proj_diff_rev = [
        j for j in same_proj_jobs
        if str(j.get("revision") or "").strip() != cur_revision
    ]
    same_proj_diff_ids = {j["job_id"] for j in same_proj_diff_rev}

    if parent_jid and parent_jid in same_proj_diff_ids:
        default_board = cur_board_code
        default_job_id = parent_jid
    elif same_proj_diff_rev:
        older_diff_revs = [
            j for j in same_proj_diff_rev
            if not cur_created_at or str(j.get("created_at") or "") <= cur_created_at
        ]
        if older_diff_revs:
            latest_prev = max(older_diff_revs, key=lambda j: str(j.get("created_at") or ""))
            default_board = cur_board_code
            default_job_id = latest_prev["job_id"]

    board_opts = ["NONE"] + board_codes
    opt_c1, opt_c2, opt_c3, opt_c4, opt_c5 = st.columns([1.8, 1.6, 1.15, 1.15, 1.2])
    with opt_c1:
        sel_diff_board = st.selectbox(
            "前回比較元 機種（更新箇所を青色で出力）",
            options=board_opts,
            index=board_opts.index(default_board) if default_board in board_opts else 0,
            format_func=lambda c: (
                "差分強調なし（すべて黒色）"
                if c == "NONE"
                else (
                    f"{c} (自機種 / 全{len(grouped[c])}版)"
                    if c == cur_board_code
                    else f"{c} (全{len(grouped[c])}版)"
                )
            ),
            key=f"assy_diff_board_{current_job_id}",
        )
    with opt_c2:
        if sel_diff_board == "NONE" or sel_diff_board not in grouped:
            st.selectbox(
                "比較元 バージョン",
                options=["-"],
                index=0,
                disabled=True,
                key=f"assy_diff_ver_none_{current_job_id}",
            )
            selected_before_jid = "NONE"
        else:
            ver_jobs = grouped[sel_diff_board]
            ver_ids = [j["job_id"] for j in ver_jobs]
            ver_map = {j["job_id"]: j for j in ver_jobs}
            def_v_idx = (
                ver_ids.index(default_job_id)
                if (sel_diff_board == default_board and default_job_id in ver_ids)
                else 0
            )
            selected_before_jid = st.selectbox(
                "比較元 バージョン",
                options=ver_ids,
                index=def_v_idx,
                format_func=lambda jid: format_job_rev_label(ver_map[jid]),
                key=f"assy_diff_ver_{current_job_id}_{sel_diff_board}",
            )
    with opt_c3:
        st.write("")
        mirror_bottom = st.checkbox(
            "裏面を裏面視（左右反転）",
            value=True,
            key=f"assy_mirror_{current_job_id}",
        )
    with opt_c4:
        st.write("")
        include_refdes = st.checkbox(
            "ASC部品番号テキスト追加",
            value=False,
            key=f"assy_refdes_{current_job_id}",
        )
    with opt_c5:
        st.write("")
        gen_clicked = st.button(
            "実装図（DXF）を生成する",
            type="primary",
            use_container_width=True,
            key=f"assy_gen_btn_{current_job_id}",
        )

    before_jid_arg = None if selected_before_jid == "NONE" else selected_before_jid

    cache_key = ("v7_arc_botfix", current_job_id, before_jid_arg, mirror_bottom, include_refdes)

    if gen_clicked:
        with st.spinner("子基板の切り出し・前回バージョンとの属性/図形差分抽出・DXF生成を実行中..."):
            try:
                generated_bundle = build_assembly_drawing_bundle(
                    hm,
                    current_job_id,
                    current_structured,
                    mirror_bottom=mirror_bottom,
                    include_refdes=include_refdes,
                    before_job_id=before_jid_arg,
                )
                lru_cache_set("_assy_dxf_cache", cache_key, generated_bundle, SESSION_CACHE_MAX_ASSY_DXF)
                lru_cache_set("_assy_dxf_last_key", current_job_id, cache_key, SESSION_CACHE_MAX_ASSY_DXF * 2)
            except Exception as exc:
                st.error(f"✖ 実装図の生成中にエラーが発生しました: {exc}")
                return

    bundle = lru_cache_get("_assy_dxf_cache", cache_key)
    is_stale = False
    if bundle is None:
        last_key = lru_cache_get("_assy_dxf_last_key", current_job_id)
        if last_key is not None:
            bundle = lru_cache_get("_assy_dxf_cache", last_key)
            if bundle is not None:
                is_stale = True

    if not bundle:
        st.info("必要な時に上の **「実装図（DXF）を生成する」** をクリックすると、プレビュー・DXFダウンロードボタン・部品リストが表示されます。")
        return

    if is_stale:
        st.warning("設定が変更されています。最新の条件を反映するには **「実装図（DXF）を生成する」** をクリックしてください。")

    b_code = re.sub(r'[\\/:*?"<>|]', "_", str(meta.get("board_code") or "board"))
    rev_str = re.sub(r'[\\/:*?"<>|]', "_", str(meta.get("revision") or "Rev1"))
    bot_suffix = "Bottom_Mirror" if mirror_bottom else "Bottom_Through"

    diff_msg = ""
    if bundle["has_diff"]:
        diff_msg = f" ｜ 前回比更新部品: **🔵 {bundle['updated_comp_count']} 点**（変更箇所は青色・部品リスト水色文字表示）"

    st.success(
        f"🟢 実装図を生成しました ｜ 子基板サイズ: **{bundle['width']:.2f} × {bundle['height']:.2f} mm** ｜ "
        f"実装部品: **{bundle['n_mounted']} 点** / 未実装(OPEN): **{bundle['n_open']} 点**{diff_msg}"
    )

    dl1, dl2, dl3 = st.columns(3)
    with dl1:
        st.download_button(
            "Top面 実装図 (.dxf)",
            data=bundle["dxf_top_bytes"],
            file_name=f"{b_code}_{rev_str}_Assembly_Top.dxf",
            mime="application/dxf",
            type="primary",
            use_container_width=True,
            key=f"dl_dxf_top_{current_job_id}",
        )
    with dl2:
        st.download_button(
            f"Bottom面 実装図 [{'裏面視' if mirror_bottom else '透過図'}] (.dxf)",
            data=bundle["dxf_bot_bytes"],
            file_name=f"{b_code}_{rev_str}_Assembly_{bot_suffix}.dxf",
            mime="application/dxf",
            type="primary",
            use_container_width=True,
            key=f"dl_dxf_bot_{current_job_id}",
        )
    with dl3:
        st.download_button(
            "表裏横並び 統合実装図 (.dxf)",
            data=bundle["dxf_both_bytes"],
            file_name=f"{b_code}_{rev_str}_Assembly_Top_Bottom.dxf",
            mime="application/dxf",
            use_container_width=True,
            key=f"dl_dxf_both_{current_job_id}",
        )

    pv_top, pv_bot = st.tabs([
        "Top面 プレビュー（表面視）",
        f"Bottom面 プレビュー（{'裏面視・左右反転' if mirror_bottom else '表面からの透過図'}）",
    ])

    with pv_top:
        fig_t = _build_preview_figure(
            bundle["views"]["Top"], "Top面 実装指示図プレビュー", include_refdes, bundle["has_diff"]
        )
        st.plotly_chart(
            fig_t,
            use_container_width=True,
            config={"scrollZoom": True, "displaylogo": False},
            key=f"assy_pv_top_{current_job_id}_{before_jid_arg}_{int(include_refdes)}",
        )

    with pv_bot:
        bot_label = (
            "Bottom面 実装指示図プレビュー（裏面視・左右反転）"
            if mirror_bottom else "Bottom面 実装指示図プレビュー（透過図）"
        )
        fig_b = _build_preview_figure(
            bundle["views"]["Bottom"], bot_label, include_refdes, bundle["has_diff"]
        )
        st.plotly_chart(
            fig_b,
            use_container_width=True,
            config={"scrollZoom": True, "displaylogo": False},
            key=f"assy_pv_bot_{current_job_id}_{before_jid_arg}_{int(mirror_bottom)}_{int(include_refdes)}",
        )

    _render_part_list_section(bundle, current_job_id, before_jid_arg)
