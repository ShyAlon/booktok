# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

LibriSense is a local-first, AI-augmented pipeline for scraping BookTok videos, distilling video content into rich literary metadata, and identifying high-probability success trends for young audiences. The system follows a "Funnel Architecture" where heavy raw data (video/audio) is processed by fast, specialized local models and distilled into a tiny text "digest" before being analyzed by Ollama.

## Architecture

### Pipeline Stages
1. **Ingestion** (`librisense/pipeline/stages.py:ingest_video`): Uses `yt-dlp` to download video metadata and extract audio. Falls back to stub data if `LIBRISENSE_ALLOW_STUB_FALLBACK=true`.
2. **Distillation** (`librisense/pipeline/stages.py:distill_video`): Uses `faster-whisper` for transcription and `spaCy` for entity extraction. Includes filler word removal and regex fallbacks.
3. **Inference** (`librisense/pipeline/stages.py:infer_book_analysis`): Sends digest to Ollama API with versioned system prompts, normalizes output, and applies schema validation.

### Data Models (`librisense/schemas.py`)
- `VideoDigest`: Raw video data with enhanced metadata (title, description, tags, thumbnails, uploader, etc.)
- `Book`: Represents a single book found in a video (title, author, confidence, source, genres)
- `BookAnalysis`: Rich structured analysis supporting multiple books:
  - `books`: List of `Book` objects found in the video
  - `identity`: Primary/most confident book (for backward compatibility)
  - `Mechanicals`: POV, tense, pacing
  - `Hook`: Major tropes, micro-hooks, twist type
  - `Aesthetic`: Visual style, cover type, length tag
  - `Sentiment`: Emotional ROI, audience age
  - `MarketData`: Views, saves, shares, success score

### Storage (`librisense/storage.py`)
- DuckDB database at `artifacts/librisense.duckdb` (configurable via `LIBRISENSE_DB_PATH`)
- Schema includes `books_analysis` table with all analysis fields plus raw JSON blobs
- Automatic schema migrations for new columns

### Configuration (`librisense/config.py`)
Settings loaded from environment variables with defaults:
- `LIBRISENSE_MODEL`: Ollama model name (default: `llama3.1:8b`)
- `LIBRISENSE_OLLAMA_URL`: Ollama API endpoint
- `LIBRISENSE_ALLOW_STUB_FALLBACK`: Allow fallback to stub data when integrations fail
- `LIBRISENSE_PERSIST_TO_DB`: Enable DuckDB persistence
- `LIBRISENSE_WHISPER_MODEL`: faster-whisper model size
- `LIBRISENSE_SPACY_MODEL`: spaCy model name
- `LIBRISENSE_PROMPT_VERSION`: System prompt version (default: `v2`)

## Development Commands

### Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,ai,scrape,vision]"  # vision for image analysis
python -m spacy download en_core_web_sm
python -m playwright install chromium
brew install yt-dlp ffmpeg ollama tesseract  # tesseract for OCR
ollama pull llama3.1:8b
```

### Running the Pipeline
```bash
# Single URL
librisense run --url "https://www.tiktok.com/@example/video/123"

# Initialize database
librisense init-db

# With environment overrides
LIBRISENSE_ALLOW_STUB_FALLBACK=false LIBRISENSE_MODEL=mistral librisense run --url "..."
```

### E2E Testing
```bash
# Run full pipeline on multiple videos
scripts/test_booktok_e2e.sh

# With options
MAX_VIDEOS=5 HASHTAG=booktok STRICT_MODE=true scripts/test_booktok_e2e.sh
URLS_FILE=./my_test_urls.txt MAX_VIDEOS=3 scripts/test_booktok_e2e.sh
LIBRISENSE_DB_PATH=artifacts/ml_training.duckdb scripts/test_booktok_e2e.sh
```

### Testing
```bash
# Run all tests
pytest

# Run specific test
pytest tests/test_pipeline.py -v
```

### UI Dashboard
```bash
streamlit run ui/app.py
```

### Database Queries
```bash
# Query results
duckdb artifacts/librisense.duckdb "SELECT video_id, title, author, success_score, processed_at FROM books_analysis ORDER BY processed_at DESC LIMIT 20;"
```

## Key Design Patterns

### Fallback System
The pipeline has multiple fallback layers:
1. Real integrations (yt-dlp, faster-whisper, spaCy, Ollama)
2. Regex/rule-based fallbacks in `_regex_entities`, `_derive_defaults_from_digest`
3. Stub data generation when `LIBRISENSE_ALLOW_STUB_FALLBACK=true`
4. Local image analysis with OCR and computer vision fallbacks

### Multiple Book Support
- Videos can contain multiple books (common in BookTok)
- Books are parsed from: video title, description, hashtags, transcript, thumbnail OCR
- Each book has confidence score and source attribution
- Primary book analysis maintained for backward compatibility

### Visual Analysis
- Thumbnail extraction and analysis via `librisense.image_analysis`
- OCR text extraction from images using pytesseract/easyocr
- Basic image analysis (colors, brightness, contrast)
- Optional dependency group `vision` for image analysis features

### Async Processing
- Uses `asyncio` for I/O-bound operations (HTTP requests, subprocess execution)
- CPU-bound tasks (transcription, NLP) run in thread pools via `asyncio.to_thread`
- Timeout handling for all external calls

### Schema Normalization
- `_normalize_analysis_payload` handles variations in Ollama output
- Supports shorthand keys from smaller models (e.g., `"genre"` → `"identity.primary_genre"`)
- Always ensures required fields exist with `_as_str` and `_as_list_of_str` helpers

### Tracing and Logging
- Structured logging with run_id context throughout pipeline
- Optional OpenTelemetry integration via `librisense.logging_utils.trace_span`
- Per-video logs in E2E runs under `artifacts/e2e/<run_id>/`

## File Structure

```
src/librisense/
├── cli.py              # Command-line interface
├── config.py           # Settings and environment variables
├── schemas.py          # Pydantic data models (supports multiple books)
├── storage.py          # DuckDB persistence
├── logging_utils.py    # Logging and tracing configuration
├── image_analysis.py   # Local image/thumbnail analysis (OCR, visual features)
├── prompts/            # Versioned system prompts
│   ├── system_prompt_v1.txt
│   └── system_prompt_v2.txt  # Supports multiple books
└── pipeline/
    ├── orchestrator.py # Main pipeline coordination
    └── stages.py       # Individual pipeline stages (enhanced metadata extraction)

ui/
└── app.py              # Streamlit dashboard

scripts/
├── test_booktok_e2e.sh # End-to-end test runner
└── scrape_booktok_with_playwright.py

tests/
├── test_pipeline.py    # Pipeline integration tests
├── test_schema.py      # Schema validation tests
└── test_storage.py     # Storage layer tests
```

## Environment Variables

| Variable | Purpose | Default |
|----------|---------|---------|
| `LIBRISENSE_MODEL` | Ollama model name | `llama3.1:8b` |
| `LIBRISENSE_OLLAMA_URL` | Ollama API URL | `http://localhost:11434` |
| `LIBRISENSE_TIMEOUT_SECONDS` | HTTP/timeout seconds | `45` |
| `LIBRISENSE_LOG_LEVEL` | Logging verbosity | `INFO` |
| `LIBRISENSE_WHISPER_MODEL` | faster-whisper model | `base` |
| `LIBRISENSE_SPACY_MODEL` | spaCy model | `en_core_web_sm` |
| `LIBRISENSE_DB_PATH` | DuckDB file path | `artifacts/librisense.duckdb` |
| `LIBRISENSE_PERSIST_TO_DB` | Enable database storage | `true` |
| `LIBRISENSE_ALLOW_STUB_FALLBACK` | Allow stub data fallback | `true` |
| `LIBRISENSE_ARTIFACTS_DIR` | Directory for audio files | `artifacts` |
| `LIBRISENSE_PROMPT_VERSION` | System prompt version | `v2` |

## Common Development Tasks

### Adding a New Analysis Field
1. Add field to appropriate schema in `schemas.py`
2. Update `_normalize_analysis_payload` in `stages.py` to handle the field
3. Add database column in `storage.py:init_db` (schema migrates automatically)
4. Update UI column config in `ui/app.py` if needed

### Modifying Pipeline Behavior
- Stage logic is in `stages.py` with clear separation between real integrations and fallbacks
- Configuration changes go through `Settings` class in `config.py`
- New environment variables should have defaults and type conversion helpers

### Debugging Pipeline Issues
- Set `LIBRISENSE_LOG_LEVEL=DEBUG` for detailed logs
- Check `artifacts/e2e/<run_id>/` for per-video logs in E2E runs
- Use `LIBRISENSE_ALLOW_STUB_FALLBACK=false` to force real integrations
- Verify Ollama is running: `curl http://localhost:11434/api/tags`