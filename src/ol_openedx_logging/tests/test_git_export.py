"""Tests for ol_openedx_logging.git_export."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest
from django.http import HttpResponse
from django.test import Client
from django.urls import path
from ol_openedx_logging.app import EdxLoggingCMS, EdxLoggingLMS
from ol_openedx_logging.git_export import repository_host
from ol_openedx_logging.settings import cms_production
from structlog.testing import capture_logs

COURSE_ID = "course-v1:Org+Course+Run"
GITURL = "https://someone:pw@git.example.com/org/repo.git"  # pragma: allowlist secret


def _view(request, course_key_string):  # noqa: ARG001
    """Stand in for the Studio view, and fail as a broken push would."""
    return HttpResponse(status=500)


urlpatterns = [
    path("export_git/<str:course_key_string>", _view, name="export_git"),
    path("export/<str:course_key_string>", _view, name="export_handler"),
]


def authenticate(get_response):
    """Stand in for the authentication middleware."""

    def middleware(request):
        user_id = request.headers.get("X-Test-User")
        request.user = SimpleNamespace(id=user_id, is_authenticated=user_id is not None)
        return get_response(request)

    return middleware


@pytest.fixture
def giturl(settings, monkeypatch):
    """Install the plugin's middleware and a modulestore holding one course."""
    settings.ROOT_URLCONF = __name__
    edx_settings = SimpleNamespace(MIDDLEWARE=[f"{__name__}.authenticate"])
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    cms_production.plugin_settings(edx_settings)
    settings.MIDDLEWARE = edx_settings.MIDDLEWARE

    course = SimpleNamespace(giturl=GITURL)
    store = SimpleNamespace(
        get_course=lambda key: course if str(key) == COURSE_ID else None
    )
    module = ModuleType("xmodule.modulestore.django")
    module.modulestore = lambda: store
    for name in ("xmodule", "xmodule.modulestore"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return course


def _get(url, user="42"):
    """Request a URL and return the events it logged."""
    headers = {"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}
    if user:
        headers["X-Test-User"] = user
    with capture_logs() as logs:
        Client(raise_request_exception=False).get(
            url, headers=headers, REMOTE_ADDR="10.0.0.7"
        )
    return [log for log in logs if log["event"] == "git_export_requested"]


@pytest.mark.usefixtures("giturl")
def test_push_is_logged_with_the_user_and_host_but_no_credentials():
    """A push names the user and target host, even when the push fails."""
    logs = _get(f"/export_git/{COURSE_ID}?action=push")

    assert logs == [
        {
            "event": "git_export_requested",
            "log_level": "info",
            "user_id": "42",
            "remote_addr": "10.0.0.7",
            "x_forwarded_for": "203.0.113.9, 10.0.0.1",
            "course_id": COURSE_ID,
            "repository_host": "git.example.com",
        }
    ]


@pytest.mark.parametrize("course_giturl", [None, ""])
def test_push_without_a_giturl_is_logged_without_a_host(giturl, course_giturl):
    """A course that has no giturl logs no host."""
    giturl.giturl = course_giturl

    logs = _get(f"/export_git/{COURSE_ID}?action=push")

    assert [log["repository_host"] for log in logs] == [None]


@pytest.mark.usefixtures("giturl")
def test_push_for_an_unknown_course_is_logged():
    """A course that doesn't exist logs no host."""
    logs = _get("/export_git/course-v1:No+Such+Course?action=push")

    assert [log["repository_host"] for log in logs] == [None]


@pytest.mark.usefixtures("giturl")
@pytest.mark.parametrize("course_id", ["a+b+c", "course-v1:Broken+Course+Run"])
def test_push_is_logged_when_the_course_cannot_be_loaded(course_id, monkeypatch):
    """A bad course ID or a modulestore error costs the host, not the event."""

    def broken_store():
        raise RuntimeError

    module = sys.modules["xmodule.modulestore.django"]
    monkeypatch.setattr(module, "modulestore", broken_store)

    logs = _get(f"/export_git/{course_id}?action=push")

    assert [(log["course_id"], log["repository_host"]) for log in logs] == [
        (course_id, None)
    ]


@pytest.mark.usefixtures("giturl")
@pytest.mark.parametrize(
    ("url", "user"),
    [
        (f"/export_git/{COURSE_ID}", "42"),
        (f"/export/{COURSE_ID}?action=push", "42"),
        (f"/export_git/{COURSE_ID}?action=push", None),
    ],
)
def test_other_requests_are_not_logged(url, user):
    """Opening the page, other views and signed-out users log nothing."""
    assert _get(url, user) == []


@pytest.mark.parametrize(
    ("url", "host"),
    [
        (GITURL, "git.example.com"),
        ("git@github.example.com:org/repo.git", "github.example.com"),
        ("someone:pw@git.example.com:org/repo.git", "git.example.com"),
        ("ssh://git@git.example.com:2222/org/repo.git", "git.example.com"),
        ("ssh://git.example.com/org/repo.git", "git.example.com"),
        ("ssh://someone:pa/ss@git.example.com/org/repo.git", None),
        ("https://[broken/repo.git", None),
        ("file:///srv/repo.git", None),
        ("/srv/repo.git", None),
        # Malformed or refused URLs, where part of a credential could pass for the host.
        ("https://someone:ab/cd@git.example.com/o/r.git", None),
        ("https://someone:ab#cd@git.example.com/o/r.git", None),
        ("https://someone:ab?cd@git.example.com/o/r.git", None),
        ("https://token/part@git.example.com/o/r.git", None),
        ("https://token", None),
        ("https://token@git.example.com/o/r.git", None),
        ("someone:pa/ss@git.example.com:o/r.git", None),
        ("token:o/r.git", None),
    ],
)
def test_repository_host(url, host):
    """Only the host comes out of a git URL."""
    assert repository_host(url) == host


def test_only_studio_gets_the_middleware():
    """The LMS keeps the shared settings, since it has no export page."""
    studio = EdxLoggingCMS.plugin_app["settings_config"]["cms.djangoapp"]
    lms = EdxLoggingLMS.plugin_app["settings_config"]["lms.djangoapp"]
    assert studio["production"]["relative_path"] == "settings.cms_production"
    assert lms["production"]["relative_path"] == "settings.production"
