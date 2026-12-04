import math
from shapely.geometry import box, Point, Polygon, LineString
from shapely.affinity import translate, rotate, scale
from shapely.ops import unary_union
from shapely.strtree import STRtree
from data_parser import parse_gerber_to_polygons

def _fmt(name, status, summary, err_t=None, pts_t=None, dp_t=None, err_b=None, pts_b=None, dp_b=None):
    err_t = err_t or []
    pts_t = pts_t or []
    err_b = err_b or []
    pts_b = pts_b or []
    
    def _to_list(geom):
        if not geom or (hasattr(geom, 'is_empty') and geom.is_empty):
            return []
        if type(geom) is list:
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
    
    geoms = raw_poly.geoms if hasattr(raw_poly, 'geoms') else [raw_poly]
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

# def _extract_smd_pads_for_layer(board, layer_name):
#     decal_defs = getattr(board, 'decal_pad_defs', {})
#     pads = []
    
#     # ★デバッグ：ガーバーとの照合を完全に無効化
#     resist_tree = None 

#     for ref, comp in board.components.items():
#         if comp.get('Layer', 'Top') != layer_name: continue
#         base_ptype = comp.get('PartType', '').split('@')[0].upper()
#         if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'): continue

#         d_name = comp.get('Decal', '')
#         d_info = decal_defs.get(d_name, {})

#         cx, cy, comp_ori = comp.get('X', 0.0), comp.get('Y', 0.0), comp.get('Ori', 0.0)
#         terms = d_info.get('terminals', [])
#         mask_pads = d_info.get('mask_pads', {})
#         copper_pads = d_info.get('copper_pads', {})
#         pad_dict = mask_pads if mask_pads else copper_pads
#         default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})

#         if terms:
#             for t_item in terms:
#                 tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']
                
#                 # ★デバッグ：THスキップも無効化し、強制的に全ピンを描画
#                 pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
#                 plen, pwid, pad_ori = pdef.get('length', pdef.get('h', 0.5)), pdef.get('width', pdef.get('w', 0.45)), pdef.get('ori', 0.0)

#                 p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
#                 if abs(pad_ori) > 0.01:
#                     actual_pad_ori = -pad_ori if layer_name == 'Bottom' else pad_ori
#                     p_box = rotate(p_box, actual_pad_ori, origin=(0, 0), use_radians=False)
                
#                 actual_tx = -tx if layer_name == 'Bottom' else tx
#                 actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
                
#                 p_box = translate(p_box, xoff=actual_tx, yoff=ty)
#                 if abs(actual_comp_ori) > 0.01:
#                     p_box = rotate(p_box, actual_comp_ori, origin=(0, 0), use_radians=False)
#                 p_box = translate(p_box, xoff=cx, yoff=cy)

#                 # ガーバーとすり替えず、計算結果の枠(p_box)をそのまま採用
#                 target_geoms = [p_box]

#                 for sub_idx, g in enumerate(target_geoms):
#                     pads.append({'ref': ref, 'pin': f"{pin_num}-{sub_idx+1}" if len(target_geoms) > 1 else str(pin_num), 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})
#         else:
#             w, h = (0.5, 1.0) if '1005' in d_name else (0.3, 0.6)
#             p_box = box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
            
#             actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
#             if abs(actual_comp_ori) > 0.01:
#                 p_box = rotate(p_box, actual_comp_ori, origin=(0,0), use_radians=False)
#             p_box = translate(p_box, xoff=cx, yoff=cy)

#             # 同様にそのまま採用
#             target_geoms = [p_box]

#             for sub_idx, g in enumerate(target_geoms):
#                 pads.append({'ref': ref, 'pin': f"1-{sub_idx+1}" if len(target_geoms) > 1 else "1", 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})

#     return pads

# def _check_metal_mask_opening_for_layer(board, layer_name):
#     pads = _extract_smd_pads_for_layer(board, layer_name)
    
#     # ★デバッグ：抽出したすべてのASCパッド枠をビューワーに送る
#     debug_polys = [p['poly'] for p in pads]

#     # デバッグ中はエラーのバツ印を出さないようにする
#     errors, error_pts = [], []
    
#     return errors, error_pts, debug_polys, "Checked"

def _extract_smd_pads_for_layer(board, layer_name):
    decal_defs = getattr(board, 'decal_pad_defs', {})
    
    # ★ デバッグ用：レジストガーバーとの重ね合わせ(すり替え)を完全に無効化する
    resist_tree = None

    pads = []
    for ref, comp in board.components.items():
        if comp.get('Layer', 'Top') != layer_name: continue
        base_ptype = comp.get('PartType', '').split('@')[0].upper()
        if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'): continue

        d_name = comp.get('Decal', '')
        d_info = decal_defs.get(d_name, {})

        cx, cy, comp_ori = comp.get('X', 0.0), comp.get('Y', 0.0), comp.get('Ori', 0.0)
        terms = d_info.get('terminals', [])
        mask_pads = d_info.get('mask_pads', {})
        copper_pads = d_info.get('copper_pads', {})
        pad_dict = mask_pads if mask_pads else copper_pads
        default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})
        
        th_pins = d_info.get('th_pins', set())

        if terms:
            for t_item in terms:
                tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']
                
                is_th = False
                if pin_num in th_pins:
                    is_th = True
                elif 0 in th_pins and pin_num not in mask_pads and pin_num not in copper_pads:
                    is_th = True
                    
                # if is_th:
                #     continue

                pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
                plen, pwid, pad_ori = pdef.get('length', pdef.get('h', 0.5)), pdef.get('width', pdef.get('w', 0.45)), pdef.get('ori', 0.0)

                p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
                if abs(pad_ori) > 0.01:
                    actual_pad_ori = -pad_ori if layer_name == 'Bottom' else pad_ori
                    p_box = rotate(p_box, actual_pad_ori, origin=(0, 0), use_radians=False)
                
                actual_tx = -tx if layer_name == 'Bottom' else tx
                actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
                
                p_box = translate(p_box, xoff=actual_tx, yoff=ty)
                if abs(actual_comp_ori) > 0.01:
                    p_box = rotate(p_box, actual_comp_ori, origin=(0, 0), use_radians=False)
                p_box = translate(p_box, xoff=cx, yoff=cy)

                # ガーバーへのすり替えを行わず、計算結果の p_box を直接採用する
                target_geoms = [p_box]
                for sub_idx, g in enumerate(target_geoms):
                    pads.append({'ref': ref, 'pin': f"{pin_num}-{sub_idx+1}" if len(target_geoms) > 1 else str(pin_num), 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})
        else:
            if not d_info.get('is_smd', True):
                continue
                
            w, h = (0.5, 1.0) if '1005' in d_name else (0.3, 0.6)
            p_box = box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
            
            actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
            if abs(actual_comp_ori) > 0.01:
                p_box = rotate(p_box, actual_comp_ori, origin=(0,0), use_radians=False)
            p_box = translate(p_box, xoff=cx, yoff=cy)

            # ガーバーへのすり替えを行わず、計算結果の p_box を直接採用する
            target_geoms = [p_box]
            for sub_idx, g in enumerate(target_geoms):
                pads.append({'ref': ref, 'pin': f"1-{sub_idx+1}" if len(target_geoms) > 1 else "1", 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})

    return pads
# def _extract_smd_pads_for_layer(board, layer_name):
#     decal_defs = getattr(board, 'decal_pad_defs', {})
#     resist_poly = _get_cached_mask_poly(board, layer_name)
    
#     resist_geoms = resist_poly.geoms if hasattr(resist_poly, 'geoms') else [resist_poly]
#     has_resist = bool(resist_geoms and not resist_poly.is_empty)
#     resist_tree = STRtree(resist_geoms) if has_resist else None

#     pads = []
#     for ref, comp in board.components.items():
#         if comp.get('Layer', 'Top') != layer_name: continue
#         base_ptype = comp.get('PartType', '').split('@')[0].upper()
#         if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'): continue

#         d_name = comp.get('Decal', '')
#         d_info = decal_defs.get(d_name, {})

#         cx, cy, comp_ori = comp.get('X', 0.0), comp.get('Y', 0.0), comp.get('Ori', 0.0)
#         terms = d_info.get('terminals', [])
#         mask_pads = d_info.get('mask_pads', {})
#         copper_pads = d_info.get('copper_pads', {})
#         pad_dict = mask_pads if mask_pads else copper_pads
#         default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})
        
#         th_pins = d_info.get('th_pins', set())

#         if terms:
#             for t_item in terms:
#                 tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']
                
#                 is_th = False
#                 if pin_num in th_pins:
#                     is_th = True
#                 elif 0 in th_pins and pin_num not in mask_pads and pin_num not in copper_pads:
#                     is_th = True
                    
#                 if is_th:
#                     continue

#                 pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
#                 plen, pwid, pad_ori = pdef.get('length', pdef.get('h', 0.5)), pdef.get('width', pdef.get('w', 0.45)), pdef.get('ori', 0.0)

#                 p_box = box(-pwid / 2.0, -plen / 2.0, pwid / 2.0, plen / 2.0)
#                 if abs(pad_ori) > 0.01:
#                     actual_pad_ori = -pad_ori if layer_name == 'Bottom' else pad_ori
#                     p_box = rotate(p_box, actual_pad_ori, origin=(0, 0), use_radians=False)
                
#                 # ★ 再修正: Bottom面部品のピン座標と回転を反転させる (ズレ修正)
#                 actual_tx = -tx if layer_name == 'Bottom' else tx
#                 actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
                
#                 p_box = translate(p_box, xoff=actual_tx, yoff=ty)
#                 if abs(actual_comp_ori) > 0.01:
#                     p_box = rotate(p_box, actual_comp_ori, origin=(0, 0), use_radians=False)
#                 p_box = translate(p_box, xoff=cx, yoff=cy)

#                 target_geoms = []
#                 if resist_tree:
#                     hit_idx = resist_tree.query(p_box)
#                     valid_hits = [resist_geoms[i] for i in hit_idx if resist_geoms[i].intersects(p_box) and resist_geoms[i].area > 0.005]
                    
#                     if valid_hits:
#                         # 面積最大の図形のみ採用しVIAを除外
#                         best_geom = max(valid_hits, key=lambda g: g.intersection(p_box).area)
#                         target_geoms = [best_geom]

#                 if not target_geoms: target_geoms = [p_box]
#                 for sub_idx, g in enumerate(target_geoms):
#                     pads.append({'ref': ref, 'pin': f"{pin_num}-{sub_idx+1}" if len(target_geoms) > 1 else str(pin_num), 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})
#         else:
#             if not d_info.get('is_smd', True):
#                 continue
                
#             w, h = (0.5, 1.0) if '1005' in d_name else (0.3, 0.6)
#             b = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
            
#             actual_comp_ori = -comp_ori if layer_name == 'Bottom' else comp_ori
#             if abs(actual_comp_ori) > 0.01:
#                 b = rotate(b, actual_comp_ori, origin=(cx, cy), use_radians=False)

#             target_geoms = []
#             if resist_tree:
#                 hit_idx = resist_tree.query(b)
#                 valid_hits = [resist_geoms[i] for i in hit_idx if resist_geoms[i].intersects(b) and resist_geoms[i].area > 0.005]
                
#                 if valid_hits:
#                     best_geom = max(valid_hits, key=lambda g: g.intersection(b).area)
#                     target_geoms = [best_geom]

#             if not target_geoms: target_geoms = [b]
#             for sub_idx, g in enumerate(target_geoms):
#                 pads.append({'ref': ref, 'pin': f"1-{sub_idx+1}" if len(target_geoms) > 1 else "1", 'poly': g, 'cx': g.centroid.x, 'cy': g.centroid.y, 'decal': d_name})

#     return pads

def _check_metal_mask_opening_for_layer(board, layer_name):
    pads = _extract_smd_pads_for_layer(board, layer_name)
    mm_file = board.top_mm_file if layer_name == "Top" else board.bot_mm_file
    
    # ★ デバッグ用：抽出したすべてのASCパッド枠をビューワーに描画させる
    debug_polys = [p['poly'] for p in pads]

    if not pads: return [], [], debug_polys, "No_SMD"
    if not mm_file: return ["ガーバーファイルなし"], [], debug_polys, "No_Gerber"

    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty: return ["有効な開口なし"], [], debug_polys, "No_Opening"

    mm_geoms = mm_poly.geoms if hasattr(mm_poly, 'geoms') else [mm_poly]
    mm_tree = STRtree(mm_geoms) if mm_geoms else None

    errors, error_pts = [], []
    for p in pads:
        poly, cx, cy, ref, pin = p['poly'], p['cx'], p['cy'], p['ref'], p['pin']
        inter = Polygon()
        if mm_tree:
            hit_idx = mm_tree.query(poly)
            if len(hit_idx) > 0:
                inter = poly.intersection(unary_union([mm_geoms[i] for i in hit_idx]))

        if inter.is_empty or inter.area < 0.001:
            errors.append(f"【{layer_name}面】{ref} pin{pin}: レジスト開口部にメタルマスク開口がありません [X={cx:.2f}, Y={cy:.2f}]")
            error_pts.append((cx, cy))
            
    return errors, error_pts, debug_polys, "Checked"

# def _check_metal_mask_opening_for_layer(board, layer_name):
#     pads = _extract_smd_pads_for_layer(board, layer_name)
#     mm_file = board.top_mm_file if layer_name == "Top" else board.bot_mm_file
    
#     if not pads: return [], [], None, "No_SMD"
#     if not mm_file: return ["ガーバーファイルなし"], [], None, "No_Gerber"

#     mm_poly = _get_cached_mm_poly(board, layer_name)
#     if mm_poly.is_empty: return ["有効な開口なし"], [], None, "No_Opening"

#     mm_geoms = mm_poly.geoms if hasattr(mm_poly, 'geoms') else [mm_poly]
#     mm_tree = STRtree(mm_geoms) if mm_geoms else None

#     errors, error_pts = [], []
#     for p in pads:
#         poly, cx, cy, ref, pin = p['poly'], p['cx'], p['cy'], p['ref'], p['pin']
#         inter = Polygon()
#         if mm_tree:
#             hit_idx = mm_tree.query(poly)
#             if len(hit_idx) > 0:
#                 inter = poly.intersection(unary_union([mm_geoms[i] for i in hit_idx]))

#         if inter.is_empty or inter.area < 0.001:
#             errors.append(f"【{layer_name}面】{ref} pin{pin}: レジスト開口部にメタルマスク開口がありません [X={cx:.2f}, Y={cy:.2f}]")
#             error_pts.append((cx, cy))
            
#     return errors, error_pts, None, "Checked"

def _check_metal_mask_shape_by_factory_for_layer(board, layer_name):
    factory = getattr(board, 'factory', '秋田')
    mm_file = board.top_mm_file if layer_name == "Top" else board.bot_mm_file
    if not mm_file: return [], [], None, "No_Gerber"

    pads = _extract_smd_pads_for_layer(board, layer_name)
    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty: return [], [], None, "No_Opening"

    mm_geoms = mm_poly.geoms if hasattr(mm_poly, 'geoms') else [mm_poly]
    mm_tree = STRtree(mm_geoms) if mm_geoms else None

    errors, error_pts, total = [], [], 0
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
        if mm_tree:
            hit_idx = mm_tree.query(p['poly'])
            matched_masks = [mm_geoms[i] for i in hit_idx if mm_geoms[i].intersects(p['poly'])]

        if not matched_masks: continue
        total += 1
        best_mask = max(matched_masks, key=lambda g: g.intersection(p['poly']).area)
        rect = best_mask.minimum_rotated_rectangle
        if rect.area < 0.001: continue

        is_rectangle = False
        if "_CHINA" in p.get('decal', '').upper():
            is_rectangle = True
        else:
            rect_coords = list(rect.exterior.coords)
            edge1 = math.hypot(rect_coords[0][0] - rect_coords[1][0], rect_coords[0][1] - rect_coords[1][1])
            edge2 = math.hypot(rect_coords[1][0] - rect_coords[2][0], rect_coords[1][1] - rect_coords[2][1])
            min_side = min(edge1, edge2)
            
            rect_area = rect.area
            actual_area = best_mask.area
            
            missing_area_ratio = (rect_area - actual_area) / rect_area if rect_area > 0 else 0
            
            if missing_area_ratio >= 0.015:
                is_rectangle = False  # 角が丸いので合格(長丸扱い)
            else:
                is_rectangle = True   # 角が尖っているので角型

        if factory == "秋田" and is_rectangle:
            errors.append(f"【{layer_name}面】{p['ref']} pin{p['pin']} ({p.get('decal')}): 秋田規定(長丸)に反して「角型」です [X={p['cx']:.2f}, Y={p['cy']:.2f}]")
            error_pts.append((p['cx'], p['cy']))
        elif factory == "東莞" and not is_rectangle:
            errors.append(f"【{layer_name}面】{p['ref']} pin{p['pin']} ({p.get('decal')}): 東莞規定(角型)に反して「長丸」です [X={p['cx']:.2f}, Y={p['cy']:.2f}]")
            error_pts.append((p['cx'], p['cy']))
            
    return errors, error_pts, None, total

def _check_mask_clearance_for_layer(board, layer_name):
    mm_poly = _get_cached_mm_poly(board, layer_name)
    if mm_poly.is_empty: return [], [], None, "No_Gerber"
        
    geoms = mm_poly.geoms if hasattr(mm_poly, 'geoms') else [mm_poly]
    if len(geoms) < 2: return [], [], None, "Not_Enough_Openings"
        
    tree = STRtree(geoms)
    errors, error_pts, debug_polys = [], [], []
    
    for i, geom in enumerate(geoms):
        minx, miny, maxx, maxy = geom.bounds
        search_box = box(minx - 0.205, miny - 0.205, maxx + 0.205, maxy + 0.205)
        hit_result = tree.query(search_box)
        
        if hasattr(hit_result, 'tolist'): hit_indices = hit_result.tolist()
        elif len(hit_result) > 0 and isinstance(hit_result[0], int): hit_indices = list(hit_result)
        else: hit_indices = [j for j, g in enumerate(geoms) if g in hit_result]
            
        for j in hit_indices:
            if i >= j: continue  
            
            other_geom = geoms[j]
            dist = geom.distance(other_geom)
            if dist < 0.199:
                p1, p2 = geom.centroid, other_geom.centroid
                err_x, err_y = (p1.x + p2.x) / 2.0, (p1.y + p2.y) / 2.0
                errors.append(f"【{layer_name}面】開口間クリアランスが {dist:.3f}mm です (規定 0.2mm 以上) [X={err_x:.2f}, Y={err_y:.2f}]")
                error_pts.append((err_x, err_y))
                debug_polys.append(LineString([p1, p2]).buffer(0.05))
                
    return errors, error_pts, debug_polys, "Checked"

def _check_mask_panel_edge_for_layer(board, layer_name):
    from rules.rule_placement import _build_placement_context
    ctx = _build_placement_context(board)
    
    decal_defs = getattr(board, 'decal_pad_defs', {})
    panelized_dict = ctx.get('panelized_top' if layer_name == 'Top' else 'panelized_bot', {})
    if not panelized_dict: return [], [], None, "No_SMD"
    if not ctx.get('entire_panel'): return [], [], None, "No_Panel"
        
    min_x, min_y, max_x, max_y = ctx['entire_panel'].bounds
    
    top_forbidden = box(min_x - 5.0, max_y - 4.0, max_x + 5.0, max_y + 5.0)
    bot_forbidden = box(min_x - 5.0, min_y - 5.0, max_x + 5.0, min_y + 4.0)
    bl_forbidden  = box(min_x - 1.0, min_y - 1.0, min_x + 10.0, min_y + 8.0)
    br_forbidden  = box(max_x - 8.0, min_y - 1.0, max_x + 1.0, min_y + 8.0)
    forbidden_zone = unary_union([top_forbidden, bot_forbidden, bl_forbidden, br_forbidden])
    
    errors, error_pts = [], []
    for panelized_ref, data in panelized_dict.items():
        if not data.get('is_smd'): continue
        base_ptype = data.get('category', '').upper()
        if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'): continue
            
        d_name = data.get('decal', '')
        d_info = decal_defs.get(d_name, {})
        
        terms = d_info.get('terminals', [])
        pad_dict = d_info.get('mask_pads') or d_info.get('copper_pads', {})
        default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})

        if terms:
            for t_item in terms:
                tx, ty, pin_num = t_item['tx'], t_item['ty'], t_item['pin']
                pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
                plen, pwid, pad_ori = pdef.get('length', pdef.get('h', 0.5)), pdef.get('width', pdef.get('w', 0.45)), pdef.get('ori', 0.0)

                p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
                if abs(pad_ori) > 0.01: p_box = rotate(p_box, pad_ori, origin=(0, 0), use_radians=False)
                p_box = translate(p_box, xoff=tx, yoff=ty)
                
                comp_ori = data.get('ori', 0.0)
                if abs(comp_ori) > 0.01: p_box = rotate(p_box, comp_ori, origin=(0, 0), use_radians=False)
                
                px, py = data['poly'].centroid.x, data['poly'].centroid.y
                p_box = translate(p_box, xoff=px, yoff=py)

                if forbidden_zone.intersects(p_box):
                    errors.append(f"【{layer_name}面】{panelized_ref} pin{pin_num}: 面付け後の禁止領域にメタルマスクが侵入しています [X={px:.2f}, Y={py:.2f}]")
                    error_pts.append((px, py))
        else:
            w, h = (0.5, 1.0) if '1005' in d_name else (0.3, 0.6)
            p_box = box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
            comp_ori = data.get('ori', 0.0)
            if abs(comp_ori) > 0.01: p_box = rotate(p_box, comp_ori, origin=(0,0), use_radians=False)
            px, py = data['poly'].centroid.x, data['poly'].centroid.y
            p_box = translate(p_box, xoff=px, yoff=py)
            
            if forbidden_zone.intersects(p_box):
                errors.append(f"【{layer_name}面】{panelized_ref}: 面付け後の禁止領域にメタルマスクが侵入しています [X={px:.2f}, Y={py:.2f}]")
                error_pts.append((px, py))

    return errors, error_pts, [forbidden_zone] if errors else None, "Checked"

def _check_mask_outer_frame_for_layer(board, layer_name):
    mm_file = board.top_mm_file if layer_name == 'Top' else board.bot_mm_file
    if not mm_file: return [], [], None, "No_Gerber"
        
    _, frames_poly = _get_cached_mm_polys(board, layer_name)
    if frames_poly.is_empty: 
        return [f"【{layer_name}面】メタルマスクに最外周の矩形データ(フレーム)が見つかりません。"], [], None, "Fail"
        
    return [], [], [frames_poly], "Pass"

def run_all_mask_rules(board):
    results = []
    has_mm = bool(board.top_mm_file or board.bot_mm_file)
    factory = getattr(board, 'factory', '秋田')

    # 1. メタルマスク開口抜けチェック
    err_op_t, pts_op_t, dp_op_t, status_op_t = _check_metal_mask_opening_for_layer(board, "Top")
    err_op_b, pts_op_b, dp_op_b, status_op_b = _check_metal_mask_opening_for_layer(board, "Bottom")
    name1 = "1. メタルマスク開口抜けチェック (Top/Bottom面)"
    err1 = err_op_t + err_op_b
    if err1: results.append(_fmt(name1, "FAIL", f"{len(err1)} 件の開口抜けを検出しました。", err_op_t, pts_op_t, dp_op_t, err_op_b, pts_op_b, dp_op_b))
    elif not has_mm: results.append(_fmt(name1, "SKIP", "メタルマスクデータがありません。"))
    else: results.append(_fmt(name1, "PASS", "対象パッドのレジスト開口に対し、マスク開口が正常に存在します。"))

    # 2. マスク開口形状チェック
    err_sh_t, pts_sh_t, dp_sh_t, tot_t = _check_metal_mask_shape_by_factory_for_layer(board, "Top")
    err_sh_b, pts_sh_b, dp_sh_b, tot_b = _check_metal_mask_shape_by_factory_for_layer(board, "Bottom")
    name2 = f"2. マスク開口形状チェック (工場: {factory} / Top/Bottom面)"
    err2 = err_sh_t + err_sh_b
    req_shape = "長丸(ラウンド)" if factory == "秋田" else "角型"
    if err2: results.append(_fmt(name2, "FAIL", f"{factory}規定（{req_shape}）違反が {len(err2)} 件検出されました。", err_sh_t, pts_sh_t, dp_sh_t, err_sh_b, pts_sh_b, dp_sh_b))
    elif not has_mm: results.append(_fmt(name2, "SKIP", "メタルマスクデータがありません。"))
    else: results.append(_fmt(name2, "PASS", f"全開口が {factory}工場規定（{req_shape}）と一致しています。"))

    # 3. 開口間クリアランスチェック
    err_cl_t, pts_cl_t, dp_cl_t, st_cl_t = _check_mask_clearance_for_layer(board, "Top")
    err_cl_b, pts_cl_b, dp_cl_b, st_cl_b = _check_mask_clearance_for_layer(board, "Bottom")
    name3 = "3. メタルマスク開口間クリアランス(0.2mm)チェック (Top/Bottom面)"
    err3 = err_cl_t + err_cl_b
    if err3: results.append(_fmt(name3, "FAIL", f"0.2mm 未満のクリアランス不足が {len(err3)} 件検出されました。", err_cl_t, pts_cl_t, dp_cl_t, err_cl_b, pts_cl_b, dp_cl_b))
    elif not has_mm: results.append(_fmt(name3, "SKIP", "メタルマスクデータがありません。"))
    else: results.append(_fmt(name3, "PASS", "全ての開口間で 0.2mm 以上のクリアランスが確保されています。"))

    # 4. シート端・基準穴周辺 侵入チェック
    err_pa_t, pts_pa_t, dp_pa_t, st_pa_t = _check_mask_panel_edge_for_layer(board, "Top")
    err_pa_b, pts_pa_b, dp_pa_b, st_pa_b = _check_mask_panel_edge_for_layer(board, "Bottom")
    name4 = "4. シート端・基準穴周辺 メタルマスク侵入チェック (Top/Bottom面)"
    err4 = err_pa_t + err_pa_b
    if err4: results.append(_fmt(name4, "FAIL", f"禁止領域へのメタルマスク侵入が {len(err4)} 件検出されました。", err_pa_t, pts_pa_t, dp_pa_t, err_pa_b, pts_pa_b, dp_pa_b))
    elif not has_mm: results.append(_fmt(name4, "SKIP", "メタルマスクデータがありません。"))
    else: results.append(_fmt(name4, "PASS", "面付け後シートの禁止領域にメタルマスクの侵入はありません。"))

    # 5. 最外周矩形(フレーム)データ存在チェック
    err_fr_t, pts_fr_t, dp_fr_t, st_fr_t = _check_mask_outer_frame_for_layer(board, "Top")
    err_fr_b, pts_fr_b, dp_fr_b, st_fr_b = _check_mask_outer_frame_for_layer(board, "Bottom")
    name5 = "5. 最外周矩形(フレーム)データ存在チェック (Top/Bottom面)"
    err5 = err_fr_t + err_fr_b
    if err5: results.append(_fmt(name5, "FAIL", "最外周の矩形データ(フレーム)が見つかりません。", err_fr_t, pts_fr_t, dp_fr_t, err_fr_b, pts_fr_b, dp_fr_b))
    elif not has_mm: results.append(_fmt(name5, "SKIP", "メタルマスクデータがありません。"))
    else: results.append(_fmt(name5, "PASS", "メタルマスクに最外周の矩形データが正しく存在しています。"))

    return results