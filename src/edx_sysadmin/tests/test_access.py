"""Tests for who can open each sysadmin panel"""

import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse
from edx_sysadmin.models import CourseGitLog
from edx_sysadmin.utils.utils import show_sysadmin_dashboard
from opaque_keys.edx.keys import CourseKey
from rest_framework import status

pytestmark = pytest.mark.django_db

OTHER_COURSE = "course-v1:MITx+Other+2026"


@pytest.fixture
def git_logs(own_course_key):
    """One import log for the instructor's course and one for another course"""
    for course_key in (own_course_key, CourseKey.from_string(OTHER_COURSE)):
        CourseGitLog.objects.create(
            course_id=course_key, course_import_log=f"import of {course_key}"
        )


@pytest.mark.parametrize(
    ("client_fixture", "panel"),
    [("staff_client", "users"), ("instructor_client", "gitlogs")],
)
def test_dashboard_redirects_to_first_allowed_panel(request, client_fixture, panel):
    client = request.getfixturevalue(client_fixture)
    response = client.get(reverse("sysadmin:sysadmin"))
    assert response.status_code == status.HTTP_302_FOUND
    assert response.url == reverse(f"sysadmin:{panel}")


@pytest.mark.parametrize(
    "panel", ["sysadmin", "users", "courses", "gitimport", "gitlogs"]
)
def test_learner_cannot_open_any_panel(login, panel):
    response = login().get(reverse(f"sysadmin:{panel}"))
    assert response.status_code == status.HTTP_302_FOUND
    assert response.url == "/404"


@pytest.mark.parametrize("panel", ["users", "courses", "gitimport"])
@pytest.mark.parametrize("method", ["get", "post"])
def test_instructor_cannot_open_staff_panels(instructor_client, panel, method):
    response = getattr(instructor_client, method)(reverse(f"sysadmin:{panel}"))
    assert response.status_code == status.HTTP_302_FOUND
    assert response.url == "/404"


@pytest.mark.parametrize(
    ("client_fixture", "visible"),
    [
        ("staff_client", {"users", "courses", "gitimport", "gitlogs"}),
        ("instructor_client", {"gitlogs"}),
    ],
)
def test_only_allowed_tabs_are_shown(request, client_fixture, visible):
    client = request.getfixturevalue(client_fixture)
    content = client.get(reverse("sysadmin:gitlogs")).content.decode()
    shown = {
        panel
        for panel in ("users", "courses", "gitimport", "gitlogs")
        if f'href="{reverse(f"sysadmin:{panel}")}"' in content
    }
    assert shown == visible


@pytest.mark.usefixtures("git_logs")
def test_instructor_sees_only_own_course_logs(instructor_client, own_course_key):
    response = instructor_client.get(reverse("sysadmin:gitlogs"))
    assert [log.course_id for log in response.context["logs"]] == [own_course_key]


@pytest.mark.usefixtures("git_logs")
def test_staff_sees_logs_of_every_course(staff_client, own_course_key):
    response = staff_client.get(reverse("sysadmin:gitlogs"))
    assert {str(log.course_id) for log in response.context["logs"]} == {
        str(own_course_key),
        OTHER_COURSE,
    }


@pytest.mark.usefixtures("git_logs")
def test_instructor_can_open_only_own_course_log(instructor_client, own_course_key):
    own_url = reverse("sysadmin:gitlogs_detail", args=[str(own_course_key)])
    other_url = reverse("sysadmin:gitlogs_detail", args=[OTHER_COURSE])

    response = instructor_client.get(own_url)
    assert response.status_code == status.HTTP_200_OK
    assert f"import of {own_course_key}" in response.content.decode()
    assert instructor_client.get(other_url).status_code == status.HTTP_404_NOT_FOUND


def test_gitlog_invalid_course_id(staff_client):
    url = reverse("sysadmin:gitlogs_detail", args=["not-a-course-id"])
    assert staff_client.get(url).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize(
    ("client_fixture", "expected"),
    [("staff_client", True), ("instructor_client", True), ("client", False)],
)
def test_show_sysadmin_dashboard(request, client_fixture, expected):
    client = request.getfixturevalue(client_fixture)
    user = client.get("/").wsgi_request.user
    assert show_sysadmin_dashboard(user) is expected


@pytest.mark.parametrize("user", [None, AnonymousUser()])
def test_show_sysadmin_dashboard_without_user(user):
    assert show_sysadmin_dashboard(user) is False
