from __future__ import annotations

import argparse
import asyncio
import json

from librisense.config import Settings
from librisense.logging_utils import configure_logging, configure_tracing
from librisense.pipeline.orchestrator import run_pipeline
from librisense.storage import init_db


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="librisense")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_cmd = subparsers.add_parser("run", help="Run full pipeline for one URL")
    run_cmd.add_argument("--url", required=True, help="TikTok video URL")
    subparsers.add_parser("init-db", help="Initialize DuckDB schema")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    settings = Settings()
    configure_logging(settings.log_level)
    configure_tracing()

    if args.command == "run":
        analysis = asyncio.run(run_pipeline(args.url, settings))
        print(json.dumps(analysis.model_dump(mode="json"), indent=2))
    elif args.command == "init-db":
        init_db(settings.db_path)
        print(json.dumps({"status": "ok", "db_path": settings.db_path}, indent=2))


if __name__ == "__main__":
    main()
