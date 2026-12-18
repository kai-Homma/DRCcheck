"""
geom_utils.py
=============
基板 DRC システム全体で共通利用する幾何演算・PADS座標変換ユーティリティ

- Shapely ジオメトリの安全なフラット展開（Polygon / LineString）
- Plotly 描画用の (x, y) 座標配列変換（穴・内周リング対応）
- PADS Layout ASCII 仕様準拠のローカル→基板座標変換
  ※ 裏面配置 (MIRROR='M' / Bottom面) は必ず「Rotate -> MirrorX -> Translate」の順で統一
"""

import math
from typing import Iterable, List, Optional, Sequence, Tuple
from shapely.geometry import Polygon
from shapely.affinity import rotate, scale, translate


# =====================================================================
# 1. Shapely ジオメトリ展開・Plotly配列変換
# =====================================================================
def iter_flat_polygons(
    geom,
    repair_invalid: bool = True,
    min_area: float = 0.0,
) -> List[Polygon]:
    """
    Polygon / MultiPolygon / GeometryCollection から安全に単一 Polygon のリストを展開する。
    repair_invalid=True の場合、自己交差などの不正ポリゴンは buffer(0) で修復して展開する。
    """
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        if not geom.is_valid:
            if not repair_invalid:
                return []
            repaired = geom.buffer(0)
            if repaired is None or repaired.is_empty:
                return []
            if repaired.geom_type != "Polygon":
                return iter_flat_polygons(repaired, repair_invalid=False, min_area=min_area)
            geom = repaired
        return [geom] if geom.area > min_area else []
    if hasattr(geom, "geoms"):
        out: List[Polygon] = []
        for g in geom.geoms:
            out.extend(iter_flat_polygons(g, repair_invalid=repair_invalid, min_area=min_area))
        return out
    return []


def iter_linestrings(
    geom,
    min_length: float = 1e-5,
) -> List[List[Tuple[float, float]]]:
    """
    LineString / LinearRing / MultiLineString / GeometryCollection から
    2点以上の座標リスト群を展開する。
    """
    if geom is None or geom.is_empty:
        return []
    if geom.geom_type in ("LineString", "LinearRing"):
        coords = list(geom.coords)
        return [coords] if len(coords) >= 2 and geom.length > min_length else []
    if hasattr(geom, "geoms"):
        out: List[List[Tuple[float, float]]] = []
        for g in geom.geoms:
            out.extend(iter_linestrings(g, min_length=min_length))
        return out
    return []


def geom_to_xy_arrays(
    geom,
    tolerance: Optional[float] = 0.01,
    repair_invalid: bool = True,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """
    単一または複合ポリゴンを Plotly go.Scatter(fill='toself') 用の (x_all, y_all) 配列へ変換する。
    外周・内周（穴）を None 区切りで連結して返す。
    """
    if geom is None or geom.is_empty:
        return [], []
    target = geom.simplify(tolerance, preserve_topology=False) if (tolerance and tolerance > 0) else geom
    polys = iter_flat_polygons(target, repair_invalid=repair_invalid)
    x_all: List[Optional[float]] = []
    y_all: List[Optional[float]] = []
    for p in polys:
        x, y = p.exterior.xy
        x_all.extend(list(x))
        x_all.append(None)
        y_all.extend(list(y))
        y_all.append(None)
        for interior in p.interiors:
            ix, iy = interior.xy
            x_all.extend(list(ix))
            x_all.append(None)
            y_all.extend(list(iy))
            y_all.append(None)
    return x_all, y_all


def geoms_to_xy_arrays(
    geoms: Iterable,
    tolerance: Optional[float] = 0.01,
    repair_invalid: bool = True,
) -> Tuple[List[Optional[float]], List[Optional[float]]]:
    """複数ポリゴン群を1つの Plotly トレース用 (x_all, y_all) 配列へまとめて変換する。"""
    x_all: List[Optional[float]] = []
    y_all: List[Optional[float]] = []
    for g in (geoms or []):
        xs, ys = geom_to_xy_arrays(g, tolerance=tolerance, repair_invalid=repair_invalid)
        if xs:
            x_all.extend(xs)
            y_all.extend(ys)
    return x_all, y_all


# =====================================================================
# 2. PADS Layout ASCII 準拠 ローカル→基板座標変換
#    変換順: 部品角度で回転 (Rotate) -> 裏面のみX軸反転 (MirrorX) -> 平行移動 (Translate)
# =====================================================================
def is_bottom_layer(layer_value: object) -> bool:
    """Layer属性やフラグ値から Bottom（裏面ミラー）配置かどうかを判定する。"""
    if isinstance(layer_value, bool):
        return layer_value
    s = str(layer_value or "").strip().lower()
    return s in ("bottom", "bot", "m", "mirror", "mirrored", "2", "29")


def transform_pads_point(
    lx: float,
    ly: float,
    is_mirror: bool,
    ori_deg: float,
    ox: float = 0.0,
    oy: float = 0.0,
) -> Tuple[float, float]:
    """
    デカールローカル座標 (lx, ly) を PADS 仕様（Rotate -> MirrorX -> Translate）で基板座標へ変換する。
    """
    if abs(ori_deg) > 1e-9:
        rad = math.radians(ori_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        rx = lx * cos_a - ly * sin_a
        ry = lx * sin_a + ly * cos_a
    else:
        rx, ry = lx, ly
    if is_mirror:
        rx = -rx
    return ox + rx, oy + ry


def transform_pads_points(
    pts: Sequence[Tuple[float, float]],
    is_mirror: bool,
    ori_deg: float,
    ox: float = 0.0,
    oy: float = 0.0,
) -> List[Tuple[float, float]]:
    """デカールローカル座標の点列を一括で基板座標へ変換する。"""
    if not pts:
        return []
    if abs(ori_deg) > 1e-9:
        rad = math.radians(ori_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        if is_mirror:
            return [(ox - (lx * cos_a - ly * sin_a), oy + (lx * sin_a + ly * cos_a)) for lx, ly in pts]
        return [(ox + (lx * cos_a - ly * sin_a), oy + (lx * sin_a + ly * cos_a)) for lx, ly in pts]
    if is_mirror:
        return [(ox - lx, oy + ly) for lx, ly in pts]
    return [(ox + lx, oy + ly) for lx, ly in pts]


def transform_pads_geom(
    geom,
    is_mirror: bool,
    ori_deg: float,
    ox: float = 0.0,
    oy: float = 0.0,
    repair_invalid: bool = True,
):
    """
    デカールローカル座標上の Shapely ジオメトリを
    PADS 仕様（Rotate -> MirrorX -> Translate）で基板座標へ変換する。
    """
    if geom is None or geom.is_empty:
        return Polygon()
    g = geom
    if abs(ori_deg) > 1e-6:
        g = rotate(g, ori_deg, origin=(0.0, 0.0), use_radians=False)
    if is_mirror:
        g = scale(g, xfact=-1.0, yfact=1.0, origin=(0.0, 0.0))
    if abs(ox) > 1e-9 or abs(oy) > 1e-9:
        g = translate(g, xoff=ox, yoff=oy)
    if repair_invalid and not g.is_valid:
        g = g.buffer(0)
    return g


def effective_pads_angle(ori_deg: float, is_mirror: bool) -> float:
    """
    ローカルX軸方向（0°）の図形を PADS 仕様（Rotate -> MirrorX）で変換した後の
    基板座標系における角度 [0, 360) を返す。
    - Top (is_mirror=False): ori_deg % 360
    - Bottom (is_mirror=True): (180 - ori_deg) % 360
    """
    if is_mirror:
        return (180.0 - float(ori_deg)) % 360.0
    return float(ori_deg) % 360.0
