import os
import math
import tempfile
import builtins
import gerber
from collections import defaultdict
from shapely.geometry import LineString, Point, Polygon, MultiPolygon, box
from shapely.affinity import translate, rotate, scale
from shapely.ops import polygonize, unary_union
from data_model import BoardData

_original_open = builtins.open
def _patched_open(*args, **kwargs):
    if len(args) >= 2 and args[1] == 'rU':
        args_list = list(args)
        args_list[1] = 'r'
        args = tuple(args_list)
    if kwargs.get('mode') == 'rU':
        kwargs['mode'] = 'r'
    return _original_open(*args, **kwargs)
builtins.open = _patched_open

def _make_obround_poly(cx, cy, w, h):
    res = 32
    if abs(w - h) < 1e-5:
        return Point(cx, cy).buffer(w / 2.0, resolution=res)
    elif w > h:
        r = h / 2.0
        p1 = Point(cx - w/2.0 + r, cy)
        p2 = Point(cx + w/2.0 - r, cy)
        return p1.buffer(r, resolution=res).union(p2.buffer(r, resolution=res)).convex_hull
    else:
        r = w / 2.0
        p1 = Point(cx, cy - h/2.0 + r)
        p2 = Point(cx, cy + h/2.0 - r)
        return p1.buffer(r, resolution=res).union(p2.buffer(r, resolution=res)).convex_hull

def parse_gerber_to_polygons(gerber_file):
    if not gerber_file:
        return Polygon()

    raw_text = gerber_file.getvalue().decode('utf-8-sig', errors='ignore')
    safe_text = raw_text.encode('ascii', errors='ignore').decode('ascii')
    
    cleaned_lines = []
    for line in safe_text.splitlines():
        if line.startswith('%') and 'AutoRouted' in line:
            continue
        cleaned_lines.append(line)
    cleaned_data = '\n'.join(cleaned_lines)
    
    with tempfile.NamedTemporaryFile(delete=False, mode='w', encoding='ascii', suffix='.gbr') as tmp:
        tmp.write(cleaned_data)
        tmp_path = tmp.name

    try:
        cam = gerber.read(tmp_path)
        base_poly = Polygon()
        current_polarity = 'dark'
        current_layer_polys = []

        def flush_layer():
            nonlocal base_poly, current_layer_polys, current_polarity
            if not current_layer_polys: return
            valid_polys = [p for p in current_layer_polys if p.is_valid and not p.is_empty]
            if not valid_polys:
                current_layer_polys = []
                return
            layer_union = unary_union(valid_polys)
            if layer_union.is_valid and not layer_union.is_empty:
                if current_polarity == 'clear':
                    if not base_poly.is_empty:
                        base_poly = base_poly.difference(layer_union)
                else:
                    base_poly = base_poly.union(layer_union)
            current_layer_polys = []

        is_inch = (cam.units == 'inch')
        scale_val = 25.4 if is_inch else 1.0

        for p in cam.primitives:
            try:
                polarity = getattr(p, 'level_polarity', current_polarity)
                if polarity != current_polarity:
                    flush_layer()
                    current_polarity = polarity
                    
                p_type = type(p).__name__
                prim_poly = None
                
                if p_type == 'Line':
                    x1, y1 = p.start[0] * scale_val, p.start[1] * scale_val
                    x2, y2 = p.end[0] * scale_val, p.end[1] * scale_val
                    if hasattr(p, 'aperture') and hasattr(p.aperture, 'diameter'):
                        r = (p.aperture.diameter * scale_val) / 2.0
                        line_geom = LineString([(x1, y1), (x2, y2)])
                        prim_poly = line_geom.buffer(r, cap_style=1, resolution=32)
                        
                elif p_type == 'Arc':
                    cx, cy = p.center[0] * scale_val, p.center[1] * scale_val
                    sx, sy = p.start[0] * scale_val, p.start[1] * scale_val
                    ex, ey = p.end[0] * scale_val, p.end[1] * scale_val
                    start_angle = math.atan2(sy - cy, sx - cx)
                    end_angle = math.atan2(ey - cy, ex - cx)
                    r_arc = math.hypot(sx - cx, sy - cy)
                    if getattr(p, 'direction', '') == 'counterclockwise':
                        if end_angle <= start_angle: end_angle += 2 * math.pi
                    else:
                        if start_angle <= end_angle: start_angle += 2 * math.pi
                    sweep = end_angle - start_angle
                    steps = max(32, int(abs(math.degrees(sweep)) / 2))
                    pts = [(cx + r_arc * math.cos(start_angle + sweep * (i / steps)), 
                            cy + r_arc * math.sin(start_angle + sweep * (i / steps))) for i in range(steps + 1)]
                    if pts:
                        line_geom = LineString(pts)
                        if hasattr(p, 'aperture') and hasattr(p.aperture, 'diameter'):
                            r_ap = (p.aperture.diameter * scale_val) / 2.0
                            prim_poly = line_geom.buffer(r_ap, cap_style=1, resolution=32)
                
                elif p_type == 'Flash':
                    x, y = p.position[0] * scale_val, p.position[1] * scale_val
                    ap = p.aperture
                    ap_type = type(ap).__name__
                    
                    if 'Circle' in ap_type and hasattr(ap, 'diameter'):
                        d = ap.diameter * scale_val
                        outer = Point(x, y).buffer(d / 2.0, resolution=32)
                        if hasattr(ap, 'hole_diameter') and ap.hole_diameter > 0:
                            inner = Point(x, y).buffer((ap.hole_diameter * scale_val) / 2.0, resolution=32)
                            prim_poly = outer.difference(inner)
                        else:
                            prim_poly = outer
                            
                    elif 'Rectangle' in ap_type or 'Obround' in ap_type:
                        if hasattr(ap, 'width') and hasattr(ap, 'height'):
                            w, h = ap.width * scale_val, ap.height * scale_val
                            if 'Obround' in ap_type:
                                prim_poly = _make_obround_poly(cx=x, cy=y, w=w, h=h)
                            else:
                                poly = translate(box(-w/2.0, -h/2.0, w/2.0, h/2.0), xoff=x, yoff=y)
                                if hasattr(ap, 'hole_diameter') and ap.hole_diameter > 0:
                                    inner = Point(x, y).buffer((ap.hole_diameter * scale_val) / 2.0, resolution=32)
                                    prim_poly = poly.difference(inner)
                                else:
                                    prim_poly = poly
                                
                    elif 'Thermal' in ap_type:
                        out_d = getattr(ap, 'outer_diameter', getattr(ap, 'outer_dia', 0)) * scale_val
                        in_d = getattr(ap, 'inner_diameter', getattr(ap, 'inner_dia', 0)) * scale_val
                        gap = getattr(ap, 'gap', 0) * scale_val
                        if out_d > 0:
                            outer = Point(x, y).buffer(out_d / 2.0, resolution=32)
                            thermal = outer.difference(Point(x, y).buffer(in_d / 2.0, resolution=32)) if in_d > 0 else outer
                            if gap > 0:
                                cross1 = translate(box(-out_d, -gap/2.0, out_d, gap/2.0), xoff=x, yoff=y)
                                cross2 = translate(box(-gap/2.0, -out_d, gap/2.0, out_d), xoff=x, yoff=y)
                                thermal = thermal.difference(cross1).difference(cross2)
                            prim_poly = thermal

                    elif 'ApertureMacro' in ap_type or 'MacroAperture' in ap_type:
                        if hasattr(ap, 'primitives'):
                            macro_poly = Polygon()
                            for prim in ap.primitives:
                                p_type_prim = type(prim).__name__
                                p_poly = Polygon()
                                if p_type_prim == 'Circle':
                                    p_poly = Point(0, 0).buffer((prim.diameter * scale_val) / 2.0, resolution=32)
                                elif p_type_prim in ('Rectangle', 'CenterLine'):
                                    w, h = prim.width * scale_val, prim.height * scale_val
                                    p_poly = box(-w/2.0, -h/2.0, w/2.0, h/2.0)
                                    if hasattr(prim, 'rotation') and prim.rotation:
                                        p_poly = rotate(p_poly, prim.rotation, origin=(0,0), use_radians=False)
                                
                                if p_poly.is_empty: continue
                                exp = getattr(prim, 'exposure', 1)
                                if str(exp) in ('1', 'on', 'True'):
                                    macro_poly = macro_poly.union(p_poly) if not macro_poly.is_empty else p_poly
                                else:
                                    macro_poly = macro_poly.difference(p_poly)
                            if not macro_poly.is_empty:
                                prim_poly = translate(macro_poly, xoff=x, yoff=y)
                                
                elif p_type == 'Circle':
                    if hasattr(p, 'diameter'):
                        prim_poly = Point(p.position[0] * scale_val, p.position[1] * scale_val).buffer((p.diameter * scale_val) / 2.0, resolution=32)
                elif p_type == 'Obround':
                    x, y = p.position[0] * scale_val, p.position[1] * scale_val
                    w, h = p.width * scale_val, p.height * scale_val
                    prim_poly = _make_obround_poly(cx=x, cy=y, w=w, h=h)
                elif p_type == 'Rectangle':
                    x, y = p.position[0] * scale_val, p.position[1] * scale_val
                    w, h = p.width * scale_val, p.height * scale_val
                    prim_poly = translate(box(-w/2.0, -h/2.0, w/2.0, h/2.0), xoff=x, yoff=y)
                elif p_type == 'Region':
                    pts = [(pt[0] * scale_val, pt[1] * scale_val) for pt in getattr(p, 'points', [])]
                    if len(pts) >= 3:
                        prim_poly = Polygon(pts)

                if prim_poly and not prim_poly.is_empty:
                    current_layer_polys.append(prim_poly)
                    
            except Exception:
                continue
                
        flush_layer()
        return base_poly if not base_poly.is_empty else Polygon()

    except Exception:
        return Polygon()
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _extract_dimension_items_from_asc(lines, multiplier):
    in_lines_section = False
    items = []
    current_item = None

    for line in lines:
        stripped = line.strip()
        if stripped.startswith('*LINES*'):
            in_lines_section = True
            continue
        elif stripped.startswith('*') and not stripped.startswith('*REMARK*'):
            in_lines_section = False
            if current_item:
                items.append(current_item)
                current_item = None
            continue

        if not in_lines_section or stripped.startswith('*REMARK*') or not stripped:
            continue

        parts = stripped.split()
        if len(parts) >= 4 and parts[1] == 'LINES':
            if current_item:
                items.append(current_item)
            try:
                x = float(parts[2]) * multiplier
                y = float(parts[3]) * multiplier
                current_item = {'name': parts[0], 'x': x, 'y': y, 'lines': []}
            except ValueError:
                current_item = None
        elif current_item:
            current_item['lines'].append(stripped)

    if current_item:
        items.append(current_item)

    for item in items:
        item['full_text'] = " ".join(item['lines'])

    return items

def parse_asc(asc_content, board):
    if not asc_content:
        return
    board.asc_raw_text = asc_content
    lines = asc_content.splitlines()
    for line in lines[:10]:
        if line.startswith('!PADS'):
            upper_line = line.upper()
            if 'BASIC' in upper_line: board.multiplier = 1 / 1500000.0
            elif 'MILS' in upper_line: board.multiplier = 0.0254
            elif 'INCHES' in upper_line: board.multiplier = 25.4
            break

    def to_mm(val): return float(val) * board.multiplier
    def is_number(s):
        try: float(s); return True
        except ValueError: return False

    all_dims = _extract_dimension_items_from_asc(lines, board.multiplier)
    
    board.vcut_dimension_items = [
        item for item in all_dims
        if any(k in item['full_text'].upper() for k in ['VCUT', 'V-CUT', 'V CUT'])
        and not any(k in item['full_text'].upper() for k in ['TEST', 'PIN'])
    ]

    board.press_guide_dimension_items = [
        item for item in all_dims
        if any(k in item['full_text'].upper() for k in ['プレスガイド', 'MACHINING GUIDE HOLE', 'MACHINING GUIDE'])
    ]

    board.decal_pad_defs = {}
    in_decal = False
    current_decal = None
    current_pad_pin = None

    for line in lines:
        stripped = line.strip()
        if stripped.startswith('*PARTDECAL*'):
            in_decal = True
            continue
        elif stripped.startswith('*') and not stripped.startswith('*REMARK*'):
            first_word = stripped.split()[0]
            if first_word.endswith('*') and len(first_word) > 2:
                in_decal = False
                current_decal = None
                current_pad_pin = None

        if in_decal and stripped and not stripped.startswith('*REMARK*'):
            parts = stripped.split()
            if len(parts) >= 6 and parts[1] in ('M', 'I', 'U', 'MILS', 'INCH', 'INCHES'):
                current_decal = parts[0]
                board.decal_pad_defs[current_decal] = {
                    'terminals': [], 'mask_pads': {}, 'copper_pads': {}, 'is_smd': True, 'th_pins': set()
                }
                current_pad_pin = None
                
            elif current_decal:
                if parts[0] in ('OPEN', 'CLOSED', 'CIRCLE', 'COPCLS', 'COPCIR', 'KPTCLS', 'KPTCIR', 'VALUE', 'NONE', 'Regular', 'T') or parts[0].startswith('T'):
                    current_pad_pin = None

                if current_pad_pin is not None:
                    if parts[0] == '0' and len(parts) >= 2:
                        try:
                            if float(parts[1]) > 0:
                                board.decal_pad_defs[current_decal]['is_smd'] = False
                                board.decal_pad_defs[current_decal]['th_pins'].add(current_pad_pin)
                        except ValueError:
                            pass

                elif parts[0] == 'PAD' and len(parts) >= 2 and is_number(parts[1]):
                    current_pad_pin = int(parts[1])
                
                if stripped.startswith('T') and len(stripped) > 1 and stripped[1] in ' 0123456789-.':
                    t_parts = stripped[1:].strip().split()
                    if len(t_parts) >= 2 and is_number(t_parts[0]) and is_number(t_parts[1]):
                        tx = to_mm(t_parts[0])
                        ty = to_mm(t_parts[1])
                        if t_parts[-1].isdigit():
                            pin_num = int(t_parts[-1])
                        else:
                            pin_num = len(board.decal_pad_defs[current_decal]['terminals']) + 1
                        board.decal_pad_defs[current_decal]['terminals'].append({'tx': tx, 'ty': ty, 'pin': pin_num})

                elif parts[0] == 'PAD' and len(parts) >= 2 and is_number(parts[1]):
                    current_pad_pin = int(parts[1])

                elif current_pad_pin is not None and parts[0] in ('0', '1', '2', '3', '4', '21', '23', '24', '28', '-1', '-2'):
                    if len(parts) >= 2 and is_number(parts[1]):
                        size = to_mm(parts[1])
                        length = size
                        fin_ori = 0.0
                        shape_str = 'R'
                        if len(parts) >= 3 and not is_number(parts[2]):
                            shape_str = parts[2].upper()
                        if len(parts) >= 5 and is_number(parts[4]) and float(parts[4]) > 0:
                            length = to_mm(parts[4])
                        if len(parts) >= 4 and is_number(parts[3]):
                            fin_ori = float(parts[3])

                        cr_val = 0.0
                        if len(parts) >= 7 and is_number(parts[6]):
                            cr_val = float(parts[6])
                        elif len(parts) == 6 and is_number(parts[5]):
                            cr_val = float(parts[5])
                        elif len(parts) == 4 and is_number(parts[3]):
                            cr_val = float(parts[3])

                        if cr_val > 0 and shape_str in ('R', 'S', 'RF'):
                            shape_str = 'OF'
                        
                        if shape_str in ('RC', 'O'):
                            shape_str = 'OF'

                        pad_dict = {
                            'length': length, 'width': size,
                            'w': size, 'h': length, 'ori': fin_ori, 'shape': shape_str
                        }
                        
                        if parts[0] in ('23', '24', '28'):
                            board.decal_pad_defs[current_decal]['mask_pads'][current_pad_pin] = pad_dict
                        else:
                            existing = board.decal_pad_defs[current_decal]['copper_pads'].get(current_pad_pin)
                            if not existing or (existing['width'] <= 0 and size > 0):
                                board.decal_pad_defs[current_decal]['copper_pads'][current_pad_pin] = pad_dict

    in_ptype = in_part = in_text = False
    in_attr_block = False
    current_attr_ref = None

    target_attr_keys = {
        "MAKER": "MAKER",
        '"PART CODE"': "PART CODE",
        '"PART DESC"': "PART DESC",
        '"PART NAME"': "PART NAME",
        "REMARK": "REMARK",
        "SIZE": "SIZE",
        "VALUE": "Value"
    }

    current_part_data = None

    for i, line in enumerate(lines):
        line = line.strip()

        if line.startswith('PART ') and len(line.split()) >= 2 and not line.startswith('*PART'):
            current_attr_ref = line.split()[1]
            if '{' in line:
                in_attr_block = True
            continue
            
        if current_attr_ref and line == '{' and not in_attr_block:
            in_attr_block = True
            continue

        if current_attr_ref and in_attr_block:
            if line.startswith('}'):
                in_attr_block = False
                current_attr_ref = None
                continue
                
            upper_line = line.upper()
            for k_upper, k_display in target_attr_keys.items():
                if upper_line.startswith(k_upper):
                    val_str = line[len(k_upper):].strip()
                    if current_attr_ref not in board.components:
                        board.components[current_attr_ref] = {'HasSilk': False, 'Attributes': {}}
                    if 'Attributes' not in board.components[current_attr_ref]:
                        board.components[current_attr_ref]['Attributes'] = {}
                    board.components[current_attr_ref]['Attributes'][k_display] = val_str
                    break
            continue

        if line.startswith('*PARTTYPE*'): in_ptype = True; in_part = in_text = False; continue
        elif line.startswith('*PART*'): in_part = True; in_ptype = in_text = False; continue
        elif line.startswith('*TEXT*'): in_text = True; in_ptype = in_part = False; continue
        elif line.startswith('*') and not line.startswith('*REMARK*'):
            first_word = line.split()[0]
            if first_word.endswith('*') and len(first_word) > 2:
                in_ptype = in_part = in_text = False
                continue
        if line.startswith('*REMARK*') or not line: continue

        if in_ptype:
            parts = line.split()
            # 数字始まりのPartType(10X2_RL7816G, 3P-FILTER等)を弾かないよう、ピン定義行('.'を含む)のみ除外
            if len(parts) >= 2 and parts[0] not in ('G', 'S') and '.' not in parts[0]:
                board.parttype_decals[parts[0]] = parts[1].split(':')

        elif in_part:
            parts = line.split()
            # 'T' 始まりの部品 (TP1, TL4, TXD等) を弾かないよう 'T' を除外リストから削除し、座標・角度が数値かで判定
            if (len(parts) >= 5
                and not line.startswith(('VALUE', 'Regular', '<'))
                and is_number(parts[2]) and is_number(parts[3]) and is_number(parts[4])):
                ref_des = parts[0]
                ptype = parts[1]
                px = to_mm(parts[2])
                py = to_mm(parts[3])
                pori = float(parts[4]) % 360.0

                # PADS *PART* 仕様: parts[5]=GLUE(G/U), parts[6]=MIRROR(N=Top / M=Bottom), parts[7]=ALT
                if len(parts) >= 7 and parts[6] in ('N', 'M'):
                    is_top = (parts[6] != 'M')
                    alt_idx = int(parts[7]) if (len(parts) > 7 and parts[7].isdigit()) else 0
                else:
                    is_top = True
                    for p in parts[5:]:
                        if p == 'M': is_top = False; break
                        elif p == 'N': is_top = True; break
                    alt_idx = next((int(p) for p in parts[5:] if p.isdigit()), 0)

                decal_name = ptype.split('@')[-1] if '@' in ptype else ptype
                if decal_name in board.parttype_decals:
                    d_list = board.parttype_decals[decal_name]
                    decal_name = d_list[alt_idx] if alt_idx < len(d_list) else d_list[0]
                
                if ref_des not in board.components:
                    board.components[ref_des] = {}
                
                board.components[ref_des].update({
                    'RefDes': ref_des, 'PartType': ptype, 'Decal': decal_name,
                    'X': px, 'Y': py, 'Ori': pori,
                    'Layer': 'Top' if is_top else 'Bottom',
                    'HasSilk': board.components[ref_des].get('HasSilk', False)
                })

                current_part_data = {
                    'RefDes': ref_des, 'PartType': ptype, 'PartX': px, 'PartY': py,
                    'PartOri': pori, 'IsTop': is_top
                }

            elif line.startswith('VALUE') and current_part_data and i + 2 < len(lines) and 'Ref.Des.' in lines[i+2]:
                val_split = line.split()
                idx = next((j for j, val in enumerate(val_split) if val in ('N', 'M') and j >= 4), -1)
                if idx != -1:
                    text_layer = val_split[idx - 3]
                    part_is_top = current_part_data['IsTop']
                    
                    actual_layer = text_layer
                    if text_layer == '26': actual_layer = '26' if part_is_top else '29'
                    elif text_layer == '29': actual_layer = '29' if part_is_top else '26'

                    if actual_layer in ('26', '29'):
                        ref_key = current_part_data['RefDes']
                        if ref_key in board.components:
                            board.components[ref_key]['HasSilk'] = True

                        val_x, val_y = to_mm(val_split[idx - 6]), to_mm(val_split[idx - 5])
                        relative_ori = float(val_split[idx - 4])
                        height_val = to_mm(val_split[idx - 2])
                        line_width_val = to_mm(val_split[idx - 1])
                        hjust = val_split[idx + 1] if len(val_split) > idx + 1 else 'LEFT'
                        vjust = val_split[idx + 2] if len(val_split) > idx + 2 else 'DOWN'

                        ptype_up = current_part_data['PartType'].upper()
                        is_dip = ('DIP' in ptype_up) or ref_key.upper().startswith('BZ')
                        comp_is_bottom = not part_is_top
                        is_bottom_dip = comp_is_bottom and is_dip
                        invert_coords = comp_is_bottom and not is_dip

                        rel_ori = -relative_ori if invert_coords else relative_ori
                        abs_ori = (current_part_data['PartOri'] + rel_ori) % 360
                        rad = math.radians(current_part_data['PartOri'])

                        if invert_coords:
                            dx = -(val_x * math.cos(rad) - val_y * math.sin(rad))
                            dy =   val_x * math.sin(rad) + val_y * math.cos(rad)
                        else:
                            dx =  val_x * math.cos(rad) - val_y * math.sin(rad)
                            dy =  val_x * math.sin(rad) + val_y * math.cos(rad)

                        abs_x = current_part_data['PartX'] + dx
                        abs_y = current_part_data['PartY'] + dy

                        board.silk_texts.append({
                            'Type': 'RefDes', 'TextStr': ref_key, 'Layer': actual_layer,
                            'X': round(abs_x, 3), 'Y': round(abs_y, 3), 'Ori': abs_ori,
                            'Height': height_val, 'LineWidth': line_width_val,
                            'HJust': hjust, 'VJust': vjust,
                            'IsMirrored': (actual_layer == '29') and not is_dip,
                            'IsBottomDIP': is_bottom_dip
                        })

        elif in_text:
            parts = line.split()
            if len(parts) >= 9 and parts[0].replace('.','',1).replace('-','',1).isdigit():
                try:
                    text_layer = parts[3]
                    tx = to_mm(parts[0])
                    ty = to_mm(parts[1])
                    t_ori = float(parts[2]) % 360

                    text_str = lines[i+2].strip() if i + 2 < len(lines) and not lines[i+2].startswith('*') else "Text"

                    if text_layer in ('26', '29'):
                        board.silk_texts.append({
                            'Type': 'FreeText', 'TextStr': text_str, 'Layer': text_layer,
                            'X': round(tx, 3), 'Y': round(ty, 3),
                            'Ori': t_ori,
                            'Height': to_mm(parts[4]),
                            'LineWidth': to_mm(parts[5]),
                            'HJust': parts[7] if len(parts) > 7 else 'LEFT',
                            'VJust': parts[8] if len(parts) > 8 else 'DOWN',
                            'IsMirrored': (parts[6] == 'M') if len(parts) > 6 else False,
                            'IsBottomDIP': False
                        })
                except ValueError:
                    pass

    unplaced_keys = [k for k, v in board.components.items() if 'X' not in v]
    for k in unplaced_keys:
        del board.components[k]

def _filter_external_vcut_annotations(outline_lines, gap_tol=0.15):
    """
    外形ガーバーの線分群から、基板シート外側に描かれた Vカット指示線・
    "V" / "V-CUT" 等の注記テキスト線分を自動判定して除外する。
    ※0.1mm以下の微小隙間(ルール10検出対象)がある外形線は残す。
    """
    if not outline_lines:
        return []

    pt_counts = defaultdict(int)
    seg_endpoints = []
    for idx, ln in enumerate(outline_lines):
        coords = list(ln.coords)
        if len(coords) < 2:
            continue
        p0 = (round(coords[0][0], 3), round(coords[0][1], 3))
        p1 = (round(coords[-1][0], 3), round(coords[-1][1], 3))
        pt_counts[p0] += 1
        pt_counts[p1] += 1
        seg_endpoints.append((coords[0], coords[-1], p0, p1, idx))

    open_eps = []
    for c0, c1, k0, k1, idx in seg_endpoints:
        if pt_counts[k0] == 1:
            open_eps.append((c0[0], c0[1], idx))
        if pt_counts[k1] == 1:
            open_eps.append((c1[0], c1[1], idx))

    bridge_lines = []
    for i in range(len(open_eps)):
        x1, y1, idx1 = open_eps[i]
        for j in range(i + 1, len(open_eps)):
            x2, y2, idx2 = open_eps[j]
            if idx1 == idx2:
                continue
            if abs(x1 - x2) <= gap_tol and abs(y1 - y2) <= gap_tol:
                d = math.hypot(x1 - x2, y1 - y2)
                if 1e-5 < d <= gap_tol:
                    bridge_lines.append(LineString([(x1, y1), (x2, y2)]))

    noded = unary_union(outline_lines + bridge_lines)
    closed_polys = [p for p in polygonize(noded) if not p.is_empty and p.area > 0.05]
    if not closed_polys:
        return list(outline_lines)

    buffered_union = unary_union([p.buffer(0.5) for p in closed_polys])
    comp_polys = (
        [buffered_union]
        if buffered_union.geom_type == "Polygon"
        else list(buffered_union.geoms)
    )
    max_comp_area = max(g.area for g in comp_polys)
    valid_sheet_comps = [
        g for g in comp_polys if g.area >= max(10.0, max_comp_area * 0.05)
    ]
    sheet_mask = unary_union(valid_sheet_comps)

    board_polys = [p for p in closed_polys if p.intersects(sheet_mask)]
    if not board_polys:
        return list(outline_lines)

    sheet_zone = unary_union(board_polys).buffer(0.05)

    kept_lines = []
    for ln in outline_lines:
        total_len = ln.length
        if total_len < 1e-6:
            continue
        inside_geom = ln.intersection(sheet_zone)
        inside_len = inside_geom.length if not inside_geom.is_empty else 0.0

        if inside_len >= total_len - 1e-3:
            kept_lines.append(ln)
        elif inside_len > 0.5:
            if inside_geom.geom_type == "LineString":
                kept_lines.append(inside_geom)
            elif hasattr(inside_geom, "geoms"):
                for g in inside_geom.geoms:
                    if g.geom_type == "LineString" and g.length > 0.1:
                        kept_lines.append(g)

    return kept_lines if kept_lines else list(outline_lines)


def _sample_outline_arc_primitive(p, scale_val):
    """
    gerber の Arc プリミティブを円弧ポリラインと (cx, cy, r) へ変換する。
    - フルサークル (start == end) は丸穴/基準穴のため (None, (cx, cy, r)) を返し、外形線には含めない。
    - 開いた円弧 (コーナーR・切り欠き等) は5度刻みでサンプリングした LineString を返す。
    """
    cx, cy = p.center[0] * scale_val, p.center[1] * scale_val
    sx, sy = p.start[0] * scale_val, p.start[1] * scale_val
    ex, ey = p.end[0] * scale_val, p.end[1] * scale_val
    r_arc = math.hypot(sx - cx, sy - cy)
    if r_arc < 1e-6 and hasattr(p, 'radius'):
        r_arc = p.radius * scale_val

    circle_info = (cx, cy, r_arc) if r_arc > 1e-5 else None

    if math.hypot(ex - sx, ey - sy) < 1e-4:
        return None, circle_info

    start_angle = math.atan2(sy - cy, sx - cx)
    end_angle = math.atan2(ey - cy, ex - cx)
    if getattr(p, 'direction', '') == 'counterclockwise':
        if end_angle <= start_angle:
            end_angle += 2.0 * math.pi
    else:
        if start_angle <= end_angle:
            start_angle += 2.0 * math.pi

    sweep = end_angle - start_angle
    steps = max(8, int(math.ceil(abs(math.degrees(sweep)) / 5.0)))
    pts = [
        (
            cx + r_arc * math.cos(start_angle + sweep * (i / steps)),
            cy + r_arc * math.sin(start_angle + sweep * (i / steps)),
        )
        for i in range(steps + 1)
    ]
    pts[0] = (sx, sy)
    pts[-1] = (ex, ey)
    return LineString(pts), circle_info


def parse_outline(ol_file, board, expected_vcut_v, expected_vcut_h):
    raw_text = ol_file.getvalue().decode('utf-8-sig', errors='ignore')
    safe_text = raw_text.encode('ascii', errors='ignore').decode('ascii')

    with tempfile.NamedTemporaryFile(delete=False, mode='w', encoding='ascii', suffix='.gbr') as tmp:
        tmp.write(safe_text)
        tmp_path = tmp.name

    try:
        cam = gerber.read(tmp_path)
        scale_val = 25.4 if cam.units == 'inch' else 1.0
        raw_lines, circles = [], []

        for p in cam.primitives:
            p_type = type(p).__name__
            if p_type == 'Line':
                x1, y1 = p.start[0] * scale_val, p.start[1] * scale_val
                x2, y2 = p.end[0] * scale_val, p.end[1] * scale_val
                if math.hypot(x2 - x1, y2 - y1) > 1e-5:
                    raw_lines.append(LineString([(x1, y1), (x2, y2)]))
            elif p_type == 'Arc' and hasattr(p, 'center'):
                arc_line, c_info = _sample_outline_arc_primitive(p, scale_val)
                if arc_line is not None:
                    raw_lines.append(arc_line)
                if c_info is not None:
                    circles.append(c_info)
            elif p_type == 'Circle' and hasattr(p, 'diameter') and hasattr(p, 'position'):
                r = (p.diameter / 2.0) * scale_val
                cx, cy = p.position[0] * scale_val, p.position[1] * scale_val
                circles.append((cx, cy, r))

        if not raw_lines:
            return

        # シート外側のVカット指示線・"V" / "V-CUT" 注記テキスト線分を除外
        lines = _filter_external_vcut_annotations(raw_lines)
        if not lines:
            return

        all_bounds = [ln.bounds for ln in lines]
        raw_min_x = min(b[0] for b in all_bounds)
        raw_min_y = min(b[1] for b in all_bounds)
        raw_max_x = max(b[2] for b in all_bounds)
        raw_max_y = max(b[3] for b in all_bounds)

        board.width = raw_max_x - raw_min_x
        board.height = raw_max_y - raw_min_y

        board.outline_lines = [translate(line, xoff=board.offset_x, yoff=board.offset_y) for line in lines]
        board.circles = [(cx + board.offset_x, cy + board.offset_y, r) for cx, cy, r in circles]
        board.min_x = raw_min_x + board.offset_x
        board.max_x = raw_max_x + board.offset_x
        board.min_y = raw_min_y + board.offset_y
        board.max_y = raw_max_y + board.offset_y

        # 1. 垂直線・水平線を「座標」と「長さ」のペアで収集（直線セグメント対象）
        vert_segs = []   # [(x, length), ...]
        horiz_segs = []  # [(y, length), ...]
        for line in board.outline_lines:
            coords = list(line.coords)
            if len(coords) != 2:
                continue
            x1, y1 = coords[0]
            x2, y2 = coords[1]
            length = math.hypot(x2 - x1, y2 - y1)
            if length > 0.5:
                if abs(x1 - x2) < 0.05:
                    vert_segs.append(((x1 + x2) / 2.0, length))
                elif abs(y1 - y2) < 0.05:
                    horiz_segs.append(((y1 + y2) / 2.0, length))

        # 2. 近接座標(0.1mm以内)をクラスタリングし、同一直線上の合計長さを集計
        def _cluster_lines(segs, min_bound, max_bound, margin=5.0, tol=0.1):
            inner = [(pos, ln) for pos, ln in segs if (min_bound + margin) < pos < (max_bound - margin)]
            inner.sort(key=lambda item: item[0])
            clusters = []
            for pos, ln in inner:
                if clusters and abs(pos - clusters[-1]['pos']) <= tol:
                    c = clusters[-1]
                    c['items'].append((pos, ln))
                    c['total_len'] += ln
                    c['pos'] = sum(p * l for p, l in c['items']) / c['total_len']
                else:
                    clusters.append({'pos': pos, 'total_len': ln, 'items': [(pos, ln)]})
            return clusters

        def _finalize_cuts(found_list, clusters, expected_cnt):
            if expected_cnt <= 0:
                return []
            result = list(found_list)
            if len(result) < expected_cnt:
                ranked = sorted(clusters, key=lambda c: c['total_len'], reverse=True)
                for c in ranked:
                    if len(result) >= expected_cnt:
                        break
                    if not any(abs(c['pos'] - existing) <= 0.5 for existing in result):
                        result.append(round(c['pos'], 4))
            return sorted(result[:expected_cnt])

        v_clusters = _cluster_lines(vert_segs, board.min_x, board.max_x)
        h_clusters = _cluster_lines(horiz_segs, board.min_y, board.max_y)

        # 3. 寸法線 (vcut_dimension_items) からの優先抽出
        v_cuts_found = []
        h_cuts_found = []

        if hasattr(board, 'vcut_dimension_items') and board.vcut_dimension_items:
            for item in board.vcut_dimension_items:
                ix, iy = item['x'], item['y']
                near_v = [c for c in v_clusters if abs(c['pos'] - ix) <= 1.5]
                near_h = [c for c in h_clusters if abs(c['pos'] - iy) <= 1.5]

                is_inner_x = (board.min_x + 5.0 < ix < board.max_x - 5.0)
                is_inner_y = (board.min_y + 5.0 < iy < board.max_y - 5.0)

                if near_v and (not near_h or (is_inner_x and not is_inner_y)):
                    best_c = min(near_v, key=lambda c: abs(c['pos'] - ix))
                    if not any(abs(best_c['pos'] - vx) <= 0.1 for vx in v_cuts_found):
                        v_cuts_found.append(round(best_c['pos'], 4))
                elif near_h and (not near_v or (is_inner_y and not is_inner_x)):
                    best_c = min(near_h, key=lambda c: abs(c['pos'] - iy))
                    if not any(abs(best_c['pos'] - hy) <= 0.1 for hy in h_cuts_found):
                        h_cuts_found.append(round(best_c['pos'], 4))
                elif is_inner_x and not is_inner_y:
                    if not any(abs(ix - vx) <= 0.1 for vx in v_cuts_found):
                        v_cuts_found.append(round(ix, 4))
                elif is_inner_y and not is_inner_x:
                    if not any(abs(iy - hy) <= 0.1 for hy in h_cuts_found):
                        h_cuts_found.append(round(iy, 4))

        board.v_cuts = _finalize_cuts(v_cuts_found, v_clusters, expected_vcut_v)
        board.h_cuts = _finalize_cuts(h_cuts_found, h_clusters, expected_vcut_h)

        # 4. 子基板・捨て基板・スリットのポリゴン抽出
        expected_total_children = board.panels_x * board.panels_y

        def find_candidates(poly_list):
            for tolerance in [0.01, 0.05]:
                clusters = []
                for poly in poly_list:
                    matched = False
                    for c in clusters:
                        if abs(c['mean'] - poly.area) / c['mean'] < tolerance:
                            c['polys'].append(poly)
                            c['mean'] = sum(p.area for p in c['polys']) / len(c['polys'])
                            matched = True
                            break
                    if not matched:
                        clusters.append({'mean': poly.area, 'polys': [poly]})

                candidates = [c for c in clusters if len(c['polys']) == expected_total_children]
                if candidates:
                    return candidates
            return []

        merged_lines_no_cuts = unary_union(board.outline_lines)
        valid_polys = [p for p in polygonize(merged_lines_no_cuts) if p.area > 0.5]
        candidates = find_candidates(valid_polys)

        merged_lines_final = merged_lines_no_cuts

        if not candidates:
            cut_lines = [LineString([(vx, board.min_y - 2), (vx, board.max_y + 2)]) for vx in board.v_cuts] + \
                        [LineString([(board.min_x - 2, hy), (board.max_x + 2, hy)]) for hy in board.h_cuts]
            merged_lines_final = unary_union(board.outline_lines + cut_lines)
            valid_polys = [p for p in polygonize(merged_lines_final) if p.area > 0.5]
            candidates = find_candidates(valid_polys)

        board.interpolated_polys = []

        if not candidates:
            healed_area = merged_lines_final.buffer(0.05, join_style=2).buffer(-0.05, join_style=2)

            diff_area = healed_area.difference(merged_lines_final.buffer(0.01))
            if not diff_area.is_empty:
                if diff_area.geom_type == 'Polygon':
                    board.interpolated_polys = [diff_area]
                elif hasattr(diff_area, 'geoms'):
                    board.interpolated_polys = list(diff_area.geoms)

            if healed_area.geom_type in ('Polygon', 'MultiPolygon'):
                valid_polys = [p for p in polygonize(healed_area.boundary) if p.area > 0.5]
                candidates = find_candidates(valid_polys)

        if candidates:
            child_cluster = max(candidates, key=lambda c: c['mean'])
            board.child_polys = child_cluster['polys']

            waste_polys_raw, slit_polys_raw = [], []
            for p in valid_polys:
                if p in board.child_polys:
                    continue
                px1, py1, px2, py2 = p.bounds
                if px1 <= board.min_x + 0.5 or px2 >= board.max_x - 0.5 or py1 <= board.min_y + 0.5 or py2 >= board.max_y - 0.5:
                    waste_polys_raw.append(p)
                else:
                    slit_polys_raw.append(p)

            if slit_polys_raw:
                merged_slit = unary_union(slit_polys_raw)
                board.slit_polys = [merged_slit] if merged_slit.geom_type == 'Polygon' else list(merged_slit.geoms)
            if waste_polys_raw:
                merged_waste = unary_union(waste_polys_raw)
                board.waste_polys = [merged_waste] if merged_waste.geom_type == 'Polygon' else list(merged_waste.geoms)

            centers, rel_centroids = [], []
            for cp in board.child_polys:
                px1, py1, px2, py2 = cp.bounds
                cx, cy = (px1 + px2) / 2.0, (py1 + py2) / 2.0
                centers.append((cx, cy))
                rel_centroids.append((cp.centroid.x - cx, cp.centroid.y - cy))
            board.child_centers = centers
            board.child_rel_centroids = rel_centroids

            # 5. 子基板・捨て基板が抽出できた場合、共有エッジからVカットを再確定
            if len(v_cuts_found) < expected_vcut_v or len(h_cuts_found) < expected_vcut_h:
                shared_v_segs = []
                shared_h_segs = []

                def _collect_shared_edges(geom):
                    if geom.is_empty:
                        return
                    if geom.geom_type == 'LineString':
                        coords = list(geom.coords)
                        for k in range(len(coords) - 1):
                            x1, y1 = coords[k]
                            x2, y2 = coords[k + 1]
                            ln = math.hypot(x2 - x1, y2 - y1)
                            if ln > 0.5:
                                if abs(x1 - x2) < 0.05:
                                    shared_v_segs.append(((x1 + x2) / 2.0, ln))
                                elif abs(y1 - y2) < 0.05:
                                    shared_h_segs.append(((y1 + y2) / 2.0, ln))
                    elif hasattr(geom, 'geoms'):
                        for g in geom.geoms:
                            _collect_shared_edges(g)

                for i in range(len(board.child_polys)):
                    for j in range(i + 1, len(board.child_polys)):
                        inter = board.child_polys[i].boundary.intersection(board.child_polys[j].boundary)
                        _collect_shared_edges(inter)

                for cp in board.child_polys:
                    for wp in board.waste_polys:
                        inter = cp.boundary.intersection(wp.boundary)
                        _collect_shared_edges(inter)

                shared_v_clusters = _cluster_lines(shared_v_segs, board.min_x, board.max_x)
                shared_h_clusters = _cluster_lines(shared_h_segs, board.min_y, board.max_y)

                if len(v_cuts_found) < expected_vcut_v and shared_v_clusters:
                    board.v_cuts = _finalize_cuts(v_cuts_found, shared_v_clusters, expected_vcut_v)
                if len(h_cuts_found) < expected_vcut_h and shared_h_clusters:
                    board.h_cuts = _finalize_cuts(h_cuts_found, shared_h_clusters, expected_vcut_h)

    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

def build_board_data(asc_file, outline_file, offset_x, offset_y, panels_x, panels_y, vcut_v, vcut_h, factory="秋田",
                     top_silk_file=None, top_mask_file=None, bot_silk_file=None, bot_mask_file=None,
                     top_pattern_file=None, bot_pattern_file=None, top_mm_file=None, bot_mm_file=None):
    board = BoardData()
    board.offset_x = offset_x
    board.offset_y = offset_y
    board.panels_x = panels_x
    board.panels_y = panels_y
    board.factory = factory

    board.top_silk_file = top_silk_file
    board.top_mask_file = top_mask_file
    board.bot_silk_file = bot_silk_file
    board.bot_mask_file = bot_mask_file
    board.top_pattern_file = top_pattern_file
    board.bot_pattern_file = bot_pattern_file
    board.top_mm_file = top_mm_file
    board.bot_mm_file = bot_mm_file

    if asc_file:
        asc_content = asc_file.getvalue().decode('cp932', errors='replace')
        parse_asc(asc_content, board)
        
    if outline_file:
        parse_outline(outline_file, board, vcut_v, vcut_h)
        
    return board