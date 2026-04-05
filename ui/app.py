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
      .lumina-log-line { display: block; }
      .lumina-log-default { color: #d9e0ee; }
      .lumina-log-info    { color: #7cc8ff; }
      .lumina-log-warn    { color: #ffd166; }
      .lumina-log-error   { color: #ff6b6b; font-weight: 600; }
      .lumina-log-debug   { color: #a5b4fc; }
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

# ── Sidebar: E2E Runner Controls (always visible) ─────────────────────────────
with st.sidebar:
    st.markdown("### E2E Runner")
    st.caption("Runs scripts/test_booktok_e2e.sh")
    max_videos = st.number_input("Max Videos", min_value=1, max_value=1000, value=3, step=1,
                                 key="sb_max_videos")
    hashtag = st.text_input("Hashtag", value="booktok", key="sb_hashtag")
    skip_existing = st.checkbox("Skip Existing In DB", value=True, key="sb_skip_existing")
    strict_mode = st.checkbox("Strict Mode", value=False, key="sb_strict_mode")
    custom_search_url = st.text_input("Optional Search URL", value="", key="sb_search_url")
    run_e2e = st.button("Run E2E Script", use_container_width=True)
    sb_status = st.empty()  # live iteration / elapsed placeholder

    st.divider()
    st.markdown("### TikTok Session")
    _default_udd = str(Path.home() / ".config" / "tiktok-playwright-session")
    _udd = os.environ.get("TIKTOK_USER_DATA_DIR", _default_udd)
    _session_exists = Path(_udd).is_dir() and any(Path(_udd).iterdir())
    if _session_exists:
        st.success("Logged in  (session saved)")
    else:
        st.warning("No saved session — TikTok will show a login wall.")
    st.caption(f"Session dir: `{_udd}`")
    run_tiktok_login = st.button("Login to TikTok", use_container_width=True)
    sb_login_status = st.empty()

    st.divider()
    st.markdown("### Enrich Books")
    st.caption("Re-enrich books missing Google Books data.")
    run_enrich = st.button("Enrich Unenriched Books", use_container_width=True)
    sb_enrich_status = st.empty()


# ── Helpers ───────────────────────────────────────────────────────────────────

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


def _fmt_tags(tags_json: str) -> str:
    tags = json.loads(tags_json or "[]")
    return "  ".join((t if t.startswith("#") else f"#{t}") for t in tags)


@st.dialog("Run Summary", width="large")
def _show_run_summary(summary: dict, elapsed: float, return_code: int) -> None:
    totals = summary.get("totals", {})
    attempted = totals.get("attempted", 0)
    success = totals.get("success", 0)
    failure = totals.get("failure", 0)
    skipped = attempted - success - failure

    ok = return_code == 0
    st.markdown("### " + ("Run completed successfully" if ok else "Run finished with failures"))

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Elapsed", f"{elapsed:.0f}s")
    c2.metric("Attempted", attempted)
    c3.metric("Success", success)
    c4.metric("Failures", failure, delta=None if failure == 0 else f"-{failure}", delta_color="inverse")

    st.divider()
    col1, col2 = st.columns(2)
    with col1:
        st.caption(f"**Hashtag:** #{summary.get('hashtag', '—')}")
        st.caption(f"**Model:** {summary.get('model', '—')}")
        st.caption(f"**Strict mode:** {summary.get('strict_mode', '—')}")
    with col2:
        st.caption(f"**Started:** {summary.get('started_at_utc', '—')}")
        st.caption(f"**Ended:** {summary.get('ended_at_utc', '—')}")
        st.caption(f"**Artifacts:** {summary.get('artifacts_dir', '—')}")

    if failure > 0:
        st.warning(f"{failure} video(s) failed. Check the log above for details.")

    if st.button("Close"):
        st.rerun()


@st.dialog("Large Text Viewer", width="large")
def _open_large_text_dialog() -> None:
    title = st.session_state.get("large_text_title", "")
    content = st.session_state.get("large_text_content", "")
    st.markdown(f"**{title}**")
    st.caption("Press ESC to close.")
    rendered = html.escape(content).replace("\n", "<br>")
    st.markdown(
        '<div style="max-height:460px; overflow-y:auto; border:1px solid #d8dee9;'
        ' padding:0.8rem; border-radius:8px; background:#0f1217; color:#d9e0ee;">'
        f"{rendered}</div>",
        unsafe_allow_html=True,
    )


def _show_large_text(title: str, content: str) -> None:
    st.session_state["large_text_title"] = title
    st.session_state["large_text_content"] = content
    _open_large_text_dialog()


# ── Queries ───────────────────────────────────────────────────────────────────

@st.cache_data(ttl=15)
def load_videos(
    db_path: str,
    search: str,
    min_success: float,
    min_views: int,
    hide_irrelevant: bool,
    limit: int,
) -> pd.DataFrame:
    if not _db_exists(db_path):
        return pd.DataFrame()
    s = f"%{search.strip()}%" if search.strip() else "%"
    irr = "AND (irrelevant IS NULL OR irrelevant = FALSE)" if hide_irrelevant else ""
    with duckdb.connect(db_path) as con:
        return con.execute(
            f"""
            SELECT
                v.video_id,
                v.source_url,
                v.processed_at,
                v.video_title,
                v.uploader,
                v.views,
                v.likes,
                v.saves,
                v.shares,
                v.success_score,
                v.irrelevant,
                v.irrelevant_reason,
                COALESCE(v.hashtags_json, '[]') AS hashtags_json,
                v.transcript_text,
                v.thumbnail_text,
                v.raw_digest_json,
                v.raw_analysis_json,
                COUNT(vb.book_id) AS book_count
            FROM videos v
            LEFT JOIN video_books vb ON v.video_id = vb.video_id
            WHERE v.success_score >= ?
              AND v.views >= ?
              AND (v.video_id LIKE ? OR v.video_title LIKE ? OR v.uploader LIKE ?)
              {irr}
            GROUP BY v.video_id, v.source_url, v.processed_at, v.video_title,
                     v.uploader, v.views, v.likes, v.saves, v.shares,
                     v.success_score, v.irrelevant, v.irrelevant_reason,
                     v.hashtags_json, v.transcript_text, v.thumbnail_text,
                     v.raw_digest_json, v.raw_analysis_json
            ORDER BY v.processed_at DESC
            LIMIT ?
            """,
            [min_success, min_views, s, s, s, limit],
        ).df()


@st.cache_data(ttl=15)
def load_books(
    db_path: str,
    search: str,
    min_videos: int,
    limit: int,
) -> pd.DataFrame:
    if not _db_exists(db_path):
        return pd.DataFrame()
    s = f"%{search.strip()}%" if search.strip() else "%"
    with duckdb.connect(db_path) as con:
        return con.execute(
            """
            SELECT
                b.book_id,
                b.title,
                b.author,
                COALESCE(NULLIF(b.confirmed_title,  ''), b.title)  AS display_title,
                COALESCE(NULLIF(b.confirmed_author, ''), b.author) AS display_author,
                b.primary_genre,
                b.sub_genre,
                b.cover_image_url,
                b.average_rating,
                b.ratings_count,
                b.published_year,
                b.isbn,
                b.page_count,
                b.publisher,
                b.description,
                COALESCE(b.categories_json, '[]') AS categories_json,
                b.first_seen_at,
                b.last_seen_at,
                COUNT(vb.video_id) AS video_count
            FROM books b
            LEFT JOIN video_books vb ON b.book_id = vb.book_id
            WHERE (b.title LIKE ? OR b.author LIKE ?
                   OR b.confirmed_title LIKE ? OR b.confirmed_author LIKE ?)
            GROUP BY b.book_id, b.title, b.author, b.confirmed_title, b.confirmed_author,
                     b.primary_genre, b.sub_genre, b.cover_image_url, b.average_rating,
                     b.ratings_count, b.published_year, b.isbn, b.page_count,
                     b.publisher, b.description, b.categories_json,
                     b.first_seen_at, b.last_seen_at
            HAVING COUNT(vb.video_id) >= ?
            ORDER BY video_count DESC, b.last_seen_at DESC
            LIMIT ?
            """,
            [s, s, s, s, min_videos, limit],
        ).df()


@st.cache_data(ttl=15)
def load_books_for_video(db_path: str, video_id: str) -> pd.DataFrame:
    if not _db_exists(db_path):
        return pd.DataFrame()
    with duckdb.connect(db_path) as con:
        return con.execute(
            """
            SELECT
                b.book_id,
                COALESCE(NULLIF(b.confirmed_title,  ''), b.title)  AS title,
                COALESCE(NULLIF(b.confirmed_author, ''), b.author) AS author,
                b.cover_image_url,
                b.average_rating,
                b.published_year,
                b.primary_genre,
                vb.confidence,
                vb.source
            FROM books b
            JOIN video_books vb ON b.book_id = vb.book_id
            WHERE vb.video_id = ?
            ORDER BY vb.confidence DESC
            """,
            [video_id],
        ).df()


@st.cache_data(ttl=15)
def load_videos_for_book(db_path: str, book_id: str) -> pd.DataFrame:
    if not _db_exists(db_path):
        return pd.DataFrame()
    with duckdb.connect(db_path) as con:
        return con.execute(
            """
            SELECT
                v.video_id,
                v.source_url,
                v.video_title,
                v.uploader,
                v.views,
                v.success_score,
                v.processed_at,
                vb.confidence
            FROM videos v
            JOIN video_books vb ON v.video_id = vb.video_id
            WHERE vb.book_id = ?
            ORDER BY v.views DESC
            """,
            [book_id],
        ).df()


# ── Tabs ──────────────────────────────────────────────────────────────────────

tab_process, tab_videos, tab_books = st.tabs(["Process", "Videos", "Books"])


# ─────────────────────────────  PROCESS TAB  ─────────────────────────────────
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
    st.subheader("Batch E2E Log")
    st.caption("Output from the E2E runner (controls are in the sidebar).")

    if run_e2e:
        import re as _re
        script_status = st.status("Starting E2E Script", expanded=True)
        status_line = st.empty()
        log_view = st.empty()
        script_status.write("Preparing environment variables and command arguments.")
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "test_booktok_e2e.sh"
        env = os.environ.copy()
        env["MAX_VIDEOS"] = str(int(max_videos))
        env["HASHTAG"] = hashtag.strip() or "booktok"
        env["STRICT_MODE"] = "true" if strict_mode else "false"
        env["LIBRISENSE_ALLOW_STUB_FALLBACK"] = "false"
        env["LIBRISENSE_DB_PATH"] = settings.db_path
        env["SKIP_EXISTING_IN_DB"] = "true" if skip_existing else "false"
        if custom_search_url.strip():
            env["TIKTOK_SEARCH_URL"] = custom_search_url.strip()
        env["TIKTOK_USER_DATA_DIR"] = _udd

        cmd = ["/bin/bash", str(script_path)]
        lines: list[str] = []
        start = time.time()
        current_iter = 0
        lines.append(f"[INFO] UI launching command: {' '.join(cmd)}")
        lines.append(
            f"[INFO] UI params max_videos={int(max_videos)} hashtag={env['HASHTAG']} "
            f"strict_mode={env['STRICT_MODE']} skip_existing={env['SKIP_EXISTING_IN_DB']} "
            f"db_path={settings.db_path}"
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

        _iter_re = _re.compile(r"\((\d+)\) Processing ")
        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\n")
                lines.append(line)
                if len(lines) > 4000:
                    lines = lines[-4000:]
                m = _iter_re.search(line)
                if m:
                    current_iter = int(m.group(1))
                elapsed_now = time.time() - start
                sb_status.markdown(
                    f"**Video {current_iter} / {int(max_videos)}**  \n"
                    f"Elapsed: {elapsed_now:.0f}s"
                )
                log_view.markdown(_render_logs(lines), unsafe_allow_html=True)

        return_code = proc.wait()
        elapsed = time.time() - start
        lines.append(f"[INFO] UI process completed exit_code={return_code} elapsed_s={elapsed:.1f}")
        log_view.markdown(_render_logs(lines), unsafe_allow_html=True)

        if return_code == 0:
            status_line.success(f"Run finished successfully in {elapsed:.1f}s.")
            script_status.update(label="E2E Script Completed", state="complete")
            sb_status.success(f"Done in {elapsed:.0f}s")
        else:
            status_line.error(
                f"Run failed with exit code {return_code} after {elapsed:.1f}s. Check logs above."
            )
            script_status.update(label="E2E Script Failed", state="error")
            sb_status.error(f"Failed after {elapsed:.0f}s (exit {return_code})")

        # Parse summary JSON written by the script and show the stats dialog
        _summary: dict = {}
        _summary_path_match = next(
            (l for l in reversed(lines) if "Summary: " in l), None
        )
        if _summary_path_match:
            _summary_file = _summary_path_match.split("Summary: ", 1)[-1].strip()
            try:
                _summary = json.loads(Path(_summary_file).read_text())
            except Exception:
                pass
        _show_run_summary(_summary, elapsed, return_code)
        st.cache_data.clear()

    if run_tiktok_login:
        login_script = Path(__file__).resolve().parents[1] / "scripts" / "tiktok_login.py"
        login_py = Path(__file__).resolve().parents[1] / ".venv" / "bin" / "python"
        login_status = st.status("Opening TikTok login window…", expanded=True)
        login_status.write("A Chromium window will open on your desktop.")
        login_status.write("Log in to TikTok, then **close the browser window** when done.")
        sb_login_status.info("Waiting for you to log in and close the browser…")
        login_lines: list[str] = []
        login_log_view = st.empty()
        cmd_login = [str(login_py), str(login_script), "--user-data-dir", _udd]
        login_lines.append(f"[INFO] Launching: {' '.join(cmd_login)}")
        login_log_view.markdown(_render_logs(login_lines), unsafe_allow_html=True)

        proc_login = subprocess.Popen(
            cmd_login,
            cwd=str(Path(__file__).resolve().parents[1]),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        login_status.update(label="Waiting for TikTok login…", state="running")

        if proc_login.stdout is not None:
            for raw_line in proc_login.stdout:
                line = raw_line.rstrip("\n")
                login_lines.append(line)
                login_log_view.markdown(_render_logs(login_lines), unsafe_allow_html=True)

        rc_login = proc_login.wait()
        if rc_login == 0:
            login_status.update(label="Login complete — session saved", state="complete")
            sb_login_status.success("Session saved. TikTok scraping is ready.")
        else:
            login_status.update(label="Login failed or cancelled", state="error")
            sb_login_status.error(f"Login process exited with code {rc_login}.")
        st.rerun()

    if run_enrich:
        enrich_script = Path(__file__).resolve().parents[1] / "scripts" / "enrich_books.py"
        enrich_py = Path(__file__).resolve().parents[1] / ".venv" / "bin" / "python"
        enrich_status = st.status("Starting enrichment…", expanded=True)
        enrich_log_view = st.empty()
        env_enr = os.environ.copy()
        env_enr["LIBRISENSE_DB_PATH"] = settings.db_path
        if settings.google_books_api_key:
            env_enr["LIBRISENSE_GOOGLE_BOOKS_API_KEY"] = settings.google_books_api_key

        cmd_enr = [str(enrich_py), str(enrich_script), "--db-path", settings.db_path]
        enrich_lines: list[str] = []
        enrich_start = time.time()
        enrich_lines.append(f"[INFO] Launching: {' '.join(cmd_enr)}")
        enrich_log_view.markdown(_render_logs(enrich_lines), unsafe_allow_html=True)
        sb_enrich_status.markdown("Running…")

        proc_enr = subprocess.Popen(
            cmd_enr,
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env_enr,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        enrich_status.update(label="Enriching books…", state="running")

        if proc_enr.stdout is not None:
            for raw_line in proc_enr.stdout:
                line = raw_line.rstrip("\n")
                enrich_lines.append(line)
                if len(enrich_lines) > 2000:
                    enrich_lines = enrich_lines[-2000:]
                elapsed_enr = time.time() - enrich_start
                sb_enrich_status.markdown(f"Running… {elapsed_enr:.0f}s")
                enrich_log_view.markdown(_render_logs(enrich_lines), unsafe_allow_html=True)

        rc_enr = proc_enr.wait()
        elapsed_enr = time.time() - enrich_start
        enrich_lines.append(f"[INFO] Completed exit_code={rc_enr} elapsed_s={elapsed_enr:.1f}")
        enrich_log_view.markdown(_render_logs(enrich_lines), unsafe_allow_html=True)
        if rc_enr == 0:
            enrich_status.update(label="Enrichment complete", state="complete")
            sb_enrich_status.success(f"Done in {elapsed_enr:.0f}s")
            st.cache_data.clear()
        else:
            enrich_status.update(label="Enrichment failed", state="error")
            sb_enrich_status.error(f"Failed after {elapsed_enr:.0f}s (exit {rc_enr})")


# ─────────────────────────────  VIDEOS TAB  ──────────────────────────────────
with tab_videos:
    st.subheader("Videos")
    st.caption(f"DB: {settings.db_path}")

    # DB management
    cv1, cv2 = st.columns([3, 2])
    with cv1:
        confirm_clear = st.checkbox("Enable DB clear action", key="clear_videos_confirm")
    with cv2:
        if st.button("Clear All Data", type="secondary", disabled=not confirm_clear):
            deleted = clear_db(settings.db_path)
            st.cache_data.clear()
            st.success(f"Cleared {deleted} video(s).")

    if not _db_exists(settings.db_path):
        st.warning("No database yet — run the pipeline first.")
    else:
        f1, f2, f3, f4 = st.columns([2, 1, 1, 1])
        with f1:
            v_search = st.text_input("Search", placeholder="video id / title / uploader",
                                     key="v_search")
        with f2:
            v_min_success = st.number_input("Min Success Score", value=0.0, step=1.0,
                                            key="v_min_success")
        with f3:
            v_min_views = st.number_input("Min Views", value=0, step=1000, key="v_min_views")
        with f4:
            v_limit = st.number_input("Rows", min_value=10, max_value=1000, value=200, step=10,
                                      key="v_limit")
        v_hide_irr = st.checkbox("Hide irrelevant videos", value=True, key="v_hide_irr")

        videos = load_videos(
            settings.db_path,
            search=v_search,
            min_success=float(v_min_success),
            min_views=int(v_min_views),
            hide_irrelevant=v_hide_irr,
            limit=int(v_limit),
        )

        if videos.empty:
            st.info("No videos match the current filters.")
        else:
            irr_count = int(videos["irrelevant"].sum()) if "irrelevant" in videos.columns else 0
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("Videos", len(videos))
            m2.metric("Unique books (loaded)", int(videos["book_count"].sum()))
            m3.metric("Avg Success", f"{videos['success_score'].mean():.2f}")
            m4.metric("Avg Views", f"{videos['views'].mean():.0f}")
            m5.metric("Irrelevant", irr_count)

            view_v = videos.copy()
            view_v["hashtags"] = view_v["hashtags_json"].apply(
                lambda x: _fmt_tags(x or "[]")
            )
            display_cols = [
                "video_id", "source_url", "processed_at", "video_title", "uploader",
                "views", "success_score", "book_count", "irrelevant", "hashtags",
            ]
            view_v = view_v[display_cols]

            v_event = st.dataframe(
                view_v,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                column_config={
                    "source_url": st.column_config.LinkColumn(
                        "Source URL", display_text="Open TikTok"
                    ),
                    "book_count": st.column_config.NumberColumn("Books"),
                    "success_score": st.column_config.NumberColumn("Score", format="%.2f"),
                    "irrelevant": st.column_config.CheckboxColumn("Irrelevant"),
                    "hashtags": st.column_config.TextColumn("Hashtags"),
                    "video_title": st.column_config.TextColumn("Video Title"),
                },
            )

            st.markdown("### Video Inspector")
            sel_v = v_event.selection.rows
            if not sel_v:
                st.info("Click a row to inspect the video.")
            else:
                row = videos.iloc[sel_v[0]]
                vid = str(row["video_id"])

                if row.get("irrelevant"):
                    st.warning(f"Marked irrelevant: `{row.get('irrelevant_reason', '')}`")

                st.markdown(f"[Open TikTok]({row['source_url']})")

                tags = json.loads(row.get("hashtags_json") or "[]")
                if tags:
                    pills = "  ".join(
                        f"`{'#'+t if not t.startswith('#') else t}`" for t in tags
                    )
                    st.markdown(f"**Hashtags:** {pills}")

                st.markdown("#### Books in this video")
                linked_books = load_books_for_video(settings.db_path, vid)
                if linked_books.empty:
                    st.info("No books linked to this video.")
                else:
                    for _, brow in linked_books.iterrows():
                        label = brow["title"]
                        if brow.get("average_rating"):
                            label += f"  ★ {brow['average_rating']:.1f}"
                        with st.expander(label):
                            bc1, bc2 = st.columns([1, 4])
                            with bc1:
                                if brow.get("cover_image_url"):
                                    st.image(brow["cover_image_url"], width=80)
                            with bc2:
                                st.write(f"**Author:** {brow.get('author') or '—'}")
                                st.write(f"**Genre:** {brow.get('primary_genre') or '—'}")
                                st.write(f"**Published:** {brow.get('published_year') or '—'}")
                                st.write(f"**Confidence:** {brow.get('confidence', 0):.2f}")
                                st.write(f"**Source:** {brow.get('source') or '—'}")

                st.markdown("#### Raw data")
                tk = sel_v[0]
                tc1, tc2, tc3 = st.columns(3)
                with tc1:
                    if st.button("Transcript", key=f"vt_{tk}"):
                        _show_large_text("Transcript", row.get("transcript_text") or "")
                with tc2:
                    has_thumb = bool(row.get("thumbnail_text"))
                    lbl = "Thumbnail OCR" + ("" if has_thumb else " (empty)")
                    if st.button(lbl, key=f"vth_{tk}", disabled=not has_thumb):
                        _show_large_text("Thumbnail OCR", row.get("thumbnail_text") or "")
                with tc3:
                    if st.button("Raw Analysis JSON", key=f"vr_{tk}"):
                        _show_large_text("Raw Analysis JSON", row.get("raw_analysis_json") or "{}")


# ─────────────────────────────  BOOKS TAB  ───────────────────────────────────
with tab_books:
    st.subheader("Books")
    st.caption("Deduplicated across all processed videos.")

    if not _db_exists(settings.db_path):
        st.warning("No database yet — run the pipeline first.")
    else:
        bf1, bf2, bf3 = st.columns([3, 1, 1])
        with bf1:
            b_search = st.text_input("Search", placeholder="title / author", key="b_search")
        with bf2:
            b_min_videos = st.number_input("Min Videos", value=0, step=1, key="b_min_videos")
        with bf3:
            b_limit = st.number_input("Rows", min_value=10, max_value=1000, value=200, step=10,
                                      key="b_limit")

        books = load_books(
            settings.db_path,
            search=b_search,
            min_videos=int(b_min_videos),
            limit=int(b_limit),
        )

        if books.empty:
            st.info("No books match the current filters.")
        else:
            bm1, bm2, bm3 = st.columns(3)
            bm1.metric("Books", len(books))
            bm2.metric("Enriched", int((books["average_rating"] > 0).sum()))
            bm3.metric("Avg Rating", f"{books.loc[books['average_rating'] > 0, 'average_rating'].mean():.2f}"
                       if (books["average_rating"] > 0).any() else "—")

            view_b = books[[
                "cover_image_url", "display_title", "display_author",
                "primary_genre", "average_rating", "published_year",
                "isbn", "video_count",
            ]].copy()

            b_event = st.dataframe(
                view_b,
                use_container_width=True,
                hide_index=True,
                on_select="rerun",
                selection_mode="single-row",
                column_config={
                    "cover_image_url": st.column_config.ImageColumn("Cover", width="small"),
                    "display_title": st.column_config.TextColumn("Title"),
                    "display_author": st.column_config.TextColumn("Author"),
                    "primary_genre": st.column_config.TextColumn("Genre"),
                    "average_rating": st.column_config.NumberColumn("Rating", format="★ %.1f"),
                    "published_year": st.column_config.TextColumn("Year"),
                    "isbn": st.column_config.TextColumn("ISBN"),
                    "video_count": st.column_config.NumberColumn("Videos"),
                },
            )

            st.markdown("### Book Inspector")
            sel_b = b_event.selection.rows
            if not sel_b:
                st.info("Click a row to inspect the book.")
            else:
                brow = books.iloc[sel_b[0]]
                book_id = str(brow["book_id"])

                bi1, bi2 = st.columns([1, 4])
                with bi1:
                    if brow.get("cover_image_url"):
                        st.image(brow["cover_image_url"], width=120)
                with bi2:
                    st.markdown(f"### {brow.get('display_title') or brow.get('title')}")
                    st.markdown(f"**{brow.get('display_author') or brow.get('author') or '—'}**")
                    cols = st.columns(4)
                    cols[0].metric("Rating", f"★ {brow['average_rating']:.1f}"
                                   if brow.get("average_rating") else "—")
                    cols[1].metric("Videos", int(brow["video_count"]))
                    cols[2].metric("Pages", int(brow["page_count"]) if brow.get("page_count") else "—")
                    cols[3].metric("Year", brow.get("published_year") or "—")

                    details = []
                    if brow.get("isbn"):
                        details.append(f"ISBN: {brow['isbn']}")
                    if brow.get("publisher"):
                        details.append(f"Publisher: {brow['publisher']}")
                    if brow.get("primary_genre"):
                        details.append(f"Genre: {brow['primary_genre']} / {brow.get('sub_genre') or '—'}")
                    cats = json.loads(brow.get("categories_json") or "[]")
                    if cats:
                        details.append(f"Categories: {', '.join(cats)}")
                    for d in details:
                        st.caption(d)

                if brow.get("description"):
                    st.markdown(brow["description"][:500] + ("…" if len(brow["description"]) > 500 else ""))

                st.markdown("#### Appears in videos")
                linked_vids = load_videos_for_book(settings.db_path, book_id)
                if linked_vids.empty:
                    st.info("No linked videos found.")
                else:
                    lv_event = st.dataframe(
                        linked_vids,
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "source_url": st.column_config.LinkColumn(
                                "Source URL", display_text="Open TikTok"
                            ),
                            "video_title": st.column_config.TextColumn("Video Title"),
                            "success_score": st.column_config.NumberColumn("Score", format="%.2f"),
                            "confidence": st.column_config.NumberColumn("Confidence", format="%.2f"),
                        },
                    )

st.divider()
st.caption("Use Process to run new URLs · Videos to browse processed content · Books to explore the library.")
