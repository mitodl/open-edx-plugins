"""Log which user started each asynchronous task.

Course imports, exports and similar jobs run in Celery, and their own log lines
name the course but not the person. django-user-tasks creates a
``UserTaskStatus`` row, which has the user, while handling the request that
starts the task. Logging that row gives the user in Loki, under the trace ID of
the request and of the task.
"""

from __future__ import annotations

from typing import Any

import structlog
from crum import get_current_request
from django.db.models.signals import post_save


def log_user_task_created(
    *,
    instance: Any,
    created: bool,
    **_kwargs: Any,
) -> None:
    """Log who started a new user task, from where, and its Celery task ID.

    ``x_forwarded_for`` is the whole header. A client can send its own values, and
    each proxy adds the address it saw to the end. Both addresses are ``None`` when
    another task started this one.
    """
    if not created:
        return
    request = get_current_request()
    meta = request.META if request else {}
    structlog.get_logger(__name__).info(
        "user_task_created",
        user_id=instance.user_id,
        remote_addr=meta.get("REMOTE_ADDR"),
        x_forwarded_for=meta.get("HTTP_X_FORWARDED_FOR"),
        task_name=instance.name,
        task_class=str(instance.task_class),
        task_id=instance.task_id,
    )


def connect_user_task_logging() -> None:
    """Log new user tasks, if django-user-tasks is installed.

    The sender is a string, so Django connects the receiver when the model loads
    and does nothing if it never does.
    """
    post_save.connect(
        log_user_task_created,
        sender="user_tasks.UserTaskStatus",
        dispatch_uid="ol_openedx_logging.user_task_created",
    )
