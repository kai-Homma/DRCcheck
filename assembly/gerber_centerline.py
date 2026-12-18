"""
assembly/gerber_centerline.py
=============================
ファイル操作・ポリゴン展開ユーティリティおよび
RS-274X ガーバー中心線（線幅なし1本線・円弧 G02/G03 & G74/G75 対応）パーサー
"""

import io
import re
import math
from shapely.geometry import Polygon, LineString, MultiLineString
from shapely.affinity import translate

from data_parser import parse_gerber_to_polygons
from geom_utils import iter_flat_polygons, iter_linestrings


class _SafeBytesFile(io.BytesIO):
    """ファイルポインタ干渉を防ぐ独立BytesIOラッパー"""
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name


def clone_file(file_obj):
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


def decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("cp932", errors="ignore")


def _parse_gerber_coord_val(
    val_str: str,
    int_digits: int,
    dec_digits: int,
    zero_omit: str,
    unit_scale: float,
) -> float:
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


def _sample_gerber_arc_pts(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    ioff: float,
    joff: float,
    cw: bool,
    multi_quad: bool,
) -> list:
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


def parse_gerber_to_centerlines(gerber_file) -> list:
    """RS-274X ガーバーからアパーチャ太さを持たない1D中心線座標リスト群を抽出する"""
    safe_f = clone_file(gerber_file)
    if safe_f is None:
        return []

    text = decode_text_bytes(safe_f.getvalue())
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


def extract_clipped_silk_centerlines(
    silk_file,
    offset_x: float,
    offset_y: float,
    child_board_poly: Polygon,
    trim_mask_poly: Polygon,
) -> list:
    safe_f = clone_file(silk_file)
    if safe_f is None:
        return []

    raw_chains = parse_gerber_to_centerlines(safe_f)
    if not raw_chains:
        fallback_geom = parse_gerber_to_polygons(clone_file(silk_file))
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
        return iter_linestrings(lines_fb)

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

    return iter_linestrings(clipped)
