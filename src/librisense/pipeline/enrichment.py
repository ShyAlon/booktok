from __future__ import annotations

import asyncio
import logging
from typing import Optional

import httpx

from librisense.config import Settings
from librisense.logging_utils import trace_span
from librisense.schemas import Book, BookAnalysis, BookEnrichment
from librisense.storage import _cache_key, get_enrichment_cache, put_enrichment_cache

logger = logging.getLogger(__name__)

_GOOGLE_BOOKS_URL = "https://www.googleapis.com/books/v1/volumes"


def _build_query(book: Book) -> str:
    parts = [f'intitle:"{book.title}"']
    if book.author:
        parts.append(f'inauthor:"{book.author}"')
    return " ".join(parts)


def _build_fuzzy_query(title: str) -> str:
    """Unquoted word-level intitle search — tolerates wrong/missing articles."""
    words = " ".join(w for w in title.split() if w.lower() not in {"a", "an", "the"})
    return f"intitle:{words}"


def _parse_response(data: dict) -> Optional[BookEnrichment]:
    items = data.get("items")
    if not items:
        return None

    info = items[0].get("volumeInfo", {})

    isbn = ""
    for identifier in info.get("industryIdentifiers", []):
        if identifier.get("type") == "ISBN_13":
            isbn = identifier.get("identifier", "")
            break
        if identifier.get("type") == "ISBN_10" and not isbn:
            isbn = identifier.get("identifier", "")

    published_date = info.get("publishedDate", "")
    published_year = published_date[:4] if published_date else ""

    image_links = info.get("imageLinks", {})
    cover_url = image_links.get("thumbnail") or image_links.get("smallThumbnail") or ""
    if cover_url.startswith("http://"):
        cover_url = "https://" + cover_url[7:]

    return BookEnrichment(
        google_books_id=items[0].get("id", ""),
        confirmed_title=info.get("title", ""),
        confirmed_author=", ".join(info.get("authors") or []),
        isbn=isbn,
        published_year=published_year,
        page_count=int(info.get("pageCount") or 0),
        publisher=info.get("publisher", ""),
        description=info.get("description", ""),
        cover_image_url=cover_url,
        average_rating=float(info.get("averageRating") or 0.0),
        ratings_count=int(info.get("ratingsCount") or 0),
        categories=list(info.get("categories") or []),
    )


async def _google_query(
    query: str,
    client: httpx.AsyncClient,
    api_key: str,
) -> Optional[BookEnrichment]:
    params: dict[str, str] = {
        "q": query,
        "maxResults": "1",
        "fields": (
            "items(id,volumeInfo(title,authors,publishedDate,pageCount,publisher,"
            "description,categories,averageRating,ratingsCount,"
            "industryIdentifiers,imageLinks))"
        ),
        "langRestrict": "en",
    }
    if api_key:
        params["key"] = api_key

    for attempt in range(5):
        response = await client.get(_GOOGLE_BOOKS_URL, params=params, timeout=10.0)
        if response.status_code == 200:
            return _parse_response(response.json())
        if response.status_code == 429 or response.status_code >= 500:
            wait = 2 ** attempt  # 1, 2, 4, 8, 16s
            logger.warning("google_books.retry status=%s attempt=%s wait=%ss query=%r",
                           response.status_code, attempt + 1, wait, query[:80])
            await asyncio.sleep(wait)
            continue
        # 4xx other than 429 → not retryable
        response.raise_for_status()

    response.raise_for_status()  # re-raise after exhausting retries
    return None  # unreachable


async def _fetch_from_google(
    book: Book,
    client: httpx.AsyncClient,
    settings: Settings,
    run_id: str,
) -> Optional[BookEnrichment]:
    api_key = settings.google_books_api_key
    with trace_span("enrichment.google_books", {"run_id": run_id, "title": book.title}):
        # 1. Exact match
        result = await _google_query(_build_query(book), client, api_key)
        if result:
            return result

        # 2. Retry with "The " prefix
        if not book.title.lower().startswith("the "):
            retry_book = book.model_copy(update={"title": "The " + book.title})
            result = await _google_query(_build_query(retry_book), client, api_key)
            if result:
                logger.info("enrichment.retry_the run_id=%s title=%r confirmed=%r",
                            run_id, book.title, result.confirmed_title)
                return result

        # 3. Exact title, no author (helps when LLM got the author wrong)
        if book.author:
            title_only_book = book.model_copy(update={"author": ""})
            result = await _google_query(_build_query(title_only_book), client, api_key)
            if result:
                logger.info("enrichment.retry_no_author run_id=%s title=%r confirmed=%r",
                            run_id, book.title, result.confirmed_title)
                return result

        # 4. Fuzzy: unquoted keywords, no author — only for short titles (≤4 words)
        #    where the main issue is a wrong/missing article, not a garbled title.
        if len(book.title.split()) <= 4:
            result = await _google_query(_build_fuzzy_query(book.title), client, api_key)
            if result:
                logger.info("enrichment.retry_fuzzy run_id=%s title=%r confirmed=%r",
                            run_id, book.title, result.confirmed_title)
            return result
        return None


async def enrich_books(
    analysis: BookAnalysis,
    settings: Settings,
    run_id: str,
) -> BookAnalysis:
    """Enrich each high-confidence book with Google Books metadata.

    Cache lookups and writes go through DuckDB so repeated runs never
    re-query the external API for a title that has already been seen.
    Books below settings.enrich_min_confidence are left untouched.
    """
    eligible_indices = [
        i for i, b in enumerate(analysis.books)
        if b.confidence >= settings.enrich_min_confidence
    ]

    if not eligible_indices:
        logger.info(
            "enrichment.skip run_id=%s video_id=%s reason=no_eligible_books total=%s threshold=%.2f",
            run_id, analysis.video_id, len(analysis.books), settings.enrich_min_confidence,
        )
        return analysis

    eligible_books = [analysis.books[i] for i in eligible_indices]

    # ── 1. Batch-read cache ──────────────────────────────────────────────────
    keys = [_cache_key(b.title, b.author) for b in eligible_books]
    cached = await asyncio.to_thread(get_enrichment_cache, settings.db_path, keys)
    logger.info(
        "enrichment.cache_check run_id=%s video_id=%s eligible=%s cache_hits=%s",
        run_id, analysis.video_id, len(eligible_books), len(cached),
    )

    # ── 2. Fetch misses from Google Books concurrently ───────────────────────
    miss_indices = [i for i, k in enumerate(keys) if k not in cached]
    miss_books = [eligible_books[i] for i in miss_indices]

    fetched: dict[int, Optional[BookEnrichment]] = {}
    if miss_books:
        async def _fetch_safe(idx: int, book: Book, client: httpx.AsyncClient) -> None:
            try:
                result = await _fetch_from_google(book, client, settings, run_id)
                fetched[idx] = result
                if result:
                    logger.info(
                        "enrichment.hit run_id=%s title=%r confirmed=%r rating=%.1f",
                        run_id, book.title, result.confirmed_title, result.average_rating,
                    )
                else:
                    logger.error(
                        "enrichment.no_match run_id=%s title=%r author=%r",
                        run_id, book.title, book.author,
                    )
            except Exception:
                logger.error(
                    "enrichment.failed run_id=%s title=%r", run_id, book.title, exc_info=True,
                )
                fetched[idx] = None

        async with httpx.AsyncClient() as client:
            await asyncio.gather(*[
                _fetch_safe(miss_indices[j], miss_books[j], client)
                for j in range(len(miss_books))
            ])

    # ── 3. Batch-write new hits to cache ─────────────────────────────────────
    to_cache = [
        (_cache_key(eligible_books[i].title, eligible_books[i].author),
         eligible_books[i].title,
         eligible_books[i].author,
         enrichment)
        for i, enrichment in fetched.items()
        if enrichment is not None
    ]
    if to_cache:
        await asyncio.to_thread(put_enrichment_cache, settings.db_path, to_cache)

    # ── 4. Merge enrichment into books list ───────────────────────────────────
    enriched_books = list(analysis.books)
    for local_idx, global_idx in enumerate(eligible_indices):
        book = enriched_books[global_idx]
        key = keys[local_idx]
        enrichment = cached.get(key) or fetched.get(local_idx)
        if enrichment:
            enriched_books[global_idx] = book.model_copy(update={"enrichment": enrichment})

    hit_count = sum(1 for b in enriched_books if b.enrichment is not None)
    logger.info(
        "enrichment.done run_id=%s video_id=%s books=%s enriched=%s",
        run_id, analysis.video_id, len(enriched_books), hit_count,
    )

    return analysis.model_copy(update={"books": enriched_books})
