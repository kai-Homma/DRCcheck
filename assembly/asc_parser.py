"""
assembly/asc_parser.py
======================
PADS ASC パーサー（Layer 1 部品外形・ピン別パッドスタック・シルクRefDesラベル・*MISC*属性）および
PADS仕様準拠のローカル座標変換（Rotate -> MirrorX -> Translate）・未実装判定ヘルパー
"""

import re
import math
from shapely.geometry import Polygon, LineString, Point, box
from shapely.affinity import scale, rotate, translate
from shapely.ops import unary_union, polygonize

from assembly.gerber_centerline import clone_file, decode_text_bytes
from geom_utils import transform_pads_point, transform_pads_geom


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


def _sample_pads_arc(
    x0: float,
    y0: float,
    beg_tenths: float,
    delta_tenths: float,
    min_x: float,
    min_y: float,
    max_x: float,
    max_y: float,
) -> list:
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


def build_label_bbox_on_board(
    ref_text: str,
    lbl_info: dict,
    part_mirror: bool,
    part_ori: float,
    part_x: float,
    part_y: float,
) -> Polygon:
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


def parse_asc_decals_pads_and_attrs(asc_file_obj, board_components: dict):
    """
    ASCから以下を抽出して返す:
      - decal_layer1_map: {decal_name: [Layer 1 外形プリミティブ]} (mm単位)
      - decal_pads_map:   {decal_name: {"mounted": Polygon, "opposite": Polygon}} (mm単位ローカル座標)
      - part_fallback_map:{refdes: {"decal": str, "mirror": bool, "ori": float, "x": float, "y": float, "silk_labels": [...]}}
      - misc_attr_map:    {refdes: {attr_name: attr_val}}
    """
    safe_f = clone_file(asc_file_obj)
    if safe_f is None:
        return {}, {}, {}, {}

    text = decode_text_bytes(safe_f.getvalue())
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


# =========================================================
# 3. 部品属性正規化・未実装判定・ローカル座標変換ヘルパー
# =========================================================
def extract_normalized_attributes(comp: dict, extra_attrs: dict = None) -> dict:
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


def get_attr_value(norm_attrs: dict, target_key: str) -> str:
    """指定属性キー（大文字小文字・連続スペース不問）の値を取得する"""
    k_low = " ".join(target_key.strip().split()).lower()
    entry = norm_attrs.get(k_low)
    return entry[1] if entry else ""


def is_unmounted_component(comp: dict, extra_attrs: dict = None) -> tuple[bool, str]:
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


def transform_local_pt(lx: float, ly: float, is_mirror: bool, ori_deg: float, ox: float, oy: float):
    return transform_pads_point(lx, ly, is_mirror=is_mirror, ori_deg=ori_deg, ox=ox, oy=oy)


def transform_local_geom(geom, is_mirror: bool, ori_deg: float, ox: float, oy: float):
    return transform_pads_geom(geom, is_mirror=is_mirror, ori_deg=ori_deg, ox=ox, oy=oy)


def build_component_enclosed_polygon(board_prims: list) -> Polygon:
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
