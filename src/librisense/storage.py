from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import duckdb

from librisense.schemas import BookAnalysis, BookEnrichment, VideoDigest

logger = logging.getLogger(__name__)


# ── Key helpers ──────────────────────────────────────────────────────────────

def _cache_key(title: str, author: str) -> str:
    """Stable, normalised identifier for a book used as PK in both the books
    table and the enrichment cache."""
    return f"{title.lower().strip()}|{author.lower().strip()}"


# ── Enrichment cache (API-level) ─────────────────────────────────────────────

def get_enrichment_cache(db_path: str, keys: list[str]) -> dict[str, BookEnrichment]:
    """Return cached BookEnrichment objects keyed by cache_key."""
    if not keys:
        return {}
    path = Path(db_path)
    if not path.exists():
        return {}
    placeholders = ", ".join("?" for _ in keys)
    with duckdb.connect(str(path)) as con:
        rows = con.execute(
            f"SELECT cache_key, enrichment_json FROM book_enrichment_cache"
            f" WHERE cache_key IN ({placeholders})",
            keys,
        ).fetchall()
    result: dict[str, BookEnrichment] = {}
    for key, enrichment_json in rows:
        try:
            result[key] = BookEnrichment.model_validate_json(enrichment_json)
        except Exception:
            logger.warning("enrichment_cache.corrupt cache_key=%s", key)
    return result


def put_enrichment_cache(
    db_path: str,
    entries: list[tuple[str, str, str, BookEnrichment]],
) -> None:
    """Persist enrichment API results. entries = [(cache_key, title, author, enrichment)]"""
    if not entries:
        return
    init_db(db_path)
    with duckdb.connect(db_path) as con:
        for key, title, author, enrichment in entries:
            con.execute(
                """
                INSERT OR REPLACE INTO book_enrichment_cache
                    (cache_key, title, author, enrichment_json, cached_at)
                VALUES (?, ?, ?, ?::JSON, now())
                """,
                [key, title, author, enrichment.model_dump_json()],
            )
    logger.info("enrichment_cache.stored count=%s", len(entries))


# ── Schema ───────────────────────────────────────────────────────────────────

def init_db(db_path: str) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(path)) as con:

        # ── videos ────────────────────────────────────────────────────────
        con.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                video_id          VARCHAR PRIMARY KEY,
                run_id            VARCHAR NOT NULL,
                source_url        VARCHAR NOT NULL,
                processed_at      TIMESTAMP NOT NULL,
                video_title       VARCHAR,
                uploader          VARCHAR,
                duration          INTEGER,
                views             BIGINT,
                likes             BIGINT,
                saves             BIGINT,
                shares            BIGINT,
                comment_count     INTEGER,
                upload_date       VARCHAR,
                success_score     DOUBLE,
                share_to_view_ratio DOUBLE,
                irrelevant        BOOLEAN DEFAULT FALSE,
                irrelevant_reason VARCHAR DEFAULT '',
                prompt_version    VARCHAR,
                model_name        VARCHAR,
                model_hash        VARCHAR,
                temperature       DOUBLE,
                pov               VARCHAR,
                tense             VARCHAR,
                pacing            VARCHAR,
                twist_type        VARCHAR,
                visual_style      VARCHAR,
                cover_type        VARCHAR,
                length_tag        VARCHAR,
                emotional_roi     VARCHAR,
                audience_age      VARCHAR,
                major_tropes_json JSON,
                micro_hooks_json  JSON,
                entities_json     JSON,
                hashtags_json     JSON,
                transcript_text   VARCHAR,
                thumbnail_url     VARCHAR,
                thumbnail_text    VARCHAR,
                raw_digest_json   JSON,
                raw_analysis_json JSON
            );
        """)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_videos_processed_at ON videos(processed_at);"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_videos_success_score ON videos(success_score);"
        )

        # ── books ─────────────────────────────────────────────────────────
        con.execute("""
            CREATE TABLE IF NOT EXISTS books (
                book_id           VARCHAR PRIMARY KEY,
                title             VARCHAR NOT NULL,
                author            VARCHAR,
                primary_genre     VARCHAR,
                sub_genre         VARCHAR,
                google_books_id   VARCHAR,
                confirmed_title   VARCHAR,
                confirmed_author  VARCHAR,
                isbn              VARCHAR,
                published_year    VARCHAR,
                page_count        INTEGER,
                publisher         VARCHAR,
                description       VARCHAR,
                cover_image_url   VARCHAR,
                average_rating    DOUBLE,
                ratings_count     INTEGER,
                categories_json   JSON,
                first_seen_at     TIMESTAMP NOT NULL,
                last_seen_at      TIMESTAMP NOT NULL
            );
        """)

        # ── video_books ────────────────────────────────────────────────────
        con.execute("""
            CREATE TABLE IF NOT EXISTS video_books (
                video_id   VARCHAR NOT NULL,
                book_id    VARCHAR NOT NULL,
                confidence DOUBLE,
                source     VARCHAR,
                run_id     VARCHAR NOT NULL,
                PRIMARY KEY (video_id, book_id)
            );
        """)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_vb_video_id ON video_books(video_id);"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_vb_book_id ON video_books(book_id);"
        )

        # ── enrichment cache ───────────────────────────────────────────────
        con.execute("""
            CREATE TABLE IF NOT EXISTS book_enrichment_cache (
                cache_key      VARCHAR PRIMARY KEY,
                title          VARCHAR NOT NULL,
                author         VARCHAR NOT NULL,
                enrichment_json JSON NOT NULL,
                cached_at      TIMESTAMP NOT NULL
            );
        """)


# ── Persistence ───────────────────────────────────────────────────────────────

def _upsert_book(
    con: duckdb.DuckDBPyConnection,
    book_id: str,
    title: str,
    author: str,
    primary_genre: str,
    sub_genre: str,
    enrichment: Any,  # BookEnrichment | None
) -> None:
    existing = con.execute(
        "SELECT google_books_id FROM books WHERE book_id = ?", [book_id]
    ).fetchone()

    enr = enrichment
    has_enr = enr is not None and bool(enr.google_books_id)

    if existing is None:
        con.execute(
            """
            INSERT INTO books (
                book_id, title, author, primary_genre, sub_genre,
                google_books_id, confirmed_title, confirmed_author,
                isbn, published_year, page_count, publisher,
                description, cover_image_url, average_rating, ratings_count,
                categories_json, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::JSON, now(), now())
            """,
            [
                book_id, title, author, primary_genre, sub_genre,
                enr.google_books_id if enr else "",
                enr.confirmed_title if enr else "",
                enr.confirmed_author if enr else "",
                enr.isbn if enr else "",
                enr.published_year if enr else "",
                enr.page_count if enr else 0,
                enr.publisher if enr else "",
                enr.description if enr else "",
                enr.cover_image_url if enr else "",
                enr.average_rating if enr else 0.0,
                enr.ratings_count if enr else 0,
                json.dumps(enr.categories if enr else [], ensure_ascii=True),
            ],
        )
    else:
        if has_enr:
            con.execute(
                """
                UPDATE books SET
                    last_seen_at     = now(),
                    primary_genre    = COALESCE(NULLIF(?, ''), primary_genre),
                    sub_genre        = COALESCE(NULLIF(?, ''), sub_genre),
                    google_books_id  = ?,
                    confirmed_title  = ?,
                    confirmed_author = ?,
                    isbn             = COALESCE(NULLIF(?, ''), isbn),
                    published_year   = COALESCE(NULLIF(?, ''), published_year),
                    page_count       = CASE WHEN ? > 0 THEN ? ELSE page_count END,
                    publisher        = COALESCE(NULLIF(?, ''), publisher),
                    description      = COALESCE(NULLIF(?, ''), description),
                    cover_image_url  = COALESCE(NULLIF(?, ''), cover_image_url),
                    average_rating   = CASE WHEN ? > 0 THEN ? ELSE average_rating END,
                    ratings_count    = CASE WHEN ? > 0 THEN ? ELSE ratings_count END,
                    categories_json  = CASE WHEN ? != '[]' THEN ?::JSON ELSE categories_json END
                WHERE book_id = ?
                """,
                [
                    primary_genre, sub_genre,
                    enr.google_books_id, enr.confirmed_title, enr.confirmed_author,
                    enr.isbn, enr.published_year,
                    enr.page_count, enr.page_count,
                    enr.publisher, enr.description, enr.cover_image_url,
                    enr.average_rating, enr.average_rating,
                    enr.ratings_count, enr.ratings_count,
                    json.dumps(enr.categories, ensure_ascii=True),
                    json.dumps(enr.categories, ensure_ascii=True),
                    book_id,
                ],
            )
        else:
            con.execute(
                "UPDATE books SET last_seen_at = now() WHERE book_id = ?", [book_id]
            )


def persist_analysis(
    db_path: str,
    *,
    run_id: str,
    digest: VideoDigest,
    analysis: BookAnalysis,
) -> None:
    init_db(db_path)
    with duckdb.connect(db_path) as con:

        # ── video row ──────────────────────────────────────────────────────
        con.execute(
            """
            INSERT OR REPLACE INTO videos (
                video_id, run_id, source_url, processed_at,
                video_title, uploader, duration,
                views, likes, saves, shares, comment_count, upload_date,
                success_score, share_to_view_ratio,
                irrelevant, irrelevant_reason,
                prompt_version, model_name, model_hash, temperature,
                pov, tense, pacing, twist_type,
                visual_style, cover_type, length_tag,
                emotional_roi, audience_age,
                major_tropes_json, micro_hooks_json,
                entities_json, hashtags_json,
                transcript_text, thumbnail_url, thumbnail_text,
                raw_digest_json, raw_analysis_json
            ) VALUES (
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?,
                ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?,
                ?::JSON, ?::JSON,
                ?::JSON, ?::JSON,
                ?, ?, ?,
                ?::JSON, ?::JSON
            )
            """,
            [
                analysis.video_id, run_id, digest.source_url, analysis.processed_at,
                digest.title, digest.uploader, digest.duration,
                analysis.market_data.views, digest.likes,
                analysis.market_data.saves, analysis.market_data.shares,
                digest.comment_count, digest.upload_date,
                analysis.market_data.success_score, analysis.market_data.share_to_view_ratio,
                analysis.irrelevant, analysis.irrelevant_reason,
                analysis.prompt_version, analysis.model_name,
                analysis.model_hash, analysis.temperature,
                analysis.mechanicals.pov, analysis.mechanicals.tense, analysis.mechanicals.pacing,
                analysis.hook.twist_type,
                analysis.aesthetic.visual_style, analysis.aesthetic.cover_type,
                analysis.aesthetic.length_tag,
                analysis.sentiment.emotional_roi, analysis.sentiment.audience_age,
                json.dumps(analysis.hook.major_tropes, ensure_ascii=True),
                json.dumps(analysis.hook.micro_hooks, ensure_ascii=True),
                json.dumps(digest.entities, ensure_ascii=True),
                json.dumps(digest.tags, ensure_ascii=True),
                digest.transcript, digest.thumbnail_url, digest.thumbnail_text,
                json.dumps(digest.model_dump(mode="json"), ensure_ascii=True),
                json.dumps(analysis.model_dump(mode="json"), ensure_ascii=True),
            ],
        )

        # ── book rows + junction ───────────────────────────────────────────
        for book in analysis.books:
            book_id = _cache_key(book.title, book.author)
            _upsert_book(
                con,
                book_id=book_id,
                title=book.title,
                author=book.author,
                primary_genre=book.primary_genre,
                sub_genre=book.sub_genre,
                enrichment=book.enrichment,
            )
            con.execute(
                """
                INSERT OR REPLACE INTO video_books (video_id, book_id, confidence, source, run_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                [analysis.video_id, book_id, book.confidence, book.source, run_id],
            )

    logger.info(
        "storage.persisted run_id=%s video_id=%s books=%s",
        run_id, analysis.video_id, len(analysis.books),
    )


def clear_db(db_path: str) -> int:
    init_db(db_path)
    with duckdb.connect(db_path) as con:
        con.execute("DELETE FROM video_books")
        con.execute("DELETE FROM books")
        result = con.execute("DELETE FROM videos").fetchone()
    deleted_count = int(result[0]) if result and result[0] is not None else 0
    logger.warning("storage.cleared db_path=%s deleted_videos=%s", db_path, deleted_count)
    return deleted_count
