from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from librisense.config import Settings
from librisense.logging_utils import trace_span

logger = logging.getLogger(__name__)

_SKIP_PATTERNS = (
    "log in for access",
    "login for access",
    "this post may not be comfortable",
    "video is private",
    "this video is unavailable",
    "account may be suspended",
    "unable to download",
    "not available in your country",
)


class IngestionSkipError(RuntimeError):
    """Raised when a video should be skipped (access-denied, private, etc.)."""


@dataclass(frozen=True)
class IngestionResult:
    video_id: str
    source_url: str
    audio_path: str
    likes: int
    shares: int
    saves: int
    views: int
    title: str = ""
    description: str = ""
    uploader: str = ""
    duration: int = 0
    comment_count: int = 0
    tags: List[str] = field(default_factory=list)
    thumbnail_url: str = ""
    upload_date: str = ""


async def _run_cmd(args: list[str], timeout_seconds: int, run_id: str) -> str:
    command = " ".join(args)
    logger.debug("command.start run_id=%s command=%s timeout=%ss", run_id, command, timeout_seconds)
    t0 = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        elapsed = time.perf_counter() - t0
        raise RuntimeError(f"command timed out ({elapsed:.3f}s): {command}") from None

    if proc.returncode != 0:
        elapsed = time.perf_counter() - t0
        stderr_text = stderr.decode(errors="ignore")
        msg = f"command failed ({elapsed:.3f}s): {command}\nstderr={stderr_text}"
        if any(p in stderr_text.lower() for p in _SKIP_PATTERNS):
            raise IngestionSkipError(msg)
        raise RuntimeError(msg)
    elapsed = time.perf_counter() - t0
    logger.debug("command.done run_id=%s command=%s elapsed=%.3fs", run_id, command, elapsed)
    return stdout.decode(errors="ignore")


def _fallback_ingestion(source_url: str, artifacts_dir: str) -> IngestionResult:
    video_id = source_url.rstrip("/").rsplit("/", maxsplit=1)[-1] or "unknown"
    return IngestionResult(
        video_id=video_id,
        source_url=source_url,
        audio_path=f"{artifacts_dir}/{video_id}.m4a",
        likes=1200,
        shares=90,
        saves=220,
        views=15000,
        title=f"BookTok Video {video_id}",
        description="Book recommendations and reviews",
        uploader="@booktok_creator",
        duration=60,
        comment_count=45,
        tags=["booktok", "books", "reading"],
        thumbnail_url="",
        upload_date="20230101",
    )


async def ingest_video(source_url: str, settings: Settings, run_id: str) -> IngestionResult:
    logger.info("ingestion.start run_id=%s source_url=%s", run_id, source_url)
    artifacts_dir = Path(settings.artifacts_dir)
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    try:
        with trace_span("ingestion.video", {"run_id": run_id, "source_url": source_url}):
            metadata_json = await _run_cmd(
                ["yt-dlp", "--no-warnings", "--dump-single-json", source_url],
                timeout_seconds=settings.timeout_seconds,
                run_id=run_id,
            )
            metadata = json.loads(metadata_json)
            video_id = str(metadata.get("id") or "unknown")

            output_template = str(artifacts_dir / "%(id)s.%(ext)s")
            await _run_cmd(
                [
                    "yt-dlp",
                    "--no-warnings",
                    "-x",
                    "--audio-format",
                    "m4a",
                    "-o",
                    output_template,
                    source_url,
                ],
                timeout_seconds=settings.timeout_seconds * 2,
                run_id=run_id,
            )

            audio_path = artifacts_dir / f"{video_id}.m4a"
            if not audio_path.exists():
                mp3_path = artifacts_dir / f"{video_id}.mp3"
                audio_path = mp3_path if mp3_path.exists() else audio_path

            ingested = IngestionResult(
                video_id=video_id,
                source_url=source_url,
                audio_path=str(audio_path),
                likes=int(metadata.get("like_count") or 0),
                shares=int(metadata.get("repost_count") or metadata.get("share_count") or 0),
                saves=int(metadata.get("favorite_count") or 0),
                views=int(metadata.get("view_count") or 0),
                title=str(metadata.get("title") or ""),
                description=str(metadata.get("description") or ""),
                uploader=str(metadata.get("uploader") or ""),
                duration=int(metadata.get("duration") or 0),
                comment_count=int(metadata.get("comment_count") or 0),
                tags=list(metadata.get("tags") or []),
                thumbnail_url=(
                    metadata.get("thumbnails", [{}])[0].get("url", "")
                    if metadata.get("thumbnails")
                    else ""
                ),
                upload_date=str(metadata.get("upload_date") or ""),
            )
            logger.info(
                (
                    "ingestion.done run_id=%s video_id=%s audio_path=%s "
                    "views=%s saves=%s shares=%s likes=%s "
                    "title_chars=%s desc_chars=%s tags=%s duration=%s"
                ),
                run_id,
                ingested.video_id,
                ingested.audio_path,
                ingested.views,
                ingested.saves,
                ingested.shares,
                ingested.likes,
                len(ingested.title),
                len(ingested.description),
                len(ingested.tags),
                ingested.duration,
            )
            return ingested
    except Exception:
        if not settings.allow_stub_fallback:
            raise
        logger.error(
            "ingestion.fallback run_id=%s source_url=%s — using stub data",
            run_id,
            source_url,
            exc_info=True,
        )
        fallback = _fallback_ingestion(source_url, settings.artifacts_dir)
        logger.info(
            "ingestion.fallback_done run_id=%s video_id=%s audio_path=%s",
            run_id,
            fallback.video_id,
            fallback.audio_path,
        )
        return fallback
