"""Tests for the webhook signature check and the course git details API"""

import hashlib
import hmac
import json

import pytest
from django.urls import reverse
from git import Actor
from rest_framework import status

pytestmark = pytest.mark.django_db

WEBHOOK_KEY = "webhook-key"  # pragma: allowlist secret


def post_webhook(client, payload, header="X-Hub-Signature-256", signature=None):
    """Send a webhook, signed with sha256 unless `signature` is given"""
    body = json.dumps(payload)
    signature = signature or f"sha256={sign(body, hashlib.sha256)}"
    return client.post(
        reverse("sysadmin:api:git-reload"),
        body,
        content_type="application/json",
        headers={header: signature, "X-Github-Event": "push"},
    )


def sign(body, digest):
    return hmac.new(WEBHOOK_KEY.encode(), body.encode(), digest).hexdigest()


@pytest.fixture
def webhook_key(settings):
    settings.SYSADMIN_GITHUB_WEBHOOK_KEY = WEBHOOK_KEY


@pytest.mark.usefixtures("webhook_key")
def test_webhook_accepts_sha1_header(client):
    """The signature is accepted, so only the empty payload is rejected"""
    signature = f"sha1={sign('{}', hashlib.sha1)}"
    response = post_webhook(client, {}, "X-Hub-Signature", signature)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.parametrize(
    ("header", "signature", "message"),
    [
        ("X-Hub-Signature", "sha1=bad", "Signatures didn't match"),
        (
            "X-Hub-Signature-256",
            f"sha512={sign('{}', hashlib.sha512)}",
            "Signature is not using sha256 or sha1",
        ),
        ("X-Other", "x", "X-Hub-Signature-256 or sha1 not found in request headers"),
    ],
)
@pytest.mark.usefixtures("webhook_key")
def test_webhook_rejects_signature(client, header, signature, message):
    response = post_webhook(client, {}, header, signature)
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["detail"] == message


@pytest.mark.usefixtures("webhook_key")
def test_webhook_malformed_signature(client):
    response = post_webhook(client, {}, signature="no-equals-sign")
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.parametrize("key", ["", None])
def test_webhook_rejected_without_key(client, settings, key):
    """Anyone could sign with an empty key, or with "None" if that was the key"""
    settings.SYSADMIN_GITHUB_WEBHOOK_KEY = key
    signature = hmac.new(str(key).encode(), b"{}", hashlib.sha256).hexdigest()
    response = post_webhook(client, {}, signature=f"sha256={signature}")
    assert response.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.usefixtures("webhook_key")
def test_webhook_without_pushed_branch(client):
    payload = {"repository": {"ssh_url": "git@example.com:a.git", "name": "a"}}
    response = post_webhook(client, payload)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "pushed branch ref" in response.json()["message"]


@pytest.fixture
def details_url():
    return reverse("sysadmin:api:git-course-details")


@pytest.mark.parametrize("client_fixture", ["client", "instructor_client"])
def test_git_details_staff_only(request, client_fixture, details_url):
    client = request.getfixturevalue(client_fixture)
    assert (
        client.get(details_url, {"courseDir": "course"}).status_code
        == status.HTTP_403_FORBIDDEN
    )


def test_git_details_needs_course_dir(staff_client, details_url):
    response = staff_client.get(details_url)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"message": "Course directory name is required"}


@pytest.mark.usefixtures("git_repo_dir")
def test_git_details_unknown_course(staff_client, details_url):
    response = staff_client.get(details_url, {"courseDir": "missing"})
    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"commit": "", "author": "", "date": ""}


@pytest.mark.parametrize(
    "course_dir", ["../outside", "{tmp}/outside", "a/b", ".", ".."]
)
def test_git_details_stays_in_course_dirs(  # noqa: PLR0913, PLR0917
    staff_client, details_url, settings, tmp_path, make_repo, course_dir
):
    settings.DATA_DIR = tmp_path / "data"
    settings.GIT_REPO_DIR = tmp_path / "repos"
    for repo in (".", "outside", "data", "data/a/b"):
        make_repo(tmp_path / repo)

    response = staff_client.get(
        details_url, {"courseDir": course_dir.format(tmp=tmp_path)}
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json() == {"message": "Invalid course directory name"}


@pytest.mark.parametrize("setting", ["DATA_DIR", "GIT_REPO_DIR"])
def test_git_details(  # noqa: PLR0913, PLR0917
    staff_client, details_url, settings, tmp_path, make_repo, setting
):
    settings.DATA_DIR = tmp_path / "data"
    settings.GIT_REPO_DIR = tmp_path / "repos"
    commit = make_repo(getattr(settings, setting) / "course").head.commit

    response = staff_client.get(details_url, {"courseDir": "course"})
    assert response.status_code == status.HTTP_200_OK
    details = response.json()
    assert details.pop("date")
    assert details == {
        "commit": commit.hexsha,
        "author": "Test Author author@example.com",
    }


def test_git_details_not_a_repo(staff_client, details_url, git_repo_dir):
    (git_repo_dir / "course").mkdir()
    response = staff_client.get(details_url, {"courseDir": "course"})
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "git" in response.json()["message"]


def test_git_details_author_with_quotes(
    staff_client, details_url, git_repo_dir, make_repo
):
    author = Actor('Jo "JD" \\ Doe', "jo@example.com")
    make_repo(git_repo_dir / "course", author)
    response = staff_client.get(details_url, {"courseDir": "course"})
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["author"] == 'Jo "JD" \\ Doe jo@example.com'
