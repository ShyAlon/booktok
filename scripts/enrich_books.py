#!/usr/bin/env python3
"""
Re-enrich all books in the DB that have no Google Books data, then deduplicate.

Deduplication runs in two passes:
  1. By google_books_id  — same external ID → definite duplicate
  2. By confirmed_title  — same canonical title (case-insensitive) → probable duplicate

For each duplicate group the book with the earliest first_seen_at is the winner.
All video_books rows pointing at losers are retargeted to the winner (with conflict
resolution: keep the higher-confidence row when both already exist), then the
loser book rows are deleted.

Usage:
    .venv/bin/python scripts/enrich_books.py [--db-path PATH] [--dry-run]
    .venv/bin/python scripts/enrich_books.py --dedup-only [--db-path PATH] [--dry-run]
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

        # 3. Exact title, no author
        if author:
            result = await _google_query(_build_query(_proxy(title, "")), client, api_key)  # type: ignore[arg-type]
            if result:
                logger.info("fetch_retry_no_author book_id=%s confirmed=%r", book["book_id"], result.confirmed_title)  # type: ignore[union-attr]
                return book["book_id"], result

        # 4. Fuzzy (unquoted keywords, no author) — only for short titles (≤4 words)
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


def _merge_group(con: duckdb.DuckDBPyConnection, winner_id: str, loser_ids: list[str], dry_run: bool) -> int:
    """Retarget video_books from losers → winner, then delete loser book rows.
    Returns number of books deleted."""
    for loser_id in loser_ids:
        # Find all video_books rows for this loser
        rows = con.execute(
            "SELECT video_id, confidence, source, run_id FROM video_books WHERE book_id = ?",
            [loser_id],
        ).fetchall()
        for video_id, confidence, source, run_id in rows:
            existing = con.execute(
                "SELECT confidence FROM video_books WHERE video_id = ? AND book_id = ?",
                [video_id, winner_id],
            ).fetchone()
            if existing is None:
                # No row for winner yet → retarget
                if not dry_run:
                    con.execute(
                        "UPDATE video_books SET book_id = ? WHERE video_id = ? AND book_id = ?",
                        [winner_id, video_id, loser_id],
                    )
            else:
                # Winner already linked to this video; keep higher confidence
                if not dry_run:
                    if confidence is not None and (existing[0] is None or confidence > existing[0]):
                        con.execute(
                            "UPDATE video_books SET confidence = ? WHERE video_id = ? AND book_id = ?",
                            [confidence, video_id, winner_id],
                        )
                    con.execute(
                        "DELETE FROM video_books WHERE video_id = ? AND book_id = ?",
                        [video_id, loser_id],
                    )
        # Delete any remaining video_books rows for loser (shouldn't be any, but safety)
        if not dry_run:
            con.execute("DELETE FROM video_books WHERE book_id = ?", [loser_id])
            con.execute("DELETE FROM books WHERE book_id = ?", [loser_id])
    return len(loser_ids)


def deduplicate_books(db_path: str, dry_run: bool) -> dict:
    """Merge duplicate book rows, preserving video relationships.

    Pass 1: group by google_books_id (definite duplicates)
    Pass 2: group by lower(trim(confirmed_title)) (probable duplicates, only for enriched books)

    Returns a stats dict.
    """
    stats = {"pass1_groups": 0, "pass2_groups": 0, "books_deleted": 0}

    with duckdb.connect(db_path) as con:
        # ── Pass 1: same google_books_id ────────────────────────────────────
        groups_1 = con.execute(
            """
            SELECT google_books_id,
                   list(book_id ORDER BY first_seen_at ASC) AS ids
            FROM books
            WHERE google_books_id IS NOT NULL AND google_books_id != ''
            GROUP BY google_books_id
            HAVING count(*) > 1
            """
        ).fetchall()

        for gbooks_id, book_ids in groups_1:
            winner, *losers = book_ids
            logger.info(
                "dedup.pass1 google_books_id=%s winner=%s losers=%s",
                gbooks_id, winner, losers,
            )
            deleted = _merge_group(con, winner, losers, dry_run)
            stats["pass1_groups"] += 1
            stats["books_deleted"] += deleted

        # ── Pass 2: same confirmed_title (enriched, no google_books_id clash) ─
        groups_2 = con.execute(
            """
            SELECT lower(trim(confirmed_title)) AS norm_title,
                   list(book_id ORDER BY first_seen_at ASC) AS ids
            FROM books
            WHERE confirmed_title IS NOT NULL AND confirmed_title != ''
            GROUP BY lower(trim(confirmed_title))
            HAVING count(*) > 1
            """
        ).fetchall()

        for norm_title, book_ids in groups_2:
            # Skip if all of these were already handled by pass 1
            existing = con.execute(
                f"SELECT book_id FROM books WHERE book_id IN ({','.join('?' * len(book_ids))})",
                book_ids,
            ).fetchall()
            surviving = [r[0] for r in existing]
            if len(surviving) <= 1:
                continue
            winner, *losers = surviving
            logger.info(
                "dedup.pass2 confirmed_title=%r winner=%s losers=%s",
                norm_title, winner, losers,
            )
            deleted = _merge_group(con, winner, losers, dry_run)
            stats["pass2_groups"] += 1
            stats["books_deleted"] += deleted

    logger.info(
        "dedup.done pass1_groups=%s pass2_groups=%s books_deleted=%s dry_run=%s",
        stats["pass1_groups"], stats["pass2_groups"], stats["books_deleted"], dry_run,
    )
    return stats


async def run(db_path: str, api_key: str, dry_run: bool) -> None:
    books = _load_unenriched(db_path)
    total = len(books)
    logger.info("enrich_books.start total_unenriched=%s dry_run=%s", total, dry_run)
    if total == 0:
        logger.info("enrich_books.done nothing_to_do")
        return

    hits = misses = errors = 0

    async with httpx.AsyncClient() as client:
        for i, book in enumerate(books):
            book_id, enr = await _fetch_one(book, client, api_key)
            if enr is None:
                misses += 1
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
            if (i + 1) % 10 == 0 or i + 1 == total:
                logger.info(
                    "enrich_books.progress processed=%s/%s hits=%s misses=%s errors=%s",
                    i + 1, total, hits, misses, errors,
                )
            # Small delay between requests to stay well under rate limits
            await asyncio.sleep(0.5)

    logger.info(
        "enrich_books.done total=%s hits=%s misses=%s errors=%s dry_run=%s",
        total, hits, misses, errors, dry_run,
    )

    logger.info("dedup.start")
    deduplicate_books(db_path, dry_run)


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-enrich unenriched books via Google Books API")
    parser.add_argument("--db-path", default=None, help="Path to DuckDB file (default: from env/settings)")
    parser.add_argument("--dry-run", action="store_true", help="Fetch but do not write to DB")
    parser.add_argument("--dedup-only", action="store_true", help="Skip enrichment, only deduplicate")
    args = parser.parse_args()

    settings = Settings()
    db_path = args.db_path or settings.db_path
    api_key = settings.google_books_api_key

    if not Path(db_path).exists():
        logger.error("DB not found: %s", db_path)
        sys.exit(1)

    init_db(db_path)
    if args.dedup_only:
        deduplicate_books(db_path, args.dry_run)
    else:
        asyncio.run(run(db_path, api_key, args.dry_run))


if __name__ == "__main__":
    main()
