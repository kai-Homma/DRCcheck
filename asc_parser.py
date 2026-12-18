"""
asc_parser.py
=============
PADS Layout ASCII (.asc) 統合パーサー（単一パス実装）

従来 data_parser.py / rules/rule_placement.py / rules/rule_pattern.py /
assembly/asc_parser.py の4箇所に分散していた .asc 解析処理を1箇所へ集約し、
1回の走査ですべての検査ルール・描画・実装図生成に必要な構造化データを抽出する。
"""

import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from config import (
    PADS_BASIC_MULTIPLIER,
    PADS_MILS_MULTIPLIER,
    PADS_INCHES_MULTIPLIER,
    ASC_CANONICAL_ATTR_KEYS,
)
from geom_utils import transform_pads_point

# ASC *LINES* 寸法線の種別判定キーワード
VCUT_DIM_KEYWORDS = ("VCUT", "V-CUT", "V CUT")
VCUT_DIM_EXCLUDE_KEYWORDS = ("TEST", "PIN")
PRESS_GUIDE_DIM_KEYWORDS = (
    "プレスガイド",
    "MACHINING GUIDE HOLE",
    "MACHINING GUIDE",
)

# *ROUTE* 行でVIA名と誤認しないための予約トークン
_ROUTE_NON_VIA_TOKENS = frozenset({
    "THERMAL", "TEARDROP", "CW", "CCW", "ARC", "REUSE", "P", "N", "T", "F",
})

_PIECE_TYPES = frozenset({
    "OPEN", "CLOSED", "CIRCLE",
    "COPOPN", "COPCLS", "COPCIR", "COPCUT", "CIRCUT",
    "KPTCLS", "KPTCIR",
})

_DECAL_RESERVED = _PIECE_TYPES | frozenset({
    "VALUE", "NAME", "PAD", "NONE", "REGULAR", "ITALIC", "BOLD", "T",
})

_PART_NON_DATA_PREFIXES = (
    "VALUE", "NAME", "REGULAR", "ITALIC", "BOLD",
    "PAD", "NONE", "CIRCLE", "OPEN", "CLOSED", "COPCLS", "<",
)

_PAD_STACK_LEVELS = frozenset({"0", "1", "2", "3", "4", "21", "23", "24", "28", "-1", "-2"})

_KNOWN_SECTIONS = frozenset({
    "*PCB*", "*REUSE*", "*TEXT*", "*LINES*", "*VIA*",
    "*PARTDECAL*", "*PARTTYPE*", "*PART*", "*ROUTE*",
    "*CONNECTION*", "*NET*", "*MISC*", "*CLUSTER*", "*END*",
})

_TERM_RE = re.compile(
    r"^T\s*([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?)(?:\s+([+-]?\d+(?:\.\d+)?)\s+([+-]?\d+(?:\.\d+)?))?(?:\s+(\S+))?"
)


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _is_int(s: str) -> bool:
    try:
        int(s)
        return True
    except ValueError:
        return False


def _is_decal_header(parts: List[str]) -> bool:
    if len(parts) < 6:
        return False
    if parts[1].upper() not in ("M", "I", "U", "MILS", "INCH", "INCHES"):
        return False
    if parts[0].upper() in _DECAL_RESERVED:
        return False
    return _is_float(parts[2]) and _is_float(parts[3])


def _parse_value_label_block(lines: List[str], start_idx: int) -> Tuple[Optional[Dict[str, Any]], int]:
    """
    PADS ASC の VALUE ラベルブロック（座標行＋フォント行＋属性種別行）をパースする。
    """
    n_lines = len(lines)
    toks = lines[start_idx].strip().split()
    if len(toks) < 10 or toks[0].upper() != "VALUE":
        return None, start_idx + 1

    # N / M フラグ位置（通常 index=7）を動的に検出
    m_idx = next((j for j, val in enumerate(toks) if val.upper() in ("N", "M") and j >= 6), -1)
    if m_idx == -1:
        return None, start_idx + 1

    try:
        lx = float(toks[m_idx - 6])
        ly = float(toks[m_idx - 5])
        lori = float(toks[m_idx - 4])
        lvl_str = toks[m_idx - 3]
        lvl = int(lvl_str)
        lh = float(toks[m_idx - 2])
        lw = float(toks[m_idx - 1])
        lmir = (toks[m_idx].upper() == "M")
        hjust = toks[m_idx + 1].upper() if len(toks) > m_idx + 1 else "LEFT"
        vjust = toks[m_idx + 2].upper() if len(toks) > m_idx + 2 else "DOWN"
    except (ValueError, IndexError):
        return None, start_idx + 1

    next_i = start_idx + 1
    while next_i < n_lines and not lines[next_i].strip():
        next_i += 1
    # フォント行をスキップ
    if next_i < n_lines and not lines[next_i].strip().startswith("*"):
        next_i += 1
    while next_i < n_lines and not lines[next_i].strip():
        next_i += 1
    lbl_kind = ""
    if next_i < n_lines and not lines[next_i].strip().startswith("*"):
        lbl_kind = lines[next_i].strip()
        next_i += 1

    return {
        "x": lx,
        "y": ly,
        "ori": lori,
        "level": lvl,
        "level_str": lvl_str,
        "height": lh,
        "width": lw,
        "mirrored": lmir,
        "hjust": hjust,
        "vjust": vjust,
        "kind": lbl_kind,
    }, next_i


def _resolve_decal_scale(d_info: Dict[str, Any], is_basic: bool, file_multiplier: float) -> float:
    if is_basic:
        return PADS_BASIC_MULTIPLIER
    max_val = 0.0
    for _, _, _, coords in d_info.get("pieces", []):
        for c in coords:
            if len(c) >= 2:
                max_val = max(max_val, abs(c[0]), abs(c[1]))
    for tx, ty, _ in d_info.get("terminals", []):
        max_val = max(max_val, abs(tx), abs(ty))
    if max_val > 50000:
        return file_multiplier
    u = str(d_info.get("units", "M")).upper()
    if u in ("I", "MILS"):
        return PADS_MILS_MULTIPLIER
    if u in ("INCH", "INCHES"):
        return PADS_INCHES_MULTIPLIER
    return 1.0


def _parse_strict_copper_pad_line(parts: List[str], sc: float) -> Dict[str, Any]:
    """
    PADS ASC 公式フォーマットに基づき、銅箔層（Level -2 / 0）のパッド形状を厳密パースする。
    * LEVEL SIZE SHAPE IDIA [CORNERRADIUS] [DRILL [PLATED]]
    * LEVEL SIZE SHAPE FINORI FINLENGTH FINOFFSET [CORNERRADIUS] [DRILL [PLATED]]
    """
    size = float(parts[1]) * sc
    raw_shape = parts[2].upper() if (len(parts) >= 3 and not _is_float(parts[2])) else "R"

    if raw_shape in ("RF", "OF", "RC"):
        fin_ori = float(parts[3]) if (len(parts) >= 4 and _is_float(parts[3])) else 0.0
        length = float(parts[4]) * sc if (len(parts) >= 5 and _is_float(parts[4]) and float(parts[4]) > 0) else size
        fin_offset = float(parts[5]) * sc if (len(parts) >= 6 and _is_float(parts[5])) else 0.0
        shape_str = "OF" if raw_shape in ("OF", "RC") else "RF"
    else:
        fin_ori = 0.0
        length = size
        fin_offset = 0.0
        shape_str = raw_shape

    return {
        "length": length,
        "width": size,
        "w": size,
        "h": length,
        "ori": fin_ori,
        "offset": fin_offset,
        "shape": shape_str,
    }


def _build_decal_pad_def(d_info: Dict[str, Any], sc: float) -> Dict[str, Any]:
    """
    rule_mask / rule_pattern / rule_silk / rule_placement が参照する
    decal_pad_defs エントリを raw_decals から構築する。
    """
    terms_out = []
    for idx_t, (raw_tx, raw_ty, pin_str) in enumerate(d_info.get("terminals", [])):
        pin_num = int(pin_str) if pin_str.isdigit() else (idx_t + 1)
        terms_out.append({"tx": raw_tx * sc, "ty": raw_ty * sc, "pin": pin_num})

    mask_pads: Dict[int, Dict[str, Any]] = {}
    copper_pads: Dict[int, Dict[str, Any]] = {}
    mounted_copper_pads: Dict[int, Dict[str, Any]] = {}
    opposite_copper_pads: Dict[int, Dict[str, Any]] = {}
    defined_pad_pins = set()
    is_smd = True
    th_pins = set()

    for pin_str, s_lines in d_info.get("pads", {}).items():
        if not _is_int(pin_str):
            continue
        pin_num = int(pin_str)
        defined_pad_pins.add(pin_num)

        for sl in s_lines:
            parts = sl.strip().split()
            if not parts:
                continue
            if parts[0] == "0" and len(parts) >= 2 and _is_float(parts[1]):
                if float(parts[1]) > 0:
                    is_smd = False
                    th_pins.add(pin_num)

            # パターン検査用の厳密な銅箔層分離（Level -2: 実装面 / Level 0: 反対面）
            # サイズ0も含めて格納することで、個別PAD定義ピンがPAD 0へ誤フォールバックするのを防ぐ
            if parts[0] == "-2" and len(parts) >= 2 and _is_float(parts[1]):
                mounted_copper_pads[pin_num] = _parse_strict_copper_pad_line(parts, sc)
            elif parts[0] == "0" and len(parts) >= 2 and _is_float(parts[1]):
                opposite_copper_pads[pin_num] = _parse_strict_copper_pad_line(parts, sc)

            if parts[0] in _PAD_STACK_LEVELS and len(parts) >= 2 and _is_float(parts[1]):
                size = float(parts[1]) * sc
                length = size
                fin_ori = 0.0
                shape_str = "R"
                if len(parts) >= 3 and not _is_float(parts[2]):
                    shape_str = parts[2].upper()
                if len(parts) >= 5 and _is_float(parts[4]) and float(parts[4]) > 0:
                    length = float(parts[4]) * sc
                if len(parts) >= 4 and _is_float(parts[3]):
                    fin_ori = float(parts[3])

                cr_val = 0.0
                if len(parts) >= 7 and _is_float(parts[6]):
                    cr_val = float(parts[6])
                elif len(parts) == 6 and _is_float(parts[5]):
                    cr_val = float(parts[5])
                elif len(parts) == 4 and _is_float(parts[3]):
                    cr_val = float(parts[3])

                if cr_val > 0 and shape_str in ("R", "S", "RF"):
                    shape_str = "OF"
                if shape_str in ("RC", "O"):
                    shape_str = "OF"

                pad_dict = {
                    "length": length,
                    "width": size,
                    "w": size,
                    "h": length,
                    "ori": fin_ori,
                    "shape": shape_str,
                }
                if parts[0] in ("23", "24", "28"):
                    mask_pads[pin_num] = pad_dict
                else:
                    existing = copper_pads.get(pin_num)
                    if not existing or (existing["width"] <= 0 and size > 0):
                        copper_pads[pin_num] = pad_dict

    return {
        "terminals": terms_out,
        "mask_pads": mask_pads,
        "copper_pads": copper_pads,
        "mounted_copper_pads": mounted_copper_pads,
        "opposite_copper_pads": opposite_copper_pads,
        "defined_pad_pins": defined_pad_pins,
        "is_smd": is_smd,
        "th_pins": th_pins,
    }


def _parse_misc_kv_line(s: str) -> Optional[Tuple[str, str]]:
    """*MISC* ブロック内の `"KEY" VAL` および `KEY VAL` の双方をパースする"""
    m_q = re.match(r'^"([^"]+)"\s*(.*)$', s)
    if m_q:
        return m_q.group(1).strip(), m_q.group(2).strip().strip('"')
    m_u = re.match(r"^(\S+)\s+(.*)$", s)
    if m_u:
        return m_u.group(1).strip(), m_u.group(2).strip().strip('"')
    return None


def _extract_route_via_name(parts: List[str], via_defs_upper: Dict[str, str]) -> Optional[str]:
    """
    *ROUTE* セクションの座標行から VIA 名を抽出する。
    *REMARK* XLOC YLOC LAYER SEGMENTWIDTH FLAGS [ARCDIR/VIANAME] [TEARDROP ...]
    """
    # 1. 標準列位置 parts[5] が *VIA* 定義済みの名前と一致する場合（"VIA"文字列を含まない名前にも対応）
    if (
        len(parts) >= 6
        and _is_int(parts[2])
        and _is_float(parts[3])
        and _is_int(parts[4])
    ):
        cand_up = parts[5].upper()
        if cand_up in via_defs_upper:
            return via_defs_upper[cand_up]
        if cand_up not in _ROUTE_NON_VIA_TOKENS and "VIA" in cand_up:
            return parts[5]

    # 2. フォールバック: 任意のトークンが既知の *VIA* 定義名または "VIA" を含むトークンである場合
    for tok in parts[2:]:
        tok_up = tok.upper()
        if tok_up in _ROUTE_NON_VIA_TOKENS or _is_float(tok):
            continue
        if tok_up in via_defs_upper:
            return via_defs_upper[tok_up]
        if "VIA" in tok_up:
            return tok

    return None


def _build_via_record(vx: float, vy: float, via_name: str, via_defs: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    vdef = via_defs.get(via_name)
    return {
        "x": vx,
        "y": vy,
        "name": via_name,
        "top_size": vdef["top_size"] if vdef else None,
        "bot_size": vdef["bot_size"] if vdef else None,
        "inner_size": vdef["inner_size"] if vdef else None,
        "drill": vdef["drill"] if vdef else None,
        "top_shape": vdef["top_shape"] if vdef else "R",
        "bot_shape": vdef["bot_shape"] if vdef else "R",
    }


def parse_pads_asc_text(asc_content: str) -> Dict[str, Any]:
    """
    PADS ASC テキストを単一パスで解析し、システム全体で共用する構造化辞書を返す。
    """
    if not asc_content:
        return {
            "multiplier": 1.0,
            "is_basic": False,
            "max_layer": None,
            "raw_text": "",
            "all_dims": [],
            "vcut_dimension_items": [],
            "press_guide_dimension_items": [],
            "vcut_text_count": 0,
            "parttype_decals": {},
            "raw_decals": {},
            "decal_pad_defs": {},
            "components": {},
            "raw_parts": [],
            "part_raw_meta": {},
            "misc_attrs": {},
            "silk_texts": [],
            "via_coords": [],
            "via_defs": {},
            "vias": [],
        }

    lines = asc_content.splitlines()
    n_lines = len(lines)

    multiplier = 1.0
    is_basic = False
    for line in lines[:10]:
        if line.startswith("!PADS"):
            upper_line = line.upper()
            if "BASIC" in upper_line:
                multiplier = PADS_BASIC_MULTIPLIER
                is_basic = True
            elif "MILS" in upper_line:
                multiplier = PADS_MILS_MULTIPLIER
            elif "INCHES" in upper_line:
                multiplier = PADS_INCHES_MULTIPLIER
            break

    # Vcutテキスト指示数カウント（rule_outline.py のルール3と完全一致）
    vcut_text_count = 0
    for raw_ln in lines:
        l_up = raw_ln.strip().upper()
        if "VCUT" in l_up or "V-CUT" in l_up:
            if l_up in ("VCUT", "V-CUT", "V CUT", "(VCUT)", "(V-CUT)"):
                vcut_text_count += 1
            elif len(l_up.split()) <= 3 and "TEST" not in l_up and "PIN" not in l_up:
                vcut_text_count += 1

    section = ""
    max_layer: Optional[int] = None
    all_dims: List[Dict[str, Any]] = []
    cur_dim: Optional[Dict[str, Any]] = None

    via_defs: Dict[str, Dict[str, Any]] = {}
    via_defs_upper: Dict[str, str] = {}
    cur_via: Optional[str] = None
    via_stack_rem: Optional[int] = None

    raw_decals: Dict[str, Dict[str, Any]] = {}
    cur_decal: Optional[str] = None
    reading_piece: Optional[Tuple[str, float, int, int, List[List[float]]]] = None
    cur_pad_pin: Optional[str] = None
    pad_stack_rem: Optional[int] = None

    parttype_decals: Dict[str, List[str]] = {}
    components: Dict[str, Dict[str, Any]] = {}
    raw_parts: List[Tuple[str, str, float, float, float, bool, int]] = []
    part_raw_meta: Dict[str, Dict[str, Any]] = {}
    cur_part: Optional[Dict[str, Any]] = None

    silk_texts: List[Dict[str, Any]] = []

    misc_attrs: Dict[str, Dict[str, str]] = {}
    cur_misc_part: Optional[str] = None
    in_attr_brace = False

    via_xy_to_idx: Dict[Tuple[float, float], int] = {}
    via_coords: List[Tuple[float, float]] = []
    vias: List[Dict[str, Any]] = []

    def _flush_piece():
        nonlocal reading_piece
        if reading_piece is not None and cur_decal and cur_decal in raw_decals:
            p_type, p_width, p_level, _, coords = reading_piece
            raw_decals[cur_decal]["pieces"].append((p_type, p_width, p_level, coords))
        reading_piece = None

    def _flush_dim():
        nonlocal cur_dim
        if cur_dim is not None:
            cur_dim["full_text"] = " ".join(cur_dim["lines"])
            all_dims.append(cur_dim)
            cur_dim = None

    i = 0
    while i < n_lines:
        s = lines[i].strip()
        if not s or s.startswith("*REMARK*"):
            i += 1
            continue

        # セクション切替判定（*ROUTE*/*NET*内のサブヘッダ *SIGNAL*/*SIG* はセクション継続）
        if s.startswith("*"):
            first_tok = s.split()[0].upper()
            if first_tok in ("*SIGNAL*", "*SIG*"):
                i += 1
                continue
            if first_tok in _KNOWN_SECTIONS or (first_tok.endswith("*") and len(first_tok) > 2):
                _flush_piece()
                _flush_dim()
                section = first_tok
                cur_via = None
                via_stack_rem = None
                cur_decal = None
                cur_pad_pin = None
                pad_stack_rem = None
                cur_part = None
                cur_misc_part = None
                in_attr_brace = False
                i += 1
                continue

        # *MISC* 相当の PART <ref> { ... } 属性ブロック（セクション有無を問わず確実に捕捉）
        if section != "*PART*":
            if not in_attr_brace and s.upper().startswith("PART ") and len(s.split()) >= 2:
                toks = s.split()
                cur_misc_part = toks[1].strip()
                misc_attrs.setdefault(cur_misc_part, {})
                if "{" in s:
                    in_attr_brace = True
                i += 1
                continue
            if cur_misc_part and not in_attr_brace and s == "{":
                in_attr_brace = True
                i += 1
                continue
            if cur_misc_part and in_attr_brace:
                if s.startswith("}"):
                    in_attr_brace = False
                    cur_misc_part = None
                else:
                    kv = _parse_misc_kv_line(s)
                    if kv is not None:
                        raw_k, raw_v = kv
                        misc_attrs[cur_misc_part][raw_k] = raw_v
                        canon_k = ASC_CANONICAL_ATTR_KEYS.get(" ".join(raw_k.split()).upper())
                        if canon_k:
                            if cur_misc_part not in components:
                                components[cur_misc_part] = {"HasSilk": False, "Attributes": {}}
                            components[cur_misc_part].setdefault("Attributes", {})[canon_k] = raw_v
                i += 1
                continue

        # -----------------------------------------------------
        # *PCB* セクション（基板全般設定：MAXIMUMLAYER 等）
        # -----------------------------------------------------
        if section == "*PCB*":
            parts = s.split()
            if len(parts) >= 2 and parts[0].upper() == "MAXIMUMLAYER" and _is_int(parts[1]):
                val_layer = int(parts[1])
                if val_layer > 0:
                    max_layer = val_layer
            i += 1
            continue

        # -----------------------------------------------------
        # *VIA* セクション（VIA定義：ドリル径・層別ランド径）
        # -----------------------------------------------------
        if section == "*VIA*":
            parts = s.split()
            if cur_via is not None and len(parts) >= 2 and _is_int(parts[0]) and _is_float(parts[1]):
                lvl = int(parts[0])
                sz_mm = float(parts[1]) * multiplier
                shp = parts[2].upper() if (len(parts) >= 3 and not _is_float(parts[2])) else "R"
                vdef = via_defs[cur_via]
                if lvl in (-2, 1):
                    vdef["top_size"] = sz_mm
                    vdef["top_shape"] = shp
                elif lvl == -1:
                    vdef["inner_size"] = sz_mm
                elif lvl == 0:
                    vdef["bot_size"] = sz_mm
                    vdef["bot_shape"] = shp

                if via_stack_rem is not None:
                    via_stack_rem -= 1
                    if via_stack_rem <= 0:
                        cur_via = None
                        via_stack_rem = None
                i += 1
                continue

            if len(parts) >= 3 and not _is_int(parts[0]) and _is_float(parts[1]) and _is_int(parts[2]):
                cur_via = parts[0]
                via_stack_rem = int(parts[2])
                via_defs[cur_via] = {
                    "name": cur_via,
                    "drill": float(parts[1]) * multiplier,
                    "top_size": 0.0,
                    "inner_size": 0.0,
                    "bot_size": 0.0,
                    "top_shape": "R",
                    "bot_shape": "R",
                }
                via_defs_upper[cur_via.upper()] = cur_via
                if via_stack_rem <= 0:
                    cur_via = None
                    via_stack_rem = None
                i += 1
                continue

            cur_via = None
            via_stack_rem = None
            i += 1
            continue

        # -----------------------------------------------------
        # *LINES* セクション（寸法線・Vカット・プレスガイド注記）
        # -----------------------------------------------------
        if section == "*LINES*":
            parts = s.split()
            if len(parts) >= 4 and parts[1] == "LINES":
                _flush_dim()
                if _is_float(parts[2]) and _is_float(parts[3]):
                    cur_dim = {
                        "name": parts[0],
                        "x": float(parts[2]) * multiplier,
                        "y": float(parts[3]) * multiplier,
                        "lines": [],
                    }
            elif cur_dim is not None:
                cur_dim["lines"].append(s)
            i += 1
            continue

        # -----------------------------------------------------
        # *PARTDECAL* セクション（外形プリミティブ・端子・PADスタック・ラベル）
        # -----------------------------------------------------
        if section == "*PARTDECAL*":
            # プリミティブ座標読み取り中
            if reading_piece is not None:
                p_type, p_width, p_level, rem, coords = reading_piece
                vals = []
                for tok in s.split():
                    if _is_float(tok):
                        vals.append(float(tok))
                    else:
                        break
                if len(vals) >= 2:
                    coords.append(vals)
                    rem -= 1
                    if rem <= 0:
                        _flush_piece()
                    else:
                        reading_piece = (p_type, p_width, p_level, rem, coords)
                    i += 1
                    continue
                else:
                    # 想定より早く別キーワードが来た場合は現在のピースを確定して続行
                    _flush_piece()

            parts = s.split()
            p0_up = parts[0].upper()

            if _is_decal_header(parts):
                cur_decal = parts[0]
                cur_pad_pin = None
                pad_stack_rem = None
                hdr_terms = int(parts[5]) if (len(parts) > 5 and _is_int(parts[5])) else 0
                raw_decals[cur_decal] = {
                    "units": parts[1].upper(),
                    "header_terminals": hdr_terms,
                    "pieces": [],
                    "terminals": [],
                    "pads": {},
                    "labels": [],
                }
                i += 1
                continue

            if cur_decal and cur_decal in raw_decals:
                # プリミティブヘッダ (OPEN/CLOSED/CIRCLE/COP*/KPT*)
                if p0_up in _PIECE_TYPES and len(parts) >= 5 and _is_int(parts[1]) and _is_float(parts[2]) and _is_int(parts[4]):
                    cur_pad_pin = None
                    pad_stack_rem = None
                    n_corners = int(parts[1])
                    p_width = float(parts[2])
                    p_level = int(parts[4])
                    if n_corners > 0:
                        reading_piece = (p0_up, p_width, p_level, n_corners, [])
                    i += 1
                    continue

                # VALUE ラベルブロック
                if p0_up == "VALUE" and len(parts) >= 10:
                    cur_pad_pin = None
                    pad_stack_rem = None
                    lbl_obj, next_i = _parse_value_label_block(lines, i)
                    if lbl_obj is not None:
                        raw_decals[cur_decal]["labels"].append(lbl_obj)
                    i = next_i
                    continue

                # PAD スタック開始行
                if p0_up == "PAD" and len(parts) >= 2:
                    cur_pad_pin = parts[1]
                    pad_stack_rem = int(parts[2]) if (len(parts) >= 3 and _is_int(parts[2])) else None
                    raw_decals[cur_decal]["pads"].setdefault(cur_pad_pin, [])
                    i += 1
                    continue

                # 端子行 (T<x> <y> <lx> <ly> <pin>)
                if s.startswith("T") and len(s) > 1 and s[1] in " 0123456789-.+":
                    cur_pad_pin = None
                    pad_stack_rem = None
                    m_term = _TERM_RE.match(s)
                    if m_term:
                        rtx = float(m_term.group(1))
                        rty = float(m_term.group(2))
                        pin_str = m_term.group(5) or str(len(raw_decals[cur_decal]["terminals"]) + 1)
                        raw_decals[cur_decal]["terminals"].append((rtx, rty, pin_str))
                    i += 1
                    continue

                # PAD スタック定義行
                if cur_pad_pin is not None:
                    if p0_up in _DECAL_RESERVED:
                        cur_pad_pin = None
                        pad_stack_rem = None
                    elif _is_int(parts[0]) and len(parts) >= 2 and _is_float(parts[1]):
                        raw_decals[cur_decal]["pads"].setdefault(cur_pad_pin, []).append(s)
                        if pad_stack_rem is not None:
                            pad_stack_rem -= 1
                            if pad_stack_rem <= 0:
                                cur_pad_pin = None
                                pad_stack_rem = None
                        i += 1
                        continue
                    else:
                        cur_pad_pin = None
                        pad_stack_rem = None

            i += 1
            continue

        # -----------------------------------------------------
        # *PARTTYPE* セクション
        # -----------------------------------------------------
        if section == "*PARTTYPE*":
            try:
                parts = shlex.split(s)
            except ValueError:
                parts = s.split()
            if len(parts) >= 2 and parts[0].upper() not in ("G", "S", "SIGPIN") and "." not in parts[0]:
                parttype_decals[parts[0]] = parts[1].split(":")
            i += 1
            continue

        # -----------------------------------------------------
        # *PART* セクション（部品配置＋Ref.Des.シルク情報）
        # -----------------------------------------------------
        if section == "*PART*":
            parts = s.split()
            p0_up = parts[0].upper()

            if p0_up == "VALUE" and cur_part is not None:
                lbl_obj, next_i = _parse_value_label_block(lines, i)
                if lbl_obj is not None:
                    ref_key = cur_part["RefDes"]
                    part_raw_meta[ref_key]["raw_labels"].append(lbl_obj)

                    if "Ref.Des." in lbl_obj["kind"]:
                        text_layer = lbl_obj["level_str"]
                        part_is_top = cur_part["IsTop"]
                        actual_layer = text_layer
                        if text_layer == "26":
                            actual_layer = "26" if part_is_top else "29"
                        elif text_layer == "29":
                            actual_layer = "29" if part_is_top else "26"

                        if actual_layer in ("26", "29"):
                            if ref_key in components:
                                components[ref_key]["HasSilk"] = True

                            val_x = lbl_obj["x"] * multiplier
                            val_y = lbl_obj["y"] * multiplier
                            relative_ori = lbl_obj["ori"]
                            height_val = lbl_obj["height"] * multiplier
                            line_width_val = lbl_obj["width"] * multiplier

                            ptype_up = cur_part["PartType"].upper()
                            is_dip = ("DIP" in ptype_up) or ref_key.upper().startswith("BZ")
                            comp_is_bottom = not part_is_top
                            is_bottom_dip = comp_is_bottom and is_dip
                            invert_coords = comp_is_bottom and not is_dip

                            rel_ori = -relative_ori if invert_coords else relative_ori
                            abs_ori = (cur_part["PartOri"] + rel_ori) % 360.0
                            abs_x, abs_y = transform_pads_point(
                                val_x,
                                val_y,
                                is_mirror=invert_coords,
                                ori_deg=cur_part["PartOri"],
                                ox=cur_part["PartX"],
                                oy=cur_part["PartY"],
                            )

                            silk_texts.append({
                                "Type": "RefDes",
                                "TextStr": ref_key,
                                "Layer": actual_layer,
                                "X": round(abs_x, 3),
                                "Y": round(abs_y, 3),
                                "Ori": abs_ori,
                                "Height": height_val,
                                "LineWidth": line_width_val,
                                "HJust": lbl_obj["hjust"],
                                "VJust": lbl_obj["vjust"],
                                "IsMirrored": (actual_layer == "29") and not is_dip,
                                "IsBottomDIP": is_bottom_dip,
                            })
                i = next_i
                continue

            if (
                len(parts) >= 5
                and not p0_up.startswith(_PART_NON_DATA_PREFIXES)
                and _is_float(parts[2])
                and _is_float(parts[3])
                and _is_float(parts[4])
            ):
                ref_des = parts[0]
                ptype = parts[1]
                px = float(parts[2]) * multiplier
                py = float(parts[3]) * multiplier
                pori = float(parts[4]) % 360.0

                # PADS *PART* 仕様: parts[5]=GLUE(G/U), parts[6]=MIRROR(N=Top / M=Bottom), parts[7]=ALT
                if len(parts) >= 7 and parts[6] in ("N", "M"):
                    is_top = (parts[6] != "M")
                    alt_idx = int(parts[7]) if (len(parts) > 7 and parts[7].isdigit()) else 0
                else:
                    is_top = True
                    for p_tok in parts[5:]:
                        if p_tok == "M":
                            is_top = False
                            break
                        elif p_tok == "N":
                            is_top = True
                            break
                    alt_idx = next((int(p_tok) for p_tok in parts[5:] if p_tok.isdigit()), 0)

                decal_name = ptype.split("@")[-1] if "@" in ptype else ptype
                if decal_name in parttype_decals:
                    d_list = parttype_decals[decal_name]
                    decal_name = d_list[alt_idx] if alt_idx < len(d_list) else d_list[0]

                if ref_des not in components:
                    components[ref_des] = {"Attributes": {}}
                components[ref_des].setdefault("Attributes", {})
                components[ref_des].update({
                    "RefDes": ref_des,
                    "PartType": ptype,
                    "Decal": decal_name,
                    "X": px,
                    "Y": py,
                    "Ori": pori,
                    "Layer": "Top" if is_top else "Bottom",
                    "HasSilk": components[ref_des].get("HasSilk", False),
                })

                raw_parts.append((ref_des, ptype, px, py, pori, is_top, alt_idx))
                part_raw_meta[ref_des] = {
                    "parttype": ptype,
                    "decal": decal_name,
                    "x": px,
                    "y": py,
                    "ori": pori,
                    "mirror": not is_top,
                    "alt": alt_idx,
                    "raw_labels": [],
                    "silk_labels": [],
                }
                cur_part = {
                    "RefDes": ref_des,
                    "PartType": ptype,
                    "PartX": px,
                    "PartY": py,
                    "PartOri": pori,
                    "IsTop": is_top,
                }
            i += 1
            continue

        # -----------------------------------------------------
        # *TEXT* セクション（自由シルクテキスト）
        # -----------------------------------------------------
        if section == "*TEXT*":
            parts = s.split()
            if len(parts) >= 9 and _is_float(parts[0]) and _is_float(parts[1]) and _is_float(parts[2]):
                text_layer = parts[3]
                if text_layer in ("26", "29"):
                    tx = float(parts[0]) * multiplier
                    ty = float(parts[1]) * multiplier
                    t_ori = float(parts[2]) % 360.0
                    text_str = (
                        lines[i + 2].strip()
                        if (i + 2 < n_lines and not lines[i + 2].strip().startswith("*"))
                        else "Text"
                    )
                    silk_texts.append({
                        "Type": "FreeText",
                        "TextStr": text_str,
                        "Layer": text_layer,
                        "X": round(tx, 3),
                        "Y": round(ty, 3),
                        "Ori": t_ori,
                        "Height": float(parts[4]) * multiplier if _is_float(parts[4]) else 0.0,
                        "LineWidth": float(parts[5]) * multiplier if _is_float(parts[5]) else 0.0,
                        "HJust": parts[7] if len(parts) > 7 else "LEFT",
                        "VJust": parts[8] if len(parts) > 8 else "DOWN",
                        "IsMirrored": (parts[6].upper() == "M") if len(parts) > 6 else False,
                        "IsBottomDIP": False,
                    })
            i += 1
            continue

        # -----------------------------------------------------
        # *ROUTE* セクション（VIA座標・VIA名・実ランド径抽出）
        # -----------------------------------------------------
        if section == "*ROUTE*":
            parts = s.split()
            if len(parts) >= 3 and _is_float(parts[0]) and _is_float(parts[1]):
                via_name = _extract_route_via_name(parts, via_defs_upper)
                if via_name is not None:
                    vx = float(parts[0]) * multiplier
                    vy = float(parts[1]) * multiplier
                    key_xy = (round(vx, 3), round(vy, 3))
                    if key_xy not in via_xy_to_idx:
                        via_xy_to_idx[key_xy] = len(vias)
                        via_coords.append((vx, vy))
                        vias.append(_build_via_record(vx, vy, via_name, via_defs))
                    else:
                        exist_idx = via_xy_to_idx[key_xy]
                        if vias[exist_idx]["top_size"] is None and via_name in via_defs:
                            vias[exist_idx] = _build_via_record(vx, vy, via_name, via_defs)
            i += 1
            continue

        i += 1

    _flush_piece()
    _flush_dim()

    # *VIA* が *ROUTE* より後ろに出現する例外ファイルにも対応できるよう再解決
    if via_defs and vias:
        for idx_v, v_item in enumerate(vias):
            if v_item["top_size"] is None:
                canon_name = via_defs_upper.get(str(v_item.get("name", "")).upper())
                if canon_name:
                    vias[idx_v] = _build_via_record(v_item["x"], v_item["y"], canon_name, via_defs)

    # 未配置部品のクリーンアップ
    for k in [k for k, v in components.items() if "X" not in v]:
        del components[k]

    # 寸法線の分類（Vカット／プレスガイド）
    vcut_dimension_items = [
        item for item in all_dims
        if any(k in item["full_text"].upper() for k in VCUT_DIM_KEYWORDS)
        and not any(ex in item["full_text"].upper() for ex in VCUT_DIM_EXCLUDE_KEYWORDS)
    ]
    press_guide_dimension_items = [
        item for item in all_dims
        if any(k in item["full_text"].upper() for k in PRESS_GUIDE_DIM_KEYWORDS)
    ]

    # デカール単位スケール解決・decal_pad_defs・デカールシルクRefDesラベル構築
    decal_pad_defs: Dict[str, Dict[str, Any]] = {}
    decal_silk_labels_map: Dict[str, List[Dict[str, Any]]] = {}

    for d_name, d_info in raw_decals.items():
        sc = _resolve_decal_scale(d_info, is_basic=is_basic, file_multiplier=multiplier)
        d_info["scale"] = sc
        decal_pad_defs[d_name] = _build_decal_pad_def(d_info, sc)

        d_lbls = []
        for lb in d_info.get("labels", []):
            if lb["level"] in (26, 29) and "ref" in lb["kind"].lower():
                d_lbls.append({
                    **lb,
                    "x": lb["x"] * sc,
                    "y": lb["y"] * sc,
                    "height": lb["height"] * sc,
                    "width": lb["width"] * sc,
                })
        decal_silk_labels_map[d_name] = d_lbls

    # 部品ごとの mm 単位シルクRefDesラベル確定（未定義時はデカール定義へフォールバック）
    for ref_key, meta in part_raw_meta.items():
        s_lbls = []
        for lb in meta["raw_labels"]:
            if lb["level"] in (26, 29) and "ref" in lb["kind"].lower():
                s_lbls.append({
                    **lb,
                    "x": lb["x"] * multiplier,
                    "y": lb["y"] * multiplier,
                    "height": lb["height"] * multiplier,
                    "width": lb["width"] * multiplier,
                })
        if not s_lbls:
            s_lbls = list(decal_silk_labels_map.get(meta["decal"], []))
        meta["silk_labels"] = s_lbls

    return {
        "multiplier": multiplier,
        "is_basic": is_basic,
        "max_layer": max_layer,
        "raw_text": asc_content,
        "all_dims": all_dims,
        "vcut_dimension_items": vcut_dimension_items,
        "press_guide_dimension_items": press_guide_dimension_items,
        "vcut_text_count": vcut_text_count,
        "parttype_decals": parttype_decals,
        "raw_decals": raw_decals,
        "decal_pad_defs": decal_pad_defs,
        "components": components,
        "raw_parts": raw_parts,
        "part_raw_meta": part_raw_meta,
        "misc_attrs": misc_attrs,
        "silk_texts": silk_texts,
        "via_coords": via_coords,
        "via_defs": via_defs,
        "vias": vias,
    }


def apply_asc_to_board(asc_content: str, board: Any) -> Dict[str, Any]:
    """
    ASC テキストを解析し、BoardData の各フィールドへ一括格納する。
    """
    parsed = parse_pads_asc_text(asc_content)
    board.asc_raw_text = asc_content or ""
    board.asc_parsed = parsed
    board.multiplier = parsed["multiplier"]
    board.max_layer = parsed.get("max_layer")
    board.vcut_dimension_items = parsed["vcut_dimension_items"]
    board.press_guide_dimension_items = parsed["press_guide_dimension_items"]
    board.decal_pad_defs = parsed["decal_pad_defs"]
    board.parttype_decals = parsed["parttype_decals"]
    board.components = parsed["components"]
    board.silk_texts = parsed["silk_texts"]
    board.via_coords = parsed["via_coords"]
    board.via_defs = parsed["via_defs"]
    board.vias = parsed["vias"]
    return parsed


def ensure_asc_parsed(board: Any) -> Dict[str, Any]:
    """
    board.asc_parsed が未生成の場合（テスト等で asc_raw_text のみ直接セットされたケース）に
    オンデマンドで解析してキャッシュする互換ヘルパー。
    """
    parsed = getattr(board, "asc_parsed", None)
    if parsed is not None:
        return parsed
    raw_text = getattr(board, "asc_raw_text", "") or ""
    parsed = parse_pads_asc_text(raw_text)
    board.asc_parsed = parsed
    if not getattr(board, "via_coords", None):
        board.via_coords = parsed["via_coords"]
    if not getattr(board, "via_defs", None):
        board.via_defs = parsed["via_defs"]
    if not getattr(board, "vias", None):
        board.vias = parsed["vias"]
    if getattr(board, "max_layer", None) is None:
        board.max_layer = parsed.get("max_layer")
    return parsed
