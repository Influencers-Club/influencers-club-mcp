"""OpenTelemetry logs and metrics for the hosted server.

Runs only when the HTTP app is built, so a local (stdio) install never sends anything.
"""

import importlib.metadata
import logging
import os

from starlette.applications import Starlette

logger = logging.getLogger(__name__)


def instrument_app(app: Starlette) -> None:
    """Start telemetry for ``app`` if ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        return
    try:
        # Internal package, added by the deploy (scripts/vendor_ic_otel.sh). Never list it
        # in pyproject.toml or requirements.txt by name: pip would look for it on public
        # PyPI, where anyone could register that name.
        import ic_otel.starlette
    except ImportError as e:
        logger.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set but telemetry is off: %s", e)
        return

    # Our INFO records carry request params (creator handles).
    os.environ.setdefault("OTEL_PYTHON_LOG_HANDLER_LEVEL", "warning")
    os.environ.setdefault("OTEL_PYTHON_STARLETTE_EXCLUDED_URLS", "healthcheck")
    ic_otel.starlette.instrument_app(
        app,
        service_name="influencers-club-mcp",
        service_version=importlib.metadata.version("influencers-club-mcp"),
    )
