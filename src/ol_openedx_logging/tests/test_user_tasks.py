"""Tests for ol_openedx_logging.user_tasks."""

from __future__ import annotations

from types import SimpleNamespace

import crum
import pytest
from django.db import models
from django.db.models.signals import post_save
from django.test import RequestFactory
from ol_openedx_logging.app import EdxLoggingCMS, EdxLoggingLMS
from structlog.testing import capture_logs

import ol_openedx_logging

TASK = SimpleNamespace(
    user_id=42,
    name="Import of course-v1:Org+Course+Run",
    task_class="cms.djangoapps.contentstore.tasks.import_olx",
    task_id="0f45accf-fd73-4c0c-b44f-a872402460b5",
)


class UserTaskStatus(models.Model):
    """Stands in for the django-user-tasks model, which these settings don't install."""

    class Meta:
        """Give the model the label the receiver is connected to."""

        app_label = "user_tasks"

    def __str__(self):
        """Return the row's ID."""
        return str(self.pk)


@pytest.fixture(params=[EdxLoggingCMS, EdxLoggingLMS])
def _ready_app(request):
    """Start the plugin as the LMS and Studio do, and disconnect it afterwards."""
    request.param("ol_openedx_logging", ol_openedx_logging).ready()
    yield
    assert post_save.disconnect(
        sender=UserTaskStatus, dispatch_uid="ol_openedx_logging.user_task_created"
    )


@pytest.mark.usefixtures("_ready_app")
def test_new_user_task_is_logged_with_the_user_and_address():
    """Creating a row logs who started the task, and later saves log nothing."""
    http_request = RequestFactory().post(
        "/import/", REMOTE_ADDR="10.0.0.7", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1"
    )

    with capture_logs() as logs:
        crum.set_current_request(http_request)
        try:
            post_save.send(sender=UserTaskStatus, instance=TASK, created=True)
            post_save.send(sender=UserTaskStatus, instance=TASK, created=False)
        finally:
            crum.set_current_request(None)

    assert logs == [
        {
            "event": "user_task_created",
            "log_level": "info",
            "user_id": 42,
            "remote_addr": "10.0.0.7",
            "x_forwarded_for": "203.0.113.9, 10.0.0.1",
            "task_name": "Import of course-v1:Org+Course+Run",
            "task_class": "cms.djangoapps.contentstore.tasks.import_olx",
            "task_id": "0f45accf-fd73-4c0c-b44f-a872402460b5",
        }
    ]


@pytest.mark.usefixtures("_ready_app")
def test_task_started_outside_a_request_is_logged_without_an_address():
    """A task started by another task still logs its user."""
    with capture_logs() as logs:
        post_save.send(sender=UserTaskStatus, instance=TASK, created=True)

    assert [(log["user_id"], log["remote_addr"]) for log in logs] == [(42, None)]
