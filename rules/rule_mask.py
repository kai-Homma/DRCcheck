import math
from shapely.geometry import box, Point, Polygon, LineString
from shapely.affinity import translate, rotate, scale
from shapely.ops import unary_union
from shapely.strtree import STRtree
from config import (
    DEFAULT_FACTORY,
    FACTORY_MASK_SHAPE_RULES,
    NON_INSPECT_PART_TYPES,
    RCGMARK_PREFIX,
    SMD_KEEPOUT_BL_MM,
    SMD_KEEPOUT_BR_MM,
)

# ==========================================
# メタルマスク検査ルール固有の規定値・判定定数
# ==========================================
MASK_OPENING_CLEARANCE_MM = 0.2
MASK_OPENING_CLEARANCE_TOL_MM = 0.199
MASK_PANEL_EDGE_Y_FORBIDDEN_MM = 4.0
MASK_GANG_OPENING_AREA_RATIO = 1.8
MASK_ROUND_CORNER_MISSING_RATIO = 0.015
from data_parser import parse_gerber_to_polygons
from geom_utils import iter_flat_polygons, transform_pads_geom


def _fmt(name, status, summary, err_t=None, pts_t=None, dp_t=None, err_b=None, pts_b=None, dp_b=None):
    err_t = err_t or []
    pts_t = pts_t or []
    err_b = err_b or []
    pts_b = pts_b or []

    def _to_list(geom):
        if not geom or (hasattr(geom, 'is_empty') and geom.is_empty):
            return []
        if isinstance(geom, list):
            return geom
        if geom.geom_type == 'Polygon':
            return [geom]
        elif hasattr(geom, 'geoms'):
            return list(geom.geoms)
        return [geom]

    list_dp_t = _to_list(dp_t)
    list_dp_b = _to_list(dp_b)

    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": err_t + err_b,
        "error_pts": pts_t + pts_b,
        "debug_polys": list_dp_t + list_dp_b,
        "layer_data": {
            "Top": {
                "error_pts": pts_t,
                "debug_polys": list_dp_t
            },
            "Bottom": {
                "error_pts": pts_b,
                "debug_polys": list_dp_b
            }
        }
    }


def _get_cached_mm_polys(board, side):
    attr_pads = f"_cached_mm_pads_{side.lower()}"
    attr_frame = f"_cached_mm_frame_{side.lower()}"

    if hasattr(board, attr_pads) and hasattr(board, attr_frame):
        return getattr(board, attr_pads), getattr(board, attr_frame)

    mm_file = board.top_mm_file if side == 'Top' else board.bot_mm_file
    if not mm_file:
        poly = Polygon()
        setattr(board, attr_pads, poly)
        setattr(board, attr_frame, poly)
        return poly, poly

    raw_poly_no_offset = parse_gerber_to_polygons(mm_file)

    if side == 'Bottom' and not raw_poly_no_offset.is_empty:
        poly_normal = translate(raw_poly_no_offset, xoff=board.offset_x, yoff=board.offset_y)

        if hasattr(board, 'min_x') and hasattr(board, 'max_x'):
            center_x = (board.min_x + board.max_x) / 2.0
        else:
            center_x = board.width / 2.0 if hasattr(board, 'width') else 0.0

        raw_poly = scale(poly_normal, xfact=-1.0, yfact=1.0, origin=(center_x, 0.0))
    else:
        raw_poly = translate(raw_poly_no_offset, xoff=board.offset_x, yoff=board.offset_y)

    geoms = iter_flat_polygons(raw_poly)
    pads, frames = [], []
    board_w, board_h = getattr(board, 'width', 0), getattr(board, 'height', 0)

    for g in geoms:
        minx, miny, maxx, maxy = g.bounds
        w, h = maxx - minx, maxy - miny

        is_frame = False
        if board_w > 0 and board_h > 0:
            if w >= board_w * 0.8 and h >= board_h * 0.8:
                is_frame = True
        else:
            if w > 20.0 and h > 20.0 and g.area / (w * h) < 0.1:
                is_frame = True

        if is_frame:
            frames.append(g)
        else:
            pads.append(g)

    pads_poly = unary_union(pads) if pads else Polygon()
    frames_poly = unary_union(frames) if frames else Polygon()
    setattr(board, attr_pads, pads_poly)
    setattr(board, attr_frame, frames_poly)

    return pads_poly, frames_poly


def _get_cached_mm_poly(board, side):
    pads_poly, _ = _get_cached_mm_polys(board, side)
    return pads_poly


def _get_cached_mask_poly(board, side):
    attr = f"_cached_mask_{side.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)
    mask_file = board.top_mask_file if side == 'Top' else board.bot_mask_file
    if not mask_file:
        return Polygon()

    poly = translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y)
    setattr(board, attr, poly)
    return poly


def _build_pad_search_box(tx, ty, plen, pwid, pad_ori, comp_ori, cx, cy, is_bottom):
    """PADS仕様（ローカル配置 → 部品角度回転 → 裏面ならX軸反転 → 絶対座標移動）でパッド検索枠を生成"""
    p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
    if abs(pad_ori) > 0.01:
        p_box = rotate(p_box, pad_ori, origin=(0, 0), use_radians=False)
    p_box = translate(p_box, xoff=tx, yoff=ty)
    return transform_pads_geom(p_box, is_mirror=is_bottom, ori_deg=comp_ori, ox=cx, oy=cy)


def _match_resist_openings(search_box, resist_geoms, resist_tree, allow_multi=False):
    """
    ASCの検索枠と交差するレジストガーバー上の実測ポリゴンを取得する。
    - 通常パッド: 交差面積が最大の開口1つを採用（隣接VIAの誤取得を防止）
    - カスタム分割開口(3P2125の2番ピン等): 検索枠と十分に重なる開口をすべて採用
    """
    if resist_tree is None:
        return [search_box]

    # FINOFFSET等の微小ズレを吸収するため0.05mmだけ検索範囲を広げて照合
    query_box = search_box.buffer(0.05)
    hit_idxs = resist_tree.query(query_box, predicate='intersects')
    if len(hit_idxs) == 0:
        return []

    candidates = []
    for idx in hit_idxs:
        g = resist_geoms[int(idx)]
        if g.area <= 0.005:
            continue
        inter_area = g.intersection(query_box).area
        if inter_area > 0.002:
            candidates.append((inter_area, g))

    if not candidates:
        return []

    candidates.sort(key=lambda x: x[0], reverse=True)

    if allow_multi:
        # 銅箔パッド下に複数分割されたレジスト開口(COPCLS)がある場合、すべて採用
        max_area = candidates[0][0]
        return [g for area, g in candidates if area >= max_area * 0.3]

    best_g = candidates[0][1]

    # 2ピン以上連結のギャング開口(1ピン枠の1.8倍以上)は、1ピン分の領域に切り出して個別判定する
    if search_box.area > 0.001 and best_g.area > search_box.area * MASK_GANG_OPENING_AREA_RATIO:
        clipped = best_g.intersection(search_box)
        if not clipped.is_empty and clipped.area > 0.002:
            return [clipped]
        return [search_box]

    return [best_g]


def _extract_smd_pads_for_layer(board, layer_name):
    """
    ハイブリッド方式:
    ASCのSMD部品・端子座標を目印にし、レジストガーバー上の実測開口ポリゴンをマスターとして抽出する
    """
    attr = f"_cached_hybrid_smd_pads_{layer_name.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)

    decal_defs = getattr(board, 'decal_pad_defs', {})
    resist_poly = _get_cached_mask_poly(board, layer_name)
    resist_geoms = iter_flat_polygons(resist_poly)
    resist_tree = STRtree(resist_geoms) if resist_geoms else None

    is_bottom = (layer_name == 'Bottom')
    pads = []

    for ref, comp in board.components.items():
        if comp.get('Layer', 'Top') != layer_name:
            continue
        base_ptype = comp.get('PartType', '').split('@')[0].upper()
        if base_ptype in NON_INSPECT_PART_TYPES or base_ptype.startswith(RCGMARK_PREFIX):
            continue

        d_name = comp.get('Decal', '')
        d_info = decal_defs.get(d_name, {})

        cx, cy, comp_ori = comp.get('X', 0.0), comp.get('Y', 0.0), comp.get('Ori', 0.0)
        terms = d_info.get('terminals', [])
        mask_pads = d_info.get('mask_pads', {})
        copper_pads = d_info.get('copper_pads', {})
        th_pins = d_info.get('th_pins', set())

        pad_dict = mask_pads if mask_pads else copper_pads
        default_pad = pad_dict.get(
            0,
            list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0}
        )

        if terms:
            for t_item in terms:
                tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']

                # スルーホール(DIP)ピンはメタルマスク不要のため除外
                is_th = (pin_num in th_pins) or (0 in th_pins and pin_num not in mask_pads and pin_num not in copper_pads)
                if is_th:
                    continue

                pdef = mask_pads.get(pin_num) or mask_pads.get(0) or copper_pads.get(pin_num) or copper_pads.get(0) or default_pad
                plen = pdef.get('length', pdef.get('h', 0.0))
                pwid = pdef.get('width', pdef.get('w', 0.0))
                pad_ori = pdef.get('ori', 0.0)

                # ★ 3P2125の2番ピンのように mask_pads がサイズ0(カスタムCOPCLS開口)の場合は銅箔パッドサイズにフォールバック
                used_copper_fallback = False
                if plen <= 0.01 or pwid <= 0.01:
                    cdef = copper_pads.get(pin_num) or copper_pads.get(0)
                    if cdef and cdef.get('length', 0.0) > 0.01 and cdef.get('width', 0.0) > 0.01:
                        plen = cdef.get('length', cdef.get('h', 0.5))
                        pwid = cdef.get('width', cdef.get('w', 0.45))
                        pad_ori = cdef.get('ori', 0.0)
                        used_copper_fallback = True
                    else:
                        plen, pwid = 0.5, 0.45

                p_box = _build_pad_search_box(tx, ty, plen, pwid, pad_ori, comp_ori, cx, cy, is_bottom)
                target_geoms = _match_resist_openings(
                    p_box, resist_geoms, resist_tree, allow_multi=used_copper_fallback
                )

                for sub_idx, g in enumerate(target_geoms):
                    pads.append({
                        'ref': ref,
                        'pin': f"{pin_num}-{sub_idx+1}" if len(target_geoms) > 1 else str(pin_num),
                        'poly': g,
                        'cx': g.centroid.x,
                        'cy': g.centroid.y,
                        'decal': d_name
                    })
        else:
            if not d_info.get('is_smd', True):
                continue

            w, h = (0.5, 1.0) if '1005' in d_name else (0.3, 0.6)
            p_box = _build_pad_search_box(0.0, 0.0, w, h, 0.0, comp_ori, cx, cy, is_bottom)
            target_geoms = _match_resist_openings(p_box, resist_geoms, resist_tree, allow_multi=False)

            for sub_idx, g in enumerate(target_geoms):
                pads.append({
                    'ref': ref,
                    'pin': f"1-{sub_idx+1}" if len(target_geoms) > 1 else "1",
                    'poly': g,
                    'cx': g.centroid.x,
                    'cy': g.centroid.y,
                    'decal': d_name
                })

    setattr(board, attr, pads)
    return pads


def _check_metal_mask_opening_for_layer(board, layer_name):
    pads = _extract_smd_pads_for_layer(board, layer_name)
    mm_file = board.top_mm_file if layer_name == "Top" else board.bot_mm_file

    if not pads:
        return [], [], [], "No_SMD"
    if not mm_file:
        return [f"【{layer_name}面】メタルマスクガーバーファイルがありません"], [], [], "No_Gerber"

    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty:
        return [f"【{layer_name}面】メタルマスクに有効な開口がありません"], [], [], "No_Opening"

    mm_geoms = iter_flat_polygons(mm_poly)
    mm_tree = STRtree(mm_geoms) if mm_geoms else None

    errors, error_pts, debug_polys = [], [], []
    for p in pads:
        poly, cx, cy, ref, pin = p['poly'], p['cx'], p['cy'], p['ref'], p['pin']
        inter = Polygon()
        if mm_tree is not None:
            hit_idx = mm_tree.query(poly, predicate='intersects')
            if len(hit_idx) > 0:
                inter = poly.intersection(unary_union([mm_geoms[int(i)] for i in hit_idx]))

        if inter.is_empty or inter.area < 0.001:
            errors.append(f"【{layer_name}面】{ref} pin{pin}: レジスト開口部にメタルマスク開口がありません [X={cx:.2f}, Y={cy:.2f}]")
            error_pts.append((cx, cy))
            debug_polys.append(poly)

    return errors, error_pts, debug_polys, "Checked"


def _check_metal_mask_shape_by_factory_for_layer(board, layer_name):
    factory = getattr(board, 'factory', DEFAULT_FACTORY)
    mm_file = board.top_mm_file if layer_name == "Top" else board.bot_mm_file
    if not mm_file:
        return [], [], None, "No_Gerber"

    pads = _extract_smd_pads_for_layer(board, layer_name)
    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty:
        return [], [], None, "No_Opening"

    mm_geoms = iter_flat_polygons(mm_poly)
    mm_tree = STRtree(mm_geoms) if mm_geoms else None

    errors, error_pts, debug_polys, total = [], [], [], 0
    for p in pads:
        resist_poly = p['poly']
        resist_rect = resist_poly.minimum_rotated_rectangle
        if resist_rect.area > 0.001:
            resist_ratio = resist_poly.area / resist_rect.area
            if resist_ratio < 0.83:
                bounds = resist_rect.bounds
                rw, rh = bounds[2] - bounds[0], bounds[3] - bounds[1]
                if rw > 0 and rh > 0 and max(rw, rh) / min(rw, rh) < 1.2:
                    continue

        matched_masks = []
        if mm_tree is not None:
            hit_idx = mm_tree.query(resist_poly, predicate='intersects')
            matched_masks = [mm_geoms[int(i)] for i in hit_idx]

        if not matched_masks:
            continue
        total += 1
        best_mask = max(matched_masks, key=lambda g: g.intersection(resist_poly).area)
        rect = best_mask.minimum_rotated_rectangle
        if rect.area < 0.001:
            continue

        is_rectangle = False
        if "_CHINA" in p.get('decal', '').upper():
            is_rectangle = True
        else:
            rect_area = rect.area
            actual_area = best_mask.area
            missing_area_ratio = (rect_area - actual_area) / rect_area if rect_area > 0 else 0

            if missing_area_ratio >= MASK_ROUND_CORNER_MISSING_RATIO:
                is_rectangle = False  # 角が丸い(長丸扱い)
            else:
                is_rectangle = True   # 角が尖っている(角型)

        shape_rule = FACTORY_MASK_SHAPE_RULES.get(factory, FACTORY_MASK_SHAPE_RULES[DEFAULT_FACTORY])
        req_is_rect = (shape_rule["required_shape"] == "rectangle")
        if not req_is_rect and is_rectangle:
            errors.append(f"【{layer_name}面】{p['ref']} pin{p['pin']} ({p.get('decal')}): {factory}規定({shape_rule['label']})に反して「角型」です [X={p['cx']:.2f}, Y={p['cy']:.2f}]")
            error_pts.append((p['cx'], p['cy']))
            debug_polys.append(best_mask)
        elif req_is_rect and not is_rectangle:
            errors.append(f"【{layer_name}面】{p['ref']} pin{p['pin']} ({p.get('decal')}): {factory}規定({shape_rule['label']})に反して「長丸」です [X={p['cx']:.2f}, Y={p['cy']:.2f}]")
            error_pts.append((p['cx'], p['cy']))
            debug_polys.append(best_mask)

    return errors, error_pts, debug_polys if debug_polys else None, total


def _check_mask_clearance_for_layer(board, layer_name):
    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty:
        return [], [], None, "No_Gerber"

    geoms = iter_flat_polygons(mm_poly)
    if len(geoms) < 2:
        return [], [], None, "Not_Enough_Openings"

    tree = STRtree(geoms)
    errors, error_pts, debug_polys = [], [], []

    for i, geom in enumerate(geoms):
        minx, miny, maxx, maxy = geom.bounds
        pad_buf = MASK_OPENING_CLEARANCE_MM + 0.005
        search_box = box(minx - pad_buf, miny - pad_buf, maxx + pad_buf, maxy + pad_buf)
        hit_result = tree.query(search_box)

        if hasattr(hit_result, 'tolist'):
            hit_indices = hit_result.tolist()
        elif len(hit_result) > 0 and isinstance(hit_result[0], int):
            hit_indices = list(hit_result)
        else:
            hit_indices = [j for j, g in enumerate(geoms) if g in hit_result]

        for j in hit_indices:
            if i >= j:
                continue

            other_geom = geoms[j]
            dist = geom.distance(other_geom)
            if dist < MASK_OPENING_CLEARANCE_TOL_MM:
                p1, p2 = geom.centroid, other_geom.centroid
                err_x, err_y = (p1.x + p2.x) / 2.0, (p1.y + p2.y) / 2.0
                errors.append(f"【{layer_name}面】開口間クリアランスが {dist:.3f}mm です (規定 {MASK_OPENING_CLEARANCE_MM:.1f}mm 以上) [X={err_x:.2f}, Y={err_y:.2f}]")
                error_pts.append((err_x, err_y))
                debug_polys.append(LineString([p1, p2]).buffer(0.05))

    return errors, error_pts, debug_polys, "Checked"


def _check_mask_panel_edge_for_layer(board, layer_name):
    from rules.rule_placement import _build_placement_context
    ctx = _build_placement_context(board)

    if not ctx.get('entire_panel'):
        return [], [], None, "No_Panel"

    pads = _extract_smd_pads_for_layer(board, layer_name)
    if not pads:
        return [], [], None, "No_SMD"

    min_x, min_y, max_x, max_y = ctx['entire_panel'].bounds

    bl_w, bl_h = SMD_KEEPOUT_BL_MM
    br_w, br_h = SMD_KEEPOUT_BR_MM
    top_forbidden = box(min_x - 5.0, max_y - MASK_PANEL_EDGE_Y_FORBIDDEN_MM, max_x + 5.0, max_y + 5.0)
    bot_forbidden = box(min_x - 5.0, min_y - 5.0, max_x + 5.0, min_y + MASK_PANEL_EDGE_Y_FORBIDDEN_MM)
    bl_forbidden = box(min_x - 1.0, min_y - 1.0, min_x + bl_w, min_y + bl_h)
    br_forbidden = box(max_x - br_w, min_y - 1.0, max_x + 1.0, min_y + br_h)
    forbidden_zone = unary_union([top_forbidden, bot_forbidden, bl_forbidden, br_forbidden])

    # ハイブリッド抽出した実測パッドポリゴンを面付け展開して禁止帯と照合
    offsets = [(0.0, 0.0)]
    if board.child_polys:
        ref_geom = pads[0]['poly']
        base_poly = min(board.child_polys, key=lambda cp: cp.distance(ref_geom))
        bcx, bcy = base_poly.centroid.x, base_poly.centroid.y
        offsets = [(cp.centroid.x - bcx, cp.centroid.y - bcy) for cp in board.child_polys]
        clip_area = base_poly.buffer(1.0)
    else:
        clip_area = None

    errors, error_pts = [], []
    for p in pads:
        poly = p['poly']
        in_child = (clip_area is not None and poly.intersects(clip_area))
        target_offsets = offsets if in_child else [(0.0, 0.0)]

        for idx, (dx, dy) in enumerate(target_offsets):
            moved = translate(poly, xoff=dx, yoff=dy) if (dx != 0.0 or dy != 0.0) else poly
            if forbidden_zone.intersects(moved):
                mx, my = moved.centroid.x, moved.centroid.y
                suffix = f"_{idx+1}" if len(target_offsets) > 1 else ""
                errors.append(f"【{layer_name}面】{p['ref']}{suffix} pin{p['pin']}: 面付け後の禁止領域にメタルマスクが侵入しています [X={mx:.2f}, Y={my:.2f}]")
                error_pts.append((mx, my))

    return errors, error_pts, [forbidden_zone] if errors else None, "Checked"


def _check_mask_outer_frame_for_layer(board, layer_name):
    mm_file = board.top_mm_file if layer_name == 'Top' else board.bot_mm_file
    if not mm_file:
        return [], [], None, "No_Gerber"

    _, frames_poly = _get_cached_mm_polys(board, layer_name)
    if frames_poly.is_empty:
        return [f"【{layer_name}面】メタルマスクに最外周の矩形データ(フレーム)が見つかりません。"], [], None, "Fail"

    return [], [], [frames_poly], "Pass"


def run_all_mask_rules(board):
    results = []
    has_mm = bool(board.top_mm_file or board.bot_mm_file)
    factory = getattr(board, 'factory', DEFAULT_FACTORY)

    # 1. メタルマスク開口抜けチェック
    err_op_t, pts_op_t, dp_op_t, _ = _check_metal_mask_opening_for_layer(board, "Top")
    err_op_b, pts_op_b, dp_op_b, _ = _check_metal_mask_opening_for_layer(board, "Bottom")
    name1 = "1. メタルマスク開口抜けチェック (Top/Bottom面)"
    err1 = err_op_t + err_op_b
    if err1:
        results.append(_fmt(name1, "FAIL", f"{len(err1)} 件の開口抜けを検出しました。", err_op_t, pts_op_t, dp_op_t, err_op_b, pts_op_b, dp_op_b))
    elif not has_mm:
        results.append(_fmt(name1, "SKIP", "メタルマスクデータがありません。"))
    else:
        results.append(_fmt(name1, "PASS", "対象パッドのレジスト開口に対し、マスク開口が正常に存在します。"))

    # 2. マスク開口形状チェック
    err_sh_t, pts_sh_t, dp_sh_t, _ = _check_metal_mask_shape_by_factory_for_layer(board, "Top")
    err_sh_b, pts_sh_b, dp_sh_b, _ = _check_metal_mask_shape_by_factory_for_layer(board, "Bottom")
    name2 = f"2. マスク開口形状チェック (工場: {factory} / Top/Bottom面)"
    err2 = err_sh_t + err_sh_b
    req_shape = FACTORY_MASK_SHAPE_RULES.get(factory, FACTORY_MASK_SHAPE_RULES[DEFAULT_FACTORY])["label"]
    if err2:
        results.append(_fmt(name2, "FAIL", f"{factory}規定（{req_shape}）違反が {len(err2)} 件検出されました。", err_sh_t, pts_sh_t, dp_sh_t, err_sh_b, pts_sh_b, dp_sh_b))
    elif not has_mm:
        results.append(_fmt(name2, "SKIP", "メタルマスクデータがありません。"))
    else:
        results.append(_fmt(name2, "PASS", f"全開口が {factory}工場規定（{req_shape}）と一致しています。"))

    # 3. 開口間クリアランスチェック
    err_cl_t, pts_cl_t, dp_cl_t, _ = _check_mask_clearance_for_layer(board, "Top")
    err_cl_b, pts_cl_b, dp_cl_b, _ = _check_mask_clearance_for_layer(board, "Bottom")
    name3 = "3. メタルマスク開口間クリアランス(0.2mm)チェック (Top/Bottom面)"
    err3 = err_cl_t + err_cl_b
    if err3:
        results.append(_fmt(name3, "FAIL", f"0.2mm 未満のクリアランス不足が {len(err3)} 件検出されました。", err_cl_t, pts_cl_t, dp_cl_t, err_cl_b, pts_cl_b, dp_cl_b))
    elif not has_mm:
        results.append(_fmt(name3, "SKIP", "メタルマスクデータがありません。"))
    else:
        results.append(_fmt(name3, "PASS", "全ての開口間で 0.2mm 以上のクリアランスが確保されています。"))

    # 4. シート端・基準穴周辺 侵入チェック
    err_pa_t, pts_pa_t, dp_pa_t, _ = _check_mask_panel_edge_for_layer(board, "Top")
    err_pa_b, pts_pa_b, dp_pa_b, _ = _check_mask_panel_edge_for_layer(board, "Bottom")
    name4 = "4. シート端・基準穴周辺 メタルマスク侵入チェック (Top/Bottom面)"
    err4 = err_pa_t + err_pa_b
    if err4:
        results.append(_fmt(name4, "FAIL", f"禁止領域へのメタルマスク侵入が {len(err4)} 件検出されました。", err_pa_t, pts_pa_t, dp_pa_t, err_pa_b, pts_pa_b, dp_pa_b))
    elif not has_mm:
        results.append(_fmt(name4, "SKIP", "メタルマスクデータがありません。"))
    else:
        results.append(_fmt(name4, "PASS", "面付け後シートの禁止領域にメタルマスクの侵入はありません。"))

    # 5. 最外周矩形(フレーム)データ存在チェック
    err_fr_t, pts_fr_t, dp_fr_t, _ = _check_mask_outer_frame_for_layer(board, "Top")
    err_fr_b, pts_fr_b, dp_fr_b, _ = _check_mask_outer_frame_for_layer(board, "Bottom")
    name5 = "5. 最外周矩形(フレーム)データ存在チェック (Top/Bottom面)"
    err5 = err_fr_t + err_fr_b
    if err5:
        results.append(_fmt(name5, "FAIL", "最外周の矩形データ(フレーム)が見つかりません。", err_fr_t, pts_fr_t, dp_fr_t, err_fr_b, pts_fr_b, dp_fr_b))
    elif not has_mm:
        results.append(_fmt(name5, "SKIP", "メタルマスクデータがありません。"))
    else:
        results.append(_fmt(name5, "PASS", "メタルマスクに最外周の矩形データが正しく存在しています。"))

    return results