#!/usr/bin/env python3
"""
Re-enrich all books in the DB that have no Google Books data.

Usage:
    .venv/bin/python scripts/enrich_books.py [--db-path PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

# Allow importing from src/
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import duckdb
import httpx

from librisense.config import Settings
from librisense.pipeline.enrichment import _build_fuzzy_query, _build_query, _google_query, _parse_response
from librisense.storage import init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("enrich_books")


def _load_unenriched(db_path: str) -> list[dict]:
    with duckdb.connect(db_path, read_only=True) as con:
        rows = con.execute(
            """
            SELECT book_id, title, author
            FROM books
            WHERE google_books_id IS NULL OR google_books_id = ''
            ORDER BY last_seen_at DESC
            """
        ).fetchall()
    return [{"book_id": r[0], "title": r[1], "author": r[2] or ""} for r in rows]


async def _fetch_one(
    book: dict,
    client: httpx.AsyncClient,
    api_key: str,
) -> tuple[str, object]:
    """Three-attempt lookup: exact → 'The ' prefix → fuzzy."""
    title, author = book["title"], book["author"]

    class _P:
        pass

    def _proxy(t: str, a: str) -> _P:
        p = _P()
        p.title = t  # type: ignore[attr-defined]
        p.author = a  # type: ignore[attr-defined]
        return p

    try:
        # 1. Exact
        result = await _google_query(_build_query(_proxy(title, author)), client, api_key)  # type: ignore[arg-type]
        if result:
            return book["book_id"], result

        # 2. "The " prefix
        if not title.lower().startswith("the "):
            result = await _google_query(_build_query(_proxy("The " + title, author)), client, api_key)  # type: ignore[arg-type]
            if result:
                logger.info("fetch_retry_the book_id=%s confirmed=%r", book["book_id"], result.confirmed_title)  # type: ignore[union-attr]
                return book["book_id"], result

        # 3. Fuzzy (unquoted keywords, no author) — only for short titles (≤4 words)
        if len(title.split()) <= 4:
            result = await _google_query(_build_fuzzy_query(title), client, api_key)
            if result:
                logger.info("fetch_retry_fuzzy book_id=%s confirmed=%r", book["book_id"], result.confirmed_title)  # type: ignore[union-attr]
            return book["book_id"], result

        return book["book_id"], None

    except Exception as exc:
        logger.error("fetch_failed book_id=%s title=%r error=%s", book["book_id"], title, exc)
        return book["book_id"], None


def _apply_enrichment(db_path: str, book_id: str, enr: object) -> None:
    with duckdb.connect(db_path) as con:
        con.execute(
            """
            UPDATE books SET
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
                categories_json  = CASE WHEN ? != '[]' THEN ?::JSON ELSE categories_json END,
                last_seen_at     = now()
            WHERE book_id = ?
            """,
            [
                enr.google_books_id, enr.confirmed_title, enr.confirmed_author,  # type: ignore[union-attr]
                enr.isbn, enr.published_year,  # type: ignore[union-attr]
                enr.page_count, enr.page_count,  # type: ignore[union-attr]
                enr.publisher, enr.description, enr.cover_image_url,  # type: ignore[union-attr]
                enr.average_rating, enr.average_rating,  # type: ignore[union-attr]
                enr.ratings_count, enr.ratings_count,  # type: ignore[union-attr]
                json.dumps(enr.categories, ensure_ascii=True),  # type: ignore[union-attr]
                json.dumps(enr.categories, ensure_ascii=True),  # type: ignore[union-attr]
                book_id,
            ],
        )


async def run(db_path: str, api_key: str, dry_run: bool) -> None:
    books = _load_unenriched(db_path)
    total = len(books)
    logger.info("enrich_books.start total_unenriched=%s dry_run=%s", total, dry_run)
    if total == 0:
        logger.info("enrich_books.done nothing_to_do")
        return

    hits = misses = errors = 0

    async with httpx.AsyncClient() as client:
        # Process in batches of 5 to avoid rate-limiting
        batch_size = 5
        for i in range(0, total, batch_size):
            batch = books[i : i + batch_size]
            results = await asyncio.gather(*[
                _fetch_one(b, client, api_key) for b in batch
            ])
            for book_id, enr in results:
                if enr is None:
                    misses += 1
                    book = next(b for b in batch if b["book_id"] == book_id)
                    logger.error(
                        "enrich_books.no_match book_id=%s title=%r author=%r",
                        book_id, book["title"], book["author"],
                    )
                else:
                    hits += 1
                    logger.info(
                        "enrich_books.hit book_id=%s confirmed=%r rating=%.1f",
                        book_id, enr.confirmed_title, enr.average_rating,  # type: ignore[union-attr]
                    )
                    if not dry_run:
                        _apply_enrichment(db_path, book_id, enr)
            logger.info(
                "enrich_books.progress processed=%s/%s hits=%s misses=%s errors=%s",
                min(i + batch_size, total), total, hits, misses, errors,
            )

    logger.info(
        "enrich_books.done total=%s hits=%s misses=%s errors=%s dry_run=%s",
        total, hits, misses, errors, dry_run,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-enrich unenriched books via Google Books API")
    parser.add_argument("--db-path", default=None, help="Path to DuckDB file (default: from env/settings)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch but do not write to DB")
    args = parser.parse_args()

    settings = Settings()
    db_path = args.db_path or settings.db_path
    api_key = settings.google_books_api_key

    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    init_db(db_path)
    asyncio.run(run(db_path, api_key, args.dry_run))


if __name__ == "__main__":
    main()
