import math
import itertools
import pandas as pd
from shapely.geometry import Polygon, Point, LineString, box
from shapely.affinity import rotate, translate
from shapely.ops import unary_union, polygonize
from config import (
    NON_MOUNT_CATEGORIES,
    RCGMARK_PREFIX,
    SMD_KEEPOUT_BL_MM,
    SMD_KEEPOUT_BR_MM,
)
from asc_parser import ensure_asc_parsed
from geom_utils import iter_flat_polygons, transform_pads_geom

# ==========================================
# 部品配置ルール固有の規定値・判定定数
# ==========================================
REQUIRED_RCGMARK_DECAL = "RCGMARK1"

PG_EDGE_MIN_MM = 4.0
PG_EDGE_MAX_MM = 50.0
PG_REQUIRED_DIM_COUNT = 2

RCGMARK_EDGE_Y_MIN_MM = 7.0
TEST_POINT_MIN_PITCH_MM = 2.5
SMALL_2PAD_MAX_LENGTH_MM = 2.1

PLACEMENT_GRID_SIZE_MM = 0.05
PLACEMENT_GRID_TOL_MM = 0.001
PLACEMENT_PANEL_EDGE_MIN_MM = 5.0

VCUT_CLEARANCE_DEFAULT_MM = 1.5
VCUT_CLEARANCE_RES_V_MM = 5.0
VCUT_CLEARANCE_RES_H_MM = 5.0
VCUT_CLEARANCE_CAP_V_MM = 5.0
VCUT_CLEARANCE_CAP_H_MM = 10.0

INTER_COMP_CLEARANCE_MM = 0.5
SHIELD_PAIR_CLEARANCE_MM = 0.3

# 部品外形ポリゴンの対象層（レジスト層 Level 21 は除外）
COMPONENT_OUTLINE_LEVELS = (0, 1, 11)

# 部品本体外側に独立配置された1ピンマーク等の補助図形を除外する判定定数
OUTLINE_AUX_MARK_MAX_SIZE_MM = 1.5
OUTLINE_AUX_MARK_MAX_AREA_RATIO = 0.25
OUTLINE_AUX_MARK_TERM_MARGIN_MM = 0.05


def _fmt(name, status, summary, errors=None, error_pts=None, details_df=None, error_pt_texts=None):
    """共通ルール結果フォーマット"""
    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": errors or [],
        "error_pts": error_pts or [],
        "error_pt_texts": error_pt_texts,
        "details_df": details_df
    }


# ==========================================
# 幾何・面付け展開 ヘルパー
# ==========================================
def _get_linestrings(geom):
    if geom.is_empty:
        return []
    if geom.geom_type == 'LineString':
        return [geom]
    if geom.geom_type == 'MultiLineString':
        return list(geom.geoms)
    if geom.geom_type == 'GeometryCollection':
        lines = []
        for g in geom.geoms:
            if g.geom_type == 'LineString':
                lines.append(g)
            elif g.geom_type == 'MultiLineString':
                lines.extend(list(g.geoms))
        return lines
    return []


def _filter_external_aux_marks(merged_geom, terminals):
    """
    部品外形（Layer 0/1/11）の結合結果から、本体外側に分離配置された
    1ピンマーク・極性マーク等の微小補助図形を除外する。
    単一ポリゴン部品、本体面積比が大きい分割本体、または端子を内包・近接する
    パッド外形は除外しない。
    """
    parts = iter_flat_polygons(merged_geom)
    if len(parts) <= 1:
        return merged_geom

    max_area = max(p.area for p in parts)
    if max_area <= 1e-6:
        return merged_geom

    term_pts = [Point(t['tx'], t['ty']) for t in (terminals or [])]
    kept = []
    for p in parts:
        area = p.area
        minx, miny, maxx, maxy = p.bounds
        span = max(maxx - minx, maxy - miny)

        is_small_aux = (
            area < max_area
            and area <= max_area * OUTLINE_AUX_MARK_MAX_AREA_RATIO
            and span <= OUTLINE_AUX_MARK_MAX_SIZE_MM
        )
        if is_small_aux:
            has_terminal = any(
                p.distance(tp) <= OUTLINE_AUX_MARK_TERM_MARGIN_MM
                for tp in term_pts
            )
            if not has_terminal:
                continue
        kept.append(p)

    if not kept:
        return merged_geom
    return kept[0] if len(kept) == 1 else unary_union(kept)


def _check_orthogonal_violation(poly, line, threshold):
    coords = list(line.coords)
    if len(coords) < 2:
        return None
    p1, p2 = coords[0], coords[-1]
    minx, miny, maxx, maxy = poly.bounds

    if abs(p1[0] - p2[0]) < 0.01:
        vx = p1[0]
        y1, y2 = sorted([p1[1], p2[1]])
        if maxy >= y1 and miny <= y2:
            dx = vx - maxx if maxx < vx else (minx - vx if minx > vx else 0.0)
            if dx < threshold:
                return dx
    elif abs(p1[1] - p2[1]) < 0.01:
        hy = p1[1]
        x1, x2 = sorted([p1[0], p2[0]])
        if maxx >= x1 and minx <= x2:
            dy = hy - maxy if maxy < hy else (miny - hy if miny > hy else 0.0)
            if dy < threshold:
                return dy
    return None


def _build_placement_context(board):
    if hasattr(board, '_placement_context'):
        return board._placement_context

    parsed = ensure_asc_parsed(board)
    parttype_decals = parsed['parttype_decals']
    raw_decals = parsed['raw_decals']
    decal_pad_defs = getattr(board, 'decal_pad_defs', None) or parsed['decal_pad_defs']
    raw_parts_list = parsed['raw_parts']

    decals_bboxes = {}
    smd_decals = set()
    decal_terminals = {}
    decal_dims = {}
    decal_has_outline = {}

    for d_name, d_info in raw_decals.items():
        sc = d_info.get('scale', parsed['multiplier'])
        decal_terminals[d_name] = d_info.get('header_terminals', len(d_info.get('terminals', [])))

        p_def = decal_pad_defs.get(d_name, {})
        if p_def.get('is_smd', True):
            smd_decals.add(d_name)

        polys = []
        d_lines = []
        for p_type, _, p_level, coords in d_info.get('pieces', []):
            if p_type not in ('CLOSED', 'OPEN', 'CIRCLE', 'COPCLS'):
                continue
            if p_level not in COMPONENT_OUTLINE_LEVELS:
                continue
            mm_coords = [(c[0] * sc, c[1] * sc) for c in coords if len(c) >= 2]
            if p_type in ('CLOSED', 'COPCLS') and len(mm_coords) >= 3:
                polys.append(Polygon(mm_coords))
            elif p_type == 'OPEN' and len(mm_coords) >= 2:
                d_lines.append(LineString(mm_coords))
            elif p_type == 'CIRCLE' and len(mm_coords) >= 2:
                p1x, p1y = mm_coords[0]
                p2x, p2y = mm_coords[1]
                cx_c, cy_c = (p1x + p2x) / 2.0, (p1y + p2y) / 2.0
                r_c = math.hypot(p2x - p1x, p2y - p1y) / 2.0
                if r_c > 0:
                    polys.append(Point(cx_c, cy_c).buffer(r_c, resolution=16))

        if d_lines:
            polys.extend(list(polygonize(d_lines)))

        merged_outline = None
        if polys:
            clean_polys = []
            for p in polys:
                clean_p = p if p.is_valid else p.buffer(0)
                if not clean_p.is_empty:
                    clean_polys.append(clean_p)
            if clean_polys:
                merged = unary_union(clean_polys)
                if not merged.is_empty:
                    merged_outline = _filter_external_aux_marks(
                        merged,
                        p_def.get('terminals', []),
                    )
        elif d_lines:
            merged_lines = unary_union(d_lines)
            if not merged_lines.is_empty:
                minx, miny, maxx, maxy = merged_lines.bounds
                if maxx > minx and maxy > miny:
                    merged_outline = box(minx, miny, maxx, maxy)

        decal_has_outline[d_name] = bool(merged_outline)

        is_test_part = any(
            ptype.startswith('TEST') and d_name in d_list
            for ptype, d_list in parttype_decals.items()
        )

        pad_polys = []
        if is_test_part:
            terms = p_def.get('terminals', [])
            copper_pads = p_def.get('copper_pads', {})
            default_pad = copper_pads.get(0, list(copper_pads.values())[0] if copper_pads else None)

            if terms and default_pad:
                for t in terms:
                    tx, ty, pin_num = t['tx'], t['ty'], t['pin']
                    pdef = copper_pads.get(pin_num, copper_pads.get(0, default_pad))
                    if pdef:
                        plen = pdef.get('length', pdef.get('h', 0.5))
                        pwid = pdef.get('width', pdef.get('w', 0.45))
                        if plen > 0 and pwid > 0:
                            shape = pdef.get('shape', 'R')
                            if shape == 'R' and abs(plen - pwid) < 0.001:
                                pad_polys.append(Point(tx, ty).buffer(plen / 2.0, resolution=16))
                            else:
                                pad_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
                                pad_ori = pdef.get('ori', 0.0)
                                if abs(pad_ori) > 0.01:
                                    pad_box = rotate(pad_box, pad_ori, origin=(0, 0), use_radians=False)
                                pad_polys.append(translate(pad_box, xoff=tx, yoff=ty))

        final_polys = []
        if merged_outline:
            final_polys.append(merged_outline)
        if pad_polys:
            final_polys.extend(pad_polys)

        if final_polys:
            clean_final = []
            for p in final_polys:
                clean_p = p if p.is_valid else p.buffer(0)
                if not clean_p.is_empty:
                    clean_final.append(clean_p)
            if clean_final:
                final_merged = unary_union(clean_final)
                decals_bboxes[d_name] = final_merged
                minx, miny, maxx, maxy = final_merged.bounds
                decal_dims[d_name] = (maxx - minx, maxy - miny)

    placed_parts_top = {}
    placed_parts_bot = {}

    for ref_des, ptype_name, px, py, ori, is_top, alt_idx in raw_parts_list:
        category = ptype_name.split('@')[0] if '@' in ptype_name else ptype_name

        if '@' in ptype_name:
            d_name = ptype_name.split('@')[1]
        elif ptype_name in parttype_decals:
            d_list = parttype_decals[ptype_name]
            target_decal = d_list[alt_idx] if alt_idx < len(d_list) else d_list[0]
            if target_decal not in decals_bboxes:
                for fallback_decal in d_list:
                    if fallback_decal in decals_bboxes:
                        target_decal = fallback_decal
                        break
            d_name = target_decal
        else:
            d_name = ptype_name

        if d_name and d_name in decals_bboxes:
            poly = decals_bboxes[d_name]
            poly_placed = transform_pads_geom(
                poly,
                is_mirror=(not is_top),
                ori_deg=ori,
                ox=px,
                oy=py,
            )
            is_smd = (d_name in smd_decals)
            p_data = {'poly': poly_placed, 'category': category, 'decal': d_name, 'is_smd': is_smd, 'x': px, 'y': py, 'ori': ori}
            if is_top:
                placed_parts_top[ref_des] = p_data
            else:
                placed_parts_bot[ref_des] = p_data

    def panelize(parts_dict):
        if not board.child_polys:
            return parts_dict
        panelized = {}
        for ref, data in parts_dict.items():
            poly = data['poly']
            is_on_waste = any(wp.distance(poly) < 1.0 for wp in board.waste_polys)
            if is_on_waste:
                panelized[ref] = data
            else:
                base_poly = min(board.child_polys, key=lambda cp: cp.distance(poly), default=None)
                if base_poly:
                    bcx, bcy = base_poly.centroid.x, base_poly.centroid.y
                    for i, target_poly in enumerate(board.child_polys):
                        tcx, tcy = target_poly.centroid.x, target_poly.centroid.y
                        new_poly = translate(poly, xoff=(tcx - bcx), yoff=(tcy - bcy))
                        new_data = data.copy()
                        new_data['poly'] = new_poly
                        panelized[f"{ref}_{i+1}"] = new_data
                else:
                    panelized[ref] = data
        return panelized

    panelized_top = panelize(placed_parts_top)
    panelized_bot = panelize(placed_parts_bot)

    all_polys = board.child_polys + board.waste_polys + board.slit_polys
    entire_panel = unary_union(all_polys) if all_polys else None
    merged_slits = unary_union(board.slit_polys).buffer(0.01) if board.slit_polys else None

    processed_infinite_vcuts = []
    processed_real_v_cuts = []
    processed_real_h_cuts = []

    if entire_panel:
        min_x, min_y, max_x, max_y = entire_panel.bounds
        raw_inf = [LineString([(vx, min_y - 10), (vx, max_y + 10)]) for vx in board.v_cuts] +                   [LineString([(min_x - 10, hy), (max_x + 10, hy)]) for hy in board.h_cuts]

        raw_real_v, raw_real_h = [], []
        tol = 0.1
        for cp in board.child_polys:
            coords = list(cp.exterior.coords)
            for i in range(len(coords) - 1):
                p1, p2 = coords[i], coords[i + 1]
                line = LineString([p1, p2])
                if abs(p1[0] - p2[0]) < tol:
                    if any(abs(p1[0] - vx) < tol for vx in board.v_cuts):
                        raw_real_v.append(line)
                elif abs(p1[1] - p2[1]) < tol:
                    if any(abs(p1[1] - hy) < tol for hy in board.h_cuts):
                        raw_real_h.append(line)

        for line in raw_inf:
            diff = line.difference(merged_slits) if merged_slits else line
            processed_infinite_vcuts.extend(_get_linestrings(diff))
        for line in raw_real_v:
            diff = line.difference(merged_slits) if merged_slits else line
            processed_real_v_cuts.extend(_get_linestrings(diff))
        for line in raw_real_h:
            diff = line.difference(merged_slits) if merged_slits else line
            processed_real_h_cuts.extend(_get_linestrings(diff))

    ctx = {
        'raw_parts': raw_parts_list,
        'parttype_decals': parttype_decals,
        'smd_decals': smd_decals,
        'decal_terminals': decal_terminals,
        'decal_dims': decal_dims,
        'decal_has_outline': decal_has_outline,
        'placed_parts_top': placed_parts_top,
        'placed_parts_bot': placed_parts_bot,
        'panelized_top': panelized_top,
        'panelized_bot': panelized_bot,
        'entire_panel': entire_panel,
        'processed_infinite_vcuts': processed_infinite_vcuts,
        'processed_real_v_cuts': processed_real_v_cuts,
        'processed_real_h_cuts': processed_real_h_cuts
    }
    board._placement_context = ctx
    return ctx


# ==========================================
# 1. プレスガイド 配置＆寸法線指示チェック
# ==========================================
def check_press_guide(board):
    name = "1. プレスガイド (PG) 配置＆寸法線指示チェック"
    ctx = _build_placement_context(board)
    all_polys = board.child_polys + board.waste_polys + board.slit_polys
    if not board.child_polys or not all_polys or not ctx['entire_panel']:
        return _fmt(name, "SKIP", "外形ポリゴンデータが存在しないためスキップしました。")

    min_x, min_y, max_x, max_y = ctx['entire_panel'].bounds
    cx, cy = (min_x + max_x) / 2.0, (min_y + max_y) / 2.0

    pg_coords = [(p[2], p[3]) for p in ctx['raw_parts'] if p[1] == 'PG']
    uniq_pg = []
    for c in pg_coords:
        if not any(math.hypot(c[0] - u[0], c[1] - u[1]) < 0.1 for u in uniq_pg):
            uniq_pg.append(c)

    if not uniq_pg:
        return _fmt(name, "FAIL", "プレスガイド (PG) がASCファイル内に見つかりません。", ["PGフットプリント未検出"])

    virtual_pgs = []
    for px, py in uniq_pg:
        pt = Point(px, py)
        if any(wp.distance(pt) < 1.0 for wp in board.waste_polys):
            if not any(math.hypot(px - vx, py - vy) < 0.1 for vx, vy in virtual_pgs):
                virtual_pgs.append((px, py))
        else:
            closest = min(board.child_polys, key=lambda cp: cp.distance(pt), default=None)
            if closest:
                rel_x = px - closest.centroid.x
                rel_y = py - closest.centroid.y
                for cp in board.child_polys:
                    nx, ny = cp.centroid.x + rel_x, cp.centroid.y + rel_y
                    if not any(math.hypot(nx - vx, ny - vy) < 0.1 for vx, vy in virtual_pgs):
                        virtual_pgs.append((nx, ny))

    valid_pgs = [
        p for p in virtual_pgs
        if PG_EDGE_MIN_MM <= min(p[0] - min_x, max_x - p[0]) <= PG_EDGE_MAX_MM
        and PG_EDGE_MIN_MM <= min(p[1] - min_y, max_y - p[1]) <= PG_EDGE_MAX_MM
    ]

    found = False
    for p1, p2 in itertools.combinations(valid_pgs, 2):
        is_diag = (p1[0] - cx) * (p2[0] - cx) <= 0.1 and (p1[1] - cy) * (p2[1] - cy) <= 0.1
        is_sym = abs((p1[0] + p2[0]) / 2.0 - cx) < 1.0 and abs((p1[1] + p2[1]) / 2.0 - cy) < 1.0
        if is_diag and not is_sym:
            found = True
            break

    if not found:
        return _fmt(name, "FAIL", "規定の配置ルールを満たす2個のガイドの組み合わせが見つかりません", ["四隅対角かつ非点対称の配置ペアなし"])

    pg_dims = getattr(board, 'press_guide_dimension_items', [])
    if not pg_dims:
        return _fmt(name, "FAIL", "プレスガイド部品は正しく配置されていますが、寸法線注記に「プレスガイド」または「Machining guide hole」の明記がありません。", ["寸法線注記未検出"])
    elif len(pg_dims) < PG_REQUIRED_DIM_COUNT:
        return _fmt(name, "FAIL", f"寸法線のプレスガイド指示注記が {len(pg_dims)} 箇所しかありません (規定: {PG_REQUIRED_DIM_COUNT}箇所)", [f"寸法線注記数不足: {len(pg_dims)}/{PG_REQUIRED_DIM_COUNT}"])

    dim_locs = ", ".join(f"(X={d['x']:.2f}, Y={d['y']:.2f})" for d in pg_dims)
    return _fmt(name, "PASS", f"規定 (端から4〜50mm、対角、非点対称) を満たす2個のガイドが配置され、寸法線指示（計{len(pg_dims)}箇所: {dim_locs}）も確認しました。")


# ==========================================
# 2. メタルマスク認識マーク (RCGMARK) 配置チェック
# ==========================================
def check_rcgmark(board):
    name = "2. メタルマスク認識マーク (RCGMARK) 配置チェック"
    ctx = _build_placement_context(board)
    all_polys = board.child_polys + board.waste_polys + board.slit_polys
    if not board.child_polys or not all_polys or not ctx['entire_panel']:
        return _fmt(name, "SKIP", "外形ポリゴンデータが存在しないためスキップしました。")

    min_x, min_y, max_x, max_y = ctx['entire_panel'].bounds
    cx, cy = (min_x + max_x) / 2.0, (min_y + max_y) / 2.0

    top_smd_count = 0
    bot_smd_count = 0
    marks_top = []
    marks_bot = []

    for p in ctx['raw_parts']:
        ref_des, ptype_name, px, py, _, is_top, alt_idx = p
        cat = (ptype_name.split('@')[0] if '@' in ptype_name else ptype_name).upper()
        d_name = ptype_name.split('@')[1] if '@' in ptype_name else (
            ctx['parttype_decals'].get(ptype_name, [ptype_name])[alt_idx]
            if ptype_name in ctx['parttype_decals'] and alt_idx < len(ctx['parttype_decals'][ptype_name])
            else ptype_name
        )

        if cat.startswith('RCGMARK'):
            if is_top:
                marks_top.append((px, py, d_name))
            else:
                marks_bot.append((px, py, d_name))
        elif cat not in NON_MOUNT_CATEGORIES:
            # TEST / WIRERND / PG 等を除外し、純粋なSMD実装部品のみカウント
            if d_name in ctx['smd_decals']:
                if is_top:
                    top_smd_count += 1
                else:
                    bot_smd_count += 1

    if top_smd_count == 0 and bot_smd_count == 0:
        return _fmt(name, "SKIP", "表面実装部品 (SMD) が検出されなかったためスキップしました。")

    def filter_unique(marks):
        uniq = []
        for c in marks:
            if not any(math.hypot(c[0] - u[0], c[1] - u[1]) < 0.1 for u in uniq):
                uniq.append(c)
        return uniq

    uniq_top = filter_unique(marks_top)
    uniq_bot = filter_unique(marks_bot)

    errors = []
    error_pts = []
    error_pt_texts = []

    def verify_layer_marks(base_marks, layer_name):
        if not base_marks:
            errors.append(f"【{layer_name}面】認識マーク (RCGMARK) が見つかりません")
            return

        virtual_marks = []
        for px, py, d_name in base_marks:
            pt = Point(px, py)
            if any(wp.distance(pt) < 1.0 for wp in board.waste_polys):
                if not any(math.hypot(px - vx, py - vy) < 0.1 for vx, vy, _ in virtual_marks):
                    virtual_marks.append((px, py, d_name))
            else:
                closest = min(board.child_polys, key=lambda cp: cp.distance(pt), default=None)
                if closest:
                    bcx, bcy = closest.centroid.x, closest.centroid.y
                    rel_x, rel_y = px - bcx, py - bcy
                    for cp in board.child_polys:
                        nx, ny = cp.centroid.x + rel_x, cp.centroid.y + rel_y
                        if not any(math.hypot(nx - vx, ny - vy) < 0.1 for vx, vy, _ in virtual_marks):
                            virtual_marks.append((nx, ny, d_name))

        valid_marks = [m for m in virtual_marks if (m[1] - min_y) >= RCGMARK_EDGE_Y_MIN_MM and (max_y - m[1]) >= RCGMARK_EDGE_Y_MIN_MM]
        found_sheet_pair = False
        used_decals = []

        for p1, p2 in itertools.combinations(valid_marks, 2):
            x1, y1, d1 = p1
            x2, y2, d2 = p2
            is_diag = (x1 - cx) * (x2 - cx) <= 0.1 and (y1 - cy) * (y2 - cy) <= 0.1
            mx = (x1 + x2) / 2.0
            my = (y1 + y2) / 2.0
            is_sym = abs(mx - cx) < 0.1 and abs(my - cy) < 0.1

            if is_diag and not is_sym:
                found_sheet_pair = True
                used_decals = [d1, d2]
                break

        if not found_sheet_pair:
            msg = f"【{layer_name}面】シート全体: 上下7mm以上内側かつ対角非点対称なマークペアが見つかりません"
            errors.append(msg)
            for m in virtual_marks:
                error_pts.append((m[0], m[1]))
                error_pt_texts.append(msg)
        else:
            if set(used_decals) != {REQUIRED_RCGMARK_DECAL}:
                decal_str = " / ".join(sorted(set(used_decals)))
                errors.append(f"【{layer_name}面】フットプリントエラー: 規定の RCGMARK1 ではなく {decal_str} が使用されています")

        for idx, cp in enumerate(board.child_polys):
            c_minx, c_miny, c_maxx, c_maxy = cp.bounds
            ccx = (c_minx + c_maxx) / 2.0
            ccy = (c_miny + c_maxy) / 2.0

            c_marks = [m for m in virtual_marks if cp.distance(Point(m[0], m[1])) < 1.0]
            found_child_pair = False
            for p1, p2 in itertools.combinations(c_marks, 2):
                x1, y1, _ = p1
                x2, y2, _ = p2
                is_diag = (x1 - ccx) * (x2 - ccx) <= 0.1 and (y1 - ccy) * (y2 - ccy) <= 0.1
                mx = (x1 + x2) / 2.0
                my = (y1 + y2) / 2.0
                is_sym = abs(mx - ccx) < 0.1 and abs(my - ccy) < 0.1
                if is_diag and not is_sym:
                    found_child_pair = True
                    break

            if not found_child_pair:
                msg = f"【{layer_name}面】子基板 {idx + 1}: 子片内の対角非点対称マークペアが不足しています"
                errors.append(msg)
                error_pts.append((ccx, ccy))
                error_pt_texts.append(msg)

    if top_smd_count > 0:
        verify_layer_marks(uniq_top, "Top")
    if bot_smd_count > 0:
        verify_layer_marks(uniq_bot, "Bottom")

    if errors:
        return _fmt(name, "FAIL", f"認識マーク配置違反が {len(errors)} 件あります", errors, error_pts, error_pt_texts=error_pt_texts)
    return _fmt(name, "PASS", "全実装面・全子基板において、規定 (RCGMARK1、上下7mm以上、対角非対称) をクリアしています")


# ==========================================
# 3. Vカットテスト部品 (TEST-VCUT) 配置チェック
# ==========================================
def check_vcut_test_components(board):
    name = "3. Vカットテスト部品 (TEST-VCUT) 配置チェック"
    if not board.v_cuts and not board.h_cuts:
        return _fmt(name, "SKIP", "Vカット線が検出されていないためスキップしました。")

    ctx = _build_placement_context(board)

    def is_vcut_test_part(p):
        cat = (p[1].split('@')[0] if '@' in p[1] else p[1]).upper()
        return cat == 'TEST-VCUT'

    v_parts_top = [p for p in ctx['raw_parts'] if is_vcut_test_part(p) and p[5]]
    v_parts_bot = [p for p in ctx['raw_parts'] if is_vcut_test_part(p) and not p[5]]

    if not v_parts_top and not v_parts_bot:
        return _fmt(
            name,
            "FAIL",
            "TEST-VCUT 部品が Top面・Bottom面 のどちらにも配置されていません",
            ["Vカット線上に TEST-VCUT を配置してください（Top面またはBottom面のどちらか片面で可）"]
        )

    def verify_layer(parts, layer_name):
        errs = []
        pts = []
        pt_texts = []
        for i, vx in enumerate(board.v_cuts):
            m = [c for c in parts if abs(c[2] - vx) < 1.0]
            if not m:
                errs.append(f"【{layer_name}面】縦Vカット {i+1} (X={vx:.2f}mm) 上に TEST-VCUT が配置されていません")
            for c in m:
                if not (abs(c[4] - 0) <= 0.1 or abs(c[4] - 180) <= 0.1 or abs(c[4] - 360) <= 0.1):
                    msg = f"【{layer_name}面】縦Vカット上の {c[0]} の角度が {c[4]:.1f}度 です (規定: 0 または 180度)"
                    errs.append(msg)
                    pts.append((c[2], c[3]))
                    pt_texts.append(msg)
        for i, hy in enumerate(board.h_cuts):
            m = [c for c in parts if abs(c[3] - hy) < 1.0]
            if not m:
                errs.append(f"【{layer_name}面】横Vカット {i+1} (Y={hy:.2f}mm) 上に TEST-VCUT が配置されていません")
            for c in m:
                if not (abs(c[4] - 90) <= 0.1 or abs(c[4] - 270) <= 0.1):
                    msg = f"【{layer_name}面】横Vカット上の {c[0]} の角度が {c[4]:.1f}度 です (規定: 90 または 270度)"
                    errs.append(msg)
                    pts.append((c[2], c[3]))
                    pt_texts.append(msg)
        return errs, pts, pt_texts

    err_t, pts_t, txts_t = verify_layer(v_parts_top, "Top")
    err_b, pts_b, txts_b = verify_layer(v_parts_bot, "Bottom")

    # SMD実装の有無に関わらず、Top面またはBottom面のどちらか片方で全Vカット条件を満たしていれば合格
    if not err_t:
        return _fmt(name, "PASS", f"Top面にて全Vカット線（縦{len(board.v_cuts)}本 / 横{len(board.h_cuts)}本）に対し規定角度で配置されています")
    if not err_b:
        return _fmt(name, "PASS", f"Bottom面にて全Vカット線（縦{len(board.v_cuts)}本 / 横{len(board.h_cuts)}本）に対し規定角度で配置されています")

    if v_parts_top and not v_parts_bot:
        return _fmt(name, "FAIL", f"Top面の TEST-VCUT 配置に {len(err_t)} 件の不備があります", err_t, pts_t, error_pt_texts=txts_t)
    elif v_parts_bot and not v_parts_top:
        return _fmt(name, "FAIL", f"Bottom面の TEST-VCUT 配置に {len(err_b)} 件の不備があります", err_b, pts_b, error_pt_texts=txts_b)
    else:
        combined_errs = ["Top面・Bottom面のどちらにも完全な TEST-VCUT 配置が揃っていません"] + err_t + err_b
        return _fmt(name, "FAIL", "TEST-VCUT 配置ルール違反があります", combined_errs, pts_t + pts_b, error_pt_texts=txts_t + txts_b)


# ==========================================
# 4. テストポイント (TEST) 配置・間隔チェック
# ==========================================
def check_test_points(board):
    name = "4. テストポイント (TEST) 配置・間隔チェック"
    ctx = _build_placement_context(board)
    tps = [p for p in ctx['raw_parts'] if (p[1].split('@')[0] if '@' in p[1] else p[1]) == 'TEST']
    if not tps:
        return _fmt(name, "SKIP", "パート名 'TEST' のテストランドが検出されませんでした。")

    tps_top = [p for p in tps if p[5]]
    tps_bot = [p for p in tps if not p[5]]

    errors = []
    error_pts = []
    error_pt_texts = []

    if tps_top and tps_bot:
        top_names = ", ".join(p[0] for p in tps_top)
        bot_names = ", ".join(p[0] for p in tps_bot)
        errors.append(
            f"テストランドが両面 (Top:{len(tps_top)}個 [{top_names}], Bottom:{len(tps_bot)}個 [{bot_names}]) に分散しています (片面集約が規定)"
        )
        minor_tps = tps_top if len(tps_top) <= len(tps_bot) else tps_bot
        for p in minor_tps:
            error_pts.append((p[2], p[3]))
            error_pt_texts.append(f"【{'Top' if p[5] else 'Bottom'}面】{p[0]}: テストランド両面分散 (片面集約が規定)")

    # 同一面内（Top同士、Bottom同士）でのみ 2.5mm 間隔を判定
    dist_errors = []
    for layer_label, layer_tps in [("Top", tps_top), ("Bottom", tps_bot)]:
        for p1, p2 in itertools.combinations(layer_tps, 2):
            dist = math.hypot(p1[2] - p2[2], p1[3] - p2[3])
            if dist < TEST_POINT_MIN_PITCH_MM - 0.0001:
                refs = sorted([p1[0], p2[0]])
                msg = f"【{layer_label}面】{refs[0]} - {refs[1]}: 間隔 {dist:.3f}mm (規定: 2.5mm以上)"
                dist_errors.append(msg)
                error_pts.extend([(p1[2], p1[3]), (p2[2], p2[3])])
                error_pt_texts.extend([msg, msg])

    errors.extend(sorted(set(dist_errors)))

    if errors:
        return _fmt(name, "FAIL", f"テストポイント違反が {len(errors)} 件あります", errors, error_pts, error_pt_texts=error_pt_texts)
    side_str = "Top面" if tps_top else "Bottom面"
    return _fmt(name, "PASS", f"{len(tps)} 個のテストランドが{side_str}に集約され、すべて2.5mm以上の間隔を確保しています")


# ==========================================
# 5. 小型2パッド部品の実装方向チェック
# ==========================================
def check_2pad_orientation(board):
    name = "5. 小型2パッド部品 (長辺2.1mm以下) 実装方向チェック"
    ctx = _build_placement_context(board)

    errors = []
    error_pts = []

    for p in ctx['raw_parts']:
        ref, ptype, x, y, ori, is_top, alt_idx = p
        d_name = ptype.split('@')[1] if '@' in ptype else (
            ctx['parttype_decals'].get(ptype, [ptype])[alt_idx]
            if ptype in ctx['parttype_decals'] and alt_idx < len(ctx['parttype_decals'][ptype])
            else ptype
        )

        if ctx['decal_terminals'].get(d_name) == 2 and d_name in ctx['decal_dims']:
            w, h = ctx['decal_dims'][d_name]
            span_x, span_y = (h, w) if (85.0 < ori < 95.0 or 265.0 < ori < 275.0) else (w, h)
            long_side = max(span_x, span_y)

            if 0.0 < long_side <= SMALL_2PAD_MAX_LENGTH_MM and span_x > span_y + 0.05:
                errors.append(f"{ref} ({d_name}, 長辺:{long_side:.2f}mm): 横向き(X軸方向)で配置されています (縦向き規定)")
                error_pts.append((x, y))

    if errors:
        return _fmt(name, "FAIL", f"横向きの小型2パッド部品が {len(errors)} 件検出されました", errors, error_pts, error_pt_texts=errors)
    return _fmt(name, "PASS", "長辺2.1mm以下の2端子部品はすべて縦向き (Y軸方向) に正しく配置されています")


# ==========================================
# 6. 部品配置座標 グリッドチェック
# ==========================================
def check_coordinate_grid(board, grid_size=PLACEMENT_GRID_SIZE_MM):
    name = f"6. 部品配置グリッド ({grid_size}mm単位) チェック"
    ctx = _build_placement_context(board)

    errors = []
    error_pts = []
    tol = PLACEMENT_GRID_TOL_MM

    for p in ctx['raw_parts']:
        ref, _, x, y, _, _, _ = p
        nx = round(x / grid_size) * grid_size
        ny = round(y / grid_size) * grid_size
        if abs(x - nx) > tol or abs(y - ny) > tol:
            errors.append(f"{ref}: 座標 (X:{x:.4f}, Y:{y:.4f}) が {grid_size}mm グリッドから外れています")
            error_pts.append((x, y))

    if errors:
        return _fmt(name, "FAIL", f"グリッド外れの部品が {len(errors)} 件あります", errors, error_pts, error_pt_texts=errors)
    return _fmt(name, "PASS", f"すべての部品が {grid_size}mm 単位の座標に正しく配置されています")


# ==========================================
# 7. シート端離隔 (5mm) ＆ SMD禁止エリアチェック
# ==========================================
def check_panel_edge_and_keepout(board):
    name = "7. シート端離隔 (5mm) ＆ SMD禁止エリアチェック"
    ctx = _build_placement_context(board)
    if not ctx['entire_panel']:
        return _fmt(name, "SKIP", "外形パネルデータが存在しないためスキップしました。")

    min_x, min_y, max_x, max_y = ctx['entire_panel'].bounds
    bl_w, bl_h = SMD_KEEPOUT_BL_MM
    br_w, br_h = SMD_KEEPOUT_BR_MM
    bl_keepout = Polygon([(min_x, min_y), (min_x + bl_w, min_y), (min_x + bl_w, min_y + bl_h), (min_x, min_y + bl_h)])
    br_keepout = Polygon([(max_x - br_w, min_y), (max_x, min_y), (max_x, min_y + br_h), (max_x - br_w, min_y + br_h)])

    errors = []
    error_pts = []
    error_pt_texts = []

    for layer, p_dict in [('Top', ctx['panelized_top']), ('Bottom', ctx['panelized_bot'])]:
        for ref, data in p_dict.items():
            cat = data.get('category', '').upper()

            # TEST-VCUT は捨て基板端のVカット上に配置されるため対象外
            if cat.startswith('TEST-VCUT'):
                continue

            poly = data['poly']
            p_minx, p_miny, p_maxx, p_maxy = poly.bounds

            dist_b = p_miny - min_y
            dist_t = max_y - p_maxy
            if dist_b < PLACEMENT_PANEL_EDGE_MIN_MM or dist_t < PLACEMENT_PANEL_EDGE_MIN_MM:
                msg = f"【{layer}面】{ref.split('_')[0]}: シート端からの距離が不足しています (下端:{dist_b:.2f}mm, 上端:{dist_t:.2f}mm / 規定5mm以上)"
                errors.append(msg)
                error_pts.append((poly.centroid.x, poly.centroid.y))
                error_pt_texts.append(msg)

            if data.get('is_smd') and not cat.startswith(('RCGMARK', 'PG', 'TEST', 'WIRERND')):
                if poly.intersects(bl_keepout):
                    msg = f"【{layer}面】{ref.split('_')[0]}: 左下SMD禁止エリア (10x8mm) に干渉しています"
                    errors.append(msg)
                    error_pts.append((poly.centroid.x, poly.centroid.y))
                    error_pt_texts.append(msg)
                if poly.intersects(br_keepout):
                    msg = f"【{layer}面】{ref.split('_')[0]}: 右下SMD禁止エリア (8x8mm) に干渉しています"
                    errors.append(msg)
                    error_pts.append((poly.centroid.x, poly.centroid.y))
                    error_pt_texts.append(msg)

    errors = list(dict.fromkeys(errors))
    if errors:
        return _fmt(name, "FAIL", f"シート端・禁止エリア違反が {len(errors)} 件あります", errors, error_pts, error_pt_texts=error_pt_texts)
    return _fmt(name, "PASS", "全部品がシート上下端から5mm以上離れており、左右下のSMD禁止エリアも侵入していません")


# ==========================================
# 8. Vカット・部品離隔チェック
# ==========================================
def check_vcut_component_clearance(board):
    name = "8. Vカット・部品離隔チェック"
    ctx = _build_placement_context(board)
    if not board.v_cuts and not board.h_cuts:
        return _fmt(name, "SKIP", "Vカット線が存在しないためスキップしました。")

    errors = []
    error_pts = []
    error_pt_texts = []

    for layer, p_dict in [('Top', ctx['panelized_top']), ('Bottom', ctx['panelized_bot'])]:
        for ref, data in p_dict.items():
            poly = data['poly']
            cat = data['category']

            if cat.startswith('TEST-VCUT'):
                continue

            base_ref = ref.split('_')[0]

            for v_line in ctx['processed_infinite_vcuts']:
                d = _check_orthogonal_violation(poly, v_line, VCUT_CLEARANCE_DEFAULT_MM)
                if d is not None:
                    msg = f"【{layer}面】{base_ref}: Vカット線からの直交離隔が {d:.2f}mm です (規定: {VCUT_CLEARANCE_DEFAULT_MM:.1f}mm以上)"
                    errors.append(msg)
                    error_pts.append((poly.centroid.x, poly.centroid.y))
                    error_pt_texts.append(msg)

            if cat.startswith(('RES', 'CAP')):
                is_cap = cat.startswith('CAP')
                req_v = VCUT_CLEARANCE_CAP_V_MM if is_cap else VCUT_CLEARANCE_RES_V_MM
                for v_line in ctx['processed_real_v_cuts']:
                    d = _check_orthogonal_violation(poly, v_line, req_v)
                    if d is not None:
                        msg = f"【{layer}面】{base_ref} ({cat}): 縦Vカットエッジからの直交離隔が {d:.2f}mm です (規定: {req_v:.1f}mm以上)"
                        errors.append(msg)
                        error_pts.append((poly.centroid.x, poly.centroid.y))
                        error_pt_texts.append(msg)

                req_h = VCUT_CLEARANCE_CAP_H_MM if is_cap else VCUT_CLEARANCE_RES_H_MM
                for h_line in ctx['processed_real_h_cuts']:
                    d = _check_orthogonal_violation(poly, h_line, req_h)
                    if d is not None:
                        msg = f"【{layer}面】{base_ref} ({cat}): 横Vカットエッジからの直交離隔が {d:.2f}mm です (規定: {req_h:.1f}mm以上)"
                        errors.append(msg)
                        error_pts.append((poly.centroid.x, poly.centroid.y))
                        error_pt_texts.append(msg)

    errors = list(dict.fromkeys(errors))
    if errors:
        return _fmt(name, "FAIL", f"Vカット離隔違反が {len(errors)} 件あります", errors, error_pts, error_pt_texts=error_pt_texts)
    return _fmt(name, "PASS", "すべての部品がVカット線から1.5mm以上 (RES/CAPは規定距離以上) 離れています")


# ==========================================
# 9. 部品間クリアランスチェック
# ==========================================
def check_inter_component_clearance(board, min_clearance=INTER_COMP_CLEARANCE_MM):
    name = "9. 部品間クリアランスチェック"
    ctx = _build_placement_context(board)

    def is_shield_pair(pA, pB):
        a, b = pA.split('_')[0].strip(), pB.split('_')[0].strip()
        return (a + 'S' == b) or (b + 'S' == a)

    errors = []
    error_pts = []
    error_pt_texts = []

    for layer, p_dict in [('Top', ctx['panelized_top']), ('Bottom', ctx['panelized_bot'])]:
        # TEST-VCUT は部品間クリアランスチェックの対象外
        valid_keys = [
            k for k, v in p_dict.items()
            if not v.get('category', '').upper().startswith('TEST-VCUT')
        ]

        for partA, partB in itertools.combinations(valid_keys, 2):
            polyA = p_dict[partA]['poly']
            polyB = p_dict[partB]['poly']
            req = SHIELD_PAIR_CLEARANCE_MM if is_shield_pair(partA, partB) else min_clearance

            minx_a, miny_a, maxx_a, maxy_a = polyA.bounds
            minx_b, miny_b, maxx_b, maxy_b = polyB.bounds
            if (maxx_a + req < minx_b or maxx_b + req < minx_a or maxy_a + req < miny_b or maxy_b + req < miny_a):
                continue

            dist = polyA.distance(polyB)
            if dist < req - 0.0001:
                pair = sorted([partA.split('_')[0], partB.split('_')[0]])
                msg = f"【{layer}面】{pair[0]} - {pair[1]}: クリアランス {dist:.3f}mm (規定: {req:.1f}mm以上)"
                errors.append(msg)
                error_pts.append((polyA.centroid.x, polyA.centroid.y))
                error_pt_texts.append(msg)

    errors = list(dict.fromkeys(errors))
    if errors:
        return _fmt(name, "FAIL", f"部品間クリアランス違反が {len(errors)} 件あります", errors, error_pts, error_pt_texts=error_pt_texts)
    return _fmt(name, "PASS", f"すべての部品が規定距離 (通常{min_clearance}mm / シールド間0.3mm) 以上を確保しています")


# ==========================================
# 10. 部品外形 (Outline) 存在チェック
# ==========================================
def check_component_outlines(board):
    name = "10. 部品外形 (Outline) 存在チェック"
    ctx = _build_placement_context(board)

    errors = []
    error_pts = []

    for p in ctx['raw_parts']:
        ref, ptype, x, y, ori, is_top, alt_idx = p

        category = ptype.split('@')[0] if '@' in ptype else ptype
        if category.startswith(NON_MOUNT_CATEGORIES):
            continue

        if '@' in ptype:
            d_name = ptype.split('@')[1]
        else:
            if ptype in ctx['parttype_decals']:
                d_list = ctx['parttype_decals'][ptype]
                d_name = d_list[alt_idx] if alt_idx < len(d_list) else d_list[0]
            else:
                d_name = ptype

        if not ctx['decal_has_outline'].get(d_name, False):
            layer_str = "Top" if is_top else "Bottom"
            errors.append(f"【{layer_str}面】{ref} ({d_name}): 部品面層(0, 1, 11)に外形線(CLOSED/OPEN等)が定義されていません")
            error_pts.append((x, y))

    if errors:
        return _fmt(name, "FAIL", f"外形線が定義されていない部品が {len(errors)} 件あります", errors, error_pts, error_pt_texts=errors)
    return _fmt(name, "PASS", "すべての部品に部品面層の外形線が定義されています")


# ==========================================
# 一括オーケストレーター
# ==========================================
def run_all_placement_rules(board):
    """配置検査の全10ルールを一括実行し、共通フォーマットのリストで返す"""
    return [
        check_press_guide(board),
        check_rcgmark(board),
        check_vcut_test_components(board),
        check_test_points(board),
        check_2pad_orientation(board),
        check_coordinate_grid(board),
        check_panel_edge_and_keepout(board),
        check_vcut_component_clearance(board),
        check_inter_component_clearance(board),
        check_component_outlines(board)
    ]
