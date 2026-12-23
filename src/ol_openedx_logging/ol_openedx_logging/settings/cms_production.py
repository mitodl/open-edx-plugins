"""Production settings for ol_openedx_logging in Studio."""

from __future__ import annotations

from typing import Any

from ol_openedx_logging.settings import production

GIT_EXPORT_MIDDLEWARE = "ol_openedx_logging.git_export.GitExportLoggingMiddleware"


def plugin_settings(edx_settings: Any) -> None:
    """Apply the shared settings and log pushes from the "Export to Git" page."""
    production.plugin_settings(edx_settings)
    # Appended, so it runs inside the authentication middleware.
    if GIT_EXPORT_MIDDLEWARE not in edx_settings.MIDDLEWARE:
        edx_settings.MIDDLEWARE.append(GIT_EXPORT_MIDDLEWARE)
