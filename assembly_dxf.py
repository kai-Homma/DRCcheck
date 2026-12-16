"""
assembly_dxf.py
===============
履歴データ（ASC + 外形/シルク ガーバー）から
子基板単体の実装指示図（2D CAD用 DXF + プレビュー）および部品リストをオンデマンド生成するモジュール
- 通常線（変更なし）はすべて黒色（ACI 7）で出力
- 前回バージョンからの位置・角度・デカール・実装状態・部品属性情報（Value / PART CODE / MAKER / REMARK 等）の
  いずれかが変化した場合、位置が変わっていなくても対象部品の外形・パッド・関連シルクを青色（ACI 5）で強調
- 過去バージョンの古い図形は描画せず、最新データのみを出力
- DXF生成時に実装図の下へ部品リスト（未実装部品含む）を表示し、比較基板から変化があった項目の文字色を水色で強調
"""

import io
import re
import math
import streamlit as st
import pandas as pd
import plotly.graph_objects as go
from shapely.geometry import Polygon, LineString, MultiLineString, Point, box
from shapely.affinity import scale, rotate, translate
from shapely.ops import unary_union, polygonize
from history_manager import UNIFIED_MAP_HEIGHT
from history_manager import group_jobs_by_board, format_job_rev_label

from data_parser import build_board_data, parse_gerber_to_polygons


PART_LIST_COLUMNS = [
    "RefDes",
    "PART CODE",
    "PART NAME",
    "PART DESC",
    "Value",
    "MAKER",
    "SIZE",
    "X",
    "Y",
    "Ori",
    "Layer",
    "REMARK",
]

_PREVIEW_LEGEND_LAYOUT = dict(
    orientation="h",
    yanchor="bottom",
    y=1.02,
    xanchor="left",
    x=0,
    font=dict(size=11, color="black"),
    bgcolor="rgba(255,255,255,0)",
)


class _SafeBytesFile(io.BytesIO):
    """ファイルポインタ干渉を防ぐ独立BytesIOラッパー"""
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def _clone_file(file_obj):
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
    return _SafeBytesFile(bytes(data), getattr(file_obj, "name", "file.dat"))


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("cp932", errors="ignore")


def _iter_flat_polygons(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        if not geom.is_valid:
            geom = geom.buffer(0)
        return _iter_flat_polygons(geom) if geom.geom_type != "Polygon" else ([geom] if geom.area > 0 else [])
    if hasattr(geom, "geoms"):
        out = []
        for g in geom.geoms:
            out.extend(_iter_flat_polygons(g))
        return out
    return []


def _iter_linestrings(geom):
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type in ("LineString", "LinearRing"):
        coords = list(geom.coords)
        return [coords] if len(coords) >= 2 and geom.length > 1e-5 else []
    if hasattr(geom, "geoms"):
        out = []
        for g in geom.geoms:
            out.extend(_iter_linestrings(g))
        return out
    return []


# =========================================================
# 1. RS-274X シルクガーバー 中心線（線幅なし1本線）パーサー
# =========================================================
def _parse_gerber_coord_val(val_str: str, int_digits: int, dec_digits: int,
                            zero_omit: str, unit_scale: float) -> float:
    s = val_str.strip()
    if not s:
        return 0.0
    sign = 1.0
    if s[0] == "-":
        sign = -1.0
        s = s[1:]
    elif s[0] == "+":
        s = s[1:]
    if "." in s:
        return sign * float(s) * unit_scale
    if zero_omit == "T":
        s = s.ljust(int_digits + dec_digits, "0")
    return sign * (float(s) / (10 ** dec_digits)) * unit_scale


def _sample_gerber_arc_pts(x0: float, y0: float, x1: float, y1: float,
                           ioff: float, joff: float, cw: bool, multi_quad: bool) -> list:
    def _calc_multi_quad():
        cx, cy = x0 + ioff, y0 + joff
        r0 = math.hypot(x0 - cx, y0 - cy)
        r1 = math.hypot(x1 - cx, y1 - cy)
        if r0 < 1e-6:
            return None
        a0 = math.atan2(y0 - cy, x0 - cx)
        a1 = math.atan2(y1 - cy, x1 - cx)
        if math.hypot(x1 - x0, y1 - y0) < 1e-5 and (abs(ioff) > 1e-6 or abs(joff) > 1e-6):
            sweep = -2.0 * math.pi if cw else 2.0 * math.pi
        else:
            sweep = a1 - a0
            if cw:
                if sweep >= 0:
                    sweep -= 2.0 * math.pi
            else:
                if sweep <= 0:
                    sweep += 2.0 * math.pi
        return abs(r0 - r1), cx, cy, (r0 + r1) / 2.0, a0, sweep

    def _calc_single_quad():
        ai, aj = abs(ioff), abs(joff)
        best_sq = None
        for sx in (1.0, -1.0):
            for sy in (1.0, -1.0):
                ccx, ccy = x0 + sx * ai, y0 + sy * aj
                r0 = math.hypot(x0 - ccx, y0 - ccy)
                r1 = math.hypot(x1 - ccx, y1 - ccy)
                if r0 < 1e-6:
                    continue
                aa0 = math.atan2(y0 - ccy, x0 - ccx)
                aa1 = math.atan2(y1 - ccy, x1 - ccx)
                sw = aa1 - aa0
                if cw:
                    while sw > 1e-6:
                        sw -= 2.0 * math.pi
                    if sw < -math.pi * 0.55:
                        continue
                else:
                    while sw < -1e-6:
                        sw += 2.0 * math.pi
                    if sw > math.pi * 0.55:
                        continue
                err = abs(r0 - r1)
                if best_sq is None or err < best_sq[0]:
                    best_sq = (err, ccx, ccy, (r0 + r1) / 2.0, aa0, sw)
        return best_sq

    chosen = None
    if multi_quad:
        mq = _calc_multi_quad()
        if mq is not None and mq[0] <= max(0.02, mq[3] * 0.02):
            chosen = mq
        else:
            sq = _calc_single_quad()
            if sq is not None and (mq is None or sq[0] < mq[0]):
                chosen = sq
            else:
                chosen = mq
    else:
        sq = _calc_single_quad()
        if sq is not None and sq[0] <= max(0.02, sq[3] * 0.02):
            chosen = sq
        else:
            mq = _calc_multi_quad()
            chosen = mq if (mq is not None and (sq is None or mq[0] < sq[0])) else sq

    if chosen is None:
        return [(x0, y0), (x1, y1)]

    _, cx, cy, r, a0, sweep = chosen
    steps = max(8, int(math.ceil(abs(math.degrees(sweep)) / 6.0)))
    pts = [(x0, y0)]
    for k in range(1, steps):
        ang = a0 + sweep * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x1, y1))
    return pts


def _parse_gerber_to_centerlines(gerber_file) -> list:
    """RS-274X ガーバーからアパーチャ太さを持たない1D中心線座標リスト群を抽出する"""
    safe_f = _clone_file(gerber_file)
    if safe_f is None:
        return []

    text = _decode_text_bytes(safe_f.getvalue())
    if not text.strip():
        return []

    zero_omit = "L"
    incremental = False
    x_int, x_dec = 2, 4
    y_int, y_dec = 2, 4
    unit_scale = 1.0
    polarity_dark = True
    interp_mode = 1
    multi_quad = True
    cur_x, cur_y = 0.0, 0.0
    cur_ap = None
    last_d_op = 2
    apertures = {}
    polylines = []
    cur_chain = []

    def _flush_chain():
        if len(cur_chain) >= 2:
            polylines.append(list(cur_chain))
        cur_chain.clear()

    pos = 0
    n = len(text)
    while pos < n:
        while pos < n and text[pos] in (" ", "\t", "\r", "\n"):
            pos += 1
        if pos >= n:
            break

        if text[pos] == "%":
            end_pct = text.find("%", pos + 1)
            if end_pct == -1:
                break
            param_block = text[pos + 1:end_pct]
            pos = end_pct + 1
            for p_cmd in param_block.split("*"):
                p_cmd = p_cmd.strip().upper()
                if not p_cmd:
                    continue
                if p_cmd.startswith("FS"):
                    hdr = p_cmd[2:6]
                    if "T" in hdr:
                        zero_omit = "T"
                    elif "L" in hdr:
                        zero_omit = "L"
                    if "I" in hdr:
                        incremental = True
                    elif "A" in hdr:
                        incremental = False
                    mx = re.search(r"X(\d)(\d)", p_cmd)
                    my = re.search(r"Y(\d)(\d)", p_cmd)
                    if mx:
                        x_int, x_dec = int(mx.group(1)), int(mx.group(2))
                    if my:
                        y_int, y_dec = int(my.group(1)), int(my.group(2))
                elif p_cmd.startswith("MOIN"):
                    unit_scale = 25.4
                elif p_cmd.startswith("MOMM"):
                    unit_scale = 1.0
                elif p_cmd.startswith("LPD"):
                    polarity_dark = True
                elif p_cmd.startswith("LPC"):
                    _flush_chain()
                    polarity_dark = False
                elif p_cmd.startswith("ADD"):
                    m_ad = re.match(r"^ADD(\d+)([A-Z_.$][A-Z0-9_.$]*)(?:,(.*))?$", p_cmd)
                    if m_ad:
                        d_num = int(m_ad.group(1))
                        ap_type = m_ad.group(2)
                        raw_nums = []
                        for a in (m_ad.group(3) or "").split("X"):
                            try:
                                raw_nums.append(float(a))
                            except ValueError:
                                pass
                        apertures[d_num] = (ap_type, raw_nums)
            continue

        end_star = text.find("*", pos)
        if end_star == -1:
            cmd = text[pos:].strip()
            pos = n
        else:
            cmd = text[pos:end_star].strip()
            pos = end_star + 1

        if not cmd:
            continue
        u_cmd = cmd.upper().replace("\r", "").replace("\n", "")
        if u_cmd.startswith("G04") or u_cmd.startswith("G4"):
            continue
        if u_cmd in ("M02", "M2", "M00", "M0"):
            _flush_chain()
            break

        for mg in re.finditer(r"G(\d+)", u_cmd):
            g_val = int(mg.group(1))
            if g_val in (1, 2, 3):
                interp_mode = g_val
            elif g_val == 70:
                unit_scale = 25.4
            elif g_val == 71:
                unit_scale = 1.0
            elif g_val == 74:
                multi_quad = False
            elif g_val == 75:
                multi_quad = True
            elif g_val == 90:
                incremental = False
            elif g_val == 91:
                incremental = True
            elif g_val in (36, 37):
                _flush_chain()

        md = re.search(r"D(\d+)", u_cmd)
        d_val = int(md.group(1)) if md else None
        if d_val is not None and d_val >= 10:
            cur_ap = d_val
            if not any(ch in u_cmd for ch in ("X", "Y", "I", "J")):
                continue
            d_op = None
        else:
            d_op = d_val

        if not any(ch in u_cmd for ch in ("X", "Y", "I", "J")) and d_op is None:
            continue

        mx = re.search(r"X([+-]?[\d.]+)", u_cmd)
        my = re.search(r"Y([+-]?[\d.]+)", u_cmd)
        mi = re.search(r"I([+-]?[\d.]+)", u_cmd)
        mj = re.search(r"J([+-]?[\d.]+)", u_cmd)

        nx, ny = cur_x, cur_y
        if mx:
            vx = _parse_gerber_coord_val(mx.group(1), x_int, x_dec, zero_omit, unit_scale)
            nx = (cur_x + vx) if incremental else vx
        if my:
            vy = _parse_gerber_coord_val(my.group(1), y_int, y_dec, zero_omit, unit_scale)
            ny = (cur_y + vy) if incremental else vy
        ioff = _parse_gerber_coord_val(mi.group(1), x_int, x_dec, zero_omit, unit_scale) if mi else 0.0
        joff = _parse_gerber_coord_val(mj.group(1), y_int, y_dec, zero_omit, unit_scale) if mj else 0.0

        op = d_op if d_op in (1, 2, 3) else last_d_op
        if d_op in (1, 2, 3):
            last_d_op = d_op

        if op == 2:
            _flush_chain()
            cur_x, cur_y = nx, ny
            cur_chain.append((cur_x, cur_y))
        elif op == 1:
            if polarity_dark:
                if not cur_chain:
                    cur_chain.append((cur_x, cur_y))
                if interp_mode == 1:
                    if math.hypot(nx - cur_x, ny - cur_y) > 1e-6:
                        cur_chain.append((nx, ny))
                elif interp_mode in (2, 3):
                    arc_pts = _sample_gerber_arc_pts(
                        cur_x, cur_y, nx, ny, ioff, joff,
                        cw=(interp_mode == 2), multi_quad=multi_quad,
                    )
                    cur_chain.extend(arc_pts[1:])
            cur_x, cur_y = nx, ny
        elif op == 3:
            _flush_chain()
            cur_x, cur_y = nx, ny
            if polarity_dark:
                ap_type, raw_nums = apertures.get(cur_ap, ("C", [0.2 / unit_scale]))
                ap_nums = [v * unit_scale for v in raw_nums]
                if ap_type == "R" and len(ap_nums) >= 2:
                    hw, hh = ap_nums[0] / 2.0, ap_nums[1] / 2.0
                    polylines.append([
                        (nx - hw, ny - hh), (nx + hw, ny - hh),
                        (nx + hw, ny + hh), (nx - hw, ny + hh), (nx - hw, ny - hh),
                    ])
                elif ap_type == "O" and len(ap_nums) >= 2:
                    w, h = ap_nums[0], ap_nums[1]
                    r = min(w, h) / 2.0
                    dh = abs(w - h) / 2.0
                    if w >= h:
                        ob = LineString([(nx - dh, ny), (nx + dh, ny)]).buffer(r, resolution=10)
                    else:
                        ob = LineString([(nx, ny - dh), (nx, ny + dh)]).buffer(r, resolution=10)
                    polylines.append(list(ob.exterior.coords))
                else:
                    r = max((ap_nums[0] if ap_nums else 0.2) / 2.0, 0.04)
                    polylines.append([
                        (nx + r * math.cos(2.0 * math.pi * k / 16), ny + r * math.sin(2.0 * math.pi * k / 16))
                        for k in range(17)
                    ])

    _flush_chain()
    return polylines


def _extract_clipped_silk_centerlines(silk_file, offset_x: float, offset_y: float,
                                      child_board_poly: Polygon, trim_mask_poly: Polygon) -> list:
    safe_f = _clone_file(silk_file)
    if safe_f is None:
        return []

    raw_chains = _parse_gerber_to_centerlines(safe_f)
    if not raw_chains:
        fallback_geom = parse_gerber_to_polygons(_clone_file(silk_file))
        if fallback_geom is None or fallback_geom.is_empty:
            return []
        if offset_x != 0.0 or offset_y != 0.0:
            fallback_geom = translate(fallback_geom, xoff=offset_x, yoff=offset_y)
        clipped_fb = fallback_geom.intersection(child_board_poly)
        if clipped_fb.is_empty:
            return []
        lines_fb = clipped_fb.boundary
        if trim_mask_poly is not None and not trim_mask_poly.is_empty:
            lines_fb = lines_fb.difference(trim_mask_poly.buffer(1e-4))
        return _iter_linestrings(lines_fb)

    b_minx, b_miny, b_maxx, b_maxy = child_board_poly.bounds
    s_minx, s_miny, s_maxx, s_maxy = b_minx - 0.5, b_miny - 0.5, b_maxx + 0.5, b_maxy + 0.5

    cand_lines = []
    for chain in raw_chains:
        shifted = [(px + offset_x, py + offset_y) for px, py in chain]
        xs = [p[0] for p in shifted]
        ys = [p[1] for p in shifted]
        if max(xs) < s_minx or min(xs) > s_maxx or max(ys) < s_miny or min(ys) > s_maxy:
            continue
        ls = LineString(shifted)
        if ls.length > 1e-5:
            cand_lines.append(ls)

    if not cand_lines:
        return []

    multi_ls = MultiLineString(cand_lines)
    clipped = multi_ls.intersection(child_board_poly)
    if clipped.is_empty:
        return []

    if trim_mask_poly is not None and not trim_mask_poly.is_empty:
        clipped = clipped.difference(trim_mask_poly.buffer(1e-4))

    if clipped.is_empty:
        return []

    return _iter_linestrings(clipped)


# =========================================================
# 2. PADS ASC パーサー（Layer 1 部品外形 + 部品パッド形状 + ラベル位置 + *MISC* 属性）
# =========================================================
def _is_decal_header(parts: list) -> bool:
    if len(parts) < 8 or parts[1] not in ("M", "I"):
        return False
    if parts[0].upper() in (
        "OPEN", "CLOSED", "CIRCLE", "COPOPN", "COPCLS", "COPCIR",
        "COPCUT", "CIRCUT", "KPTCLS", "KPTCIR", "VALUE", "NAME", "PAD",
    ):
        return False
    try:
        float(parts[2])
        float(parts[3])
        for idx in range(4, min(len(parts), 9)):
            if int(parts[idx]) < 0:
                return False
        return True
    except ValueError:
        return False


def _sample_pads_arc(x0: float, y0: float, beg_tenths: float, delta_tenths: float,
                     min_x: float, min_y: float, max_x: float, max_y: float) -> list:
    beg_deg = beg_tenths / 10.0
    delta_deg = delta_tenths / 10.0
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0
    rx = abs(max_x - min_x) / 2.0
    ry = abs(max_y - min_y) / 2.0
    if rx < 1e-9 or ry < 1e-9 or abs(delta_deg) < 1e-6:
        return [(x0, y0)]

    # 始点 (x0, y0) が beg_deg 側か (beg_deg + delta_deg) 側かを確認して向きを揃える
    a_start = math.radians(beg_deg)
    a_end = math.radians(beg_deg + delta_deg)
    d_start = math.hypot((cx + rx * math.cos(a_start)) - x0, (cy + ry * math.sin(a_start)) - y0)
    d_end = math.hypot((cx + rx * math.cos(a_end)) - x0, (cy + ry * math.sin(a_end)) - y0)
    if d_end < d_start - 1e-3:
        beg_deg = beg_deg + delta_deg
        delta_deg = -delta_deg

    steps = max(10, int(math.ceil(abs(delta_deg) / 6.0)))
    pts = [(x0, y0)]
    for s in range(1, steps):
        ang = math.radians(beg_deg + delta_deg * (s / steps))
        pts.append((cx + rx * math.cos(ang), cy + ry * math.sin(ang)))
    return pts


def _parse_pad_stackline(line_str: str, sc: float):
    toks = line_str.strip().split()
    if len(toks) < 3:
        return None
    try:
        lvl = int(toks[0])
        size = float(toks[1]) * sc
    except ValueError:
        return None
    shape = toks[2].upper()
    info = {"level": lvl, "size": size, "shape": shape, "drill": 0.0}

    def _f(i: int, default: float = 0.0) -> float:
        if i < len(toks):
            try:
                return float(toks[i])
            except ValueError:
                return default
        return default

    if shape == "RF":
        info["fin_ori"] = _f(3, 0.0)
        info["fin_len"] = _f(4, 0.0) * sc
        info["fin_off"] = _f(5, 0.0) * sc
        info["corner_r"] = _f(6, 0.0) * sc
        info["drill"] = _f(7, 0.0) * sc
        if len(toks) >= 11 and toks[8].upper() in ("P", "N"):
            info["slot_ori"] = _f(9, 0.0)
            info["slot_len"] = _f(10, 0.0) * sc
            info["slot_off"] = _f(11, 0.0) * sc
    elif shape == "OF":
        info["fin_ori"] = _f(3, 0.0)
        info["fin_len"] = _f(4, 0.0) * sc
        info["fin_off"] = _f(5, 0.0) * sc
        info["drill"] = _f(6, 0.0) * sc
        if len(toks) >= 10 and toks[7].upper() in ("P", "N"):
            info["slot_ori"] = _f(8, 0.0)
            info["slot_len"] = _f(9, 0.0) * sc
            info["slot_off"] = _f(10, 0.0) * sc
    elif shape in ("S", "SQ"):
        info["corner_r"] = _f(3, 0.0) * sc
        info["drill"] = _f(4, 0.0) * sc
    elif shape == "A":
        info["idia"] = _f(3, 0.0) * sc
        info["drill"] = _f(4, 0.0) * sc
    elif shape == "R":
        info["drill"] = _f(3, 0.0) * sc
        if len(toks) >= 7 and toks[4].upper() in ("P", "N"):
            info["slot_ori"] = _f(5, 0.0)
            info["slot_len"] = _f(6, 0.0) * sc
            info["slot_off"] = _f(7, 0.0) * sc
    else:
        info["drill"] = _f(3, 0.0) * sc

    return info


def _build_single_pad_poly(shape_info: dict, shared_drill_info: dict = None) -> Polygon:
    poly = Polygon()
    if shape_info is not None:
        st_code = shape_info["shape"]
        size = shape_info["size"]
        if size > 1e-6:
            if st_code == "R":
                poly = Point(0.0, 0.0).buffer(size / 2.0, resolution=16)
            elif st_code in ("S", "SQ"):
                cr = min(shape_info.get("corner_r", 0.0), size / 2.0)
                h = size / 2.0
                if cr > 1e-5:
                    poly = box(-h + cr, -h + cr, h - cr, h - cr).buffer(cr, resolution=8)
                else:
                    poly = box(-h, -h, h, h)
            elif st_code == "A":
                idia = shape_info.get("idia", 0.0)
                poly = Point(0.0, 0.0).buffer(size / 2.0, resolution=16)
                if 1e-5 < idia < size:
                    poly = poly.difference(Point(0.0, 0.0).buffer(idia / 2.0, resolution=16))
            elif st_code == "RF":
                fin_len = shape_info.get("fin_len", size)
                fin_ori = shape_info.get("fin_ori", 0.0)
                fin_off = shape_info.get("fin_off", 0.0)
                cr = min(shape_info.get("corner_r", 0.0), min(size, fin_len) / 2.0)
                hx, hy = fin_len / 2.0, size / 2.0
                if cr > 1e-5:
                    base = box(-hx + cr, -hy + cr, hx - cr, hy - cr).buffer(cr, resolution=8)
                else:
                    base = box(-hx, -hy, hx, hy)
                if abs(fin_off) > 1e-6:
                    base = translate(base, xoff=fin_off, yoff=0.0)
                if abs(fin_ori) > 1e-6:
                    base = rotate(base, fin_ori, origin=(0.0, 0.0), use_radians=False)
                poly = base
            elif st_code == "OF":
                fin_len = shape_info.get("fin_len", size)
                fin_ori = shape_info.get("fin_ori", 0.0)
                fin_off = shape_info.get("fin_off", 0.0)
                w, l = min(size, fin_len), max(size, fin_len)
                r = w / 2.0
                dh = (l - w) / 2.0
                if dh <= 1e-6:
                    base = Point(0.0, 0.0).buffer(r, resolution=16)
                elif fin_len >= size:
                    base = LineString([(-dh, 0.0), (dh, 0.0)]).buffer(r, resolution=16)
                else:
                    base = LineString([(0.0, -dh), (0.0, dh)]).buffer(r, resolution=16)
                if abs(fin_off) > 1e-6:
                    base = translate(base, xoff=fin_off, yoff=0.0)
                if abs(fin_ori) > 1e-6:
                    base = rotate(base, fin_ori, origin=(0.0, 0.0), use_radians=False)
                poly = base
            else:
                poly = Point(0.0, 0.0).buffer(size / 2.0, resolution=10)

    d_src = shape_info if (shape_info and shape_info.get("drill", 0.0) > 1e-6) else shared_drill_info
    drill = d_src.get("drill", 0.0) if d_src else 0.0
    if drill > 1e-6:
        slot_len = d_src.get("slot_len", 0.0)
        slot_ori = d_src.get("slot_ori", 0.0)
        slot_off = d_src.get("slot_off", 0.0)
        if slot_len > drill + 1e-6:
            dh = (slot_len - drill) / 2.0
            hole = LineString([(-dh, 0.0), (dh, 0.0)]).buffer(drill / 2.0, resolution=14)
            if abs(slot_off) > 1e-6:
                hole = translate(hole, xoff=slot_off, yoff=0.0)
            if abs(slot_ori) > 1e-6:
                hole = rotate(hole, slot_ori, origin=(0.0, 0.0), use_radians=False)
        else:
            hole = Point(0.0, 0.0).buffer(drill / 2.0, resolution=14)

        if not poly.is_empty:
            poly = poly.difference(hole)
        elif shape_info is not None:
            poly = hole

    return poly


def _build_label_bbox_on_board(ref_text: str, lbl_info: dict,
                               part_mirror: bool, part_ori: float, part_x: float, part_y: float) -> Polygon:
    """PADS ASCの Ref.Des. ラベル定義（Level 26/29）から基板上の概略文字領域ポリゴンを生成"""
    xloc = lbl_info["x"]
    yloc = lbl_info["y"]
    lbl_ori = lbl_info["ori"]
    height = max(lbl_info["height"], 0.6)
    lbl_mirrored = lbl_info["mirrored"]
    hjust = lbl_info["hjust"]
    vjust = lbl_info["vjust"]

    n_chars = max(len(ref_text), 1)
    text_w = n_chars * height * 0.75
    text_h = height * 1.2

    if hjust == "CENTER":
        x0, x1 = -text_w / 2.0, text_w / 2.0
    elif hjust == "RIGHT":
        x0, x1 = -text_w, 0.0
    else:
        x0, x1 = 0.0, text_w

    if vjust == "CENTER":
        y0, y1 = -text_h / 2.0, text_h / 2.0
    elif vjust == "UP":
        y0, y1 = -text_h, 0.0
    else:
        y0, y1 = 0.0, text_h

    b = box(x0, y0, x1, y1).buffer(0.28)
    if abs(lbl_ori) > 1e-6:
        b = rotate(b, lbl_ori, origin=(0.0, 0.0), use_radians=False)
    if lbl_mirrored:
        b = scale(b, xfact=-1.0, yfact=1.0, origin=(0.0, 0.0))
    b = translate(b, xoff=xloc, yoff=yloc)

    if abs(part_ori) > 1e-6:
        b = rotate(b, part_ori, origin=(0.0, 0.0), use_radians=False)
    if part_mirror:
        b = scale(b, xfact=-1.0, yfact=1.0, origin=(0.0, 0.0))
    b = translate(b, xoff=part_x, yoff=part_y)
    return b


def _parse_asc_decals_pads_and_attrs(asc_file_obj, board_components: dict):
    """
    ASCから以下を抽出して返す:
      - decal_layer1_map: {decal_name: [Layer 1 外形プリミティブ]} (mm単位)
      - decal_pads_map:   {decal_name: {"mounted": Polygon, "opposite": Polygon}} (mm単位ローカル座標)
      - part_fallback_map:{refdes: {"decal": str, "mirror": bool, "ori": float, "x": float, "y": float, "silk_labels": [...]}}
      - misc_attr_map:    {refdes: {attr_name: attr_val}}
    """
    safe_f = _clone_file(asc_file_obj)
    if safe_f is None:
        return {}, {}, {}, {}

    text = _decode_text_bytes(safe_f.getvalue())
    lines = text.splitlines()
    if not lines:
        return {}, {}, {}, {}

    is_basic = "BASIC" in lines[0].upper()

    section = ""
    raw_decals = {}
    parttype_decals = {}
    part_raw = {}
    misc_attrs = {}

    idx = 0
    n_lines = len(lines)
    cur_decal_name = None
    cur_misc_part = None
    in_brace = False

    def _parse_label_block(start_idx: int):
        toks = lines[start_idx].strip().split()
        if len(toks) < 10 or toks[0].upper() != "VALUE":
            return None, start_idx + 1
        try:
            lx = float(toks[1])
            ly = float(toks[2])
            lori = float(toks[3])
            lvl = int(toks[4])
            lh = float(toks[5])
            lw = float(toks[6])
            lmir = (toks[7].upper() == "M")
            hjust = toks[8].upper()
            vjust = toks[9].upper()
        except ValueError:
            return None, start_idx + 1

        next_i = start_idx + 1
        while next_i < n_lines and not lines[next_i].strip():
            next_i += 1
        if next_i < n_lines and not lines[next_i].strip().startswith("*"):
            next_i += 1
        while next_i < n_lines and not lines[next_i].strip():
            next_i += 1
        lbl_kind = ""
        if next_i < n_lines and not lines[next_i].strip().startswith("*"):
            lbl_kind = lines[next_i].strip()
            next_i += 1

        return {
            "x": lx, "y": ly, "ori": lori, "level": lvl,
            "height": lh, "width": lw, "mirrored": lmir,
            "hjust": hjust, "vjust": vjust, "kind": lbl_kind,
        }, next_i

    while idx < n_lines:
        s = lines[idx].strip()
        if not s or s.startswith("*REMARK*"):
            idx += 1
            continue

        if s.startswith("*"):
            sec_token = s.split()[0].upper()
            if sec_token in (
                "*PCB*", "*REUSE*", "*TEXT*", "*LINES*", "*VIA*",
                "*PARTDECAL*", "*PARTTYPE*", "*PART*", "*ROUTE*",
                "*CONNECTION*", "*NET*", "*MISC*", "*CLUSTER*", "*END*",
            ):
                section = sec_token
                cur_decal_name = None
                cur_misc_part = None
                in_brace = False
                idx += 1
                continue

        if section == "*PARTDECAL*":
            parts = s.split()
            if _is_decal_header(parts):
                d_name = parts[0]
                d_units = parts[1]
                n_pieces = int(parts[4])
                cur_decal_name = d_name
                idx += 1
                pieces = []
                for _ in range(n_pieces):
                    while idx < n_lines and (not lines[idx].strip() or lines[idx].strip().startswith("*REMARK*")):
                        idx += 1
                    if idx >= n_lines:
                        break
                    p_hdr = lines[idx].strip().split()
                    if len(p_hdr) < 5:
                        idx += 1
                        break
                    p_type = p_hdr[0].upper()
                    try:
                        n_corners = int(p_hdr[1])
                        p_width = float(p_hdr[2])
                        p_level = int(p_hdr[4])
                    except ValueError:
                        idx += 1
                        break
                    idx += 1
                    coords = []
                    for _c in range(n_corners):
                        while idx < n_lines and not lines[idx].strip():
                            idx += 1
                        if idx >= n_lines:
                            break
                        try:
                            c_vals = [float(tok) for tok in lines[idx].strip().split()]
                            if len(c_vals) >= 2:
                                coords.append(c_vals)
                        except ValueError:
                            pass
                        idx += 1
                    pieces.append((p_type, p_width, p_level, coords))
                raw_decals[d_name] = {
                    "units": d_units,
                    "pieces": pieces,
                    "terminals": [],
                    "pads": {},
                    "labels": [],
                }
                continue

            if cur_decal_name and cur_decal_name in raw_decals:
                if parts[0].upper() == "VALUE" and len(parts) >= 10:
                    lbl_obj, next_idx = _parse_label_block(idx)
                    if lbl_obj is not None:
                        raw_decals[cur_decal_name]["labels"].append(lbl_obj)
                    idx = next_idx
                    continue

                m_term = re.match(
                    r"^T([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)\s+(\S+)",
                    s,
                )
                if m_term:
                    raw_decals[cur_decal_name]["terminals"].append(
                        (float(m_term.group(1)), float(m_term.group(2)), m_term.group(5))
                    )
                    idx += 1
                    continue

                if parts[0].upper() == "PAD" and len(parts) >= 3:
                    pin_id = parts[1]
                    try:
                        n_stack = int(parts[2])
                    except ValueError:
                        n_stack = 0
                    idx += 1
                    stack_lines = []
                    for _s in range(n_stack):
                        while idx < n_lines and not lines[idx].strip():
                            idx += 1
                        if idx >= n_lines:
                            break
                        stack_lines.append(lines[idx].strip())
                        idx += 1
                    raw_decals[cur_decal_name]["pads"][pin_id] = stack_lines
                    continue

        elif section == "*PARTTYPE*":
            parts = s.split()
            if len(parts) >= 7 and parts[0].upper() not in ("G", "S", "SIGPIN"):
                try:
                    int(parts[3])
                    int(parts[4])
                    parttype_decals[parts[0]] = parts[1].split(":")
                except ValueError:
                    pass

        elif section == "*PART*":
            parts = s.split()
            if len(parts) >= 8 and parts[0].upper() not in ("VALUE", "NAME", "REGULAR", "ITALIC", "BOLD"):
                if parts[5] in ("U", "G") and parts[6] in ("N", "M"):
                    try:
                        ref_nm = parts[0]
                        ptype_nm = parts[1]
                        rx = float(parts[2])
                        ry = float(parts[3])
                        ori = float(parts[4])
                        mir = (parts[6] == "M")
                        alt = int(parts[7])
                        n_lbl = int(parts[11]) if len(parts) >= 12 else 0
                        idx += 1
                        part_labels = []
                        for _l in range(n_lbl):
                            while idx < n_lines and not lines[idx].strip():
                                idx += 1
                            if idx >= n_lines:
                                break
                            lbl_obj, next_idx = _parse_label_block(idx)
                            if lbl_obj is not None:
                                part_labels.append(lbl_obj)
                            idx = next_idx
                        part_raw[ref_nm] = (ptype_nm, rx, ry, ori, mir, alt, part_labels)
                        continue
                    except ValueError:
                        pass

        elif section == "*MISC*":
            if s.upper().startswith("PART "):
                tokens = s.split(maxsplit=1)
                if len(tokens) == 2:
                    cur_misc_part = tokens[1].strip()
                    misc_attrs.setdefault(cur_misc_part, {})
            elif s == "{":
                in_brace = True
            elif s == "}":
                in_brace = False
                cur_misc_part = None
            elif in_brace and cur_misc_part:
                m_kv = re.match(r'^"([^"]+)"\s*(.*)$', s)
                if m_kv:
                    k_str = m_kv.group(1).strip()
                    v_str = m_kv.group(2).strip().strip('"')
                    misc_attrs[cur_misc_part][k_str] = v_str

        idx += 1

    calibrated_scale = 1.0 / 1_500_000.0 if is_basic else None
    if calibrated_scale is None and board_components:
        for ref, (_, rx, ry, _, _, _, _) in part_raw.items():
            bc = board_components.get(ref)
            if bc:
                bx, by = float(bc.get("X", 0.0)), float(bc.get("Y", 0.0))
                if abs(rx) > 1000 and abs(bx) > 0.1:
                    calibrated_scale = bx / rx
                    break
                if abs(ry) > 1000 and abs(by) > 0.1:
                    calibrated_scale = by / ry
                    break

    def _resolve_decal_scale(d_info: dict) -> float:
        if is_basic:
            return 1.0 / 1_500_000.0
        if calibrated_scale is not None:
            max_val = 0.0
            for _, _, _, coords in d_info["pieces"]:
                for c in coords:
                    if c:
                        max_val = max(max_val, abs(c[0]), abs(c[1]))
            for tx, ty, _ in d_info["terminals"]:
                max_val = max(max_val, abs(tx), abs(ty))
            if max_val > 50000:
                return calibrated_scale
        return 0.0254 if d_info["units"] == "I" else 1.0

    decal_layer1_map = {}
    decal_pads_map = {}
    decal_silk_labels_map = {}

    for d_name, d_info in raw_decals.items():
        sc = _resolve_decal_scale(d_info)
        l1_prims = []
        mounted_pad_geoms = []
        opposite_pad_geoms = []

        for p_type, p_width, p_level, coords in d_info["pieces"]:
            if len(coords) < 2:
                continue

            if p_level == 1 and p_type in ("OPEN", "CLOSED", "CIRCLE"):
                if p_type == "CIRCLE":
                    x1, y1 = coords[0][0] * sc, coords[0][1] * sc
                    x2, y2 = coords[1][0] * sc, coords[1][1] * sc
                    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    r = math.hypot(x2 - x1, y2 - y1) / 2.0
                    if r > 1e-4:
                        l1_prims.append({"type": "CIRCLE", "cx": cx, "cy": cy, "r": r})
                else:
                    pts = []
                    for k in range(len(coords)):
                        c = coords[k]
                        x0, y0 = c[0] * sc, c[1] * sc
                        if (k < len(coords) - 1 or p_type in ("CLOSED", "COPCLS")) and len(c) >= 8:
                            pts.extend(_sample_pads_arc(
                                x0, y0, c[2], c[3],
                                c[4] * sc, c[5] * sc, c[6] * sc, c[7] * sc,
                            ))
                        else:
                            pts.append((x0, y0))
                    is_closed = (p_type == "CLOSED")
                    if is_closed and len(pts) >= 3 and (
                        abs(pts[0][0] - pts[-1][0]) > 1e-6 or abs(pts[0][1] - pts[-1][1]) > 1e-6
                    ):
                        pts.append(pts[0])
                    if len(pts) >= 2:
                        l1_prims.append({"type": "POLY", "pts": pts, "closed": is_closed})

            elif p_level in (1, 2) and p_type in ("COPCLS", "COPCIR", "COPOPN"):
                half_w = max((p_width * sc) / 2.0, 0.0)
                cop_poly = Polygon()
                if p_type == "COPCIR":
                    x1, y1 = coords[0][0] * sc, coords[0][1] * sc
                    x2, y2 = coords[1][0] * sc, coords[1][1] * sc
                    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
                    r = math.hypot(x2 - x1, y2 - y1) / 2.0 + half_w
                    if r > 1e-4:
                        cop_poly = Point(cx, cy).buffer(r, resolution=16)
                else:
                    pts = []
                    for k in range(len(coords)):
                        c = coords[k]
                        x0, y0 = c[0] * sc, c[1] * sc
                        if (k < len(coords) - 1 or p_type in ("CLOSED", "COPCLS")) and len(c) >= 8:
                            pts.extend(_sample_pads_arc(
                                x0, y0, c[2], c[3],
                                c[4] * sc, c[5] * sc, c[6] * sc, c[7] * sc,
                            ))
                        else:
                            pts.append((x0, y0))
                    if p_type == "COPCLS" and len(pts) >= 3:
                        p_raw = Polygon(pts)
                        if not p_raw.is_valid:
                            p_raw = p_raw.buffer(0)
                        cop_poly = p_raw.buffer(half_w, resolution=8) if half_w > 1e-5 else p_raw
                    elif len(pts) >= 2 and half_w > 1e-5:
                        cop_poly = LineString(pts).buffer(half_w, resolution=8)

                if not cop_poly.is_empty:
                    if p_level == 1:
                        mounted_pad_geoms.append(cop_poly)
                    else:
                        opposite_pad_geoms.append(cop_poly)

        parsed_stacks = {}
        for pin_id, s_lines in d_info["pads"].items():
            lvl_map = {}
            for sl in s_lines:
                p_info = _parse_pad_stackline(sl, sc)
                if p_info is not None:
                    lvl_map[p_info["level"]] = p_info
            parsed_stacks[pin_id] = lvl_map

        default_stack = parsed_stacks.get("0", {})
        for raw_tx, raw_ty, pin_id in d_info["terminals"]:
            tx, ty = raw_tx * sc, raw_ty * sc
            pin_stack = parsed_stacks.get(pin_id, default_stack)

            mnt_info = pin_stack.get(-2) or pin_stack.get(1)
            opp_info = pin_stack.get(0) or pin_stack.get(2)

            mnt_poly = _build_single_pad_poly(mnt_info, shared_drill_info=mnt_info)
            if not mnt_poly.is_empty:
                mounted_pad_geoms.append(translate(mnt_poly, xoff=tx, yoff=ty))

            has_opp_copper = opp_info is not None and opp_info.get("size", 0.0) > 1e-6
            has_th_drill = mnt_info is not None and mnt_info.get("drill", 0.0) > 1e-6
            if has_opp_copper or has_th_drill:
                opp_poly = _build_single_pad_poly(opp_info, shared_drill_info=mnt_info)
                if not opp_poly.is_empty:
                    opposite_pad_geoms.append(translate(opp_poly, xoff=tx, yoff=ty))

        mnt_union = unary_union(mounted_pad_geoms) if mounted_pad_geoms else Polygon()
        opp_union = unary_union(opposite_pad_geoms) if opposite_pad_geoms else Polygon()
        if not mnt_union.is_empty and not mnt_union.is_valid:
            mnt_union = mnt_union.buffer(0)
        if not opp_union.is_empty and not opp_union.is_valid:
            opp_union = opp_union.buffer(0)

        d_silk_lbls = []
        for lb in d_info.get("labels", []):
            if lb["level"] in (26, 29) and "ref" in lb["kind"].lower():
                d_silk_lbls.append({
                    **lb,
                    "x": lb["x"] * sc,
                    "y": lb["y"] * sc,
                    "height": lb["height"] * sc,
                    "width": lb["width"] * sc,
                })

        decal_layer1_map[d_name] = l1_prims
        decal_pads_map[d_name] = {"mounted": mnt_union, "opposite": opp_union}
        decal_silk_labels_map[d_name] = d_silk_lbls

    part_fallback_map = {}
    eff_scale = calibrated_scale or (1.0 / 1_500_000.0)
    for ref, (ptype, rx, ry, ori, mir, alt, p_labels) in part_raw.items():
        d_list = parttype_decals.get(ptype, [])
        decal_nm = d_list[alt] if 0 <= alt < len(d_list) else (d_list[0] if d_list else ptype)

        silk_lbls = []
        for lb in p_labels:
            if lb["level"] in (26, 29) and "ref" in lb["kind"].lower():
                silk_lbls.append({
                    **lb,
                    "x": lb["x"] * eff_scale,
                    "y": lb["y"] * eff_scale,
                    "height": lb["height"] * eff_scale,
                    "width": lb["width"] * eff_scale,
                })
        if not silk_lbls:
            silk_lbls = list(decal_silk_labels_map.get(decal_nm, []))

        part_fallback_map[ref] = {
            "parttype": ptype,
            "decal": decal_nm,
            "x": rx * eff_scale,
            "y": ry * eff_scale,
            "ori": ori,
            "mirror": mir,
            "silk_labels": silk_lbls,
        }

    return decal_layer1_map, decal_pads_map, part_fallback_map, misc_attrs


def _extract_normalized_attributes(comp: dict, extra_attrs: dict = None) -> dict:
    """部品の属性情報（PART CODE / PART NAME / PART DESC / Value / MAKER / SIZE / REMARK 等）を正規化して返す"""
    ignore_keys = {
        "refdes", "x", "y", "ori", "layer", "hassilk",
        "glued", "mirror", "alt", "clstid", "clstattr", "brotherid",
    }
    raw_merged = {}
    for src in (comp or {}, (comp or {}).get("Attributes") or {}, extra_attrs or {}):
        if not isinstance(src, dict):
            continue
        for k, v in src.items():
            if k == "Attributes":
                continue
            k_clean = " ".join(str(k).strip().split())
            k_low = k_clean.lower()
            if not k_clean or k_low in ignore_keys:
                continue
            v_clean = str(v if v is not None else "").strip()
            if k_low not in raw_merged or v_clean:
                raw_merged[k_low] = (k_clean, v_clean)
    return {k_low: (disp_k, val) for k_low, (disp_k, val) in raw_merged.items() if val != ""}


def _get_attr_value(norm_attrs: dict, target_key: str) -> str:
    """指定属性キー（大文字小文字・連続スペース不問）の値を取得する"""
    k_low = " ".join(target_key.strip().split()).lower()
    entry = norm_attrs.get(k_low)
    return entry[1] if entry else ""


def _is_unmounted_component(comp: dict, extra_attrs: dict = None) -> tuple[bool, str]:
    sources = [comp, comp.get("Attributes") or {}, extra_attrs or {}]
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k, v in src.items():
            if str(k).strip().lower() in ("value", "remark"):
                v_str = str(v or "").strip()
                if "open" in v_str.lower():
                    return True, f"{k}: {v_str}"
    return False, ""


def _transform_local_pt(lx: float, ly: float, is_mirror: bool, ori_deg: float, ox: float, oy: float):
    rad = math.radians(ori_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    rx = lx * cos_a - ly * sin_a
    ry = lx * sin_a + ly * cos_a
    if is_mirror:
        rx = -rx
    return ox + rx, oy + ry


def _transform_local_geom(geom, is_mirror: bool, ori_deg: float, ox: float, oy: float):
    if geom is None or geom.is_empty:
        return Polygon()
    g = geom
    if abs(ori_deg) > 1e-6:
        g = rotate(g, ori_deg, origin=(0.0, 0.0), use_radians=False)
    if is_mirror:
        g = scale(g, xfact=-1.0, yfact=1.0, origin=(0.0, 0.0))
    if abs(ox) > 1e-9 or abs(oy) > 1e-9:
        g = translate(g, xoff=ox, yoff=oy)
    if not g.is_valid:
        g = g.buffer(0)
    return g


def _build_component_enclosed_polygon(board_prims: list) -> Polygon:
    line_geoms = []
    explicit_polys = []

    for pr in board_prims:
        if pr["type"] == "CIRCLE":
            p_cir = Point(pr["cx"], pr["cy"]).buffer(pr["r"], resolution=18)
            if not p_cir.is_empty:
                explicit_polys.append(p_cir)
                line_geoms.append(p_cir.boundary)
        elif pr["type"] == "POLY":
            pts = pr["pts"]
            if len(pts) >= 2:
                line_geoms.append(LineString(pts))
            if pr.get("closed") and len(pts) >= 4:
                p = Polygon(pts)
                if not p.is_valid:
                    p = p.buffer(0)
                if not p.is_empty and p.area > 1e-6:
                    explicit_polys.append(p)

    polys = list(explicit_polys)
    if line_geoms:
        try:
            noded = unary_union(line_geoms)
            for face in polygonize(noded):
                if not face.is_valid:
                    face = face.buffer(0)
                if not face.is_empty and face.area > 1e-6:
                    polys.append(face)
        except Exception:
            pass

    if not polys:
        return Polygon()
    merged = unary_union(polys)
    if not merged.is_valid:
        merged = merged.buffer(0)
    return merged


# =========================================================
# 3. 幾何学的線分差分 & 部品関連パッド・シルク抽出ヘルパー
# =========================================================
def _split_unchanged_and_updated_paths(after_paths: list, before_paths: list, tol: float = 0.02):
    if not after_paths:
        return [], []
    if not before_paths:
        return [], after_paths

    after_geoms = [LineString(p) for p in after_paths if len(p) >= 2]
    before_geoms = [LineString(p) for p in before_paths if len(p) >= 2]
    if not after_geoms:
        return [], []
    if not before_geoms:
        return [], after_paths

    after_mls = MultiLineString(after_geoms)
    before_buf = unary_union(before_geoms).buffer(tol, cap_style=1, join_style=1)

    unchanged_geom = after_mls.intersection(before_buf)
    updated_geom = after_mls.difference(before_buf)

    return _iter_linestrings(unchanged_geom), _iter_linestrings(updated_geom)


def _promote_zone_segments_to_diff(same_paths: list, diff_paths: list, highlight_zone: Polygon):
    if not same_paths or highlight_zone is None or highlight_zone.is_empty:
        return same_paths, diff_paths

    if not highlight_zone.is_valid:
        highlight_zone = highlight_zone.buffer(0)

    same_geoms = [LineString(p) for p in same_paths if len(p) >= 2]
    if not same_geoms:
        return same_paths, diff_paths

    same_mls = MultiLineString(same_geoms)
    promoted_geom = same_mls.intersection(highlight_zone)
    if promoted_geom.is_empty:
        return same_paths, diff_paths

    remaining_geom = same_mls.difference(highlight_zone)
    new_same = _iter_linestrings(remaining_geom)
    new_diff = list(diff_paths) + _iter_linestrings(promoted_geom)
    return new_same, new_diff


def _build_updated_silk_highlight_zone(
    silk_paths: list,
    comp_silk_meta: list,
    updated_refs: set,
) -> Polygon:
    """
    更新された部品（updated_refs）に関係するシルクストローク群（RefDes文字・極性マーク・シルク枠）のみを抽出し、
    変更のない隣接部品のシルクを巻き込まないように領域を構築する。
    """
    if not silk_paths or not updated_refs or not comp_silk_meta:
        return Polygon()

    updated_label_polys = []
    other_label_polys = []
    updated_body_polys = []
    other_body_polys = []

    for meta_item in comp_silk_meta:
        ref = meta_item["ref"]
        is_upd = ref in updated_refs
        fp = meta_item.get("footprint_poly")
        lbl_boxes = meta_item.get("label_boxes") or []

        if fp is not None and not fp.is_empty:
            if is_upd:
                updated_body_polys.append(fp)
            else:
                other_body_polys.append(fp)
        for lb in lbl_boxes:
            if lb is not None and not lb.is_empty:
                if is_upd:
                    updated_label_polys.append(lb)
                else:
                    other_label_polys.append(lb)

    upd_lbl_union = unary_union(updated_label_polys) if updated_label_polys else Polygon()
    oth_lbl_union = unary_union(other_label_polys) if other_label_polys else Polygon()
    upd_body_union = unary_union(updated_body_polys) if updated_body_polys else Polygon()
    oth_body_union = unary_union(other_body_polys) if other_body_polys else Polygon()

    # 更新部品の周辺シルク枠・極性マーク検出領域（他部品の本体・パッド上は除外）
    courtyard_zone = Polygon()
    if not upd_body_union.is_empty:
        courtyard_zone = upd_body_union.buffer(0.65)
        if not oth_body_union.is_empty:
            courtyard_zone = courtyard_zone.difference(oth_body_union.buffer(0.15))

    line_geoms = [LineString(p) for p in silk_paths if len(p) >= 2]
    if not line_geoms:
        return Polygon()

    buffered_strokes = [ls.buffer(0.22, cap_style=1, join_style=1) for ls in line_geoms]
    merged_clusters = unary_union(buffered_strokes)
    cluster_polys = _iter_flat_polygons(merged_clusters)

    selected_zones = []
    if not upd_lbl_union.is_empty:
        selected_zones.append(upd_lbl_union)
    if not courtyard_zone.is_empty:
        selected_zones.append(courtyard_zone)

    for cl_poly in cluster_polys:
        c_pt = cl_poly.centroid
        # 1. 更新部品の RefDes ラベル領域に掛かる文字クラスタ全体を選択
        if not upd_lbl_union.is_empty and cl_poly.intersects(upd_lbl_union):
            if not oth_lbl_union.is_empty and oth_lbl_union.contains(c_pt) and not upd_lbl_union.contains(c_pt):
                continue
            selected_zones.append(cl_poly.buffer(0.05))
            continue

        # 2. 更新部品の周辺シルク枠・極性マークに掛かるクラスタを選択（他部品ラベル領域と重なるものは除外）
        if not courtyard_zone.is_empty and cl_poly.intersects(courtyard_zone):
            if not oth_lbl_union.is_empty and (oth_lbl_union.contains(c_pt) or cl_poly.intersects(oth_lbl_union)):
                continue
            selected_zones.append(cl_poly.buffer(0.05))

    if not selected_zones:
        return Polygon()
    res = unary_union(selected_zones)
    if not res.is_valid:
        res = res.buffer(0)
    return res


# =========================================================
# 4. 標準 2D CAD 用 DXF R12 (AC1009) ビルダー（黒 ACI=7 / 差分青 ACI=5）
# =========================================================
class DxfR12Builder:
    def __init__(self):
        self.layers = {"0": 7}
        self.entities = []
        self.min_x = float("inf")
        self.min_y = float("inf")
        self.max_x = float("-inf")
        self.max_y = float("-inf")

    def add_layer(self, name: str, aci_color: int = 7):
        self.layers[name] = aci_color

    def _track_pt(self, x: float, y: float):
        if x < self.min_x:
            self.min_x = x
        if y < self.min_y:
            self.min_y = y
        if x > self.max_x:
            self.max_x = x
        if y > self.max_y:
            self.max_y = y

    def add_line(self, layer: str, x1: float, y1: float, x2: float, y2: float, aci_color: int = 7):
        if math.hypot(x2 - x1, y2 - y1) < 1e-5:
            return
        self._track_pt(x1, y1)
        self._track_pt(x2, y2)
        self.entities.extend([
            "0", "LINE",
            "8", layer,
            "62", str(aci_color),
            "10", f"{x1:.4f}",
            "20", f"{y1:.4f}",
            "30", "0.0",
            "11", f"{x2:.4f}",
            "21", f"{y2:.4f}",
            "31", "0.0",
        ])

    def add_polyline_segments(self, layer: str, coords: list, aci_color: int = 7):
        for i in range(len(coords) - 1):
            self.add_line(layer, coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1], aci_color=aci_color)

    def add_circle(self, layer: str, cx: float, cy: float, r: float, aci_color: int = 7):
        if r < 1e-5:
            return
        self._track_pt(cx - r, cy - r)
        self._track_pt(cx + r, cy + r)
        self.entities.extend([
            "0", "CIRCLE",
            "8", layer,
            "62", str(aci_color),
            "10", f"{cx:.4f}",
            "20", f"{cy:.4f}",
            "30", "0.0",
            "40", f"{r:.4f}",
        ])

    def add_text(self, layer: str, text: str, x: float, y: float,
                 height: float = 0.8, rot_deg: float = 0.0, aci_color: int = 7):
        clean_txt = str(text).replace("\r", " ").replace("\n", " ").strip()
        if not clean_txt:
            return
        self._track_pt(x, y)
        y_pos = y - height * 0.5
        self.entities.extend([
            "0", "TEXT",
            "8", layer,
            "62", str(aci_color),
            "10", f"{x:.4f}",
            "20", f"{y_pos:.4f}",
            "30", "0.0",
            "40", f"{height:.4f}",
            "1", clean_txt,
            "50", f"{rot_deg:.2f}",
            "7", "STANDARD",
            "72", "1",
            "11", f"{x:.4f}",
            "21", f"{y_pos:.4f}",
            "31", "0.0",
        ])

    def to_bytes(self) -> bytes:
        ext_min_x = 0.0 if self.min_x == float("inf") else self.min_x
        ext_min_y = 0.0 if self.min_y == float("inf") else self.min_y
        ext_max_x = 100.0 if self.max_x == float("-inf") else self.max_x
        ext_max_y = 100.0 if self.max_y == float("-inf") else self.max_y

        out = [
            "0", "SECTION",
            "2", "HEADER",
            "9", "$ACADVER",
            "1", "AC1009",
            "9", "$EXTMIN",
            "10", f"{ext_min_x:.4f}",
            "20", f"{ext_min_y:.4f}",
            "30", "0.0",
            "9", "$EXTMAX",
            "10", f"{ext_max_x:.4f}",
            "20", f"{ext_max_y:.4f}",
            "30", "0.0",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "TABLES",
            "0", "TABLE",
            "2", "LTYPE",
            "70", "1",
            "0", "LTYPE",
            "2", "CONTINUOUS",
            "70", "0",
            "3", "Solid line",
            "72", "65",
            "73", "0",
            "40", "0.0",
            "0", "ENDTAB",
            "0", "TABLE",
            "2", "LAYER",
            "70", str(len(self.layers)),
        ]
        for lname, color in self.layers.items():
            out.extend([
                "0", "LAYER",
                "2", lname,
                "70", "0",
                "62", str(color),
                "6", "CONTINUOUS",
            ])
        out.extend([
            "0", "ENDTAB",
            "0", "TABLE",
            "2", "STYLE",
            "70", "1",
            "0", "STYLE",
            "2", "STANDARD",
            "70", "0",
            "40", "0.0",
            "41", "1.0",
            "50", "0.0",
            "71", "0",
            "42", "2.5",
            "3", "txt",
            "4", "",
            "0", "ENDTAB",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "BLOCKS",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "ENTITIES",
        ])
        out.extend(self.entities)
        out.extend([
            "0", "ENDSEC",
            "0", "EOF",
            "",
        ])
        return "\r\n".join(out).encode("cp932", errors="replace")


# =========================================================
# 5. 単一ジョブの子基板実装図データ＆部品リスト抽出
# =========================================================
def _extract_single_job_views(hm, job_id: str, structured_hint: dict = None, mirror_bottom: bool = True) -> dict:
    raw_files, raw_params = hm.load_raw_files_as_upload_mocks(job_id)
    if not raw_files or not raw_files.get("asc"):
        raise ValueError(f"ジョブ `{job_id}` の保存済みZIP内にASCファイルが見つかりませんでした。")

    structured = structured_hint if (
        structured_hint and structured_hint.get("job_meta", {}).get("job_id") == job_id
    ) else hm.load_structured_data(job_id)

    params = dict((structured or {}).get("job_meta", {}).get("params") or {})
    if raw_params:
        params.update(raw_params)

    ox = float(params.get("offset_x", -100.0))
    oy = float(params.get("offset_y", -100.0))
    px = int(params.get("panels_x", 1))
    py = int(params.get("panels_y", 1))
    vv = int(params.get("vcut_v", 0))
    vh = int(params.get("vcut_h", 0))
    factory = params.get("factory", "秋田")

    board = build_board_data(
        asc_file=_clone_file(raw_files.get("asc")),
        outline_file=_clone_file(raw_files.get("outline")),
        offset_x=ox,
        offset_y=oy,
        panels_x=px,
        panels_y=py,
        vcut_v=vv,
        vcut_h=vh,
        factory=factory,
    )

    decal_l1_map, decal_pads_map, part_fb_map, misc_attr_map = _parse_asc_decals_pads_and_attrs(
        raw_files.get("asc"), board.components
    )

    tooling_types = {"PG", "TEST-VCUT", "CMKPG"}
    comp_dict = board.components or {}

    valid_comp_pts = []
    for ref, c in comp_dict.items():
        pt_nm = str(c.get("PartType", "")).upper()
        dc_nm = str(c.get("Decal", "")).upper()
        if pt_nm not in tooling_types and dc_nm not in tooling_types:
            valid_comp_pts.append(Point(float(c.get("X", 0.0)), float(c.get("Y", 0.0))))

    # 外形ガーバーを直接パースして円弧（G02/G03）を含む中心線を取得
    ol_center_lines = []
    if raw_files.get("outline") is not None:
        raw_ol_chains = _parse_gerber_to_centerlines(raw_files.get("outline"))
        for ch in raw_ol_chains:
            shifted = [(pt[0] + ox, pt[1] + oy) for pt in ch]
            if len(shifted) >= 2:
                ls = LineString(shifted)
                if ls.length > 1e-5:
                    ol_center_lines.append(ls)

    base_poly = None
    ref_child_poly = None
    if getattr(board, "child_polys", None):
        if valid_comp_pts:
            ref_child_poly = max(
                board.child_polys,
                key=lambda cp: sum(1 for pt in valid_comp_pts if cp.buffer(0.5).contains(pt)),
            )
        else:
            ref_child_poly = board.child_polys[0]

    # 円弧付き外形線から子基板ポリゴンを再構築（面付け時は ref_child_poly に一致する1枚を選択）
    if ol_center_lines:
        try:
            ol_faces = [f for f in polygonize(unary_union(ol_center_lines)) if not f.is_empty and f.area > 1.0]
        except Exception:
            ol_faces = []
        if ol_faces:
            if ref_child_poly is not None and not ref_child_poly.is_empty:
                # 面積・重なりが基準子基板と最も一致する円弧付き面を採用
                base_poly = max(
                    ol_faces,
                    key=lambda f: f.intersection(ref_child_poly).area / max(f.union(ref_child_poly).area, 1e-6),
                )
            elif valid_comp_pts:
                base_poly = max(
                    ol_faces,
                    key=lambda f: (sum(1 for pt in valid_comp_pts if f.buffer(0.5).contains(pt)), f.area),
                )
            else:
                base_poly = max(ol_faces, key=lambda f: f.area)

    if base_poly is None or base_poly.is_empty:
        base_poly = ref_child_poly

    if (base_poly is None or base_poly.is_empty) and getattr(board, "outline_lines", None):
        faces = list(polygonize(unary_union(board.outline_lines)))
        if faces:
            base_poly = max(
                faces,
                key=lambda cp: (sum(1 for pt in valid_comp_pts if cp.buffer(0.5).contains(pt)), cp.area),
            )

    if base_poly is None or base_poly.is_empty:
        if not valid_comp_pts:
            raise ValueError("子基板外形および部品座標を特定できませんでした。")
        xs = [p.x for p in valid_comp_pts]
        ys = [p.y for p in valid_comp_pts]
        base_poly = box(min(xs) - 3.0, min(ys) - 3.0, max(xs) + 3.0, max(ys) + 3.0)

    if not base_poly.is_valid:
        base_poly = base_poly.buffer(0)

    slits_in_board = [
        s for s in (getattr(board, "slit_polys", None) or [])
        if s is not None and not s.is_empty and s.intersection(base_poly).area > 1e-4
    ]
    effective_board_poly = base_poly.difference(unary_union(slits_in_board)) if slits_in_board else base_poly
    if not effective_board_poly.is_valid:
        effective_board_poly = effective_board_poly.buffer(0)

    min_x, min_y, max_x, max_y = effective_board_poly.bounds
    width = max_x - min_x
    height = max_y - min_y

    # 基板外形線：円弧付きガーバー中心線を子基板領域でクリップして優先採用
    raw_board_outline_paths = []
    if ol_center_lines:
        clip_ol_zone = base_poly.buffer(0.15)
        ol_clipped = MultiLineString(ol_center_lines).intersection(clip_ol_zone)
        raw_board_outline_paths = _iter_linestrings(ol_clipped)

    if not raw_board_outline_paths:
        raw_board_outline_paths = _iter_linestrings(effective_board_poly.boundary)
        if getattr(board, "outline_lines", None):
            inner_zone = base_poly.buffer(-0.02)
            boundary_guard = effective_board_poly.boundary.buffer(0.01)
            if not inner_zone.is_empty:
                for ol_line in board.outline_lines:
                    if ol_line.intersects(inner_zone):
                        rem = ol_line.intersection(inner_zone).difference(boundary_guard)
                        raw_board_outline_paths.extend(_iter_linestrings(rem))

    select_zone = base_poly.buffer(1.0)
    side_data = {
        "Top": {
            "comp_items": [],
            "mask_polys": [],
            "pad_polys": [],
            "ref_pad_map": {},
            "comp_silk_meta": [],
            "refdes_items": [],
        },
        "Bottom": {
            "comp_items": [],
            "mask_polys": [],
            "pad_polys": [],
            "ref_pad_map": {},
            "comp_silk_meta": [],
            "refdes_items": [],
        },
    }
    part_rows = []
    part_state_lookup = {}

    for ref, comp in comp_dict.items():
        fb = part_fb_map.get(ref, {})
        ptype = str(comp.get("PartType") or fb.get("parttype") or "")
        decal = str(comp.get("Decal") or fb.get("decal") or "")
        if ptype.upper() in tooling_types or decal.upper() in tooling_types:
            continue

        cx = float(comp.get("X", fb.get("x", 0.0)))
        cy = float(comp.get("Y", fb.get("y", 0.0)))
        if not select_zone.contains(Point(cx, cy)):
            continue

        ori = float(comp.get("Ori", fb.get("ori", 0.0)))
        layer_str = str(comp.get("Layer", "")).strip().lower()
        is_bottom = (layer_str == "bottom") or (not layer_str and fb.get("mirror", False))
        mounted_side = "Bottom" if is_bottom else "Top"
        opposite_side = "Top" if is_bottom else "Bottom"

        extra_m = misc_attr_map.get(ref)
        is_open, _ = _is_unmounted_component(comp, extra_m)
        norm_attrs = _extract_normalized_attributes(comp, extra_m)
        l1_local_prims = decal_l1_map.get(decal, [])
        d_pads = decal_pads_map.get(decal, {})

        mnt_local_pad = d_pads.get("mounted")
        opp_local_pad = d_pads.get("opposite")
        mnt_board_pad = Polygon()
        opp_board_pad = Polygon()

        if mnt_local_pad is not None and not mnt_local_pad.is_empty:
            mnt_board_pad = _transform_local_geom(mnt_local_pad, is_bottom, ori, cx, cy)
            side_data[mounted_side]["pad_polys"].append(mnt_board_pad)
            side_data[mounted_side]["ref_pad_map"][ref] = mnt_board_pad
        if opp_local_pad is not None and not opp_local_pad.is_empty:
            opp_board_pad = _transform_local_geom(opp_local_pad, is_bottom, ori, cx, cy)
            side_data[opposite_side]["pad_polys"].append(opp_board_pad)
            side_data[opposite_side]["ref_pad_map"][ref] = opp_board_pad

        local_x = round(cx - min_x, 3)
        local_y = round(cy - min_y, 3)
        disp_x = round(cx, 3)
        disp_y = round(cy, 3)
        norm_ori = round(ori % 360.0, 2)
        if abs(norm_ori - 360.0) < 1e-2:
            norm_ori = 0.0

        row_dict = {
            "RefDes": ref,
            "PART CODE": _get_attr_value(norm_attrs, "PART CODE"),
            "PART NAME": _get_attr_value(norm_attrs, "PART NAME"),
            "PART DESC": _get_attr_value(norm_attrs, "PART DESC"),
            "Value": _get_attr_value(norm_attrs, "Value"),
            "MAKER": _get_attr_value(norm_attrs, "MAKER"),
            "SIZE": _get_attr_value(norm_attrs, "SIZE"),
            "X": disp_x,
            "Y": disp_y,
            "Ori": norm_ori,
            "Layer": mounted_side,
            "REMARK": _get_attr_value(norm_attrs, "REMARK"),
        }
        part_rows.append(row_dict)

        part_state_lookup[ref] = {
            "side": mounted_side,
            "is_open": is_open,
            "decal": decal,
            "x": local_x,
            "y": local_y,
            "disp_x": disp_x,
            "disp_y": disp_y,
            "ori": norm_ori,
            "attrs": norm_attrs,
            "row": row_dict,
        }

        transformed_prims = []
        for pr in l1_local_prims:
            if pr["type"] == "CIRCLE":
                tcx, tcy = _transform_local_pt(pr["cx"], pr["cy"], is_bottom, ori, cx, cy)
                transformed_prims.append({"type": "CIRCLE", "cx": tcx, "cy": tcy, "r": pr["r"]})
            elif pr["type"] == "POLY":
                t_pts = [_transform_local_pt(px_i, py_i, is_bottom, ori, cx, cy) for px_i, py_i in pr["pts"]]
                transformed_prims.append({"type": "POLY", "pts": t_pts, "closed": pr["closed"]})

        enclosed = _build_component_enclosed_polygon(transformed_prims) if transformed_prims else Polygon()

        fp_parts = [g for g in (enclosed, mnt_board_pad) if g is not None and not g.is_empty]
        if not fp_parts:
            fp_parts = [Point(cx, cy).buffer(0.6)]
        footprint_poly = unary_union(fp_parts)

        for s_target, target_lvl in (("Top", 26), ("Bottom", 29)):
            lbl_boxes = []
            for lb in fb.get("silk_labels", []):
                if lb["level"] == target_lvl:
                    lbl_boxes.append(_build_label_bbox_on_board(ref, lb, is_bottom, ori, cx, cy))
            if s_target == mounted_side or lbl_boxes:
                side_data[s_target]["comp_silk_meta"].append({
                    "ref": ref,
                    "footprint_poly": footprint_poly if s_target == mounted_side else opp_board_pad,
                    "label_boxes": lbl_boxes,
                })

        if is_open or not transformed_prims:
            continue

        side_data[mounted_side]["comp_items"].append({
            "ref": ref,
            "prims": transformed_prims,
        })
        if not enclosed.is_empty:
            side_data[mounted_side]["mask_polys"].append(enclosed)
        side_data[mounted_side]["refdes_items"].append({"ref": ref, "text": ref, "x": cx, "y": cy})

    views = {}
    side_configs = {
        "Top": (raw_files.get("top_silk"), False),
        "Bottom": (raw_files.get("bot_silk"), mirror_bottom),
    }

    for side_key, (silk_f, do_mirror_x) in side_configs.items():
        mpolys = side_data[side_key]["mask_polys"]
        trim_union = unary_union(mpolys) if mpolys else Polygon()
        if not trim_union.is_empty and not trim_union.is_valid:
            trim_union = trim_union.buffer(0)

        pad_paths = []
        raw_pads_list = side_data[side_key]["pad_polys"]
        if raw_pads_list:
            merged_pads = unary_union(raw_pads_list)
            if not merged_pads.is_valid:
                merged_pads = merged_pads.buffer(0)
            clipped_pads = merged_pads.intersection(effective_board_poly)
            if not clipped_pads.is_empty:
                pad_contour = clipped_pads.boundary
                if not trim_union.is_empty:
                    pad_contour = pad_contour.difference(trim_union.buffer(1e-4))
                if not pad_contour.is_empty:
                    pad_paths = _iter_linestrings(pad_contour.simplify(0.0015, preserve_topology=True))

        silk_paths = _extract_clipped_silk_centerlines(silk_f, ox, oy, effective_board_poly, trim_union)

        def _map_pt(x_val: float, y_val: float, _mir=do_mirror_x):
            nx = (max_x - x_val) if _mir else (x_val - min_x)
            ny = y_val - min_y
            return nx, ny

        def _map_paths(paths_list):
            return [[_map_pt(pt[0], pt[1]) for pt in path] for path in paths_list]

        def _map_poly(poly_obj):
            if poly_obj is None or poly_obj.is_empty:
                return Polygon()
            g = translate(poly_obj, xoff=-min_x, yoff=-min_y)
            if do_mirror_x:
                g = scale(g, xfact=-1.0, yfact=1.0, origin=(width / 2.0, 0.0))
            if not g.is_valid:
                g = g.buffer(0)
            return g

        mapped_comp_items = []
        for c_item in side_data[side_key]["comp_items"]:
            m_prims = []
            for pr in c_item["prims"]:
                if pr["type"] == "CIRCLE":
                    mcx, mcy = _map_pt(pr["cx"], pr["cy"])
                    m_prims.append({"type": "CIRCLE", "cx": mcx, "cy": mcy, "r": pr["r"]})
                elif pr["type"] == "POLY":
                    m_prims.append({
                        "type": "POLY",
                        "pts": [_map_pt(pt[0], pt[1]) for pt in pr["pts"]],
                    })
            mapped_comp_items.append({
                "ref": c_item["ref"],
                "prims": m_prims,
            })

        mapped_refdes = [
            {
                "ref": item["ref"],
                "text": item["text"],
                "x": _map_pt(item["x"], item["y"])[0],
                "y": _map_pt(item["x"], item["y"])[1],
            }
            for item in side_data[side_key]["refdes_items"]
        ]

        mapped_ref_pad_map = {
            r_k: _map_poly(p_g) for r_k, p_g in side_data[side_key]["ref_pad_map"].items()
        }

        mapped_silk_meta = []
        for sm in side_data[side_key]["comp_silk_meta"]:
            mapped_silk_meta.append({
                "ref": sm["ref"],
                "footprint_poly": _map_poly(sm["footprint_poly"]),
                "label_boxes": [_map_poly(lb) for lb in sm["label_boxes"]],
            })

        views[side_key] = {
            "mirrored": do_mirror_x,
            "board_outline": _map_paths(raw_board_outline_paths),
            "pads": _map_paths(pad_paths),
            "silk": _map_paths(silk_paths),
            "comp_items": mapped_comp_items,
            "refdes": mapped_refdes,
            "ref_pad_map": mapped_ref_pad_map,
            "comp_silk_meta": mapped_silk_meta,
        }

    return {
        "width": width,
        "height": height,
        "views": views,
        "part_rows": part_rows,
        "part_state_lookup": part_state_lookup,
    }


def _evaluate_component_changes(ref: str, after_lookup: dict, before_lookup: dict) -> tuple[bool, set]:
    """
    比較元バージョンとの差分を判定し、(更新有無, 水色ハイライト対象列名セット) を返す。
    """
    if not before_lookup:
        return False, set()
    a_st = after_lookup.get(ref)
    b_st = before_lookup.get(ref)
    if a_st is None:
        return False, set()

    # 新規追加部品は全列を水色ハイライト対象とする
    if b_st is None:
        return True, set(PART_LIST_COLUMNS)

    changed_cols = set()
    is_updated = False

    if b_st["is_open"] != a_st["is_open"]:
        is_updated = True
    if b_st["decal"] != a_st["decal"]:
        is_updated = True

    a_row = a_st["row"]
    b_row = b_st["row"]

    # 表示対象テキスト列の比較
    for col in ("PART CODE", "PART NAME", "PART DESC", "Value", "MAKER", "SIZE", "Layer", "REMARK"):
        if str(a_row.get(col, "")).strip() != str(b_row.get(col, "")).strip():
            changed_cols.add(col)
            is_updated = True

    # 座標（X, Y）・角度（Ori）の比較
    if abs(a_st["x"] - b_st["x"]) > 0.02 or abs(a_st["disp_x"] - b_st["disp_x"]) > 0.02:
        changed_cols.add("X")
        is_updated = True
    if abs(a_st["y"] - b_st["y"]) > 0.02 or abs(a_st["disp_y"] - b_st["disp_y"]) > 0.02:
        changed_cols.add("Y")
        is_updated = True
    if abs(((a_st["ori"] - b_st["ori"] + 180.0) % 360.0) - 180.0) > 0.1:
        changed_cols.add("Ori")
        is_updated = True

    # 12列以外のASC属性（*MISC*内の独自属性等）が変わった場合も検出
    a_attrs = a_st.get("attrs") or {}
    b_attrs = b_st.get("attrs") or {}
    for k_low in set(a_attrs.keys()) | set(b_attrs.keys()):
        if a_attrs.get(k_low, ("", ""))[1] != b_attrs.get(k_low, ("", ""))[1]:
            is_updated = True
            break

    # デカール変更やその他属性のみ変わった場合は RefDes 列を水色にして行の変化を明示
    if is_updated and not changed_cols:
        changed_cols.add("RefDes")

    return is_updated, changed_cols


# =========================================================
# 6. 差分強調（青色 ACI=5）付き実装図バンドル＆部品リスト生成
# =========================================================
def build_assembly_drawing_bundle(hm, job_id: str, structured: dict,
                                  mirror_bottom: bool = True,
                                  include_refdes: bool = False,
                                  before_job_id: str = None) -> dict:
    after_data = _extract_single_job_views(hm, job_id, structured_hint=structured, mirror_bottom=mirror_bottom)
    before_data = (
        _extract_single_job_views(hm, before_job_id, structured_hint=None, mirror_bottom=mirror_bottom)
        if before_job_id else None
    )

    after_lookup = after_data["part_state_lookup"]
    before_lookup = before_data["part_state_lookup"] if before_data else {}

    updated_refs = set()
    diff_cells_by_ref = {}
    for row in after_data["part_rows"]:
        ref = row["RefDes"]
        if before_data is None:
            diff_cells_by_ref[ref] = set()
        else:
            is_upd, ch_cols = _evaluate_component_changes(ref, after_lookup, before_lookup)
            diff_cells_by_ref[ref] = ch_cols
            if is_upd:
                updated_refs.add(ref)

    width = after_data["width"]
    height = after_data["height"]

    # 各面の図形を「変更なし（黒：ACI 7）」と「前回からの更新・追加（青：ACI 5）」に分離
    diff_views = {}
    for side_key in ("Top", "Bottom"):
        a_view = after_data["views"][side_key]
        b_view = before_data["views"][side_key] if before_data else None

        if b_view is None:
            ol_same, ol_diff = a_view["board_outline"], []
            pad_same, pad_diff = a_view["pads"], []
            silk_same, silk_diff = a_view["silk"], []
            comp_same = [pr for item in a_view["comp_items"] for pr in item["prims"]]
            comp_diff = []
            ref_same = list(a_view["refdes"])
            ref_diff = []
        else:
            ol_same, ol_diff = _split_unchanged_and_updated_paths(
                a_view["board_outline"], b_view["board_outline"], tol=0.02
            )

            # 1. 更新部品の「実装部品外形」を青色へ
            comp_same, comp_diff = [], []
            for item in a_view["comp_items"]:
                if item["ref"] in updated_refs:
                    comp_diff.extend(item["prims"])
                else:
                    comp_same.extend(item["prims"])

            # 2. 更新部品に関係する「部品パッド」のみを青色へ
            pad_same, pad_diff = list(a_view["pads"]), []
            upd_pad_polys = [
                a_view["ref_pad_map"][r]
                for r in updated_refs
                if r in a_view["ref_pad_map"] and not a_view["ref_pad_map"][r].is_empty
            ]
            if upd_pad_polys:
                upd_pad_zone = unary_union(upd_pad_polys).buffer(0.03)
                pad_same, pad_diff = _promote_zone_segments_to_diff(pad_same, pad_diff, upd_pad_zone)

            # 3. 更新部品に関係する「シルク（RefDes文字・極性マーク・シルク枠）」のみを青色へ
            silk_same, silk_diff = list(a_view["silk"]), []
            upd_silk_zone = _build_updated_silk_highlight_zone(
                silk_same, a_view["comp_silk_meta"], updated_refs
            )
            if not upd_silk_zone.is_empty:
                silk_same, silk_diff = _promote_zone_segments_to_diff(silk_same, silk_diff, upd_silk_zone)

            # 4. ASC部品番号テキスト（REFDES層）も更新部品は青色へ
            ref_same, ref_diff = [], []
            for rd in a_view["refdes"]:
                if rd["ref"] in updated_refs:
                    ref_diff.append(rd)
                else:
                    ref_same.append(rd)

        diff_views[side_key] = {
            "mirrored": a_view["mirrored"],
            "board_outline_same": ol_same,
            "board_outline_diff": ol_diff,
            "pad_same": pad_same,
            "pad_diff": pad_diff,
            "silk_same": silk_same,
            "silk_diff": silk_diff,
            "comp_same": comp_same,
            "comp_diff": comp_diff,
            "refdes_same": ref_same,
            "refdes_diff": ref_diff,
        }

    # DXF バイト列の生成（変更なし: ACI=7 黒 / 更新箇所: ACI=5 青）
    has_diff = before_data is not None

    def _populate_dxf(builder: DxfR12Builder, v_dict: dict, x_shift: float = 0.0, title_label: str = ""):
        builder.add_layer("BOARD_OUTLINE", 7)
        builder.add_layer("PAD", 7)
        builder.add_layer("SILK", 7)
        builder.add_layer("COMP_OUTLINE", 7)
        if include_refdes:
            builder.add_layer("REFDES", 7)

        if has_diff:
            builder.add_layer("BOARD_OUTLINE_DIFF", 5)
            builder.add_layer("PAD_DIFF", 5)
            builder.add_layer("SILK_DIFF", 5)
            builder.add_layer("COMP_OUTLINE_DIFF", 5)
            if include_refdes:
                builder.add_layer("REFDES_DIFF", 5)

        if title_label:
            builder.add_layer("VIEW_LABEL", 7)
            builder.add_text("VIEW_LABEL", title_label, x_shift + width / 2.0, -3.5, height=2.2, aci_color=7)

        for path in v_dict["board_outline_same"]:
            builder.add_polyline_segments("BOARD_OUTLINE", [(x + x_shift, y) for x, y in path], aci_color=7)
        for path in v_dict["pad_same"]:
            builder.add_polyline_segments("PAD", [(x + x_shift, y) for x, y in path], aci_color=7)
        for path in v_dict["silk_same"]:
            builder.add_polyline_segments("SILK", [(x + x_shift, y) for x, y in path], aci_color=7)
        for pr in v_dict["comp_same"]:
            if pr["type"] == "CIRCLE":
                builder.add_circle("COMP_OUTLINE", pr["cx"] + x_shift, pr["cy"], pr["r"], aci_color=7)
            elif pr["type"] == "POLY":
                builder.add_polyline_segments("COMP_OUTLINE", [(x + x_shift, y) for x, y in pr["pts"]], aci_color=7)
        if include_refdes:
            for rd in v_dict["refdes_same"]:
                builder.add_text("REFDES", rd["text"], rd["x"] + x_shift, rd["y"], height=0.7, aci_color=7)

        for path in v_dict["board_outline_diff"]:
            builder.add_polyline_segments("BOARD_OUTLINE_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for path in v_dict["pad_diff"]:
            builder.add_polyline_segments("PAD_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for path in v_dict["silk_diff"]:
            builder.add_polyline_segments("SILK_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for pr in v_dict["comp_diff"]:
            if pr["type"] == "CIRCLE":
                builder.add_circle("COMP_OUTLINE_DIFF", pr["cx"] + x_shift, pr["cy"], pr["r"], aci_color=5)
            elif pr["type"] == "POLY":
                builder.add_polyline_segments("COMP_OUTLINE_DIFF", [(x + x_shift, y) for x, y in pr["pts"]], aci_color=5)
        if include_refdes:
            for rd in v_dict["refdes_diff"]:
                builder.add_text("REFDES_DIFF", rd["text"], rd["x"] + x_shift, rd["y"], height=0.7, aci_color=5)

    dxf_top = DxfR12Builder()
    _populate_dxf(dxf_top, diff_views["Top"])

    dxf_bot = DxfR12Builder()
    _populate_dxf(dxf_bot, diff_views["Bottom"])

    gap_x = max(15.0, round(width * 0.25, 1))
    dxf_both = DxfR12Builder()
    _populate_dxf(dxf_both, diff_views["Top"], x_shift=0.0, title_label="TOP VIEW")
    bot_title = "BOTTOM VIEW (MIRRORED)" if mirror_bottom else "BOTTOM VIEW (THROUGH)"
    _populate_dxf(dxf_both, diff_views["Bottom"], x_shift=width + gap_x, title_label=bot_title)

    n_total = len(after_data["part_rows"])
    n_open = sum(1 for st_v in after_lookup.values() if st_v.get("is_open"))
    n_mounted = n_total - n_open

    return {
        "width": width,
        "height": height,
        "has_diff": has_diff,
        "updated_refs": updated_refs,
        "updated_comp_count": len(updated_refs),
        "n_mounted": n_mounted,
        "n_open": n_open,
        "views": diff_views,
        "part_rows": after_data["part_rows"],
        "diff_cells_by_ref": diff_cells_by_ref,
        "dxf_top_bytes": dxf_top.to_bytes(),
        "dxf_bot_bytes": dxf_bot.to_bytes(),
        "dxf_both_bytes": dxf_both.to_bytes(),
    }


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

    all_jobs = hm.list_jobs(limit=1000)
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
            sel_diff_jid = "NONE"
        else:
            ver_jobs = grouped[sel_diff_board]
            ver_ids = [j["job_id"] for j in ver_jobs]
            ver_map = {j["job_id"]: j for j in ver_jobs}
            def_v_idx = (
                ver_ids.index(default_job_id)
                if (sel_diff_board == default_board and default_job_id in ver_ids)
                else 0
            )
            sel_diff_jid = st.selectbox(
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

    if "_assy_dxf_cache" not in st.session_state:
        st.session_state["_assy_dxf_cache"] = {}
    if "_assy_dxf_last_key" not in st.session_state:
        st.session_state["_assy_dxf_last_key"] = {}

    cache_store = st.session_state["_assy_dxf_cache"]
    last_key_map = st.session_state["_assy_dxf_last_key"]
    cache_key = ("v7_arc_botfix", current_job_id, before_jid_arg, mirror_bottom, include_refdes)

    if gen_clicked:
        with st.spinner("子基板の切り出し・前回バージョンとの属性/図形差分抽出・DXF生成を実行中..."):
            try:
                cache_store[cache_key] = build_assembly_drawing_bundle(
                    hm,
                    current_job_id,
                    current_structured,
                    mirror_bottom=mirror_bottom,
                    include_refdes=include_refdes,
                    before_job_id=before_jid_arg,
                )
                last_key_map[current_job_id] = cache_key
            except Exception as exc:
                st.error(f"✖ 実装図の生成中にエラーが発生しました: {exc}")
                return

    bundle = cache_store.get(cache_key)
    is_stale = False
    if not bundle and current_job_id in last_key_map:
        bundle = cache_store.get(last_key_map[current_job_id])
        if bundle:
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