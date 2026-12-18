import streamlit as st
import pandas as pd

from config import DEFAULT_DATA_STORE_DIR, FACTORIES, DEFAULT_BOARD_CATEGORY
from ui_components import (
    render_top_nav_header,
    format_category_tab_label,
    render_tab_nav_bar,
    render_plotly_map,
    infer_fig_side,
    render_review_panel,
    render_drc_two_pane,
    lru_cache_get,
    lru_cache_set,
)

from history_manager import (
    HistoryManager,
    increment_revision,
    group_jobs_by_board,
)
from gerber_viewer import display_gerber_overlay_diff
from assembly import display_assembly_dxf_tab

# 履歴詳細画面専用のセッションLRUキャッシュ上限
HIST_CACHE_MAX_CAT_FIGS = 6
HIST_CACHE_MAX_STRUCTURED = 4
HIST_CACHE_MAX_RAW_ZIP = 2

st.set_page_config(layout="wide", page_title="DRCチェッカー - 履歴", initial_sidebar_state="collapsed")

hm = HistoryManager(base_dir=DEFAULT_DATA_STORE_DIR)

# サイドバー廃止・最上部「検査」「履歴」切替ヘッダーバー表示
render_top_nav_header(active_page="history", page_subtitle="検査履歴・バージョン管理・社内共有")

# =========================================================
# 状態管理の初期化 (view_mode: "list" | "detail")
# =========================================================
if "hist_view_mode" not in st.session_state:
    st.session_state["hist_view_mode"] = "list"
if "_table_key_ver" not in st.session_state:
    st.session_state["_table_key_ver"] = 0

# 保存直後のジャンプ or 共有URL (?job_id=xxx) の初回同期
jump_jid = st.session_state.pop("jump_to_job_id", None)
url_jid = st.query_params.get("job_id", "") if hasattr(st, "query_params") else ""

if jump_jid and hm.get_job(jump_jid):
    st.session_state["active_job_id"] = jump_jid
    st.session_state["_synced_url_jid"] = jump_jid
    st.session_state["hist_view_mode"] = "detail"
elif url_jid and url_jid != st.session_state.get("_synced_url_jid") and hm.get_job(url_jid):
    st.session_state["active_job_id"] = url_jid
    st.session_state["_synced_url_jid"] = url_jid
    st.session_state["hist_view_mode"] = "detail"

latest_jobs = hm.list_jobs(limit=1, include_review_counts=False)
has_any_job = len(latest_jobs) > 0
active_job_id = st.session_state.get("active_job_id")
if active_job_id and not hm.get_job(active_job_id):
    active_job_id = None
    st.session_state.pop("active_job_id", None)
    st.session_state["hist_view_mode"] = "list"

# =========================================================
# 画面モード切替バー（履歴一覧 / 詳細・図面）
# =========================================================
view_mode = st.session_state["hist_view_mode"]

m_c1, m_c2, m_c3 = st.columns([1.2, 1.2, 4.6])
with m_c1:
    if st.button(
        "📋 履歴一覧",
        type="primary" if view_mode == "list" else "secondary",
        use_container_width=True,
        key="btn_mode_list",
    ):
        st.session_state["hist_view_mode"] = "list"
        st.session_state["_table_key_ver"] += 1
        if hasattr(st, "query_params") and "job_id" in st.query_params:
            del st.query_params["job_id"]
        st.session_state.pop("_synced_url_jid", None)
        st.rerun()
with m_c2:
    if st.button(
        "📐 詳細・図面",
        type="primary" if view_mode == "detail" else "secondary",
        disabled=(not has_any_job),
        use_container_width=True,
        key="btn_mode_detail",
    ):
        if not active_job_id and latest_jobs:
            st.session_state["active_job_id"] = latest_jobs[0]["job_id"]
        st.session_state["hist_view_mode"] = "detail"
        st.rerun()


def _render_history_review_panel(
    cat_key: str,
    rules_in_cat: list,
    fb_lookup: dict,
    selected_job_id: str,
    panel_suffix: str,
    side: str = None,
) -> None:
    """共通レビューパネル（ui_components.render_review_panel）の履歴DB連携ラッパー"""
    def _get_review(c_key: str, r_name: str, orig_idx: int):
        fb = fb_lookup.get((c_key, r_name, orig_idx))
        if not fb:
            return None
        return {
            "judgment": fb.get("judgment", "UNREVIEWED"),
            "comment": fb.get("comment", ""),
            "inherited_from": fb.get("inherited_from", ""),
            "editable": True,
            "meta": fb["id"],
        }

    def _on_submit(changed_items: list):
        rev_user = st.session_state.get("last_operator_name", "")
        for item in changed_items:
            fb_id = item.get("meta")
            if fb_id is not None:
                hm.update_error_feedback(
                    fb_id,
                    item["judgment"],
                    reviewer=rev_user,
                    comment=item["comment"],
                )

    render_review_panel(
        cat_key=cat_key,
        rules_in_cat=rules_in_cat,
        get_review_fn=_get_review,
        on_submit_fn=_on_submit,
        scope_id=selected_job_id,
        pane_key=panel_suffix,
        side=side,
        submit_label="このタブのレビュー判定をまとめて保存",
        toast_message="レビュー判定を保存しました",
        ver_state_key="_hist_review_ver",
    )


# =========================================================
# 画面1: 履歴一覧モード
# =========================================================
if st.session_state["hist_view_mode"] == "list":
    stats = hm.get_storage_stats()
    st.caption(
        f"蓄積ジョブ数: **{stats['total_jobs']} 件** ｜ "
        f"ストレージ使用量: **{stats['total_mb']:.2f} MB** "
        f"(生データZIP: {stats['raw_mb']:.2f} MB / 図面・構造化データ: {stats['jobs_mb']:.2f} MB)"
    )

    col_f1, col_f2, col_f3, col_f4, col_f5 = st.columns([2.0, 1.3, 0.9, 0.9, 1.1])
    with col_f1:
        q_board = st.text_input("基板型番・メモ検索", placeholder="例: BM220 / 電源基板", key="hist_q_board")
    with col_f2:
        q_oper = st.text_input("担当者フィルタ", placeholder="例: 田中", key="hist_q_oper")
    with col_f3:
        q_status = st.selectbox("総合判定", ["ALL", "FAIL", "PASS"], key="hist_q_status")
    with col_f4:
        q_factory = st.selectbox("工場", ["ALL"] + list(FACTORIES), key="hist_q_factory")
    with col_f5:
        st.write("")
        show_all_revs = st.checkbox("全バージョン表示", value=False, key="hist_show_all_revs")

    all_jobs_raw = hm.list_jobs(limit=None)
    board_codes, grouped = group_jobs_by_board(all_jobs_raw)
    ver_count_map = {code: len(jlist) for code, jlist in grouped.items()}

    target_jobs = all_jobs_raw if show_all_revs else [grouped[c][0] for c in board_codes]

    q_b = q_board.strip().lower()
    q_o = q_oper.strip().lower()
    jobs = []
    for j in target_jobs:
        if q_b:
            hay = f"{j.get('board_code', '')} {j.get('job_id', '')} {j.get('note', '')}".lower()
            if q_b not in hay:
                continue
        if q_o and q_o not in str(j.get("operator", "")).lower():
            continue
        if q_status in ("PASS", "FAIL") and j.get("overall_status") != q_status:
            continue
        if q_factory and q_factory != "ALL" and j.get("factory") != q_factory:
            continue
        jobs.append(j)

    if not jobs:
        st.info("条件に一致する検査履歴はまだありません。")
        st.stop()

    job_ids = [j["job_id"] for j in jobs]
    hint_tail = "過去バージョンは詳細画面の「バージョン変遷履歴」から切り替えできます。" if not show_all_revs else ""
    st.caption(f"一覧表の行（左端チェック）をクリックすると、詳細・図面画面が開きます。{hint_tail}")

    df_rows = []
    for j in jobs:
        bc = j["board_code"]
        v_cnt = ver_count_map.get(bc, 1)
        rev_disp = f"{j['revision']} (全{v_cnt}版)" if (not show_all_revs and v_cnt > 1) else j["revision"]
        df_rows.append({
            "選択中": "🟢" if j["job_id"] == active_job_id else "",
            "実行日時": j["created_at"].replace("T", " ")[:19],
            "基板型番": bc,
            "バージョン": rev_disp,
            "担当者": j["operator"] or "-",
            "工場": j["factory"],
            "判定": "🔴 FAIL" if j["overall_status"] == "FAIL" else "🟢 PASS",
            "NGルール数": j["fail_count"],
            "NG箇所数": j["total_error_items"],
            "レビュー済": f"{j['reviewed_count']}/{j['total_error_items']}",
            "メモ": j["note"],
            "Job ID": j["job_id"],
        })

    df_hist = pd.DataFrame(df_rows)
    table_key = f"hist_main_table_{st.session_state['_table_key_ver']}"

    selection_supported = True
    sel_rows = ()
    try:
        table_event = st.dataframe(
            df_hist,
            use_container_width=True,
            hide_index=True,
            height=560,
            on_select="rerun",
            selection_mode="single-row",
            key=table_key,
        )
        if table_event and hasattr(table_event, "selection"):
            sel_rows = tuple(table_event.selection.rows)
    except TypeError:
        selection_supported = False
        st.dataframe(df_hist, use_container_width=True, hide_index=True, height=520)

    if sel_rows and 0 <= sel_rows[0] < len(job_ids):
        clicked_jid = job_ids[sel_rows[0]]
        st.session_state["active_job_id"] = clicked_jid
        st.session_state["hist_view_mode"] = "detail"
        st.session_state["_table_key_ver"] += 1
        st.rerun()

    if not selection_supported:
        label_map = {
            j["job_id"]: (
                f"[{j['created_at'][:16].replace('T', ' ')}] "
                f"{j['board_code']} ({j['revision']}) - {j['operator'] or '担当者未設定'} "
                f"[{'🔴 FAIL' if j['overall_status'] == 'FAIL' else '🟢 PASS'} / NG:{j['fail_count']}件]"
            )
            for j in jobs
        }
        fb_c1, fb_c2 = st.columns([4, 1])
        with fb_c1:
            picked = st.selectbox(
                "開く検査履歴を選択",
                options=job_ids,
                format_func=lambda jid: label_map.get(jid, jid),
                key="hist_fallback_select",
            )
        with fb_c2:
            st.write("")
            if st.button("詳細を開く", type="primary", use_container_width=True):
                st.session_state["active_job_id"] = picked
                st.session_state["hist_view_mode"] = "detail"
                st.rerun()

    st.stop()


# =========================================================
# 画面2: 詳細・図面モード
# =========================================================
selected_job_id = st.session_state.get("active_job_id")
if not selected_job_id:
    st.session_state["hist_view_mode"] = "list"
    st.rerun()

if hasattr(st, "query_params"):
    st.query_params["job_id"] = selected_job_id
    st.session_state["_synced_url_jid"] = selected_job_id

structured = lru_cache_get("_hist_structured_cache", selected_job_id)
if structured is None:
    structured = hm.load_structured_data(selected_job_id)
    if structured is not None:
        lru_cache_set("_hist_structured_cache", selected_job_id, structured, HIST_CACHE_MAX_STRUCTURED)
if not structured:
    st.error("✖ 選択されたジョブの構造化データが見つかりませんでした。")
    if st.button("履歴一覧へ戻る"):
        st.session_state["hist_view_mode"] = "list"
        st.rerun()
    st.stop()

meta = structured.get("job_meta", {})
summary = structured.get("drc_summary", {})
cur_board_code = meta.get("board_code", "")
cur_rev = meta.get("revision", "Rev.1")
next_rev = increment_revision(cur_rev)

# 同一基板型番のバージョン変遷取得
rev_history = hm.get_revision_history(cur_board_code) if cur_board_code else []

# アクションバー：基板型番・共有ID・レビュアー名・修正版の再検査・生データ取得・削除
with st.container(border=True):
    ac1, ac2, ac3, ac4, ac5 = st.columns([2.3, 1.1, 1.8, 1.1, 0.7])
    with ac1:
        st.markdown(
            f"**`{cur_board_code}` (`{cur_rev}`)** ｜ 工場: `{meta.get('factory', '-')}` ｜ "
            f"層数: `{meta.get('layer_count', 2)}層` ｜ 担当: `{meta.get('operator') or '-'}`"
        )
        st.caption(f"共有ID: `{selected_job_id}`（ブラウザURLコピーでそのまま共有可）")
    with ac2:
        rev_name = st.text_input(
            "レビュアー名",
            value=st.session_state.get("last_operator_name", ""),
            placeholder="例: 佐藤",
            key=f"hist_reviewer_input_{selected_job_id}",
        )
        if rev_name:
            st.session_state["last_operator_name"] = rev_name
    with ac3:
        st.write("")
        if st.button(
            f"修正版を再検査（{cur_rev} -> {next_rev}）",
            type="primary",
            use_container_width=True,
        ):
            prev_files_mock, saved_params = hm.load_raw_files_as_upload_mocks(selected_job_id)
            merged_params = dict(meta.get("params") or {})
            merged_params.update(saved_params or {})

            st.session_state["recheck_context"] = {
                "parent_job_id": selected_job_id,
                "board_code": cur_board_code,
                "prev_revision": cur_rev,
                "next_revision": next_rev,
                "operator": meta.get("operator", ""),
                "layer_count": meta.get("layer_count", 2),
                "board_category": meta.get("board_category", DEFAULT_BOARD_CATEGORY),
                "params": merged_params,
                "prev_summary": summary,
                "prev_files": prev_files_mock,
                "mode": "revision",
            }
            st.session_state.pop("inspection_cache", None)
            st.session_state.pop("saved_job_id", None)
            if hasattr(st, "switch_page"):
                st.switch_page("app.py")
            else:
                st.info("上部の「検査」ボタンを押すと再検査モードで開始できます。")
    with ac4:
        st.write("")
        raw_dl = lru_cache_get("_hist_raw_zip_cache", selected_job_id)
        if raw_dl is None:
            raw_dl = hm.get_raw_zip_bytes(selected_job_id)
            if raw_dl is not None:
                lru_cache_set("_hist_raw_zip_cache", selected_job_id, raw_dl, HIST_CACHE_MAX_RAW_ZIP)
        if raw_dl:
            dl_name, dl_bytes = raw_dl
            st.download_button(
                "生データZIP",
                data=dl_bytes,
                file_name=dl_name,
                mime="application/zip",
                use_container_width=True,
            )
    with ac5:
        st.write("")
        with st.popover("削除", use_container_width=True):
            st.warning("この履歴データを完全に削除しますか？")
            if st.button("削除を実行", type="primary", key=f"del_{selected_job_id}"):
                hm.delete_job(selected_job_id)
                for _ck in ("_hist_structured_cache", "_hist_raw_zip_cache"):
                    _c = st.session_state.get(_ck)
                    if isinstance(_c, dict):
                        _c.pop(selected_job_id, None)
                _fc = st.session_state.get("_hist_cat_figs_cache")
                if isinstance(_fc, dict):
                    for _k in [k for k in list(_fc.keys()) if isinstance(k, tuple) and k[0] == selected_job_id]:
                        _fc.pop(_k, None)
                st.session_state.pop("active_job_id", None)
                st.session_state.pop("_synced_url_jid", None)
                st.session_state["hist_view_mode"] = "list"
                st.session_state["_table_key_ver"] += 1
                if hasattr(st, "query_params") and "job_id" in st.query_params:
                    del st.query_params["job_id"]
                st.rerun()

# 同一基板型番のバージョン変遷タイムライン
if len(rev_history) >= 1:
    with st.expander(
        f"基板 {cur_board_code} のバージョン変遷履歴（全 {len(rev_history)} バージョン）",
        expanded=False,
    ):
        rev_rows = []
        prev_ng = None
        for rj in rev_history:
            ng_cnt = rj["fail_count"]
            diff_str = "-" if prev_ng is None else f"{ng_cnt - prev_ng:+d}"
            prev_ng = ng_cnt
            rev_rows.append({
                "表示": "🟢" if rj["job_id"] == selected_job_id else "",
                "バージョン": rj["revision"],
                "実行日時": rj["created_at"].replace("T", " ")[:19],
                "担当者": rj["operator"] or "-",
                "判定": "🔴 FAIL" if rj["overall_status"] == "FAIL" else "🟢 PASS",
                "NGルール数": ng_cnt,
                "前回比": diff_str,
                "NG箇所数": rj["total_error_items"],
                "メモ": rj["note"],
                "親Job ID": rj.get("parent_job_id") or "-",
                "Job ID": rj["job_id"],
            })
        st.dataframe(pd.DataFrame(rev_rows), use_container_width=True, hide_index=True)

        if len(rev_history) > 1:
            ver_btns = st.columns(min(len(rev_history), 6))
            for idx, rj in enumerate(rev_history[-6:]):
                with ver_btns[idx]:
                    is_cur = (rj["job_id"] == selected_job_id)
                    prefix_txt = "[表示中] " if is_cur else ""
                    st_short = "🟢 PASS" if rj["overall_status"] == "PASS" else f"🔴 NG:{rj['fail_count']}"
                    if st.button(
                        f"{prefix_txt}{rj['revision']} ({st_short})",
                        disabled=is_cur,
                        key=f"ver_jump_{rj['job_id']}",
                        use_container_width=True,
                    ):
                        st.session_state["active_job_id"] = rj["job_id"]
                        st.rerun()

# =========================================================
# 保存済み Plotly 図面・エラーレビュー・ガーバー差分比較・実装図作成（選択タブのみ遅延描画）
# =========================================================
drc_results = structured.get("drc_results", {})

cat_labels = {
    "outline": "外形チェック",
    "placement": "部品配置チェック",
    "silk": "シルクチェック",
    "mask": "メタルマスクチェック",
    "pattern": "パターンチェック",
}
available_cats = [c for c in cat_labels if c in drc_results] or list(drc_results.keys())

section_defs = [
    (c, format_category_tab_label(cat_labels.get(c, c), drc_results.get(c)))
    for c in available_cats
] + [
    ("__diff__", "ガーバー差分比較"),
    ("__assy__", "実装図作成"),
]
# 検査画面と共通のタブ風切替バー（選択中の1セクションのみ読み込み・描画）
active_section = render_tab_nav_bar(
    section_defs,
    state_key=f"hist_active_section_{selected_job_id}",
    btn_prefix=f"hist_sec_btn_{selected_job_id}",
)

if active_section == "__diff__":
    display_gerber_overlay_diff(hm, selected_job_id, structured)
elif active_section == "__assy__":
    display_assembly_dxf_tab(hm, selected_job_id, structured)
else:
    cat_key = active_section
    rules_in_cat = drc_results.get(cat_key, [])
    feedback_list = hm.get_job_feedback(selected_job_id)
    fb_lookup = {(fb["category"], fb["rule_name"], fb["error_index"]): fb for fb in feedback_list}

    # 選択された1カテゴリの保存済みPlotly図面のみをオンデマンド展開し、セッションLRUキャッシュで再利用
    cat_fig_cache_key = (selected_job_id, cat_key)
    cat_figs = lru_cache_get("_hist_cat_figs_cache", cat_fig_cache_key)
    if cat_figs is None:
        with st.spinner(f"{cat_labels.get(cat_key, cat_key)} の図面データを読み込み中..."):
            cat_figs = hm.load_plotly_figs(selected_job_id, category=cat_key)
        lru_cache_set("_hist_cat_figs_cache", cat_fig_cache_key, cat_figs, HIST_CACHE_MAX_CAT_FIGS)

    matched_fig_keys = list(cat_figs.keys())

    if len(matched_fig_keys) >= 2:
        fig_sides = [
            infer_fig_side(cat_figs[fk], idx_f, len(matched_fig_keys))
            for idx_f, fk in enumerate(matched_fig_keys)
        ]
        fig_tab_labels = [
            f"{sd}面 マップ" if sd else f"マップ {idx_f + 1}"
            for idx_f, sd in enumerate(fig_sides)
        ]

        side_items = [(str(idx_f), lbl_f) for idx_f, lbl_f in enumerate(fig_tab_labels)]
        active_side_str = render_tab_nav_bar(
            side_items,
            state_key=f"hist_active_side_{selected_job_id}_{cat_key}",
            btn_prefix=f"hist_side_btn_{selected_job_id}_{cat_key}",
            default_key="0",
            compact_left=True,
        )
        cur_side_idx = int(active_side_str) if active_side_str.isdigit() else 0

        fk = matched_fig_keys[cur_side_idx]
        fig_side = fig_sides[cur_side_idx]
        render_drc_two_pane(
            lambda f_obj=cat_figs[fk], ck=f"hist_fig_{selected_job_id}_{fk}": render_plotly_map(
                f_obj, ck, apply_cad_dark_style=False
            ),
            lambda c_k=cat_key, r_c=rules_in_cat, sfx=f"s{cur_side_idx}", sd=fig_side: _render_history_review_panel(
                c_k, r_c, fb_lookup, selected_job_id, panel_suffix=sfx, side=sd
            ),
        )
    elif len(matched_fig_keys) == 1:
        fk = matched_fig_keys[0]
        render_drc_two_pane(
            lambda f_obj=cat_figs[fk], ck=f"hist_fig_{selected_job_id}_{fk}": render_plotly_map(
                f_obj, ck, apply_cad_dark_style=False
            ),
            lambda c_k=cat_key, r_c=rules_in_cat: _render_history_review_panel(
                c_k, r_c, fb_lookup, selected_job_id, panel_suffix="main", side=None
            ),
        )
    else:
        _render_history_review_panel(
            cat_key, rules_in_cat, fb_lookup, selected_job_id, panel_suffix="nofig", side=None
        )
