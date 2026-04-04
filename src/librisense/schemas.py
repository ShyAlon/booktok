from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

from typing import Any

from pydantic import BaseModel, Field, field_validator


class Identity(BaseModel):
    title: str
    author: str
    primary_genre: str
    sub_genre: str


class Mechanicals(BaseModel):
    pov: str
    tense: str
    pacing: str


class Hook(BaseModel):
    major_tropes: List[str] = Field(default_factory=list)
    micro_hooks: List[str] = Field(default_factory=list)
    twist_type: str


class Aesthetic(BaseModel):
    visual_style: str
    cover_type: str
    length_tag: str


class Sentiment(BaseModel):
    emotional_roi: str
    audience_age: str


class MarketData(BaseModel):
    views: int
    saves: int
    shares: int
    share_to_view_ratio: float
    success_score: float


class BookEnrichment(BaseModel):
    """Metadata fetched from Google Books after a book title is identified."""
    google_books_id: str = ""
    confirmed_title: str = ""
    confirmed_author: str = ""
    isbn: str = ""
    published_year: str = ""
    page_count: int = 0
    publisher: str = ""
    description: str = ""
    cover_image_url: str = ""
    average_rating: float = 0.0
    ratings_count: int = 0
    categories: List[str] = Field(default_factory=list)


class Book(BaseModel):
    """Represents a single book found in a video."""
    title: str
    author: str = ""
    confidence: float = 1.0  # Confidence this book is actually mentioned
    primary_genre: str = ""
    sub_genre: str = ""
    source: str = ""  # Where detected: "transcript", "description", "thumbnail", "hashtag"

    # Populated by the enrichment stage when a Google Books match is found
    enrichment: Optional[BookEnrichment] = None

    @field_validator("author", "primary_genre", "sub_genre", "source", mode="before")
    @classmethod
    def _coerce_none_to_str(cls, v: Any) -> Any:
        return v if v is not None else ""

    # Optional detailed analysis if available
    mechanicals: Optional[Mechanicals] = None
    hook: Optional[Hook] = None
    aesthetic: Optional[Aesthetic] = None
    sentiment: Optional[Sentiment] = None


class BookAnalysis(BaseModel):
    video_id: str
    processed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    prompt_version: str
    model_name: str
    temperature: float = 0.0
    model_hash: str = "unknown"

    # Relevance filtering — set to True when the video is skipped early (e.g. too short)
    irrelevant: bool = False
    irrelevant_reason: str = ""

    # List of books found in the video
    books: List[Book] = Field(default_factory=list)

    # Video-level analysis (for backward compatibility and summary)
    identity: Identity  # Primary/most confident book
    mechanicals: Mechanicals
    hook: Hook
    aesthetic: Aesthetic
    sentiment: Sentiment
    market_data: MarketData


class VideoDigest(BaseModel):
    video_id: str
    source_url: str
    transcript: str
    entities: List[str]
    likes: int
    shares: int
    saves: int
    views: int
    title: str = ""
    description: str = ""
    uploader: str = ""
    duration: int = 0
    comment_count: int = 0
    tags: List[str] = Field(default_factory=list)
    thumbnail_url: str = ""
    thumbnail_text: str = ""  # Raw OCR text extracted from the thumbnail image
    upload_date: str = ""

