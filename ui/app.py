from __future__ import annotations

import asyncio
import html
import json
import os
from pathlib import Path
import subprocess
import time

import duckdb
import pandas as pd
import streamlit as st

from librisense.config import Settings
from librisense.pipeline.orchestrator import run_pipeline
from librisense.storage import clear_db, init_db

st.set_page_config(page_title="Lumina Dashboard", layout="wide")
st.markdown(
    """
    <style>
      :root { --lumina-topbar-h: 52px; }
      div[data-testid="stAppViewContainer"] > .main {
        padding-top: calc(var(--lumina-topbar-h) + 0.6rem);
      }
      .lumina-topbar {
        position: fixed;
        top: 0;
        left: 0;
        right: 0;
        height: var(--lumina-topbar-h);
        z-index: 1000;
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 0 0.9rem;
        background: rgba(18, 20, 27, 0.92);
        border-bottom: 1px solid rgba(255, 255, 255, 0.14);
        backdrop-filter: blur(6px);
      }
      .lumina-topbar-title {
        color: #f6f7fb;
        font-size: 0.96rem;
        font-weight: 600;
      }
      .lumina-topbar-subtitle {
        color: #b6bcd1;
        font-size: 0.83rem;
      }
      div[data-baseweb="tab-list"] {
        position: sticky;
        top: calc(var(--lumina-topbar-h) + 0.2rem);
        z-index: 999;
        background: rgba(18, 20, 27, 0.96);
        backdrop-filter: blur(6px);
        border-bottom: 1px solid rgba(255, 255, 255, 0.10);
      }
      button[data-baseweb="tab"] {
        color: #9aa3b8 !important;
        transition: color 0.15s ease;
      }
      button[data-baseweb="tab"][aria-selected="true"] {
        color: #ffffff !important;
        font-weight: 700 !important;
        text-shadow:
          0 0 6px rgba(147, 197, 253, 0.9),
          0 0 14px rgba(99, 165, 250, 0.55);
      }
      button[data-baseweb="tab"]:hover {
        color: #e2e8f0 !important;
      }
      .lumina-log-pane {
        border: 1px solid #d8dee9;
        border-radius: 8px;
        background: #0f1217;
        max-height: 440px;
        overflow-y: auto;
        padding: 0.7rem 0.85rem;
      }
      .lumina-log-pane pre {
        margin: 0;
        white-space: pre-wrap;
        word-break: break-word;
        font-size: 0.81rem;
        line-height: 1.28rem;
      }
      .lumina-log-line {
        display: block;
      }
      .lumina-log-default { color: #d9e0ee; }
      .lumina-log-info { color: #7cc8ff; }
      .lumina-log-warn { color: #ffd166; }
      .lumina-log-error { color: #ff6b6b; font-weight: 600; }
      .lumina-log-debug { color: #a5b4fc; }
    </style>
    """,
    unsafe_allow_html=True,
)
st.markdown(
    """
    <div class="lumina-topbar">
      <div class="lumina-topbar-title">Lumina: BookTok Trend Analyzer</div>
      <div class="lumina-topbar-subtitle">Pipeline + DuckDB Inspector</div>
    </div>
    """,
    unsafe_allow_html=True,
)
st.title("Lumina: BookTok Trend Analyzer")

settings = Settings()
init_db(settings.db_path)


def _line_class(line: str) -> str:
    upper = line.upper()
    if "[ERROR]" in upper or " ERROR " in upper:
        return "lumina-log-error"
    if "[WARN]" in upper or " WARNING " in upper or " WARN " in upper:
        return "lumina-log-warn"
    if "[INFO]" in upper or " INFO " in upper:
        return "lumina-log-info"
    if "[DEBUG]" in upper or " DEBUG " in upper:
        return "lumina-log-debug"
    return "lumina-log-default"


def _render_logs(lines: list[str]) -> str:
    rendered = "".join(
        f'<span class="lumina-log-line {_line_class(line)}">{html.escape(line)}</span>'
        for line in lines
    )
    return f'<div class="lumina-log-pane"><pre>{rendered}</pre></div>'


def _db_exists(db_path: str) -> bool:
    return Path(db_path).exists()


@st.cache_data(ttl=15)
def load_analysis_rows(
    db_path: str,
    search: str,
    min_success: float,
    min_views: int,
    limit: int,
    hide_irrelevant: bool,
) -> pd.DataFrame:
    if not _db_exists(db_path):
        return pd.DataFrame()

    search_term = f"%{search.strip()}%" if search.strip() else "%"
    irrelevant_clause = "AND (irrelevant IS NULL OR irrelevant = FALSE)" if hide_irrelevant else ""
    query = f"""
    SELECT
      run_id,
      video_id,
      source_url,
      processed_at,
      title,
      author,
      primary_genre,
      sub_genre,
      pov,
      tense,
      pacing,
      emotional_roi,
      audience_age,
      views,
      saves,
      shares,
      likes,
      share_to_view_ratio,
      success_score,
      transcript_text,
      spacy_entities_json,
      llm_entities_json,
      model_name,
      model_hash,
      COALESCE(irrelevant, FALSE) AS irrelevant,
      COALESCE(irrelevant_reason, '') AS irrelevant_reason,
      COALESCE(hashtags_json, '[]') AS hashtags_json
    FROM books_analysis
    WHERE success_score >= ?
      AND views >= ?
      AND (
        video_id LIKE ?
        OR title LIKE ?
        OR author LIKE ?
        OR primary_genre LIKE ?
        OR sub_genre LIKE ?
      )
      {irrelevant_clause}
    ORDER BY processed_at DESC
    LIMIT ?
    """
    with duckdb.connect(db_path) as con:
        rows = con.execute(
            query,
            [min_success, min_views, search_term, search_term, search_term, search_term, search_term, limit],
        ).df()
    return rows


@st.cache_data(ttl=15)
def load_analysis_detail(db_path: str, run_id: str, video_id: str) -> dict[str, str] | None:
    if not _db_exists(db_path):
        return None
    with duckdb.connect(db_path) as con:
        row = con.execute(
            """
            SELECT
              source_url,
              transcript_text,
              spacy_entities_json,
              llm_entities_json,
              entities_json,
              major_tropes_json,
              micro_hooks_json,
              books_json,
              raw_digest_json,
              raw_analysis_json,
              COALESCE(thumbnail_text, '') AS thumbnail_text
            FROM books_analysis
            WHERE run_id = ? AND video_id = ?
            ORDER BY processed_at DESC
            LIMIT 1
            """,
            [run_id, video_id],
        ).fetchone()
    if row is None:
        return None
    return {
        "source_url": row[0] or "",
        "transcript_text": row[1] or "",
        "spacy_entities_json": row[2] or "[]",
        "llm_entities_json": row[3] or "[]",
        "entities_json": row[4] or "[]",
        "major_tropes_json": row[5] or "[]",
        "micro_hooks_json": row[6] or "[]",
        "books_json": row[7] or "[]",
        "raw_digest_json": row[8] or "{}",
        "raw_analysis_json": row[9] or "{}",
        "thumbnail_text": row[10] or "",
    }


@st.dialog("Large Text Viewer", width="large")
def _open_large_text_dialog() -> None:
    title = st.session_state.get("large_text_title", "Large Text")
    content = st.session_state.get("large_text_content", "")
    st.markdown(f"**{title}**")
    st.caption("Press ESC to close.")
    rendered = html.escape(content).replace("\n", "<br>")
    st.markdown(
        (
            '<div style="max-height:460px; overflow-y:auto; border:1px solid #d8dee9;'
            ' padding:0.8rem; border-radius:8px; background:#0f1217; color:#d9e0ee;">'
            f"{rendered}</div>"
        ),
        unsafe_allow_html=True,
    )


def _show_large_text(title: str, content: str) -> None:
    st.session_state["large_text_title"] = title
    st.session_state["large_text_content"] = content
    _open_large_text_dialog()


tab_process, tab_db = st.tabs(["Process", "Inspect DuckDB"])

with tab_process:
    url = st.text_input("TikTok URL", placeholder="https://www.tiktok.com/@user/video/123")
    run = st.button("Process")

    if run and url:
        status = st.status("Processing", expanded=True)
        status.write("Scraping...")
        status.write("Transcribing...")
        status.write("Analyzing...")
        result = asyncio.run(run_pipeline(url, settings))
        if result.irrelevant:
            status.update(label="Skipped — irrelevant", state="complete")
            st.warning(f"Video marked irrelevant and skipped: `{result.irrelevant_reason}`")
        else:
            status.update(label="Done", state="complete")

        st.subheader("Book Analysis")
        st.json(result.model_dump(mode="json"))

    st.divider()
    st.subheader("Batch E2E Runner")
    st.caption("Runs scripts/test_booktok_e2e.sh from the UI.")
    c1, c2, c3 = st.columns(3)
    with c1:
        max_videos = st.number_input("Max Videos", min_value=1, max_value=100, value=3, step=1)
    with c2:
        hashtag = st.text_input("Hashtag", value="booktok")
    with c3:
        skip_existing = st.checkbox("Skip Existing In DB", value=True)
    strict_mode = st.checkbox("Strict Mode", value=True)
    allow_stub = st.checkbox("Allow Stub Fallback", value=False)
    custom_search_url = st.text_input("Optional Search URL", value="")
    run_e2e = st.button("Run E2E Script")

    if run_e2e:
        script_status = st.status("Starting E2E Script", expanded=True)
        status_line = st.empty()
        log_view = st.empty()
        script_status.write("Preparing environment variables and command arguments.")
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "test_booktok_e2e.sh"
        env = os.environ.copy()
        env["MAX_VIDEOS"] = str(int(max_videos))
        env["HASHTAG"] = hashtag.strip() or "booktok"
        env["STRICT_MODE"] = "true" if strict_mode else "false"
        env["LIBRISENSE_ALLOW_STUB_FALLBACK"] = "true" if allow_stub else "false"
        env["LIBRISENSE_DB_PATH"] = settings.db_path
        env["SKIP_EXISTING_IN_DB"] = "true" if skip_existing else "false"
        if custom_search_url.strip():
            env["TIKTOK_SEARCH_URL"] = custom_search_url.strip()

        cmd = ["/bin/bash", str(script_path)]
        lines: list[str] = []
        start = time.time()
        lines.append(
            f"[INFO] UI launching command: {' '.join(cmd)}"
        )
        lines.append(
            f"[INFO] UI params max_videos={int(max_videos)} hashtag={env['HASHTAG']} strict_mode={env['STRICT_MODE']} "
            f"skip_existing={env['SKIP_EXISTING_IN_DB']} db_path={settings.db_path}"
        )
        log_view.markdown(_render_logs(lines), unsafe_allow_html=True)
        status_line.info("Script started. Streaming logs below...")

        proc = subprocess.Popen(
            cmd,
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        script_status.update(label="Running E2E Script", state="running")
        script_status.write("Child process created. Collecting live output.")

        if proc.stdout is not None:
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                lines.append(line)
                if len(lines) > 4000:
                    lines = lines[-4000:]
                log_view.markdown(_render_logs(lines), unsafe_allow_html=True)

        return_code = proc.wait()
        elapsed = time.time() - start
        lines.append(f"[INFO] UI process completed exit_code={return_code} elapsed_s={elapsed:.1f}")
        log_view.markdown(_render_logs(lines), unsafe_allow_html=True)

        if return_code == 0:
            status_line.success(f"Run finished successfully in {elapsed:.1f}s.")
            script_status.update(label="E2E Script Completed", state="complete")
        else:
            status_line.error(
                f"Run failed with exit code {return_code} after {elapsed:.1f}s. Check logs above."
            )
            script_status.update(label="E2E Script Failed", state="error")

with tab_db:
    st.subheader("DuckDB Results Explorer")
    st.caption(f"DB Path: {settings.db_path}")
    c_db1, c_db2 = st.columns([3, 2])
    with c_db1:
        confirm_clear = st.checkbox("Enable DB clear action")
    with c_db2:
        clear_clicked = st.button(
            "Clear All Analysis Rows",
            type="secondary",
            disabled=not confirm_clear,
            help="Deletes all rows from books_analysis while keeping the schema.",
        )

    if clear_clicked:
        deleted = clear_db(settings.db_path)
        st.cache_data.clear()
        st.success(f"Cleared DuckDB table. Deleted rows: {deleted}")

    if not _db_exists(settings.db_path):
        st.warning(
            "DuckDB file not found yet. Run the pipeline first or set LIBRISENSE_DB_PATH."
        )
    else:
        col1, col2, col3, col4 = st.columns([2, 1, 1, 1])
        with col1:
            search = st.text_input("Search", placeholder="video id / title / author / genre")
        with col2:
            min_success = st.number_input("Min Success Score", value=0.0, step=1.0)
        with col3:
            min_views = st.number_input("Min Views", value=0, step=1000)
        with col4:
            limit = st.number_input("Rows", min_value=10, max_value=1000, value=200, step=10)

        hide_irrelevant = st.checkbox("Hide irrelevant videos", value=True,
                                      help="Irrelevant = skipped early (e.g. transcript too short)")

        rows = load_analysis_rows(
            settings.db_path,
            search=search,
            min_success=float(min_success),
            min_views=int(min_views),
            limit=int(limit),
            hide_irrelevant=hide_irrelevant,
        )

        if rows.empty:
            st.info("No rows match the current filters.")
        else:
            irrelevant_count = int(rows["irrelevant"].sum()) if "irrelevant" in rows.columns else 0
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Rows", len(rows))
            m2.metric("Avg Success", f"{rows['success_score'].mean():.2f}")
            m3.metric("Avg Views", f"{rows['views'].mean():.0f}")
            m4.metric("Irrelevant", irrelevant_count, help="Videos skipped due to short/empty transcript")

            view_rows = rows.copy()
            view_rows["transcript_text"] = view_rows["transcript_text"].fillna("").astype(str)
            for column in ("spacy_entities_json", "llm_entities_json"):
                view_rows[column] = view_rows[column].fillna("[]").astype(str)
            view_rows["hashtags"] = view_rows["hashtags_json"].apply(
                lambda v: "  ".join(
                    (t if t.startswith("#") else f"#{t}") for t in json.loads(v or "[]")
                )
            )
            view_rows = view_rows.drop(columns=["hashtags_json"])

            table_event = st.dataframe(
                view_rows,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                column_config={
                    "source_url": st.column_config.LinkColumn(
                        "Source URL",
                        help="Click to open the TikTok source video.",
                        display_text="Open TikTok",
                    ),
                    "transcript_text": st.column_config.TextColumn("Transcript (Preview)"),
                    "spacy_entities_json": st.column_config.TextColumn("spaCy Entities (Preview)"),
                    "llm_entities_json": st.column_config.TextColumn("LLM Entities (Preview)"),
                    "irrelevant": st.column_config.CheckboxColumn(
                        "Irrelevant",
                        help="Video was skipped early (e.g. transcript too short)",
                    ),
                    "irrelevant_reason": st.column_config.TextColumn("Skip Reason"),
                    "hashtags": st.column_config.TextColumn("Hashtags"),
                },
            )

            st.markdown("### Row Inspector")
            selected_indices = table_event.selection.rows
            if not selected_indices:
                st.info("Click a row in the table above to inspect it.")
            else:
                selected = rows.iloc[selected_indices[0]]
                detail = load_analysis_detail(
                    settings.db_path,
                    run_id=str(selected["run_id"]),
                    video_id=str(selected["video_id"]),
                )

            if selected_indices and detail is not None:
                if selected.get("irrelevant"):
                    st.warning(
                        f"This video was marked **irrelevant** and skipped: "
                        f"`{selected.get('irrelevant_reason', 'unknown reason')}`"
                    )
                st.markdown(f"[Open Source URL]({detail['source_url'] or selected['source_url']})")
                raw_tags = json.loads(rows.iloc[selected_indices[0]].get("hashtags_json") or "[]")
                if raw_tags:
                    tag_pills = "  ".join(
                        f"`{'#' + t if not t.startswith('#') else t}`" for t in raw_tags
                    )
                    st.markdown(f"**Hashtags:** {tag_pills}")
                c1, c2, c3 = st.columns(3)
                c1.write("**Entities**")
                c1.json(json.loads(detail["entities_json"]))
                c2.write("**Major Tropes**")
                c2.json(json.loads(detail["major_tropes_json"]))
                c3.write("**Micro Hooks**")
                c3.json(json.loads(detail["micro_hooks_json"]))

                st.markdown("### Books Found")
                books = json.loads(detail["books_json"])
                if books:
                    for i, book in enumerate(books):
                        enr = book.get("enrichment") or {}
                        label = book.get("title", "Unknown")
                        if enr.get("confirmed_title"):
                            label = enr["confirmed_title"]
                        if enr.get("average_rating"):
                            label += f"  ★ {enr['average_rating']:.1f}"
                        with st.expander(f"Book {i+1}: {label}"):
                            det_col, enr_col = st.columns(2)
                            with det_col:
                                st.markdown("**Detected**")
                                st.write(f"Title: {book.get('title', '—')}")
                                st.write(f"Author: {book.get('author') or '—'}")
                                st.write(f"Confidence: {book.get('confidence', 0.0):.2f}")
                                st.write(f"Source: {book.get('source') or '—'}")
                                st.write(f"Genre: {book.get('primary_genre') or '—'} / {book.get('sub_genre') or '—'}")
                            with enr_col:
                                if enr:
                                    st.markdown("**Google Books**")
                                    if enr.get("cover_image_url"):
                                        st.image(enr["cover_image_url"], width=80)
                                    st.write(f"Title: {enr.get('confirmed_title') or '—'}")
                                    st.write(f"Author: {enr.get('confirmed_author') or '—'}")
                                    st.write(f"Published: {enr.get('published_year') or '—'}")
                                    st.write(f"Pages: {enr.get('page_count') or '—'}")
                                    st.write(f"Publisher: {enr.get('publisher') or '—'}")
                                    st.write(f"ISBN: {enr.get('isbn') or '—'}")
                                    if enr.get("average_rating"):
                                        st.write(f"Rating: ★ {enr['average_rating']:.1f} ({enr.get('ratings_count', 0):,} ratings)")
                                    if enr.get("categories"):
                                        st.write(f"Categories: {', '.join(enr['categories'])}")
                                    if enr.get("description"):
                                        st.caption(enr["description"][:300] + ("…" if len(enr["description"]) > 300 else ""))
                                else:
                                    st.caption("No enrichment data")
                else:
                    st.info("No books parsed from metadata")

                st.markdown("### Large Text Fields")
                t1, t2, t3, t4 = st.columns(4)
                row_key = selected_indices[0]
                with t1:
                    if st.button("Open Transcript", key=f"open_transcript_{row_key}"):
                        _show_large_text("Transcript", detail["transcript_text"])
                with t2:
                    thumb_label = "Open Thumbnail OCR" + ("" if detail["thumbnail_text"] else " (empty)")
                    if st.button(thumb_label, key=f"open_thumb_{row_key}", disabled=not detail["thumbnail_text"]):
                        _show_large_text("Thumbnail OCR Text", detail["thumbnail_text"])
                with t3:
                    if st.button("Open spaCy Entities JSON", key=f"open_spacy_{row_key}"):
                        _show_large_text("spaCy Entities JSON", detail["spacy_entities_json"])
                with t4:
                    if st.button("Open LLM Entities JSON", key=f"open_llm_{row_key}"):
                        _show_large_text("LLM Entities JSON", detail["llm_entities_json"])

                with st.expander("Raw Digest JSON"):
                    st.json(json.loads(detail["raw_digest_json"]))
                with st.expander("Raw Analysis JSON"):
                    st.json(json.loads(detail["raw_analysis_json"]))

st.divider()
st.caption("Use Process to run new URLs and Inspect DuckDB to analyze historical results.")
