"""Tests for ol_openedx_logging.user_tasks."""

from __future__ import annotations

from types import SimpleNamespace

import crum
import pytest
from django.apps import apps
from django.core.checks import run_checks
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


@pytest.fixture(params=[EdxLoggingCMS, EdxLoggingLMS])
def plugin(request):
    """Return the plugin's app config for Studio and for the LMS."""
    return request.param("ol_openedx_logging", ol_openedx_logging)


@pytest.fixture
def user_task_status(plugin, settings):
    """Start the plugin with user_tasks installed, and disconnect it afterwards."""
    settings.INSTALLED_APPS = [*settings.INSTALLED_APPS, "tests.user_tasks"]
    model = apps.get_model("user_tasks", "UserTaskStatus")
    plugin.ready()
    yield model
    assert post_save.disconnect(
        sender=model, dispatch_uid="ol_openedx_logging.user_task_created"
    )


def test_plugin_starts_without_django_user_tasks(plugin):
    """Django's system checks pass when the user_tasks app isn't installed."""
    plugin.ready()

    assert run_checks() == []


def test_new_user_task_is_logged_with_the_user_and_address(user_task_status):
    """Creating a row logs who started the task, and later saves log nothing."""
    http_request = RequestFactory().post(
        "/import/", REMOTE_ADDR="10.0.0.7", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1"
    )

    with capture_logs() as logs:
        crum.set_current_request(http_request)
        try:
            post_save.send(sender=user_task_status, instance=TASK, created=True)
            post_save.send(sender=user_task_status, instance=TASK, created=False)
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


def test_task_started_outside_a_request_is_logged_without_an_address(user_task_status):
    """A task started by another task still logs its user."""
    with capture_logs() as logs:
        post_save.send(sender=user_task_status, instance=TASK, created=True)

    assert [(log["user_id"], log["remote_addr"]) for log in logs] == [(42, None)]
