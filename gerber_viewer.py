"""
gerber_viewer.py
================
検査ページ用「レイヤー別ガーバービューワー」（2ペイン統一レイアウト）および
履歴ページ用「バージョン間ガーバーオーバーレイ差分比較」モジュール
"""

import io
import re
import json
import gzip
from pathlib import Path
import streamlit as st
import plotly.graph_objects as go
from shapely.geometry import Polygon, Point, MultiPolygon
from shapely.affinity import translate

from data_parser import parse_gerber_to_polygons
from history_manager import (
    UNIFIED_MAP_HEIGHT,
    UNIFIED_PANE_RATIO,
    group_jobs_by_board,
    format_job_rev_label,
)


_COMMON_LEGEND_LAYOUT = dict(
    orientation="h",
    yanchor="bottom",
    y=1.02,
    xanchor="left",
    x=0,
    font=dict(size=11),
    bgcolor="rgba(0,0,0,0)",
)

# レイヤー定義: (slot_key, 表示名, 塗りつぶし色, 線色, 既存boardキャッシュ属性名)
LAYER_DEFS = [
    ("outline",     "外形 (Outline)",      "rgba(255, 255, 255, 0.05)", "rgba(255, 255, 255, 0.85)", None),
    ("top_pattern", "Top パターン",         "rgba(220, 90, 40, 0.45)",   "rgba(240, 120, 60, 0.85)",  "_cached_pt_top"),
    ("bot_pattern", "Bottom パターン",      "rgba(40, 130, 240, 0.45)",  "rgba(80, 165, 255, 0.85)",  "_cached_pt_bottom"),
    ("top_mask",    "Top レジスト",         "rgba(0, 170, 0, 0.35)",     "rgba(0, 220, 0, 0.75)",     "_cached_mask_top"),
    ("bot_mask",    "Bottom レジスト",      "rgba(0, 140, 110, 0.35)",   "rgba(0, 200, 160, 0.75)",   "_cached_mask_bottom"),
    ("top_silk",    "Top シルク",           "rgba(230, 230, 230, 0.45)", "rgba(255, 255, 255, 0.85)", "_cached_silk_top"),
    ("bot_silk",    "Bottom シルク",        "rgba(240, 220, 100, 0.45)", "rgba(255, 235, 130, 0.85)", "_cached_silk_bottom"),
    ("top_mm",      "Top メタルマスク",     "rgba(0, 210, 255, 0.35)",   "rgba(0, 230, 255, 0.85)",   None),
    ("bot_mm",      "Bottom メタルマスク",  "rgba(160, 120, 255, 0.35)", "rgba(190, 160, 255, 0.85)", None),
    ("drill",       "ドリル (.drl)",        "rgba(255, 60, 200, 0.55)",  "rgba(255, 120, 230, 0.95)", None),
]

INNER_LAYER_COLORS = [
    ("rgba(255, 190, 0, 0.40)",   "rgba(255, 210, 50, 0.85)"),
    ("rgba(180, 80, 255, 0.40)",  "rgba(200, 120, 255, 0.85)"),
    ("rgba(0, 220, 180, 0.40)",   "rgba(60, 240, 200, 0.85)"),
    ("rgba(255, 100, 140, 0.40)", "rgba(255, 140, 170, 0.85)"),
]


class _SafeBytesFile(io.BytesIO):
    """パーサーによるファイルポインタ移動の影響を受けない独立BytesIOラッパー"""
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def _clone_upload_file(file_obj):
    if file_obj is None:
        return None
    data = None
    try:
        if hasattr(file_obj, "getvalue"):
            data = file_obj.getvalue()
        elif hasattr(file_obj, "read"):
            if hasattr(file_obj, "seek"):
                file_obj.seek(0)
            data = file_obj.read()
            if hasattr(file_obj, "seek"):
                file_obj.seek(0)
    except Exception:
        return None

    if not data:
        return None
    if isinstance(data, str):
        data = data.encode("utf-8", errors="ignore")
    return _SafeBytesFile(bytes(data), getattr(file_obj, "name", "layer.gbr"))


def _iter_flat_polygons(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom] if geom.is_valid and geom.area > 0 else []
    if hasattr(geom, "geoms"):
        out = []
        for g in geom.geoms:
            out.extend(_iter_flat_polygons(g))
        return out
    return []


def _geom_to_xy_arrays(geom, tolerance: float = 0.02):
    if geom is None or geom.is_empty:
        return [], []
    simplified = geom.simplify(tolerance, preserve_topology=False)
    polys = _iter_flat_polygons(simplified)
    x_all, y_all = [], []
    for p in polys:
        x, y = p.exterior.xy
        x_all.extend(list(x))
        x_all.append(None)
        y_all.extend(list(y))
        y_all.append(None)
        for interior in p.interiors:
            ix, iy = interior.xy
            x_all.extend(list(ix))
            x_all.append(None)
            y_all.extend(list(iy))
            y_all.append(None)
    return x_all, y_all


def _add_xy_trace(fig, x_all, y_all, fillcolor, line_color, name, showlegend=True):
    if x_all and y_all:
        fig.add_trace(
            go.Scatter(
                x=x_all,
                y=y_all,
                fill="toself",
                fillcolor=fillcolor,
                mode="lines",
                line=dict(color=line_color, width=1),
                name=name,
                showlegend=showlegend,
                hoverinfo="name",
            )
        )


def parse_drill_to_polygons(file_obj):
    safe_f = _clone_upload_file(file_obj)
    if safe_f is None:
        return Polygon()

    text = safe_f.getvalue().decode("utf-8", errors="ignore")
    unit_scale = 1.0
    divisor = 1000.0
    tools = {}
    cur_tool = None
    cur_x = 0.0
    cur_y = 0.0
    holes = []

    def _parse_coord(val_str: str) -> float:
        if "." in val_str:
            return float(val_str) * unit_scale
        return (float(val_str) / divisor) * unit_scale

    for raw_line in text.splitlines():
        line = raw_line.strip().upper()
        if not line or line.startswith(";"):
            continue
        if "INCH" in line:
            unit_scale = 25.4
            divisor = 10000.0
            continue
        if "METRIC" in line:
            unit_scale = 1.0
            divisor = 1000.0
            continue

        m_tdef = re.match(r"^T(\d+)[^C]*C([\d.]+)", line)
        if m_tdef:
            t_num = int(m_tdef.group(1))
            diam = float(m_tdef.group(2)) * unit_scale
            tools[t_num] = max(diam, 0.1)
            continue

        m_tsel = re.match(r"^T(\d+)$", line)
        if m_tsel:
            cur_tool = int(m_tsel.group(1))
            continue

        if ("X" in line or "Y" in line) and not line.startswith(("G", "M", "%")):
            mx = re.search(r"X([+-]?[\d.]+)", line)
            my = re.search(r"Y([+-]?[\d.]+)", line)
            if mx:
                cur_x = _parse_coord(mx.group(1))
            if my:
                cur_y = _parse_coord(my.group(1))
            diam = tools.get(cur_tool, 0.6)
            holes.append(Point(cur_x, cur_y).buffer(diam / 2.0, resolution=8))

    if not holes:
        return Polygon()
    return MultiPolygon(holes)


def _get_layer_polygon_from_file(file_obj, slot_key: str, offset_x: float, offset_y: float):
    safe_f = _clone_upload_file(file_obj)
    if safe_f is None:
        return Polygon()
    if slot_key == "drill":
        poly = parse_drill_to_polygons(safe_f)
    else:
        poly = parse_gerber_to_polygons(safe_f)
    if poly is None or poly.is_empty:
        return Polygon()
    if offset_x != 0.0 or offset_y != 0.0:
        poly = translate(poly, xoff=offset_x, yoff=offset_y)
    return poly


def _build_available_layer_entries(files_snapshot: dict):
    entries = []
    for slot_key, label, fill_c, line_c, cache_attr in LAYER_DEFS:
        if files_snapshot.get(slot_key) is not None:
            entries.append((slot_key, label, fill_c, line_c, cache_attr))

    inner_keys = sorted(
        k for k in files_snapshot.keys()
        if k.startswith("inner_pt") and files_snapshot.get(k) is not None
    )
    for idx, ik in enumerate(inner_keys):
        fill_c, line_c = INNER_LAYER_COLORS[idx % len(INNER_LAYER_COLORS)]
        layer_num = ik.replace("inner_pt", "")
        entries.append((ik, f"内層パターン (pt{layer_num})", fill_c, line_c, None))
    return entries


# =========================================================
# ディスク＋メモリ 2段階キャッシュヘルパー
# =========================================================
def _get_disk_cache_path(hm, jid: str, sk: str, ox: float, oy: float) -> Path:
    base_dir = Path(getattr(hm, "base_dir", "data_store"))
    safe_sk = re.sub(r"[^a-zA-Z0-9_.-]", "_", sk)
    cache_dir = base_dir / "jobs" / jid / "gerber_xy_cache"
    return cache_dir / f"{safe_sk}_{ox:.2f}_{oy:.2f}.json.gz"


def _resolve_job_offsets(hm, jid: str, raw_params: dict, fallback_structured: dict = None):
    params = {}
    if fallback_structured and fallback_structured.get("job_meta", {}).get("job_id") == jid:
        params.update(fallback_structured.get("job_meta", {}).get("params") or {})
    else:
        st_data = hm.load_structured_data(jid)
        if st_data:
            params.update(st_data.get("job_meta", {}).get("params") or {})
    if raw_params:
        params.update(raw_params)
    ox = float(params.get("offset_x", 0.0))
    oy = float(params.get("offset_y", 0.0))
    return ox, oy


def _get_or_build_job_layer_xy(
    hm,
    jid: str,
    files_dict: dict,
    ox: float,
    oy: float,
    sk: str,
    tolerance: float = 0.025,
):
    if "_diff_xy_cache" not in st.session_state:
        st.session_state["_diff_xy_cache"] = {}
    xy_cache = st.session_state["_diff_xy_cache"]

    mem_key = (jid, sk, round(ox, 2), round(oy, 2))
    if mem_key in xy_cache:
        return xy_cache[mem_key]

    if files_dict.get(sk) is None:
        xy_cache[mem_key] = ([], [])
        return [], []

    disk_path = _get_disk_cache_path(hm, jid, sk, ox, oy)
    if disk_path.exists():
        try:
            with gzip.open(disk_path, "rt", encoding="utf-8") as f:
                payload = json.load(f)
            res = (payload.get("x", []), payload.get("y", []))
            if res[0] and res[1]:
                xy_cache[mem_key] = res
                return res
        except Exception:
            pass

    poly = _get_layer_polygon_from_file(files_dict.get(sk), sk, ox, oy)
    x_all, y_all = _geom_to_xy_arrays(poly, tolerance=tolerance)
    xy_cache[mem_key] = (x_all, y_all)

    if x_all and y_all:
        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(disk_path, "wt", encoding="utf-8") as f:
                json.dump({"x": x_all, "y": y_all}, f)
        except Exception:
            pass

    return x_all, y_all


# =========================================================
# 1. 検査ページ用：レイヤー切替ガーバービューワー（2ペイン統一レイアウト）
# =========================================================
def display_gerber_viewer(board, files_snapshot: dict):
    entries = _build_available_layer_entries(files_snapshot or {})
    if not entries:
        st.info("表示可能なガーバー・ドリルデータがありません。")
        return

    avail_keys = [e[0] for e in entries]

    for sk in avail_keys:
        cb_key = f"gv_chk_{sk}"
        if cb_key not in st.session_state:
            st.session_state[cb_key] = sk in ("outline", "top_pattern", "top_silk")

    col_map, col_panel = st.columns(UNIFIED_PANE_RATIO)

    with col_panel:
        st.markdown("**表示レイヤー切替**")
        p1, p2 = st.columns(2)
        with p1:
            if st.button("Top面一式", use_container_width=True, key="gv_preset_top"):
                for sk in avail_keys:
                    st.session_state[f"gv_chk_{sk}"] = sk in (
                        "outline", "top_pattern", "top_mask", "top_silk", "top_mm", "drill"
                    )
                st.rerun()
        with p2:
            if st.button("Bottom面一式", use_container_width=True, key="gv_preset_bot"):
                for sk in avail_keys:
                    st.session_state[f"gv_chk_{sk}"] = sk in (
                        "outline", "bot_pattern", "bot_mask", "bot_silk", "bot_mm", "drill"
                    )
                st.rerun()

        p3, p4 = st.columns(2)
        with p3:
            if st.button("全層ON", use_container_width=True, key="gv_preset_all"):
                for sk in avail_keys:
                    st.session_state[f"gv_chk_{sk}"] = True
                st.rerun()
        with p4:
            if st.button("全解除", use_container_width=True, key="gv_preset_none"):
                for sk in avail_keys:
                    st.session_state[f"gv_chk_{sk}"] = False
                st.rerun()

        selected_entries = []
        with st.container(height=UNIFIED_MAP_HEIGHT - 125, border=True):
            for entry in entries:
                sk, label, fill_c, line_c, cache_attr = entry
                if st.checkbox(label, key=f"gv_chk_{sk}"):
                    selected_entries.append(entry)

    with col_map:
        if not selected_entries:
            st.info("右側のパネルから表示する層にチェックを入れてください。")
            return

        fig = go.Figure()
        status_slot = st.empty()

        for sk, label, fill_c, line_c, cache_attr in selected_entries:
            if sk == "outline" and getattr(board, "outline_lines", None):
                x_lines, y_lines = [], []
                for line in board.outline_lines:
                    x, y = line.xy
                    x_lines.extend(list(x))
                    x_lines.append(None)
                    y_lines.extend(list(y))
                    y_lines.append(None)
                fig.add_trace(
                    go.Scatter(
                        x=x_lines,
                        y=y_lines,
                        mode="lines",
                        line=dict(color="rgba(255,255,255,0.85)", width=1.2),
                        name=label,
                        hoverinfo="skip",
                    )
                )
                continue

            xy_cache_attr = f"_gv_xy_cached_{sk}"
            if hasattr(board, xy_cache_attr):
                x_all, y_all = getattr(board, xy_cache_attr)
            else:
                if cache_attr and hasattr(board, cache_attr):
                    poly = getattr(board, cache_attr)
                else:
                    status_slot.caption(f"{label} を読み込み中...")
                    poly = _get_layer_polygon_from_file(
                        files_snapshot.get(sk),
                        sk,
                        offset_x=getattr(board, "offset_x", 0.0),
                        offset_y=getattr(board, "offset_y", 0.0),
                    )
                x_all, y_all = _geom_to_xy_arrays(poly, tolerance=0.02)
                setattr(board, xy_cache_attr, (x_all, y_all))

            _add_xy_trace(fig, x_all, y_all, fill_c, line_c, label)

        status_slot.empty()

        fig.update_layout(
            xaxis_title="X (mm)",
            yaxis_title="Y (mm)",
            yaxis=dict(scaleanchor="x", scaleratio=1),
            plot_bgcolor="black",
            paper_bgcolor="black",
            font=dict(color="white"),
            height=UNIFIED_MAP_HEIGHT,
            margin=dict(l=0, r=0, t=55, b=0),
            dragmode="pan",
            legend=_COMMON_LEGEND_LAYOUT,
        )
        st.plotly_chart(
            fig,
            use_container_width=True,
            config={"scrollZoom": True, "displaylogo": False},
            key="gerber_viewer_main_chart",
        )


# =========================================================
# 2. 履歴ページ用：前回ガーバーとのオーバーレイ差分比較
# =========================================================
def display_gerber_overlay_diff(hm, current_job_id: str, current_structured: dict):
    st.subheader("ガーバー オーバーレイ差分比較")

    meta = current_structured.get("job_meta", {})
    cur_board_code = str(meta.get("board_code") or "").strip()
    cur_created_at = str(meta.get("created_at") or "")
    parent_jid = str(meta.get("parent_job_id") or "").strip()

    all_jobs = hm.list_jobs(limit=1000)
    board_codes, grouped = group_jobs_by_board(all_jobs, exclude_job_id=current_job_id)

    if not board_codes:
        st.info("比較対象となる他の検査履歴がありません。修正版を再検査して保存すると差分比較できます。")
        return

    if cur_board_code in board_codes:
        board_codes.remove(cur_board_code)
        board_codes.insert(0, cur_board_code)

    job_by_id = {j["job_id"]: j for jlist in grouped.values() for j in jlist}

    # デフォルト選択：parent_job_id（改訂元/流用元）→ 自機種の過去最新Rev → 先頭機種最新
    default_board = board_codes[0]
    default_job_id = grouped[default_board][0]["job_id"]
    if parent_jid and parent_jid in job_by_id:
        p_job = job_by_id[parent_jid]
        default_board = str(p_job.get("board_code") or "").strip() or "UNKNOWN"
        default_job_id = parent_jid
    elif cur_board_code in grouped:
        same_jobs = grouped[cur_board_code]
        older = [j for j in same_jobs if not cur_created_at or str(j.get("created_at") or "") <= cur_created_at]
        target = older[0] if older else same_jobs[0]
        default_board = cur_board_code
        default_job_id = target["job_id"]

    c_sel1, c_sel2, c_sel3, c_sel4, c_sel5 = st.columns([1.6, 1.5, 1.2, 0.85, 1.15])
    with c_sel1:
        before_board = st.selectbox(
            "比較元 機種（Before：赤色）",
            options=board_codes,
            index=board_codes.index(default_board) if default_board in board_codes else 0,
            format_func=lambda c: (
                f"{c} (自機種 / 全{len(grouped[c])}版)"
                if c == cur_board_code
                else f"{c} (全{len(grouped[c])}版)"
            ),
            key=f"diff_before_board_{current_job_id}",
        )

    ver_jobs = grouped[before_board]
    ver_ids = [j["job_id"] for j in ver_jobs]
    ver_map = {j["job_id"]: j for j in ver_jobs}
    def_ver_idx = ver_ids.index(default_job_id) if (before_board == default_board and default_job_id in ver_ids) else 0

    with c_sel2:
        before_job_id = st.selectbox(
            "比較元 バージョン",
            options=ver_ids,
            index=def_ver_idx,
            format_func=lambda jid: format_job_rev_label(ver_map[jid]),
            key=f"diff_before_ver_{current_job_id}_{before_board}",
        )

    if "_diff_zip_cache" not in st.session_state:
        st.session_state["_diff_zip_cache"] = {}
    zip_cache = st.session_state["_diff_zip_cache"]

    def _load_job_raw(jid: str):
        if jid not in zip_cache or not zip_cache[jid][0]:
            loaded = hm.load_raw_files_as_upload_mocks(jid)
            zip_cache[jid] = loaded if loaded else ({}, {})
        return zip_cache[jid]

    after_files, after_raw_params = _load_job_raw(current_job_id)
    before_files, before_raw_params = _load_job_raw(before_job_id)

    after_ox, after_oy = _resolve_job_offsets(hm, current_job_id, after_raw_params, current_structured)
    before_ox, before_oy = _resolve_job_offsets(hm, before_job_id, before_raw_params, None)

    all_slot_keys = {k for k, v in after_files.items() if v is not None} | {
        k for k, v in before_files.items() if v is not None
    }
    layer_options = []
    for sk, label, _, _, _ in LAYER_DEFS:
        if sk in all_slot_keys:
            layer_options.append((sk, label))
    for ik in sorted(k for k in all_slot_keys if k.startswith("inner_pt")):
        layer_options.append((ik, f"内層パターン ({ik.replace('inner_', '')})"))

    if not layer_options:
        st.warning("保存済みZIP内に比較可能なガーバーデータが見つかりませんでした。")
        return

    opt_keys = [o[0] for o in layer_options]
    opt_labels = {o[0]: o[1] for o in layer_options}
    default_layer_idx = opt_keys.index("top_pattern") if "top_pattern" in opt_keys else 0

    with c_sel3:
        selected_layer = st.selectbox(
            "比較する層",
            options=opt_keys,
            index=default_layer_idx,
            format_func=lambda k: opt_labels[k],
            key=f"diff_layer_sel_{current_job_id}",
        )
    with c_sel4:
        st.write("")
        show_outline = st.checkbox("外形線を表示", value=True, key=f"diff_show_ol_{current_job_id}")

    status_box = st.empty()

    with c_sel5:
        st.write("")
        if st.button(
            "全層を一括事前読込",
            use_container_width=True,
            key=f"diff_preload_{current_job_id}_{before_job_id}",
        ):
            for idx_k, sk_item in enumerate(opt_keys, start=1):
                status_box.caption(f"キャッシュ作成中 ({idx_k}/{len(opt_keys)}): {opt_labels[sk_item]}")
                _get_or_build_job_layer_xy(hm, before_job_id, before_files, before_ox, before_oy, sk_item)
                _get_or_build_job_layer_xy(hm, current_job_id, after_files, after_ox, after_oy, sk_item)
            status_box.empty()
            st.toast("全層のディスクキャッシュを作成しました。再起動後も即座に切り替わります。")

    before_job_info = ver_map.get(before_job_id, {})
    before_rev = before_job_info.get("revision", "Before")
    after_rev = meta.get("revision", "After")

    st.caption(
        f"🔴 **Before**: `{before_board} ({before_rev})` ｜ "
        f"🔵 **After (現在表示中)**: `{cur_board_code} ({after_rev})` ｜ "
        "重なった箇所は色が混ざり、追加・削除・移動した箇所が赤またはシアンで浮き上がります。"
    )

    status_box.caption(f"{opt_labels[selected_layer]} のオーバーレイを読み込み中...")
    bx, by = _get_or_build_job_layer_xy(hm, before_job_id, before_files, before_ox, before_oy, selected_layer)
    ax, ay = _get_or_build_job_layer_xy(hm, current_job_id, after_files, after_ox, after_oy, selected_layer)
    status_box.empty()

    if not bx and not ax:
        st.warning(f"選択された層（{opt_labels[selected_layer]}）の図形データが空でした。別の層を選択してください。")
        return

    fig = go.Figure()

    if show_outline and selected_layer != "outline" and after_files.get("outline") is not None:
        ox_arr, oy_arr = _get_or_build_job_layer_xy(
            hm, current_job_id, after_files, after_ox, after_oy, "outline"
        )
        _add_xy_trace(fig, ox_arr, oy_arr, "rgba(255, 255, 255, 0.02)", "rgba(255, 255, 255, 0.45)", "Outline (After)")

    _add_xy_trace(fig, bx, by, "rgba(255, 50, 50, 0.45)", "rgba(255, 90, 90, 0.90)", f"Before ({before_board} {before_rev})")
    _add_xy_trace(fig, ax, ay, "rgba(0, 220, 255, 0.45)", "rgba(80, 240, 255, 0.90)", f"After ({cur_board_code} {after_rev})")

    fig.update_layout(
        xaxis_title="X (mm)",
        yaxis_title="Y (mm)",
        yaxis=dict(scaleanchor="x", scaleratio=1),
        plot_bgcolor="black",
        paper_bgcolor="black",
        font=dict(color="white"),
        height=UNIFIED_MAP_HEIGHT,
        margin=dict(l=0, r=0, t=55, b=0),
        dragmode="pan",
        legend=_COMMON_LEGEND_LAYOUT,
    )
    st.plotly_chart(
        fig,
        use_container_width=True,
        config={"scrollZoom": True, "displaylogo": False},
        key=f"diff_overlay_chart_{current_job_id}_{before_job_id}_{selected_layer}_{int(show_outline)}",
    )