"""
history_manager.py
==================
PCB DRC 自動検査ツール用 履歴・バージョン管理・共有・AI学習データ蓄積モジュール
"""

import os
import io
import re
import json
import gzip
import uuid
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

def apply_common_sidebar_style_and_nav() -> None:
    """
    サイドバーの文字重なりを防ぎつつ適度にコンパクト化し、
    最上部のページ切替ナビゲーションを「検査」「履歴」表示に統一する。
    """
    import streamlit as st

    st.markdown(
        """
        <style>
        /* デフォルトの英語ページナビ (app / history) を非表示 */
        [data-testid="stSidebarNav"] {
            display: none !important;
        }
        /* サイドバー上部の余白を適度に調整 */
        [data-testid="stSidebarHeader"] {
            height: 1.75rem !important;
            min-height: 1.75rem !important;
            padding: 0.35rem 0.75rem 0 0.75rem !important;
        }
        [data-testid="stSidebarUserContent"] {
            padding-top: 0.5rem !important;
            padding-bottom: 1.0rem !important;
        }
        /* 要素間の縦間隔（詰めすぎず重ならない間隔） */
        [data-testid="stSidebar"] [data-testid="stVerticalBlock"] {
            gap: 0.65rem !important;
        }
        /* Streamlit標準の負マージン(-1rem)をリセットして文字重なりを防止 */
        [data-testid="stSidebar"] .stMarkdown,
        [data-testid="stSidebar"] [data-testid="stMarkdown"],
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] {
            margin-bottom: 0 !important;
        }
        [data-testid="stSidebar"] [data-testid="stMarkdownContainer"] > p {
            margin-bottom: 0 !important;
        }
        /* 区切り線(hr)の上下余白 */
        [data-testid="stSidebar"] hr {
            margin: 0.25rem 0 !important;
        }
        /* 最上部「検査」「履歴」ナビリンクを大きく強調 */
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] {
            padding: 0.45rem 0.75rem !important;
            border-radius: 0.45rem !important;
        }
        [data-testid="stSidebar"] [data-testid="stPageLink-NavLink"] p {
            font-size: 1.15rem !important;
            font-weight: 700 !important;
            letter-spacing: 0.05em !important;
        }
        /* セクション見出し */
        .sb-sec-title {
            font-size: 0.95rem;
            font-weight: 700;
            margin: 0.1rem 0 0.1rem 0 !important;
            line-height: 1.4;
        }
        /* 各入力項目のラベル余白 */
        [data-testid="stSidebar"] [data-testid="stWidgetLabel"] {
            margin-bottom: 0.25rem !important;
            min-height: 1.25rem !important;
        }
        [data-testid="stSidebar"] [data-testid="stWidgetLabel"] p {
            font-size: 0.85rem !important;
        }
        /* アップロード枠の縦伸び防止 */
        [data-testid="stFileUploader"] section {
            padding: 0.55rem 0.7rem !important;
            max-height: 105px;
            overflow-y: auto;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    with st.sidebar:
        if hasattr(st, "page_link"):
            st.page_link("app.py", label="検査", use_container_width=True)
            st.page_link("pages/1_history.py", label="履歴", use_container_width=True)
        else:
            nc1, nc2 = st.columns(2)
            with nc1:
                if st.button("検査", use_container_width=True, key="_nav_btn_app"):
                    st.switch_page("app.py")
            with nc2:
                if st.button("履歴", use_container_width=True, key="_nav_btn_hist"):
                    st.switch_page("pages/1_history.py")
        st.markdown("---")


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
# スレッドセーフな Plotly 図面キャプチャ (viewer.py 無改造で保存可能)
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
    """
    Streamlitの再実行(rerun)を跨いでも安全に保持できるよう、
    アップロード済みファイルをメモリ上の StoredUploadFile にスナップショット化する。
    """
    snap: Dict[str, StoredUploadFile] = {}
    for slot, fobj in (file_map or {}).items():
        info = _read_upload_bytes(fobj)
        if info is not None:
            fname, data = info
            snap[slot] = StoredUploadFile(data, name=fname)
    return snap


def infer_board_code_from_files(uploaded_files: Dict[str, Any]) -> str:
    """アップロードされたASCまたはガーバーファイル名から基板型番を自動推定"""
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
                    feedback_rows.append(
                        (job_id, cat_key, r_name, idx, str(err_msg), ex, ey, "UNREVIEWED", "", "", created_iso)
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
                        error_x, error_y, judgment, reviewer, comment, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        """同一基板型番(board_code)のバージョン履歴を古い順(Rev.1 -> Rev.2 -> ...)で取得"""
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
                SET judgment = ?, reviewer = ?, comment = ?, updated_at = ?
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