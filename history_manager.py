"""
history_manager.py
==================
PCB DRC 自動検査ツール用 履歴・バージョン管理・共有・AI学習データ蓄積・共通UIデザインシステムモジュール
"""

import os
import io
import re
import json
import gzip
import uuid
import math
import shutil
import zipfile
import hashlib
import sqlite3
import threading
import contextlib
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any, Tuple

JST = timezone(timedelta(hours=9))

JUDGMENT_LABELS: Dict[str, str] = {
    "UNREVIEWED": "未確認",
    "MUST_FIX": "要修正 (真のNG)",
    "FALSE_POSITIVE": "許容 (誤検知・仕様通り)",
    "WAIVED": "特採 (今回のみ許容)",
    "FIXED": "修正済",
}

# =====================================================================
# 検査・履歴 共通UIデザインシステム（カラートークン・レイアウト定数・共通パーツ）
# =====================================================================
UI_COLORS: Dict[str, str] = {
    "pass": "#16A34A",
    "pass_bg": "#DCFCE7",
    "fail": "#DC2626",
    "fail_bg": "#FEE2E2",
    "skip": "#64748B",
    "skip_bg": "#F1F5F9",
    "accent": "#0052CC",
    "accent_bg": "#E6F4FF",
    "border": "#E2E8F0",
    "surface": "#F8FAFC",
}

UNIFIED_MAP_HEIGHT: int = 640
UNIFIED_PANE_RATIO: List[float] = [7.0, 3.0]


def format_category_tab_label(base_label: str, rule_results: Optional[List[Dict[str, Any]]]) -> str:
    """検査カテゴリの結果に応じてタブ名にステータスアイコンとNG件数を自動付与する"""
    if not rule_results:
        return base_label
    fail_rules = [r for r in rule_results if str(r.get("status", "")).upper() == "FAIL"]
    pass_rules = [r for r in rule_results if str(r.get("status", "")).upper() == "PASS"]
    if fail_rules:
        err_items = sum(len(r.get("errors") or []) for r in fail_rules)
        cnt = err_items if err_items > 0 else len(fail_rules)
        return f"{base_label} ❌ ({cnt})"
    if pass_rules:
        return f"{base_label} ✅"
    return f"{base_label} ⏭️"


def render_unified_kpi_bar(
    overall_status: str,
    fail_rules: int,
    total_err_items: int,
    pass_rules: int,
    skip_rules: int,
    board_width: float = 0.0,
    board_height: float = 0.0,
    panels_x: int = 1,
    panels_y: int = 1,
    prev_summary: Optional[Dict[str, Any]] = None,
    prev_label: str = "前回",
) -> None:
    """検査画面・履歴画面で共通使用する5列KPIサマリーカードを描画する"""
    import streamlit as st

    status_disp = "🟢 PASS" if str(overall_status).upper() == "PASS" else "🔴 FAIL"
    size_disp = (
        f"{board_width:.1f} × {board_height:.1f} mm"
        if (board_width > 0 and board_height > 0)
        else "-"
    )
    panel_sub = f"面付け: {panels_x} × {panels_y}" if (panels_x > 1 or panels_y > 1) else "単品（面付けなし）"

    with st.container(border=True):
        c1, c2, c3, c4, c5 = st.columns([1.15, 1.15, 1.15, 1.15, 1.4])
        if prev_summary:
            p_status = prev_summary.get("overall_status", "-")
            p_fail = int(prev_summary.get("fail_count", 0))
            p_items = int(prev_summary.get("total_error_items", 0))
            d_fail = fail_rules - p_fail
            d_items = total_err_items - p_items

            c1.metric("総合判定", status_disp, delta=f"{prev_label}: {p_status}", delta_color="off")
            c2.metric(
                "NGルール数",
                f"{fail_rules} 件",
                delta=f"{d_fail:+d} 件 ({prev_label}: {p_fail})",
                delta_color="inverse",
            )
            c3.metric(
                "NG箇所数 (合計)",
                f"{total_err_items} 箇所",
                delta=f"{d_items:+d} 箇所 ({prev_label}: {p_items})",
                delta_color="inverse",
            )
            c4.metric("PASS / SKIP", f"{pass_rules} / {skip_rules} 件")
            c5.metric("基板サイズ", size_disp, delta=panel_sub, delta_color="off")
        else:
            c1.metric("総合判定", status_disp)
            c2.metric("NGルール数", f"{fail_rules} 件")
            c3.metric("NG箇所数 (合計)", f"{total_err_items} 箇所")
            c4.metric("PASS / SKIP", f"{pass_rules} / {skip_rules} 件")
            c5.metric("基板サイズ", size_disp, delta=panel_sub, delta_color="off")


def render_top_nav_header(active_page: str = "inspect", page_subtitle: str = "") -> None:
    """
    サイドバーを廃止し、画面最上部に統一デザインCSSと「検査」「履歴」切替ヘッダーバーを描画する。
    """
    import streamlit as st

    st.markdown(
        """
        <style>
        /* サイドバーおよび開閉ボタンを完全に非表示 */
        [data-testid="stSidebar"],
        [data-testid="collapsedControl"],
        [data-testid="stSidebarCollapsedControl"] {
            display: none !important;
        }
        /* メインエリア余白の最適化 */
        .block-container {
            padding-top: 4.0rem !important;
            padding-bottom: 2.0rem !important;
            max-width: 100% !important;
        }
        /* アップロード枠のコンパクト化 */
        [data-testid="stFileUploader"] section {
            padding: 0.65rem 0.85rem !important;
        }
        /* KPIメトリクスカードの視認性統一 */
        [data-testid="stMetricValue"] {
            font-size: 1.35rem !important;
            font-weight: 700 !important;
        }
        [data-testid="stMetricLabel"] p {
            font-size: 0.82rem !important;
            font-weight: 600 !important;
        }
        /* タブ見出しの視認性向上 */
        button[data-baseweb="tab"] p {
            font-weight: 600 !important;
            font-size: 0.92rem !important;
        }
        /* ピル型ステータスバッジ */
        .drc-badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 999px;
            font-size: 0.76rem;
            font-weight: 700;
            line-height: 1.4;
            vertical-align: middle;
        }
        .drc-badge-pass { background: #DCFCE7; color: #166534; border: 1px solid #86EFAC; }
        .drc-badge-fail { background: #FEE2E2; color: #991B1B; border: 1px solid #FCA5A5; }
        .drc-badge-skip { background: #F1F5F9; color: #475569; border: 1px solid #CBD5E1; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    h1, h2, h3 = st.columns([4.2, 0.9, 0.9])
    with h1:
        sub_html = (
            f"<span style='font-size:0.9rem; font-weight:500; color:#64748B; margin-left:0.6rem;'>{page_subtitle}</span>"
            if page_subtitle else ""
        )
        st.markdown(
            f"<div style='font-size:1.55rem; font-weight:800; line-height:1.3; padding-top:0.15rem;'>"
            f"基板 DRC システム{sub_html}</div>",
            unsafe_allow_html=True,
        )
    with h2:
        if st.button(
            "検査",
            type="primary" if active_page == "inspect" else "secondary",
            use_container_width=True,
            key=f"_top_nav_inspect_{active_page}",
        ):
            if active_page != "inspect" and hasattr(st, "switch_page"):
                st.switch_page("app.py")
    with h3:
        if st.button(
            "履歴",
            type="primary" if active_page == "history" else "secondary",
            use_container_width=True,
            key=f"_top_nav_history_{active_page}",
        ):
            if active_page != "history" and hasattr(st, "switch_page"):
                st.switch_page("pages/1_history.py")

    st.markdown("<hr style='margin:0.4rem 0 0.75rem 0;'>", unsafe_allow_html=True)


def apply_common_sidebar_style_and_nav(active_page: str = "inspect") -> None:
    """後方互換用ラッパー（上部ナビゲーションバーを描画）"""
    render_top_nav_header(active_page=active_page)


class StoredUploadFile(io.BytesIO):
    """保存済みZIP内のファイルを UploadedFile 互換で扱うラッパークラス"""
    def __init__(self, data: bytes, name: str):
        super().__init__(data)
        self.name = name
        self.size = len(data)


def increment_revision(rev: str) -> str:
    """リビジョン文字列を自動インクリメント (例: 'Rev.1' -> 'Rev.2', 'v1.0' -> 'v1.1')"""
    rev = (rev or "").strip()
    if not rev:
        return "Rev.2"
    m = re.search(r"(\d+)(?!.*\d)", rev)
    if m:
        num_str = m.group(1)
        next_num = str(int(num_str) + 1)
        if len(num_str) > 1 and num_str.startswith("0"):
            next_num = next_num.zfill(len(num_str))
        return rev[:m.start(1)] + next_num + rev[m.end(1):]
    return f"{rev}_2"


# =====================================================================
# スレッドセーフな Plotly 図面キャプチャ
# =====================================================================
_hook_lock = threading.Lock()
_tls = threading.local()
_orig_plotly_chart = None


def _install_plotly_hook_if_needed():
    global _orig_plotly_chart
    import streamlit as st
    with _hook_lock:
        if _orig_plotly_chart is None:
            _orig_plotly_chart = st.plotly_chart

            def _thread_safe_plotly_wrapper(figure_or_data, *args, **kwargs):
                store = getattr(_tls, "fig_store", None)
                prefix = getattr(_tls, "fig_prefix", "plot")
                if store is not None:
                    idx = getattr(_tls, "fig_idx", 0) + 1
                    _tls.fig_idx = idx
                    key = prefix if idx == 1 else f"{prefix}_{idx}"
                    store[key] = figure_or_data
                return _orig_plotly_chart(figure_or_data, *args, **kwargs)

            st.plotly_chart = _thread_safe_plotly_wrapper


@contextlib.contextmanager
def capture_plotly_figs(fig_store: Dict[str, Any], tab_key: str):
    """viewer.py の描画関数を囲むだけで Plotly Figure をスレッドセーフに収集"""
    _install_plotly_hook_if_needed()
    _tls.fig_store = fig_store
    _tls.fig_prefix = tab_key
    _tls.fig_idx = 0
    try:
        yield fig_store
    finally:
        _tls.fig_store = None
        _tls.fig_prefix = ""
        _tls.fig_idx = 0


# =====================================================================
# JSON シリアライズ補助
# =====================================================================
def _to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "debug_polys":
                continue
            out[str(k)] = _to_json_safe(v)
        return out
    if isinstance(obj, (list, tuple, set)):
        return [_to_json_safe(x) for x in obj]
    if hasattr(obj, "to_dict") and hasattr(obj, "columns"):
        try:
            return obj.to_dict(orient="records")
        except Exception:
            return str(obj)
    if hasattr(obj, "geom_type") and hasattr(obj, "bounds"):
        return {
            "_geom_type": obj.geom_type,
            "bounds": [round(float(b), 4) for b in obj.bounds] if not obj.is_empty else [],
        }
    if hasattr(obj, "item"):
        try:
            return obj.item()
        except Exception:
            pass
    if hasattr(obj, "tolist"):
        try:
            return obj.tolist()
        except Exception:
            pass
    return str(obj)


def _read_upload_bytes(file_obj: Any) -> Optional[Tuple[str, bytes]]:
    if file_obj is None:
        return None
    if isinstance(file_obj, (str, Path)):
        p = Path(file_obj)
        if p.exists() and p.is_file():
            return p.name, p.read_bytes()
        return None
    name = getattr(file_obj, "name", "uploaded.dat")
    if hasattr(file_obj, "getvalue"):
        return name, file_obj.getvalue()
    if hasattr(file_obj, "read"):
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        data = file_obj.read()
        if hasattr(file_obj, "seek"):
            file_obj.seek(0)
        if isinstance(data, str):
            data = data.encode("utf-8")
        return name, data
    return None


def snapshot_uploaded_files(file_map: Dict[str, Any]) -> Dict[str, StoredUploadFile]:
    snap: Dict[str, StoredUploadFile] = {}
    for slot, fobj in (file_map or {}).items():
        info = _read_upload_bytes(fobj)
        if info is not None:
            fname, data = info
            snap[slot] = StoredUploadFile(data, name=fname)
    return snap


def infer_board_code_from_files(uploaded_files: Dict[str, Any]) -> str:
    for slot in ("asc", "outline", "top_pattern", "bot_pattern"):
        info = _read_upload_bytes(uploaded_files.get(slot))
        if info:
            stem = Path(info[0]).stem
            cleaned = re.sub(
                r"[_\-](pt[12]|si[12]|sr[12]|so[12]|mm[12]|ol|outline|top|bot)$",
                "",
                stem,
                flags=re.IGNORECASE,
            )
            return cleaned or stem
    return "UNKNOWN_BOARD"


def _strip_coords_from_err(text: str) -> str:
    s = re.sub(r"\[X=[+-]?[\d.]+,\s*Y=[+-]?[\d.]+\]", "", str(text or ""))
    s = re.sub(r"\(X:[+-]?[\d.]+,\s*Y:[+-]?[\d.]+\)", "", s)
    return " ".join(s.split())


def _extract_referenced_components(cat_key: str, err_text: str, comp_keys: set) -> set:
    """エラー文中の部品RefDesを抽出（面付け添字 _1 除去・C1.0等の面取り表記誤検出防止）"""
    if cat_key == "outline" or not err_text or not comp_keys:
        return set()
    raw_tokens = re.findall(r"(?<![A-Za-z0-9_.])[A-Za-z][A-Za-z0-9_\-]*(?![A-Za-z0-9_]|\.\d)", err_text)
    matched = set()
    for tok in raw_tokens:
        if tok in comp_keys:
            matched.add(tok)
        else:
            base = re.sub(r"_\d+$", "", tok)
            if base in comp_keys:
                matched.add(base)
    return matched


def _component_signature(comp: Any):
    if not isinstance(comp, dict):
        return None
    attrs = comp.get("Attributes") or {}
    norm_attrs = tuple(
        sorted(
            (str(k).strip().lower(), str(v).strip())
            for k, v in attrs.items()
            if str(v).strip()
        )
    )
    try:
        x_val = round(float(comp.get("X", 0.0)), 2)
        y_val = round(float(comp.get("Y", 0.0)), 2)
        ori_val = round(float(comp.get("Ori", 0.0)) % 360.0, 1)
    except (TypeError, ValueError):
        x_val = y_val = ori_val = 0.0
    return (
        str(comp.get("Layer", "")).strip().lower(),
        str(comp.get("Decal", "")).strip(),
        str(comp.get("PartType", "")).strip(),
        x_val,
        y_val,
        ori_val,
        norm_attrs,
    )


def _relevant_slots_for_error(cat_key: str, err_text: str) -> List[str]:
    is_top = "【Top面】" in err_text
    is_bot = "【Bottom面】" in err_text
    if cat_key == "outline":
        return ["outline", "asc"]
    if cat_key == "placement":
        return ["asc", "outline"]
    if cat_key == "silk":
        if is_top:
            return ["asc", "top_silk", "top_mask"]
        if is_bot:
            return ["asc", "bot_silk", "bot_mask"]
        return ["asc", "top_silk", "bot_silk", "top_mask", "bot_mask"]
    if cat_key == "mask":
        if is_top:
            return ["asc", "top_mm", "top_mask"]
        if is_bot:
            return ["asc", "bot_mm", "bot_mask"]
        return ["asc", "top_mm", "bot_mm", "top_mask", "bot_mask"]
    if cat_key == "pattern":
        if is_top:
            return ["asc", "top_pattern", "outline"]
        if is_bot:
            return ["asc", "bot_pattern", "outline"]
        return ["asc", "top_pattern", "bot_pattern", "outline"]
    return ["asc"]


def _hash_file_map(file_map: Optional[Dict[str, Any]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for slot, fobj in (file_map or {}).items():
        info = _read_upload_bytes(fobj)
        if info is not None:
            out[slot] = hashlib.sha256(info[1]).hexdigest()
    return out

def group_jobs_by_board(
    jobs: List[Dict[str, Any]], exclude_job_id: str = ""
) -> Tuple[List[str], Dict[str, List[Dict[str, Any]]]]:
    """
    ジョブ一覧を board_code ごとにグルーピングする。
    - 各機種内のリストは created_at 降順（最新Revが先頭）
    - 機種コードリスト自体も、その機種の最新 created_at 降順
    """
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for j in (jobs or []):
        if exclude_job_id and j.get("job_id") == exclude_job_id:
            continue
        code = str(j.get("board_code") or "").strip() or "UNKNOWN"
        grouped.setdefault(code, []).append(j)

    for code in grouped:
        grouped[code].sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)

    board_codes = sorted(
        grouped.keys(),
        key=lambda c: str(grouped[c][0].get("created_at") or ""),
        reverse=True,
    )
    return board_codes, grouped


def format_job_rev_label(job: Dict[str, Any]) -> str:
    """バージョン選択ドロップダウン用の簡潔なラベルを生成する"""
    rev = str(job.get("revision") or "Rev.1")
    dt = str(job.get("created_at") or "")[:16].replace("T", " ")
    oper = str(job.get("operator") or "-")
    st_tag = "🟢PASS" if job.get("overall_status") == "PASS" else f"🔴NG:{job.get('fail_count', 0)}"
    return f"{rev} ({dt} / {oper} / {st_tag})"

# =====================================================================
# メインクラス: HistoryManager
# =====================================================================
class HistoryManager:
    def __init__(self, base_dir: str = "data_store"):
        self.base_dir = Path(base_dir)
        self.jobs_dir = self.base_dir / "jobs"
        self.raw_blobs_dir = self.base_dir / "raw_blobs"
        self.db_path = self.base_dir / "drc_history.db"

        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.raw_blobs_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id            TEXT PRIMARY KEY,
                    parent_job_id     TEXT NOT NULL DEFAULT '',
                    created_at        TEXT NOT NULL,
                    board_code        TEXT NOT NULL,
                    revision          TEXT NOT NULL DEFAULT 'Rev.1',
                    operator          TEXT NOT NULL DEFAULT '',
                    factory           TEXT NOT NULL DEFAULT '秋田',
                    layer_count       INTEGER NOT NULL DEFAULT 2,
                    board_category    TEXT NOT NULL DEFAULT '',
                    note              TEXT NOT NULL DEFAULT '',
                    input_hash        TEXT NOT NULL DEFAULT '',
                    raw_zip_relpath   TEXT NOT NULL DEFAULT '',
                    job_relpath       TEXT NOT NULL,
                    overall_status    TEXT NOT NULL,
                    pass_count        INTEGER NOT NULL DEFAULT 0,
                    fail_count        INTEGER NOT NULL DEFAULT 0,
                    skip_count        INTEGER NOT NULL DEFAULT 0,
                    total_error_items INTEGER NOT NULL DEFAULT 0,
                    board_width       REAL NOT NULL DEFAULT 0.0,
                    board_height      REAL NOT NULL DEFAULT 0.0,
                    panels_x          INTEGER NOT NULL DEFAULT 1,
                    panels_y          INTEGER NOT NULL DEFAULT 1,
                    component_count   INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_jobs_board_code ON jobs(board_code, created_at ASC);

                CREATE TABLE IF NOT EXISTS error_feedback (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id      TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
                    category    TEXT NOT NULL,
                    rule_name   TEXT NOT NULL,
                    error_index INTEGER NOT NULL,
                    error_text  TEXT NOT NULL,
                    error_x     REAL,
                    error_y     REAL,
                    judgment    TEXT NOT NULL DEFAULT 'UNREVIEWED',
                    reviewer    TEXT NOT NULL DEFAULT '',
                    comment     TEXT NOT NULL DEFAULT '',
                    updated_at  TEXT NOT NULL,
                    UNIQUE(job_id, category, rule_name, error_index)
                );

                CREATE INDEX IF NOT EXISTS idx_feedback_job_id ON error_feedback(job_id);
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "parent_job_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN parent_job_id TEXT NOT NULL DEFAULT ''")
            fb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(error_feedback)").fetchall()}
            if "inherited_from" not in fb_cols:
                conn.execute("ALTER TABLE error_feedback ADD COLUMN inherited_from TEXT NOT NULL DEFAULT ''")

    def load_parent_review_context(self, parent_job_id: str) -> Optional[Dict[str, Any]]:
        """親ジョブのレビュー情報・部品情報・ファイルハッシュを事前読み込みする"""
        if not parent_job_id or not parent_job_id.strip():
            return None
        job = self.get_job(parent_job_id.strip())
        if not job:
            return None

        feedbacks = self.get_job_feedback(parent_job_id.strip())
        candidates = [
            fb for fb in feedbacks
            if (fb.get("judgment") and fb.get("judgment") != "UNREVIEWED")
            or str(fb.get("comment") or "").strip()
        ]
        if not candidates:
            return None

        structured = self.load_structured_data(parent_job_id.strip()) or {}
        parent_files, _ = self.load_raw_files_as_upload_mocks(parent_job_id.strip())
        return {
            "parent_job_id": parent_job_id.strip(),
            "parent_rev": job.get("revision", "前回"),
            "candidates": candidates,
            "components": structured.get("components") or {},
            "file_hashes": _hash_file_map(parent_files),
            "used_parent_ids": set(),
        }

    def compute_inherited_reviews(
        self,
        parent_job_id: str,
        board: Any,
        results_by_category: Dict[str, List[Dict[str, Any]]],
        current_files: Optional[Dict[str, Any]] = None,
        parent_ctx: Optional[Dict[str, Any]] = None,
    ) -> Dict[Tuple[str, str, int], Dict[str, Any]]:
        """
        パターンB 自動引き継ぎ:
        - 該当層ファイルが未変更、またはファイル更新後でも同一エラーかつ対象部品が未変更なら引き継ぐ
        - 前回 FIXED（修正済）だった箇所が再検出された場合は UNREVIEWED に戻し、コメントと再検出フラグを付与
        """
        ctx = parent_ctx if parent_ctx is not None else self.load_parent_review_context(parent_job_id)
        if not ctx:
            return {}

        parent_rev = ctx["parent_rev"]
        parent_comps = ctx["components"]
        parent_hashes = ctx["file_hashes"]
        used_parent_ids = ctx["used_parent_ids"]

        cur_comps = getattr(board, "components", {}) or {}
        cur_hashes = _hash_file_map(current_files)
        all_comp_keys = set(parent_comps.keys()) | set(cur_comps.keys())

        by_rule: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for fb in ctx["candidates"]:
            by_rule.setdefault((fb["category"], fb["rule_name"]), []).append(fb)

        inherited: Dict[Tuple[str, str, int], Dict[str, Any]] = {}

        for cat_key, rule_list in (results_by_category or {}).items():
            for rule in (rule_list or []):
                r_name = rule.get("name", "")
                p_list = by_rule.get((cat_key, r_name))
                if not p_list:
                    continue

                errs = rule.get("errors") or []
                pts = rule.get("error_pts") or []

                for idx, err_msg in enumerate(errs):
                    err_str = str(err_msg)
                    ex = float(pts[idx][0]) if idx < len(pts) and len(pts[idx]) >= 2 else None
                    ey = float(pts[idx][1]) if idx < len(pts) and len(pts[idx]) >= 2 else None

                    matched_fb = None
                    for fb in p_list:
                        if fb["id"] in used_parent_ids:
                            continue
                        if str(fb.get("error_text", "")) == err_str:
                            matched_fb = fb
                            break

                    if matched_fb is None and ex is not None and ey is not None:
                        norm_cur = _strip_coords_from_err(err_str)
                        best_d = 0.021
                        for fb in p_list:
                            if fb["id"] in used_parent_ids:
                                continue
                            fx, fy = fb.get("error_x"), fb.get("error_y")
                            if fx is None or fy is None:
                                continue
                            if _strip_coords_from_err(fb.get("error_text", "")) == norm_cur:
                                d = math.hypot(ex - float(fx), ey - float(fy))
                                if d < best_d:
                                    best_d = d
                                    matched_fb = fb

                    if matched_fb is None:
                        continue

                    rel_slots = _relevant_slots_for_error(cat_key, err_str)
                    files_unchanged = all(
                        parent_hashes.get(sl, "") == cur_hashes.get(sl, "")
                        for sl in rel_slots
                    )

                    if not files_unchanged:
                        ref_comps = _extract_referenced_components(cat_key, err_str, all_comp_keys)
                        comp_changed = any(
                            _component_signature(parent_comps.get(rc)) != _component_signature(cur_comps.get(rc))
                            for rc in ref_comps
                        )
                        if comp_changed:
                            continue

                    used_parent_ids.add(matched_fb["id"])
                    p_judg = matched_fb.get("judgment", "UNREVIEWED")
                    p_cmt = str(matched_fb.get("comment") or "").strip()
                    p_rev_user = str(matched_fb.get("reviewer") or "").strip()

                    if p_judg == "FIXED":
                        inherited[(cat_key, r_name, idx)] = {
                            "judgment": "UNREVIEWED",
                            "comment": p_cmt,
                            "reviewer": p_rev_user,
                            "inherited_from": parent_rev,
                            "reappeared_after_fix": True,
                        }
                    else:
                        inherited[(cat_key, r_name, idx)] = {
                            "judgment": p_judg if p_judg in JUDGMENT_LABELS else "UNREVIEWED",
                            "comment": p_cmt,
                            "reviewer": p_rev_user,
                            "inherited_from": parent_rev,
                            "reappeared_after_fix": False,
                        }

        return inherited

    def save_job(
        self,
        board: Any,
        results_by_category: Dict[str, List[Dict[str, Any]]],
        uploaded_files: Optional[Dict[str, Any]] = None,
        figs: Optional[Dict[str, Any]] = None,
        board_code: str = "",
        revision: str = "Rev.1",
        operator: str = "",
        layer_count: int = 2,
        board_category: str = "",
        params: Optional[Dict[str, Any]] = None,
        note: str = "",
        parent_job_id: str = "",
        initial_reviews: Optional[Dict[Tuple[str, str, int], Dict[str, Any]]] = None,
    ) -> str:
        uploaded_files = uploaded_files or {}
        figs = figs or {}
        now = datetime.now(JST)
        created_iso = now.isoformat(timespec="seconds")

        if not board_code.strip():
            board_code = infer_board_code_from_files(uploaded_files)
        board_code = board_code.strip()
        safe_code = re.sub(r"[^A-Za-z0-9_\-]", "_", board_code)[:32] or "BOARD"

        short_uid = uuid.uuid4().hex[:6]
        job_id = f"{now.strftime('%Y%m%d_%H%M%S')}_{safe_code}_{short_uid}"
        job_dir = self.jobs_dir / job_id
        plots_dir = job_dir / "plots"
        plots_dir.mkdir(parents=True, exist_ok=True)

        factory = getattr(board, "factory", None) or (params or {}).get("factory", "秋田")
        run_params = {
            "offset_x": float(getattr(board, "offset_x", -100.0)),
            "offset_y": float(getattr(board, "offset_y", -100.0)),
            "panels_x": int(getattr(board, "panels_x", 1)),
            "panels_y": int(getattr(board, "panels_y", 1)),
            "vcut_v": len(getattr(board, "v_cuts", []) or []),
            "vcut_h": len(getattr(board, "h_cuts", []) or []),
            "factory": factory,
        }
        if params:
            run_params.update(params)

        input_hash, raw_zip_relpath = self._archive_raw_inputs(uploaded_files, run_params)

        if initial_reviews is None and parent_job_id.strip():
            initial_reviews = self.compute_inherited_reviews(
                parent_job_id.strip(), board, results_by_category, uploaded_files
            )
        init_rev_map = initial_reviews or {}

        pass_cnt = fail_cnt = skip_cnt = total_err_items = 0
        feedback_rows = []

        for cat_key, rule_list in results_by_category.items():
            for r in (rule_list or []):
                st_val = str(r.get("status", "SKIP")).upper()
                if st_val == "PASS":
                    pass_cnt += 1
                elif st_val == "FAIL":
                    fail_cnt += 1
                else:
                    skip_cnt += 1

                r_name = r.get("name", "")
                errs = r.get("errors") or []
                pts = r.get("error_pts") or []
                total_err_items += len(errs)

                for idx, err_msg in enumerate(errs):
                    ex = float(pts[idx][0]) if idx < len(pts) and len(pts[idx]) >= 2 else None
                    ey = float(pts[idx][1]) if idx < len(pts) and len(pts[idx]) >= 2 else None

                    init_fb = init_rev_map.get((cat_key, r_name, idx)) or {}
                    judg_val = init_fb.get("judgment", "UNREVIEWED")
                    if judg_val not in JUDGMENT_LABELS:
                        judg_val = "UNREVIEWED"
                    cmt_val = str(init_fb.get("comment") or "").strip()
                    rev_user_val = str(init_fb.get("reviewer") or "").strip()
                    if not rev_user_val and (judg_val != "UNREVIEWED" or cmt_val):
                        rev_user_val = operator.strip()
                    inh_src = str(init_fb.get("inherited_from") or "").strip()
                    if inh_src and init_fb.get("reappeared_after_fix"):
                        inh_src = f"REAPPEARED:{inh_src}"

                    feedback_rows.append(
                        (
                            job_id, cat_key, r_name, idx, str(err_msg),
                            ex, ey, judg_val, rev_user_val, cmt_val, inh_src, created_iso,
                        )
                    )

        overall_status = "FAIL" if fail_cnt > 0 else "PASS"

        components_dict = getattr(board, "components", {}) or {}
        structured_payload = {
            "schema_version": "1.1",
            "job_meta": {
                "job_id": job_id,
                "parent_job_id": parent_job_id.strip(),
                "created_at": created_iso,
                "board_code": board_code,
                "revision": revision.strip() or "Rev.1",
                "operator": operator.strip(),
                "factory": factory,
                "layer_count": int(layer_count),
                "board_category": board_category.strip(),
                "note": note.strip(),
                "input_hash": input_hash,
                "params": run_params,
            },
            "board_geometry": {
                "width": round(float(getattr(board, "width", 0.0)), 4),
                "height": round(float(getattr(board, "height", 0.0)), 4),
                "min_x": round(float(getattr(board, "min_x", 0.0)), 4),
                "max_x": round(float(getattr(board, "max_x", 0.0)), 4),
                "min_y": round(float(getattr(board, "min_y", 0.0)), 4),
                "max_y": round(float(getattr(board, "max_y", 0.0)), 4),
                "panels_x": int(getattr(board, "panels_x", 1)),
                "panels_y": int(getattr(board, "panels_y", 1)),
                "v_cuts": _to_json_safe(getattr(board, "v_cuts", [])),
                "h_cuts": _to_json_safe(getattr(board, "h_cuts", [])),
                "child_count": len(getattr(board, "child_polys", []) or []),
                "waste_count": len(getattr(board, "waste_polys", []) or []),
                "slit_count": len(getattr(board, "slit_polys", []) or []),
                "child_centers": _to_json_safe(getattr(board, "child_centers", [])),
            },
            "components": _to_json_safe(components_dict),
            "drc_summary": {
                "overall_status": overall_status,
                "pass_count": pass_cnt,
                "fail_count": fail_cnt,
                "skip_count": skip_cnt,
                "total_error_items": total_err_items,
            },
            "drc_results": _to_json_safe(results_by_category),
        }

        structured_path = job_dir / "structured.json.gz"
        with gzip.open(structured_path, "wt", encoding="utf-8", compresslevel=6) as gz:
            json.dump(structured_payload, gz, ensure_ascii=False, indent=2)

        self.save_plotly_figs(job_id, figs, plots_dir=plots_dir)

        job_relpath = str(job_dir.relative_to(self.base_dir))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, parent_job_id, created_at, board_code, revision, operator, factory,
                    layer_count, board_category, note, input_hash, raw_zip_relpath,
                    job_relpath, overall_status, pass_count, fail_count, skip_count,
                    total_error_items, board_width, board_height, panels_x, panels_y,
                    component_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    parent_job_id.strip(),
                    created_iso,
                    board_code,
                    revision.strip() or "Rev.1",
                    operator.strip(),
                    factory,
                    int(layer_count),
                    board_category.strip(),
                    note.strip(),
                    input_hash,
                    raw_zip_relpath,
                    job_relpath,
                    overall_status,
                    pass_cnt,
                    fail_cnt,
                    skip_cnt,
                    total_err_items,
                    round(float(getattr(board, "width", 0.0)), 3),
                    round(float(getattr(board, "height", 0.0)), 3),
                    int(getattr(board, "panels_x", 1)),
                    int(getattr(board, "panels_y", 1)),
                    len(components_dict),
                ),
            )
            if feedback_rows:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO error_feedback (
                        job_id, category, rule_name, error_index, error_text,
                        error_x, error_y, judgment, reviewer, comment, inherited_from, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    feedback_rows,
                )

        return job_id

    def _archive_raw_inputs(
        self, uploaded_files: Dict[str, Any], run_params: Dict[str, Any]
    ) -> Tuple[str, str]:
        collected: List[Tuple[str, str, bytes]] = []
        hasher = hashlib.sha256()

        for slot in sorted(uploaded_files.keys()):
            info = _read_upload_bytes(uploaded_files.get(slot))
            if info is not None:
                fname, data = info
                hasher.update(slot.encode("utf-8"))
                hasher.update(b"\0")
                hasher.update(data)
                collected.append((slot, fname, data))

        if not collected:
            return "", ""

        input_hash = hasher.hexdigest()
        zip_name = f"{input_hash[:20]}.zip"
        zip_path = self.raw_blobs_dir / zip_name
        rel_path = str(zip_path.relative_to(self.base_dir))

        if not zip_path.exists():
            tmp_zip = self.raw_blobs_dir / f".tmp_{uuid.uuid4().hex}.zip"
            manifest = {
                "input_hash": input_hash,
                "default_params": run_params,
                "files": {},
            }
            try:
                with zipfile.ZipFile(tmp_zip, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                    for slot, orig_name, data in collected:
                        arcname = f"{slot}__{Path(orig_name).name}"
                        zf.writestr(arcname, data)
                        manifest["files"][slot] = {
                            "arcname": arcname,
                            "original_name": Path(orig_name).name,
                            "size_bytes": len(data),
                        }
                    zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                os.replace(tmp_zip, zip_path)
            finally:
                if tmp_zip.exists():
                    tmp_zip.unlink(missing_ok=True)

        return input_hash, rel_path

    def save_plotly_figs(
        self, job_id: str, figs: Dict[str, Any], plots_dir: Optional[Path] = None
    ) -> None:
        if not figs:
            return
        if plots_dir is None:
            job = self.get_job(job_id)
            if not job:
                return
            plots_dir = self.base_dir / job["job_relpath"] / "plots"
            plots_dir.mkdir(parents=True, exist_ok=True)

        for key, fig in figs.items():
            if fig is None or not hasattr(fig, "to_json"):
                continue
            safe_key = re.sub(r"[^A-Za-z0-9_\-]", "_", str(key))
            out_file = plots_dir / f"{safe_key}.json.gz"
            with gzip.open(out_file, "wt", encoding="utf-8", compresslevel=6) as gz:
                gz.write(fig.to_json())

    def list_jobs(
        self,
        board_code_query: str = "",
        operator_query: str = "",
        status_filter: str = "ALL",
        factory_filter: str = "ALL",
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        clauses = []
        args: List[Any] = []

        if board_code_query.strip():
            clauses.append("(board_code LIKE ? OR job_id LIKE ? OR note LIKE ?)")
            q = f"%{board_code_query.strip()}%"
            args.extend([q, q, q])
        if operator_query.strip():
            clauses.append("operator LIKE ?")
            args.append(f"%{operator_query.strip()}%")
        if status_filter in ("PASS", "FAIL"):
            clauses.append("overall_status = ?")
            args.append(status_filter)
        if factory_filter and factory_filter != "ALL":
            clauses.append("factory = ?")
            args.append(factory_filter)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT
                j.*,
                (SELECT COUNT(*) FROM error_feedback ef
                 WHERE ef.job_id = j.job_id AND ef.judgment != 'UNREVIEWED') AS reviewed_count
            FROM jobs j
            {where_sql}
            ORDER BY j.created_at DESC
            LIMIT ?
        """
        args.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        return dict(row) if row else None

    def get_revision_history(self, board_code: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT j.*,
                       (SELECT COUNT(*) FROM error_feedback ef
                        WHERE ef.job_id = j.job_id AND ef.judgment != 'UNREVIEWED') AS reviewed_count
                FROM jobs j
                WHERE j.board_code = ?
                ORDER BY j.created_at ASC
                """,
                (board_code.strip(),),
            ).fetchall()
        return [dict(r) for r in rows]

    def load_structured_data(self, job_id: str) -> Optional[Dict[str, Any]]:
        job = self.get_job(job_id)
        if not job:
            return None
        path = self.base_dir / job["job_relpath"] / "structured.json.gz"
        if not path.exists():
            return None
        with gzip.open(path, "rt", encoding="utf-8") as gz:
            return json.load(gz)

    def load_plotly_figs(self, job_id: str) -> Dict[str, Any]:
        import plotly.io as pio

        job = self.get_job(job_id)
        if not job:
            return {}
        plots_dir = self.base_dir / job["job_relpath"] / "plots"
        if not plots_dir.exists():
            return {}

        figs: Dict[str, Any] = {}
        for gz_file in sorted(plots_dir.glob("*.json.gz")):
            key = gz_file.name[: -len(".json.gz")]
            with gzip.open(gz_file, "rt", encoding="utf-8") as gz:
                figs[key] = pio.from_json(gz.read())
        return figs

    def load_raw_files_as_upload_mocks(
        self, job_id: str
    ) -> Tuple[Dict[str, StoredUploadFile], Dict[str, Any]]:
        job = self.get_job(job_id)
        if not job or not job.get("raw_zip_relpath"):
            return {}, {}

        zip_path = self.base_dir / job["raw_zip_relpath"]
        if not zip_path.exists():
            return {}, {}

        restored_files: Dict[str, StoredUploadFile] = {}
        default_params: Dict[str, Any] = {}

        with zipfile.ZipFile(zip_path, mode="r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            default_params = manifest.get("default_params", {})
            for slot, meta in manifest.get("files", {}).items():
                raw_bytes = zf.read(meta["arcname"])
                restored_files[slot] = StoredUploadFile(raw_bytes, name=meta["original_name"])

        return restored_files, default_params

    def get_raw_zip_bytes(self, job_id: str) -> Optional[Tuple[str, bytes]]:
        job = self.get_job(job_id)
        if not job or not job.get("raw_zip_relpath"):
            return None
        zip_path = self.base_dir / job["raw_zip_relpath"]
        if not zip_path.exists():
            return None
        dl_name = f"{job['board_code']}_{job['revision']}_{job_id[:15]}_raw.zip"
        return dl_name, zip_path.read_bytes()

    def get_job_feedback(self, job_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM error_feedback WHERE job_id = ? ORDER BY category, rule_name, error_index",
                (job_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_error_feedback(
        self, feedback_id: int, judgment: str, reviewer: str = "", comment: str = ""
    ) -> None:
        if judgment not in JUDGMENT_LABELS:
            raise ValueError(f"Invalid judgment: {judgment}")
        now_iso = datetime.now(JST).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE error_feedback
                SET judgment = ?, reviewer = ?, comment = ?, inherited_from = '', updated_at = ?
                WHERE id = ?
                """,
                (judgment, reviewer.strip(), comment.strip(), now_iso, int(feedback_id)),
            )

    def export_ai_training_jsonl(self, output_path: str = "data_store/ai_dataset.jsonl") -> int:
        out_file = Path(output_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)

        with self._connect() as conn:
            all_jobs = [dict(r) for r in conn.execute("SELECT * FROM jobs ORDER BY created_at ASC").fetchall()]

        next_job_map: Dict[str, Optional[str]] = {}
        by_board: Dict[str, List[Dict[str, Any]]] = {}
        for j in all_jobs:
            by_board.setdefault(j["board_code"], []).append(j)
        for _, seq in by_board.items():
            for i, j in enumerate(seq):
                next_job_map[j["job_id"]] = seq[i + 1]["job_id"] if i + 1 < len(seq) else None

        child_by_parent: Dict[str, List[str]] = {}
        for j in all_jobs:
            p_id = j.get("parent_job_id", "")
            if p_id:
                child_by_parent.setdefault(p_id, []).append(j["job_id"])

        count = 0
        with out_file.open("w", encoding="utf-8") as f:
            for j in all_jobs:
                jid = j["job_id"]
                structured = self.load_structured_data(jid) or {}
                feedbacks = self.get_job_feedback(jid)
                explicit_children = child_by_parent.get(jid, [])
                record = {
                    "job_id": jid,
                    "parent_job_id": j.get("parent_job_id", ""),
                    "next_revision_job_id": explicit_children[-1] if explicit_children else next_job_map.get(jid),
                    "raw_zip_relpath": j.get("raw_zip_relpath", ""),
                    "structured": structured,
                    "human_feedback": feedbacks,
                }
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1
        return count

    def delete_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False

        raw_rel = job.get("raw_zip_relpath", "")
        job_dir = self.base_dir / job["job_relpath"]

        with self._connect() as conn:
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            remaining_refs = 0
            if raw_rel:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM jobs WHERE raw_zip_relpath = ?", (raw_rel,)
                ).fetchone()
                remaining_refs = row["cnt"] if row else 0

        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)

        if raw_rel and remaining_refs == 0:
            raw_path = self.base_dir / raw_rel
            if raw_path.exists():
                raw_path.unlink(missing_ok=True)

        return True

    def get_storage_stats(self) -> Dict[str, Any]:
        def _dir_size(p: Path) -> int:
            return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0

        with self._connect() as conn:
            total_jobs = conn.execute("SELECT COUNT(*) AS cnt FROM jobs").fetchone()["cnt"]

        raw_bytes = _dir_size(self.raw_blobs_dir)
        jobs_bytes = _dir_size(self.jobs_dir)
        db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        total_mb = (raw_bytes + jobs_bytes + db_bytes) / (1024 * 1024)

        return {
            "total_jobs": total_jobs,
            "raw_mb": round(raw_bytes / (1024 * 1024), 2),
            "jobs_mb": round(jobs_bytes / (1024 * 1024), 2),
            "total_mb": round(total_mb, 2),
        }