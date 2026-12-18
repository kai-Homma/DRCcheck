"""
assembly/dxf_builder.py
=======================
外部CADライブラリ不要の AutoCAD R12 (AC1009) 互換 DXF ビルダー
- 通常線（変更なし）: 黒色 (ACI 7)
- 更新・差分線: 青色 (ACI 5)
"""

import math


class DxfR12Builder:
    def __init__(self):
        self.layers = {"0": 7}
        self.entities = []
        self.min_x = float("inf")
        self.min_y = float("inf")
        self.max_x = float("-inf")
        self.max_y = float("-inf")

    def add_layer(self, name: str, aci_color: int = 7):
        self.layers[name] = aci_color

    def _track_pt(self, x: float, y: float):
        if x < self.min_x:
            self.min_x = x
        if y < self.min_y:
            self.min_y = y
        if x > self.max_x:
            self.max_x = x
        if y > self.max_y:
            self.max_y = y

    def add_line(self, layer: str, x1: float, y1: float, x2: float, y2: float, aci_color: int = 7):
        if math.hypot(x2 - x1, y2 - y1) < 1e-5:
            return
        self._track_pt(x1, y1)
        self._track_pt(x2, y2)
        self.entities.extend([
            "0", "LINE",
            "8", layer,
            "62", str(aci_color),
            "10", f"{x1:.4f}",
            "20", f"{y1:.4f}",
            "30", "0.0",
            "11", f"{x2:.4f}",
            "21", f"{y2:.4f}",
            "31", "0.0",
        ])

    def add_polyline_segments(self, layer: str, coords: list, aci_color: int = 7):
        for i in range(len(coords) - 1):
            self.add_line(
                layer,
                coords[i][0],
                coords[i][1],
                coords[i + 1][0],
                coords[i + 1][1],
                aci_color=aci_color,
            )

    def add_circle(self, layer: str, cx: float, cy: float, r: float, aci_color: int = 7):
        if r < 1e-5:
            return
        self._track_pt(cx - r, cy - r)
        self._track_pt(cx + r, cy + r)
        self.entities.extend([
            "0", "CIRCLE",
            "8", layer,
            "62", str(aci_color),
            "10", f"{cx:.4f}",
            "20", f"{cy:.4f}",
            "30", "0.0",
            "40", f"{r:.4f}",
        ])

    def add_text(
        self,
        layer: str,
        text: str,
        x: float,
        y: float,
        height: float = 0.8,
        rot_deg: float = 0.0,
        aci_color: int = 7,
    ):
        clean_txt = str(text).replace("\r", " ").replace("\n", " ").strip()
        if not clean_txt:
            return
        self._track_pt(x, y)
        y_pos = y - height * 0.5
        self.entities.extend([
            "0", "TEXT",
            "8", layer,
            "62", str(aci_color),
            "10", f"{x:.4f}",
            "20", f"{y_pos:.4f}",
            "30", "0.0",
            "40", f"{height:.4f}",
            "1", clean_txt,
            "50", f"{rot_deg:.2f}",
            "7", "STANDARD",
            "72", "1",
            "11", f"{x:.4f}",
            "21", f"{y_pos:.4f}",
            "31", "0.0",
        ])

    def to_bytes(self) -> bytes:
        ext_min_x = 0.0 if self.min_x == float("inf") else self.min_x
        ext_min_y = 0.0 if self.min_y == float("inf") else self.min_y
        ext_max_x = 100.0 if self.max_x == float("-inf") else self.max_x
        ext_max_y = 100.0 if self.max_y == float("-inf") else self.max_y

        out = [
            "0", "SECTION",
            "2", "HEADER",
            "9", "$ACADVER",
            "1", "AC1009",
            "9", "$EXTMIN",
            "10", f"{ext_min_x:.4f}",
            "20", f"{ext_min_y:.4f}",
            "30", "0.0",
            "9", "$EXTMAX",
            "10", f"{ext_max_x:.4f}",
            "20", f"{ext_max_y:.4f}",
            "30", "0.0",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "TABLES",
            "0", "TABLE",
            "2", "LTYPE",
            "70", "1",
            "0", "LTYPE",
            "2", "CONTINUOUS",
            "70", "0",
            "3", "Solid line",
            "72", "65",
            "73", "0",
            "40", "0.0",
            "0", "ENDTAB",
            "0", "TABLE",
            "2", "LAYER",
            "70", str(len(self.layers)),
        ]
        for lname, color in self.layers.items():
            out.extend([
                "0", "LAYER",
                "2", lname,
                "70", "0",
                "62", str(color),
                "6", "CONTINUOUS",
            ])
        out.extend([
            "0", "ENDTAB",
            "0", "TABLE",
            "2", "STYLE",
            "70", "1",
            "0", "STYLE",
            "2", "STANDARD",
            "70", "0",
            "40", "0.0",
            "41", "1.0",
            "50", "0.0",
            "71", "0",
            "42", "2.5",
            "3", "txt",
            "4", "",
            "0", "ENDTAB",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "BLOCKS",
            "0", "ENDSEC",
            "0", "SECTION",
            "2", "ENTITIES",
        ])
        out.extend(self.entities)
        out.extend([
            "0", "ENDSEC",
            "0", "EOF",
            "",
        ])
        return "\r\n".join(out).encode("cp932", errors="replace")
