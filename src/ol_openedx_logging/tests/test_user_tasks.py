"""Tests for ol_openedx_logging.user_tasks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import models
from django.db.models.signals import post_save
from ol_openedx_logging.user_tasks import connect_user_task_logging
from structlog.testing import capture_logs


@pytest.fixture
def user_task_status():
    """Return the sender model, or a stand-in if django-user-tasks isn't installed."""
    connect_user_task_logging()
    try:
        return apps.get_model("user_tasks", "UserTaskStatus")
    except LookupError:
        meta = type("Meta", (), {"app_label": "user_tasks"})
        return type(
            "UserTaskStatus", (models.Model,), {"__module__": __name__, "Meta": meta}
        )


def test_only_new_user_tasks_are_logged_with_the_user(user_task_status):
    """Creating a row logs who started the task, and later saves log nothing."""
    task = SimpleNamespace(
        user_id=42,
        name="Import of course-v1:Org+Course+Run",
        task_class="cms.djangoapps.contentstore.tasks.import_olx",
        task_id="0f45accf-fd73-4c0c-b44f-a872402460b5",
    )

    with capture_logs() as logs:
        post_save.send(sender=user_task_status, instance=task, created=True)
        post_save.send(sender=user_task_status, instance=task, created=False)

    assert logs == [
        {
            "event": "user_task_created",
            "log_level": "info",
            "user_id": 42,
            "task_name": "Import of course-v1:Org+Course+Run",
            "task_class": "cms.djangoapps.contentstore.tasks.import_olx",
            "task_id": "0f45accf-fd73-4c0c-b44f-a872402460b5",
        }
    ]
