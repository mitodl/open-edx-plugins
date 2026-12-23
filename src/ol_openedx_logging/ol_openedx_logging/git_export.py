"""Log who pushes a course to git from Studio's "Export to Git" page.

The page pushes the course while handling the request, without a user task, and
edx-platform doesn't log the user or the target.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from ol_openedx_logging.request_info import request_addresses

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest, HttpResponse


def repository_host(giturl: str) -> str | None:
    """Return the host of a git URL, which is the only part safe to log.

    An https ``giturl`` has to carry a username and password.
    """
    if "://" in giturl:
        try:
            return urlsplit(giturl).hostname
        except ValueError:
            return None
    # scp-like syntax: user@host:path
    if ":" not in giturl:
        return None
    return giturl.split("/", 1)[0].rpartition("@")[2].partition(":")[0]


def course_repository_host(course_id: str) -> str | None:
    """Return the host of the course's ``giturl``, if it has one."""
    from opaque_keys.edx.keys import CourseKey  # noqa: PLC0415
    from xmodule.modulestore.django import modulestore  # noqa: PLC0415

    course = modulestore().get_course(CourseKey.from_string(course_id))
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
