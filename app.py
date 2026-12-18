import re
import uuid
from pathlib import Path
import streamlit as st
import streamlit.components.v1 as components
import pandas as pd

from data_parser import build_board_data
from rules.rule_outline import run_all_outline_rules
from rules.rule_placement import run_all_placement_rules
from rules.rule_silk import run_all_silk_rules
from rules.rule_mask import run_all_mask_rules
from rules.rule_pattern import run_all_pattern_rules
from gerber_viewer import display_gerber_viewer

from viewer import (
    display_extracted_data,
    display_outline_results,
    display_placement_results,
    display_silk_results,
    display_mask_results,
    display_pattern_results,
)

from config import (
    DEFAULT_DATA_STORE_DIR,
    FACTORIES,
    DEFAULT_FACTORY,
    LAYER_COUNT_OPTIONS,
    DEFAULT_LAYER_COUNT,
    BOARD_CATEGORY_OPTIONS,
    DEFAULT_BOARD_CATEGORY,
    DEFAULT_OFFSET_X,
    DEFAULT_OFFSET_Y,
    DEFAULT_PANELS_X,
    DEFAULT_PANELS_Y,
    DEFAULT_VCUT_V,
    DEFAULT_VCUT_H,
    UPLOAD_ALLOWED_EXTENSIONS,
    LAYER_FILE_TOKENS,
)
from ui_components import (
    render_top_nav_header,
    format_category_tab_label,
    render_tab_nav_bar,
)
from history_manager import (
    HistoryManager,
    capture_plotly_figs,
    snapshot_uploaded_files,
    infer_board_code_from_files,
    increment_revision,
    group_jobs_by_board,
    format_job_rev_label,
)
st.set_page_config(layout="wide", page_title="DRCチェッカー - 検査", initial_sidebar_state="collapsed")

# 共有URL (?job_id=xxx) がトップページに直接アクセスされた場合は履歴ページへ自動転送
if hasattr(st, "query_params") and st.query_params.get("job_id"):
    if hasattr(st, "switch_page"):
        st.switch_page("pages/1_history.py")

hm = HistoryManager(base_dir=DEFAULT_DATA_STORE_DIR)

# サイドバー廃止・最上部「検査」「履歴」切替ヘッダーバー表示
render_top_nav_header(active_page="inspect", page_subtitle="新規検査・バージョン更新チェック")


def _match_layer_token(stem: str, tokens: list[str]) -> bool:
    """
    拡張子を除いたファイル名(stem)の末尾、または区切り文字(_ / -)単位で層コードに一致するか判定する。
    例: mm1.pho / BM220_mm1.pho / mm1_rev2.pho -> True
        mm1dm.pho / BM220_sold.gbr -> False
    """
    for tok in tokens:
        if stem.endswith(tok):
            return True
        if re.search(rf"(?:^|[_\-]){re.escape(tok)}(?:$|[_\-])", stem):
            return True
    return False


# 旧バージョンの基板種別表記から現行プルダウン選択肢への互換マッピング
_LEGACY_BOARD_CATEGORY_MAP = {
    "制御系": "制御",
}


def _normalize_board_category(raw_cat: str) -> str:
    """履歴・再検査で引き継いだ基板種別を現行選択肢へ正規化する。"""
    val = str(raw_cat or "").strip()
    if not val:
        return DEFAULT_BOARD_CATEGORY
    if val in BOARD_CATEGORY_OPTIONS:
        return val
    mapped = _LEGACY_BOARD_CATEGORY_MAP.get(val)
    if mapped and mapped in BOARD_CATEGORY_OPTIONS:
        return mapped
    return "その他" if "その他" in BOARD_CATEGORY_OPTIONS else DEFAULT_BOARD_CATEGORY


def _detect_layer_count(board_data, files_snap: dict, pt_layers: dict, recheck_ctx: dict | None) -> tuple[int, str]:
    """
    基板層数を自動検出する。
    優先順位:
      1. ASCファイル (*PCB* MAXIMUMLAYER)
      2. 投入・流用されたパターン層ファイル群 (pt番号 / inner_pt* / 表裏パターン)
      3. ベース機種の登録層数 (改訂版・流用時)
      4. 規定デフォルト層数 (DEFAULT_LAYER_COUNT)
    """
    asc_max_layer = getattr(board_data, "max_layer", None)
    if asc_max_layer is None and getattr(board_data, "asc_parsed", None):
        asc_max_layer = board_data.asc_parsed.get("max_layer")
    if isinstance(asc_max_layer, int) and asc_max_layer > 0:
        return asc_max_layer, "ASC (MAXIMUMLAYER)"

    max_pt_num = max(pt_layers.keys()) if pt_layers else 0
    inner_nums = []
    for k, v in (files_snap or {}).items():
        if k.startswith("inner_pt") and v is not None:
            m_num = re.search(r"(\d+)$", k)
            if m_num:
                inner_nums.append(int(m_num.group(1)))

    has_top_pt = bool((files_snap or {}).get("top_pattern"))
    has_bot_pt = bool((files_snap or {}).get("bot_pattern"))

    if inner_nums:
        slot_layers = max(max(inner_nums) + 1, len(inner_nums) + 2)
    elif has_top_pt and has_bot_pt:
        slot_layers = 2
    elif has_top_pt or has_bot_pt:
        slot_layers = 1
    else:
        slot_layers = 0

    inferred_from_files = max(max_pt_num, slot_layers)
    if inferred_from_files > 0:
        src_label = "パターンファイル名" if max_pt_num >= slot_layers and max_pt_num > 0 else "パターン層構成"
        return inferred_from_files, src_label

    if recheck_ctx and recheck_ctx.get("layer_count"):
        return int(recheck_ctx["layer_count"]), "ベース機種設定"

    return int(DEFAULT_LAYER_COUNT), "初期値"


def _has_asc_ready() -> bool:
    """検査開始ボタン押下時点で、新規投入またはベース流用のASCファイルが存在するか判定する。"""
    up_list = st.session_state.get("insp_file_uploader") or []
    if any(str(getattr(f, "name", "")).lower().endswith(".asc") for f in up_list):
        return True
    rc = st.session_state.get("recheck_context") or {}
    if (rc.get("prev_files") or {}).get("asc") is not None:
        return True
    return False


def _on_start_inspection() -> None:
    """「▶ 検査開始」ボタンの on_click コールバック。expander 描画前に状態更新して即時折りたたみを実現する。"""
    run_id = uuid.uuid4().hex[:8]
    has_asc = _has_asc_ready()
    was_expanded = bool(st.session_state.get("_prev_settings_expanded", True))
    st.session_state["trigger_new_run"] = True
    st.session_state["_has_asc_for_run"] = has_asc
    st.session_state["insp_run_id"] = run_id
    st.session_state["draft_reviews"] = {}
    st.session_state["_insp_review_ver"] = 0
    st.session_state.pop("inspection_cache", None)
    st.session_state.pop("saved_job_id", None)
    # 前回 expanded=True -> 今回 expanded=False の遷移は Streamlit 標準動作で閉じるため JS は実行しない。
    # 前回すでに expanded=False でユーザーが手動再展開していた場合のみ DOM 側で閉じる。
    if has_asc and not was_expanded:
        st.session_state["_collapse_expander_run_id"] = run_id
    else:
        st.session_state.pop("_collapse_expander_run_id", None)


def _collapse_settings_expander_if_open(run_id: str) -> None:
    """
    2回目以降の再検査（手動で設定枠を開き直した直後）でも確実に折りたたまれるよう、
    aria-expanded と展開ボディの実表示高さで「本当に開いている」場合のみ summary をクリックして閉じる。
    ※ Streamlit の <details> は閉じた状態でも open 属性が残る版があるため details.open は使用しない。
    """
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(run_id or ""))
    components.html(
        f"""
        <script>
        (function() {{
          // run_id: {safe_id}
          try {{
            const doc = window.parent.document;
            const collapse = () => {{
              const expanders = doc.querySelectorAll('[data-testid="stExpander"]');
              for (const exp of expanders) {{
                const summary = exp.querySelector('summary');
                if (summary && summary.textContent && summary.textContent.includes('検査データ・条件設定')) {{
                  const ariaExpanded = summary.getAttribute('aria-expanded');
                  const detailsBody = exp.querySelector('[data-testid="stExpanderDetails"]');
                  if (ariaExpanded === 'false') {{
                    break;
                  }}
                  const isOpen = detailsBody
                    ? detailsBody.getBoundingClientRect().height > 0
                    : ariaExpanded === 'true';
                  if (isOpen) {{
                    summary.click();
                  }}
                  break;
                }}
              }}
            }};
            window.requestAnimationFrame(() => window.setTimeout(collapse, 80));
          }} catch (e) {{}}
        }})();
        </script>
        """,
        height=0,
    )


# =========================================================
# ベース機種選択（新規 / 過去機種から改訂版・流用）＆ 検査データ・条件設定
# =========================================================
if st.session_state.pop("_reset_base_selector", False):
    st.session_state["insp_base_board"] = "NONE"
    st.session_state.pop("insp_base_rev_jid", None)
    st.session_state["insp_base_mode"] = "revision"
    st.session_state.pop("_synced_base_jid", None)

all_hist_jobs = hm.list_jobs(limit=None, include_review_counts=False)
avail_board_codes, grouped_boards = group_jobs_by_board(all_hist_jobs)

# 履歴ページ「修正版を再検査」から遷移してきた場合はセレクタへ初期同期
incoming_ctx = st.session_state.get("recheck_context")
if incoming_ctx and incoming_ctx.get("parent_job_id"):
    inc_jid = incoming_ctx["parent_job_id"]
    inc_code = str(incoming_ctx.get("board_code") or "").strip()
    if st.session_state.get("_synced_base_jid") != inc_jid and inc_code in grouped_boards:
        st.session_state["insp_base_board"] = inc_code
        st.session_state["insp_base_rev_jid"] = inc_jid
        st.session_state["insp_base_mode"] = incoming_ctx.get("mode", "revision")
        st.session_state["_synced_base_jid"] = inc_jid

is_running_or_cached = (
    bool(st.session_state.get("trigger_new_run") and st.session_state.get("_has_asc_for_run"))
    or ("inspection_cache" in st.session_state)
)
settings_expanded = not is_running_or_cached
st.session_state["_prev_settings_expanded"] = settings_expanded

with st.expander("検査データ・条件設定", expanded=settings_expanded):
    board_opts = ["NONE"] + avail_board_codes
    if st.session_state.get("insp_base_board") not in board_opts:
        st.session_state["insp_base_board"] = "NONE"

    b_c1, b_c2, b_c3 = st.columns([2.2, 2.0, 1.8])
    with b_c1:
        sel_base_board = st.selectbox(
            "過去機種をベースにする（改訂版・流用）",
            options=board_opts,
            format_func=lambda c: (
                "新規検査（ベース機種なし）"
                if c == "NONE"
                else f"{c} （全{len(grouped_boards[c])}版 / 最新: {grouped_boards[c][0].get('revision', '')}）"
            ),
            key="insp_base_board",
        )

    sel_base_jid = None
    sel_base_mode = "revision"

    if sel_base_board != "NONE" and sel_base_board in grouped_boards:
        ver_jobs = grouped_boards[sel_base_board]
        ver_jids = [j["job_id"] for j in ver_jobs]
        ver_map = {j["job_id"]: j for j in ver_jobs}

        if st.session_state.get("insp_base_rev_jid") not in ver_jids:
            st.session_state["insp_base_rev_jid"] = ver_jids[0]

        with b_c2:
            sel_base_jid = st.selectbox(
                "ベースにするバージョン",
                options=ver_jids,
                format_func=lambda jid: format_job_rev_label(ver_map[jid]),
                key="insp_base_rev_jid",
            )
        with b_c3:
            sel_base_mode = st.radio(
                "作成区分",
                options=["revision", "reuse"],
                format_func=lambda m: "改訂版（同型番・次Rev）" if m == "revision" else "流用（別型番・Rev.1）",
                horizontal=True,
                key="insp_base_mode",
            )

        cur_ctx = st.session_state.get("recheck_context")
        if not cur_ctx or cur_ctx.get("parent_job_id") != sel_base_jid:
            sel_job = ver_map[sel_base_jid]
            prev_files_mock, saved_params = hm.load_raw_files_as_upload_mocks(sel_base_jid)
            prev_st = hm.load_structured_data(sel_base_jid) or {}
            prev_meta = prev_st.get("job_meta") or {}
            merged_params = dict(prev_meta.get("params") or {})
            merged_params.update(saved_params or {})
            prev_rev = sel_job.get("revision", "Rev.1")

            cur_ctx = {
                "parent_job_id": sel_base_jid,
                "board_code": sel_base_board,
                "prev_revision": prev_rev,
                "next_revision": increment_revision(prev_rev),
                "operator": sel_job.get("operator", ""),
                "layer_count": sel_job.get("layer_count", DEFAULT_LAYER_COUNT),
                "board_category": sel_job.get("board_category", DEFAULT_BOARD_CATEGORY),
                "params": merged_params,
                "prev_summary": prev_st.get("drc_summary") or {},
                "prev_files": prev_files_mock,
                "mode": sel_base_mode,
            }
            st.session_state["recheck_context"] = cur_ctx
            st.session_state["_synced_base_jid"] = sel_base_jid
        else:
            cur_ctx["mode"] = sel_base_mode
    else:
        if st.session_state.get("recheck_context") is not None:
            st.session_state.pop("recheck_context", None)
            st.session_state.pop("_synced_base_jid", None)

    recheck_ctx = st.session_state.get("recheck_context")
    default_params = (recheck_ctx or {}).get("params", {})
    ctx_sig = (recheck_ctx or {}).get("parent_job_id") or "new"

    def_offset_x = float(default_params.get("offset_x", DEFAULT_OFFSET_X))
    def_offset_y = float(default_params.get("offset_y", DEFAULT_OFFSET_Y))
    def_panels_x = int(default_params.get("panels_x", DEFAULT_PANELS_X))
    def_panels_y = int(default_params.get("panels_y", DEFAULT_PANELS_Y))
    def_vcut_v = int(default_params.get("vcut_v", DEFAULT_VCUT_V))
    def_vcut_h = int(default_params.get("vcut_h", DEFAULT_VCUT_H))
    def_factory = default_params.get("factory", DEFAULT_FACTORY)
    factory_list = list(FACTORIES)
    factory_idx = factory_list.index(def_factory) if def_factory in factory_list else 0

    if recheck_ctx:
        mode_disp = (
            f"改訂版 (`{recheck_ctx['board_code']}` {recheck_ctx['prev_revision']} → **{recheck_ctx['next_revision']}**)"
            if recheck_ctx.get("mode", "revision") == "revision"
            else f"流用ベース (`{recheck_ctx['board_code']}` {recheck_ctx['prev_revision']} → 新規型番 **Rev.1**)"
        )
        st.caption(f"📌 {mode_disp} ｜ 未投入の層はベース機種のファイルを自動流用します（変更した層のみアップロード可）。")

    st.markdown("<hr style='margin:0.4rem 0 0.65rem 0;'>", unsafe_allow_html=True)

    cfg_left, cfg_right = st.columns([1.45, 1.55])

    with cfg_left:
        uploaded_files = st.file_uploader(
            "設計データ群（.asc / .pho / .gbr / .drl 等をまとめてドラッグ＆ドロップ）",
            type=UPLOAD_ALLOWED_EXTENSIONS,
            accept_multiple_files=True,
            key="insp_file_uploader",
        )

    with cfg_right:
        p_c1, p_c2, p_c3, p_c4 = st.columns(4)
        with p_c1:
            offset_x = st.number_input("オフセット X (mm)", value=def_offset_x, step=1.0, format="%.1f", key=f"inp_ox_{ctx_sig}")
            offset_y = st.number_input("オフセット Y (mm)", value=def_offset_y, step=1.0, format="%.1f", key=f"inp_oy_{ctx_sig}")
        with p_c2:
            panels_x = st.number_input("面付け数 (X)", min_value=1, value=def_panels_x, step=1, key=f"inp_px_{ctx_sig}")
            panels_y = st.number_input("面付け数 (Y)", min_value=1, value=def_panels_y, step=1, key=f"inp_py_{ctx_sig}")
        with p_c3:
            vcut_v = st.number_input("Vカット (縦)", min_value=0, value=def_vcut_v, step=1, key=f"inp_vv_{ctx_sig}")
            vcut_h = st.number_input("Vカット (横)", min_value=0, value=def_vcut_h, step=1, key=f"inp_vh_{ctx_sig}")
        with p_c4:
            factory = st.radio("製造工場", factory_list, index=factory_idx, horizontal=True, key=f"inp_fac_{ctx_sig}")
            st.write("")
            st.button(
                "▶ 検査開始",
                type="primary",
                use_container_width=True,
                on_click=_on_start_inspection,
            )

    # ファイル自動振り分け（stem末尾・区切り文字判定で mm1dm 等の派生図面誤認識を防止）
    slot_files = {
        "asc": None,
        "top_silk": None,
        "top_mask": None,
        "bot_silk": None,
        "bot_mask": None,
        "top_pattern": None,
        "bot_pattern": None,
        "outline": None,
        "top_mm": None,
        "bot_mm": None,
        "drill": None,
    }

    pt_layers = {}

    if uploaded_files:
        for f in uploaded_files:
            name = f.name.lower()
            stem = Path(name).stem

            if name.endswith(".asc"):
                slot_files["asc"] = f
            elif name.endswith(".drl"):
                slot_files["drill"] = f
            elif name.endswith(".gtp") or _match_layer_token(stem, LAYER_FILE_TOKENS["top_mm"]):
                slot_files["top_mm"] = f
            elif name.endswith(".gbp") or _match_layer_token(stem, LAYER_FILE_TOKENS["bot_mm"]):
                slot_files["bot_mm"] = f
            elif name.endswith(".gto") or _match_layer_token(stem, LAYER_FILE_TOKENS["top_silk"]):
                slot_files["top_silk"] = f
            elif name.endswith(".gts") or _match_layer_token(stem, LAYER_FILE_TOKENS["top_mask"]):
                slot_files["top_mask"] = f
            elif name.endswith(".gbo") or _match_layer_token(stem, LAYER_FILE_TOKENS["bot_silk"]):
                slot_files["bot_silk"] = f
            elif name.endswith(".gbs") or _match_layer_token(stem, LAYER_FILE_TOKENS["bot_mask"]):
                slot_files["bot_mask"] = f
            elif _match_layer_token(stem, LAYER_FILE_TOKENS["outline"]):
                slot_files["outline"] = f
            else:
                m_pt = re.search(r"(?:^|[_\-])pt(\d+)(?:$|[_\-])", stem) or re.search(r"pt(\d+)$", stem)
                if m_pt:
                    pt_layers[int(m_pt.group(1))] = f

        if pt_layers:
            if 1 in pt_layers:
                slot_files["top_pattern"] = pt_layers[1]
            other_nums = sorted(n for n in pt_layers.keys() if n > 1)
            if other_nums:
                bot_num = max(other_nums)
                slot_files["bot_pattern"] = pt_layers[bot_num]
                for inner_num in other_nums:
                    if inner_num != bot_num:
                        slot_files[f"inner_pt{inner_num}"] = pt_layers[inner_num]

    # ベース機種選択時は確認チェックなしで未投入層を自動流用
    inherited_slots = set()
    if recheck_ctx:
        prev_files = recheck_ctx.get("prev_files", {})
        for slot_key, prev_f in prev_files.items():
            if slot_files.get(slot_key) is None:
                slot_files[slot_key] = prev_f
                inherited_slots.add(slot_key)

    if any(slot_files.values()):
        label_defs = [
            ("ASC", "asc"),
            ("Outline", "outline"),
            ("Top Silk", "top_silk"),
            ("Bot Silk", "bot_silk"),
            ("Top Mask", "top_mask"),
            ("Bot Mask", "bot_mask"),
            ("Top MM", "top_mm"),
            ("Bot MM", "bot_mm"),
            ("Top Pattern", "top_pattern"),
            ("Bot Pattern", "bot_pattern"),
            ("Drill", "drill"),
        ]
        inner_keys = sorted(k for k in slot_files.keys() if k.startswith("inner_pt"))
        for ik in inner_keys:
            label_defs.append((f"Inner({ik.replace('inner_', '')})", ik))

        badges = []
        for disp_name, sk in label_defs:
            if slot_files.get(sk) is not None:
                if sk in inherited_slots:
                    badges.append(f"🔄 {disp_name}: `{slot_files[sk].name}`")
                else:
                    badges.append(f"🟢 {disp_name}: `{slot_files[sk].name}`")
        st.caption("認識ファイル: " + " ｜ ".join(badges))


# =========================================================
# 集計ヘルパー ＆ 「結果確認・保存」タブ描画
# =========================================================
BASE_TAB_LABELS = [
    "抽出データ確認",
    "外形チェック",
    "部品配置チェック",
    "シルクチェック",
    "メタルマスクチェック",
    "パターンチェック",
    "ガーバービューワー",
    "結果確認・保存",
]


def _compute_overall_stats(results_by_cat: dict):
    cat_names = [
        ("outline", "外形チェック"),
        ("placement", "部品配置チェック"),
        ("silk", "シルクチェック"),
        ("mask", "メタルマスクチェック"),
        ("pattern", "パターンチェック"),
    ]
    total_pass = total_fail = total_skip = total_err_items = 0
    summary_rows = []
    failed_rule_details = []

    for cat_key, cat_label in cat_names:
        r_list = results_by_cat.get(cat_key) or []
        c_pass = sum(1 for r in r_list if str(r.get("status", "")).upper() == "PASS")
        c_fail = sum(1 for r in r_list if str(r.get("status", "")).upper() == "FAIL")
        c_skip = len(r_list) - c_pass - c_fail
        c_errs = sum(len(r.get("errors") or []) for r in r_list)

        total_pass += c_pass
        total_fail += c_fail
        total_skip += c_skip
        total_err_items += c_errs

        summary_rows.append({
            "検査カテゴリ": cat_label,
            "判定": "🔴 FAIL" if c_fail > 0 else ("🟢 PASS" if c_pass > 0 else "⏭️ SKIP"),
            "PASSルール数": c_pass,
            "FAILルール数": c_fail,
            "SKIPルール数": c_skip,
            "NG箇所数 (合計)": c_errs,
        })

        for r in r_list:
            if str(r.get("status", "")).upper() == "FAIL":
                failed_rule_details.append({
                    "カテゴリ": cat_label,
                    "NGルール名": r.get("name", ""),
                    "概要": r.get("summary", ""),
                    "違反件数": len(r.get("errors") or []),
                })

    return {
        "overall_status": "PASS" if total_fail == 0 else "FAIL",
        "total_pass": total_pass,
        "total_fail": total_fail,
        "total_skip": total_skip,
        "total_err_items": total_err_items,
        "summary_rows": summary_rows,
        "failed_rule_details": failed_rule_details,
    }


def _build_dynamic_tab_items(results_by_cat: dict) -> list[tuple[str, str]]:
    overall_st = _compute_overall_stats(results_by_cat)["overall_status"]
    confirm_badge = "🟢" if overall_st == "PASS" else "🔴"
    return [
        ("data", "抽出データ確認"),
        ("outline", format_category_tab_label("外形チェック", results_by_cat.get("outline"))),
        ("placement", format_category_tab_label("部品配置チェック", results_by_cat.get("placement"))),
        ("silk", format_category_tab_label("シルクチェック", results_by_cat.get("silk"))),
        ("mask", format_category_tab_label("メタルマスクチェック", results_by_cat.get("mask"))),
        ("pattern", format_category_tab_label("パターンチェック", results_by_cat.get("pattern"))),
        ("gerber", "ガーバービューワー"),
        ("confirm", f"結果確認・保存 {confirm_badge}"),
    ]


def _render_result_confirmation_and_save_tab(cache_bundle: dict, show_top_kpi: bool = True):
    st.subheader("検査結果の保存・社内共有（バージョン登録）")

    saved_jid = st.session_state.get("saved_job_id")
    if saved_jid:
        with st.container(border=True):
            st.success(f"🟢 検査結果をデータベースに保存しました（Job ID: `{saved_jid}`）")
            sc1, sc2 = st.columns([3.5, 1.5])
            with sc1:
                st.markdown(
                    f"履歴ページのURL末尾に `?job_id={saved_jid}` が付与されます。社内メンバーへそのまま共有できます。"
                )
            with sc2:
                if hasattr(st, "switch_page"):
                    if st.button("保存した履歴画面を開く", type="primary", use_container_width=True):
                        st.session_state["jump_to_job_id"] = saved_jid
                        st.switch_page("pages/1_history.py")
    else:
        active_ctx = st.session_state.get("recheck_context")
        is_reuse = bool(active_ctx and active_ctx.get("mode") == "reuse")
        files_snap = cache_bundle["files_snapshot"]
        inh_slots = set(cache_bundle.get("inherited_slots") or set())

        if active_ctx and is_reuse:
            new_only_files = {k: v for k, v in files_snap.items() if k not in inh_slots}
            new_inferred = infer_board_code_from_files(new_only_files) if new_only_files else "UNKNOWN_BOARD"
            inferred_code = new_inferred if new_inferred != "UNKNOWN_BOARD" else f"{active_ctx['board_code']}_NEW"
            default_rev = "Rev.1"
            default_note = f"{active_ctx['board_code']} ({active_ctx['prev_revision']}) からの流用"
        elif active_ctx:
            inferred_code = active_ctx["board_code"]
            default_rev = active_ctx["next_revision"]
            default_note = f"{active_ctx['prev_revision']}からの修正確認"
        else:
            inferred_code = infer_board_code_from_files(files_snap)
            default_rev = "Rev.1"
            default_note = ""

        default_oper = (
            (active_ctx or {}).get("operator")
            or st.session_state.get("last_operator_name", "")
        )

        # 層数: ASC MAXIMUMLAYER → パターン層ファイル → ベース機種 → デフォルトの順で自動検出
        def_layer = int(
            cache_bundle.get("detected_layer_count")
            or (active_ctx or {}).get("layer_count")
            or DEFAULT_LAYER_COUNT
        )
        layer_source = cache_bundle.get("detected_layer_source", "")
        layer_opts = sorted(set(LAYER_COUNT_OPTIONS) | {def_layer})
        layer_idx = layer_opts.index(def_layer)

        cat_opts = list(BOARD_CATEGORY_OPTIONS)
        def_cat = _normalize_board_category((active_ctx or {}).get("board_category", DEFAULT_BOARD_CATEGORY))
        cat_idx = cat_opts.index(def_cat) if def_cat in cat_opts else 0

        missing_important = []
        if not files_snap.get("outline"):
            missing_important.append("外形ガーバー (ol)")
        if not files_snap.get("top_pattern") and not files_snap.get("bot_pattern"):
            missing_important.append("パターンガーバー (pt1/pt2等)")
        if missing_important:
            st.warning(
                f"未選択のデータがあります（{', '.join(missing_important)}）。"
                "設定漏れでないか確認したうえで保存してください。"
            )

        run_id = st.session_state.get("insp_run_id", "cur")
        layer_help = (
            f"自動検出元: {layer_source}（必要に応じて手動変更可能）"
            if layer_source else "ASCおよびパターン層から自動検出（必要に応じて手動変更可能）"
        )

        with st.form(f"save_drc_result_form_{run_id}"):
            fc1, fc2, fc3, fc4, fc5 = st.columns([2.0, 1.0, 1.5, 1.0, 1.5])
            with fc1:
                in_board_code = st.text_input("基板型番 *", value=inferred_code)
            with fc2:
                in_revision = st.text_input("バージョン (Rev) *", value=default_rev)
            with fc3:
                in_operator = st.text_input("担当者名 *", value=default_oper, placeholder="例: 田中")
            with fc4:
                in_layers = st.selectbox("層数", layer_opts, index=layer_idx, help=layer_help)
            with fc5:
                in_category = st.selectbox("基板種別", cat_opts, index=cat_idx)

            in_note = st.text_input(
                "検査メモ・変更点（任意）",
                value=default_note,
                placeholder="例: 初回DRC / CN1周辺のティアドロップ・Vカット離隔を修正",
            )

            submitted = st.form_submit_button(
                "この内容でデータベースに保存・共有URLを発行",
                type="primary",
                use_container_width=True,
            )

            if submitted:
                if not in_board_code.strip() or not in_operator.strip():
                    st.error("✖ 「基板型番」と「担当者名」を入力してください。")
                else:
                    st.session_state["last_operator_name"] = in_operator.strip()
                    parent_jid = active_ctx["parent_job_id"] if active_ctx else ""
                    new_job_id = hm.save_job(
                        board=cache_bundle["board_data"],
                        results_by_category=cache_bundle["results_by_cat"],
                        uploaded_files=files_snap,
                        figs=cache_bundle["captured_figs"],
                        board_code=in_board_code.strip(),
                        revision=in_revision.strip() or "Rev.1",
                        operator=in_operator.strip(),
                        layer_count=in_layers,
                        board_category=in_category,
                        params=cache_bundle["run_params"],
                        note=in_note.strip(),
                        parent_job_id=parent_jid,
                        initial_reviews=st.session_state.get("draft_reviews", {}),
                    )
                    st.session_state["saved_job_id"] = new_job_id
                    st.session_state.pop("recheck_context", None)
                    st.session_state.pop("draft_reviews", None)
                    st.session_state["_reset_base_selector"] = True
                    st.rerun()

    st.markdown("---")
    stats_info = _compute_overall_stats(cache_bundle["results_by_cat"])
    st.subheader("カテゴリ別 検査結果サマリー")
    st.dataframe(pd.DataFrame(stats_info["summary_rows"]), use_container_width=True, hide_index=True)

    failed_rule_details = stats_info["failed_rule_details"]
    if failed_rule_details:
        with st.expander(f"🔴 NG（FAIL）となったルール一覧（{len(failed_rule_details)} ルール）", expanded=True):
            st.dataframe(pd.DataFrame(failed_rule_details), use_container_width=True, hide_index=True)


# =========================================================
# メイン検査実行（プログレッシブ・レンダリング：終わった層から順次描画）
# =========================================================
if st.session_state.get("trigger_new_run"):
    st.session_state["trigger_new_run"] = False
    st.session_state["_has_asc_for_run"] = False
    collapse_run_id = st.session_state.pop("_collapse_expander_run_id", None)

    if not slot_files["asc"]:
        st.warning("ASCファイルをアップロードしてください。")
    else:
        if collapse_run_id:
            _collapse_settings_expander_if_open(collapse_run_id)
        files_snap = snapshot_uploaded_files(slot_files)
        run_params = {
            "offset_x": offset_x,
            "offset_y": offset_y,
            "panels_x": panels_x,
            "panels_y": panels_y,
            "vcut_v": vcut_v,
            "vcut_h": vcut_h,
            "factory": factory,
        }

        with st.spinner("基本データをセットアップ中..."):
            board_data = build_board_data(
                asc_file=files_snap.get("asc"),
                outline_file=files_snap.get("outline"),
                offset_x=offset_x,
                offset_y=offset_y,
                panels_x=panels_x,
                panels_y=panels_y,
                vcut_v=vcut_v,
                vcut_h=vcut_h,
                factory=factory,
                top_silk_file=files_snap.get("top_silk"),
                top_mask_file=files_snap.get("top_mask"),
                bot_silk_file=files_snap.get("bot_silk"),
                bot_mask_file=files_snap.get("bot_mask"),
                top_pattern_file=files_snap.get("top_pattern"),
                bot_pattern_file=files_snap.get("bot_pattern"),
                top_mm_file=files_snap.get("top_mm"),
                bot_mm_file=files_snap.get("bot_mm"),
            )

        # 再検査モード時は親ジョブのレビュー情報を事前ロード（パターンB自動引き継ぎ）
        _rc_ctx = st.session_state.get("recheck_context") or {}
        _parent_jid = str(_rc_ctx.get("parent_job_id") or "").strip()
        parent_rev_ctx = hm.load_parent_review_context(_parent_jid) if _parent_jid else None
        draft_reviews = st.session_state.setdefault("draft_reviews", {})

        def _inherit_cat(cat_k: str, cat_res: list):
            if parent_rev_ctx and cat_res:
                draft_reviews.update(
                    hm.compute_inherited_reviews(
                        _parent_jid,
                        board_data,
                        {cat_k: cat_res},
                        files_snap,
                        parent_ctx=parent_rev_ctx,
                    )
                )

        captured_figs = {}
        (
            tab_data,
            tab_outline,
            tab_placement,
            tab_silk,
            tab_mask,
            tab_pattern,
            tab_gerber,
            tab_confirm,
        ) = st.tabs(BASE_TAB_LABELS)

        with tab_data:
            display_extracted_data(board_data)

        with tab_outline:
            with st.spinner("外形をチェックしています..."):
                outline_results = run_all_outline_rules(board_data)
                _inherit_cat("outline", outline_results)
                with capture_plotly_figs(captured_figs, "outline"):
                    display_outline_results(outline_results, board_data)

        with tab_placement:
            with st.spinner("部品配置をチェックしています..."):
                placement_results = run_all_placement_rules(board_data)
                _inherit_cat("placement", placement_results)
                with capture_plotly_figs(captured_figs, "placement"):
                    display_placement_results(placement_results, board_data)

        with tab_silk:
            with st.spinner("シルク層をチェックしています..."):
                silk_results = run_all_silk_rules(board_data)
                _inherit_cat("silk", silk_results)
                with capture_plotly_figs(captured_figs, "silk"):
                    display_silk_results(silk_results, board_data)

        with tab_mask:
            with st.spinner("メタルマスク層をチェックしています..."):
                mask_results = run_all_mask_rules(board_data)
                _inherit_cat("mask", mask_results)
                with capture_plotly_figs(captured_figs, "mask"):
                    display_mask_results(mask_results, board_data)

        with tab_pattern:
            with st.spinner("パターン層を解析中... (データ量により10〜20秒ほどかかります)"):
                pattern_results = run_all_pattern_rules(board_data)
                _inherit_cat("pattern", pattern_results)
                with capture_plotly_figs(captured_figs, "pattern"):
                    display_pattern_results(pattern_results, board_data)

        results_by_cat = {
            "outline": outline_results,
            "placement": placement_results,
            "silk": silk_results,
            "mask": mask_results,
            "pattern": pattern_results,
        }

        auto_layer_count, auto_layer_source = _detect_layer_count(
            board_data, files_snap, pt_layers, recheck_ctx
        )

        st.session_state["inspection_cache"] = {
            "board_data": board_data,
            "results_by_cat": results_by_cat,
            "captured_figs": captured_figs,
            "files_snapshot": files_snap,
            "run_params": run_params,
            "detected_layer_count": auto_layer_count,
            "detected_layer_source": auto_layer_source,
            "inherited_slots": set(inherited_slots),
        }

        pending_toasts = []
        if parent_rev_ctx and draft_reviews:
            reappeared_cnt = sum(1 for v in draft_reviews.values() if v.get("reappeared_after_fix"))
            msg = f"🔄 {parent_rev_ctx['parent_rev']} からレビュー内容を {len(draft_reviews)} 件引き継ぎました"
            if reappeared_cnt > 0:
                msg += f"（うち前回修正済の再検出: {reappeared_cnt} 件）"
            pending_toasts.append(msg)
        pending_toasts.append("すべての検査が完了しました。「結果確認・保存」タブから保存できます。")
        st.session_state["_pending_insp_toasts"] = pending_toasts

        # 全層の解析完了直後に、履歴側と統一された遅延タブ風切替UIへ即時切替
        st.rerun()

elif "inspection_cache" in st.session_state:
    for _t_msg in st.session_state.pop("_pending_insp_toasts", []):
        st.toast(_t_msg)

    cache = st.session_state["inspection_cache"]
    board_data = cache["board_data"]
    res_map = cache["results_by_cat"]
    run_id = st.session_state.get("insp_run_id", "cur")

    tab_items = _build_dynamic_tab_items(res_map)
    active_tab = render_tab_nav_bar(
        tab_items,
        state_key=f"insp_active_tab_{run_id}",
        btn_prefix=f"insp_tab_{run_id}",
        default_key="data",
    )

    if active_tab == "data":
        display_extracted_data(board_data)
    elif active_tab == "outline":
        display_outline_results(res_map["outline"], board_data)
    elif active_tab == "placement":
        display_placement_results(res_map["placement"], board_data)
    elif active_tab == "silk":
        display_silk_results(res_map["silk"], board_data, lazy_tabs=True)
    elif active_tab == "mask":
        display_mask_results(res_map["mask"], board_data, lazy_tabs=True)
    elif active_tab == "pattern":
        display_pattern_results(res_map["pattern"], board_data, lazy_tabs=True)
    elif active_tab == "gerber":
        display_gerber_viewer(board_data, cache["files_snapshot"])
    elif active_tab == "confirm":
        _render_result_confirmation_and_save_tab(cache, show_top_kpi=False)

else:
    st.subheader("システムの使い方")

    with st.container(border=True):
        st.markdown(
            """
            #### 1. 検査データの準備
            * **ASCファイル（`.asc`）の出力方法**
              PADS Layout のメニュー **「ファイル」＞「各種データ出力」** を開き、出力対象を **「全選択」** にして **「OK」** を押して出力してください。
            * **ガーバーデータ（`.pho` / `.gbr` / `.drl` 等）の注意点**
              ガーバーデータは **必ず「面付け前（単品状態）」のもの** を使用してください（面付け配置はシステム側で自動展開してチェックします）。

            ---

            #### 2. データのアップロード・条件設定・検査開始
            1. 上部の **「検査データ・条件設定」** パネルに、`.asc` と各種ガーバーファイルをまとめてドラッグ＆ドロップします（ファイル名末尾の層コードから自動認識されます）。
            2. **「オフセット（X/Y）」「面付け数・Vカット本数」「製造工場（秋田 / 東莞）」** を指定し、**「▶ 検査開始」** をクリックします。
            3. 検査が完了した層（外形 → 部品配置 → シルク → メタルマスク → パターン）から順に結果と図面が表示されます。

            ---

            #### 3. 結果確認・データベース保存・URL共有
            * 検査完了後、右端の **「結果確認・保存」** タブで全体サマリーを確認し、基板型番・バージョン（`Rev.1`）・担当者名などを入力して保存します。
            * 保存後に発行される共有URL（`?job_id=...`）をブラウザからコピーして送ると、社内メンバーも同じ検査結果・図面を直接閲覧できます。

            ---

            #### 4. 履歴・バージョン管理・各種出力（上部ナビゲーション「履歴」）
            * **修正版の再検査（バージョン管理）:** 履歴の詳細画面から **「修正版を再検査」** をクリックすると、前回の設定条件と未修正層のファイルを自動で引き継ぎ、`Rev.1` → `Rev.2` として前回比のNG増減を比較できます。
            * **エラーレビュー記録:** 各NG項目に対して「要修正 / 許容・誤検知 / 特採 / 修正済」の判定とコメントをまとめて保存できます。
            * **ガーバー差分比較:** 過去バージョンと最新バージョンのガーバーを重ね合わせ、パターンやパッドの追加・削除・移動を視覚的に確認できます。
            * **実装図（DXF）＆部品リスト作成:** 「実装図作成」タブから子基板単体の2D CAD用実装指示図（`.dxf`）と、前回からの変更箇所を色分けした部品リストを生成できます。
            """
        )