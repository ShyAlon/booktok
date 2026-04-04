from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import List

from librisense.config import Settings
from librisense.image_analysis import analyze_thumbnail_simple
from librisense.logging_utils import trace_span
from librisense.pipeline.ingestion import IngestionResult
from librisense.schemas import VideoDigest

logger = logging.getLogger(__name__)

FILLER_WORDS = {
    "literally",
    "like",
    "okay",
    "ok",
    "umm",
    "uh",
    "you know",
    "kind of",
    "sort of",
    "totally",
}

_STUB_TRANSCRIPT = (
    'BookTok review: "The Cruel Prince" by Holly Black. '
    "Enemies to lovers with morally gray politics and court intrigue."
)


def _clean_transcript(text: str) -> str:
    cleaned = text
    for filler in FILLER_WORDS:
        cleaned = re.sub(rf"\b{re.escape(filler)}\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _regex_entities(text: str) -> list[str]:
    results: list[str] = []
    for title, author in re.findall(r'"([^"]+)"\s+by\s+([A-Z][A-Za-z.\- ]+)', text):
        results.append(title.strip())
        results.append(author.strip())
    for chunk in re.findall(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,4})\b", text):
        if chunk not in results:
            results.append(chunk)
    return results[:20]


def _parse_books_from_metadata(
    title: str,
    description: str,
    tags: List[str],
    entities: List[str],
) -> List[dict]:
    """
    Parse multiple books from video metadata using heuristics.
    Returns list of book dicts with title, author, confidence, and source.
    """
    books = []

    # 1. Parse numbered lists from description (common in BookTok)
    numbered_pattern = r'(?:\d+[\.\)]\s*)(?:"([^"]+)"|([^"\n]+?))\s+(?:by\s+([A-Z][A-Za-z.\- ]+))?'
    for match in re.finditer(numbered_pattern, description, re.IGNORECASE):
        title_match = match.group(1) or match.group(2)
        author_match = match.group(3)
        if title_match and title_match.strip():
            books.append({
                "title": title_match.strip(),
                "author": author_match.strip() if author_match else "",
                "confidence": 0.9,
                "source": "description_numbered",
            })

    # 2. Parse "Title by Author" patterns
    title_by_author = r'"([^"]+)"\s+by\s+([A-Z][A-Za-z.\- ]+)'
    for title_match, author_match in re.findall(title_by_author, description):
        if title_match.strip():
            books.append({
                "title": title_match.strip(),
                "author": author_match.strip(),
                "confidence": 0.8,
                "source": "description_quoted",
            })

    # 3. Extract from title
    title_lower = title.lower()
    if any(word in title_lower for word in ["books", "book recommendations", "book haul"]):
        for entity in entities:
            if len(entity.split()) >= 2:
                books.append({
                    "title": entity,
                    "author": "",
                    "confidence": 0.6,
                    "source": "title_context",
                })

    # 4. Check hashtags for book titles
    book_hashtags = []
    for tag in tags:
        clean_tag = tag.lstrip('#').replace('_', ' ').title()
        if len(clean_tag.split()) >= 2 and not clean_tag.lower().startswith('book'):
            books.append({
                "title": clean_tag,
                "author": "",
                "confidence": 0.7,
                "source": "hashtag",
            })
            book_hashtags.append(clean_tag)

    # 5. Extract from general entities (fallback)
    for entity in entities:
        if any(entity.lower() == b["title"].lower() for b in books):
            continue
        if any(entity.lower() == tag.lower() for tag in book_hashtags):
            continue
        if len(entity.split()) >= 2:
            books.append({
                "title": entity,
                "author": "",
                "confidence": 0.5,
                "source": "entity_extraction",
            })

    # Deduplicate by title (case-insensitive)
    seen: set[str] = set()
    unique_books = []
    for book in books:
        title_lower = book["title"].lower()
        if title_lower not in seen:
            seen.add(title_lower)
            unique_books.append(book)

    return unique_books[:10]


def _transcribe_sync(audio_path: str, model_name: str) -> str:
    from faster_whisper import WhisperModel  # type: ignore

    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _ = model.transcribe(audio_path, beam_size=5)
    return " ".join(segment.text.strip() for segment in segments if segment.text).strip()


def _extract_entities_sync(text: str, model_name: str) -> list[str]:
    import spacy  # type: ignore

    nlp = spacy.load(model_name)
    doc = nlp(text)
    values: list[str] = []
    for ent in doc.ents:
        if ent.label_ in {"WORK_OF_ART", "PERSON", "ORG", "PRODUCT"}:
            val = ent.text.strip()
            if val and val not in values:
                values.append(val)
    return values[:20]


async def distill_video(
    result: IngestionResult,
    settings: Settings,
    run_id: str,
) -> VideoDigest:
    logger.info(
        "distillation.start run_id=%s video_id=%s audio_path=%s",
        run_id,
        result.video_id,
        result.audio_path,
    )
    transcript = ""

    try:
        with trace_span("distillation.transcribe", {"run_id": run_id, "video_id": result.video_id}):
            if Path(result.audio_path).exists():
                transcript = await asyncio.to_thread(
                    _transcribe_sync,
                    result.audio_path,
                    settings.whisper_model,
                )
            else:
                logger.error(
                    "distillation.audio_missing run_id=%s video_id=%s path=%s",
                    run_id,
                    result.video_id,
                    result.audio_path,
                )
    except Exception:
        logger.error(
            "distillation.transcription_failed run_id=%s video_id=%s model=%s — falling back to stub transcript",
            run_id,
            result.video_id,
            settings.whisper_model,
            exc_info=True,
        )

    if not transcript:
        logger.error(
            "distillation.transcript_empty run_id=%s video_id=%s — using stub transcript",
            run_id,
            result.video_id,
        )
        transcript = _STUB_TRANSCRIPT

    cleaned = _clean_transcript(transcript)
    entities: list[str] = []
    try:
        with trace_span("distillation.entities", {"run_id": run_id, "video_id": result.video_id}):
            entities = await asyncio.to_thread(
                _extract_entities_sync,
                cleaned,
                settings.spacy_model,
            )
    except Exception:
        logger.error(
            "distillation.entity_extraction_failed run_id=%s video_id=%s model=%s — falling back to regex",
            run_id,
            result.video_id,
            settings.spacy_model,
            exc_info=True,
        )
        entities = _regex_entities(cleaned)

    # Analyze thumbnail if available
    thumbnail_text = ""
    if result.thumbnail_url:
        try:
            with trace_span("distillation.image_analysis", {"run_id": run_id, "video_id": result.video_id}):
                artifacts_dir = Path(settings.artifacts_dir)
                image_result = await asyncio.to_thread(
                    analyze_thumbnail_simple,
                    result.thumbnail_url,
                    artifacts_dir / "thumbnails",
                    timeout_seconds=30,
                )
                if image_result and image_result.extracted_text:
                    thumbnail_text = image_result.extracted_text
                    logger.info(
                        "image_analysis.done run_id=%s video_id=%s has_text=%s text_chars=%s",
                        run_id,
                        result.video_id,
                        image_result.has_text,
                        len(thumbnail_text),
                    )
        except Exception:
            logger.error(
                "image_analysis.failed run_id=%s video_id=%s",
                run_id,
                result.video_id,
                exc_info=True,
            )

    digest = VideoDigest(
        video_id=result.video_id,
        source_url=result.source_url,
        transcript=cleaned,
        entities=entities,
        likes=result.likes,
        shares=result.shares,
        saves=result.saves,
        views=result.views,
        title=result.title,
        description=result.description,
        uploader=result.uploader,
        duration=result.duration,
        comment_count=result.comment_count,
        tags=result.tags,
        thumbnail_url=result.thumbnail_url,
        thumbnail_text=thumbnail_text,
        upload_date=result.upload_date,
    )
    logger.info(
        "distillation.done run_id=%s video_id=%s transcript_chars=%s "
        "entities=%s thumbnail_text_chars=%s "
        "title_chars=%s desc_chars=%s tags=%s",
        run_id,
        digest.video_id,
        len(digest.transcript),
        len(digest.entities),
        len(digest.thumbnail_text),
        len(digest.title),
        len(digest.description),
        len(digest.tags),
    )
    return digest
