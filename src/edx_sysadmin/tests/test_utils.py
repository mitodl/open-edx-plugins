"""Tests for the git and log helpers"""

from datetime import timedelta

import pytest
from django.utils import timezone
from edx_sysadmin.models import CourseGitLog
from edx_sysadmin.utils.utils import (
    get_clean_branch_name,
    get_local_active_branch,
    get_local_course_repo,
    remove_old_course_import_logs,
)
from opaque_keys.edx.keys import CourseKey


@pytest.fixture
def import_logs(db, own_course_key):  # noqa: ARG001
    """Four logs of one course, oldest first, and an older one of another course"""
    logs = []
    other_key = CourseKey.from_string("course-v1:MITx+Other+2026")
    for days, key in [
        (4, own_course_key),
        (3, own_course_key),
        (2, own_course_key),
        (1, own_course_key),
        (9, other_key),
    ]:
        log = CourseGitLog.objects.create(course_id=key)
        # `created` is auto_now_add, so it can only be backdated with update()
        CourseGitLog.objects.filter(pk=log.pk).update(
            created=timezone.now() - timedelta(days=days)
        )
        logs.append(log.pk)
    return logs


@pytest.mark.parametrize(
    ("threshold", "removed"), [(2, 2), (4, 0), (10, 0), (0, 4), ("2", 0), (None, 0)]
)
def test_remove_old_logs_keeps_newest(
    settings, own_course_key, import_logs, threshold, removed
):
    settings.SYSADMIN_MAX_GIT_LOGS_THRESHOLD = threshold
    assert remove_old_course_import_logs(own_course_key) == removed
    assert set(CourseGitLog.objects.values_list("pk", flat=True)) == set(
        import_logs[removed:]
    )


def test_remove_old_logs_without_setting(settings, own_course_key, import_logs):
    if hasattr(settings, "SYSADMIN_MAX_GIT_LOGS_THRESHOLD"):
        del settings.SYSADMIN_MAX_GIT_LOGS_THRESHOLD
    assert remove_old_course_import_logs(own_course_key) == 0
    assert CourseGitLog.objects.count() == len(import_logs)


def test_get_local_course_repo(git_repo_dir, make_repo):
    make_repo(git_repo_dir / "course")
    repo = get_local_course_repo("course")
    assert repo.working_dir == str(git_repo_dir / "course")
    assert get_local_active_branch(repo) == "refs/heads/main"


@pytest.mark.parametrize("repo_name", ["missing", "not_a_repo", "", None])
def test_get_local_course_repo_not_found(git_repo_dir, repo_name):
    (git_repo_dir / "not_a_repo").mkdir()
    assert get_local_course_repo(repo_name) is None


def test_get_local_course_repo_without_repo_dir(settings, tmp_path):
    settings.GIT_REPO_DIR = str(tmp_path / "missing")
    assert get_local_course_repo("course") is None


def test_get_local_active_branch_detached_head(tmp_path, make_repo):
    repo = make_repo(tmp_path / "course")
    repo.git.checkout("--detach")
    assert get_local_active_branch(repo) is None


def test_get_local_active_branch_without_repo():
    assert get_local_active_branch(None) is None


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("refs/heads/master", "master"),
        ("refs/heads/feature/one", "feature/one"),
        ("master", "master"),
        ("", ""),
    ],
)
def test_get_clean_branch_name(ref, expected):
    assert get_clean_branch_name(ref) == expected
