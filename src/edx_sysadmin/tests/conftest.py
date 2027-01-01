"""Shared fixtures for the edx_sysadmin tests"""

import pytest
from common.djangoapps.student.roles import CourseInstructorRole
from common.djangoapps.student.tests.factories import UserFactory
from common.djangoapps.util.testing import patch_sessions
from django.test import Client
from git import Actor, Repo
from opaque_keys.edx.keys import CourseKey

PASSWORD = "Test-Passw0rd"  # noqa: S105  # pragma: allowlist secret
TEST_AUTHOR = Actor("Test Author", "author@example.com")

patch_sessions()


@pytest.fixture
def own_course_key():
    return CourseKey.from_string("course-v1:MITx+Own+2026")


@pytest.fixture
def login():
    """Return a function that creates a user and gives back their logged-in client"""

    def _login(instructor_of=None, **user_kwargs):
        user = UserFactory.create(password=PASSWORD, **user_kwargs)
        if instructor_of:
            CourseInstructorRole(instructor_of).add_users(user)
        client = Client()
        client.login(username=user.username, password=PASSWORD)
        return client

    return _login


@pytest.fixture
def staff_client(login):
    return login(is_staff=True)


@pytest.fixture
def instructor_client(login, own_course_key):
    """Client of a non-staff user who is an instructor in one course"""
    return login(instructor_of=own_course_key)


@pytest.fixture
def git_repo_dir(tmp_path, settings):
    """Point GIT_REPO_DIR at an empty directory"""
    path = tmp_path / "course_repos"
    path.mkdir()
    settings.GIT_REPO_DIR = str(path)
    return path


@pytest.fixture
def make_repo():
    """Return a function that creates a git repo with one commit on `main`"""

    def _make_repo(path, author=TEST_AUTHOR):
        repo = Repo.init(path, initial_branch="main")
        repo.index.commit("First", author=author, committer=author)
        return repo

    return _make_repo
