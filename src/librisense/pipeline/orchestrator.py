from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

import httpx

from librisense.config import Settings
from librisense.logging_utils import trace_span
from librisense.pipeline.distillation import distill_video
from librisense.pipeline.enrichment import enrich_books
from librisense.pipeline.inference import build_irrelevant_analysis, infer_book_analysis
from librisense.pipeline.ingestion import IngestionSkipError, ingest_video
from librisense.schemas import BookAnalysis, VideoDigest
from librisense.storage import persist_analysis

_TRANSIENT_EXCEPTIONS = (
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    asyncio.TimeoutError,
    TimeoutError,
)

logger = logging.getLogger(__name__)


async def run_pipeline(source_url: str, settings: Settings) -> BookAnalysis:
    run_id = uuid4().hex[:12]
    logger.info("pipeline.start run_id=%s source_url=%s", run_id, source_url)
    t0 = time.perf_counter()
    with trace_span("pipeline.run", {"run_id": run_id, "source_url": source_url}):
        try:
            ingestion = await ingest_video(source_url, settings=settings, run_id=run_id)
        except IngestionSkipError:
            logger.warning(
                "pipeline.irrelevant run_id=%s source_url=%s reason=ingestion_access_denied",
                run_id, source_url,
            )
            video_id = source_url.rstrip("/").rsplit("/", maxsplit=1)[-1] or "unknown"
            stub_digest = VideoDigest(
                video_id=video_id, source_url=source_url,
                transcript="", entities=[], likes=0, shares=0, saves=0, views=0,
                title="", description="", uploader="", duration=0,
                comment_count=0, tags=[], thumbnail_url="", upload_date="",
            )
            analysis = build_irrelevant_analysis(
                stub_digest, settings, reason=f"ingestion_access_denied"
            )
            digest = stub_digest
            t1 = t2 = t3 = time.perf_counter()
        else:
            t1 = time.perf_counter()

            # Fail-early: skip videos whose hashtags are on the skip list
            video_tags = {tag.lstrip("#").lower() for tag in ingestion.tags}
            matched = video_tags & settings.skip_hashtags
            if matched:
                matched_tag = next(iter(matched))
                logger.warning(
                    "pipeline.irrelevant run_id=%s video_id=%s reason=skip_hashtag tag=%s",
                    run_id,
                    ingestion.video_id,
                    matched_tag,
                )
                stub_digest = VideoDigest(
                    video_id=ingestion.video_id,
                    source_url=ingestion.source_url,
                    transcript="",
                    entities=[],
                    likes=ingestion.likes,
                    shares=ingestion.shares,
                    saves=ingestion.saves,
                    views=ingestion.views,
                    title=ingestion.title,
                    description=ingestion.description,
                    uploader=ingestion.uploader,
                    duration=ingestion.duration,
                    comment_count=ingestion.comment_count,
                    tags=ingestion.tags,
                    thumbnail_url=ingestion.thumbnail_url,
                    upload_date=ingestion.upload_date,
                )
                analysis = build_irrelevant_analysis(
                    stub_digest, settings, reason=f"skip_hashtag:#{matched_tag}"
                )
                t2 = t3 = time.perf_counter()
                digest = stub_digest
            else:
                digest = await distill_video(ingestion, settings=settings, run_id=run_id)
                t2 = time.perf_counter()

                word_count = len(digest.transcript.split())
                if word_count < settings.min_transcript_words:
                    logger.warning(
                        "pipeline.irrelevant run_id=%s video_id=%s reason=short_transcript words=%s threshold=%s",
                        run_id,
                        digest.video_id,
                        word_count,
                        settings.min_transcript_words,
                    )
                    analysis = build_irrelevant_analysis(
                        digest, settings, reason=f"short_transcript:{word_count}_words"
                    )
                else:
                    try:
                        analysis = await infer_book_analysis(digest=digest, settings=settings, run_id=run_id)
                        analysis = await enrich_books(analysis, settings=settings, run_id=run_id)
                    except _TRANSIENT_EXCEPTIONS as exc:
                        logger.error(
                            "pipeline.transient_error run_id=%s video_id=%s error=%s — skipping (not persisted)",
                            run_id, digest.video_id, exc,
                        )
                        return build_irrelevant_analysis(
                            digest, settings, reason=f"transient_error:{type(exc).__name__}"
                        )
                t3 = time.perf_counter()

    logger.info(
        (
            "pipeline.done run_id=%s video_id=%s timings_seconds "
            "ingestion=%.3f distillation=%.3f inference=%.3f total=%.3f"
        ),
        run_id,
        analysis.video_id,
        t1 - t0,
        t2 - t1,
        t3 - t2,
        t3 - t0,
    )
    if settings.persist_to_db:
        with trace_span("storage.persist", {"run_id": run_id, "video_id": analysis.video_id}):
            try:
                persist_analysis(
                    settings.db_path,
                    run_id=run_id,
                    digest=digest,
                    analysis=analysis,
                )
            except Exception:
                logger.exception(
                    "storage.persist_failed run_id=%s video_id=%s db_path=%s",
                    run_id,
                    analysis.video_id,
                    settings.db_path,
                )
                raise
    return analysis
