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
from django.apps import apps
from django.db.models.signals import post_save

from ol_openedx_logging.request_info import request_addresses


def log_user_task_created(
    *,
    instance: Any,
    created: bool,
    **_kwargs: Any,
) -> None:
    """Log who started a new user task, from where, and its Celery task ID.

    Both addresses are ``None`` when another task started this one.
    """
    if not created:
        return
    structlog.get_logger(__name__).info(
        "user_task_created",
        user_id=instance.user_id,
        **request_addresses(get_current_request()),
        task_name=instance.name,
        task_class=str(instance.task_class),
        task_id=instance.task_id,
    )


def connect_user_task_logging() -> None:
    """Log new user tasks, if django-user-tasks is installed.

    Call this from ``AppConfig.ready()``, once every model is loaded. A string
    sender would fail Django's system checks (``signals.E001``) without the app.
    """
    try:
        user_task_status = apps.get_model("user_tasks", "UserTaskStatus")
    except LookupError:
        return
    post_save.connect(
        log_user_task_created,
        sender=user_task_status,
        dispatch_uid="ol_openedx_logging.user_task_created",
    )
