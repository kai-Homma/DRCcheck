import math
from shapely.geometry import LineString, Point
from shapely.ops import unary_union
# ==========================================
# 外形・Vカットルール固有の規定値・判定定数
# ==========================================
STANDARD_SHEET_SIZES_MM = (
    (240.0, 191.0),
    (189.0, 119.0),
)
SHEET_SIZE_TOL_MM = 0.2
CHILD_DIM_STEP_MM = 0.25
CHILD_DIM_STEP_TOL_MM = 0.005

REF_HOLE_EDGE_OFFSET_MM = 5.0
REF_HOLE_240_SUB_X_MM = 235.0
REF_HOLE_240_WIDTH_MIN_MM = 239.8
REF_HOLE_RADIUS_MM = 2.0
REF_HOLE_POS_TOL_MM = 0.5
REF_HOLE_RAD_TOL_MM = 0.2

MIN_WASTE_WIDTH_MM = 8.0
MIN_WASTE_WIDTH_TOL_MM = 7.95

VCUT_CHAMFER_OUTER_MM = 1.0
VCUT_CHAMFER_INNER_MM = 0.5
VCUT_CHAMFER_TOL_MM = 0.05
VCUT_RELIEF_MIN_MM = 0.5

SHEET_CORNER_CHAMFER_MIN_DIST_MM = 0.8
MIN_OUTLINE_ANGLE_DEG = 88.0
MIN_SLIT_WIDTH_MM = 1.0
MIN_SLIT_WIDTH_TOL_MM = 0.95

def _fmt(name, status, summary, errors=None, error_pts=None, debug_polys=None):
    return {
        "name": name,
        "status": status,
        "summary": summary,
        "errors": errors or [],
        "error_pts": error_pts or [],
        "debug_polys": debug_polys or []
    }

# ==========================================
# 1. 外形寸法・個片サイズチェック
# ==========================================
def check_dimensions(board):
    name = "1. 外形寸法・個片サイズチェック"
    if board.width == 0: 
        return _fmt(name, "SKIP", "外形データがありません。")

    w, h = board.width, board.height
    errors = []

    # シート定尺サイズ照合 (config.STANDARD_SHEET_SIZES_MM)
    tol = SHEET_SIZE_TOL_MM
    matched_std = None
    for sw, sh in STANDARD_SHEET_SIZES_MM:
        if (abs(w - sw) <= tol and abs(h - sh) <= tol) or (abs(w - sh) <= tol and abs(h - sw) <= tol):
            matched_std = (sw, sh)
            break

    if matched_std is not None:
        sheet_msg = f"定尺 {int(matched_std[0])} × {int(matched_std[1])} mm に一致 (検出: {w:.3f} × {h:.3f} mm)"
    else:
        std_desc = " または ".join(f"{int(sw)}x{int(sh)}" for sw, sh in STANDARD_SHEET_SIZES_MM)
        sheet_msg = f"規定外サイズ (検出: {w:.3f} × {h:.3f} mm)"
        errors.append(f"シート外形が規定サイズ ({std_desc} mm) に一致しません")

    # 個片寸法のステップ判定
    def is_025(val):
        rem = val % CHILD_DIM_STEP_MM
        return rem <= CHILD_DIM_STEP_TOL_MM or (CHILD_DIM_STEP_MM - rem) <= CHILD_DIM_STEP_TOL_MM

    child_dim_summaries = []
    if board.child_polys:
        for idx, cp in enumerate(board.child_polys):
            minx, miny, maxx, maxy = cp.bounds
            cw, ch = maxx - minx, maxy - miny
            child_dim_summaries.append(f"子基板{idx+1}: {cw:.3f} × {ch:.3f} mm")

            if not (is_025(cw) and is_025(ch)):
                errors.append(f"子基板{idx+1} の外形サイズ ({cw:.3f} × {ch:.3f} mm) が0.25mm単位になっていません")
    else:
        errors.append("子基板が抽出されていないため個片サイズを検査できませんでした")

    summary_text = f"シート: {sheet_msg} / 個片: {child_dim_summaries[0] if child_dim_summaries else '未検出'}"

    if errors:
        return _fmt(name, "FAIL", summary_text, errors)
    return _fmt(name, "PASS", summary_text)

# ==========================================
# 2. 基準穴チェック
# ==========================================
def check_ref_holes(board):
    name = "2. 基準穴チェック"
    if not board.circles: 
        return _fmt(name, "SKIP", "外形データがありません。")

    tx_main = board.min_x + REF_HOLE_EDGE_OFFSET_MM
    ty_main = board.min_y + REF_HOLE_EDGE_OFFSET_MM
    tx_sub = (
        board.min_x + REF_HOLE_240_SUB_X_MM
        if board.width >= REF_HOLE_240_WIDTH_MIN_MM
        else board.max_x - REF_HOLE_EDGE_OFFSET_MM
    )
    ty_sub = board.min_y + REF_HOLE_EDGE_OFFSET_MM

    def find_hole(tx, ty):
        for cx, cy, r in board.circles:
            if math.hypot(cx - tx, cy - ty) <= REF_HOLE_POS_TOL_MM and abs(r - REF_HOLE_RADIUS_MM) <= REF_HOLE_RAD_TOL_MM:
                return True, r
        return False, 0

    has_m, mr = find_hole(tx_main, ty_main)
    has_s, sr = find_hole(tx_sub, ty_sub)

    errors = []
    if not has_m: errors.append("主基準穴 (5, 5) の位置にφ4がありません")
    if not has_s: errors.append("副基準穴の位置にφ4がありません")

    if errors:
        return _fmt(name, "FAIL", "基準穴が不足しています", errors)
    return _fmt(name, "PASS", f"主・副ともに確認 (抽出半径: {mr:.2f}mm, {sr:.2f}mm)")

# ==========================================
# 3. ASC内 Vcutテキストチェック
# ==========================================
def check_asc_vcut_text(board, expected_total):
    name = "3. Vカット指示 (ASCテキスト) チェック"
    if not board.asc_raw_text: 
        return _fmt(name, "SKIP", "ASCデータがありません。")

    parsed = getattr(board, "asc_parsed", None)
    if parsed is not None and "vcut_text_count" in parsed:
        vcut_count = int(parsed["vcut_text_count"])
    else:
        vcut_count = 0
        for line in board.asc_raw_text.splitlines():
            l_up = line.strip().upper()
            if 'VCUT' in l_up or 'V-CUT' in l_up:
                if l_up in ['VCUT', 'V-CUT', 'V CUT', '(VCUT)', '(V-CUT)']:
                    vcut_count += 1
                elif len(l_up.split()) <= 3 and 'TEST' not in l_up and 'PIN' not in l_up:
                    vcut_count += 1

    if expected_total > 0 and vcut_count < expected_total:
        return _fmt(name, "FAIL", f"ASC内の「Vcut」文字が不足 (検出:{vcut_count}個, 想定:{expected_total}個)", ["Vcutテキスト指示不足"])
    elif expected_total == 0 and vcut_count > 0:
        return _fmt(name, "FAIL", "Vカットなし想定ですが「Vcut」文字が存在します", ["不要なVcutテキスト"])
    return _fmt(name, "PASS", f"ASC内のVcutテキスト数を正常に確認 (検出:{vcut_count}個)")

# ==========================================
# 4. 面付け自動分類・ピッチ・向き判定
# ==========================================
def check_panel_info(board):
    name = "4. 面付け自動分類・ピッチ・向き判定"
    if not board.child_polys: 
        return _fmt(name, "SKIP", "子基板が抽出されていません。")

    expected = board.panels_x * board.panels_y
    mean_area = sum(p.area for p in board.child_polys) / len(board.child_polys)

    errors = []
    if len(board.child_polys) != expected:
        errors.append(f"子基板数が想定({expected}個)と異なります (抽出:{len(board.child_polys)}個)")

    if board.child_rel_centroids:
        xs = [c[0] for c in board.child_rel_centroids]
        ys = [c[1] for c in board.child_rel_centroids]
        if max(xs) - min(xs) >= 0.1 or max(ys) - min(ys) >= 0.1:
            errors.append("180度回転など異なる向きの子基板が混入しています")

    if errors:
        return _fmt(name, "FAIL", "面付け情報に異常があります", errors)
    return _fmt(name, "PASS", f"面積 {mean_area:.1f} mm² の子基板を {len(board.child_polys)} 個、同一方向で抽出")

# ==========================================
# 5. 捨て基板寸法チェック
# ==========================================
def check_waste_width(board):
    name = "5. 捨て基板寸法チェック"
    if not board.waste_polys: 
        return _fmt(name, "SKIP", "捨て基板は検出されませんでした。")

    errors = []
    for wp in board.waste_polys:
        px1, py1, px2, py2 = wp.bounds
        thickness = min(px2 - px1, py2 - py1)
        if thickness < MIN_WASTE_WIDTH_TOL_MM:
            errors.append(f"幅 {thickness:.2f} mm の箇所あり ({MIN_WASTE_WIDTH_MM:.1f}mm未満)")

    if errors:
        return _fmt(name, "FAIL", "8.0mm未満の捨て基板が検出されました", list(set(errors)))
    return _fmt(name, "PASS", "外周の捨て基板はすべて 8.0 mm 以上の幅が確保されています")

# ==========================================
# 6. Vカット加工ルールチェック
# ==========================================
def check_vcut_rules(board):
    name = "6. Vカット加工ルールチェック"
    if not board.v_cuts and not board.h_cuts: 
        return _fmt(name, "SKIP", "Vカットなし")

    all_polys = board.child_polys + board.waste_polys + board.slit_polys
    entire = unary_union(all_polys) if all_polys else None
    outer_bounds = []
    if entire:
        if entire.geom_type == 'Polygon': 
            outer_bounds.append(entire.exterior)
        elif entire.geom_type == 'MultiPolygon':
            for g in entire.geoms: 
                outer_bounds.append(g.exterior)

    chamfer_lines = [l for l in board.outline_lines if abs(l.coords[1][0]-l.coords[0][0]) > 0.1 and abs(l.coords[1][1]-l.coords[0][1]) > 0.1]

    intersections = []
    for vx in board.v_cuts:
        vl = LineString([(vx, board.min_y - 5), (vx, board.max_y + 5)])
        for l in board.outline_lines:
            if l.intersects(vl) and l.intersection(vl).geom_type == 'Point':
                intersections.append((l.intersection(vl).x, l.intersection(vl).y))
    for hy in board.h_cuts:
        hl = LineString([(board.min_x - 5, hy), (board.max_x + 5, hy)])
        for l in board.outline_lines:
            if l.intersects(hl) and l.intersection(hl).geom_type == 'Point':
                intersections.append((l.intersection(hl).x, l.intersection(hl).y))

    unique_ix = []
    for ix, iy in intersections:
        if not any(math.hypot(ix - ux, iy - uy) < 0.5 for ux, uy in unique_ix): 
            unique_ix.append((ix, iy))

    errors, error_pts = [], []
    for cx, cy in unique_ix:
        pt = Point(cx, cy)
        is_outer = any(ob.distance(pt) < 0.1 for ob in outer_bounds)
        req_c = VCUT_CHAMFER_OUTER_MM if is_outer else VCUT_CHAMFER_INNER_MM

        if not any(ch.distance(pt) < 0.1 and min(abs(ch.coords[1][0]-ch.coords[0][0]), abs(ch.coords[1][1]-ch.coords[0][1])) >= req_c - VCUT_CHAMFER_TOL_MM for ch in chamfer_lines):
            errors.append(f"{'最外周' if is_outer else '内部'}交点 (X:{cx:.1f}, Y:{cy:.1f}) で C{req_c} 面取り不足")
            error_pts.append((cx, cy))

    for vx in board.v_cuts:
        for l in board.outline_lines:
            if abs(l.coords[0][0] - l.coords[1][0]) < 0.05 and math.hypot(l.coords[0][0] - l.coords[1][0], l.coords[0][1] - l.coords[1][1]) > 1.0:
                lx = (l.coords[0][0] + l.coords[1][0]) / 2.0
                if 0.05 < abs(lx - vx) < VCUT_RELIEF_MIN_MM:
                    ly = (l.coords[0][1] + l.coords[1][1]) / 2.0
                    errors.append(f"縦Vカットから外形線までの逃げが {abs(lx-vx):.2f} mm ({VCUT_RELIEF_MIN_MM:.1f}mm未満)")
                    error_pts.append((lx, ly))

    for hy in board.h_cuts:
        for l in board.outline_lines:
            if abs(l.coords[0][1] - l.coords[1][1]) < 0.05 and math.hypot(l.coords[0][0] - l.coords[1][0], l.coords[0][1] - l.coords[1][1]) > 1.0:
                ly = (l.coords[0][1] + l.coords[1][1]) / 2.0
                if 0.05 < abs(ly - hy) < VCUT_RELIEF_MIN_MM:
                    lx = (l.coords[0][0] + l.coords[1][0]) / 2.0
                    errors.append(f"横Vカットから外形線までの逃げが {abs(ly-hy):.2f} mm ({VCUT_RELIEF_MIN_MM:.1f}mm未満)")
                    error_pts.append((lx, ly))

    if errors:
        return _fmt(name, "FAIL", f"Vカットルール違反が {len(error_pts)} 件あります", list(set(errors)), error_pts)
    return _fmt(name, "PASS", "面取り (最外周C1.0 / 内部C0.5) および 切り欠き逃げ (0.5mm) はすべて合格です")

# ==========================================
# 7. シート四隅面取りチェック
# ==========================================
def check_sheet_corner_chamfer(board):
    name = "7. シート四隅面取りチェック (C1.5〜2.0mm)"
    all_polys = board.child_polys + board.waste_polys + board.slit_polys
    if not all_polys: 
        return _fmt(name, "SKIP", "外形ポリゴンデータが存在しないためスキップしました。")

    entire = unary_union(all_polys)
    corners = [
        Point(board.min_x, board.min_y), Point(board.max_x, board.min_y),
        Point(board.max_x, board.max_y), Point(board.min_x, board.max_y)
    ]
    errors, error_pts = [], []

    for pt in corners:
        if entire.distance(pt) < SHEET_CORNER_CHAMFER_MIN_DIST_MM:
            errors.append(f"シート四隅 (X:{pt.x:.1f}, Y:{pt.y:.1f}) の面取りが不足しています (C1.5〜2.0規定)")
            error_pts.append((pt.x, pt.y))

    if errors:
        return _fmt(name, "FAIL", f"四隅面取り不足が {len(errors)} 箇所検出されました", errors, error_pts)
    return _fmt(name, "PASS", "シートの四隅はすべて適切に面取り (C1.5〜2.0mmまたはテーパー) されています")

# ==========================================
# 8. 外形鋭角禁止チェック (直角は許容、90度未満を禁止)
# ==========================================
def check_acute_angles(board):
    name = "8. 外形鋭角禁止チェック (90度未満禁止)"
    all_polys = board.child_polys + board.waste_polys
    if not all_polys: 
        return _fmt(name, "SKIP", "外形ポリゴンデータが存在しないためスキップしました。")

    errors, error_pts = [], []

    for poly in all_polys:
        for ring in [poly.exterior] + list(poly.interiors):
            c = list(ring.coords)
            for i in range(len(c) - 1):
                v1 = (c[i-1][0] - c[i][0], c[i-1][1] - c[i][1])
                v2 = (c[i+1][0] - c[i][0], c[i+1][1] - c[i][1])
                mag1, mag2 = math.hypot(*v1), math.hypot(*v2)
                if mag1 > 1e-5 and mag2 > 1e-5:
                    dot = v1[0]*v2[0] + v1[1]*v2[1]
                    val = max(-1.0, min(1.0, dot / (mag1 * mag2)))
                    angle = math.degrees(math.acos(val))

                    # 90度の直角は許容し、直角を下回る鋭角（計算誤差を考慮し規定角度未満）のみを検出
                    if angle < MIN_OUTLINE_ANGLE_DEG:
                        errors.append(f"外形線に鋭角 ({angle:.1f}度) が存在します (X:{c[i][0]:.2f}, Y:{c[i][1]:.2f})")
                        error_pts.append((c[i][0], c[i][1]))

    if errors:
        return _fmt(name, "FAIL", f"鋭角な箇所が {len(error_pts)} 件検出されました", list(set(errors)), error_pts)
    return _fmt(name, "PASS", "子基板および捨て基板の外形線に鋭角 (90度未満) な角は検出されませんでした")

# ==========================================
# 9. スリット幅チェック
# ==========================================
def check_slit_width(board):
    name = "9. スリット幅チェック (最小1.0mm)"
    if not board.slit_polys: 
        return _fmt(name, "SKIP", "スリットは検出されませんでした。")

    errors, error_pts = [], []
    for sp in board.slit_polys:
        rect = list(sp.minimum_rotated_rectangle.exterior.coords)
        d1 = math.hypot(rect[0][0] - rect[1][0], rect[0][1] - rect[1][1])
        d2 = math.hypot(rect[1][0] - rect[2][0], rect[1][1] - rect[2][1])
        width = min(d1, d2)
        if width < MIN_SLIT_WIDTH_TOL_MM:
            errors.append(f"スリット幅が {width:.2f} mm です (最小規定: {MIN_SLIT_WIDTH_MM:.1f}mm以上)")
            error_pts.append((sp.centroid.x, sp.centroid.y))

    if errors:
        return _fmt(name, "FAIL", f"規定幅(1.0mm)未満のスリットが {len(errors)} 件検出されました", list(set(errors)), error_pts)
    return _fmt(name, "PASS", f"すべてのスリット幅が規定値 (1.0mm以上) を満たしています (検出数: {len(board.slit_polys)}件)")

# ==========================================
# 10. 外形線の隙間・自動補間チェック (新規追加)
# ==========================================
def check_outline_interpolation(board):
    name = "10. 外形線の隙間・自動補間チェック"
    interpolated = getattr(board, 'interpolated_polys', [])
    
    if not interpolated:
        return _fmt(name, "PASS", "外形線は完全に閉じており、隙間補間処理は行われませんでした。")
        
    errors = ["外形線に0.1mm以下の隙間または切り欠きがあったため、システムが自動補間（強制結合）を行いました。図形のハイライト箇所を確認してください。"]
    error_pts = []
    
    for poly in interpolated:
        error_pts.append((poly.centroid.x, poly.centroid.y))
            
    return _fmt(name, "FAIL", f"外形線に微小な隙間（ガーバー不備）が {len(interpolated)} 箇所検出されました。", errors, error_pts, debug_polys=interpolated)

def _sanitize_outline_annotations(board):
    """外形層に混入したシート外のVカット指示線・文字を除外し、シート外接寸法を補正する"""
    all_polys = (
        list(getattr(board, "child_polys", None) or [])
        + list(getattr(board, "waste_polys", None) or [])
        + list(getattr(board, "slit_polys", None) or [])
    )
    if not all_polys:
        return

    sheet_union = unary_union(all_polys)
    if sheet_union.is_empty:
        return

    # 1. シート外接寸法を閉ポリゴン本体基準に補正（189x119等へ復元）
    minx, miny, maxx, maxy = sheet_union.bounds
    board.min_x, board.min_y, board.max_x, board.max_y = minx, miny, maxx, maxy
    board.width = maxx - minx
    board.height = maxy - miny

    # 2. outline_lines からシート外側のVカット指示線・"V"文字を除外
    if getattr(board, "outline_lines", None):
        sheet_zone = sheet_union.buffer(0.05)
        filtered = []
        for ln in board.outline_lines:
            if ln.length < 1e-6:
                continue
            inter = ln.intersection(sheet_zone)
            inter_len = inter.length if not inter.is_empty else 0.0
            if inter_len >= ln.length - 1e-3:
                filtered.append(ln)
            elif inter_len > 0.5:
                if inter.geom_type == "LineString":
                    filtered.append(inter)
                elif hasattr(inter, "geoms"):
                    for g in inter.geoms:
                        if g.geom_type == "LineString" and g.length > 0.1:
                            filtered.append(g)
        board.outline_lines = filtered


# ==========================================
# 一括オーケストレーター
# ==========================================
def run_all_outline_rules(board):
    _sanitize_outline_annotations(board)
    expected_vcuts = (len(board.v_cuts) if board.v_cuts else 0) + (len(board.h_cuts) if board.h_cuts else 0)
    return [
        check_dimensions(board),
        check_ref_holes(board),
        check_asc_vcut_text(board, expected_vcuts),
        check_panel_info(board),
        check_waste_width(board),
        check_vcut_rules(board),
        check_sheet_corner_chamfer(board),
        check_acute_angles(board),
        check_slit_width(board),
        check_outline_interpolation(board)
    ]