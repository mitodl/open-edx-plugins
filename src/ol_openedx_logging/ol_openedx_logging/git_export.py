"""Log who pushes a course to git from Studio's "Export to Git" page.

The page pushes the course while handling the request, without a user task, and
edx-platform doesn't log the user or the target.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from ol_openedx_logging.request_info import request_addresses

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, HttpResponse


# user@host:path, git's scp-like syntax.
SCP_LIKE_URL = re.compile(r"[^/@]+@(?P<host>[\w.-]+):[^@]*")


def repository_host(giturl: str) -> str | None:
    """Return the host of a git URL, or ``None`` if it can't be told from a credential.

    An https ``giturl`` has to carry a username and password. In a malformed one,
    e.g. with an unescaped ``/`` in the password, part of the credential sits where
    the host belongs, so anything but a well-formed URL returns ``None``.
    """
    if "://" not in giturl:
        match = SCP_LIKE_URL.fullmatch(giturl)
        return match["host"] if match else None
    try:
        parts = urlsplit(giturl)
    except ValueError:
        return None
    if "@" in f"{parts.path}{parts.query}{parts.fragment}" or not parts.username:
        return None
    # The same rule the export applies: without both, the push is refused.
    if parts.scheme in ("http", "https") and not parts.password:
        return None
    return parts.hostname


def course_repository_host(course_id: str) -> str | None:
    """Return the host of the course's ``giturl``, if it has a usable one."""
    from opaque_keys.edx.keys import CourseKey  # noqa: PLC0415
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415

    try:
        course = modulestore().get_course(CourseKey.from_string(course_id))
    except Exception as exc:  # noqa: BLE001
        # The view reports the failure after its own access check. Here it must
        # not cost us the event.
        structlog.get_logger(__name__).warning(
            "git_export_course_lookup_failed",
            course_id=course_id,
            error=type(exc).__name__,
        )
        return None
    giturl = course.giturl if course else None
    return repository_host(giturl) if giturl else None


class GitExportLoggingMiddleware:
    """Log each push requested from the "Export to Git" page.

    The event is logged before the view runs, so a push that fails, is refused or
    outlives the request is logged too.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        """Store the next handler."""
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        """Pass the request through."""
        return self.get_response(request)

    def process_view(
        self,
        request: HttpRequest,
        view_func: Callable[..., HttpResponse],  # noqa: ARG002
        view_args: tuple[Any, ...],  # noqa: ARG002
        view_kwargs: dict[str, Any],
    ) -> None:
        """Log the user, the course and the target host of a push."""
        if (
            request.resolver_match.view_name != "export_git"
            or request.GET.get("action") != "push"
            or not request.user.is_authenticated
        ):
            return
        course_id = view_kwargs["course_key_string"]
        structlog.get_logger(__name__).info(
            "git_export_requested",
            user_id=request.user.id,
            **request_addresses(request),
            course_id=course_id,
            repository_host=course_repository_host(course_id),
        )
