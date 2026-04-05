# LibriSense

Local-first BookTok analysis pipeline.

## What this scaffold includes
- Async pipeline skeleton for ingestion, distillation, and inference.
- Versioned prompt file at `src/librisense/prompts/system_prompt_v1.txt`.
- Pydantic schema for rich book analysis output.
- Logging configuration and optional OpenTelemetry hook.
- Streamlit dashboard stub in `ui/app.py`.
- Basic tests that validate schema and pipeline wiring.

## Quick start
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
librisense run --url "https://www.tiktok.com/@example/video/123"
streamlit run ui/app.py
pytest -q
```

## Real integrations
The pipeline now attempts real integrations in this order:
- Ingestion: `yt-dlp` (metadata + extracted audio)
- Distillation: `faster-whisper` + `spaCy`
- Inference: local Ollama `/api/chat`

Install optional AI deps:
```bash
pip install -e ".[ai]"
python -m spacy download en_core_web_sm
```

Install optional scraping fallback deps (Playwright):
```bash
pip install -e ".[scrape]"
python -m playwright install chromium
```

Install required CLIs:
```bash
brew install yt-dlp ffmpeg ollama
ollama pull llama3.1:8b
```

If any integration is unavailable, the app falls back to deterministic local defaults unless `LIBRISENSE_ALLOW_STUB_FALLBACK=false`.

## DuckDB Storage
Pipeline runs persist into DuckDB by default (`LIBRISENSE_PERSIST_TO_DB=true`).

Initialize schema:
```bash
librisense init-db
```

Default DB path:
```bash
artifacts/librisense.duckdb
```

Example query:
```bash
duckdb artifacts/librisense.duckdb "SELECT video_id, title, author, success_score, processed_at FROM books_analysis ORDER BY processed_at DESC LIMIT 20;"
```

## E2E Test Script
Run a full BookTok scrape + pipeline pass on a few videos:
```bash
scripts/test_booktok_e2e.sh
```

## File Structure
The core logic follows this modular structure:

`src/librisense/`:
- `cli.py`: Command-line interface.
- `config.py`: Settings and environment variables.
- `schemas.py`: Pydantic data models (supports multiple books).
- `storage.py`: DuckDB persistence layer.
- `logging_utils.py`: Logging and tracing utilities.
- `image_analysis.py`: Local image analysis (OCR, visual features).
- `prompts/`: Versioned system prompts (e.g., `system_prompt_v2.txt`).
- `pipeline/`: Contains orchestration logic:
    - `orchestrator.py`: Main pipeline coordination.
    - `stages.py`: Individual pipeline stages (metadata extraction).

`ui/`:
- `app.py`: Streamlit dashboard.

`scripts/`:
- `test_booktok_e2e.sh`: End-to-end test runner script.
- `scrape_booktok_with_playwright.py`: Playwright based scraping script.

`tests/`:
- `test_pipeline.py`: Pipeline integration tests.
- `test_schema.py`: Schema validation tests.
- `test_storage.py`: Storage layer tests.
```bash
MAX_VIDEOS=5 HASHTAG=booktok STRICT_MODE=true LIBRISENSE_ALLOW_STUB_FALLBACK=false scripts/test_booktok_e2e.sh
URLS_FILE=./my_test_urls.txt MAX_VIDEOS=3 scripts/test_booktok_e2e.sh
LIBRISENSE_DB_PATH=artifacts/ml_training.duckdb scripts/test_booktok_e2e.sh
```

If TikTok blocks hashtag scraping, the script falls back to:
1. Playwright hashtag page scraping (if installed)
2. DuckDB history URLs
3. `artifacts/e2e/last_good_urls.txt`
4. `config/booktok_seed_urls.txt` (you can maintain this file)

Artifacts are written under `artifacts/e2e/<run_id>/`:
- `run.log`: high-level step-by-step status
- `trace.log`: raw scraping/command traces
- `video_*.log`: per-video pipeline logs with `run_id`, stage timing, and stack traces on fallback/failure
- `summary.json`: machine-readable run summary

## Notes
- Default local model is `llama3.1:8b`.
