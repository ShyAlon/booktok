from __future__ import annotations

from librisense.schemas import BookAnalysis


def test_schema_validation_minimal() -> None:
    payload = {
        "video_id": "abc",
        "prompt_version": "v1",
        "model_name": "llama3.1:8b",
        "identity": {
            "title": "Title",
            "author": "Author",
            "primary_genre": "Fantasy",
            "sub_genre": "Romantasy",
        },
        "mechanicals": {"pov": "1st", "tense": "Present", "pacing": "Fast"},
        "hook": {"major_tropes": [], "micro_hooks": [], "twist_type": "Reveal"},
        "aesthetic": {
            "visual_style": "Dark Academia",
            "cover_type": "Illustrated",
            "length_tag": "Medium",
        },
        "sentiment": {"emotional_roi": "Intense", "audience_age": "YA"},
        "market_data": {
            "views": 1,
            "saves": 1,
            "shares": 1,
            "share_to_view_ratio": 1.0,
            "success_score": 0.5,
        },
    }
    model = BookAnalysis.model_validate(payload)
    assert model.identity.title == "Title"

