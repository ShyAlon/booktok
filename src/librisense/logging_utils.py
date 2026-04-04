from __future__ import annotations

import logging
from contextlib import contextmanager, nullcontext
from typing import Any, Iterator


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )


def configure_tracing() -> None:
    try:
        from opentelemetry import trace  # type: ignore

        trace.get_tracer("librisense")
    except Exception:
        # Tracing is optional in scaffold mode.
        return


@contextmanager
def trace_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[None]:
    try:
        from opentelemetry import trace  # type: ignore

        tracer = trace.get_tracer("librisense")
        with tracer.start_as_current_span(name) as span:
            for key, value in (attributes or {}).items():
                span.set_attribute(key, value)
            yield
        return
    except Exception:
        pass

    with nullcontext():
        yield
