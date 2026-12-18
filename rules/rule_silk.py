import math
from collections import defaultdict
from shapely.geometry import Point, Polygon, box
from shapely.affinity import translate, rotate
from shapely.ops import unary_union
from shapely.strtree import STRtree
from config import (
    NON_INSPECT_PART_TYPES,
    RCGMARK_PREFIX,
)

# ==========================================
# シルク検査ルール固有の規定値・判定定数
# ==========================================
SILK_EXPECTED_LINE_WIDTH_MM = 0.2
SILK_LINE_WIDTH_TOL_MM = 0.01
SILK_LOGO_KEYWORD = "TANITA"

SILK_LOT_SEAL_SIZE_MM = (4.0, 10.0)
SILK_QRCODE_SIZE_MM = (8.0, 8.0)
SILK_SOLID_AREA_TOL_MM = 0.25

CAP_PAIR_MAX_DIST_MM = 5.0
CAP_PAIR_ENCLOSURE_BAND_MM = 0.5
CAP_PAIR_MIN_SIDES = 3
CAP_PAIR_SIDE_MIN_AREA_MM2 = 0.015
from data_parser import parse_gerber_to_polygons
from geom_utils import iter_flat_polygons, transform_pads_geom, is_bottom_layer

try:
    from silk_recognizer import extract_gerber_silk_texts
except ImportError:
    from rules.silk_recognizer import extract_gerber_silk_texts


def _fmt(name, status, summary, errors=None, error_pts=None, debug_polys=None,
         top_pts=None, bot_pts=None, top_polys=None, bot_polys=None, details_df=None):
    """設計書 第5節準拠：UIのテキスト統合とTop/Bottom面別タブ描画の両立フォーマット"""
    t_pts = list(top_pts) if top_pts else []
    b_pts = list(bot_pts) if bot_pts else []
    t_pls = list(top_polys) if top_polys else []
    b_pls = list(bot_polys) if bot_polys else []

    all_pts = list(error_pts) if error_pts is not None else (t_pts + b_pts)
    all_pls = list(debug_polys) if debug_polys is not None else (t_pls + b_pls)

    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": errors or [],
        "error_pts": all_pts,
        "debug_polys": all_pls,
        "layer_data": {
            "Top": {
                "error_pts": t_pts,
                "debug_polys": t_pls
            },
            "Bottom": {
                "error_pts": b_pts,
                "debug_polys": b_pls
            }
        },
        "details_df": details_df
    }


def _get_cached_silk_poly(board, side):
    """シルクガーバーのShapely図形をキャッシュ取得 (重複パース防止)"""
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
    """レジストガーバーのShapely図形をキャッシュ取得"""
    attr = f"_cached_mask_{side.lower()}"
    if hasattr(board, attr):
        return getattr(board, attr)
    mask_file = board.top_mask_file if side == 'Top' else board.bot_mask_file
    if not mask_file:
        return Polygon()
    poly = translate(parse_gerber_to_polygons(mask_file), xoff=board.offset_x, yoff=board.offset_y)
    setattr(board, attr, poly)
    return poly


def _get_cached_gerber_silk_texts(board):
    """
    Top面(Layer 26)およびBottom面(Layer 29・パターンA鏡文字対応)のシルクガーバーから
    文字認識結果を遅延抽出し、boardオブジェクトにキャッシュして返す
    """
    attr = "_cached_gerber_silk_texts"
    if hasattr(board, attr):
        return getattr(board, attr)

    texts = []
    if getattr(board, 'top_silk_file', None):
        texts.extend(extract_gerber_silk_texts(
            board.top_silk_file,
            layer_code='26',
            offset_x=board.offset_x,
            offset_y=board.offset_y,
            is_mirrored=False,
            asc_components=board.components,
            asc_silk_texts=board.silk_texts
        ))

    if getattr(board, 'bot_silk_file', None):
        texts.extend(extract_gerber_silk_texts(
            board.bot_silk_file,
            layer_code='29',
            offset_x=board.offset_x,
            offset_y=board.offset_y,
            is_mirrored=True,
            asc_components=board.components,
            asc_silk_texts=board.silk_texts
        ))

    setattr(board, attr, texts)
    return texts


def _has_any_silk_gerber(board):
    return bool(getattr(board, 'top_silk_file', None) or getattr(board, 'bot_silk_file', None))


# ==========================================
# 1. 実装部品 RefDes シルク記載チェック (ガーバー基準 / DIP両面対応 / WIRERND除外)
# ==========================================
def check_silk_ref_des_presence(board):
    name = "1. 実装部品 Ref.Des. シルク記載チェック (DIP両面対応)"
    if not board.components:
        return _fmt(name, "SKIP", "部品データが存在しないためスキップしました。")
    if not _has_any_silk_gerber(board):
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    gerber_texts = _get_cached_gerber_silk_texts(board)

    silk_layer_map = defaultdict(set)
    for t in gerber_texts:
        ref_str = t.get('TextStr', '')
        layer = t.get('Layer', '')
        if ref_str and layer in ('26', '29'):
            silk_layer_map[ref_str].add(layer)

    errors = []
    top_pts, bot_pts = [], []
    checked_count = 0

    decal_defs = getattr(board, 'decal_pad_defs', {})

    for ref, comp in board.components.items():
        if ref.startswith('C') and ref.endswith('S'):
            continue
        if ref.startswith('NoRef_'):
            continue

        ptype = comp.get('PartType', '')
        base_ptype = (ptype.split('@')[0] if '@' in ptype else ptype).upper()

        if base_ptype in NON_INSPECT_PART_TYPES or base_ptype.startswith(RCGMARK_PREFIX):
            continue

        checked_count += 1
        cx, cy = comp.get('X', 0.0), comp.get('Y', 0.0)

        decal_name = comp.get('Decal', '')
        d_info = decal_defs.get(decal_name, {})

        is_smd = d_info.get('is_smd', True)
        if is_smd:
            ptype_up = ptype.upper()
            decal_up = decal_name.upper()
            ref_up = ref.upper()
            if ('DIP' in ptype_up) or ('DIP' in decal_up) or ref_up.startswith('BZ'):
                is_smd = False

        is_dip = not is_smd

        layers = silk_layer_map.get(ref, set())
        has_top = '26' in layers
        has_bot = '29' in layers

        if is_dip:
            if not has_top and not has_bot:
                errors.append(f"【両面】{ref} (挿入部品): 両面ともガーバー上にRef.Des.シルクが記載されていません")
                top_pts.append((cx, cy))
                bot_pts.append((cx, cy))
            elif not has_top:
                errors.append(f"【Top面】{ref} (挿入部品): Top面ガーバーにRef.Des.シルクが記載されていません (両面記載必須)")
                top_pts.append((cx, cy))
            elif not has_bot:
                errors.append(f"【Bottom面】{ref} (挿入部品): Bottom面ガーバーにRef.Des.シルクが記載されていません (両面記載必須)")
                bot_pts.append((cx, cy))
        else:
            comp_layer = comp.get('Layer', 'Top')
            req_layer = '26' if comp_layer == 'Top' else '29'

            if req_layer not in layers:
                errors.append(f"【{comp_layer}面】{ref} ({comp_layer}面実装): 実装面({comp_layer}面)のガーバー上にRef.Des.シルクが記載されていません")
                if comp_layer == 'Top':
                    top_pts.append((cx, cy))
                else:
                    bot_pts.append((cx, cy))

    if errors:
        return _fmt(
            name,
            "FAIL",
            f"Ref.Des.シルクの抜けが {len(errors)} 件検出されました (検査対象: {checked_count}点 / ガーバー実測)",
            errors=errors,
            top_pts=top_pts,
            bot_pts=bot_pts
        )
    return _fmt(
        name,
        "PASS",
        f"全 {checked_count} 点の実装部品に対し、ガーバー上で規定通りRef.Des.が記載されています (挿入部品の両面確認済)"
    )


# ==========================================
# 2. シルク文字角度チェック (ガーバー基準 / 最頻2方向統一規定)
# ==========================================
def check_silk_angles(board):
    name = "2. シルク文字角度チェック (最頻2方向統一規定)"
    if not _has_any_silk_gerber(board):
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    gerber_texts = _get_cached_gerber_silk_texts(board)
    if not gerber_texts:
        return _fmt(name, "SKIP", "ガーバー上にシルクテキストが検出されませんでした。")

    errors = []
    top_pts, bot_pts = [], []
    top_polys, bot_polys = [], []
    valid_orthogonal_angles = [0.0, 90.0, 180.0, 270.0]
    total_violation_count = 0

    for layer_code, layer_name in [('26', 'Top'), ('29', 'Bottom')]:
        texts = [t for t in gerber_texts if t.get('Layer') == layer_code]
        if not texts:
            continue

        pts_list = top_pts if layer_name == 'Top' else bot_pts
        polys_list = top_polys if layer_name == 'Top' else bot_polys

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
                odd_errs.append(f"【{layer_name}面・半端な角度】{t_type} '{t_str}': {ori:.1f}度 (規定: 直交角度) [X={x:.2f}, Y={y:.2f}]")
                pts_list.append((x, y))
                if t.get('Polygon') is not None:
                    polys_list.append(t['Polygon'])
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
                    minor_errs.append(f"  └ 【{layer_name}面】違反文字: {t_type} '{t_str}' = {int(ang)}度 [X={x:.2f}, Y={y:.2f}]")
                    pts_list.append((x, y))
                    if t.get('Polygon') is not None:
                        polys_list.append(t['Polygon'])
                    total_violation_count += 1

        errors.extend(odd_errs)
        errors.extend(minor_errs)

    if errors:
        return _fmt(
            name,
            "FAIL",
            f"角度規定違反の文字が計 {total_violation_count} 件検出されました (最頻2方向から外れている文字、または半端な角度)",
            errors=errors,
            top_pts=top_pts,
            bot_pts=bot_pts,
            top_polys=top_polys,
            bot_polys=bot_polys
        )

    return _fmt(
        name,
        "PASS",
        f"ガーバー上の全 {len(gerber_texts)} 件のシルク文字が各面で最頻の2方向以内に統一されて配置されています"
    )


# ==========================================
# 3. シルク線幅チェック (ガーバー基準 / 0.2mm)
# ==========================================
def check_silk_line_width(board, expected_width=SILK_EXPECTED_LINE_WIDTH_MM):
    name = f"3. シルク線幅チェック ({expected_width:.1f}mm)"
    if not _has_any_silk_gerber(board):
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    gerber_texts = _get_cached_gerber_silk_texts(board)
    if not gerber_texts:
        return _fmt(name, "SKIP", "ガーバー上にシルクテキストが検出されませんでした。")

    errors = []
    top_pts, bot_pts = [], []
    top_polys, bot_polys = [], []

    for text in gerber_texts:
        lw = text.get('LineWidth', 0.0)
        if abs(lw - expected_width) > SILK_LINE_WIDTH_TOL_MM:
            t_str = text.get('TextStr', '')
            t_type = text.get('Type', '')
            is_top = (text.get('Layer') == '26')
            layer_name = 'Top' if is_top else 'Bottom'
            x, y = text.get('X', 0.0), text.get('Y', 0.0)
            errors.append(f"【{layer_name}面】{t_type} '{t_str}': 線幅 {lw:.3f}mm (規定: {expected_width:.1f}mm) [X={x:.2f}, Y={y:.2f}]")
            if is_top:
                top_pts.append((x, y))
                if text.get('Polygon') is not None:
                    top_polys.append(text['Polygon'])
            else:
                bot_pts.append((x, y))
                if text.get('Polygon') is not None:
                    bot_polys.append(text['Polygon'])

    if errors:
        return _fmt(
            name,
            "FAIL",
            f"線幅が {expected_width:.1f}mm ではないシルク文字が {len(errors)} 件見つかりました",
            errors=errors,
            top_pts=top_pts,
            bot_pts=bot_pts,
            top_polys=top_polys,
            bot_polys=bot_polys
        )
    return _fmt(name, "PASS", f"ガーバー上の全 {len(gerber_texts)} 件のシルク文字の線幅が正常に {expected_width:.1f}mm です")


# ==========================================
# 4. TANITAロゴ 配置チェック (ガーバー基準)
# ==========================================
def check_tanita_logo(board):
    name = "4. TANITAロゴ 配置チェック"
    if not board.child_polys:
        return _fmt(name, "SKIP", "子基板データ (ol) が抽出されていないためスキップしました。")
    if not _has_any_silk_gerber(board):
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    gerber_texts = _get_cached_gerber_silk_texts(board)
    logo_texts = [t for t in gerber_texts if SILK_LOGO_KEYWORD in t.get('TextStr', '').upper()]

    if not logo_texts:
        return _fmt(
            name,
            "FAIL",
            "ガーバー上にTANITAロゴが検出されませんでした",
            errors=["シルクガーバー内に「TANITA」を含むテキストが存在しません"]
        )

    found_in_child = False
    located_child_idx = None
    logo_coords = None
    located_side = "Top"

    for lt in logo_texts:
        pt = Point(lt.get('X', 0.0), lt.get('Y', 0.0))
        for i, poly in enumerate(board.child_polys):
            if poly.contains(pt) or poly.distance(pt) < 1.0:
                found_in_child = True
                located_child_idx = i + 1
                logo_coords = (lt.get('X', 0.0), lt.get('Y', 0.0))
                located_side = 'Top' if lt.get('Layer') == '26' else 'Bottom'
                break
        if found_in_child:
            break

    if found_in_child:
        return _fmt(
            name,
            "PASS",
            f"{located_side}面 子基板 {located_child_idx} 内のガーバー上にTANITAロゴを確認しました (座標: X={logo_coords[0]:.2f}, Y={logo_coords[1]:.2f})"
        )

    top_pts = [(lt['X'], lt['Y']) for lt in logo_texts if lt.get('Layer') == '26']
    bot_pts = [(lt['X'], lt['Y']) for lt in logo_texts if lt.get('Layer') == '29']
    top_polys = [lt['Polygon'] for lt in logo_texts if lt.get('Layer') == '26' and lt.get('Polygon') is not None]
    bot_polys = [lt['Polygon'] for lt in logo_texts if lt.get('Layer') == '29' and lt.get('Polygon') is not None]

    return _fmt(
        name,
        "FAIL",
        "TANITAロゴが子基板領域外に配置されています",
        errors=["ガーバー上にTANITAロゴは存在しますが、製品（子基板）の有効領域内に配置されていません"],
        top_pts=top_pts,
        bot_pts=bot_pts,
        top_polys=top_polys,
        bot_polys=bot_polys
    )


# ==========================================
# 5 & 6. シルク vs レジスト開口干渉チェック (STRtree高速交差 ＋ ガーバー文字厳密ポリゴン基準)
# ==========================================
def _check_silk_resist_interference(board, layer_name):
    name = f"{'5' if layer_name == 'Top' else '6'}. {layer_name}面 シルク・レジスト開口干渉チェック"
    silk_geom = _get_cached_silk_poly(board, layer_name)
    mask_geom = _get_cached_mask_poly(board, layer_name)

    silk_polys = iter_flat_polygons(silk_geom)
    mask_polys = iter_flat_polygons(mask_geom)

    if not silk_polys or not mask_polys:
        return _fmt(name, "SKIP", f"{layer_name}面のシルクまたはレジストガーバーファイルがアップロードされていないためスキップしました。")

    # GeometryCollection でも TopologyException を起こさず高速に交差領域を抽出
    mask_tree = STRtree(mask_polys)
    raw_inter_polys = []
    for sp in silk_polys:
        hit_idxs = mask_tree.query(sp, predicate='intersects')
        for idx in hit_idxs:
            inter = sp.intersection(mask_polys[idx])
            if not inter.is_empty:
                raw_inter_polys.extend(iter_flat_polygons(inter))

    if not raw_inter_polys:
        return _fmt(name, "PASS", f"{layer_name}面: シルクのレジスト開口部への干渉（文字・線のかぶり）はありません。")

    merged_inter = unary_union(raw_inter_polys)
    inter_geoms = iter_flat_polygons(merged_inter)

    # ガーバーから抽出した文字クラスタの厳密ポリゴンをSTRtree化して照合
    target_layer_code = '26' if layer_name == 'Top' else '29'
    gerber_texts = [
        t for t in _get_cached_gerber_silk_texts(board)
        if t.get('Layer') == target_layer_code and t.get('Polygon') is not None
    ]
    text_buffered_polys = [t['Polygon'].buffer(0.01) for t in gerber_texts]
    text_tree = STRtree(text_buffered_polys) if text_buffered_polys else None

    text_conflict_pts = []
    line_conflict_pts = []
    conflict_polys = []
    hit_text_names = []

    for geom in inter_geoms:
        if geom.area < 0.001:
            continue
        cx, cy = geom.centroid.x, geom.centroid.y
        conflict_polys.append(geom)

        matched_text_idxs = text_tree.query(geom, predicate='intersects') if text_tree is not None else []
        if len(matched_text_idxs) > 0:
            text_conflict_pts.append((cx, cy))
            for tidx in matched_text_idxs:
                t_name = gerber_texts[int(tidx)]['TextStr']
                if t_name not in hit_text_names:
                    hit_text_names.append(t_name)
        else:
            line_conflict_pts.append((cx, cy))

    total_conflicts = len(text_conflict_pts) + len(line_conflict_pts)
    if total_conflicts == 0:
        return _fmt(name, "PASS", f"{layer_name}面: 有意なシルクのレジスト干渉はありません。")

    errors = []
    if text_conflict_pts:
        detail = f" (該当文字: {', '.join(hit_text_names[:10])})" if hit_text_names else ""
        errors.append(f"【{layer_name}面】シルク文字がレジスト開口（パッド・半田面）にかぶっている箇所が {len(text_conflict_pts)} 件あります{detail}")
    if line_conflict_pts:
        errors.append(f"【{layer_name}面】シルク外形線・記号がレジスト開口にかぶっている箇所が {len(line_conflict_pts)} 件あります")

    all_pts = text_conflict_pts + line_conflict_pts
    if layer_name == 'Top':
        return _fmt(
            name, "FAIL",
            f"Top面: レジスト開口へのシルク干渉が計 {total_conflicts} 件検出されました",
            errors=errors, top_pts=all_pts, top_polys=conflict_polys
        )
    else:
        return _fmt(
            name, "FAIL",
            f"Bottom面: レジスト開口へのシルク干渉が計 {total_conflicts} 件検出されました",
            errors=errors, bot_pts=all_pts, bot_polys=conflict_polys
        )


def check_silk_resist_interference_top(board):
    return _check_silk_resist_interference(board, "Top")


def check_silk_resist_interference_bot(board):
    return _check_silk_resist_interference(board, "Bottom")


# ==========================================
# 7 & 8. ベタシルクエリア判定 (GeometryCollection対応版)
# ==========================================
def _check_solid_silk_area(board, req_w, req_h, area_label, rule_num=7):
    name = f"{rule_num}. ベタシルクエリアチェック ({area_label}: {req_w}×{req_h}mm以上)"
    if not board.top_silk_file and not board.bot_silk_file:
        return _fmt(name, "SKIP", "シルクガーバーファイルがアップロードされていないためスキップしました。")

    req_short = min(req_w, req_h)
    req_long = max(req_w, req_h)
    min_area = req_w * req_h * 0.85
    tol = SILK_SOLID_AREA_TOL_MM

    candidates = []
    for side in ('Top', 'Bottom'):
        silk_geom = _get_cached_silk_poly(board, side)
        flat_polys = iter_flat_polygons(silk_geom)
        if not flat_polys:
            continue

        # 塗りつぶしが複数線分の集合(GeometryCollection)で描かれている場合にも対応するため結合して評価
        merged_silk = unary_union(flat_polys) if silk_geom.geom_type == 'GeometryCollection' else silk_geom
        for g in iter_flat_polygons(merged_silk):
            if g.area < min_area:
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
                    'poly': g,
                    'in_child': in_child,
                    'child_num': child_num
                })

    if not candidates:
        return _fmt(
            name,
            "FAIL",
            f"{req_w}×{req_h}mm以上のベタシルクエリアが見つかりません",
            errors=[f"基板上に対象サイズ ({req_w}×{req_h}mm) を満たす塗りつぶしシルクが存在しません"]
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
        top_pts = [(c['x'], c['y']) for c in candidates if c['side'] == 'Top']
        bot_pts = [(c['x'], c['y']) for c in candidates if c['side'] == 'Bottom']
        top_polys = [c['poly'] for c in candidates if c['side'] == 'Top']
        bot_polys = [c['poly'] for c in candidates if c['side'] == 'Bottom']
        return _fmt(
            name,
            "FAIL",
            f"{req_w}×{req_h}mm以上のベタシルクが子基板外 (捨て基板等) に配置されています",
            errors=[f"【{best['side']}面】{best['short']:.2f} × {best['long']:.2f} mm のベタシルクが存在しますが、製品（子基板）の有効領域外にあります"],
            top_pts=top_pts,
            bot_pts=bot_pts,
            top_polys=top_polys,
            bot_polys=bot_polys
        )


def check_lot_seal_area(board):
    return _check_solid_silk_area(board, SILK_LOT_SEAL_SIZE_MM[0], SILK_LOT_SEAL_SIZE_MM[1], "ロットシール貼付用", rule_num=7)


def check_qrcode_area(board):
    return _check_solid_silk_area(board, SILK_QRCODE_SIZE_MM[0], SILK_QRCODE_SIZE_MM[1], "QRコード印字用", rule_num=8)


# ==========================================
# 9. コンデンサ排他ペア (C** / C**S) シルク囲みチェック (STRtree & layer_data対応)
# ==========================================
def _get_comp_pad_polygons(comp, decal_defs):
    """ASCのデカール定義から部品の絶対座標におけるパッド（レジスト開口）ポリゴン群を生成"""
    cx = comp.get('X', 0.0)
    cy = comp.get('Y', 0.0)
    comp_ori = comp.get('Ori', 0.0)
    is_bottom = is_bottom_layer(comp.get('Layer', 'Top'))
    decal_name = comp.get('Decal', '')

    d_info = decal_defs.get(decal_name, {})
    terms = d_info.get('terminals', [])
    mask_pads = d_info.get('mask_pads', {})
    copper_pads = d_info.get('copper_pads', {})

    pad_dict = mask_pads if mask_pads else copper_pads
    if isinstance(pad_dict, list):
        pad_dict = {i + 1: p for i, p in enumerate(pad_dict)}

    default_pad = pad_dict.get(0, list(pad_dict.values())[0] if pad_dict else {'length': 0.5, 'width': 0.45, 'ori': 0.0})

    polys = []
    if terms:
        for idx, t_item in enumerate(terms):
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

            p_box = box(-plen / 2.0, -pwid / 2.0, plen / 2.0, pwid / 2.0)
            if abs(pad_ori) > 0.01:
                p_box = rotate(p_box, pad_ori, origin=(0, 0), use_radians=False)
            p_box = translate(p_box, xoff=tx, yoff=ty)
            p_box = transform_pads_geom(p_box, is_mirror=is_bottom, ori_deg=comp_ori, ox=cx, oy=cy)
            polys.append(p_box)
    else:
        w, h = (0.5, 1.0) if '1005' in decal_name else (0.3, 0.6)
        b = box(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)
        b = transform_pads_geom(b, is_mirror=is_bottom, ori_deg=comp_ori, ox=cx, oy=cy)
        polys.append(b)

    return polys


def check_condenser_pair_enclosure(board):
    name = "9. コンデンサ排他ペア (C** / C**S) シルク囲みチェック"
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
                    if dist <= CAP_PAIR_MAX_DIST_MM:
                        pairs.append((base_ref, ref, base_comp, comp))

    if not pairs:
        return _fmt(name, "SKIP", "対象となるコンデンサ排他ペア (C** と C**S) が検出されませんでした。")

    errors = []
    top_pts, bot_pts = [], []
    top_polys, bot_polys = [], []
    decal_defs = getattr(board, 'decal_pad_defs', {})

    # 面ごとにSTRtreeを1回だけ構築
    silk_trees = {}
    silk_flat_map = {}
    for side in ('Top', 'Bottom'):
        fps = iter_flat_polygons(_get_cached_silk_poly(board, side))
        silk_flat_map[side] = fps
        silk_trees[side] = STRtree(fps) if fps else None

    for base_ref, s_ref, c1, c2 in pairs:
        layer = c1.get('Layer', 'Top')
        fps = silk_flat_map.get(layer, [])
        stree = silk_trees.get(layer)

        cx = (c1.get('X', 0.0) + c2.get('X', 0.0)) / 2.0
        cy = (c1.get('Y', 0.0) + c2.get('Y', 0.0)) / 2.0

        if not fps or stree is None:
            errors.append(f"【{layer}面】{base_ref} / {s_ref} ペア: {layer}面のシルクデータが存在しません")
            if layer == 'Top':
                top_pts.append((cx, cy))
            else:
                bot_pts.append((cx, cy))
            continue

        pads_c1 = _get_comp_pad_polygons(c1, decal_defs)
        pads_c2 = _get_comp_pad_polygons(c2, decal_defs)
        combined_pads = unary_union(pads_c1 + pads_c2)
        min_x, min_y, max_x, max_y = combined_pads.bounds

        band = CAP_PAIR_ENCLOSURE_BAND_MM
        zone_top   = box(min_x + 0.05, max_y,        max_x - 0.05, max_y + band)
        zone_bot   = box(min_x + 0.05, min_y - band, max_x - 0.05, min_y)
        zone_left  = box(min_x - band, min_y + 0.05, min_x,        max_y - 0.05)
        zone_right = box(max_x,        min_y + 0.05, max_x + band, max_y - 0.05)

        detected_sides = []
        for side_name, z in [('上辺', zone_top), ('下辺', zone_bot), ('左辺', zone_left), ('右辺', zone_right)]:
            hit_idxs = stree.query(z, predicate='intersects')
            if len(hit_idxs) > 0:
                clipped = [fps[int(i)].intersection(z) for i in hit_idxs]
                valid_clips = [c for c in clipped if not c.is_empty]
                if valid_clips and unary_union(valid_clips).area >= CAP_PAIR_SIDE_MIN_AREA_MM2:
                    detected_sides.append(side_name)

        if len(detected_sides) < CAP_PAIR_MIN_SIDES:
            det_str = " / ".join(detected_sides) if detected_sides else "検出なし"
            errors.append(
                f"【{layer}面】コンデンサ排他ペア {base_ref} / {s_ref}: シルク囲みが不足しています (検出: {det_str} [{len(detected_sides)}辺 / 規定: 3辺以上]) [X={cx:.2f}, Y={cy:.2f}]"
            )
            outer_frame = box(min_x - band, min_y - band, max_x + band, max_y + band).difference(box(min_x, min_y, max_x, max_y))
            if layer == 'Top':
                top_pts.append((cx, cy))
                top_polys.append(outer_frame)
            else:
                bot_pts.append((cx, cy))
                bot_polys.append(outer_frame)

    if errors:
        return _fmt(
            name,
            "FAIL",
            f"シルク枠の囲み（3辺以上）が不足しているペアが {len(errors)} 件検出されました (検査対象: {len(pairs)}組)",
            errors=errors,
            top_pts=top_pts,
            bot_pts=bot_pts,
            top_polys=top_polys,
            bot_polys=bot_polys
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