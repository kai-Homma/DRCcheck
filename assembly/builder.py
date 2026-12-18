"""
assembly/builder.py
===================
子基板単体の切り出し・陰線トリミング・表裏ビュー展開・
差分強調（青色 ACI 5）付き実装図バンドルおよび DXF バイト列の生成モジュール
"""

from shapely.geometry import Polygon, LineString, MultiLineString, Point, box
from shapely.affinity import scale, translate
from shapely.ops import unary_union, polygonize

from config import (
    DEFAULT_OFFSET_X,
    DEFAULT_OFFSET_Y,
    DEFAULT_FACTORY,
    TOOLING_PART_TYPES,
)
from data_parser import build_board_data
from assembly.dxf_builder import DxfR12Builder
from assembly.gerber_centerline import (
    clone_file,
    iter_linestrings,
    parse_gerber_to_centerlines,
    extract_clipped_silk_centerlines,
)
from assembly.asc_parser import (
    parse_asc_decals_pads_and_attrs,
    extract_normalized_attributes,
    get_attr_value,
    is_unmounted_component,
    transform_local_pt,
    transform_local_geom,
    build_component_enclosed_polygon,
    build_label_bbox_on_board,
)
from assembly.diff_bom import (
    ASSY_DIFF_PATH_TOL_MM,
    split_unchanged_and_updated_paths,
    promote_zone_segments_to_diff,
    build_updated_silk_highlight_zone,
    evaluate_component_changes,
)


def extract_single_job_views(
    hm,
    job_id: str,
    structured_hint: dict = None,
    mirror_bottom: bool = True,
) -> dict:
    """単一ジョブから子基板1枚分の図面データ（Top/Bottom）および部品リストを抽出する"""
    raw_files, raw_params = hm.load_raw_files_as_upload_mocks(job_id)
    if not raw_files or not raw_files.get("asc"):
        raise ValueError(f"ジョブ `{job_id}` の保存済みZIP内にASCファイルが見つかりませんでした。")

    structured = structured_hint if (
        structured_hint and structured_hint.get("job_meta", {}).get("job_id") == job_id
    ) else hm.load_structured_data(job_id)

    params = dict((structured or {}).get("job_meta", {}).get("params") or {})
    if raw_params:
        params.update(raw_params)

    ox = float(params.get("offset_x", DEFAULT_OFFSET_X))
    oy = float(params.get("offset_y", DEFAULT_OFFSET_Y))
    px = int(params.get("panels_x", 1))
    py = int(params.get("panels_y", 1))
    vv = int(params.get("vcut_v", 0))
    vh = int(params.get("vcut_h", 0))
    factory = params.get("factory", DEFAULT_FACTORY)

    board = build_board_data(
        asc_file=clone_file(raw_files.get("asc")),
        outline_file=clone_file(raw_files.get("outline")),
        offset_x=ox,
        offset_y=oy,
        panels_x=px,
        panels_y=py,
        vcut_v=vv,
        vcut_h=vh,
        factory=factory,
    )

    decal_l1_map, decal_pads_map, part_fb_map, misc_attr_map = parse_asc_decals_pads_and_attrs(
        raw_files.get("asc"), board.components, asc_parsed=getattr(board, "asc_parsed", None)
    )

    tooling_types = TOOLING_PART_TYPES
    comp_dict = board.components or {}

    valid_comp_pts = []
    for ref, c in comp_dict.items():
        pt_nm = str(c.get("PartType", "")).upper()
        dc_nm = str(c.get("Decal", "")).upper()
        if pt_nm not in tooling_types and dc_nm not in tooling_types:
            valid_comp_pts.append(Point(float(c.get("X", 0.0)), float(c.get("Y", 0.0))))

    # 外形ガーバーを直接パースして円弧（G02/G03）を含む中心線を取得
    ol_center_lines = []
    if raw_files.get("outline") is not None:
        raw_ol_chains = parse_gerber_to_centerlines(raw_files.get("outline"))
        for ch in raw_ol_chains:
            shifted = [(pt[0] + ox, pt[1] + oy) for pt in ch]
            if len(shifted) >= 2:
                ls = LineString(shifted)
                if ls.length > 1e-5:
                    ol_center_lines.append(ls)

    base_poly = None
    ref_child_poly = None
    if getattr(board, "child_polys", None):
        if valid_comp_pts:
            ref_child_poly = max(
                board.child_polys,
                key=lambda cp: sum(1 for pt in valid_comp_pts if cp.buffer(0.5).contains(pt)),
            )
        else:
            ref_child_poly = board.child_polys[0]

    # 円弧付き外形線から子基板ポリゴンを再構築（面付け時は ref_child_poly に一致する1枚を選択）
    if ol_center_lines:
        try:
            ol_faces = [f for f in polygonize(unary_union(ol_center_lines)) if not f.is_empty and f.area > 1.0]
        except Exception:
            ol_faces = []
        if ol_faces:
            if ref_child_poly is not None and not ref_child_poly.is_empty:
                base_poly = max(
                    ol_faces,
                    key=lambda f: f.intersection(ref_child_poly).area / max(f.union(ref_child_poly).area, 1e-6),
                )
            elif valid_comp_pts:
                base_poly = max(
                    ol_faces,
                    key=lambda f: (sum(1 for pt in valid_comp_pts if f.buffer(0.5).contains(pt)), f.area),
                )
            else:
                base_poly = max(ol_faces, key=lambda f: f.area)

    if base_poly is None or base_poly.is_empty:
        base_poly = ref_child_poly

    if (base_poly is None or base_poly.is_empty) and getattr(board, "outline_lines", None):
        faces = list(polygonize(unary_union(board.outline_lines)))
        if faces:
            base_poly = max(
                faces,
                key=lambda cp: (sum(1 for pt in valid_comp_pts if cp.buffer(0.5).contains(pt)), cp.area),
            )

    if base_poly is None or base_poly.is_empty:
        if not valid_comp_pts:
            raise ValueError("子基板外形および部品座標を特定できませんでした。")
        xs = [p.x for p in valid_comp_pts]
        ys = [p.y for p in valid_comp_pts]
        base_poly = box(min(xs) - 3.0, min(ys) - 3.0, max(xs) + 3.0, max(ys) + 3.0)

    if not base_poly.is_valid:
        base_poly = base_poly.buffer(0)

    slits_in_board = [
        s for s in (getattr(board, "slit_polys", None) or [])
        if s is not None and not s.is_empty and s.intersection(base_poly).area > 1e-4
    ]
    effective_board_poly = base_poly.difference(unary_union(slits_in_board)) if slits_in_board else base_poly
    if not effective_board_poly.is_valid:
        effective_board_poly = effective_board_poly.buffer(0)

    min_x, min_y, max_x, max_y = effective_board_poly.bounds
    width = max_x - min_x
    height = max_y - min_y

    # 基板外形線：円弧付きガーバー中心線を子基板領域でクリップして優先採用
    raw_board_outline_paths = []
    if ol_center_lines:
        clip_ol_zone = base_poly.buffer(0.15)
        ol_clipped = MultiLineString(ol_center_lines).intersection(clip_ol_zone)
        raw_board_outline_paths = iter_linestrings(ol_clipped)

    if not raw_board_outline_paths:
        raw_board_outline_paths = iter_linestrings(effective_board_poly.boundary)
        if getattr(board, "outline_lines", None):
            inner_zone = base_poly.buffer(-0.02)
            boundary_guard = effective_board_poly.boundary.buffer(0.01)
            if not inner_zone.is_empty:
                for ol_line in board.outline_lines:
                    if ol_line.intersects(inner_zone):
                        rem = ol_line.intersection(inner_zone).difference(boundary_guard)
                        raw_board_outline_paths.extend(iter_linestrings(rem))

    select_zone = base_poly.buffer(1.0)
    side_data = {
        "Top": {
            "comp_items": [],
            "mask_polys": [],
            "pad_polys": [],
            "ref_pad_map": {},
            "comp_silk_meta": [],
            "refdes_items": [],
        },
        "Bottom": {
            "comp_items": [],
            "mask_polys": [],
            "pad_polys": [],
            "ref_pad_map": {},
            "comp_silk_meta": [],
            "refdes_items": [],
        },
    }
    part_rows = []
    part_state_lookup = {}

    for ref, comp in comp_dict.items():
        fb = part_fb_map.get(ref, {})
        ptype = str(comp.get("PartType") or fb.get("parttype") or "")
        decal = str(comp.get("Decal") or fb.get("decal") or "")
        if ptype.upper() in tooling_types or decal.upper() in tooling_types:
            continue

        cx = float(comp.get("X", fb.get("x", 0.0)))
        cy = float(comp.get("Y", fb.get("y", 0.0)))
        if not select_zone.contains(Point(cx, cy)):
            continue

        ori = float(comp.get("Ori", fb.get("ori", 0.0)))
        layer_str = str(comp.get("Layer", "")).strip().lower()
        is_bottom = (layer_str == "bottom") or (not layer_str and fb.get("mirror", False))
        mounted_side = "Bottom" if is_bottom else "Top"
        opposite_side = "Top" if is_bottom else "Bottom"

        extra_m = misc_attr_map.get(ref)
        is_open, _ = is_unmounted_component(comp, extra_m)
        norm_attrs = extract_normalized_attributes(comp, extra_m)
        l1_local_prims = decal_l1_map.get(decal, [])
        d_pads = decal_pads_map.get(decal, {})

        mnt_local_pad = d_pads.get("mounted")
        opp_local_pad = d_pads.get("opposite")
        mnt_board_pad = Polygon()
        opp_board_pad = Polygon()

        if mnt_local_pad is not None and not mnt_local_pad.is_empty:
            mnt_board_pad = transform_local_geom(mnt_local_pad, is_bottom, ori, cx, cy)
            side_data[mounted_side]["pad_polys"].append(mnt_board_pad)
            side_data[mounted_side]["ref_pad_map"][ref] = mnt_board_pad
        if opp_local_pad is not None and not opp_local_pad.is_empty:
            opp_board_pad = transform_local_geom(opp_local_pad, is_bottom, ori, cx, cy)
            side_data[opposite_side]["pad_polys"].append(opp_board_pad)
            side_data[opposite_side]["ref_pad_map"][ref] = opp_board_pad

        local_x = round(cx - min_x, 3)
        local_y = round(cy - min_y, 3)
        disp_x = round(cx, 3)
        disp_y = round(cy, 3)
        norm_ori = round(ori % 360.0, 2)
        if abs(norm_ori - 360.0) < 1e-2:
            norm_ori = 0.0

        row_dict = {
            "RefDes": ref,
            "PART CODE": get_attr_value(norm_attrs, "PART CODE"),
            "PART NAME": get_attr_value(norm_attrs, "PART NAME"),
            "PART DESC": get_attr_value(norm_attrs, "PART DESC"),
            "Value": get_attr_value(norm_attrs, "Value"),
            "MAKER": get_attr_value(norm_attrs, "MAKER"),
            "SIZE": get_attr_value(norm_attrs, "SIZE"),
            "X": disp_x,
            "Y": disp_y,
            "Ori": norm_ori,
            "Layer": mounted_side,
            "REMARK": get_attr_value(norm_attrs, "REMARK"),
        }
        part_rows.append(row_dict)

        part_state_lookup[ref] = {
            "side": mounted_side,
            "is_open": is_open,
            "decal": decal,
            "x": local_x,
            "y": local_y,
            "disp_x": disp_x,
            "disp_y": disp_y,
            "ori": norm_ori,
            "attrs": norm_attrs,
            "row": row_dict,
        }

        transformed_prims = []
        for pr in l1_local_prims:
            if pr["type"] == "CIRCLE":
                tcx, tcy = transform_local_pt(pr["cx"], pr["cy"], is_bottom, ori, cx, cy)
                transformed_prims.append({"type": "CIRCLE", "cx": tcx, "cy": tcy, "r": pr["r"]})
            elif pr["type"] == "POLY":
                t_pts = [transform_local_pt(px_i, py_i, is_bottom, ori, cx, cy) for px_i, py_i in pr["pts"]]
                transformed_prims.append({"type": "POLY", "pts": t_pts, "closed": pr["closed"]})

        enclosed = build_component_enclosed_polygon(transformed_prims) if transformed_prims else Polygon()

        fp_parts = [g for g in (enclosed, mnt_board_pad) if g is not None and not g.is_empty]
        if not fp_parts:
            fp_parts = [Point(cx, cy).buffer(0.6)]
        footprint_poly = unary_union(fp_parts)

        for s_target, target_lvl in (("Top", 26), ("Bottom", 29)):
            lbl_boxes = []
            for lb in fb.get("silk_labels", []):
                if lb["level"] == target_lvl:
                    lbl_boxes.append(build_label_bbox_on_board(ref, lb, is_bottom, ori, cx, cy))
            if s_target == mounted_side or lbl_boxes:
                side_data[s_target]["comp_silk_meta"].append({
                    "ref": ref,
                    "footprint_poly": footprint_poly if s_target == mounted_side else opp_board_pad,
                    "label_boxes": lbl_boxes,
                })

        if is_open or not transformed_prims:
            continue

        side_data[mounted_side]["comp_items"].append({
            "ref": ref,
            "prims": transformed_prims,
        })
        if not enclosed.is_empty:
            side_data[mounted_side]["mask_polys"].append(enclosed)
        side_data[mounted_side]["refdes_items"].append({"ref": ref, "text": ref, "x": cx, "y": cy})

    views = {}
    side_configs = {
        "Top": (raw_files.get("top_silk"), False),
        "Bottom": (raw_files.get("bot_silk"), mirror_bottom),
    }

    for side_key, (silk_f, do_mirror_x) in side_configs.items():
        mpolys = side_data[side_key]["mask_polys"]
        trim_union = unary_union(mpolys) if mpolys else Polygon()
        if not trim_union.is_empty and not trim_union.is_valid:
            trim_union = trim_union.buffer(0)

        pad_paths = []
        raw_pads_list = side_data[side_key]["pad_polys"]
        if raw_pads_list:
            merged_pads = unary_union(raw_pads_list)
            if not merged_pads.is_valid:
                merged_pads = merged_pads.buffer(0)
            clipped_pads = merged_pads.intersection(effective_board_poly)
            if not clipped_pads.is_empty:
                pad_contour = clipped_pads.boundary
                if not trim_union.is_empty:
                    pad_contour = pad_contour.difference(trim_union.buffer(1e-4))
                if not pad_contour.is_empty:
                    pad_paths = iter_linestrings(pad_contour.simplify(0.0015, preserve_topology=True))

        silk_paths = extract_clipped_silk_centerlines(silk_f, ox, oy, effective_board_poly, trim_union)

        def _map_pt(x_val: float, y_val: float, _mir=do_mirror_x):
            nx = (max_x - x_val) if _mir else (x_val - min_x)
            ny = y_val - min_y
            return nx, ny

        def _map_paths(paths_list):
            return [[_map_pt(pt[0], pt[1]) for pt in path] for path in paths_list]

        def _map_poly(poly_obj):
            if poly_obj is None or poly_obj.is_empty:
                return Polygon()
            g = translate(poly_obj, xoff=-min_x, yoff=-min_y)
            if do_mirror_x:
                g = scale(g, xfact=-1.0, yfact=1.0, origin=(width / 2.0, 0.0))
            if not g.is_valid:
                g = g.buffer(0)
            return g

        mapped_comp_items = []
        for c_item in side_data[side_key]["comp_items"]:
            m_prims = []
            for pr in c_item["prims"]:
                if pr["type"] == "CIRCLE":
                    mcx, mcy = _map_pt(pr["cx"], pr["cy"])
                    m_prims.append({"type": "CIRCLE", "cx": mcx, "cy": mcy, "r": pr["r"]})
                elif pr["type"] == "POLY":
                    m_prims.append({
                        "type": "POLY",
                        "pts": [_map_pt(pt[0], pt[1]) for pt in pr["pts"]],
                    })
            mapped_comp_items.append({
                "ref": c_item["ref"],
                "prims": m_prims,
            })

        mapped_refdes = [
            {
                "ref": item["ref"],
                "text": item["text"],
                "x": _map_pt(item["x"], item["y"])[0],
                "y": _map_pt(item["x"], item["y"])[1],
            }
            for item in side_data[side_key]["refdes_items"]
        ]

        mapped_ref_pad_map = {
            r_k: _map_poly(p_g) for r_k, p_g in side_data[side_key]["ref_pad_map"].items()
        }

        mapped_silk_meta = []
        for sm in side_data[side_key]["comp_silk_meta"]:
            mapped_silk_meta.append({
                "ref": sm["ref"],
                "footprint_poly": _map_poly(sm["footprint_poly"]),
                "label_boxes": [_map_poly(lb) for lb in sm["label_boxes"]],
            })

        views[side_key] = {
            "mirrored": do_mirror_x,
            "board_outline": _map_paths(raw_board_outline_paths),
            "pads": _map_paths(pad_paths),
            "silk": _map_paths(silk_paths),
            "comp_items": mapped_comp_items,
            "refdes": mapped_refdes,
            "ref_pad_map": mapped_ref_pad_map,
            "comp_silk_meta": mapped_silk_meta,
        }

    return {
        "width": width,
        "height": height,
        "views": views,
        "part_rows": part_rows,
        "part_state_lookup": part_state_lookup,
    }


def build_assembly_drawing_bundle(
    hm,
    job_id: str,
    structured: dict,
    mirror_bottom: bool = True,
    include_refdes: bool = False,
    before_job_id: str = None,
) -> dict:
    """差分強調（青色 ACI=5）付き実装図バンドル（プレビュー用データ＋DXFバイト列＋部品リスト）を生成する"""
    after_data = extract_single_job_views(hm, job_id, structured_hint=structured, mirror_bottom=mirror_bottom)
    before_data = (
        extract_single_job_views(hm, before_job_id, structured_hint=None, mirror_bottom=mirror_bottom)
        if before_job_id else None
    )

    after_lookup = after_data["part_state_lookup"]
    before_lookup = before_data["part_state_lookup"] if before_data else {}

    updated_refs = set()
    diff_cells_by_ref = {}
    for row in after_data["part_rows"]:
        ref = row["RefDes"]
        if before_data is None:
            diff_cells_by_ref[ref] = set()
        else:
            is_upd, ch_cols = evaluate_component_changes(ref, after_lookup, before_lookup)
            diff_cells_by_ref[ref] = ch_cols
            if is_upd:
                updated_refs.add(ref)

    width = after_data["width"]
    height = after_data["height"]

    # 各面の図形を「変更なし（黒：ACI 7）」と「前回からの更新・追加（青：ACI 5）」に分離
    diff_views = {}
    for side_key in ("Top", "Bottom"):
        a_view = after_data["views"][side_key]
        b_view = before_data["views"][side_key] if before_data else None

        if b_view is None:
            ol_same, ol_diff = a_view["board_outline"], []
            pad_same, pad_diff = a_view["pads"], []
            silk_same, silk_diff = a_view["silk"], []
            comp_same = [pr for item in a_view["comp_items"] for pr in item["prims"]]
            comp_diff = []
            ref_same = list(a_view["refdes"])
            ref_diff = []
        else:
            ol_same, ol_diff = split_unchanged_and_updated_paths(
                a_view["board_outline"], b_view["board_outline"], tol=ASSY_DIFF_PATH_TOL_MM
            )

            # 1. 更新部品の「実装部品外形」を青色へ
            comp_same, comp_diff = [], []
            for item in a_view["comp_items"]:
                if item["ref"] in updated_refs:
                    comp_diff.extend(item["prims"])
                else:
                    comp_same.extend(item["prims"])

            # 2. 更新部品に関係する「部品パッド」のみを青色へ
            pad_same, pad_diff = list(a_view["pads"]), []
            upd_pad_polys = [
                a_view["ref_pad_map"][r]
                for r in updated_refs
                if r in a_view["ref_pad_map"] and not a_view["ref_pad_map"][r].is_empty
            ]
            if upd_pad_polys:
                upd_pad_zone = unary_union(upd_pad_polys).buffer(0.03)
                pad_same, pad_diff = promote_zone_segments_to_diff(pad_same, pad_diff, upd_pad_zone)

            # 3. 更新部品に関係する「シルク（RefDes文字・極性マーク・シルク枠）」のみを青色へ
            silk_same, silk_diff = list(a_view["silk"]), []
            upd_silk_zone = build_updated_silk_highlight_zone(
                silk_same, a_view["comp_silk_meta"], updated_refs
            )
            if not upd_silk_zone.is_empty:
                silk_same, silk_diff = promote_zone_segments_to_diff(silk_same, silk_diff, upd_silk_zone)

            # 4. ASC部品番号テキスト（REFDES層）も更新部品は青色へ
            ref_same, ref_diff = [], []
            for rd in a_view["refdes"]:
                if rd["ref"] in updated_refs:
                    ref_diff.append(rd)
                else:
                    ref_same.append(rd)

        diff_views[side_key] = {
            "mirrored": a_view["mirrored"],
            "board_outline_same": ol_same,
            "board_outline_diff": ol_diff,
            "pad_same": pad_same,
            "pad_diff": pad_diff,
            "silk_same": silk_same,
            "silk_diff": silk_diff,
            "comp_same": comp_same,
            "comp_diff": comp_diff,
            "refdes_same": ref_same,
            "refdes_diff": ref_diff,
        }

    # DXF バイト列の生成（変更なし: ACI=7 黒 / 更新箇所: ACI=5 青）
    has_diff = before_data is not None

    def _populate_dxf(builder: DxfR12Builder, v_dict: dict, x_shift: float = 0.0, title_label: str = ""):
        builder.add_layer("BOARD_OUTLINE", 7)
        builder.add_layer("PAD", 7)
        builder.add_layer("SILK", 7)
        builder.add_layer("COMP_OUTLINE", 7)
        if include_refdes:
            builder.add_layer("REFDES", 7)

        if has_diff:
            builder.add_layer("BOARD_OUTLINE_DIFF", 5)
            builder.add_layer("PAD_DIFF", 5)
            builder.add_layer("SILK_DIFF", 5)
            builder.add_layer("COMP_OUTLINE_DIFF", 5)
            if include_refdes:
                builder.add_layer("REFDES_DIFF", 5)

        if title_label:
            builder.add_layer("VIEW_LABEL", 7)
            builder.add_text("VIEW_LABEL", title_label, x_shift + width / 2.0, -3.5, height=2.2, aci_color=7)

        for path in v_dict["board_outline_same"]:
            builder.add_polyline_segments("BOARD_OUTLINE", [(x + x_shift, y) for x, y in path], aci_color=7)
        for path in v_dict["pad_same"]:
            builder.add_polyline_segments("PAD", [(x + x_shift, y) for x, y in path], aci_color=7)
        for path in v_dict["silk_same"]:
            builder.add_polyline_segments("SILK", [(x + x_shift, y) for x, y in path], aci_color=7)
        for pr in v_dict["comp_same"]:
            if pr["type"] == "CIRCLE":
                builder.add_circle("COMP_OUTLINE", pr["cx"] + x_shift, pr["cy"], pr["r"], aci_color=7)
            elif pr["type"] == "POLY":
                builder.add_polyline_segments("COMP_OUTLINE", [(x + x_shift, y) for x, y in pr["pts"]], aci_color=7)
        if include_refdes:
            for rd in v_dict["refdes_same"]:
                builder.add_text("REFDES", rd["text"], rd["x"] + x_shift, rd["y"], height=0.7, aci_color=7)

        for path in v_dict["board_outline_diff"]:
            builder.add_polyline_segments("BOARD_OUTLINE_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for path in v_dict["pad_diff"]:
            builder.add_polyline_segments("PAD_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for path in v_dict["silk_diff"]:
            builder.add_polyline_segments("SILK_DIFF", [(x + x_shift, y) for x, y in path], aci_color=5)
        for pr in v_dict["comp_diff"]:
            if pr["type"] == "CIRCLE":
                builder.add_circle("COMP_OUTLINE_DIFF", pr["cx"] + x_shift, pr["cy"], pr["r"], aci_color=5)
            elif pr["type"] == "POLY":
                builder.add_polyline_segments("COMP_OUTLINE_DIFF", [(x + x_shift, y) for x, y in pr["pts"]], aci_color=5)
        if include_refdes:
            for rd in v_dict["refdes_diff"]:
                builder.add_text("REFDES_DIFF", rd["text"], rd["x"] + x_shift, rd["y"], height=0.7, aci_color=5)

    dxf_top = DxfR12Builder()
    _populate_dxf(dxf_top, diff_views["Top"])

    dxf_bot = DxfR12Builder()
    _populate_dxf(dxf_bot, diff_views["Bottom"])

    gap_x = max(15.0, round(width * 0.25, 1))
    dxf_both = DxfR12Builder()
    _populate_dxf(dxf_both, diff_views["Top"], x_shift=0.0, title_label="TOP VIEW")
    bot_title = "BOTTOM VIEW (MIRRORED)" if mirror_bottom else "BOTTOM VIEW (THROUGH)"
    _populate_dxf(dxf_both, diff_views["Bottom"], x_shift=width + gap_x, title_label=bot_title)

    n_total = len(after_data["part_rows"])
    n_open = sum(1 for st_v in after_lookup.values() if st_v.get("is_open"))
    n_mounted = n_total - n_open

    return {
        "width": width,
        "height": height,
        "has_diff": has_diff,
        "updated_refs": updated_refs,
        "updated_comp_count": len(updated_refs),
        "n_mounted": n_mounted,
        "n_open": n_open,
        "views": diff_views,
        "part_rows": after_data["part_rows"],
        "diff_cells_by_ref": diff_cells_by_ref,
        "dxf_top_bytes": dxf_top.to_bytes(),
        "dxf_bot_bytes": dxf_bot.to_bytes(),
        "dxf_both_bytes": dxf_both.to_bytes(),
    }
