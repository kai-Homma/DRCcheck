class BoardData:
    """基板の全情報を統合管理するデータモデル"""
    def __init__(self):
        # メタデータ
        self.multiplier = 1.0
        self.offset_x = 0.0
        self.offset_y = 0.0
        self.panels_x = 1
        self.panels_y = 1
        self.asc_raw_text = ""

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
        self.child_centers = []
        self.child_rel_centroids = []

        # 部品データ
        self.components = {}
        self.parttype_decals = {}
        self.decal_pads = {}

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