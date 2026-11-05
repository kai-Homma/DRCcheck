import math
from collections import defaultdict
from shapely.geometry import Point, Polygon, box
from shapely.affinity import translate, rotate
from shapely.ops import unary_union
from data_parser import parse_gerber_to_polygons

def _fmt(name, status, summary, errors=None, error_pts=None):
    """ルール共通フォーマット"""
    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": errors or [],
        "error_pts": error_pts or []
    }

def _get_cached_silk_poly(board, side):
    """シルクガーバーのShapelyポリゴンをキャッシュ取得 (重複パース防止)"""
    attr = f"_cached_silk_{side.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)
    silk_file = board.top_silk_file if side == 'Top' else board.bot_silk_file
    if not silk_file:
        return Polygon()
    poly = translate(parse_gerber_to_polygons(silk_file), xoff=board.offset_x, yoff=board.offset_y)
    setattr(board, attr, poly)
    return poly

def _get_cached_mask_poly(board, side):
    """レジストガーバーのShapelyポリゴンをキャッシュ取得"""
    attr = f"_cached_mask_{side.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)
    mask_file = board.top_mask_file if side == 'Top' else board.bot_mask_file
    if not mask_file:
        return Polygon()
    poly = translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y)
    setattr(board, attr, poly)
    return poly

def _generate_text_bounding_box(x, y, ori, text_str, height, hjust, vjust, is_mirrored=False, is_bottom_dip=False):
    """文字のバウンディングボックスを生成"""
    adj_height = max(height - 0.2, 0.1)
    char_width = adj_height * 0.6
    width = len(str(text_str)) * char_width

    if is_mirrored:
        if hjust == 'LEFT': hjust = 'RIGHT'
        elif hjust == 'RIGHT': hjust = 'LEFT'

    if is_bottom_dip:
        if hjust == 'LEFT': hjust = 'RIGHT'
        elif hjust == 'RIGHT': hjust = 'LEFT'
        if vjust == 'UP': vjust = 'DOWN'
        elif vjust == 'DOWN': vjust = 'UP'

    if hjust == 'CENTER': min_x, max_x = x - width / 2.0, x + width / 2.0
    elif hjust == 'RIGHT': min_x, max_x = x - width, x
    else: min_x, max_x = x, x + width

    if vjust == 'CENTER': min_y, max_y = y - adj_height / 2.0, y + adj_height / 2.0
    elif vjust == 'UP': min_y, max_y = y - adj_height, y
    else: min_y, max_y = y, y + adj_height

    base_box = Polygon([(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)]).buffer(0.1)
    return rotate(base_box, ori, origin=(x, y), use_radians=False)

# ==========================================
# 1. 実装部品 RefDes シルク記載チェック (DIP両面対応 / WIRERND除外)
# ==========================================
def check_silk_ref_des_presence(board):
    name = "1. 実装部品 Ref.Des. シルク記載チェック (DIP両面対応)"
    if not board.components:
        return _fmt(name, "SKIP", "部品データが存在しないためスキップしました。")

    silk_layer_map = defaultdict(set)
    for t in board.silk_texts:
        if t.get('Type') == 'RefDes':
            ref_str = t.get('TextStr', '')
            layer = t.get('Layer', '')
            if ref_str and layer in ('26', '29'):
                silk_layer_map[ref_str].add(layer)

    errors = []
    error_pts = []
    checked_count = 0

    for ref, comp in board.components.items():
        if ref.startswith('C') and ref.endswith('S'): 
            continue
        if ref.startswith('NoRef_'): 
            continue

        ptype = comp.get('PartType', '')
        base_ptype = (ptype.split('@')[0] if '@' in ptype else ptype).upper()

        if base_ptype in ('PG', 'TEST-VCUT', 'WIRERND') or base_ptype.startswith('RCGMARK'):
            continue

        checked_count += 1
        cx, cy = comp.get('X', 0.0), comp.get('Y', 0.0)

        ptype_up = ptype.upper()
        decal_up = comp.get('Decal', '').upper()
        ref_up = ref.upper()
        is_dip = ('DIP' in ptype_up) or ('DIP' in decal_up) or ref_up.startswith('BZ')

        layers = silk_layer_map.get(ref, set())
        has_top = '26' in layers
        has_bot = '29' in layers

        if is_dip:
            if not has_top and not has_bot:
                errors.append(f"{ref} (DIP部品): 両面ともRef.Des.シルクが記載されていません")
                error_pts.append((cx, cy))
            elif not has_top:
                errors.append(f"{ref} (DIP部品): Top面にRef.Des.シルクが記載されていません (両面記載必須)")
                error_pts.append((cx, cy))
            elif not has_bot:
                errors.append(f"{ref} (DIP部品): Bottom面にRef.Des.シルクが記載されていません (両面記載必須)")
                error_pts.append((cx, cy))
        else:
            comp_layer = comp.get('Layer', 'Top')
            req_layer = '26' if comp_layer == 'Top' else '29'

            if req_layer not in layers:
                errors.append(f"{ref} ({comp_layer}面実装): 実装面({comp_layer}面)にRef.Des.シルクが記載されていません")
                error_pts.append((cx, cy))

    if errors:
        return _fmt(
            name, 
            "FAIL", 
            f"Ref.Des.シルクの抜けが {len(errors)} 件検出されました (検査対象: {checked_count}点)", 
            errors, 
            error_pts
        )
    return _fmt(
        name, 
        "PASS", 
        f"全 {checked_count} 点の実装部品に対し、規定通りRef.Des.が記載されています (DIP両面確認済)"
    )

# ==========================================
# 2. シルク文字角度チェック (最頻2方向統一規定)
# ==========================================
def check_silk_angles(board):
    name = "2. シルク文字角度チェック (最頻2方向統一規定)"
    if not board.silk_texts:
        return _fmt(name, "SKIP", "シルクテキストが存在しません。")

    errors = []
    error_pts = []
    valid_orthogonal_angles = [0.0, 90.0, 180.0, 270.0]
    total_violation_count = 0

    for layer_code, layer_name in [('26', 'Top'), ('29', 'Bottom')]:
        texts = [t for t in board.silk_texts if t.get('Layer') == layer_code]
        if not texts:
            continue

        ortho_texts = []
        odd_errs = []
        angle_counts = defaultdict(int)

        for t in texts:
            ori = round(t.get('Ori', 0.0) % 360.0, 1)
            if abs(ori - 360.0) < 0.1:
                ori = 0.0

            matched_vo = None
            for vo in valid_orthogonal_angles:
                if abs(ori - vo) <= 0.2:
                    matched_vo = vo
                    break

            t_str = t.get('TextStr', '')
            t_type = t.get('Type', '')
            x, y = t.get('X', 0.0), t.get('Y', 0.0)

            if matched_vo is None:
                odd_errs.append(f"【半端な角度】{t_type} '{t_str}' ({layer_name}面): {ori:.1f}度 (規定: 直交角度) [X={x:.2f}, Y={y:.2f}]")
                error_pts.append((x, y))
                total_violation_count += 1
            else:
                ortho_texts.append((t, matched_vo))
                angle_counts[matched_vo] += 1

        minor_errs = []
        if len(angle_counts) > 2:
            sorted_angles = sorted(angle_counts.items(), key=lambda item: item[1], reverse=True)
            main_angles = [item[0] for item in sorted_angles[:2]]
            minor_angles = [item[0] for item in sorted_angles[2:]]

            main_str = " / ".join(f"{int(a)}度({angle_counts[a]}個)" for a in main_angles)
            minor_str = " / ".join(f"{int(a)}度({angle_counts[a]}個)" for a in minor_angles)

            errors.append(f"【{layer_name}面 2方向統一違反】角度が {len(angle_counts)} 種類混在しています (合格主流: {main_str} ／ 違反: {minor_str})")

            for t, ang in ortho_texts:
                if ang in minor_angles:
                    t_str = t.get('TextStr', '')
                    t_type = t.get('Type', '')
                    x, y = t.get('X', 0.0), t.get('Y', 0.0)
                    minor_errs.append(f"  └ 違反文字: {t_type} '{t_str}' ({layer_name}面) = {int(ang)}度 [X={x:.2f}, Y={y:.2f}]")
                    error_pts.append((x, y))
                    total_violation_count += 1

        errors.extend(odd_errs)
        errors.extend(minor_errs)

    if errors:
        return _fmt(
            name, 
            "FAIL", 
            f"角度規定違反の文字が計 {total_violation_count} 件検出されました (最頻2方向から外れている文字、または半端な角度)", 
            errors, 
            error_pts
        )

    return _fmt(
        name, 
        "PASS", 
        f"全 {len(board.silk_texts)} 件のシルク文字が各面で最頻の2方向以内に統一されて配置されています"
    )

# ==========================================
# 3. シルク線幅チェック (0.2mm)
# ==========================================
def check_silk_line_width(board, expected_width=0.2):
    name = "3. シルク線幅チェック (0.2mm)"
    if not board.silk_texts:
        return _fmt(name, "SKIP", "シルクテキストデータが存在しません。")

    errors = []
    error_pts = []
    for text in board.silk_texts:
        lw = text.get('LineWidth', 0.0)
        if abs(lw - expected_width) > 0.01:
            t_str = text.get('TextStr', '')
            t_type = text.get('Type', '')
            layer = text.get('Layer', '')
            x, y = text.get('X', 0.0), text.get('Y', 0.0)
            errors.append(f"{t_type} '{t_str}' (レイヤー:{layer}): 線幅 {lw:.3f}mm (規定: {expected_width:.1f}mm)")
            error_pts.append((x, y))

    if errors:
        return _fmt(name, "FAIL", f"線幅が {expected_width:.1f}mm ではない文字が {len(errors)} 件見つかりました", errors, error_pts)
    return _fmt(name, "PASS", f"全 {len(board.silk_texts)} 件のシルク文字の線幅が正常に {expected_width:.1f}mm です")

# ==========================================
# 4. TANITAロゴ 配置チェック
# ==========================================
def check_tanita_logo(board):
    name = "4. TANITAロゴ 配置チェック"
    if not board.child_polys:
        return _fmt(name, "SKIP", "子基板データ (ol) が抽出されていないためスキップしました。")

    logo_texts = [t for t in board.silk_texts if 'TANITA' in t.get('TextStr', '').upper()]
    if not logo_texts:
        return _fmt(name, "FAIL", "基板内にTANITAロゴが検出されませんでした", ["基板データ内に「TANITA」を含むシルクテキストが存在しません"])

    found_in_child = False
    located_child_idx = None
    logo_coords = None

    for lt in logo_texts:
        pt = Point(lt.get('X', 0.0), lt.get('Y', 0.0))
        for i, poly in enumerate(board.child_polys):
            if poly.contains(pt) or poly.distance(pt) < 1.0:
                found_in_child = True
                located_child_idx = i + 1
                logo_coords = (lt.get('X', 0.0), lt.get('Y', 0.0))
                break
        if found_in_child:
            break

    if found_in_child:
        return _fmt(name, "PASS", f"子基板 {located_child_idx} 内にTANITAロゴを確認しました (座標: X={logo_coords[0]:.2f}, Y={logo_coords[1]:.2f})")

    err_pts = [(lt.get('X', 0.0), lt.get('Y', 0.0)) for lt in logo_texts]
    return _fmt(name, "FAIL", "TANITAロゴが子基板領域外に配置されています", ["TANITAロゴテキストは存在しますが、製品（子基板）の有効領域内に配置されていません"], err_pts)

# ==========================================
# 5 & 6. シルク vs レジスト開口干渉チェック (Top / Bottom)
# ==========================================
def _check_silk_resist_interference(board, layer_name):
    name = f"{'5' if layer_name == 'Top' else '6'}. {layer_name}面 シルク・レジスト開口干渉チェック"
    silk_poly = _get_cached_silk_poly(board, layer_name)
    mask_poly = _get_cached_mask_poly(board, layer_name)

    if silk_poly.is_empty or mask_poly.is_empty:
        return _fmt(name, "SKIP", f"{layer_name}面のシルクまたはレジストガーバーファイルがアップロードされていないためスキップしました。")

    interference = silk_poly.intersection(mask_poly)
    if interference.is_empty:
        return _fmt(name, "PASS", f"{layer_name}面: シルクのレジスト開口部への干渉（文字・線のかぶり）はありません。")

    target_layer_code = '26' if layer_name == 'Top' else '29'
    text_boxes = []
    for t in board.silk_texts:
        if t.get('Layer') == target_layer_code:
            box_g = _generate_text_bounding_box(
                t['X'], t['Y'], t['Ori'], t['TextStr'], t['Height'], 
                t['HJust'], t['VJust'], t['IsMirrored'], t['IsBottomDIP']
            )
            text_boxes.append(box_g)
    combined_text_mask = unary_union(text_boxes) if text_boxes else Polygon()

    geoms = interference.geoms if hasattr(interference, 'geoms') else [interference]
    text_conflict_pts = []
    line_conflict_pts = []

    for geom in geoms:
        if geom.geom_type not in ('Polygon', 'MultiPolygon') or geom.area < 0.001:
            continue
        cx, cy = geom.centroid.x, geom.centroid.y
        if not combined_text_mask.is_empty and geom.intersects(combined_text_mask):
            text_conflict_pts.append((cx, cy))
        else:
            line_conflict_pts.append((cx, cy))

    total_conflicts = len(text_conflict_pts) + len(line_conflict_pts)
    if total_conflicts == 0:
        return _fmt(name, "PASS", f"{layer_name}面: 有意なシルクのレジスト干渉はありません。")

    errors = []
    if text_conflict_pts:
        errors.append(f"シルク文字がレジスト開口（パッド・半田面）にかぶっている箇所が {len(text_conflict_pts)} 件あります")
    if line_conflict_pts:
        errors.append(f"シルク外形線・記号がレジスト開口にかぶっている箇所が {len(line_conflict_pts)} 件あります")

    all_error_pts = text_conflict_pts + line_conflict_pts
    return _fmt(
        name, 
        "FAIL", 
        f"{layer_name}面: レジスト開口へのシルク干渉が計 {total_conflicts} 件検出されました", 
        errors, 
        all_error_pts
    )

def check_silk_resist_interference_top(board):
    return _check_silk_resist_interference(board, "Top")

def check_silk_resist_interference_bot(board):
    return _check_silk_resist_interference(board, "Bottom")

# ==========================================
# 7 & 8. ベタシルクエリア判定
# ==========================================
def _check_solid_silk_area(board, req_w, req_h, area_label):
    name = f"7. ベタシルクエリアチェック ({area_label}: {req_w}×{req_h}mm以上)"
    if not board.top_silk_file and not board.bot_silk_file:
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    req_short = min(req_w, req_h)
    req_long = max(req_w, req_h)
    min_area = req_w * req_h * 0.85
    tol = 0.25

    candidates = []
    for side in ('Top', 'Bottom'):
        silk_poly = _get_cached_silk_poly(board, side)
        if silk_poly.is_empty:
            continue
        geoms = silk_poly.geoms if hasattr(silk_poly, 'geoms') else [silk_poly]
        for g in geoms:
            if g.geom_type not in ('Polygon', 'MultiPolygon') or g.area < min_area:
                continue
            rect = g.minimum_rotated_rectangle
            coords = list(rect.exterior.coords)
            if len(coords) < 4:
                continue
            d1 = math.hypot(coords[0][0] - coords[1][0], coords[0][1] - coords[1][1])
            d2 = math.hypot(coords[1][0] - coords[2][0], coords[1][1] - coords[2][1])
            s_side, l_side = min(d1, d2), max(d1, d2)

            if s_side >= (req_short - tol) and l_side >= (req_long - tol):
                cx, cy = g.centroid.x, g.centroid.y
                in_child = False
                child_num = None
                if board.child_polys:
                    pt = Point(cx, cy)
                    for idx, cp in enumerate(board.child_polys):
                        if cp.contains(pt) or cp.distance(pt) < 1.0:
                            in_child = True
                            child_num = idx + 1
                            break
                candidates.append({
                    'side': side,
                    'short': s_side,
                    'long': l_side,
                    'x': cx,
                    'y': cy,
                    'in_child': in_child,
                    'child_num': child_num
                })

    if not candidates:
        return _fmt(
            name, 
            "FAIL", 
            f"{req_w}×{req_h}mm以上のベタシルクエリアが見つかりません", 
            [f"基板上に対象サイズ ({req_w}×{req_h}mm) を満たす塗りつぶしシルクが存在しません"]
        )

    valid_child_candidates = [c for c in candidates if c['in_child']]
    if valid_child_candidates:
        best = max(valid_child_candidates, key=lambda c: c['short'] * c['long'])
        child_info = f"子基板 {best['child_num']} 内" if best['child_num'] else "子基板内"
        return _fmt(
            name, 
            "PASS", 
            f"{best['side']}面 {child_info} に規定以上のベタシルクを確認しました (実測: {best['short']:.2f} × {best['long']:.2f} mm, 座標: X={best['x']:.2f}, Y={best['y']:.2f})"
        )
    else:
        best = max(candidates, key=lambda c: c['short'] * c['long'])
        err_pts = [(c['x'], c['y']) for c in candidates]
        return _fmt(
            name, 
            "FAIL", 
            f"{req_w}×{req_h}mm以上のベタシルクが子基板外 (捨て基板等) に配置されています", 
            [f"{best['side']}面に {best['short']:.2f} × {best['long']:.2f} mm のベタシルクが存在しますが、製品（子基板）の有効領域外にあります"], 
            err_pts
        )

def check_lot_seal_area(board):
    return _check_solid_silk_area(board, 4.0, 10.0, "ロットシール貼付用")

def check_qrcode_area(board):
    return _check_solid_silk_area(board, 8.0, 8.0, "QRコード印字用")

# ==========================================
# 9. コンデンサ排他ペア (C** / C**S) シルク囲みチェック (ASCパッド・レジスト開口基準)
# ==========================================
def _get_comp_pad_polygons(comp, decal_defs):
    """ASCのデカール定義から部品の絶対座標におけるパッド（レジスト開口）ポリゴン群を生成"""
    cx = comp.get('X', 0.0)
    cy = comp.get('Y', 0.0)
    ori = comp.get('Ori', 0.0)
    decal_name = comp.get('Decal', '')

    decal_info = decal_defs.get(decal_name, {})
    terms = decal_info.get('terminals', [])
    mask_pads = decal_info.get('mask_pads', [])
    copper_pads = decal_info.get('copper_pads', [])

    pads = mask_pads if mask_pads else copper_pads
    if not pads:
        pads = [{'w': 0.45, 'h': 0.5}]

    polys = []
    if terms:
        for idx, (tx, ty) in enumerate(terms):
            pdef = pads[idx] if idx < len(pads) else pads[0]
            pw, ph = pdef['w'], pdef['h']
            p_box = box(tx - pw / 2.0, ty - ph / 2.0, tx + pw / 2.0, ty + ph / 2.0)
            if abs(ori) > 0.01:
                p_box = rotate(p_box, ori, origin=(0, 0), use_radians=False)
            p_box = translate(p_box, xoff=cx, yoff=cy)
            polys.append(p_box)
    else:
        # 端子情報がない場合は部品外形
        w, h = (1.0, 0.5) if '1005' in decal_name else (0.6, 0.3)
        b = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
        if abs(ori) > 0.01:
            b = rotate(b, ori, origin=(cx, cy), use_radians=False)
        polys.append(b)

    return polys

# ==========================================
# 9. コンデンサ排他ペア (C** / C**S) シルク囲みチェック (ASCパッド基準・0.5mm幅維持)
# ==========================================
def _get_comp_pad_polygons(comp, decal_defs):
    """ASCのデカール定義から部品の絶対座標におけるパッド（レジスト開口）ポリゴン群を生成"""
    cx = comp.get('X', 0.0)
    cy = comp.get('Y', 0.0)
    comp_ori = comp.get('Ori', 0.0)
    decal_name = comp.get('Decal', '')

    d_info = decal_defs.get(decal_name, {})
    terms = d_info.get('terminals', [])
    mask_pads = d_info.get('mask_pads', {})
    copper_pads = d_info.get('copper_pads', {})

    # 新旧フォーマット（辞書型/リスト型）の互換性吸収
    pad_dict = mask_pads if mask_pads else copper_pads
    if isinstance(pad_dict, list):
        pad_dict = {i+1: p for i, p in enumerate(pad_dict)}
        
    default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})

    polys = []
    if terms:
        for idx, t_item in enumerate(terms):
            # 新フォーマット(辞書) と 旧フォーマット(タプル) 両対応
            if isinstance(t_item, dict):
                tx, ty = t_item.get('tx', 0.0), t_item.get('ty', 0.0)
                pin_num = t_item.get('pin', idx + 1)
            else:
                tx, ty = t_item[0], t_item[1]
                pin_num = idx + 1

            pdef = pad_dict.get(pin_num, pad_dict.get(0, default_pad))
            plen = pdef.get('length', pdef.get('h', 0.5))
            pwid = pdef.get('width', pdef.get('w', 0.45))
            pad_ori = pdef.get('ori', 0.0)

            # 推測なしの数学的変換（メタルマスク側と共通）
            p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
            if abs(pad_ori) > 0.01:
                p_box = rotate(p_box, pad_ori, origin=(0, 0), use_radians=False)
            p_box = translate(p_box, xoff=tx, yoff=ty)
            if abs(comp_ori) > 0.01:
                p_box = rotate(p_box, comp_ori, origin=(0, 0), use_radians=False)
            p_box = translate(p_box, xoff=cx, yoff=cy)
            polys.append(p_box)
    else:
        w, h = (0.5, 1.0) if '1005' in decal_name else (0.3, 0.6)
        b = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
        if abs(comp_ori) > 0.01:
            b = rotate(b, comp_ori, origin=(cx, cy), use_radians=False)
        polys.append(b)

    return polys

def check_condenser_pair_enclosure(board):
    name = "8. コンデンサ排他ペア (C** / C**S) シルク囲みチェック"
    if not board.components:
        return _fmt(name, "SKIP", "部品データが存在しないためスキップしました。")

    pairs = []
    for ref, comp in board.components.items():
        if ref.startswith('C') and ref.endswith('S'):
            base_ref = ref[:-1]
            if base_ref in board.components:
                base_comp = board.components[base_ref]
                if comp.get('Layer') == base_comp.get('Layer'):
                    dist = math.hypot(comp.get('X', 0.0) - base_comp.get('X', 0.0),
                                      comp.get('Y', 0.0) - base_comp.get('Y', 0.0))
                    if dist <= 5.0:
                        pairs.append((base_ref, ref, base_comp, comp))

    if not pairs:
        return _fmt(name, "SKIP", "対象となるコンデンサ排他ペア (C** と C**S) が検出されませんでした。")

    errors = []
    error_pts = []
    decal_defs = getattr(board, 'decal_pad_defs', {})

    for base_ref, s_ref, c1, c2 in pairs:
        layer = c1.get('Layer', 'Top')
        silk_poly = _get_cached_silk_poly(board, layer)

        cx = (c1.get('X', 0.0) + c2.get('X', 0.0)) / 2.0
        cy = (c1.get('Y', 0.0) + c2.get('Y', 0.0)) / 2.0

        if silk_poly.is_empty:
            errors.append(f"【{layer}面】{base_ref} / {s_ref} ペア: {layer}面のシルクデータが存在しません")
            error_pts.append((cx, cy))
            continue

        # 正確な縦並びパッドから基準枠を構築
        pads_c1 = _get_comp_pad_polygons(c1, decal_defs)
        pads_c2 = _get_comp_pad_polygons(c2, decal_defs)
        combined_pads = unary_union(pads_c1 + pads_c2)
        min_x, min_y, max_x, max_y = combined_pads.bounds

        # 検出幅は 0.0 〜 0.5mm を維持（角の重複防止で0.05mm内引き）
        band = 0.5
        zone_top   = box(min_x + 0.05, max_y,        max_x - 0.05, max_y + band)
        zone_bot   = box(min_x + 0.05, min_y - band, max_x - 0.05, min_y)
        zone_left  = box(min_x - band, min_y + 0.05, min_x,        max_y - 0.05)
        zone_right = box(max_x,        min_y + 0.05, max_x + band, max_y - 0.05)

        detected_sides = []
        for side_name, z in [('上辺', zone_top), ('下辺', zone_bot), ('左辺', zone_left), ('右辺', zone_right)]:
            if silk_poly.intersects(z):
                inter = silk_poly.intersection(z)
                if inter.area >= 0.015:
                    detected_sides.append(side_name)

        if len(detected_sides) < 3:
            det_str = " / ".join(detected_sides) if detected_sides else "検出なし"
            errors.append(
                f"【{layer}面】コンデンサ排他ペア {base_ref} / {s_ref}: シルク囲みが不足しています (検出: {det_str} [{len(detected_sides)}辺 / 規定: 3辺以上]) [X={cx:.2f}, Y={cy:.2f}]"
            )
            error_pts.append((cx, cy))

    if errors:
        return _fmt(
            name, 
            "FAIL", 
            f"シルク枠の囲み（3辺以上）が不足しているペアが {len(errors)} 件検出されました (検査対象: {len(pairs)}組)", 
            errors, 
            error_pts
        )

    return _fmt(
        name, 
        "PASS", 
        f"全 {len(pairs)} 組のコンデンサ排他ペア ({', '.join(p[0]+'/'+p[1] for p in pairs)}) が規定通りシルク枠（パッド外側0〜0.5mm、3辺以上）で囲まれています"
    )

# ==========================================
# シルク検査一括実行
# ==========================================
def run_all_silk_rules(board):
    """シルク検査の全9ルールを一括実行し、共通フォーマットのリストで返す"""
    return [
        check_silk_ref_des_presence(board),
        check_silk_angles(board),
        check_silk_line_width(board),
        check_tanita_logo(board),
        check_silk_resist_interference_top(board),
        check_silk_resist_interference_bot(board),
        check_lot_seal_area(board),
        check_qrcode_area(board),
        check_condenser_pair_enclosure(board)
    ]