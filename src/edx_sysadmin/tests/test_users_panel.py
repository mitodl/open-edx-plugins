"""Tests for creating accounts from the Users panel"""

from unittest.mock import patch
from urllib.parse import parse_qs

import pytest
import requests
import responses
from common.djangoapps.student.models import UserProfile
from common.djangoapps.student.tests.factories import UserFactory
from django.contrib.auth import get_user_model
from django.urls import reverse
from edx_sysadmin.utils.utils import (
    get_registration_required_extra_fields_with_values,
    is_registration_api_functional,
)
from rest_framework import status

pytestmark = pytest.mark.django_db

User = get_user_model()
URL = "/sysadmin/users/"
PASSWORD = "New-Passw0rd"  # noqa: S105  # pragma: allowlist secret
FORM_DATA = {
    "name": "New Learner",
    "username": "new_learner",
    "email": "new@example.com",
    "password": PASSWORD,
    "confirm_password": PASSWORD,
}


def set_registration_api(settings, *, enabled, extra_fields=None):
    settings.ALLOW_PUBLIC_ACCOUNT_CREATION = enabled
    settings.ENABLE_REQUIRE_THIRD_PARTY_AUTH = False
    settings.REGISTRATION_EXTRA_FIELDS = extra_fields or {}


@pytest.fixture
def db_registration(settings):
    """Accounts are created directly in the database"""
    set_registration_api(settings, enabled=False)


@pytest.fixture
def api_url(settings):
    """Accounts are created through the LMS registration API"""
    set_registration_api(settings, enabled=True)
    settings.LMS_ROOT_URL = "http://lms.example.com"
    return f"http://lms.example.com{reverse('user_api_registration')}"


@pytest.mark.parametrize(
    ("public_creation", "require_third_party_auth", "expected"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_is_registration_api_functional(
    settings, public_creation, require_third_party_auth, expected
):
    set_registration_api(settings, enabled=public_creation)
    settings.ENABLE_REQUIRE_THIRD_PARTY_AUTH = require_third_party_auth
    assert is_registration_api_functional() is expected


@pytest.mark.parametrize("in_features", [True, False])
def test_registration_api_needs_both_public_creation_settings(settings, in_features):
    set_registration_api(settings, enabled=in_features)
    settings.FEATURES = {"ALLOW_PUBLIC_ACCOUNT_CREATION": not in_features}
    assert is_registration_api_functional() is False


@pytest.mark.parametrize(
    ("enabled", "expected"), [(True, {"city", "country"}), (False, set())]
)
def test_required_extra_fields(settings, enabled, expected):
    """Only required fields the plugin knows are used, and only with the API"""
    set_registration_api(
        settings,
        enabled=enabled,
        extra_fields={
            "city": "required",
            "country": "required",
            "goals": "optional",
            "gender": "hidden",
            "not_a_known_field": "required",
        },
    )
    assert set(get_registration_required_extra_fields_with_values()) == expected


@pytest.mark.parametrize("enabled", [True, False])
def test_disclaimer_shown_only_without_api(staff_client, settings, enabled):
    set_registration_api(settings, enabled=enabled)
    response = staff_client.get(URL)
    assert ("Disclaimer" in response.content.decode()) is not enabled


def test_form_renders_every_supported_extra_field(staff_client, settings):
    fields = {
        "level_of_education",
        "gender",
        "year_of_birth",
        "mailing_address",
        "goals",
        "honor_code",
        "terms_of_service",
        "city",
        "country",
    }
    set_registration_api(
        settings, enabled=True, extra_fields=dict.fromkeys(fields, "required")
    )
    content = staff_client.get(URL).content.decode()
    assert {field for field in fields if f'name="{field}"' in content} == fields


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"confirm_password": PASSWORD.lower()}, "Passwords do not match"),
        ({"email": "not-an-email"}, "Enter a valid email address."),
        ({"username": ""}, "This field is required."),
    ],
)
@pytest.mark.usefixtures("db_registration")
def test_invalid_form_creates_no_user(staff_client, change, error):
    content = staff_client.post(URL, {**FORM_DATA, **change}).content.decode()
    assert "Unable to create new account due to invalid data" in content
    assert error in content
    assert not User.objects.filter(username="new_learner").exists()


@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db(staff_client):
    response = staff_client.post(URL, FORM_DATA)
    assert (
        "A new account has been registered for user: new_learner"
        in response.content.decode()
    )
    # The form is emptied so the same data isn't submitted twice
    assert not response.context["user_registration_form"].is_bound

    user = User.objects.get(username="new_learner")
    assert user.email == "new@example.com"
    assert user.is_active
    assert not user.is_staff
    assert user.check_password(PASSWORD)
    assert UserProfile.objects.get(user=user).name == "New Learner"


@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db_duplicate_email(staff_client):
    UserFactory.create(email="new@example.com")
    response = staff_client.post(URL, FORM_DATA)
    assert (
        "An account already exists with email: new@example.com"
        in response.content.decode()
    )
    assert not User.objects.filter(username="new_learner").exists()


@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db_duplicate_username(staff_client):
    UserFactory.create(username="new_learner", email="old@example.com")
    response = staff_client.post(URL, FORM_DATA)
    assert response.status_code == status.HTTP_200_OK
    assert (
        "An account already exists with username: new_learner"
        in response.content.decode()
    )


@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db_escapes_email(staff_client):
    email = '"<b>x</b>"@example.com'
    UserFactory.create(email=email)
    response = staff_client.post(URL, {**FORM_DATA, "email": email})
    assert "with email: &quot;&lt;b&gt;x" in response.content.decode()


@pytest.mark.parametrize("username", ["has space/slash", "a", "x" * 31])
@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db_rejects_invalid_username(staff_client, username):
    """The platform can't build profile URLs for usernames it doesn't allow"""
    response = staff_client.post(URL, {**FORM_DATA, "username": username})
    assert response.context["error_message"]
    assert not User.objects.filter(email="new@example.com").exists()


@pytest.mark.usefixtures("db_registration")
def test_create_user_in_db_is_all_or_nothing(staff_client):
    with patch.object(UserProfile, "save", side_effect=ValueError("no profile")):
        response = staff_client.post(URL, FORM_DATA)
    assert "no profile" in response.content.decode()
    assert not User.objects.filter(username="new_learner").exists()


@responses.activate
def test_create_user_through_api(staff_client, settings, api_url):
    settings.REGISTRATION_EXTRA_FIELDS = {"city": "required"}
    responses.post(api_url, json={"success": True})

    response = staff_client.post(URL, {**FORM_DATA, "city": "Boston"})
    assert (
        "A new account has been registered through API for user: new_learner"
        in response.content.decode()
    )
    request = responses.calls[0].request
    assert request.req_kwargs["timeout"]
    sent = parse_qs(request.body)
    assert sent == {
        key: [value]
        for key, value in {
            **FORM_DATA,
            "confirm_email": "new@example.com",
            "city": "Boston",
        }.items()
    }
    # The LMS creates the account, not this plugin
    assert not User.objects.filter(username="new_learner").exists()


@responses.activate
def test_create_user_through_api_errors(staff_client, api_url):
    responses.post(
        api_url,
        status=409,
        json={
            "username": [{"user_message": "Taken <script>alert(1)</script>"}],
            "error_code": "duplicate-username",
            "email": [],
            "username_suggestions": ["taken_1", "taken_2"],
        },
    )
    content = staff_client.post(URL, FORM_DATA).content.decode()
    assert "Account could not be created due to following error(s)" in content
    assert "<li> username: Taken &lt;script&gt;alert(1)&lt;/script&gt; </li>" in content
    assert "<li> error_code: duplicate-username </li>" in content
    assert "<li> username_suggestions: taken_1, taken_2 </li>" in content
    assert "<li> email" not in content


@responses.activate
def test_create_user_through_api_escapes_username(staff_client, api_url):
    username = "<script>alert(1)</script>"
    responses.post(api_url, json={"success": True})
    response = staff_client.post(URL, {**FORM_DATA, "username": username})
    assert "registered through API" in response.content.decode()
    assert username not in response.content.decode()


@responses.activate
def test_create_user_through_api_redirect_is_an_error(staff_client, api_url):
    responses.post(api_url, status=301, headers={"Location": f"{api_url}form"})
    responses.get(f"{api_url}form", json={"fields": []})
    response = staff_client.post(URL, FORM_DATA)
    assert "following error(s): HTTP 301" in response.content.decode()


@pytest.mark.parametrize(
    ("api_response", "expected"),
    [
        (
            {"status": 403, "body": "<b>Not allowed</b>"},
            "&lt;b&gt;Not allowed&lt;/b&gt;",
        ),
        ({"body": requests.ConnectionError("refused")}, "refused"),
        ({"body": requests.Timeout("timed out")}, "timed out"),
    ],
)
@responses.activate
def test_create_user_through_api_unusable_response(
    staff_client, api_url, api_response, expected
):
    responses.post(api_url, **api_response)
    response = staff_client.post(URL, FORM_DATA)
    assert response.status_code == status.HTTP_200_OK
    content = response.content.decode()
    assert "Account could not be created" in content
    assert expected in content
