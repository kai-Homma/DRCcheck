import re
from pathlib import Path
import streamlit as st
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

from history_manager import (
    HistoryManager,
    render_top_nav_header,
    capture_plotly_figs,
    snapshot_uploaded_files,
    infer_board_code_from_files,
    format_category_tab_label,
    render_unified_kpi_bar,
)

st.set_page_config(layout="wide", page_title="DRCチェッカー - 検査", initial_sidebar_state="collapsed")

# 共有URL (?job_id=xxx) がトップページに直接アクセスされた場合は履歴ページへ自動転送
if hasattr(st, "query_params") and st.query_params.get("job_id"):
    if hasattr(st, "switch_page"):
        st.switch_page("pages/1_history.py")

hm = HistoryManager(base_dir="data_store")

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


# =========================================================
# 再検査（バージョン更新）コンテキストの取得
# =========================================================
recheck_ctx = st.session_state.get("recheck_context")
default_params = (recheck_ctx or {}).get("params", {})

def_offset_x = float(default_params.get("offset_x", -100.0))
def_offset_y = float(default_params.get("offset_y", -100.0))
def_panels_x = int(default_params.get("panels_x", 1))
def_panels_y = int(default_params.get("panels_y", 1))
def_vcut_v = int(default_params.get("vcut_v", 0))
def_vcut_h = int(default_params.get("vcut_h", 0))
def_factory = default_params.get("factory", "秋田")
factory_idx = 1 if def_factory == "東莞" else 0

inherit_prev_files = False
if recheck_ctx:
    with st.container(border=True):
        rc1, rc2 = st.columns([4.8, 1.2])
        with rc1:
            st.markdown(
                f"**バージョン更新（再検査）モード**: `{recheck_ctx['board_code']}` "
                f"（前回 `{recheck_ctx['prev_revision']}` -> 今回 **`{recheck_ctx['next_revision']}`** ｜ 親ID: `{recheck_ctx['parent_job_id']}`）"
            )
            inherit_prev_files = st.checkbox(
                "未アップロードの層は前回バージョンのファイルを自動で引き継ぐ（一部ガーバーのみ修正した場合に便利）",
                value=True,
                key="chk_inherit_prev_files",
            )
        with rc2:
            if st.button("✖ 再検査を解除", use_container_width=True):
                st.session_state.pop("recheck_context", None)
                st.session_state.pop("inspection_cache", None)
                st.rerun()

# =========================================================
# メイン上部：検査データ・条件設定パネル（検査完了後は自動で折りたたみ）
# =========================================================
is_running_or_cached = bool(st.session_state.get("trigger_new_run")) or ("inspection_cache" in st.session_state)

with st.expander("検査データ・条件設定", expanded=(not is_running_or_cached)):
    cfg_left, cfg_right = st.columns([1.45, 1.55])

    with cfg_left:
        uploaded_files = st.file_uploader(
            "設計データ群（.asc / .pho / .gbr / .drl 等をまとめてドラッグ＆ドロップ）",
            type=["asc", "art", "gbr", "gto", "gts", "gbo", "gbs", "gtp", "gbp", "pho", "mm1", "mm2", "drl"],
            accept_multiple_files=True,
        )

    with cfg_right:
        p_c1, p_c2, p_c3, p_c4 = st.columns(4)
        with p_c1:
            offset_x = st.number_input("オフセット X (mm)", value=def_offset_x, step=1.0, format="%.1f")
            offset_y = st.number_input("オフセット Y (mm)", value=def_offset_y, step=1.0, format="%.1f")
        with p_c2:
            panels_x = st.number_input("面付け数 (X)", min_value=1, value=def_panels_x, step=1)
            panels_y = st.number_input("面付け数 (Y)", min_value=1, value=def_panels_y, step=1)
        with p_c3:
            vcut_v = st.number_input("Vカット (縦)", min_value=0, value=def_vcut_v, step=1)
            vcut_h = st.number_input("Vカット (横)", min_value=0, value=def_vcut_h, step=1)
        with p_c4:
            factory = st.radio("製造工場", ["秋田", "東莞"], index=factory_idx, horizontal=True)
            st.write("")
            start_clicked = st.button("▶ 検査開始", type="primary", use_container_width=True)
            if start_clicked:
                st.session_state["trigger_new_run"] = True
                st.session_state.pop("inspection_cache", None)
                st.session_state.pop("saved_job_id", None)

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
            elif name.endswith(".gtp") or _match_layer_token(stem, ["mm1"]):
                slot_files["top_mm"] = f
            elif name.endswith(".gbp") or _match_layer_token(stem, ["mm2"]):
                slot_files["bot_mm"] = f
            elif name.endswith(".gto") or _match_layer_token(stem, ["sst", "top_silk", "topsilk", "silkt", "si1"]):
                slot_files["top_silk"] = f
            elif name.endswith(".gts") or _match_layer_token(stem, ["smt", "top_mask", "topmask", "maskt", "sr1"]):
                slot_files["top_mask"] = f
            elif name.endswith(".gbo") or _match_layer_token(stem, ["ssb", "bot_silk", "botsilk", "silkb", "si2"]):
                slot_files["bot_silk"] = f
            elif name.endswith(".gbs") or _match_layer_token(stem, ["smb", "bot_mask", "botmask", "maskb", "sr2"]):
                slot_files["bot_mask"] = f
            elif _match_layer_token(stem, ["ol", "outline"]):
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

    inherited_slots = set()
    if recheck_ctx and inherit_prev_files:
        prev_files = recheck_ctx.get("prev_files", {})
        for slot_key, prev_f in prev_files.items():
            if slot_files.get(slot_key) is None:
                slot_files[slot_key] = prev_f
                inherited_slots.add(slot_key)

    detected_layer_count = max(pt_layers.keys()) if pt_layers else 2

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


def _build_dynamic_tab_labels(results_by_cat: dict) -> list:
    overall_st = _compute_overall_stats(results_by_cat)["overall_status"]
    confirm_badge = "🟢" if overall_st == "PASS" else "🔴"
    return [
        "抽出データ確認",
        format_category_tab_label("外形チェック", results_by_cat.get("outline")),
        format_category_tab_label("部品配置チェック", results_by_cat.get("placement")),
        format_category_tab_label("シルクチェック", results_by_cat.get("silk")),
        format_category_tab_label("メタルマスクチェック", results_by_cat.get("mask")),
        format_category_tab_label("パターンチェック", results_by_cat.get("pattern")),
        "ガーバービューワー",
        f"結果確認・保存 {confirm_badge}",
    ]


def _render_result_confirmation_and_save_tab(cache_bundle: dict, show_top_kpi: bool = True):
    stats_info = _compute_overall_stats(cache_bundle["results_by_cat"])
    board_data = cache_bundle["board_data"]

    if show_top_kpi:
        prev_sum = (recheck_ctx or {}).get("prev_summary")
        prev_lbl = (recheck_ctx or {}).get("prev_revision", "前回")
        render_unified_kpi_bar(
            overall_status=stats_info["overall_status"],
            fail_rules=stats_info["total_fail"],
            total_err_items=stats_info["total_err_items"],
            pass_rules=stats_info["total_pass"],
            skip_rules=stats_info["total_skip"],
            board_width=float(getattr(board_data, "width", 0.0)),
            board_height=float(getattr(board_data, "height", 0.0)),
            panels_x=int(getattr(board_data, "panels_x", 1)),
            panels_y=int(getattr(board_data, "panels_y", 1)),
            prev_summary=prev_sum if recheck_ctx else None,
            prev_label=prev_lbl,
        )

    st.subheader("カテゴリ別 検査結果サマリー")
    st.dataframe(pd.DataFrame(stats_info["summary_rows"]), use_container_width=True, hide_index=True)

    failed_rule_details = stats_info["failed_rule_details"]
    if failed_rule_details:
        with st.expander(f"🔴 NG（FAIL）となったルール一覧（{len(failed_rule_details)} ルール）", expanded=True):
            st.dataframe(pd.DataFrame(failed_rule_details), use_container_width=True, hide_index=True)

    st.markdown("---")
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
        return

    inferred_code = (
        recheck_ctx["board_code"]
        if recheck_ctx
        else infer_board_code_from_files(cache_bundle["files_snapshot"])
    )
    default_rev = recheck_ctx["next_revision"] if recheck_ctx else "Rev.1"
    default_oper = (
        (recheck_ctx or {}).get("operator")
        or st.session_state.get("last_operator_name", "")
    )
    layer_opts = [1, 2, 4, 6, 8]
    def_layer = int(
        (recheck_ctx or {}).get("layer_count")
        or cache_bundle.get("detected_layer_count", 2)
    )
    layer_idx = layer_opts.index(def_layer) if def_layer in layer_opts else 1

    cat_opts = ["制御系", "電源系", "通信・RF系", "センサ・I/O系", "その他"]
    def_cat = (recheck_ctx or {}).get("board_category", "制御系")
    cat_idx = cat_opts.index(def_cat) if def_cat in cat_opts else 0

    missing_important = []
    if not cache_bundle["files_snapshot"].get("outline"):
        missing_important.append("外形ガーバー (ol)")
    if not cache_bundle["files_snapshot"].get("top_pattern") and not cache_bundle["files_snapshot"].get("bot_pattern"):
        missing_important.append("パターンガーバー (pt1/pt2等)")
    if missing_important:
        st.warning(
            f"未選択のデータがあります（{', '.join(missing_important)}）。"
            "設定漏れでないか確認したうえで保存してください。"
        )

    with st.form("save_drc_result_form"):
        fc1, fc2, fc3, fc4, fc5 = st.columns([2.0, 1.0, 1.5, 1.0, 1.5])
        with fc1:
            in_board_code = st.text_input("基板型番 *", value=inferred_code)
        with fc2:
            in_revision = st.text_input("バージョン (Rev) *", value=default_rev)
        with fc3:
            in_operator = st.text_input("担当者名 *", value=default_oper, placeholder="例: 田中")
        with fc4:
            in_layers = st.selectbox("層数", layer_opts, index=layer_idx)
        with fc5:
            in_category = st.selectbox("基板種別", cat_opts, index=cat_idx)

        in_note = st.text_input(
            "検査メモ・変更点（任意）",
            value=f"{recheck_ctx['prev_revision']}からの修正確認" if recheck_ctx else "",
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
                parent_jid = recheck_ctx["parent_job_id"] if recheck_ctx else ""
                new_job_id = hm.save_job(
                    board=cache_bundle["board_data"],
                    results_by_category=cache_bundle["results_by_cat"],
                    uploaded_files=cache_bundle["files_snapshot"],
                    figs=cache_bundle["captured_figs"],
                    board_code=in_board_code.strip(),
                    revision=in_revision.strip() or "Rev.1",
                    operator=in_operator.strip(),
                    layer_count=in_layers,
                    board_category=in_category,
                    params=cache_bundle["run_params"],
                    note=in_note.strip(),
                    parent_job_id=parent_jid,
                )
                st.session_state["saved_job_id"] = new_job_id
                st.session_state.pop("recheck_context", None)
                st.rerun()


# =========================================================
# メイン検査実行（プログレッシブ・レンダリング：終わった層から順次描画）
# =========================================================
if st.session_state.get("trigger_new_run"):
    st.session_state["trigger_new_run"] = False

    if not slot_files["asc"]:
        st.warning("ASCファイルをアップロードしてください。")
    else:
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
                with capture_plotly_figs(captured_figs, "outline"):
                    display_outline_results(outline_results, board_data)

        with tab_placement:
            with st.spinner("部品配置をチェックしています..."):
                placement_results = run_all_placement_rules(board_data)
                with capture_plotly_figs(captured_figs, "placement"):
                    display_placement_results(placement_results, board_data)

        with tab_silk:
            with st.spinner("シルク層をチェックしています..."):
                silk_results = run_all_silk_rules(board_data)
                with capture_plotly_figs(captured_figs, "silk"):
                    display_silk_results(silk_results, board_data)

        with tab_mask:
            with st.spinner("メタルマスク層をチェックしています..."):
                mask_results = run_all_mask_rules(board_data)
                with capture_plotly_figs(captured_figs, "mask"):
                    display_mask_results(mask_results, board_data)

        with tab_pattern:
            with st.spinner("パターン層を解析中... (データ量により10〜20秒ほどかかります)"):
                pattern_results = run_all_pattern_rules(board_data)
                with capture_plotly_figs(captured_figs, "pattern"):
                    display_pattern_results(pattern_results, board_data)

        results_by_cat = {
            "outline": outline_results,
            "placement": placement_results,
            "silk": silk_results,
            "mask": mask_results,
            "pattern": pattern_results,
        }

        st.session_state["inspection_cache"] = {
            "board_data": board_data,
            "results_by_cat": results_by_cat,
            "captured_figs": captured_figs,
            "files_snapshot": files_snap,
            "run_params": run_params,
            "detected_layer_count": detected_layer_count,
        }

        with tab_gerber:
            display_gerber_viewer(board_data, files_snap)

        with tab_confirm:
            _render_result_confirmation_and_save_tab(st.session_state["inspection_cache"], show_top_kpi=True)

        st.toast("すべての検査が完了しました。「結果確認・保存」タブから保存できます。")

elif "inspection_cache" in st.session_state:
    cache = st.session_state["inspection_cache"]
    board_data = cache["board_data"]
    res_map = cache["results_by_cat"]
    stats_info = _compute_overall_stats(res_map)

    prev_sum = (recheck_ctx or {}).get("prev_summary")
    prev_lbl = (recheck_ctx or {}).get("prev_revision", "前回")
    render_unified_kpi_bar(
        overall_status=stats_info["overall_status"],
        fail_rules=stats_info["total_fail"],
        total_err_items=stats_info["total_err_items"],
        pass_rules=stats_info["total_pass"],
        skip_rules=stats_info["total_skip"],
        board_width=float(getattr(board_data, "width", 0.0)),
        board_height=float(getattr(board_data, "height", 0.0)),
        panels_x=int(getattr(board_data, "panels_x", 1)),
        panels_y=int(getattr(board_data, "panels_y", 1)),
        prev_summary=prev_sum if recheck_ctx else None,
        prev_label=prev_lbl,
    )

    dynamic_labels = _build_dynamic_tab_labels(res_map)
    (
        tab_data,
        tab_outline,
        tab_placement,
        tab_silk,
        tab_mask,
        tab_pattern,
        tab_gerber,
        tab_confirm,
    ) = st.tabs(dynamic_labels)

    with tab_data:
        display_extracted_data(board_data)
    with tab_outline:
        display_outline_results(res_map["outline"], board_data)
    with tab_placement:
        display_placement_results(res_map["placement"], board_data)
    with tab_silk:
        display_silk_results(res_map["silk"], board_data)
    with tab_mask:
        display_mask_results(res_map["mask"], board_data)
    with tab_pattern:
        display_pattern_results(res_map["pattern"], board_data)
    with tab_gerber:
        display_gerber_viewer(board_data, cache["files_snapshot"])
    with tab_confirm:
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