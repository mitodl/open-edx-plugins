"""Tests for importing courses from git, using local repos instead of GitHub"""

import logging
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.urls import reverse
from edx_sysadmin.models import CourseGitLog
from git import Repo
from opaque_keys.edx.keys import CourseKey
from rest_framework import status

from edx_sysadmin import git_import

pytestmark = pytest.mark.django_db

COURSE_KEY = CourseKey.from_string("course-v1:MITx+edx4edx+2026")
real_cmd_log = git_import.cmd_log


@pytest.fixture
def remote(tmp_path, make_repo):
    """URL of a remote repo with the branches `main` and `live`"""
    path = tmp_path / "remote" / "course_repo.git"
    make_repo(path).create_head("live")
    return f"file://{path}"


@pytest.fixture
def import_command():
    """Replace the Studio import with one that only logs the course it imported"""

    def fake_import(*_args, **_kwargs):
        logging.getLogger("xmodule.modulestore.xml_importer").debug(
            "===> IMPORTING courselike MITx/edx4edx/2026"
        )

    with (
        patch.object(
            git_import.management, "call_command", side_effect=fake_import
        ) as call_command,
        patch.object(git_import, "update_outline_from_modulestore"),
        patch.object(git_import.SignalHandler.course_published, "send"),
    ):
        yield call_command


@pytest.fixture
def fail_git():
    """Return a function that makes git commands starting with `args` fail"""
    with patch.object(git_import, "cmd_log") as cmd_log:

        def _fail_git(*args):
            def run(cmd, cwd):
                if tuple(cmd[1 : len(args) + 1]) == args:
                    raise subprocess.CalledProcessError(1, cmd, output=b"failed")
                return real_cmd_log(cmd, cwd)

            cmd_log.side_effect = run

        cmd_log.side_effect = real_cmd_log
        yield _fail_git


def test_add_repo_imports_and_logs(git_repo_dir, remote, import_command):
    git_import.add_repo(remote, None, "live")

    assert import_command.call_args.args[1:] == (str(git_repo_dir), "course_repo")
    git_import.update_outline_from_modulestore.assert_called_once_with(COURSE_KEY)
    git_import.SignalHandler.course_published.send.assert_called_once_with(
        sender="edx4edx", course_key=COURSE_KEY
    )
    log = CourseGitLog.objects.get()
    assert log.course_id == COURSE_KEY
    assert log.repo_dir == "course_repo"
    assert "Branch: live" in log.git_log
    assert "IMPORTING courselike" in log.course_import_log
    # Custom course scripts expect the repo under the course's name
    assert (git_repo_dir / "edx4edx").resolve() == git_repo_dir / "course_repo"


@pytest.mark.usefixtures("git_repo_dir", "import_command")
def test_add_repo_removes_old_logs(settings, remote):
    settings.SYSADMIN_MAX_GIT_LOGS_THRESHOLD = 1
    git_import.add_repo(remote)
    first = CourseGitLog.objects.get()
    git_import.add_repo(remote)
    assert CourseGitLog.objects.get().pk != first.pk


@pytest.mark.usefixtures("import_command")
def test_add_repo_keeps_existing_course_dir(git_repo_dir, remote):
    """A real directory with content is never replaced by the symlink"""
    course_dir = git_repo_dir / "edx4edx"
    course_dir.mkdir()
    (course_dir / "keep.txt").write_text("keep")

    git_import.add_repo(remote)
    assert not course_dir.is_symlink()
    assert (course_dir / "keep.txt").read_text() == "keep"
    assert CourseGitLog.objects.count() == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (CommandError, git_import.GitImportXmlImportFailedError),
        (RuntimeError, git_import.GitImportXmlImportFailedError),
        (NotImplementedError, git_import.GitImportUnsupportedStoreError),
    ],
)
@pytest.mark.usefixtures("git_repo_dir")
def test_add_repo_import_fails(remote, import_command, error, expected):
    import_command.side_effect = error
    with pytest.raises(expected):
        git_import.add_repo(remote)
    assert not CourseGitLog.objects.exists()


@pytest.mark.parametrize(
    ("failing", "expected"),
    [
        (("clone",), git_import.GitImportCannotPullError),
        (("fetch",), git_import.GitImportCannotBranchError),
        (("ls-remote",), git_import.GitImportCannotBranchError),
        (("branch",), git_import.GitImportCannotBranchError),
        (("checkout",), git_import.GitImportCannotBranchError),
        (("reset",), git_import.GitImportCannotBranchError),
        (("log",), git_import.GitImportBadRepoError),
        (("symbolic-ref",), git_import.GitImportBadRepoError),
    ],
)
@pytest.mark.usefixtures("git_repo_dir")
def test_add_repo_git_command_fails(
    remote, import_command, fail_git, failing, expected
):
    fail_git(*failing)
    with pytest.raises(expected):
        git_import.add_repo(remote, None, "live")
    import_command.assert_not_called()


@pytest.mark.parametrize(
    ("location", "branch", "expected"),
    [
        ("https://example.com/a.git", "", ("https://example.com/a.git", None, "")),
        ("git@example.com:o/a.git/", "", ("git@example.com:o/a.git", None, "")),
        (
            " git@example.com:org/a b;.git ",
            " li;ve ",
            ("git@example.com:org/ab.git", None, "live"),
        ),
    ],
)
def test_panel_cleans_input(staff_client, location, branch, expected):
    with patch("edx_sysadmin.views.git_import.add_repo") as add_repo:
        response = staff_client.post(
            reverse("sysadmin:gitimport"),
            {
                "action": "add_course",
                "repo_location": location,
                "repo_branch": branch,
            },
        )
    add_repo.assert_called_once_with(*expected)
    assert "Added Course" in response.content.decode()


@pytest.mark.usefixtures("import_command")
def test_add_repo_uses_given_directory(git_repo_dir, remote):
    git_import.add_repo(remote, "other_name")
    assert (git_repo_dir / "other_name" / ".git").is_dir()
    assert CourseGitLog.objects.get().repo_dir == "other_name"


def test_add_repo_location_is_not_a_git_option(git_repo_dir, make_repo):
    """git would run the --upload-pack command"""
    make_repo(git_repo_dir / "course.git")
    with pytest.raises(git_import.GitImportUrlBadError):
        git_import.add_repo("--upload-pack=touch${IFS}pwned&&/course.git")
    assert not (git_repo_dir / "pwned").exists()


@pytest.mark.usefixtures("import_command")
def test_add_repo_name_is_not_a_git_option(git_repo_dir, tmp_path, make_repo):
    """git would run the hooks that the cloned repo contains"""
    repo = make_repo(tmp_path / "remote" / "--config=core.hooksPath=hooks")
    hook = tmp_path / "remote" / repo.working_dir / "hooks" / "post-checkout"
    hook.parent.mkdir()
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path}/pwned\n")
    hook.chmod(0o755)
    repo.index.add(["hooks/post-checkout"])
    repo.index.commit("Hook")
    git_import.add_repo(f"file://{repo.working_dir}")
    assert (git_repo_dir / "--config=core.hooksPath=hooks").is_dir()
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize("location", ["https://host/..", "/...git", "/.git"])
@pytest.mark.usefixtures("git_repo_dir", "import_command")
def test_add_repo_location_without_a_name(location):
    """The repo dir itself, or its parent, must not be used as the clone"""
    with pytest.raises(git_import.GitImportUrlBadError):
        git_import.add_repo(location)


@pytest.mark.usefixtures("import_command")
def test_add_repo_location_with_trailing_slash(git_repo_dir, remote):
    git_import.add_repo(f"{remote}/")
    assert (git_repo_dir / "course_repo" / ".git").is_dir()


@pytest.mark.usefixtures("import_command")
@pytest.mark.parametrize("branch", ["main", None])
def test_add_repo_same_name_from_another_place(git_repo_dir, remote, tmp_path, branch):
    source = Repo(remote.removeprefix("file://"))
    path = tmp_path / "other_org" / "course_repo.git"
    fork = source.clone(path)
    source.index.commit("Newer than the fork")
    git_import.add_repo(remote, None, "live")
    git_import.add_repo(remote, None, "main")

    git_import.add_repo(f"file://{path}", None, branch)
    clone = Repo(git_repo_dir / "course_repo")
    assert clone.head.commit == fork.head.commit
    assert clone.active_branch.name == "main"


@pytest.mark.usefixtures("import_command")
def test_add_repo_keeps_origin_for_another_url_of_the_same_repo(git_repo_dir, remote):
    """GitHub webhooks send the SSH URL, which may not work for an HTTPS clone"""
    git_import.add_repo(remote)
    commit = Repo(remote.removeprefix("file://")).index.commit("New")
    path = remote.removeprefix("file:///")
    git_import.add_repo(f"git@localhost:{path}", None, "main")
    clone = Repo(git_repo_dir / "course_repo")
    assert clone.head.commit == commit
    assert clone.remotes.origin.url == remote


@pytest.mark.usefixtures("import_command")
@pytest.mark.parametrize(
    ("other", "branch", "error"),
    [
        ("missing", "main", git_import.GitImportCannotPullError),
        ("missing", None, git_import.GitImportCannotPullError),
        ("other_org", "typo", git_import.GitImportRemoteBranchMissingError),
        ("other_org", "mai*", git_import.GitImportRemoteBranchMissingError),
        ("detached", None, git_import.GitImportRemoteBranchMissingError),
    ],
)
def test_add_repo_mistyped_input_keeps_origin(
    git_repo_dir, remote, other, branch, error
):
    """Later webhooks and imports would use the wrong repo otherwise"""
    source = Repo(remote.removeprefix("file://"))
    root = Path(source.working_dir).parents[1]
    source.clone(root / "other_org" / "course_repo.git")
    source.clone(root / "detached" / "course_repo.git").git.checkout("--detach")
    git_import.add_repo(remote)
    # Git can print warnings, such as for a new SSH host, even if nothing matches
    with patch.dict("os.environ", GIT_TRACE="1"), pytest.raises(error):
        git_import.add_repo(f"file://{root}/{other}/course_repo.git", None, branch)
    assert Repo(git_repo_dir / "course_repo").remotes.origin.url == remote


@pytest.mark.parametrize(
    ("location", "same"),
    [
        ("git@github.com:org/course.git", True),
        ("git@github.com:/org/course.git", True),
        ("git@ssh-config-alias:org/course.git", True),
        ("ssh://git@ssh.github.com:443/Org/course.git", True),
        ("https://token@github.com/org/course/", True),
        ("https://github.com/fork/course.git", False),
    ],
)
def test_repo_path(location, same):
    expected = git_import.repo_path("https://github.com/org/course.git")
    assert (git_import.repo_path(location) == expected) is same


@pytest.mark.parametrize("password", ["s3cret", "p@s3cret", "p/s3cret@"])
def test_hide_credentials(password):
    text = f"git clone -- https://user:{password}@example.com/org/course.git course"
    expected = "git clone -- https://***@example.com/org/course.git course"
    assert git_import.hide_credentials(text) == expected


@pytest.mark.usefixtures("import_command")
def test_panel_hides_credentials_of_the_saved_origin(
    git_repo_dir, remote, staff_client
):
    """Another admin may have imported the repo with a token in its URL"""
    git_import.add_repo(remote, None, "main")
    origin = Repo(git_repo_dir / "course_repo").remotes.origin
    origin.set_url("https://s3cret@example.com/org/course_repo.git")
    response = staff_client.post(
        reverse("sysadmin:gitimport"),
        {"action": "add_course", "repo_location": remote, "repo_branch": "main"},
    )
    assert "https://***@example.com/org" in response.content.decode()
    assert "s3cret" not in response.content.decode()


@pytest.mark.usefixtures("git_repo_dir")
def test_failed_clone_hides_credentials(staff_client, caplog):
    response = staff_client.post(
        reverse("sysadmin:gitimport"),
        {
            "action": "add_course",
            "repo_location": "http://s3cret@127.0.0.1:1/org/course_repo.git",
        },
    )
    assert "clone or pull failed" in response.content.decode()
    assert "s3cret" not in response.content.decode()
    git_logs = [r for r in caplog.records if r.name == "edx_sysadmin.git_import"]
    assert git_logs
    assert not any("s3cret" in caplog.handler.format(record) for record in git_logs)


@pytest.mark.usefixtures("import_command")
def test_add_repo_leaves_enclosing_repo_alone(git_repo_dir, remote):
    """Git would use the repo around a directory that isn't a clone itself"""
    outer = Repo.init(git_repo_dir)
    outer.create_remote("origin", "file:///outer.git")
    (git_repo_dir / "course_repo").mkdir()
    with pytest.raises(git_import.GitImportCannotPullError):
        git_import.add_repo(remote, None, "main")
    assert outer.remotes.origin.url == "file:///outer.git"


@pytest.mark.usefixtures("import_command")
def test_add_repo_after_branch_became_a_folder(git_repo_dir, remote):
    git_import.add_repo(remote, None, "main")
    source = Repo(remote.removeprefix("file://"))
    source.delete_head("live")
    source.create_head("live/x")
    git_import.add_repo(remote, None, "live/x")
    assert Repo(git_repo_dir / "course_repo").active_branch.name == "live/x"


@pytest.mark.usefixtures("git_repo_dir", "import_command")
def test_add_repo_named_after_the_course(tmp_path, make_repo, caplog):
    make_repo(tmp_path / "edx4edx.git")
    git_import.add_repo(f"file://{tmp_path}/edx4edx.git")
    assert "Failed to remove course directory" not in caplog.text
    assert CourseGitLog.objects.count() == 1


@pytest.mark.usefixtures("git_repo_dir", "import_command")
def test_add_repo_outline_update_fails(remote):
    git_import.update_outline_from_modulestore.side_effect = ValueError("bogus")
    with pytest.raises(git_import.GitImportXmlImportFailedError):
        git_import.add_repo(remote)
    assert not CourseGitLog.objects.exists()


@pytest.mark.usefixtures("import_command")
def test_add_repo_name_containing_dot_git(git_repo_dir, tmp_path, make_repo):
    path = tmp_path / "remote" / "course.github.io"
    make_repo(path)
    git_import.add_repo(f"file://{path}")
    assert (git_repo_dir / "course.github.io" / ".git").is_dir()


@pytest.mark.usefixtures("import_command")
def test_add_repo_replaces_dangling_symlink(git_repo_dir, remote):
    (git_repo_dir / "edx4edx").symlink_to(git_repo_dir / "deleted_repo")
    git_import.add_repo(remote)
    assert (git_repo_dir / "edx4edx").resolve() == git_repo_dir / "course_repo"
    assert CourseGitLog.objects.count() == 1


@pytest.mark.usefixtures("import_command")
def test_add_repo_after_remote_history_rewrite(git_repo_dir, remote):
    """A branch import follows the remote even when its history was rewritten"""
    git_import.add_repo(remote, None, "live")
    remote_repo = Repo(remote.removeprefix("file://"))
    remote_repo.git.checkout("live")
    remote_repo.index.commit("Rewritten", parent_commits=[])

    git_import.add_repo(remote, None, "live")
    local = Repo(git_repo_dir / "course_repo")
    assert local.head.commit == remote_repo.head.commit


@pytest.mark.usefixtures("import_command")
def test_add_repo_after_active_branch_was_deleted(git_repo_dir, remote):
    git_import.add_repo(remote, None, "live")
    Repo(remote.removeprefix("file://")).delete_head("live", force=True)
    git_import.add_repo(remote, None, "main")
    assert Repo(git_repo_dir / "course_repo").active_branch.name == "main"


@pytest.mark.usefixtures("import_command")
def test_add_repo_switches_to_existing_local_branch(git_repo_dir, remote):
    remote_repo = Repo(remote.removeprefix("file://"))
    remote_repo.git.checkout("live")
    live = remote_repo.index.commit("Only on live")

    for branch in ("live", "main", "live"):
        git_import.add_repo(remote, None, branch)
    local = Repo(git_repo_dir / "course_repo")
    assert local.active_branch.name == "live"
    assert local.head.commit == live
    assert local.heads.main.commit == remote_repo.heads.main.commit


@pytest.mark.usefixtures("git_repo_dir")
def test_add_repo_import_finds_no_course(remote, import_command):
    import_command.side_effect = None
    with pytest.raises(
        git_import.GitImportXmlImportFailedError, match="No course was found"
    ):
        git_import.add_repo(remote)


@pytest.mark.usefixtures("git_repo_dir")
def test_log_handlers_removed_after_failed_import(staff_client, remote, import_command):
    """Leftover handlers would collect every later import in memory"""
    import_command.side_effect = RuntimeError
    logger = logging.getLogger("xmodule.modulestore.xml_importer")
    before = (logger.level, list(logger.handlers))
    staff_client.post(
        reverse("sysadmin:gitimport"),
        {"action": "add_course", "repo_location": remote},
    )
    import_command.assert_called_once()
    assert (logger.level, logger.handlers) == before


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"README.md": "not a course"},
        {"course.xml": "<course"},
        {"course.xml": '<course url_name="r" org="O" course="C"><nope'},
    ],
)
@pytest.mark.usefixtures("git_repo_dir")
def test_import_repo_without_valid_course(staff_client, tmp_path, make_repo, files):
    """Runs the real import command"""
    repo = make_repo(tmp_path / "not_a_course.git")
    for name, content in files.items():
        (tmp_path / "not_a_course.git" / name).write_text(content)
        repo.index.add([name])
    repo.index.commit("Files")
    response = staff_client.post(
        reverse("sysadmin:gitimport"),
        {"action": "add_course", "repo_location": str(tmp_path / "not_a_course.git")},
    )
    assert response.status_code == status.HTTP_200_OK
    content = response.content.decode()
    assert "Unable to run import command." in content
    assert "course.xml" in content
    assert not CourseGitLog.objects.exists()


def test_panel_removes_log_handlers_after_unexpected_error(staff_client):
    logger = logging.getLogger("edx_sysadmin.git_import")
    handlers = list(logger.handlers)
    data = {"action": "add_course", "repo_location": "https://example.com/a.git"}
    with (
        patch("edx_sysadmin.views.git_import.add_repo", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        staff_client.post(reverse("sysadmin:gitimport"), data)
    assert logger.handlers == handlers


def test_panel_rejects_bad_location(staff_client):
    with patch("edx_sysadmin.views.git_import.add_repo") as add_repo:
        response = staff_client.post(
            reverse("sysadmin:gitimport"),
            {"action": "add_course", "repo_location": "not-a-repo"},
        )
    add_repo.assert_not_called()
    assert "The git repo location should end with" in response.content.decode()


def test_panel_ignores_other_actions(staff_client):
    with patch("edx_sysadmin.views.git_import.add_repo") as add_repo:
        response = staff_client.post(
            reverse("sysadmin:gitimport"),
            {"action": "other", "repo_location": "https://example.com/a.git"},
        )
    add_repo.assert_not_called()
    assert response.status_code == status.HTTP_200_OK
