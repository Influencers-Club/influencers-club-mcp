"""Sentry error reporting for the hosted server.

Called only in HTTP mode, so a local (stdio) install never reports anything.
Errors reach Sentry through ``logging``: every record at ERROR or above becomes
an event, including the ones uvicorn logs for an unhandled exception.
"""

import importlib.metadata
import logging
import os


def configure_sentry() -> None:
    """Start Sentry if ``SENTRY_DSN`` is set, which it is on prod only."""
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return

    # Imported here: the SDK is the optional "sentry" extra, absent from local installs.
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=dsn,
        release=importlib.metadata.version("influencers-club-mcp"),
        # Local variables hold bearer tokens and the OAuth client secret.
        data_collection={"stack_frame_variables": False},
        # The framework integrations would attach request headers and bodies.
        auto_enabling_integrations=False,
        integrations=[
            # Our INFO records carry request params (creator handles), so they are
            # sent neither as Sentry logs (level) nor as breadcrumbs.
            LoggingIntegration(level=None, breadcrumb_level=None, event_level=logging.ERROR)
        ],
    )
