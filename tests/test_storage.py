from __future__ import annotations

import asyncio

import duckdb

from librisense.config import Settings
from librisense.pipeline.orchestrator import run_pipeline
from librisense.storage import clear_db


def test_pipeline_persists_to_duckdb(tmp_path) -> None:
    db_path = tmp_path / "librisense_test.duckdb"
    settings = Settings(
        db_path=str(db_path),
        persist_to_db=True,
        allow_stub_fallback=True,
    )
    result = asyncio.run(
        run_pipeline("https://www.tiktok.com/@example/video/123", settings)
    )

    with duckdb.connect(str(db_path)) as con:
        row = con.execute(
            """
            SELECT video_id, source_url, model_name, success_score, transcript_text, spacy_entities_json, llm_entities_json
            FROM books_analysis
            ORDER BY processed_at DESC
            LIMIT 1
            """
        ).fetchone()

    assert row is not None
    assert row[0] == result.video_id
    assert "tiktok.com" in row[1]
    assert row[2] == settings.model_name
    assert row[3] >= 0
    assert isinstance(row[4], str)
    assert row[4]
    assert row[5] is not None
    assert row[6] is not None


def test_clear_db_deletes_rows(tmp_path) -> None:
    db_path = tmp_path / "librisense_test.duckdb"
    settings = Settings(
        db_path=str(db_path),
        persist_to_db=True,
        allow_stub_fallback=True,
    )
    asyncio.run(run_pipeline("https://www.tiktok.com/@example/video/123", settings))
    deleted = clear_db(str(db_path))

    with duckdb.connect(str(db_path)) as con:
        remaining = con.execute("SELECT COUNT(*) FROM books_analysis").fetchone()[0]

    assert deleted >= 1
    assert remaining == 0
