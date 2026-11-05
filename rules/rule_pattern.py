import math
import shapely
from shapely.geometry import box, Point, Polygon, LineString
from shapely.affinity import translate, rotate
from shapely.ops import unary_union
from shapely.strtree import STRtree
from data_parser import parse_gerber_to_polygons

# def _fmt(name, status, summary, errors=None, error_pts=None, debug_polys=None):
#     return {
#         "name": name,
#         "status": status,
#         "summary": summary,
#         "errors": errors or [],
#         "error_pts": error_pts or [],
#         "debug_polys": debug_polys or []
#     }

def _get_cached_pattern_poly(board, side):
    attr = f"_cached_pt_{side.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)
    pt_file = board.top_pattern_file if side == 'Top' else board.bot_pattern_file
    if not pt_file:
        return Polygon()
    poly = translate(parse_gerber_to_polygons(pt_file), xoff=board.offset_x, yoff=board.offset_y)
    setattr(board, attr, poly)
    return poly

def _extract_pads_for_pattern(board, layer_name):
    decal_defs = getattr(board, 'decal_pad_defs', {})
    pads = []

    for ref, comp in board.components.items():
        is_top_comp = (comp.get('Layer', 'Top') == 'Top')
        d_name = comp.get('Decal', '')
        d_info = decal_defs.get(d_name, {})
        
        is_th_comp = not d_info.get('is_smd', True)
        if not is_th_comp and comp.get('Layer', 'Top') != layer_name:
            continue

        base_ptype = comp.get('PartType', '').split('@')[0].upper()
        if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'):
            continue

        cx = comp.get('X', 0.0)
        cy = comp.get('Y', 0.0)
        comp_ori = comp.get('Ori', 0.0)

        terms = d_info.get('terminals', [])
        mask_pads = d_info.get('mask_pads', {})
        copper_pads = d_info.get('copper_pads', {})
        pad_dict = copper_pads if copper_pads else mask_pads
        default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})

        is_2pin = (len(terms) == 2)
        th_pins = d_info.get('th_pins', set())

        if terms:
            for t_item in terms:
                tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']
                
                is_th_pin = (pin_num in th_pins) or (0 in th_pins and pin_num not in pad_dict)
                if not is_th_pin and comp.get('Layer', 'Top') != layer_name:
                    continue

                pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
                plen = pdef.get('length', pdef.get('h', 0.5))
                pwid = pdef.get('width', pdef.get('w', 0.45))
                pad_ori = pdef.get('ori', 0.0)
                shape_code = pdef.get('shape', '')

                if shape_code:
                    is_rect = shape_code.startswith('S') or shape_code.startswith('RF')
                else:
                    is_rect = abs(plen - pwid) > 0.05
                    
                min_width = min(plen, pwid)
                radius = min_width / 2.0

                if is_rect:
                    p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
                else:
                    p_box = Point(0, 0).buffer(radius, resolution=16)

                if abs(pad_ori) > 0.01:
                    p_box = rotate(p_box, pad_ori, origin=(0, 0), use_radians=False)
                    
                actual_tx = -tx if (not is_top_comp and layer_name == 'Bottom') else tx
                actual_comp_ori = -comp_ori if (not is_top_comp and layer_name == 'Bottom') else comp_ori
                
                p_box = translate(p_box, xoff=actual_tx, yoff=ty)
                
                if abs(actual_comp_ori) > 0.01:
                    p_box = rotate(p_box, actual_comp_ori, origin=(0, 0), use_radians=False)
                
                p_box = translate(p_box, xoff=cx, yoff=cy)

                pads.append({
                    'ref': ref, 'pin': pin_num, 'poly': p_box,
                    'cx': p_box.centroid.x, 'cy': p_box.centroid.y,
                    'is_2pin': is_2pin, 'is_rect': is_rect, 'min_width': min_width,
                    'abs_ori': (pad_ori + actual_comp_ori) % 360.0
                })

    if hasattr(board, 'asc_raw_text') and getattr(board, 'multiplier', None):
        mult = board.multiplier
        in_route = False
        via_coords = set()
        for line in board.asc_raw_text.splitlines():
            if line.startswith('*ROUTE*'): in_route = True
            elif line.startswith('*') and not line.startswith('*REMARK*'): in_route = False
            
            if in_route and 'VIA' in line.upper():
                parts = line.split()
                if len(parts) >= 3:
                    try:
                        vx = float(parts[0]) * mult
                        vy = float(parts[1]) * mult
                        coord = (round(vx, 3), round(vy, 3))
                        
                        if coord not in via_coords:
                            via_coords.add(coord)
                            v_radius = 0.45 
                            v_poly = Point(vx, vy).buffer(v_radius, resolution=16)
                            pads.append({
                                'ref': 'VIA', 'pin': '-', 'poly': v_poly,
                                'cx': vx, 'cy': vy, 'is_2pin': False,
                                'is_rect': False, 'min_width': v_radius * 2,
                                'abs_ori': 0.0
                            })
                    except ValueError:
                        pass

    return pads

def _check_pattern_traces(board, layer_name):
    pt_poly = _get_cached_pattern_poly(board, layer_name)
    pads = _extract_pads_for_pattern(board, layer_name)

    errors_count, error_pts_count = [], []
    errors_width, error_pts_width = [], []
    errors_td, error_pts_td = [], []
    debug_donuts = []

    if pt_poly.is_empty or not pads:
        return errors_count, error_pts_count, errors_width, error_pts_width, errors_td, error_pts_td, None

    # ★ 劇的最適化1: 激重だった10x10の事前グリッド分割処理を完全に廃止。
    # 結合済みの図形をそのまま空間インデックス(STRtree)に登録する。
    chunks = []
    if pt_poly.geom_type == 'Polygon':
        chunks = [pt_poly]
    elif hasattr(pt_poly, 'geoms'):
        chunks = list(pt_poly.geoms)

    tree = STRtree(chunks)

    for p in pads:
        poly = p['poly']
        px, py = p['cx'], p['cy']
        is_rect = p['is_rect']
        min_width = p['min_width']
        pad_radius = min_width / 2.0
        
        # ★ 劇的最適化2: 円形ポリゴンに対するbuffer()を避ける。
        # (多角形をさらにbufferすると頂点数が爆発し、交差計算が超重くなるため、Pointから直接円を描画する)
        if not is_rect:
            inner_poly = Point(px, py).buffer(pad_radius + 0.01, resolution=8)
            outer_poly = Point(px, py).buffer(pad_radius + 0.20, resolution=8)
        else:
            inner_poly = poly.buffer(0.01, resolution=4)
            outer_poly = poly.buffer(0.20, resolution=4)
            
        donut = outer_poly.difference(inner_poly)

        hit_result = tree.query(donut)
        if len(hit_result) == 0:
            continue
        
        if hasattr(hit_result, 'tolist'):
            hit_indices = hit_result.tolist()
            local_pt = unary_union([chunks[i] for i in hit_indices])
        elif len(hit_result) > 0 and isinstance(hit_result[0], int):
            local_pt = unary_union([chunks[i] for i in hit_result])
        else:
            local_pt = unary_union(hit_result)
            
        inter = local_pt.intersection(donut)
        if inter.is_empty:
            continue

        blobs = []
        if inter.geom_type == 'Polygon':
            blobs.append(inter)
        elif inter.geom_type == 'MultiPolygon':
            blobs.extend(inter.geoms)
        elif inter.geom_type == 'GeometryCollection':
            for g in inter.geoms:
                if g.geom_type == 'Polygon': blobs.append(g)
                elif g.geom_type == 'MultiPolygon': blobs.extend(g.geoms)

        valid_blobs = [b for b in blobs if b.area > 0.002]
        trace_count = len(valid_blobs)
        
        total_area = sum(b.area for b in valid_blobs)
        if total_area >= donut.area * 0.85:
            trace_count = 99 

        if p['is_2pin'] and trace_count >= 3 and trace_count != 99:
            errors_count.append(f"【{layer_name}面】{p['ref']} pin{p['pin']}: 配線が {trace_count} 方向に分岐して引き出されています [X={px:.2f}, Y={py:.2f}]")
            error_pts_count.append((px, py))
            debug_donuts.append(donut)

        if is_rect and trace_count != 99:
            gate_length = min_width + 0.01
            trace_boundary = poly.buffer(0.03, resolution=4).boundary
            has_width_error = False

            for b in valid_blobs:
                line_intersect = b.intersection(trace_boundary)
                if line_intersect.is_empty: continue
                
                lines = []
                if line_intersect.geom_type == 'LineString': lines.append(line_intersect)
                elif line_intersect.geom_type in ('MultiLineString', 'GeometryCollection'):
                    for geom in line_intersect.geoms:
                        if geom.geom_type == 'LineString': lines.append(geom)

                for l in lines:
                    if l.length < 0.005 or l.length > trace_boundary.length * 0.4:
                        continue
                    
                    cx, cy = l.centroid.x, l.centroid.y
                    base_ori = p['abs_ori']
                    angles = [base_ori, base_ori + 45, base_ori + 90, base_ori + 135]
                    
                    for angle in angles:
                        rad = math.radians(angle)
                        dx = math.cos(rad) * (gate_length / 2.0)
                        dy = math.sin(rad) * (gate_length / 2.0)
                        gate_line = LineString([(cx - dx, cy - dy), (cx + dx, cy + dy)])
                        
                        gate_intersect = b.intersection(gate_line)
                        if gate_intersect.length >= gate_length - 0.001:
                            errors_width.append(f"【{layer_name}面】{p['ref']} pin{p['pin']}: パッド幅({min_width:.2f}mm)以上の太い配線で引き出されています [X={px:.2f}, Y={py:.2f}]")
                            error_pts_width.append((px, py))
                            debug_donuts.append(gate_line.buffer(0.01, resolution=2))
                            has_width_error = True
                            break
                if has_width_error:
                    break
                    
        # ★ 新アルゴリズム: ティアドロップチェック (丸形パッド, VIA, DIP)
        if not is_rect and trace_count != 99:
            # ★ 劇的最適化3: Pointから直接外周線を生成(1パッドあたりの頂点数を数千→32に抑制)
            virtual_boundary_02 = Point(px, py).buffer(pad_radius + 0.02, resolution=16).boundary
            virtual_boundary_05 = Point(px, py).buffer(pad_radius + 0.05, resolution=16).boundary
            
            required_len = min_width * 0.8
            
            for b in valid_blobs:
                inter_02 = b.intersection(virtual_boundary_02)
                inter_05 = b.intersection(virtual_boundary_05)
                
                def _get_straight_width(inter):
                    if inter.is_empty: return 0
                    lines = []
                    if inter.geom_type == 'LineString':
                        lines.append(inter)
                    elif inter.geom_type in ('MultiLineString', 'GeometryCollection'):
                        for g in inter.geoms:
                            if g.geom_type == 'LineString': lines.append(g)
                    
                    total_width = 0
                    for line in lines:
                        coords = list(line.coords)
                        if len(coords) >= 2:
                            p1, p2 = coords[0], coords[-1]
                            total_width += math.hypot(p1[0] - p2[0], p1[1] - p2[1])
                    return total_width
                
                width_02 = _get_straight_width(inter_02)
                width_05 = _get_straight_width(inter_05)
                
                if width_02 > 0.05:
                    has_teardrop = (width_02 - width_05) > 0.01
                    is_thick_enough = width_02 >= required_len
                    
                    if not (has_teardrop or is_thick_enough):
                        errors_td.append(f"【{layer_name}面】{p['ref']} pin{p['pin']}: ティアドロップ未成形を検出 (根元幅:{width_02:.2f}mm, 0.05mm先:{width_05:.2f}mm, 規定:{required_len:.2f}mm) [X={px:.2f}, Y={py:.2f}]")
                        error_pts_td.append((px, py))
                        debug_donuts.append(b)

    return errors_count, error_pts_count, errors_width, error_pts_width, errors_td, error_pts_td, unary_union(debug_donuts) if debug_donuts else None

def _check_outline_and_vcut_clearance(board, layer_name):
    pt_poly = _get_cached_pattern_poly(board, layer_name)
    errors, error_pts, debug_polys = [], [], []

    if pt_poly.is_empty or not getattr(board, 'child_polys', None):
        return errors, error_pts, Polygon()

    vcut_lines = []
    if hasattr(board, 'v_cuts') and hasattr(board, 'h_cuts') and hasattr(board, 'min_y'):
        miny, maxy = board.min_y - 5.0, board.max_y + 5.0
        minx, maxx = board.min_x - 5.0, board.max_x + 5.0
        for vx in board.v_cuts: vcut_lines.append(LineString([(vx, miny), (vx, maxy)]))
        for hy in board.h_cuts: vcut_lines.append(LineString([(minx, hy), (maxx, hy)]))

    vcut_union = unary_union(vcut_lines) if vcut_lines else Polygon()
    vcut_forbidden = vcut_union.buffer(0.95) if not vcut_union.is_empty else Polygon()

    def _extract_polygons(geom):
        polys = []
        if geom.is_empty: return polys
        if geom.geom_type == 'Polygon': polys.append(geom)
        elif geom.geom_type == 'MultiPolygon': polys.extend(geom.geoms)
        elif geom.geom_type == 'GeometryCollection':
            for g in geom.geoms:
                if g.geom_type == 'Polygon': polys.append(g)
                elif g.geom_type == 'MultiPolygon': polys.extend(g.geoms)
        return polys

    for idx, child in enumerate(board.child_polys):
        child_vcut_forbidden = child.intersection(vcut_forbidden)
        
        if not vcut_union.is_empty:
            pure_outline_bnd = child.boundary.difference(vcut_union.buffer(0.2))
        else:
            pure_outline_bnd = child.boundary
            
        outline_forbidden = child.intersection(pure_outline_bnd.buffer(0.45))
        
        if not child_vcut_forbidden.is_empty:
            v_inter = pt_poly.intersection(child_vcut_forbidden)
            has_error = False
            for g in _extract_polygons(v_inter):
                if g.area > 0.01:
                    has_error = True
                    debug_polys.append(g)
            if has_error:
                errors.append(f"【{layer_name}面】子基板{idx+1}: Vカット分割ラインから1.0mm以内にパターンが侵入している箇所があります。")

        if not outline_forbidden.is_empty:
            o_inter = pt_poly.intersection(outline_forbidden)
            has_error = False
            for g in _extract_polygons(o_inter):
                if g.area > 0.01:
                    has_error = True
                    debug_polys.append(g)
            if has_error:
                errors.append(f"【{layer_name}面】子基板{idx+1}: 基板外形から0.5mm以内にパターンが侵入している箇所があります。")

    return errors, error_pts, unary_union(debug_polys) if debug_polys else Polygon()

def _check_waste_pattern(board, layer_name):
    pt_poly = _get_cached_pattern_poly(board, layer_name)
    errors, error_pts, debug_polys = [], [], []

    waste_polys = getattr(board, 'waste_polys', [])
    if not pt_poly.is_empty and waste_polys:
        for idx, waste in enumerate(waste_polys):
            area = waste.area
            if area < 5.0: continue
            
            pt_in_waste = pt_poly.intersection(waste)
            pt_area = pt_in_waste.area
            ratio = pt_area / area
            
            cx, cy = waste.centroid.x, waste.centroid.y
            
            if ratio < 0.3:
                errors.append(f"【{layer_name}面】捨て基板{idx+1}: パターンの面積率が {ratio:.1%} です (規定 30% 以上) [X={cx:.2f}, Y={cy:.2f}]")
                error_pts.append((cx, cy))
                debug_polys.append(waste)
                
            poly_count = 0
            if pt_in_waste.geom_type == 'Polygon' and not pt_in_waste.is_empty:
                poly_count = 1
            elif pt_in_waste.geom_type in ('MultiPolygon', 'GeometryCollection'):
                valid_geoms = [g for g in pt_in_waste.geoms if g.geom_type == 'Polygon' and g.area > 0.1]
                poly_count = len(valid_geoms)
                
            if poly_count < 2 and ratio >= 0.05:
                errors.append(f"【{layer_name}面】捨て基板{idx+1}: ベタパターンが複数に分割されていません(現在 {poly_count} 領域) [X={cx:.2f}, Y={cy:.2f}]")
                error_pts.append((cx, cy))
                if waste not in debug_polys: debug_polys.append(waste)

    return errors, error_pts, unary_union(debug_polys) if debug_polys else Polygon()

def _check_acute_angles(board, layer_name):
    pt_poly = _get_cached_pattern_poly(board, layer_name)
    errors, error_pts, debug_polys = [], [], []

    if pt_poly.is_empty:
        return errors, error_pts, Polygon()

    clean_poly = pt_poly.buffer(0).simplify(0.01)
    geoms = clean_poly.geoms if hasattr(clean_poly, 'geoms') else [clean_poly]

    def process_ring(ring):
        coords = list(ring.coords)
        if len(coords) < 4: return
        n = len(coords) - 1
        for i in range(n):
            A = coords[(i - 1) % n]
            B = coords[i]
            C = coords[(i + 1) % n]
            
            len_BA = math.hypot(A[0] - B[0], A[1] - B[1])
            len_BC = math.hypot(C[0] - B[0], C[1] - B[1])
            
            if len_BA < 0.05 or len_BC < 0.05:
                continue
                
            angle_BA = math.degrees(math.atan2(A[1] - B[1], A[0] - B[0]))
            angle_BC = math.degrees(math.atan2(C[1] - B[1], C[0] - B[0]))
            
            diff = abs((angle_BA - angle_BC + 180) % 360 - 180)
            
            if diff < 80.0:
                is_near = any(math.hypot(B[0] - ex, B[1] - ey) < 0.5 for ex, ey in error_pts)
                if not is_near:
                    errors.append(f"【{layer_name}面】交差・屈曲部に鋭角(Acid Trap)を検出しました ({diff:.1f}度) [X={B[0]:.2f}, Y={B[1]:.2f}]")
                    error_pts.append(B)
                    debug_polys.append(Point(B).buffer(0.3))

    for geom in geoms:
        if geom.geom_type == 'Polygon':
            process_ring(geom.exterior)
            for interior in geom.interiors:
                process_ring(interior)

    return errors, error_pts, unary_union(debug_polys) if debug_polys else Polygon()


def check_pattern_rules_top(board):
    results = []
    has_pt = bool(board.top_pattern_file)
    err_cnt_t, pts_cnt_t, err_wid_t, pts_wid_t, err_td_t, pts_td_t, dp1_t = _check_pattern_traces(board, "Top")
    err_out_t, pts_out_t, dp2_t = _check_outline_and_vcut_clearance(board, "Top")
    err_wst_t, pts_wst_t, dp3_t = _check_waste_pattern(board, "Top")
    err_acu_t, pts_acu_t, dp4_t = _check_acute_angles(board, "Top")

    name1 = "1. Top面 2ピン部品 配線引き出し本数チェック"
    if err_cnt_t: results.append(_fmt(name1, "FAIL", f"{len(err_cnt_t)} 件の引き出し本数超過(3本以上)を検出しました。", err_cnt_t, pts_cnt_t, [dp1_t] if dp1_t else []))
    elif not has_pt: results.append(_fmt(name1, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name1, "PASS", "2ピン部品からの配線引き出し本数は正常(2方向以内)です。"))

    name2 = "2. Top面 配線引き出し幅(太さ)チェック"
    if err_wid_t: results.append(_fmt(name2, "FAIL", f"{len(err_wid_t)} 件の太すぎる配線引き出し(マンハッタン原因)を検出しました。", err_wid_t, pts_wid_t, [dp1_t] if dp1_t else []))
    elif not has_pt: results.append(_fmt(name2, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name2, "PASS", "各パッドからの配線引き出し幅は正常(パッド幅未満)です。"))

    name3 = "3. Top面 基板外形(0.5mm)・Vカット(1.0mm) クリアランスチェック"
    if err_out_t: results.append(_fmt(name3, "FAIL", f"{len(err_out_t)} 件のクリアランス違反を検出しました。", err_out_t, pts_out_t, [dp2_t] if dp2_t else []))
    elif not has_pt: results.append(_fmt(name3, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name3, "PASS", "子基板外形およびVカットラインからの距離は正常に保たれています。"))

    name4 = "4. Top面 捨て基板 銅箔面積(30%以上)・分割チェック"
    if not getattr(board, 'waste_polys', []): results.append(_fmt(name4, "SKIP", "捨て基板が存在しないためスキップしました。"))
    elif err_wst_t: results.append(_fmt(name4, "FAIL", f"{len(err_wst_t)} 件の捨て基板ルール違反を検出しました。", err_wst_t, pts_wst_t, [dp3_t] if dp3_t else []))
    elif not has_pt: results.append(_fmt(name4, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name4, "PASS", "捨て基板の銅箔面積(30%以上)と分割要件は満たされています。"))

    name5 = "5. Top面 鋭角パターン(アシッドトラップ)チェック"
    if err_acu_t: results.append(_fmt(name5, "FAIL", f"{len(err_acu_t)} 件の鋭角パターンを検出しました。", err_acu_t, pts_acu_t, [dp4_t] if dp4_t else []))
    elif not has_pt: results.append(_fmt(name5, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name5, "PASS", "パターンの鋭角(Acid Trap)は検出されませんでした。"))

    name6 = "6. Top面 ティアドロップ未成形チェック (SMD/DIP/VIA)"
    if err_td_t: results.append(_fmt(name6, "FAIL", f"{len(err_td_t)} 件のティアドロップ未成形を検出しました。", err_td_t, pts_td_t, [dp1_t] if dp1_t else []))
    elif not has_pt: results.append(_fmt(name6, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name6, "PASS", "対象パッド・VIAのティアドロップは正常に成形されています。"))

    return results

def check_pattern_rules_bot(board):
    results = []
    has_pt = bool(board.bot_pattern_file)
    err_cnt_b, pts_cnt_b, err_wid_b, pts_wid_b, err_td_b, pts_td_b, dp1_b = _check_pattern_traces(board, "Bottom")
    err_out_b, pts_out_b, dp2_b = _check_outline_and_vcut_clearance(board, "Bottom")
    err_wst_b, pts_wst_b, dp3_b = _check_waste_pattern(board, "Bottom")
    err_acu_b, pts_acu_b, dp4_b = _check_acute_angles(board, "Bottom")

    name1 = "7. Bottom面 2ピン部品 配線引き出し本数チェック"
    if err_cnt_b: results.append(_fmt(name1, "FAIL", f"{len(err_cnt_b)} 件の引き出し本数超過(3本以上)を検出しました。", err_cnt_b, pts_cnt_b, [dp1_b] if dp1_b else []))
    elif not has_pt: results.append(_fmt(name1, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name1, "PASS", "2ピン部品からの配線引き出し本数は正常(2方向以内)です。"))

    name2 = "8. Bottom面 配線引き出し幅(太さ)チェック"
    if err_wid_b: results.append(_fmt(name2, "FAIL", f"{len(err_wid_b)} 件の太すぎる配線引き出し(マンハッタン原因)を検出しました。", err_wid_b, pts_wid_b, [dp1_b] if dp1_b else []))
    elif not has_pt: results.append(_fmt(name2, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name2, "PASS", "各パッドからの配線引き出し幅は正常(パッド幅未満)です。"))

    name3 = "9. Bottom面 基板外形(0.5mm)・Vカット(1.0mm) クリアランスチェック"
    if err_out_b: results.append(_fmt(name3, "FAIL", f"{len(err_out_b)} 件のクリアランス違反を検出しました。", err_out_b, pts_out_b, [dp2_b] if dp2_b else []))
    elif not has_pt: results.append(_fmt(name3, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name3, "PASS", "子基板外形およびVカットラインからの距離は正常に保たれています。"))

    name4 = "10. Bottom面 捨て基板 銅箔面積(30%以上)・分割チェック"
    if not getattr(board, 'waste_polys', []): results.append(_fmt(name4, "SKIP", "捨て基板が存在しないためスキップしました。"))
    elif err_wst_b: results.append(_fmt(name4, "FAIL", f"{len(err_wst_b)} 件の捨て基板ルール違反を検出しました。", err_wst_b, pts_wst_b, [dp3_b] if dp3_b else []))
    elif not has_pt: results.append(_fmt(name4, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name4, "PASS", "捨て基板の銅箔面積(30%以上)と分割要件は満たされています。"))

    name5 = "11. Bottom面 鋭角パターン(アシッドトラップ)チェック"
    if err_acu_b: results.append(_fmt(name5, "FAIL", f"{len(err_acu_b)} 件の鋭角パターンを検出しました。", err_acu_b, pts_acu_b, [dp4_b] if dp4_b else []))
    elif not has_pt: results.append(_fmt(name5, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name5, "PASS", "パターンの鋭角(Acid Trap)は検出されませんでした。"))

    name6 = "12. Bottom面 ティアドロップ未成形チェック (SMD/DIP/VIA)"
    if err_td_b: results.append(_fmt(name6, "FAIL", f"{len(err_td_b)} 件のティアドロップ未成形を検出しました。", err_td_b, pts_td_b, [dp1_b] if dp1_b else []))
    elif not has_pt: results.append(_fmt(name6, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name6, "PASS", "対象パッド・VIAのティアドロップは正常に成形されています。"))

    return results

def _fmt(name, status, summary, err_t=None, pts_t=None, dp_t=None, err_b=None, pts_b=None, dp_b=None):
    err_t = err_t or []
    pts_t = pts_t or []
    err_b = err_b or []
    pts_b = pts_b or []
    
    # unary_union された単一のオブジェクト(MultiPolygon等)をリストに分解するヘルパー関数
    def _to_list(geom):
        if not geom or geom.is_empty:
            return []
        if geom.geom_type == 'Polygon':
            return [geom]
        elif hasattr(geom, 'geoms'):
            return list(geom.geoms)
        return []

    list_dp_t = _to_list(dp_t)
    list_dp_b = _to_list(dp_b)

    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": err_t + err_b,
        "error_pts": pts_t + pts_b,
        # 既存ビューワー互換用: リストとして合体
        "debug_polys": list_dp_t + list_dp_b, 
        # 新規追加: ビューワー側でのレイヤー振り分け描画用データ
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


def run_all_pattern_rules(board):
    err_cnt_t, pts_cnt_t, err_wid_t, pts_wid_t, err_td_t, pts_td_t, dp1_t = _check_pattern_traces(board, "Top")
    err_cnt_b, pts_cnt_b, err_wid_b, pts_wid_b, err_td_b, pts_td_b, dp1_b = _check_pattern_traces(board, "Bottom")
    
    err_out_t, pts_out_t, dp2_t = _check_outline_and_vcut_clearance(board, "Top")
    err_out_b, pts_out_b, dp2_b = _check_outline_and_vcut_clearance(board, "Bottom")
    
    err_wst_t, pts_wst_t, dp3_t = _check_waste_pattern(board, "Top")
    err_wst_b, pts_wst_b, dp3_b = _check_waste_pattern(board, "Bottom")
    
    err_acu_t, pts_acu_t, dp4_t = _check_acute_angles(board, "Top")
    err_acu_b, pts_acu_b, dp4_b = _check_acute_angles(board, "Bottom")
    
    results = []
    has_pt = bool(board.top_pattern_file or board.bot_pattern_file)
    has_waste = bool(getattr(board, 'waste_polys', []))
    
    name1 = "1. 2ピン部品 配線引き出し本数チェック (Top/Bottom面)"
    err1 = err_cnt_t + err_cnt_b
    if err1: results.append(_fmt(name1, "FAIL", f"{len(err1)} 件の引き出し本数超過(3本以上)を検出しました。", err_cnt_t, pts_cnt_t, dp1_t, err_cnt_b, pts_cnt_b, dp1_b))
    elif not has_pt: results.append(_fmt(name1, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name1, "PASS", "2ピン部品からの配線引き出し本数は正常(2方向以内)です。"))
    
    name2 = "2. 配線引き出し幅(太さ)チェック (Top/Bottom面)"
    err2 = err_wid_t + err_wid_b
    if err2: results.append(_fmt(name2, "FAIL", f"{len(err2)} 件の太すぎる配線引き出し(マンハッタン原因)を検出しました。", err_wid_t, pts_wid_t, dp1_t, err_wid_b, pts_wid_b, dp1_b))
    elif not has_pt: results.append(_fmt(name2, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name2, "PASS", "各パッドからの配線引き出し幅は正常(パッド幅未満)です。"))
    
    name3 = "3. 基板外形(0.5mm)・Vカット(1.0mm) クリアランスチェック (Top/Bottom面)"
    err3 = err_out_t + err_out_b
    if err3: results.append(_fmt(name3, "FAIL", f"{len(err3)} 件のクリアランス違反を検出しました。", err_out_t, pts_out_t, dp2_t, err_out_b, pts_out_b, dp2_b))
    elif not has_pt: results.append(_fmt(name3, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name3, "PASS", "子基板外形およびVカットラインからの距離は正常に保たれています。"))
    
    name4 = "4. 捨て基板 銅箔面積(30%以上)・分割チェック (Top/Bottom面)"
    err4 = err_wst_t + err_wst_b
    if not has_waste: results.append(_fmt(name4, "SKIP", "捨て基板が存在しないためスキップしました。"))
    elif err4: results.append(_fmt(name4, "FAIL", f"{len(err4)} 件の捨て基板ルール違反を検出しました。", err_wst_t, pts_wst_t, dp3_t, err_wst_b, pts_wst_b, dp3_b))
    elif not has_pt: results.append(_fmt(name4, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name4, "PASS", "捨て基板の銅箔面積(30%以上)と分割要件は満たされています。"))
    
    name5 = "5. 鋭角パターン(アシッドトラップ)チェック (Top/Bottom面)"
    err5 = err_acu_t + err_acu_b
    if err5: results.append(_fmt(name5, "FAIL", f"{len(err5)} 件の鋭角パターンを検出しました。", err_acu_t, pts_acu_t, dp4_t, err_acu_b, pts_acu_b, dp4_b))
    elif not has_pt: results.append(_fmt(name5, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name5, "PASS", "パターンの鋭角(Acid Trap)は検出されませんでした。"))
    
    name6 = "6. ティアドロップ未成形チェック (Top/Bottom面, SMD/DIP/VIA)"
    err6 = err_td_t + err_td_b
    if err6: results.append(_fmt(name6, "FAIL", f"{len(err6)} 件のティアドロップ未成形を検出しました。", err_td_t, pts_td_t, dp1_t, err_td_b, pts_td_b, dp1_b))
    elif not has_pt: results.append(_fmt(name6, "SKIP", "パターンデータがありません。"))
    else: results.append(_fmt(name6, "PASS", "対象パッド・VIAのティアドロップは正常に成形されています。"))

    return results