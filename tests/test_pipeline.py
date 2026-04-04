from __future__ import annotations

import asyncio

from librisense.config import Settings
from librisense.pipeline.orchestrator import run_pipeline


def test_pipeline_returns_valid_payload() -> None:
    result = asyncio.run(
        run_pipeline("https://www.tiktok.com/@example/video/123", Settings())
    )
    assert result.video_id == "123"
    assert result.market_data.views > 0
    assert result.hook.major_tropes

