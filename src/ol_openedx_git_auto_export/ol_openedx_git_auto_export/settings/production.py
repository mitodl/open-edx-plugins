"""Production settings unique to the git auto export plugin."""

from ol_openedx_git_auto_export.constants import (
    ENABLE_AUTO_GITHUB_LIBRARY_REPO_CREATION,
    ENABLE_AUTO_GITHUB_REPO_CREATION,
    ENABLE_GIT_AUTO_EXPORT,
    ENABLE_GIT_AUTO_LIBRARY_EXPORT,
    EXPORT_TIME_LIMIT,
    GIT_MAX_FILE_SIZE,
)


def plugin_settings(settings):
    """Settings for the git auto export plugin."""  # noqa: D401
    env_tokens = getattr(settings, "ENV_TOKENS", {})
    settings.GIT_REPO_EXPORT_DIR = env_tokens.get(
        "GIT_REPO_EXPORT_DIR", "/openedx/export_course_repos"
    )
    settings.GITHUB_ORG_API_URL = env_tokens.get("GITHUB_ORG_API_URL", "")
    settings.GITHUB_ACCESS_TOKEN = env_tokens.get("GITHUB_ACCESS_TOKEN")
    settings.GIT_AUTO_EXPORT_AUTHORING_URL_PREFIX = env_tokens.get(
        "GIT_AUTO_EXPORT_AUTHORING_URL_PREFIX", "authoring"
    )
    settings.GIT_AUTO_EXPORT_CELERY_QUEUE = env_tokens.get(
        "GIT_AUTO_EXPORT_CELERY_QUEUE"
    )
    settings.GIT_AUTO_EXPORT_MAX_FILE_SIZE = env_tokens.get(
        "GIT_AUTO_EXPORT_MAX_FILE_SIZE", GIT_MAX_FILE_SIZE
    )
    # A quoted YAML number becomes an int; anything else fails at startup
    # rather than in every export.
    settings.GIT_AUTO_EXPORT_TIME_LIMIT = int(
        env_tokens.get("GIT_AUTO_EXPORT_TIME_LIMIT", EXPORT_TIME_LIMIT)
    )

    # Course-specific settings
    settings.FEATURES[ENABLE_GIT_AUTO_EXPORT] = env_tokens.get("FEATURES", {}).get(
        ENABLE_GIT_AUTO_EXPORT, True
    )
    settings.FEATURES[ENABLE_AUTO_GITHUB_REPO_CREATION] = env_tokens.get(
        "FEATURES", {}
    ).get(ENABLE_AUTO_GITHUB_REPO_CREATION, False)

    # Library-specific settings (disabled by default)
    settings.FEATURES[ENABLE_GIT_AUTO_LIBRARY_EXPORT] = env_tokens.get(
        "FEATURES", {}
    ).get(ENABLE_GIT_AUTO_LIBRARY_EXPORT, False)
    settings.FEATURES[ENABLE_AUTO_GITHUB_LIBRARY_REPO_CREATION] = env_tokens.get(
        "FEATURES", {}
    ).get(ENABLE_AUTO_GITHUB_LIBRARY_REPO_CREATION, False)
