"""
config.py
=========
複数モジュール間で共有するマスタ・アプリ基本設定の一元管理モジュール

※ 特定の検査ルールや単一モジュール内でのみ使用するしきい値・アルゴリズム定数は
   ここへ集約せず、各 rules/rule_*.py や対象モジュールの先頭定数として定義する。
"""

from typing import Dict, FrozenSet, List, Tuple

# =====================================================================
# 1. アプリ基本設定・工場マスタ・基板カテゴリ
# =====================================================================
DEFAULT_DATA_STORE_DIR: str = "data_store"

FACTORIES: Tuple[str, ...] = ("秋田", "東莞")
DEFAULT_FACTORY: str = "秋田"

# 工場追加時にUI選択肢とメタルマスク形状判定を同時に同期させるための共有マスタ
FACTORY_MASK_SHAPE_RULES: Dict[str, Dict[str, str]] = {
    "秋田": {"required_shape": "obround", "label": "長丸(ラウンド)"},
    "東莞": {"required_shape": "rectangle", "label": "角型"},
}

LAYER_COUNT_OPTIONS: List[int] = [1, 2, 4, 6, 8]
DEFAULT_LAYER_COUNT: int = 2

BOARD_CATEGORY_OPTIONS: List[str] = [
    "制御",
    "表示",
    "IF",
    "アナログ",
    "LED",
    "SW",
    "メイン",
    "その他",
]
DEFAULT_BOARD_CATEGORY: str = "制御"

DEFAULT_OFFSET_X: float = -100.0
DEFAULT_OFFSET_Y: float = -100.0
DEFAULT_PANELS_X: int = 1
DEFAULT_PANELS_Y: int = 1
DEFAULT_VCUT_V: int = 0
DEFAULT_VCUT_H: int = 0

# =====================================================================
# 2. ファイルアップロード・層自動認識トークン
# =====================================================================
UPLOAD_ALLOWED_EXTENSIONS: List[str] = [
    "asc", "art", "gbr", "gto", "gts", "gbo", "gbs",
    "gtp", "gbp", "pho", "mm1", "mm2", "drl",
]

LAYER_FILE_TOKENS: Dict[str, List[str]] = {
    "top_mm": ["mm1"],
    "bot_mm": ["mm2"],
    "top_silk": ["sst", "top_silk", "topsilk", "silkt", "si1"],
    "top_mask": ["smt", "top_mask", "topmask", "maskt", "sr1"],
    "bot_silk": ["ssb", "bot_silk", "botsilk", "silkb", "si2"],
    "bot_mask": ["smb", "bot_mask", "botmask", "maskb", "sr2"],
    "outline": ["ol", "outline"],
}

# =====================================================================
# 3. 複数モジュール共通の特殊・除外部品マスタ ＆ 未実装判定
# =====================================================================
# マウンタ実装対象外の特殊ランド・マーク類
NON_MOUNT_CATEGORIES: Tuple[str, ...] = ("RCGMARK", "TEST-VCUT", "PG", "TEST", "WIRERND")

# シルク・マスク・パターンの各ルールで共通除外する治具・マーク類
NON_INSPECT_PART_TYPES: FrozenSet[str] = frozenset({"PG", "TEST-VCUT", "WIRERND"})

# 実装指示図（DXF）・部品リストから除外する治具部品
TOOLING_PART_TYPES: FrozenSet[str] = frozenset({"PG", "TEST-VCUT", "CMKPG"})

RCGMARK_PREFIX: str = "RCGMARK"

# 未実装（OPEN）部品の共通判定仕様
UNMOUNTED_ATTR_KEYS: FrozenSet[str] = frozenset({"value", "remark"})
UNMOUNTED_KEYWORD: str = "open"

# =====================================================================
# 4. 複数ルール共通の禁止エリア寸法・PADS基本単位・BOM列定義
# =====================================================================
# シート左右下のSMD禁止エリア (幅mm, 高さmm) ※部品配置・メタルマスクの両ルールで共有
SMD_KEEPOUT_BL_MM: Tuple[float, float] = (10.0, 8.0)
SMD_KEEPOUT_BR_MM: Tuple[float, float] = (8.0, 8.0)

PADS_BASIC_MULTIPLIER: float = 1.0 / 1_500_000.0
PADS_MILS_MULTIPLIER: float = 0.0254
PADS_INCHES_MULTIPLIER: float = 25.4

ASC_CANONICAL_ATTR_KEYS: Dict[str, str] = {
    "MAKER": "MAKER",
    "PART CODE": "PART CODE",
    "PART DESC": "PART DESC",
    "PART NAME": "PART NAME",
    "REMARK": "REMARK",
    "SIZE": "SIZE",
    "VALUE": "Value",
}

PART_LIST_COLUMNS: List[str] = [
    "RefDes",
    "PART CODE",
    "PART NAME",
    "PART DESC",
    "Value",
    "MAKER",
    "SIZE",
    "X",
    "Y",
    "Ori",
    "Layer",
    "REMARK",
]

# =====================================================================
# 5. セッションキャッシュ保持上限 (LRU)
# =====================================================================
SESSION_CACHE_MAX_DIFF_ZIPS: int = 6
SESSION_CACHE_MAX_DIFF_XY: int = 24
SESSION_CACHE_MAX_ASSY_DXF: int = 6
