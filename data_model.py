"""
data_model.py
=============
基板の全情報を統合管理するデータモデル
"""

from config import DEFAULT_FACTORY


class BoardData:
    """基板の全情報を統合管理するデータモデル"""
    def __init__(self):
        # メタデータ
        self.multiplier = 1.0
        self.max_layer = None
        self.offset_x = 0.0
        self.offset_y = 0.0
        self.panels_x = 1
        self.panels_y = 1
        self.factory = DEFAULT_FACTORY
        self.asc_raw_text = ""

        # 統合ASCパーサー結果 (asc_parser.parse_pads_asc_text の出力)
        self.asc_parsed = None

        # 外形・面付けデータ
        self.outline_lines = []
        self.circles = []
        self.min_x = 0.0
        self.max_x = 0.0
        self.min_y = 0.0
        self.max_y = 0.0
        self.width = 0.0
        self.height = 0.0

        self.v_cuts = []
        self.h_cuts = []
        self.child_polys = []
        self.waste_polys = []
        self.slit_polys = []
        self.interpolated_polys = []
        self.child_centers = []
        self.child_rel_centroids = []

        # ASC寸法線・VIAデータ
        self.vcut_dimension_items = []
        self.press_guide_dimension_items = []
        self.via_coords = []
        self.via_defs = {}
        self.vias = []

        # 部品・デカールデータ
        self.components = {}
        self.parttype_decals = {}
        self.decal_pads = {}
        self.decal_pad_defs = {}

        # シルク・テキストデータ
        self.silk_texts = []

        # 各層ガーバーファイル参照
        self.top_silk_file = None
        self.top_mask_file = None
        self.bot_silk_file = None
        self.bot_mask_file = None
        self.top_pattern_file = None
        self.bot_pattern_file = None
        self.top_mm_file = None
        self.bot_mm_file = None
