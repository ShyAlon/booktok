from __future__ import annotations

import os
from dataclasses import dataclass


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_hashtag_set(value: str | None, default: frozenset[str]) -> frozenset[str]:
    """Parse a comma-separated hashtag list, normalising to lowercase without '#'."""
    if value is None:
        return default
    return frozenset(tag.strip().lstrip("#").lower() for tag in value.split(",") if tag.strip())


@dataclass(frozen=True)
class Settings:
    model_name: str = os.getenv("LIBRISENSE_MODEL", "llama3.1:8b")
    ollama_url: str = os.getenv("LIBRISENSE_OLLAMA_URL", "http://localhost:11434")
    timeout_seconds: int = int(os.getenv("LIBRISENSE_TIMEOUT_SECONDS", "45"))
    log_level: str = os.getenv("LIBRISENSE_LOG_LEVEL", "INFO")
    random_seed: int = int(os.getenv("LIBRISENSE_RANDOM_SEED", "42"))
    prompt_version: str = "v2"
    artifacts_dir: str = os.getenv("LIBRISENSE_ARTIFACTS_DIR", "artifacts/videos")
    whisper_model: str = os.getenv("LIBRISENSE_WHISPER_MODEL", "base")
    spacy_model: str = os.getenv("LIBRISENSE_SPACY_MODEL", "en_core_web_sm")
    db_path: str = os.getenv("LIBRISENSE_DB_PATH", "artifacts/librisense.duckdb")
    persist_to_db: bool = _as_bool(
        os.getenv("LIBRISENSE_PERSIST_TO_DB"),
        True,
    )
    allow_stub_fallback: bool = _as_bool(
        os.getenv("LIBRISENSE_ALLOW_STUB_FALLBACK"),
        True,
    )
    min_transcript_words: int = int(os.getenv("LIBRISENSE_MIN_TRANSCRIPT_WORDS", "10"))
    skip_hashtags: frozenset = _as_hashtag_set(
        os.getenv("LIBRISENSE_SKIP_HASHTAGS"),
        frozenset({"fyp", "reelshort", "viral"}),
    )
    google_books_api_key: str = os.getenv("LIBRISENSE_GOOGLE_BOOKS_API_KEY", "")
    enrich_min_confidence: float = float(os.getenv("LIBRISENSE_ENRICH_MIN_CONFIDENCE", "0.6"))
