import os
import re
import json
import math
import tempfile
import builtins
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

# Python 3.11+ 向けの gerber ライブラリ互換パッチ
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

import gerber
from shapely.geometry import LineString, Polygon, MultiPolygon
from shapely.ops import unary_union, polygonize
from shapely.affinity import rotate, scale
from shapely.strtree import STRtree


_TEMPLATE_CACHE = None


def _extract_vector_features(polylines, ref_h):
    """
    画像だけでは紛らわしい文字 (U/0, D/C, N/M) を100%見分けるためのベクター幾何特徴
    - has_loop: 閉じたループ（穴）があるか
    - diag_count: 文字高さに対して明確な斜め線の本数
    """
    lines = []
    diag_count = 0
    for pl in polylines:
        for i in range(len(pl) - 1):
            x1, y1 = pl[i]
            x2, y2 = pl[i + 1]
            dx, dy = abs(x2 - x1), abs(y2 - y1)
            length = math.hypot(dx, dy)
            if length > 1e-4:
                lines.append(LineString([(x1, y1), (x2, y2)]))
            if length >= ref_h * 0.45 and dx >= ref_h * 0.12 and dy >= ref_h * 0.35:
                diag_count += 1

    has_loop = False
    if len(lines) >= 3:
        merged = unary_union(lines)
        polys = list(polygonize(merged))
        if any(p.area >= (ref_h * ref_h) * 0.025 for p in polys):
            has_loop = True

    return has_loop, diag_count


def _rasterize_strokes_to_vec(polylines, size=28, ref_h=1.0):
    """アスペクト比を維持したまま基準高さ(ref_h)で描画し、ZNCC正規化ベクトルを返す"""
    xs = [pt[0] for pl in polylines for pt in pl]
    ys = [pt[1] for pl in polylines for pt in pl]
    if not xs:
        return np.zeros(size * size, dtype=np.float32)

    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    w, h = max_x - min_x, max_y - min_y

    pad = 3
    usable = size - pad * 2
    scale_base = max(ref_h, h, w, 1e-5)
    sc = usable / scale_base

    ox = (size - w * sc) / 2.0
    oy = (size - h * sc) / 2.0

    img = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(img)

    for pl in polylines:
        pts = [((x - min_x) * sc + ox, size - ((y - min_y) * sc + oy)) for x, y in pl]
        if len(pts) >= 2:
            draw.line(pts, fill=255, width=2)

    img = img.filter(ImageFilter.GaussianBlur(radius=0.6))
    vec = np.asarray(img, dtype=np.float32).ravel()

    vec = vec - vec.mean()
    norm = np.linalg.norm(vec)
    return vec / norm if norm > 1e-6 else vec


def _resolve_template_path(json_path=None):
    """ルート直下・rules/配下のどちらから呼ばれてもテンプレートJSONを自動検出する"""
    if json_path and os.path.exists(json_path):
        return json_path

    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    candidates = [
        os.path.join(here, "pads_font_template.json"),
        os.path.join(parent, "pads_font_template.json"),
        os.path.join(os.getcwd(), "pads_font_template.json"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(
        "pads_font_template.json が見つかりません。プロジェクトルートまたは silk_recognizer.py と同じフォルダに配置してください。"
    )


def _get_template_data(size=28, json_path=None):
    """pads_font_template.json を一度だけ読み込んでメモリキャッシュする"""
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is not None:
        return _TEMPLATE_CACHE

    resolved_path = _resolve_template_path(json_path)
    with open(resolved_path, "r", encoding="utf-8") as f:
        font_def = json.load(f)

    # 'Q'の下ヒゲに引っ張られないよう、標準文字('0')の実際の高さを基準にする
    zero_ys = [pt[1] for pl in font_def['0'] for pt in pl]
    tpl_std_h = max(zero_ys) - min(zero_ys)

    labels = [ch for ch in font_def.keys() if ch != '_']
    vecs = []
    feats = []
    for ch in labels:
        vecs.append(_rasterize_strokes_to_vec(font_def[ch], size=size, ref_h=tpl_std_h))
        feats.append(_extract_vector_features(font_def[ch], ref_h=tpl_std_h))

    _TEMPLATE_CACHE = (labels, np.vstack(vecs), feats, size)
    return _TEMPLATE_CACHE


def _read_gerber_bytes(gerber_file):
    if hasattr(gerber_file, "getvalue"):
        return gerber_file.getvalue()
    if hasattr(gerber_file, "seek"):
        gerber_file.seek(0)
    return gerber_file.read()


def _extract_raw_clusters(gerber_file, offset_x=0.0, offset_y=0.0):
    """ガーバーデータからシルク文字候補のクラスタ群を高速に切り出す（STRtree使用）"""
    if not gerber_file:
        return []

    raw_bytes = _read_gerber_bytes(gerber_file)
    raw_text = raw_bytes.decode('utf-8-sig', errors='ignore')
    safe_text = raw_text.encode('ascii', errors='ignore').decode('ascii')

    cleaned_lines = [
        line for line in safe_text.splitlines()
        if not (line.startswith('%') and 'AutoRouted' in line)
    ]
    cleaned_data = '\n'.join(cleaned_lines)

    with tempfile.NamedTemporaryFile(delete=False, mode='w', encoding='ascii', suffix='.gbr') as tmp:
        tmp.write(cleaned_data)
        tmp_path = tmp.name

    try:
        cam = gerber.read(tmp_path)
        scale_val = 25.4 if cam.units == 'inch' else 1.0

        all_lines = []
        for idx, p in enumerate(cam.primitives):
            if type(p).__name__ != 'Line':
                continue
            if not (hasattr(p, 'aperture') and hasattr(p.aperture, 'diameter')):
                continue
            lw = p.aperture.diameter * scale_val
            if not (0.05 <= lw <= 0.35):
                continue
            x1 = p.start[0] * scale_val + offset_x
            y1 = p.start[1] * scale_val + offset_y
            x2 = p.end[0] * scale_val + offset_x
            y2 = p.end[1] * scale_val + offset_y
            length = math.hypot(x2 - x1, y2 - y1)
            if length >= 0.01:
                all_lines.append({
                    'idx': idx,
                    'geom': LineString([(x1, y1), (x2, y2)]),
                    'length': length,
                    'lw': lw
                })

        if not all_lines:
            return []

        # 1. 部品外形枠（大きな閉じた四角形）をSTRtreeで高速除外
        merged_all = unary_union([item['geom'] for item in all_lines])
        frame_buffers = []
        for poly in polygonize(merged_all):
            if poly.area >= 1.5:
                mrr = poly.minimum_rotated_rectangle
                if mrr.area > 0 and (poly.area / mrr.area) >= 0.9:
                    coords = list(mrr.exterior.coords)
                    d1 = math.hypot(coords[0][0] - coords[1][0], coords[0][1] - coords[1][1])
                    d2 = math.hypot(coords[1][0] - coords[2][0], coords[1][1] - coords[2][1])
                    if min(d1, d2) >= 1.0:
                        frame_buffers.append(poly.exterior.buffer(0.03))

        frame_tree = STRtree(frame_buffers) if frame_buffers else None

        candidate_lines = []
        for item in all_lines:
            if item['length'] > 2.5:
                continue
            if frame_tree is not None:
                hit_idxs = frame_tree.query(item['geom'], predicate='within')
                if len(hit_idxs) > 0:
                    continue
            candidate_lines.append(item)

        if not candidate_lines:
            return []

        # 2. 出力順＋近接距離で仮の1文字にまとめる
        chars = []
        cur_lines = [candidate_lines[0]]
        cur_geom = candidate_lines[0]['geom']
        for item in candidate_lines[1:]:
            if abs(item['lw'] - cur_lines[-1]['lw']) < 0.02 and cur_geom.distance(item['geom']) <= 0.18:
                cur_lines.append(item)
                cur_geom = cur_geom.union(item['geom'])
            else:
                chars.append({'lines': cur_lines, 'geom': cur_geom, 'bounds': cur_geom.bounds, 'lw': cur_lines[0]['lw']})
                cur_lines = [item]
                cur_geom = item['geom']
        if cur_lines:
            chars.append({'lines': cur_lines, 'geom': cur_geom, 'bounds': cur_geom.bounds, 'lw': cur_lines[0]['lw']})

        # 3. 同じ行に並ぶ文字同士を単語クラスタに結合
        def is_underscore_like(ch, horizontal=True):
            minx, miny, maxx, maxy = ch['bounds']
            w, h = maxx - minx, maxy - miny
            if len(ch['lines']) != 1:
                return False
            return (h < 0.05 and 0.2 <= w <= 1.5) if horizontal else (w < 0.05 and 0.2 <= h <= 1.5)

        def can_merge_chars(word_chars, next_char):
            prev = word_chars[-1]
            if abs(prev['lw'] - next_char['lw']) >= 0.02:
                return False
            normal_chars = [c for c in word_chars if not (is_underscore_like(c, True) or is_underscore_like(c, False))]
            ref_chars = normal_chars if normal_chars else word_chars

            w_minx = min(c['bounds'][0] for c in ref_chars)
            w_miny = min(c['bounds'][1] for c in ref_chars)
            w_maxx = max(c['bounds'][2] for c in ref_chars)
            w_maxy = max(c['bounds'][3] for c in ref_chars)
            n_minx, n_miny, n_maxx, n_maxy = next_char['bounds']
            p_minx, p_miny, p_maxx, p_maxy = prev['bounds']

            char_h = max([max(c['bounds'][2] - c['bounds'][0], c['bounds'][3] - c['bounds'][1]) for c in ref_chars] + [0.8])
            normal_gap = min(char_h * 0.48, 0.75)
            underscore_gap = min(char_h * 0.85, 1.2)

            is_word_horiz = len(ref_chars) >= 2 and (w_maxx - w_minx) > (w_maxy - w_miny) * 1.2
            is_word_vert  = len(ref_chars) >= 2 and (w_maxy - w_miny) > (w_maxx - w_minx) * 1.2

            # 横並び判定
            if not is_word_vert:
                dx_gap = max(0.0, max(p_minx - n_maxx, n_minx - p_maxx))
                if is_word_horiz and (
                    (ref_chars[-1]['bounds'][0] > ref_chars[0]['bounds'][0] and n_maxx < p_minx - 0.1) or
                    (ref_chars[-1]['bounds'][0] < ref_chars[0]['bounds'][0] and n_minx > p_maxx + 0.1)
                ):
                    pass
                elif is_underscore_like(next_char, True) or is_underscore_like(prev, True):
                    if dx_gap <= underscore_gap and (abs(n_miny - w_miny) <= char_h * 0.5 or abs(n_maxy - w_maxy) <= char_h * 0.5):
                        return True
                else:
                    if (min(w_maxy, n_maxy) - max(w_miny, n_miny)) > 0.1 and dx_gap <= normal_gap:
                        if abs(((w_miny + w_maxy) / 2.0) - ((n_miny + n_maxy) / 2.0)) <= char_h * 0.45:
                            return True

            # 縦並び判定
            if not is_word_horiz:
                dy_gap = max(0.0, max(p_miny - n_maxy, n_miny - p_maxy))
                if is_word_vert:
                    first_cy = (ref_chars[0]['bounds'][1] + ref_chars[0]['bounds'][3]) / 2.0
                    last_cy  = (ref_chars[-1]['bounds'][1] + ref_chars[-1]['bounds'][3]) / 2.0
                    next_cy  = (n_miny + n_maxy) / 2.0
                    if (last_cy < first_cy and next_cy > last_cy + 0.1) or (last_cy > first_cy and next_cy < last_cy - 0.1):
                        return False
                if is_underscore_like(next_char, False) or is_underscore_like(prev, False):
                    if dy_gap <= underscore_gap and (abs(n_minx - w_minx) <= char_h * 0.5 or abs(n_maxx - w_maxx) <= char_h * 0.5):
                        return True
                else:
                    if (min(w_maxx, n_maxx) - max(w_minx, n_minx)) > 0.1 and dy_gap <= normal_gap:
                        if abs(((w_minx + w_maxx) / 2.0) - ((n_minx + n_maxx) / 2.0)) <= char_h * 0.45:
                            return True

            # 斜め配置文字の結合フォールバック（ルール2の半端な角度検出用）
            if not (is_underscore_like(next_char, True) or is_underscore_like(next_char, False)):
                if prev['geom'].distance(next_char['geom']) <= normal_gap * 0.85:
                    n_size = max(n_maxx - n_minx, n_maxy - n_miny)
                    if 0.5 * char_h <= n_size <= 1.5 * char_h:
                        if len(ref_chars) == 1:
                            return True
                        c0x = (ref_chars[0]['bounds'][0] + ref_chars[0]['bounds'][2]) / 2.0
                        c0y = (ref_chars[0]['bounds'][1] + ref_chars[0]['bounds'][3]) / 2.0
                        c1x = (prev['bounds'][0] + prev['bounds'][2]) / 2.0
                        c1y = (prev['bounds'][1] + prev['bounds'][3]) / 2.0
                        c2x = (n_minx + n_maxx) / 2.0
                        c2y = (n_miny + n_maxy) / 2.0
                        a1 = math.degrees(math.atan2(c1y - c0y, c1x - c0x))
                        a2 = math.degrees(math.atan2(c2y - c1y, c2x - c1x))
                        diff = abs((a2 - a1 + 180.0) % 360.0 - 180.0)
                        if diff <= 12.0:
                            return True

            return False

        word_groups = []
        cur_word = [chars[0]]
        for ch in chars[1:]:
            if can_merge_chars(cur_word, ch):
                cur_word.append(ch)
            else:
                word_groups.append(cur_word)
                cur_word = [ch]
        if cur_word:
            word_groups.append(cur_word)

        # 4. フィルタリング＆単語内の空間再グルーピング（'H' などの書き順による分裂を統合）
        text_clusters = []
        for w_chars in word_groups:
            members = [m for c in w_chars for m in c['lines']]
            if len(members) < 4:
                continue
            if (sum(m['length'] for m in members) / len(members)) > 1.2:
                continue

            exact_poly = unary_union([m['geom'].buffer(m['lw'] / 2.0, cap_style=1, resolution=16) for m in members])
            min_x, min_y, max_x, max_y = exact_poly.bounds
            w, h = max_x - min_x, max_y - min_y
            short_side, long_side = min(w, h), max(w, h)
            if short_side > 4.0 or long_side > 25.0:
                continue

            mrr = exact_poly.minimum_rotated_rectangle
            fill_ratio = exact_poly.area / mrr.area if mrr.area > 0 else 1.0
            if short_side > 1.3 and fill_ratio > 0.55:
                continue

            merged_c = unary_union([m['geom'].buffer(0.08) for m in members])
            c_polys = list(merged_c.geoms) if isinstance(merged_c, MultiPolygon) else [merged_c]
            refined_chars = []
            for cp in c_polys:
                c_mems = [m for m in members if cp.contains(m['geom'].centroid)]
                if c_mems:
                    u_g = unary_union([m['geom'] for m in c_mems])
                    refined_chars.append({'lines': c_mems, 'geom': u_g, 'bounds': u_g.bounds, 'lw': c_mems[0]['lw']})

            text_clusters.append({
                'cx': round((min_x + max_x) / 2.0, 3),
                'cy': round((min_y + max_y) / 2.0, 3),
                'bounds': (min_x, min_y, max_x, max_y),
                'width': round(w, 3),
                'height': round(h, 3),
                'line_width': round(sum(m['lw'] for m in members) / len(members), 3),
                'chars': refined_chars,
                'polygon': exact_poly
            })

        return text_clusters

    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def _calc_pcb_bonus(text):
    if not text:
        return -1.0
    if re.match(r'^[A-Z]{1,4}[0-9]+[A-Z]?$', text):
        return 0.15
    if re.match(r'^[A-Z][A-Z0-9_()\-]{2,}$', text):
        return 0.10
    if text.isdigit():
        return -0.20
    return 0.0


def _estimate_non_orthogonal_angle(chars):
    """直交(0°/90°)から大きく傾いている斜め配置文字のベースライン角度(0..180)を検出"""
    normal = []
    for ch in chars:
        minx, miny, maxx, maxy = ch['bounds']
        w, h = maxx - minx, maxy - miny
        if len(ch['lines']) == 1 and (h < 0.05 or w < 0.05) and max(w, h) >= 0.2:
            continue
        normal.append(((minx + maxx) / 2.0, (miny + maxy) / 2.0, max(w, h)))

    if len(normal) < 2:
        return None

    max_d = -1.0
    best_pair = None
    for i in range(len(normal)):
        for j in range(i + 1, len(normal)):
            d = math.hypot(normal[j][0] - normal[i][0], normal[j][1] - normal[i][1])
            if d > max_d:
                max_d = d
                best_pair = (normal[i], normal[j])

    if not best_pair or max_d < normal[0][2] * 0.5:
        return None

    (x1, y1, _), (x2, y2, _) = best_pair
    ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
    dev = min(ang, abs(ang - 90.0), abs(ang - 180.0))
    thresh = 6.0 if len(normal) == 2 else 3.5
    if dev > thresh:
        return round(ang, 1)
    return None


def _recognize_single_cluster(cluster, tpl_labels, tpl_matrix, tpl_feats, size=28, is_mirrored=False):
    cx, cy = cluster['cx'], cluster['cy']
    w, h = cluster['width'], cluster['height']
    aspect = max(w, h) / max(min(w, h), 0.01)

    # Bottom面（パターンA：透過図で文字のみ左右反転）はクラスタ中心で反転してから認識
    work_chars = []
    for ch in cluster['chars']:
        if is_mirrored:
            m_lines = [{'geom': scale(m['geom'], xfact=-1.0, yfact=1.0, origin=(cx, cy)), 'lw': m['lw']} for m in ch['lines']]
            u_g = unary_union([m['geom'] for m in m_lines])
            work_chars.append({'lines': m_lines, 'geom': u_g, 'bounds': u_g.bounds, 'lw': ch['lw']})
        else:
            work_chars.append(ch)

    odd_ang = _estimate_non_orthogonal_angle(work_chars)
    if odd_ang is not None:
        test_angles = [odd_ang, (odd_ang + 180.0) % 360.0]
    elif aspect < 1.6:
        test_angles = [0.0, 90.0, 180.0, 270.0]
    elif w >= h:
        test_angles = [0.0, 180.0]
    else:
        test_angles = [90.0, 270.0]

    best_text = ""
    best_raw_score = 0.0
    best_eval_score = -999.0
    best_angle = 0.0
    best_ref_h = 1.0

    for angle in test_angles:
        rot_chars = []
        for ch in work_chars:
            r_lines = [rotate(m['geom'], -angle, origin=(cx, cy), use_radians=False) for m in ch['lines']]
            xs = [pt[0] for l in r_lines for pt in l.coords]
            ys = [pt[1] for l in r_lines for pt in l.coords]
            rot_chars.append({
                'polylines': [list(l.coords) for l in r_lines],
                'min_x': min(xs), 'max_x': max(xs),
                'min_y': min(ys), 'max_y': max(ys),
                'cx': (min(xs) + max(xs)) / 2.0
            })

        rot_chars.sort(key=lambda c: c['cx'])

        heights = sorted([c['max_y'] - c['min_y'] for c in rot_chars if (c['max_y'] - c['min_y']) > 0.2])
        ref_h = heights[len(heights) // 2] if heights else 1.0
        word_min_y = min(c['min_y'] for c in rot_chars)

        recognized_chars = []
        char_scores = []

        for rc in rot_chars:
            cw = rc['max_x'] - rc['min_x']
            ch_h = rc['max_y'] - rc['min_y']

            # アンダースコア（_）の直接判定
            if ch_h < ref_h * 0.15 and cw > ref_h * 0.25 and (rc['min_y'] - word_min_y) < ref_h * 0.25:
                recognized_chars.append('_')
                char_scores.append(0.95)
                continue

            vec = _rasterize_strokes_to_vec(rc['polylines'], size=size, ref_h=ref_h)
            sims = tpl_matrix @ vec

            has_loop, diag_cnt = _extract_vector_features(rc['polylines'], ref_h=ref_h)
            adj_sims = sims.copy()
            for idx, (t_loop, t_diag) in enumerate(tpl_feats):
                if has_loop != t_loop:
                    adj_sims[idx] -= 0.25
                if diag_cnt != t_diag:
                    adj_sims[idx] -= 0.12 * abs(diag_cnt - t_diag)

            best_idx = int(np.argmax(adj_sims))
            recognized_chars.append(tpl_labels[best_idx])
            char_scores.append(float(sims[best_idx]))

        # '0' と 'O' の文脈振り分け
        text = "".join(recognized_chars)
        if re.match(r'^[A-Z0_]+$', text) and not re.search(r'[1-9]', text):
            text = text.replace('0', 'O')
        elif re.match(r'^[A-Z]{1,5}[0-9O]+[A-Z]?$', text):
            m = re.match(r'^([A-Z]{1,5})([0-9O]+)([A-Z]?)$', text)
            if m:
                text = m.group(1) + m.group(2).replace('O', '0') + m.group(3)

        avg_score = sum(char_scores) / len(char_scores) if char_scores else 0.0
        eval_score = avg_score + _calc_pcb_bonus(text)

        if eval_score > best_eval_score:
            best_eval_score = eval_score
            best_raw_score = avg_score
            best_text = text
            best_angle = angle
            best_ref_h = ref_h

    return best_text, round(best_raw_score, 3), round(best_angle % 360.0, 1), round(best_ref_h, 3)


def extract_gerber_silk_texts(gerber_file, layer_code, offset_x=0.0, offset_y=0.0,
                              is_mirrored=False, min_score=0.75,
                              asc_components=None, asc_silk_texts=None):
    """
    シルクガーバーから文字を抽出・認識し、DRC検査用の辞書リストを返す（ガーバーがマスター）
    """
    if not gerber_file:
        return []

    tpl_labels, tpl_matrix, tpl_feats, size = _get_template_data()
    clusters = _extract_raw_clusters(gerber_file, offset_x=offset_x, offset_y=offset_y)

    comp_set = set(asc_components.keys()) if asc_components else set()
    # 0/O 同形文字の表記揺れ補正用にのみ ASCII テキストを補助参照
    asc_norm_map = {}
    if asc_silk_texts:
        for at in asc_silk_texts:
            if at.get('Layer') == layer_code:
                s = at.get('TextStr', '').strip().upper()
                if s:
                    asc_norm_map.setdefault(s.replace('O', '0'), []).append(s)

    results = []
    for c in clusters:
        text, score, angle, char_h = _recognize_single_cluster(
            c, tpl_labels, tpl_matrix, tpl_feats, size=size, is_mirrored=is_mirrored
        )

        # Bottom面に万が一ミラー忘れ（正立のまま出力された裏返し文字）が混在していた場合の救済認識
        if is_mirrored and score < min_score:
            alt_text, alt_score, alt_angle, alt_h = _recognize_single_cluster(
                c, tpl_labels, tpl_matrix, tpl_feats, size=size, is_mirrored=False
            )
            if alt_score >= 0.85:
                text, score, angle, char_h = alt_text, alt_score, alt_angle, alt_h

        # 三角形マーク等の図形ノイズを除外
        if not text or score < min_score:
            continue

        # 1文字単体で低スコアの記号ノイズも安全に除外
        if len(text) == 1 and score < 0.85:
            continue

        # 0/O の表記揺れのみ ASCII に一致候補があれば合わせる
        if text not in comp_set:
            norm_key = text.replace('O', '0')
            if norm_key in asc_norm_map and text not in asc_norm_map[norm_key]:
                text = asc_norm_map[norm_key][0]

        t_type = 'RefDes' if text in comp_set else 'FreeText'

        results.append({
            'Type': t_type,
            'TextStr': text,
            'Layer': layer_code,
            'X': c['cx'],
            'Y': c['cy'],
            'Ori': angle,
            'Height': char_h,
            'LineWidth': c['line_width'],
            'Score': score,
            'Bounds': c['bounds'],
            'Polygon': c['polygon'],
            'IsMirrored': is_mirrored
        })

    return results