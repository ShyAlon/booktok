from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, List

import httpx

from librisense.config import Settings
from librisense.logging_utils import trace_span
from librisense.pipeline.distillation import _parse_books_from_metadata
from librisense.schemas import BookAnalysis, VideoDigest

logger = logging.getLogger(__name__)


def _load_system_prompt(prompt_version: str) -> str:
    prompt_file = (
        Path(__file__).resolve().parents[1]
        / "prompts"
        / f"system_prompt_{prompt_version}.txt"
    )
    if prompt_file.exists():
        return prompt_file.read_text(encoding="utf-8")
    return "Return strict JSON matching the schema."


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object found in model output")
    return json.loads(text[start : end + 1])


async def _ollama_infer(
    digest: VideoDigest,
    settings: Settings,
    system_prompt: str,
    run_id: str,
) -> dict[str, Any]:
    user_prompt = (
        "Analyze this BookTok video digest and return ONLY valid JSON for the schema.\n"
        f"{json.dumps(digest.model_dump(mode='json'), ensure_ascii=True)}"
    )
    payload = {
        "model": settings.model_name,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "stream": False,
        "options": {"temperature": 0},
        "format": "json",
    }
    logger.debug(
        "inference.request run_id=%s video_id=%s model=%s endpoint=%s",
        run_id,
        digest.video_id,
        settings.model_name,
        settings.ollama_url,
    )
    async with httpx.AsyncClient(timeout=settings.timeout_seconds) as client:
        response = await client.post(f"{settings.ollama_url}/api/chat", json=payload)
    response.raise_for_status()
    body = response.json()
    message = body.get("message", {}).get("content", "")
    return _extract_json(message)


def build_irrelevant_analysis(digest: VideoDigest, settings: Settings, reason: str) -> BookAnalysis:
    """Return a minimal BookAnalysis flagged as irrelevant (no inference performed)."""
    ratio = digest.shares / max(digest.views, 1)
    success_score = round((digest.saves * 0.6 + digest.shares * 0.4) / 10.0, 2)
    return BookAnalysis.model_validate(
        {
            "video_id": digest.video_id,
            "prompt_version": settings.prompt_version,
            "model_name": settings.model_name,
            "temperature": 0.0,
            "model_hash": "skipped",
            "irrelevant": True,
            "irrelevant_reason": reason,
            "books": [],
            "identity": {
                "title": "N/A",
                "author": "N/A",
                "primary_genre": "N/A",
                "sub_genre": "N/A",
            },
            "mechanicals": {"pov": "N/A", "tense": "N/A", "pacing": "N/A"},
            "hook": {"major_tropes": [], "micro_hooks": [], "twist_type": "N/A"},
            "aesthetic": {"visual_style": "N/A", "cover_type": "N/A", "length_tag": "N/A"},
            "sentiment": {"emotional_roi": "N/A", "audience_age": "N/A"},
            "market_data": {
                "views": digest.views,
                "saves": digest.saves,
                "shares": digest.shares,
                "share_to_view_ratio": ratio,
                "success_score": success_score,
            },
        }
    )


def _as_str(value: Any, default: str = "Unknown") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _as_list_of_str(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    return [text] if text else []


def _derive_title_author(entities: list[str], transcript: str) -> tuple[str, str]:
    quoted = re.findall(r'"([^"]+)"', transcript)
    title = quoted[0].strip() if quoted else ""

    people_like = [e for e in entities if len(e.split()) in {2, 3}]
    author = people_like[0] if people_like else ""

    if not title:
        candidates = [e for e in entities if len(e.split()) >= 2]
        if candidates:
            title = candidates[0]
    if title and author and title == author and len(people_like) > 1:
        author = people_like[1]

    return (title or "Untitled Mention"), (author or "Unknown Author")


def _derive_genres(transcript: str) -> tuple[str, str]:
    text = transcript.lower()
    if "romantasy" in text:
        return "Fantasy", "Romantasy"
    if "fantasy" in text and ("romance" in text or "enemies to lovers" in text):
        return "Fantasy", "Romantasy"
    if "fantasy" in text:
        return "Fantasy", "Epic Fantasy"
    if "sci-fi" in text or "science fiction" in text or "cyber" in text:
        return "Science Fiction", "General Sci-Fi"
    if "thriller" in text:
        return "Thriller", "Psychological Thriller"
    if "horror" in text:
        return "Horror", "General Horror"
    if "mystery" in text:
        return "Mystery", "General Mystery"
    if "romance" in text:
        return "Romance", "General Romance"
    return "Fiction", "General Fiction"


def _derive_tropes(transcript: str) -> list[str]:
    text = transcript.lower()
    tropes: list[str] = []
    if "enemies to lovers" in text:
        tropes.append("Enemies to lovers")
    if "court intrigue" in text or "political intrigue" in text:
        tropes.append("Court intrigue")
    if "morally gray" in text:
        tropes.append("Morally gray lead")
    if "slow burn" in text:
        tropes.append("Slow burn")
    if "found family" in text:
        tropes.append("Found family")
    if not tropes:
        tropes.append("BookTok buzz")
    return tropes


def _derive_defaults_from_digest(digest: VideoDigest) -> dict[str, Any]:
    title, author = _derive_title_author(digest.entities, digest.transcript)
    primary_genre, sub_genre = _derive_genres(digest.transcript)
    words = len(digest.transcript.split())
    pacing = "Fast" if words < 120 else ("Medium" if words < 260 else "Slow")
    text = digest.transcript.lower()
    pov = "1st" if re.search(r"\bi\s+(was|am|feel|think|love|hate)\b", text) else "Unknown"
    tense = "Present" if re.search(r"\b(is|are|am)\b", text) else "Past"
    twist_type = "Reveal" if any(k in text for k in ["twist", "reveal", "secret"]) else "Unknown"
    visual_style = "Dark Academia" if "dark academia" in text else "TikTok Casual"
    cover_type = "Illustrated" if "illustrated" in text else "Unknown"
    if any(k in text for k in ["short read", "quick read", "novella"]):
        length_tag = "Short"
    elif any(k in text for k in ["epic", "chunky", "long"]):
        length_tag = "Long"
    else:
        length_tag = "Medium"
    emotional_roi = (
        "Comfort"
        if any(k in text for k in ["cozy", "comfort", "heartwarming"])
        else ("Soul-crushing" if any(k in text for k in ["devastating", "heartbreak"]) else "Intense")
    )
    if "new adult" in text:
        audience_age = "New Adult"
    elif "adult" in text and "young adult" not in text and "ya" not in text:
        audience_age = "Adult"
    else:
        audience_age = "YA"

    return {
        "identity": {
            "title": title,
            "author": author,
            "primary_genre": primary_genre,
            "sub_genre": sub_genre,
        },
        "mechanicals": {"pov": pov, "tense": tense, "pacing": pacing},
        "hook": {
            "major_tropes": _derive_tropes(digest.transcript),
            "micro_hooks": [],
            "twist_type": twist_type,
        },
        "aesthetic": {
            "visual_style": visual_style,
            "cover_type": cover_type,
            "length_tag": length_tag,
        },
        "sentiment": {"emotional_roi": emotional_roi, "audience_age": audience_age},
    }


def _normalize_analysis_payload(raw: dict[str, Any], digest: VideoDigest) -> dict[str, Any]:
    derived = _derive_defaults_from_digest(digest)
    identity_raw = raw.get("identity") if isinstance(raw.get("identity"), dict) else {}
    mech_raw = raw.get("mechanicals") if isinstance(raw.get("mechanicals"), dict) else {}
    hook_raw = raw.get("hook") if isinstance(raw.get("hook"), dict) else {}
    aesthetic_raw = raw.get("aesthetic") if isinstance(raw.get("aesthetic"), dict) else {}
    sentiment_raw = raw.get("sentiment") if isinstance(raw.get("sentiment"), dict) else {}

    primary_genre = identity_raw.get("primary_genre") or raw.get("genre")
    major_tropes = hook_raw.get("major_tropes") or raw.get("tropes")

    normalized: dict[str, Any] = dict(raw)
    normalized["identity"] = {
        "title": _as_str(identity_raw.get("title") or raw.get("title"), derived["identity"]["title"]),
        "author": _as_str(identity_raw.get("author") or raw.get("author"), derived["identity"]["author"]),
        "primary_genre": _as_str(primary_genre, derived["identity"]["primary_genre"]),
        "sub_genre": _as_str(identity_raw.get("sub_genre"), derived["identity"]["sub_genre"]),
    }
    normalized["mechanicals"] = {
        "pov": _as_str(mech_raw.get("pov") or raw.get("pov"), derived["mechanicals"]["pov"]),
        "tense": _as_str(mech_raw.get("tense") or raw.get("tense"), derived["mechanicals"]["tense"]),
        "pacing": _as_str(mech_raw.get("pacing") or raw.get("pacing"), derived["mechanicals"]["pacing"]),
    }
    normalized["hook"] = {
        "major_tropes": _as_list_of_str(major_tropes) or derived["hook"]["major_tropes"],
        "micro_hooks": _as_list_of_str(hook_raw.get("micro_hooks") or raw.get("micro_hooks")),
        "twist_type": _as_str(hook_raw.get("twist_type") or raw.get("twist_type"), derived["hook"]["twist_type"]),
    }
    normalized["aesthetic"] = {
        "visual_style": _as_str(aesthetic_raw.get("visual_style") or raw.get("visual_style"), derived["aesthetic"]["visual_style"]),
        "cover_type": _as_str(aesthetic_raw.get("cover_type") or raw.get("cover_type"), derived["aesthetic"]["cover_type"]),
        "length_tag": _as_str(aesthetic_raw.get("length_tag") or raw.get("length_tag"), derived["aesthetic"]["length_tag"]),
    }
    normalized["sentiment"] = {
        "emotional_roi": _as_str(sentiment_raw.get("emotional_roi") or raw.get("emotional_roi"), derived["sentiment"]["emotional_roi"]),
        "audience_age": _as_str(sentiment_raw.get("audience_age") or raw.get("audience_age"), derived["sentiment"]["audience_age"]),
    }

    market_raw = raw.get("market_data") if isinstance(raw.get("market_data"), dict) else {}
    normalized["market_data"] = {
        "views": int(market_raw.get("views") or digest.views),
        "saves": int(market_raw.get("saves") or digest.saves),
        "shares": int(market_raw.get("shares") or digest.shares),
        "share_to_view_ratio": float(market_raw.get("share_to_view_ratio") or 0.0),
        "success_score": float(market_raw.get("success_score") or 0.0),
    }
    return normalized


def _fallback_analysis(digest: VideoDigest, settings: Settings) -> BookAnalysis:
    ratio = digest.shares / max(digest.views, 1)
    success_score = round((digest.saves * 0.6 + digest.shares * 0.4) / 10.0, 2)
    text = digest.transcript.lower()
    major_tropes: list[str] = []
    if "enemies to lovers" in text:
        major_tropes.append("Enemies to lovers")
    if "court intrigue" in text:
        major_tropes.append("Court intrigue")
    if not major_tropes:
        major_tropes = ["BookTok buzz"]

    parsed_books = _parse_books_from_metadata(
        title=digest.title,
        description=digest.description,
        tags=digest.tags,
        entities=digest.entities,
    )

    return BookAnalysis.model_validate(
        {
            "video_id": digest.video_id,
            "prompt_version": settings.prompt_version,
            "model_name": settings.model_name,
            "temperature": 0.0,
            "model_hash": "fallback-local",
            "books": parsed_books,
            "identity": {
                "title": "Unknown Title",
                "author": "Unknown Author",
                "primary_genre": "Unknown",
                "sub_genre": "Unknown",
            },
            "mechanicals": {"pov": "Unknown", "tense": "Unknown", "pacing": "Unknown"},
            "hook": {
                "major_tropes": major_tropes,
                "micro_hooks": [],
                "twist_type": "Unknown",
            },
            "aesthetic": {
                "visual_style": "Unknown",
                "cover_type": "Unknown",
                "length_tag": "Unknown",
            },
            "sentiment": {"emotional_roi": "Unknown", "audience_age": "Unknown"},
            "market_data": {
                "views": digest.views,
                "saves": digest.saves,
                "shares": digest.shares,
                "share_to_view_ratio": ratio,
                "success_score": success_score,
            },
        }
    )


async def infer_book_analysis(
    digest: VideoDigest,
    settings: Settings,
    run_id: str,
) -> BookAnalysis:
    logger.info(
        "inference.start run_id=%s video_id=%s model=%s",
        run_id,
        digest.video_id,
        settings.model_name,
    )

    # Heuristic fallback — used only when the LLM returns no books
    heuristic_books = _parse_books_from_metadata(
        title=digest.title,
        description=digest.description,
        tags=digest.tags,
        entities=digest.entities,
    )
    logger.info(
        "books.heuristic run_id=%s video_id=%s count=%s",
        run_id,
        digest.video_id,
        len(heuristic_books),
    )

    system_prompt = _load_system_prompt(settings.prompt_version)
    ratio = digest.shares / max(digest.views, 1)
    success_score = round((digest.saves * 0.6 + digest.shares * 0.4) / 10.0, 2)

    try:
        with trace_span("inference.ollama", {"run_id": run_id, "video_id": digest.video_id}):
            raw = await _ollama_infer(
                digest=digest,
                settings=settings,
                system_prompt=system_prompt,
                run_id=run_id,
            )
        raw["video_id"] = digest.video_id
        raw["prompt_version"] = settings.prompt_version
        raw["model_name"] = settings.model_name
        raw["market_data"] = {
            **(raw.get("market_data") or {}),
            "views": digest.views,
            "saves": digest.saves,
            "shares": digest.shares,
            "share_to_view_ratio": ratio,
            "success_score": success_score,
        }
        if "temperature" not in raw:
            raw["temperature"] = 0.0
        if "model_hash" not in raw:
            raw["model_hash"] = "unknown"
        normalized = _normalize_analysis_payload(raw, digest)
        if normalized != raw:
            logger.warning(
                "inference.schema_coerced run_id=%s video_id=%s keys=%s",
                run_id,
                digest.video_id,
                sorted(raw.keys()),
            )

        # Prefer the LLM's book extraction; use heuristic only when the LLM returned nothing.
        llm_books = normalized.get("books")
        if llm_books and isinstance(llm_books, list) and len(llm_books) > 0:
            logger.info(
                "books.llm run_id=%s video_id=%s count=%s",
                run_id,
                digest.video_id,
                len(llm_books),
            )
        else:
            logger.error(
                "books.llm_empty run_id=%s video_id=%s — falling back to heuristic count=%s",
                run_id,
                digest.video_id,
                len(heuristic_books),
            )
            normalized["books"] = heuristic_books

        analysis = BookAnalysis.model_validate(normalized)
        logger.info(
            "inference.done run_id=%s video_id=%s model_hash=%s books=%s",
            run_id,
            analysis.video_id,
            analysis.model_hash,
            len(analysis.books),
        )
        return analysis
    except Exception:
        if not settings.allow_stub_fallback:
            raise
        logger.error(
            "inference.fallback run_id=%s video_id=%s model=%s — using local fallback analysis",
            run_id,
            digest.video_id,
            settings.model_name,
            exc_info=True,
        )
        fallback = _fallback_analysis(digest=digest, settings=settings)
        logger.info(
            "inference.fallback_done run_id=%s video_id=%s",
            run_id,
            fallback.video_id,
        )
        return fallback
