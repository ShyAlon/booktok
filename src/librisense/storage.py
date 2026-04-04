from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import duckdb

from librisense.schemas import BookAnalysis, BookEnrichment, VideoDigest

logger = logging.getLogger(__name__)


def _ensure_books_analysis_columns(con: duckdb.DuckDBPyConnection) -> None:
    existing = {
        str(row[1]).lower()
        for row in con.execute("PRAGMA table_info('books_analysis')").fetchall()
    }
    migrations: list[tuple[str, str]] = [
        ("transcript_text", "VARCHAR"),
        ("spacy_entities_json", "JSON"),
        ("llm_entities_json", "JSON"),
        ("books_json", "JSON"),
        ("irrelevant", "BOOLEAN"),
        ("irrelevant_reason", "VARCHAR"),
        ("thumbnail_text", "VARCHAR"),
        ("hashtags_json", "JSON"),
    ]
    for name, typ in migrations:
        if name not in existing:
            con.execute(f"ALTER TABLE books_analysis ADD COLUMN {name} {typ};")
            logger.info("storage.migration_added_column column=%s type=%s", name, typ)


def _derive_llm_entities(analysis: BookAnalysis) -> list[str]:
    candidates: list[Any] = [
        analysis.identity.title,
        analysis.identity.author,
        analysis.identity.primary_genre,
        analysis.identity.sub_genre,
        analysis.hook.twist_type,
        analysis.aesthetic.visual_style,
        analysis.aesthetic.cover_type,
        analysis.aesthetic.length_tag,
        analysis.sentiment.emotional_roi,
        analysis.sentiment.audience_age,
        *analysis.hook.major_tropes,
        *analysis.hook.micro_hooks,
    ]
    # Add books from the books list
    for book in analysis.books:
        candidates.append(book.title)
        if book.author:
            candidates.append(book.author)
        if book.primary_genre:
            candidates.append(book.primary_genre)
        if book.sub_genre:
            candidates.append(book.sub_genre)

    entities: list[str] = []
    for value in candidates:
        text = str(value).strip()
        if not text:
            continue
        if text.lower().startswith("unknown"):
            continue
        if text not in entities:
            entities.append(text)
    return entities[:40]


def _cache_key(title: str, author: str) -> str:
    return f"{title.lower().strip()}|{author.lower().strip()}"


def get_enrichment_cache(db_path: str, keys: list[str]) -> dict[str, BookEnrichment]:
    """Return cached BookEnrichment objects keyed by cache_key for any that exist."""
    if not keys:
        return {}
    path = Path(db_path)
    if not path.exists():
        return {}
    placeholders = ", ".join("?" for _ in keys)
    with duckdb.connect(str(path)) as con:
        rows = con.execute(
            f"SELECT cache_key, enrichment_json FROM book_enrichment_cache WHERE cache_key IN ({placeholders})",
            keys,
        ).fetchall()
    result: dict[str, BookEnrichment] = {}
    for cache_key, enrichment_json in rows:
        try:
            result[cache_key] = BookEnrichment.model_validate_json(enrichment_json)
        except Exception:
            logger.warning("enrichment_cache.corrupt cache_key=%s", cache_key)
    return result


def put_enrichment_cache(
    db_path: str,
    entries: list[tuple[str, str, str, BookEnrichment]],
) -> None:
    """Persist enrichment results. entries = [(cache_key, title, author, enrichment), ...]"""
    if not entries:
        return
    init_db(db_path)
    with duckdb.connect(db_path) as con:
        for cache_key, title, author, enrichment in entries:
            con.execute(
                """
                INSERT OR REPLACE INTO book_enrichment_cache
                    (cache_key, title, author, enrichment_json, cached_at)
                VALUES (?, ?, ?, ?::JSON, now())
                """,
                [cache_key, title, author, enrichment.model_dump_json()],
            )
    logger.info("enrichment_cache.stored count=%s", len(entries))


def init_db(db_path: str) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(path)) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS books_analysis (
                run_id VARCHAR NOT NULL,
                video_id VARCHAR NOT NULL,
                source_url VARCHAR NOT NULL,
                processed_at TIMESTAMP NOT NULL,
                prompt_version VARCHAR NOT NULL,
                model_name VARCHAR NOT NULL,
                model_hash VARCHAR NOT NULL,
                temperature DOUBLE NOT NULL,
                title VARCHAR NOT NULL,
                author VARCHAR NOT NULL,
                primary_genre VARCHAR NOT NULL,
                sub_genre VARCHAR NOT NULL,
                pov VARCHAR NOT NULL,
                tense VARCHAR NOT NULL,
                pacing VARCHAR NOT NULL,
                twist_type VARCHAR NOT NULL,
                visual_style VARCHAR NOT NULL,
                cover_type VARCHAR NOT NULL,
                length_tag VARCHAR NOT NULL,
                emotional_roi VARCHAR NOT NULL,
                audience_age VARCHAR NOT NULL,
                views BIGINT NOT NULL,
                saves BIGINT NOT NULL,
                shares BIGINT NOT NULL,
                likes BIGINT NOT NULL,
                share_to_view_ratio DOUBLE NOT NULL,
                success_score DOUBLE NOT NULL,
                entities_json JSON NOT NULL,
                transcript_text VARCHAR,
                spacy_entities_json JSON,
                llm_entities_json JSON,
                major_tropes_json JSON NOT NULL,
                micro_hooks_json JSON NOT NULL,
                raw_digest_json JSON NOT NULL,
                raw_analysis_json JSON NOT NULL,
                irrelevant BOOLEAN NOT NULL DEFAULT FALSE,
                irrelevant_reason VARCHAR NOT NULL DEFAULT ''
            );
            """
        )
        _ensure_books_analysis_columns(con)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_books_analysis_video_id ON books_analysis(video_id);"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_books_analysis_success_score ON books_analysis(success_score);"
        )
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS book_enrichment_cache (
                cache_key VARCHAR PRIMARY KEY,
                title VARCHAR NOT NULL,
                author VARCHAR NOT NULL,
                enrichment_json JSON NOT NULL,
                cached_at TIMESTAMP NOT NULL
            );
            """
        )


def persist_analysis(
    db_path: str,
    *,
    run_id: str,
    digest: VideoDigest,
    analysis: BookAnalysis,
) -> None:
    init_db(db_path)
    llm_entities = _derive_llm_entities(analysis)
    with duckdb.connect(db_path) as con:
        con.execute(
            """
            INSERT INTO books_analysis (
                run_id,
                video_id,
                source_url,
                processed_at,
                prompt_version,
                model_name,
                model_hash,
                temperature,
                title,
                author,
                primary_genre,
                sub_genre,
                pov,
                tense,
                pacing,
                twist_type,
                visual_style,
                cover_type,
                length_tag,
                emotional_roi,
                audience_age,
                views,
                saves,
                shares,
                likes,
                share_to_view_ratio,
                success_score,
                entities_json,
                transcript_text,
                spacy_entities_json,
                llm_entities_json,
                major_tropes_json,
                micro_hooks_json,
                books_json,
                raw_digest_json,
                raw_analysis_json,
                irrelevant,
                irrelevant_reason,
                thumbnail_text,
                hashtags_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::JSON, ?, ?::JSON, ?::JSON, ?::JSON, ?::JSON, ?::JSON, ?::JSON, ?::JSON, ?, ?, ?, ?::JSON)
            """,
            [
                run_id,
                analysis.video_id,
                digest.source_url,
                analysis.processed_at,
                analysis.prompt_version,
                analysis.model_name,
                analysis.model_hash,
                analysis.temperature,
                analysis.identity.title,
                analysis.identity.author,
                analysis.identity.primary_genre,
                analysis.identity.sub_genre,
                analysis.mechanicals.pov,
                analysis.mechanicals.tense,
                analysis.mechanicals.pacing,
                analysis.hook.twist_type,
                analysis.aesthetic.visual_style,
                analysis.aesthetic.cover_type,
                analysis.aesthetic.length_tag,
                analysis.sentiment.emotional_roi,
                analysis.sentiment.audience_age,
                analysis.market_data.views,
                analysis.market_data.saves,
                analysis.market_data.shares,
                digest.likes,
                analysis.market_data.share_to_view_ratio,
                analysis.market_data.success_score,
                json.dumps(digest.entities, ensure_ascii=True),
                digest.transcript,
                json.dumps(digest.entities, ensure_ascii=True),
                json.dumps(llm_entities, ensure_ascii=True),
                json.dumps(analysis.hook.major_tropes, ensure_ascii=True),
                json.dumps(analysis.hook.micro_hooks, ensure_ascii=True),
                json.dumps([book.model_dump(mode="json") for book in analysis.books], ensure_ascii=True),
                json.dumps(digest.model_dump(mode="json"), ensure_ascii=True),
                json.dumps(analysis.model_dump(mode="json"), ensure_ascii=True),
                analysis.irrelevant,
                analysis.irrelevant_reason,
                digest.thumbnail_text,
                json.dumps(digest.tags, ensure_ascii=True),
            ],
        )
    logger.info(
        "storage.persisted run_id=%s video_id=%s db_path=%s transcript_chars=%s spacy_entities=%s llm_entities=%s books=%s",
        run_id,
        analysis.video_id,
        db_path,
        len(digest.transcript),
        len(digest.entities),
        len(llm_entities),
        len(analysis.books),
    )


def clear_db(db_path: str) -> int:
    init_db(db_path)
    with duckdb.connect(db_path) as con:
        deleted = con.execute("DELETE FROM books_analysis").fetchone()
    deleted_count = int(deleted[0]) if deleted and deleted[0] is not None else 0
    logger.warning("storage.cleared db_path=%s deleted_rows=%s", db_path, deleted_count)
    return deleted_count
