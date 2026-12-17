"""
Tests for async_export_to_git: debounce, export lock, max wait and failures.
"""

import logging
import subprocess
import tempfile
import time
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from unittest import mock

import pytest
import requests
from cms.djangoapps.contentstore import git_export_utils
from cms.djangoapps.contentstore.git_export_utils import GitExportError
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from ol_openedx_git_auto_export.constants import EXPORT_MAX_WAIT, EXPORT_TIME_LIMIT
from ol_openedx_git_auto_export.exceptions import ContentNotFoundError
from ol_openedx_git_auto_export.models import (
    ContentGitExportLog,
    ContentGitRepository,
    ExportStatus,
)
from ol_openedx_git_auto_export.tasks import (
    async_create_github_repo,
    async_export_to_git,
)
from ol_openedx_git_auto_export.utils import (
    burst_start_cache_key,
    debounce_cache_key,
    export_library_to_git,
    export_lock_cache_key,
    pending_cache_key,
    queue_debounced_export,
)
from opaque_keys.edx.keys import CourseKey
from opaque_keys.edx.locator import LibraryLocatorV2
from xmodule.contentstore.content import StaticContent
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.tests.django_utils import ModuleStoreTestCase

from ol_openedx_git_auto_export import tasks as tasks_module
from ol_openedx_git_auto_export import utils

CONTENT_KEY = "lib:org:slug"
USER = "a-user"
GIT_URL = "git@example.com:repo.git"
BURST_SIZE = 3
EXPECTED_TASK_RUNS = 2  # the burst's task, plus the one it re-queues

CASES = [
    # A task either exports or re-queues itself, never both.
    # cached_token, call_token, should_export, case
    ("token-2", "token-1", False, "a newer signal recorded a different token"),
    ("token-1", "token-1", True, "its token is still current"),
    (None, "token-1", True, "the cache entry is missing (fail open)"),
    (
        "other-token",
        None,
        True,
        "called without a token (a message from before the token existed)",
    ),
]


def mock_export_collaborators(stack, *, index_unlocked=True):
    """Patch everything async_export_to_git needs to reach export_to_git."""
    stack.enter_context(
        mock.patch(
            "ol_openedx_git_auto_export.tasks.get_content_info",
            return_value={
                "content_type": "library",
                "content_module": mock.Mock(id=CONTENT_KEY),
                "is_library": True,
            },
        )
    )
    objects = stack.enter_context(mock.patch.object(ContentGitRepository, "objects"))
    objects.filter.return_value.first.return_value = mock.Mock(
        is_export_enabled=True, git_url=GIT_URL
    )
    stack.enter_context(
        mock.patch(
            "ol_openedx_git_auto_export.tasks.clear_stale_git_lock",
            return_value=index_unlocked,
        )
    )
    return stack.enter_context(
        mock.patch("ol_openedx_git_auto_export.tasks.export_to_git")
    )


class TestAsyncExportToGitTokenCheck(TestCase):
    """A task exports only while its token is current, and never drops an
    export because the cache entry is gone."""

    def setUp(self):
        cache.clear()

    def test_token_staleness_check(self):
        debounce_key = debounce_cache_key(CONTENT_KEY)
        pending_key = pending_cache_key(CONTENT_KEY)

        for cached_token, call_token, should_export, case in CASES:
            with self.subTest(case=case):
                cache.clear()
                cache.set(pending_key, "1", timeout=None)
                if cached_token is not None:
                    cache.set(debounce_key, cached_token, timeout=None)

                with ExitStack() as stack:
                    mock_export_to_git = mock_export_collaborators(stack)
                    mock_queue = stack.enter_context(
                        mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task")
                    )
                    async_export_to_git(CONTENT_KEY, user=USER, token=call_token)

                # Assert the export ran, not just that the check passed.
                assert mock_export_to_git.called is should_export

                if should_export:
                    mock_queue.assert_not_called()
                else:
                    # The user must be carried forward, not dropped.
                    mock_queue.assert_called_once_with(CONTENT_KEY, USER, cached_token)

                # Exporting frees the slot; handing off keeps holding it;
                # the no-token path never touches it.
                if should_export and call_token:
                    assert cache.get(pending_key) is None
                else:
                    assert cache.get(pending_key) == "1"

    def test_exports_current_state_when_the_requeue_fails_to_enqueue(self):
        """If queuing the replacement fails, export current state instead of
        leaving the newer signal with nothing, and don't strand the slot."""
        debounce_key = debounce_cache_key(CONTENT_KEY)
        pending_key = pending_cache_key(CONTENT_KEY)
        cache.set(pending_key, "1", timeout=None)
        cache.set(debounce_key, "newer-token", timeout=None)

        with (
            ExitStack() as stack,
            mock.patch(
                "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async",
                side_effect=RuntimeError("broker down"),
            ),
        ):
            mock_export_to_git = mock_export_collaborators(stack)
            async_export_to_git(CONTENT_KEY, user=USER, token="original-token")  # noqa: S106

        mock_export_to_git.assert_called_once()
        assert cache.get(pending_key) is None

    def test_failed_requeue_then_a_wait_keeps_a_burst_start(self):
        """The failed re-queue released the slot and burst start; carrying on
        as their owner without re-claiming them would leave a later wait with
        no max wait."""
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        cache.set(debounce_cache_key(CONTENT_KEY), "newer-token", timeout=None)
        cache.set(export_lock_cache_key(CONTENT_KEY), "1", timeout=None)

        with (
            ExitStack() as stack,
            mock.patch(
                "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async",
                side_effect=[RuntimeError("broker blip"), None],
            ) as mock_apply_async,
        ):
            mock_export_to_git = mock_export_collaborators(stack)
            async_export_to_git(CONTENT_KEY, user=USER, token="original-token")  # noqa: S106

        mock_export_to_git.assert_not_called()
        assert mock_apply_async.call_count == 2  # noqa: PLR2004
        assert cache.get(pending_cache_key(CONTENT_KEY)) == "1"
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) is not None

    def test_failed_requeue_leaves_a_newer_burst_alone(self):
        """A publish that claims the slot the failed re-queue freed owns it;
        the old task must neither export over it nor release its state."""
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        cache.set(debounce_cache_key(CONTENT_KEY), "newer-token", timeout=None)
        real_release = utils.release_export_slot

        def release_then_newer_publish(content_key):
            real_release(content_key)
            cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
            cache.set(burst_start_cache_key(CONTENT_KEY), 1000.0, timeout=None)

        with (
            ExitStack() as stack,
            mock.patch(
                "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async",
                side_effect=RuntimeError("broker blip"),
            ),
            mock.patch(
                "ol_openedx_git_auto_export.utils.release_export_slot",
                side_effect=release_then_newer_publish,
            ),
        ):
            mock_export_to_git = mock_export_collaborators(stack)
            async_export_to_git(CONTENT_KEY, user=USER, token="original-token")  # noqa: S106

        mock_export_to_git.assert_not_called()
        assert cache.get(pending_cache_key(CONTENT_KEY)) == "1"
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) == 1000.0  # noqa: PLR2004


class TestExportFailuresAreReported(TestCase):
    """A failed export must fail the Celery task, not log and succeed."""

    def setUp(self):
        cache.clear()

    def test_failures_propagate(self):
        for error in (GitExportError("Unable to commit changes"), RuntimeError("boom")):
            with self.subTest(error=type(error).__name__), ExitStack() as stack:
                mock_export_collaborators(stack).side_effect = error
                with pytest.raises(type(error)):
                    async_export_to_git(CONTENT_KEY, user=USER)

    def test_only_an_unchanged_export_is_not_a_failure(self):
        """export_to_git raises CANNOT_COMMIT for both cases; git's output
        is the only difference."""
        cases = [
            (b"On branch main\nnothing to commit, working tree clean\n", False),
            (b"fatal: Unable to create '.git/index.lock': File exists.\n", True),
            ("On branch main\nnothing to commit, working tree clean\n", False),
            (None, True),
        ]
        for output, should_raise in cases:
            with self.subTest(output=output), ExitStack() as stack:
                error = GitExportError(GitExportError.CANNOT_COMMIT)
                error.__cause__ = subprocess.CalledProcessError(1, "git", output)
                mock_export_collaborators(stack).side_effect = error
                if should_raise:
                    with pytest.raises(GitExportError):
                        async_export_to_git(CONTENT_KEY, user=USER)
                else:
                    async_export_to_git(CONTENT_KEY, user=USER)

    def test_content_resolution_failure_propagates(self):
        with (
            mock.patch(
                "ol_openedx_git_auto_export.tasks.get_content_info",
                side_effect=RuntimeError("modulestore down"),
            ),
            pytest.raises(RuntimeError, match="modulestore down"),
        ):
            async_export_to_git(CONTENT_KEY, user=USER)

    def test_missing_content_is_not_a_failure(self):
        with mock.patch(
            "ol_openedx_git_auto_export.tasks.get_content_info",
            side_effect=ContentNotFoundError("gone"),
        ):
            async_export_to_git(CONTENT_KEY, user=USER)


class TestMaxWait(TestCase):
    """A burst that keeps postponing its export is exported anyway."""

    def setUp(self):
        cache.clear()

    def test_stale_task_exports_once_the_burst_waited_too_long(self):
        cases = [
            # burst age, should_export
            (EXPORT_MAX_WAIT + 1, True),
            (EXPORT_MAX_WAIT - 60, False),
        ]
        for age, should_export in cases:
            with self.subTest(age=age), ExitStack() as stack:
                cache.clear()
                cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
                cache.set(debounce_cache_key(CONTENT_KEY), "newer", timeout=None)
                cache.set(
                    burst_start_cache_key(CONTENT_KEY), time.time() - age, timeout=None
                )
                mock_export_to_git = mock_export_collaborators(stack)
                mock_queue = stack.enter_context(
                    mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task")
                )
                async_export_to_git(CONTENT_KEY, user=USER, token="older")  # noqa: S106

                assert mock_export_to_git.called is should_export
                assert mock_queue.called is not should_export
                if should_export:
                    # The burst is over: the next signal starts a new one.
                    assert cache.get(pending_cache_key(CONTENT_KEY)) is None
                    assert cache.get(burst_start_cache_key(CONTENT_KEY)) is None


class TestLeftoverChain(TestCase):
    """A backlog past the pending TTL can leave two task chains for one key."""

    def setUp(self):
        cache.clear()

    def test_chain_outliving_another_chains_export_keeps_a_deadline(self):
        # The other chain just exported: slot and burst start are both gone,
        # and a later publish moved the token on.
        cache.set(debounce_cache_key(CONTENT_KEY), "newer", timeout=None)
        with mock.patch(
            "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async"
        ) as mock_apply_async:
            async_export_to_git(CONTENT_KEY, user=USER, token="older")  # noqa: S106

        mock_apply_async.assert_called_once()
        assert cache.get(pending_cache_key(CONTENT_KEY)) == "1"
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) is not None


class TestExportLock(TestCase):
    """Two exports of one content item must not share its clone directory."""

    def setUp(self):
        cache.clear()

    def test_the_lock_follows_the_limit_celery_enforces(self):
        """Celery kills the export at the limit sent with the message, not the
        worker's own default, so a worker still on an older default must lock
        for the sent limit. A message without one gets the task default."""
        for sent, enforced in ((1800, 1800), (None, EXPORT_TIME_LIMIT)):
            with self.subTest(sent=sent), ExitStack() as stack:
                mock_export_collaborators(stack)
                acquire = stack.enter_context(
                    mock.patch(
                        "ol_openedx_git_auto_export.tasks.acquire_export_lock",
                        return_value=True,
                    )
                )
                timelimit = (sent, None) if sent else None
                async_export_to_git.push_request(timelimit=timelimit)
                try:
                    async_export_to_git(CONTENT_KEY, user=USER)
                finally:
                    async_export_to_git.pop_request()

                acquire.assert_called_once_with(CONTENT_KEY, enforced)

    def test_export_holds_the_lock_and_releases_it(self):
        lock_key = export_lock_cache_key(CONTENT_KEY)
        for error in (None, GitExportError("Unable to push changes")):
            with self.subTest(error=error), ExitStack() as stack:
                held = []
                mock_export = mock_export_collaborators(stack)

                def export(*_args, error=error, held=held, **_kwargs):
                    held.append(cache.get(lock_key))
                    if error:
                        raise error

                mock_export.side_effect = export
                if error:
                    with pytest.raises(GitExportError):
                        async_export_to_git(CONTENT_KEY, user=USER)
                else:
                    async_export_to_git(CONTENT_KEY, user=USER)

                assert held == ["1"]
                assert cache.get(lock_key) is None

    def test_held_lock_waits_keeping_the_slot_and_the_burst_start(self):
        """Waiting must neither free the slot nor end the burst: a wait that
        restarted the burst would also restart its max wait."""
        lock_key = export_lock_cache_key(CONTENT_KEY)
        cache.set(lock_key, "1", timeout=None)
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        cache.set(debounce_cache_key(CONTENT_KEY), "current", timeout=None)
        cache.set(burst_start_cache_key(CONTENT_KEY), 1000.0, timeout=None)

        with ExitStack() as stack:
            mock_export_to_git = mock_export_collaborators(stack)
            mock_queue = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task")
            )
            async_export_to_git(CONTENT_KEY, user=USER, token="current")  # noqa: S106

        mock_export_to_git.assert_not_called()
        mock_queue.assert_called_once_with(CONTENT_KEY, USER, "current")
        assert cache.get(lock_key) == "1"
        assert cache.get(pending_cache_key(CONTENT_KEY)) == "1"
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) == 1000.0  # noqa: PLR2004

    def test_without_a_token_a_wait_queues_a_debounced_follow_up(self):
        for trigger in ("held export lock", "young index.lock"):
            with self.subTest(trigger=trigger), ExitStack() as stack:
                cache.clear()
                if trigger == "held export lock":
                    cache.set(export_lock_cache_key(CONTENT_KEY), "1", timeout=None)
                mock_export_to_git = mock_export_collaborators(
                    stack, index_unlocked=trigger != "young index.lock"
                )
                mock_follow_up = stack.enter_context(
                    mock.patch(
                        "ol_openedx_git_auto_export.tasks.queue_debounced_export"
                    )
                )
                async_export_to_git(CONTENT_KEY, user=USER)

                mock_export_to_git.assert_not_called()
                key, resolve_user = mock_follow_up.call_args.args
                assert key == CONTENT_KEY
                assert resolve_user() == USER

    def test_publish_during_the_export_keeps_its_burst_start(self):
        """A burst that begins while this export runs must keep its start,
        or nothing bounds how long it can postpone its own export."""
        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.utils.get_or_create_git_export_repo_dir"
                )
            )
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async"
                )
            )
            mock_export.side_effect = lambda *_a, **_k: queue_debounced_export(
                CONTENT_KEY, lambda: None
            )
            async_export_to_git(CONTENT_KEY, user=USER, token="current")  # noqa: S106

        started = cache.get(burst_start_cache_key(CONTENT_KEY))
        assert started is not None
        assert time.time() - started < 5  # noqa: PLR2004

    def test_young_index_lock_waits_keeping_an_overdue_burst(self):
        """A killed export can leave an index.lock too young to remove. The
        task must wait for it without ending the burst: a forced, overdue
        export that restarted its burst could be postponed another max wait."""
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        cache.set(debounce_cache_key(CONTENT_KEY), "newer", timeout=None)
        overdue = time.time() - EXPORT_MAX_WAIT - 1
        cache.set(burst_start_cache_key(CONTENT_KEY), overdue, timeout=None)

        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack, index_unlocked=False)
            mock_queue = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task")
            )
            async_export_to_git(CONTENT_KEY, user=USER, token="older")  # noqa: S106

        mock_export.assert_not_called()
        mock_queue.assert_called_once_with(CONTENT_KEY, USER, "newer")
        assert cache.get(pending_cache_key(CONTENT_KEY)) == "1"
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) == overdue
        assert cache.get(export_lock_cache_key(CONTENT_KEY)) is None

    def test_failed_wait_frees_the_slot_and_the_lock(self):
        """With the broker down the wait can't be queued: the task must fail,
        and leave nothing behind that would swallow the next publish."""
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        cache.set(burst_start_cache_key(CONTENT_KEY), 1000.0, timeout=None)
        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack, index_unlocked=False)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async",
                    side_effect=RuntimeError("broker down"),
                )
            )
            with pytest.raises(RuntimeError, match="broker down"):
                async_export_to_git(CONTENT_KEY, user=USER, token="current")  # noqa: S106

        mock_export.assert_not_called()
        assert cache.get(pending_cache_key(CONTENT_KEY)) is None
        assert cache.get(burst_start_cache_key(CONTENT_KEY)) is None
        assert cache.get(export_lock_cache_key(CONTENT_KEY)) is None

    def test_failed_index_check_frees_the_slot(self):
        """The index.lock check runs while the task still holds the slot; if
        it raised with the slot held, the next publishes would see an export
        queued that never runs."""
        cache.set(pending_cache_key(CONTENT_KEY), "1", timeout=None)
        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.clear_stale_git_lock",
                    side_effect=PermissionError("shared volume"),
                )
            )
            with pytest.raises(PermissionError):
                async_export_to_git(CONTENT_KEY, user=USER, token="current")  # noqa: S106

        mock_export.assert_not_called()
        assert cache.get(pending_cache_key(CONTENT_KEY)) is None
        assert cache.get(export_lock_cache_key(CONTENT_KEY)) is None
        assert list(ContentGitExportLog.objects.values_list("status", flat=True)) == [
            ExportStatus.FAILED
        ]

    def test_cache_outage_exports_without_releasing_anothers_lock(self):
        """With the cache down the export goes ahead unowned; if the cache
        recovers meanwhile, the lock it finds belongs to someone else."""
        lock_key = export_lock_cache_key(CONTENT_KEY)
        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.utils.cache.add",
                    side_effect=RuntimeError("cache down"),
                )
            )
            mock_export.side_effect = lambda *_a, **_k: cache.set(
                lock_key, "other-export", timeout=None
            )
            async_export_to_git(CONTENT_KEY, user=USER)

        mock_export.assert_called_once()
        assert cache.get(lock_key) == "other-export"


class TestIndexLockCheck(TestCase):
    """The index.lock check against a real repository row and clone dir."""

    def setUp(self):
        cache.clear()

    def test_young_index_lock_in_the_registered_clone_waits(self):
        ContentGitRepository.objects.create(
            content_key=LibraryLocatorV2.from_string(CONTENT_KEY),
            git_url="git@example.com:org/repo.git",
        )
        with tempfile.TemporaryDirectory() as export_dir, ExitStack() as stack:
            index_lock = Path(export_dir) / "repo" / ".git" / "index.lock"
            index_lock.parent.mkdir(parents=True)
            index_lock.touch()
            stack.enter_context(override_settings(GIT_REPO_EXPORT_DIR=export_dir))
            mock_export = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.export_to_git")
            )
            stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.get_content_info")
            )
            mock_queue = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task")
            )
            async_export_to_git(CONTENT_KEY, user=USER, token="current")  # noqa: S106

            assert index_lock.exists()
        mock_export.assert_not_called()
        mock_queue.assert_called_once()

    def test_one_repository_lookup_serves_the_check_and_the_export(self):
        ContentGitRepository.objects.create(
            content_key=LibraryLocatorV2.from_string(CONTENT_KEY),
            git_url="git@example.com:org/repo.git",
        )
        with tempfile.TemporaryDirectory() as export_dir, ExitStack() as stack:
            stack.enter_context(override_settings(GIT_REPO_EXPORT_DIR=export_dir))
            mock_export = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.export_to_git")
            )
            stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.get_content_info")
            )
            with CaptureQueriesContext(connection) as queries:
                async_export_to_git(CONTENT_KEY, user=USER)

        repo_table = "ol_openedx_git_auto_export_contentgitrepository"
        lookups = [q for q in queries if f'FROM "{repo_table}"' in q["sql"]]
        assert len(lookups) == 1
        assert mock_export.call_args.args[1] == "git@example.com:org/repo.git"

    def test_unregistered_content_skips_the_check(self):
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.get_content_info",
                    return_value={
                        "content_type": "library",
                        "content_module": mock.Mock(id=CONTENT_KEY),
                        "is_library": True,
                    },
                )
            )
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.is_auto_repo_creation_enabled",
                    return_value=False,
                )
            )
            mock_check = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.clear_stale_git_lock")
            )
            mock_export = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.export_to_git")
            )
            async_export_to_git(CONTENT_KEY, user=USER)

        mock_check.assert_not_called()
        mock_export.assert_not_called()


class TestMissingRepositoryHandling(TestCase):
    """A content key with no registered repository must not crash the task."""

    def setUp(self):
        cache.clear()

    def test_repo_creation_check_failure_does_not_crash_the_task(self):
        """Nothing else catches ImproperlyConfigured from missing GitHub
        settings, so the inner guard has to."""
        with ExitStack() as stack:
            mock_export_to_git = mock_export_collaborators(stack)
            objects = stack.enter_context(
                mock.patch.object(ContentGitRepository, "objects")
            )
            objects.filter.return_value.first.return_value = None
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.is_auto_repo_creation_enabled",
                    side_effect=ImproperlyConfigured("no GITHUB_ACCESS_TOKEN"),
                )
            )
            mock_create = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.async_create_github_repo")
            )

            async_export_to_git(CONTENT_KEY)

        mock_export_to_git.assert_not_called()
        mock_create.delay.assert_not_called()


@override_settings(
    GITHUB_ORG_API_URL="https://api.github.com/orgs/test-org",
    GITHUB_ACCESS_TOKEN="test-token",  # noqa: S106
    CMS_BASE="studio.example.com",
    GIT_AUTO_EXPORT_AUTHORING_URL_PREFIX="/authoring",
)
class TestRepoCreationExportIsDebounced(TestCase):
    """The post-creation export must go through the debounce. Inline, the
    plugin's only serialization point couldn't see it, so it could run
    concurrently with a burst's export on the same clone directory."""

    def setUp(self):
        cache.clear()

    def test_created_repo_queues_a_debounced_export(self):
        library_key = LibraryLocatorV2.from_string(CONTENT_KEY)

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.get_content_info",
                    return_value={
                        "content_type": "library",
                        "content_module": mock.Mock(title="A Library"),
                        "is_v2_library": True,
                        "is_library": True,
                    },
                )
            )
            objects = stack.enter_context(
                mock.patch.object(ContentGitRepository, "objects")
            )
            objects.filter.return_value.exists.return_value = False
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.requests.post",
                    return_value=mock.Mock(
                        status_code=201,
                        json=lambda: {"ssh_url": "git@example.com:repo.git"},
                    ),
                )
            )
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.utils.get_or_create_git_export_repo_dir"
                )
            )
            mock_export_to_git = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.export_to_git")
            )
            mock_apply_async = stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async"
                )
            )

            # on_commit hooks never fire inside TestCase's rolled-back
            # transaction without this.
            with self.captureOnCommitCallbacks(execute=True):
                async_create_github_repo(str(library_key), export_content=True)

        # A token is what lets this and the burst's task collapse into one.
        mock_export_to_git.assert_not_called()
        mock_apply_async.assert_called_once()
        assert mock_apply_async.call_args.kwargs["kwargs"]["token"]
        assert mock_apply_async.call_args.kwargs["args"] == [str(library_key), None]
        assert cache.get(pending_cache_key(library_key)) is not None


class TestDebounceEndToEnd(TestCase):
    """A burst must cost far fewer tasks than signals and produce one export."""

    def setUp(self):
        cache.clear()

    def test_burst_collapses_to_one_real_export(self):
        library_key = LibraryLocatorV2.from_string(CONTENT_KEY)

        with (
            mock.patch(
                "ol_openedx_git_auto_export.utils.is_auto_export_enabled",
                return_value=True,
            ),
            mock.patch(
                "ol_openedx_git_auto_export.utils.get_or_create_git_export_repo_dir"
            ),
            mock.patch(
                "ol_openedx_git_auto_export.utils.get_library",
                return_value=mock.Mock(published_by=USER),
            ),
            mock.patch(
                "ol_openedx_git_auto_export.tasks.async_export_to_git.apply_async"
            ) as mock_apply_async,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                for _ in range(BURST_SIZE):
                    export_library_to_git(library_key)

            assert mock_apply_async.call_count == 1

            with ExitStack() as stack:
                mock_export_to_git = mock_export_collaborators(stack)

                # Iteration picks up whatever a stale task re-queues.
                for call in mock_apply_async.call_args_list:
                    async_export_to_git(*call.kwargs["args"], **call.kwargs["kwargs"])

                assert mock_apply_async.call_count == EXPECTED_TASK_RUNS
                mock_export_to_git.assert_called_once()
                assert mock_export_to_git.call_args.kwargs["user"] == USER


def git_error(output):
    """A GitExportError carrying git's output, as export_to_git raises it."""
    error = GitExportError(GitExportError.CANNOT_COMMIT)
    error.__cause__ = subprocess.CalledProcessError(1, "git", output)
    return error


class TestExportResultIsRecorded(TestCase):
    """Each finished export run leaves exactly one ContentGitExportLog row."""

    def setUp(self):
        cache.clear()

    def run_export(self, *, export_effect=None, repo="enabled", content_effect=None):
        """Run one export; return the rows it wrote and what it raised."""
        ContentGitExportLog.objects.all().delete()
        raised = None
        with ExitStack() as stack:
            mock_export_collaborators(stack).side_effect = export_effect
            if repo != "enabled":
                objects = stack.enter_context(
                    mock.patch.object(ContentGitRepository, "objects")
                )
                objects.filter.return_value.first.return_value = (
                    None
                    if repo is None
                    else mock.Mock(is_export_enabled=False, git_url=GIT_URL)
                )
                stack.enter_context(
                    mock.patch(
                        "ol_openedx_git_auto_export.tasks.is_auto_repo_creation_enabled",
                        return_value=False,
                    )
                )
            if content_effect:
                stack.enter_context(
                    mock.patch(
                        "ol_openedx_git_auto_export.tasks.get_content_info",
                        side_effect=content_effect,
                    )
                )
            try:
                async_export_to_git(CONTENT_KEY, user=USER)
            except Exception as exc:  # noqa: BLE001
                raised = exc
        return list(ContentGitExportLog.objects.all()), raised

    def test_one_row_per_outcome(self):
        cases = [
            ({}, ExportStatus.SUCCESS, None),
            (
                {"export_effect": git_error(b"nothing to commit, working tree clean")},
                ExportStatus.NO_CHANGES,
                None,
            ),
            (
                {"export_effect": RuntimeError("boom")},
                ExportStatus.FAILED,
                RuntimeError,
            ),
            ({"repo": "disabled"}, ExportStatus.SKIPPED_DISABLED, None),
            ({"repo": None}, ExportStatus.NO_REPO, None),
            (
                {"content_effect": ContentNotFoundError("gone")},
                ExportStatus.NOT_FOUND,
                None,
            ),
            (
                {"content_effect": RuntimeError("modulestore down")},
                ExportStatus.FAILED,
                RuntimeError,
            ),
        ]
        for kwargs, expected_status, expected_error in cases:
            with self.subTest(status=expected_status, **kwargs):
                rows, raised = self.run_export(**kwargs)
                assert [row.status for row in rows] == [expected_status]
                assert rows[0].user == USER
                assert str(rows[0].content_key) == CONTENT_KEY
                assert type(raised) is (expected_error or type(None))
                # The URL is stored from the start whenever a repo is registered.
                registered = kwargs.get("repo", "") is not None
                assert rows[0].git_url == (GIT_URL if registered else "")

    def test_git_output_is_stored_and_the_error_still_raised(self):
        output = b"remote: error: GH001: Large files detected.\n"
        rows, raised = self.run_export(export_effect=git_error(output))

        assert isinstance(raised, GitExportError)
        assert [row.status for row in rows] == [ExportStatus.FAILED]
        assert rows[0].git_output == output.decode()
        assert rows[0].git_url == GIT_URL
        message = rows[0].error_message
        assert message.startswith(f"{raised}\n\n")
        # The chain keeps the failing git command.
        assert "CalledProcessError" in message
        assert message.rstrip().endswith(f"GitExportError: {raised}")

    def test_credentials_in_an_https_url_are_not_stored(self):
        # An "@" in the password: urlparse, and so export_to_git, accept it.
        url = "https://u:p@s3cret@git.example/r.git"  # pragma: allowlist secret
        error = GitExportError(GitExportError.CANNOT_PULL)
        error.__cause__ = subprocess.CalledProcessError(
            128, ["git", "clone", url], f"fatal: unable to access '{url}/'".encode()
        )

        def export(*args, **kwargs):  # noqa: ARG001
            # What a run killed here would leave.
            assert "s3cret" not in ContentGitExportLog.objects.get().git_url
            tasks_module.LOGGER.error("Failed to pull %s", url)
            raise error

        with mock.patch(f"{__name__}.GIT_URL", url):
            rows, raised = self.run_export(export_effect=export)

        assert raised is error
        row = rows[0]
        for text in (row.git_url, row.error_message, row.git_output, row.log):
            assert "s3cret" not in text
        assert row.git_url == "https://***@git.example/r.git"
        assert "'clone', 'https://***@git.example" in row.error_message
        assert "https://***@git.example" in row.git_output
        assert "Failed to pull https://***@git.example" in row.log

    def test_failures_store_the_traceback(self):
        """The row carries what LOGGER.exception logs, without the logs."""
        for kwargs in (
            {"content_effect": RuntimeError("modulestore down")},
            {"export_effect": RuntimeError("disk full")},
        ):
            with self.subTest(**kwargs):
                ContentGitExportLog.objects.all().delete()
                rows, raised = self.run_export(**kwargs)
                message = rows[0].error_message
                assert message.startswith(f"{raised!r}\n\nTraceback")
                assert message.rstrip().endswith(f"RuntimeError: {raised}")

    def test_no_repo_says_whether_creation_was_queued(self):
        rows, _ = self.run_export(repo=None)
        assert rows[0].error_message == "Auto-creation is disabled."

    def test_long_git_output_keeps_its_tail(self):
        """git prints its actual error last."""
        output = b"x" * 30000 + b"fatal: the real error"
        rows, _ = self.run_export(export_effect=git_error(output))
        assert rows[0].git_output.endswith("fatal: the real error")
        assert len(rows[0].git_output) < len(output)

    def test_a_run_holding_the_lock_closes_its_contents_dead_runs(self):
        # None: the cache is down, so there's no lock and another run may be live.
        for owned in (True, None):
            with self.subTest(owned=owned):
                ContentGitExportLog.objects.all().delete()
                dead = ContentGitExportLog.objects.create(
                    content_key=CONTENT_KEY, status=ExportStatus.IN_PROGRESS
                )
                other = ContentGitExportLog.objects.create(
                    content_key="lib:org:other", status=ExportStatus.IN_PROGRESS
                )
                with ExitStack() as stack:
                    mock_export_collaborators(stack)
                    stack.enter_context(
                        mock.patch(
                            "ol_openedx_git_auto_export.tasks.acquire_export_lock",
                            return_value=owned,
                        )
                    )
                    async_export_to_git(CONTENT_KEY, user=USER)

                dead.refresh_from_db()
                other.refresh_from_db()
                if owned:
                    assert dead.status == ExportStatus.FAILED
                    assert "stopped mid-run" in dead.error_message
                else:
                    assert dead.status == ExportStatus.IN_PROGRESS
                assert other.status == ExportStatus.IN_PROGRESS
                # The run's own row still gets its result.
                assert ContentGitExportLog.objects.filter(
                    content_key=CONTENT_KEY, status=ExportStatus.SUCCESS
                ).exists()

    def test_failing_to_close_dead_runs_does_not_fail_the_export(self):
        with mock.patch.object(
            utils, "ContentGitExportLog", wraps=ContentGitExportLog
        ) as model:
            model.objects.filter.side_effect = [DatabaseError("db")]
            utils.close_dead_runs(CONTENT_KEY)

    def test_a_failed_write_does_not_change_the_outcome(self):
        with mock.patch.object(
            ContentGitExportLog.objects, "create", side_effect=DatabaseError("db")
        ):
            _, raised = self.run_export()
            assert raised is None
            _, raised = self.run_export(export_effect=git_error(b"push rejected"))
            assert isinstance(raised, GitExportError)

    def make_row(self, key, age_days):
        row = ContentGitExportLog.objects.create(
            content_key=key, status=ExportStatus.SUCCESS
        )
        ContentGitExportLog.objects.filter(pk=row.pk).update(
            created=timezone.now() - timedelta(days=age_days)
        )
        return row.pk

    def tracked_success(self):
        with utils.track_export(CONTENT_KEY, USER):
            utils.record_export_result(CONTENT_KEY, ExportStatus.SUCCESS)

    def test_a_result_deletes_old_rows_except_each_contents_newest(self):
        idle_key = "lib:org:idle"
        for write in (
            lambda: utils.record_export_result(CONTENT_KEY, ExportStatus.SUCCESS),
            self.tracked_success,
        ):
            with self.subTest(write=write):
                ContentGitExportLog.objects.all().delete()
                old = self.make_row(CONTENT_KEY, 31)
                recent = self.make_row(CONTENT_KEY, 29)
                # Content never exported again: old rows go, its newest stays.
                idle_old = self.make_row(idle_key, 365)
                idle_newest = self.make_row(idle_key, 200)
                write()
                pks = set(ContentGitExportLog.objects.values_list("pk", flat=True))
                assert not {old, idle_old} & pks
                assert {recent, idle_newest} <= pks
                assert ContentGitExportLog.objects.filter(
                    content_key=CONTENT_KEY, pk__gt=idle_newest
                ).exists()

    def test_a_killed_run_keeps_the_previous_result(self):
        last = self.make_row(CONTENT_KEY, 40)
        # A killed run of this content, then another content's result.
        ContentGitExportLog.objects.create(
            content_key=CONTENT_KEY, status=ExportStatus.IN_PROGRESS
        )
        utils.record_export_result("lib:org:other", ExportStatus.SUCCESS)
        assert ContentGitExportLog.objects.filter(pk=last).exists()
        # Its next result replaces it.
        utils.record_export_result(CONTENT_KEY, ExportStatus.SUCCESS)
        assert not ContentGitExportLog.objects.filter(pk=last).exists()

    def test_repeatedly_killed_runs_dont_pile_up(self):
        def killed_run(age_days):
            pk = self.make_row(CONTENT_KEY, age_days)
            ContentGitExportLog.objects.filter(pk=pk).update(
                status=ExportStatus.IN_PROGRESS
            )
            return pk

        last_result = self.make_row(CONTENT_KEY, 60)
        killed_run(50)
        killed_run(40)
        newest = killed_run(35)
        utils.record_export_result("lib:org:other", ExportStatus.SUCCESS)
        pks = set(
            ContentGitExportLog.objects.filter(content_key=CONTENT_KEY).values_list(
                "pk", flat=True
            )
        )
        # The two older killed runs are gone.
        assert pks == {last_result, newest}

    def test_a_failed_cleanup_still_records_the_run(self):
        old = self.make_row(CONTENT_KEY, 31)
        with mock.patch(
            "django.db.models.query.QuerySet.delete", side_effect=DatabaseError("db")
        ):
            self.tracked_success()
        # One row, tracked to its result: the failure didn't drop the run.
        new = ContentGitExportLog.objects.exclude(pk=old).get()
        assert new.status == ExportStatus.SUCCESS

    def test_superseded_and_waiting_runs_write_no_row(self):
        cache.set(debounce_cache_key(CONTENT_KEY), "token-2")
        with mock.patch("ol_openedx_git_auto_export.tasks.queue_export_task"):
            async_export_to_git(CONTENT_KEY, user=USER, token="token-1")  # noqa: S106
        with (
            mock.patch(
                "ol_openedx_git_auto_export.tasks.acquire_export_lock",
                return_value=False,
            ),
            mock.patch("ol_openedx_git_auto_export.tasks.queue_debounced_export"),
        ):
            async_export_to_git(CONTENT_KEY, user=USER)

        assert not ContentGitExportLog.objects.exists()

    def test_a_wait_that_cannot_re_queue_is_a_failure(self):
        with (
            mock.patch(
                "ol_openedx_git_auto_export.tasks.acquire_export_lock",
                return_value=False,
            ),
            mock.patch(
                "ol_openedx_git_auto_export.tasks.queue_debounced_export",
                side_effect=RuntimeError("broker down"),
            ),
            pytest.raises(RuntimeError),
        ):
            async_export_to_git(CONTENT_KEY, user=USER)

        row = ContentGitExportLog.objects.get()
        assert row.status == ExportStatus.FAILED
        assert "Traceback" in row.error_message

    def test_celery_task_id_is_stored(self):
        with ExitStack() as stack:
            mock_export_collaborators(stack)
            result = async_export_to_git.apply(args=[CONTENT_KEY, USER])

        assert ContentGitExportLog.objects.get().celery_task_id == result.id

    def test_the_row_is_in_progress_while_the_export_runs(self):
        seen = []

        def export(*args, **kwargs):  # noqa: ARG001
            git_export_utils.log.info("an upstream line")
            seen.append(
                ContentGitExportLog.objects.values_list("status", flat=True).get()
            )

        rows, _ = self.run_export(export_effect=export)

        assert seen == [ExportStatus.IN_PROGRESS]
        assert [row.status for row in rows] == [ExportStatus.SUCCESS]
        assert "INFO Starting async library content export" in rows[0].log
        assert "INFO an upstream line" in rows[0].log

    def row_after(self, step):
        """Run an export that takes upstream `step`; return its row mid-run."""
        seen = {}

        def export(*args, **kwargs):  # noqa: ARG001
            # Looked up when called, as export_to_git does: the wrapped one.
            # cwd by keyword: the wrapper must pass kwargs on.
            returned = getattr(git_export_utils, step)(
                ["git", "push", "-q", "origin", "x"], cwd="."
            )
            seen.update(
                ContentGitExportLog.objects.values("status", "log", "git_url").get()
            )
            seen["returned"] = returned

        self.run_export(export_effect=export)
        return seen

    def test_a_killed_run_shows_the_step_it_was_in(self):
        """What a killed run leaves behind: in_progress, last line its step."""
        for step in (
            "cmd_log",
            "export_course_to_xml",
            "export_library_to_xml",
            "extract_library_v2_zip_to_dir",
        ):
            last_line = (
                "INFO Running git push"
                if step == "cmd_log"
                else "INFO Exporting the content"
            )
            with ExitStack() as stack:
                stack.enter_context(self.subTest(step))
                stack.enter_context(
                    mock.patch.object(
                        git_export_utils.subprocess,
                        "check_output",
                        return_value=b"main\n",
                    )
                )
                if step != "cmd_log":
                    # create: Ulmo and Verawood lack the library steps.
                    stack.enter_context(
                        mock.patch.object(
                            git_export_utils, step, create=True, return_value=b"main\n"
                        )
                    )
                row = self.row_after(step)

                assert row["status"] == ExportStatus.IN_PROGRESS
                assert row["log"].splitlines()[-1].endswith(last_line)
                # A killed run's row still names where it was exporting to.
                assert row["git_url"] == GIT_URL
                # export_to_git reads the branch from cmd_log's output.
                assert row["returned"] == b"main\n"

    def test_upstream_functions_are_put_back_after_the_run(self):
        names = [
            name
            for name in tasks_module._EXPORT_STEPS  # noqa: SLF001
            if hasattr(git_export_utils, name)
        ]
        before = [getattr(git_export_utils, name) for name in names]
        self.run_export()
        self.run_export(export_effect=git_error(b"push rejected"))
        assert [getattr(git_export_utils, name) for name in names] == before

    def test_a_release_without_some_steps_still_exports(self):
        """Ulmo and Verawood have no library export functions upstream."""
        with mock.patch.dict(
            tasks_module._EXPORT_STEPS,  # noqa: SLF001
            {"not_in_this_release": lambda *_: "never"},
        ):
            rows, raised = self.run_export()
        assert raised is None
        assert [row.status for row in rows] == [ExportStatus.SUCCESS]

    def test_logging_is_put_back_after_the_run(self):
        """A worker at WARNING stays there, and at DEBUG keeps DEBUG out of rows."""
        loggers = (tasks_module.LOGGER, utils.log, git_export_utils.log)
        handlers = [list(logger.handlers) for logger in loggers]
        for logger in loggers:
            self.addCleanup(logger.setLevel, logger.level)
        for level in (logging.WARNING, logging.DEBUG):
            with self.subTest(level=level):
                for logger in loggers:
                    logger.setLevel(level)

                rows, _ = self.run_export(
                    export_effect=lambda *_a, **_kw: git_export_utils.log.debug(
                        "Command output was: secret"
                    )
                )
                self.run_export(export_effect=git_error(b"push rejected"))

                assert "secret" not in rows[0].log
                assert [logger.level for logger in loggers] == [level] * 3
                assert [list(logger.handlers) for logger in loggers] == handlers

    def test_a_failed_log_write_does_not_fail_the_export(self):
        with mock.patch.object(utils, "Concat", side_effect=DatabaseError("db")):
            rows, raised = self.run_export()
        assert raised is None
        assert [row.status for row in rows] == [ExportStatus.SUCCESS]

    def test_each_log_line_marks_activity(self):
        later = timezone.now() + timedelta(minutes=5)
        with utils.track_export(CONTENT_KEY, USER):
            with mock.patch.object(utils.timezone, "now", return_value=later):
                utils.log.info("still going")
            assert ContentGitExportLog.objects.get().modified == later
            utils.record_export_result(CONTENT_KEY, ExportStatus.SUCCESS)

    def test_a_run_that_records_nothing_is_closed_as_failed(self):
        with utils.track_export(CONTENT_KEY, USER):
            pass
        row = ContentGitExportLog.objects.get()
        assert row.status == ExportStatus.FAILED
        assert "No result was recorded" in row.error_message

    def test_a_base_exception_is_recorded_with_its_traceback(self):
        """SystemExit and the like skip the export's own except blocks."""
        with pytest.raises(SystemExit), utils.track_export(CONTENT_KEY, USER):
            raise SystemExit(3)
        row = ContentGitExportLog.objects.get()
        assert row.status == ExportStatus.FAILED
        assert row.error_message.rstrip().endswith("SystemExit: 3")

    def test_a_nested_task_writes_its_own_row(self):
        """An eager repo creation inside an export must not take its row."""
        with utils.track_export(CONTENT_KEY, USER):
            with mock.patch.object(utils, "_task_id", return_value="nested"):
                utils.record_export_result(
                    CONTENT_KEY, ExportStatus.REPO_CREATION_FAILED
                )
            utils.record_export_result(CONTENT_KEY, ExportStatus.NO_REPO)

        export_row, nested_row = ContentGitExportLog.objects.order_by("pk")
        assert export_row.status == ExportStatus.NO_REPO
        assert (nested_row.status, nested_row.celery_task_id) == (
            ExportStatus.REPO_CREATION_FAILED,
            "nested",
        )


@override_settings(
    GITHUB_ORG_API_URL="https://api.github.com/orgs/test-org",
    GITHUB_ACCESS_TOKEN="test-token",  # noqa: S106
    CMS_BASE="studio.example.com",
    GIT_AUTO_EXPORT_AUTHORING_URL_PREFIX="/authoring",
)
class TestRepoCreationResultIsRecorded(TestCase):
    """A repository creation that gives up leaves one repo_creation_failed row."""

    def create_repo(self, post):
        """Run the task eagerly, retries included; return the statuses."""
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.get_content_info",
                    return_value={
                        "content_type": "library",
                        "content_module": mock.Mock(title="A Library"),
                        "is_v2_library": True,
                        "is_library": True,
                    },
                )
            )
            objects = stack.enter_context(
                mock.patch.object(ContentGitRepository, "objects")
            )
            objects.filter.return_value.exists.return_value = False
            stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.requests.post", post)
            )
            async_create_github_repo.apply(args=[CONTENT_KEY])
        return list(ContentGitExportLog.objects.values_list("status", flat=True))

    def test_only_the_last_attempt_is_recorded(self):
        failures = [
            mock.Mock(
                return_value=mock.Mock(status_code=422, json=lambda: {"message": "x"})
            ),
            mock.Mock(side_effect=requests.exceptions.ConnectionError("down")),
            mock.Mock(return_value=mock.Mock(status_code=201, json=dict)),
            mock.Mock(
                return_value=mock.Mock(
                    status_code=201,
                    json=mock.Mock(
                        side_effect=requests.exceptions.JSONDecodeError("x", "", 0)
                    ),
                )
            ),
        ]
        for post in failures:
            with self.subTest(post=post):
                ContentGitExportLog.objects.all().delete()
                assert self.create_repo(post) == [ExportStatus.REPO_CREATION_FAILED]

    def test_a_non_json_error_page_keeps_its_http_status(self):
        post = mock.Mock(
            return_value=mock.Mock(
                status_code=502,
                json=mock.Mock(
                    side_effect=requests.exceptions.JSONDecodeError("x", "", 0)
                ),
                text="<html>Bad Gateway</html>",
            )
        )
        self.create_repo(post)

        message = ContentGitExportLog.objects.get().error_message
        assert "HTTP 502" in message
        assert "Bad Gateway" in message

    def test_missing_content_is_recorded_as_not_found(self):
        with mock.patch(
            "ol_openedx_git_auto_export.tasks.get_content_info",
            side_effect=ContentNotFoundError("gone"),
        ):
            async_create_github_repo(CONTENT_KEY)

        assert list(ContentGitExportLog.objects.values_list("status", flat=True)) == [
            ExportStatus.NOT_FOUND
        ]


class TestOversizedAssetsSkipTheExport(TestCase):
    """Content with a file over GitHub's limit is skipped before any git work."""

    def setUp(self):
        cache.clear()

    def test_oversized_assets_skip_the_export(self):
        with ExitStack() as stack:
            mock_export = mock_export_collaborators(stack)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.get_oversized_assets",
                    return_value=[("data.tar.gz", 200 * 2**20)],
                )
            )
            async_export_to_git(CONTENT_KEY, user=USER)

        mock_export.assert_not_called()
        row = ContentGitExportLog.objects.get()
        assert row.status == ExportStatus.SKIPPED_LARGE_FILES
        assert "data.tar.gz (200.0 MB)" in row.error_message

    @override_settings(GIT_AUTO_EXPORT_MAX_FILE_SIZE=str(100 * 2**20))
    def test_a_quoted_limit_still_skips(self):
        """A quoted YAML value reaches the message formatting as a str."""
        with ExitStack() as stack:
            mock_export_collaborators(stack)
            stack.enter_context(
                mock.patch(
                    "ol_openedx_git_auto_export.tasks.get_oversized_assets",
                    return_value=[("data.tar.gz", 200 * 2**20)],
                )
            )
            async_export_to_git(CONTENT_KEY, user=USER)

        row = ContentGitExportLog.objects.get()
        assert row.status == ExportStatus.SKIPPED_LARGE_FILES
        assert "100 MB limit" in row.error_message

    def test_disabled_export_skips_the_check(self):
        with ExitStack() as stack:
            mock_export_collaborators(stack)
            objects = stack.enter_context(
                mock.patch.object(ContentGitRepository, "objects")
            )
            objects.filter.return_value.first.return_value = mock.Mock(
                is_export_enabled=False, git_url=GIT_URL
            )
            mock_check = stack.enter_context(
                mock.patch("ol_openedx_git_auto_export.tasks.get_oversized_assets")
            )
            async_export_to_git(CONTENT_KEY, user=USER)

        mock_check.assert_not_called()
        assert ContentGitExportLog.objects.get().status == ExportStatus.SKIPPED_DISABLED


class TestGetOversizedAssets(ModuleStoreTestCase):
    """Only the contentstore's oversized assets are returned."""

    def test_returns_assets_over_the_limit(self):
        course_key = CourseKey.from_string("course-v1:org+oversized+run")
        for name, size in (("small.pdf", 5), ("limit.pdf", 10), ("big.pdf", 11)):
            location = StaticContent.compute_location(course_key, name)
            contentstore().save(
                StaticContent(location, name, "application/pdf", b"x" * size)
            )

        for limit in (10, "10"):  # a quoted YAML value must still apply
            with override_settings(GIT_AUTO_EXPORT_MAX_FILE_SIZE=limit):
                assert utils.get_oversized_assets(course_key) == [("big.pdf", 11)]

    def test_v2_libraries_and_a_disabled_limit_skip_the_query(self):
        course_key = CourseKey.from_string("course-v1:org+course+run")
        with mock.patch.object(utils, "contentstore") as mock_contentstore:
            assert (
                utils.get_oversized_assets(LibraryLocatorV2.from_string(CONTENT_KEY))
                == []
            )
            with override_settings(GIT_AUTO_EXPORT_MAX_FILE_SIZE=None):
                assert utils.get_oversized_assets(course_key) == []

        mock_contentstore.assert_not_called()
