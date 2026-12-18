"""
assembly/diff_bom.py
====================
前回バージョンとの部品差分判定（BOMハイライト列特定）および
実装図の青色強調対象（基板外形・パッド・関連シルク）抽出モジュール
"""

from shapely.geometry import Polygon, LineString, MultiLineString
from shapely.ops import unary_union

from config import PART_LIST_COLUMNS

# 実装図・BOM差分判定の内部許容誤差
ASSY_DIFF_POS_TOL_MM = 0.02
ASSY_DIFF_ORI_TOL_DEG = 0.1
ASSY_DIFF_PATH_TOL_MM = 0.02
from assembly.gerber_centerline import iter_flat_polygons, iter_linestrings


def split_unchanged_and_updated_paths(after_paths: list, before_paths: list, tol: float = ASSY_DIFF_PATH_TOL_MM):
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

    return iter_linestrings(unchanged_geom), iter_linestrings(updated_geom)


def promote_zone_segments_to_diff(same_paths: list, diff_paths: list, highlight_zone: Polygon):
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
    new_same = iter_linestrings(remaining_geom)
    new_diff = list(diff_paths) + iter_linestrings(promoted_geom)
    return new_same, new_diff


def build_updated_silk_highlight_zone(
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
    cluster_polys = iter_flat_polygons(merged_clusters)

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


def evaluate_component_changes(ref: str, after_lookup: dict, before_lookup: dict) -> tuple[bool, set]:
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
    if abs(a_st["x"] - b_st["x"]) > ASSY_DIFF_POS_TOL_MM or abs(a_st["disp_x"] - b_st["disp_x"]) > ASSY_DIFF_POS_TOL_MM:
        changed_cols.add("X")
        is_updated = True
    if abs(a_st["y"] - b_st["y"]) > ASSY_DIFF_POS_TOL_MM or abs(a_st["disp_y"] - b_st["disp_y"]) > ASSY_DIFF_POS_TOL_MM:
        changed_cols.add("Y")
        is_updated = True
    if abs(((a_st["ori"] - b_st["ori"] + 180.0) % 360.0) - 180.0) > ASSY_DIFF_ORI_TOL_DEG:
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
