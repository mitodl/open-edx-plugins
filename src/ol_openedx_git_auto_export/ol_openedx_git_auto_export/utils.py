"""
Utility functions for the ol_openedx_git_auto_export app.
"""

import logging
import re
import time
import traceback
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path

from celery import current_task
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, TextField, Value
from django.db.models.functions import Concat
from django.utils import timezone
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import LearningContextKey
from opaque_keys.edx.locator import LibraryLocator, LibraryLocatorV2
from openedx.core.djangoapps.content_libraries.api import (
    ContentLibraryNotFound,
    get_library,
)
from xmodule.contentstore.django import contentstore
from xmodule.modulestore.django import modulestore

from ol_openedx_git_auto_export.constants import (
    ENABLE_AUTO_GITHUB_LIBRARY_REPO_CREATION,
    ENABLE_AUTO_GITHUB_REPO_CREATION,
    ENABLE_GIT_AUTO_EXPORT,
    ENABLE_GIT_AUTO_LIBRARY_EXPORT,
    EXPORT_BURST_START_CACHE_KEY,
    EXPORT_BURST_START_TTL,
    EXPORT_DEBOUNCE_CACHE_KEY,
    EXPORT_DEBOUNCE_DELAY,
    EXPORT_DEBOUNCE_PENDING_CACHE_KEY,
    EXPORT_DEBOUNCE_PENDING_TTL,
    EXPORT_DEBOUNCE_TOKEN_TTL,
    EXPORT_LOCK_CACHE_KEY,
    EXPORT_LOCK_MARGIN,
    EXPORT_LOG_RETENTION_DAYS,
    EXPORT_MAX_WAIT,
    REPOSITORY_NAME_MAX_LENGTH,
    STALE_GIT_LOCK_AGE,
    ContentType,
)
from ol_openedx_git_auto_export.exceptions import ContentNotFoundError
from ol_openedx_git_auto_export.models import (
    ContentGitExportLog,
    ContentGitRepository,
    ExportStatus,
)

log = logging.getLogger(__name__)


def get_content_info(content_key):
    """
    Get information about a content item (course or library).

    Args:
        content_key: A LearningContextKey

    Returns:
        dict: Dictionary containing:
            - content_type: The ContentType enum value (str)
            - content_module: The actual course/library object
            - is_v1_library: Boolean flag
            - is_v2_library: Boolean flag
            - is_library: Boolean flag (True if v1 or v2 library)

    Raises:
        ContentNotFoundError: If the course/library isn't found.
    """
    is_v1_library = isinstance(content_key, LibraryLocator)
    is_v2_library = isinstance(content_key, LibraryLocatorV2)

    # Get the content module based on type
    if is_v2_library:
        # V2 libraries use content_libraries API, which raises
        # ContentLibraryNotFound (a DoesNotExist alias) rather than
        # returning None.
        try:
            content_module = get_library(content_key)
        except ContentLibraryNotFound as exc:
            msg = f"Library {content_key} not found via content_libraries API."
            raise ContentNotFoundError(msg) from exc
        content_type = ContentType.LIBRARY.value
    elif is_v1_library:
        content_module = modulestore().get_library(content_key)
        content_type = ContentType.LIBRARY.value
        if content_module is None:
            msg = f"Library {content_key} not found in modulestore."
            raise ContentNotFoundError(msg)
    else:
        content_module = modulestore().get_course(content_key)
        content_type = ContentType.COURSE.value
        if content_module is None:
            msg = f"Course {content_key} not found in modulestore."
            raise ContentNotFoundError(msg)

    return {
        "content_type": content_type,
        "content_module": content_module,
        "is_v1_library": is_v1_library,
        "is_v2_library": is_v2_library,
        "is_library": is_v1_library or is_v2_library,
    }


def get_publisher_username(course_module):
    """
    Return the username of the user who published the course.
    If the user cannot be found, returns None.
    """
    if not course_module:
        return None

    user_id = getattr(course_module, "published_by", None)
    if not user_id:
        return None

    user = User.objects.filter(id=user_id).first()
    return user.username if user else None


def get_or_create_git_export_repo_dir():
    """
    Ensure the git export directory exists and return its path.
    """
    git_repo_export_dir = Path(
        getattr(settings, "GIT_REPO_EXPORT_DIR", "/openedx/export_course_repos")
    )
    if not git_repo_export_dir.exists():
        log.error(
            "GIT_REPO_EXPORT_DIR %s does not exist; creating it", git_repo_export_dir
        )
        # exist_ok: on a shared volume two processes both pass the check above.
        git_repo_export_dir.mkdir(mode=0o755, parents=True, exist_ok=True)

    return str(git_repo_export_dir)


def github_repo_name_format(course_key_str):
    """
    Format course ID to comply with GitHub repository naming conventions using slugify.

    GitHub repository names:
    - Can only contain alphanumeric characters
    - And hyphens (-), underscores (_), and periods (.)
    - Cannot start or end with a hyphen
    - Maximum length is 100 characters

    Args:
        course_key_str (str): The course key string to format

    Returns:
        str: GitHub-compliant repository name
    """
    # Replace all characters with - hyphen except alphanumeric, hyphen, underscore, and period  # noqa: E501
    repo_name = re.sub(r"[^A-Za-z0-9_.-]", "-", course_key_str).strip("-")

    # Truncate to 100 characters if needed
    # Take the last characters to preserve course run identifier
    if len(repo_name) > REPOSITORY_NAME_MAX_LENGTH:
        repo_name = repo_name[-REPOSITORY_NAME_MAX_LENGTH:].lstrip("-")

    return repo_name.replace("course-v1-", "")


def debounce_cache_key(content_key):
    return EXPORT_DEBOUNCE_CACHE_KEY.format(content_key=str(content_key))


def pending_cache_key(content_key):
    return EXPORT_DEBOUNCE_PENDING_CACHE_KEY.format(content_key=str(content_key))


def burst_start_cache_key(content_key):
    return EXPORT_BURST_START_CACHE_KEY.format(content_key=str(content_key))


def export_lock_cache_key(content_key):
    return EXPORT_LOCK_CACHE_KEY.format(content_key=str(content_key))


def cache_op(op, *args, on_error, **kwargs):
    """
    Run a debounce cache operation, returning on_error if the backend is down.

    on_error is required because the safe value is the one you would forget:
    exporting twice is recoverable, never exporting is not.
    """
    try:
        return op(*args, **kwargs)
    except Exception:
        log.exception(
            "Git export debounce cache unavailable (%s %s); failing open",
            # getattr: op is a bound cache method in production but a Mock
            # in tests, and Mock.__name__ raises.
            getattr(op, "__name__", op),
            args[0],
        )
        return on_error


def claim_export_slot(content_key):
    """
    Claim the right to queue the next export task, if nothing holds it.

    A claim starts a burst unless a start is still recorded: a slot can
    expire while its task waits behind a worker backlog, and restarting the
    burst there would let the backlog postpone the export indefinitely.
    """
    claimed = cache_op(
        cache.add,
        pending_cache_key(content_key),
        "1",
        timeout=EXPORT_DEBOUNCE_PENDING_TTL,
        on_error=True,
    )
    if claimed:
        cache_op(
            cache.add,
            burst_start_cache_key(content_key),
            time.time(),
            timeout=EXPORT_BURST_START_TTL,
            on_error=None,
        )
    return claimed


def release_export_slot(content_key):
    """Give up the queue slot, ending the burst; the next signal starts anew."""
    # Start first: a signal can only record a new start once the slot is free,
    # and delete_many isn't atomic on every backend (memcached).
    cache_op(cache.delete, burst_start_cache_key(content_key), on_error=None)
    cache_op(cache.delete, pending_cache_key(content_key), on_error=None)


def burst_exceeded_max_wait(content_key):
    """Report whether this burst has postponed its export for too long."""
    started = cache_op(
        cache.get, burst_start_cache_key(content_key), None, on_error=None
    )
    return started is not None and time.time() - started >= EXPORT_MAX_WAIT


def acquire_export_lock(content_key, time_limit):
    """
    Claim the content's clone directory, if no export of it is running.

    Args:
        content_key: The course or library being exported.
        time_limit (int): Seconds Celery allows this export. The lock outlives
            it, so it can't lapse while the export is still writing.

    Returns:
        True if claimed, False if another export holds it, and None if the
        cache is down. Callers export on None (a possible overlap beats no
        export) but must not release a lock they never held.
    """
    return cache_op(
        cache.add,
        export_lock_cache_key(content_key),
        "1",
        timeout=time_limit + EXPORT_LOCK_MARGIN,
        on_error=None,
    )


def release_export_lock(content_key):
    cache_op(cache.delete, export_lock_cache_key(content_key), on_error=None)


def current_export_token(content_key, default):
    """
    Return the newest token recorded for this content, else default.

    Callers pass their own token, so a missing entry reads as current.
    """
    return cache_op(
        cache.get, debounce_cache_key(content_key), default, on_error=default
    )


def queue_export_task(content_key, user, token):
    """
    Queue an export task; the caller must hold the slot from claim_export_slot.
    """
    from ol_openedx_git_auto_export.tasks import async_export_to_git  # noqa: PLC0415

    # Renew the slot for the task about to be queued. The hand-offs in
    # _superseded and _wait_to_export keep holding the slot rather than
    # re-claiming it, so without this the marker expires
    # EXPORT_DEBOUNCE_PENDING_TTL after the first claim -- and an import that
    # keeps publishing past that lets a second chain start, putting two
    # exports on one clone directory.
    cache_op(
        cache.set,
        pending_cache_key(content_key),
        "1",
        timeout=EXPORT_DEBOUNCE_PENDING_TTL,
        on_error=None,
    )
    # Likewise the burst start, which a long wait on the export lock would
    # outlive; touch keeps its value, so the max wait still counts from it.
    # A chain left over from a backlog can find it gone, cleared by another
    # chain's export: start afresh, or nothing bounds this chain.
    if not cache_op(
        cache.touch,
        burst_start_cache_key(content_key),
        EXPORT_BURST_START_TTL,
        on_error=True,
    ):
        cache_op(
            cache.add,
            burst_start_cache_key(content_key),
            time.time(),
            timeout=EXPORT_BURST_START_TTL,
            on_error=None,
        )
    log.info("Queuing git export for %s in %ds", content_key, EXPORT_DEBOUNCE_DELAY)
    try:
        async_export_to_git.apply_async(
            args=[str(content_key), user],
            kwargs={"token": token},
            countdown=EXPORT_DEBOUNCE_DELAY,
            # Sent with the message: the worker enforces it and sizes the
            # export lock from it.
            time_limit=settings.GIT_AUTO_EXPORT_TIME_LIMIT,
            # None keeps edx-platform's default routing.
            queue=settings.GIT_AUTO_EXPORT_CELERY_QUEUE,
        )
    except Exception:
        log.exception("Failed to queue git export for %s", content_key)
        release_export_slot(content_key)
        raise


def schedule_export_with_debounce(content_key, resolve_user):
    """
    Schedule a git export task, debouncing bursts of signals for the same content.

    See EXPORT_DEBOUNCE_CACHE_KEY in constants.py for the mechanism.

    resolve_user is a callable so it runs once per burst, not once per signal.
    """
    # on_commit: Studio publishes under ATOMIC_REQUESTS, so a task queued
    # pre-commit can wake before the content is visible. robust=True: Django
    # stops its hook loop at the first raiser, cancelling later signals' hooks.
    # Lambda not partial -- Django's robust error handler logs __qualname__.
    transaction.on_commit(
        lambda: queue_debounced_export(content_key, resolve_user), robust=True
    )


def queue_debounced_export(content_key, resolve_user):
    """
    Record a fresh token and queue a task if none is queued already.

    Raises if the task cannot be queued.
    """
    # An unrecorded token costs the queued task one extra hop, not an export.
    token = uuid.uuid4().hex
    cache_op(
        cache.set,
        debounce_cache_key(content_key),
        token,
        timeout=EXPORT_DEBOUNCE_TOKEN_TTL,
        on_error=None,
    )

    if not claim_export_slot(content_key):
        log.debug(
            "Git export already queued for %s, only updating the debounce token",
            content_key,
        )
        return

    try:
        get_or_create_git_export_repo_dir()
    except Exception:
        log.exception("Failed to prepare git export directory for %s", content_key)
        release_export_slot(content_key)
        raise

    try:
        user = resolve_user()
    except Exception:
        # Signals that lost the slot queued nothing, so giving up here would
        # strand their changes. Export unattributed instead.
        log.exception("Exporting %s without a publisher", content_key)
        user = None

    queue_export_task(content_key, user, token)


def export_course_to_git(course_key):
    """
    Export the course to a Git repository.

    Args:
        course_key (CourseKey): The course key of the course to export.
    """
    if is_auto_export_enabled():
        log.info(
            "Course published with auto-export enabled. Starting export... (course id: %s)",  # noqa: E501
            course_key,
        )
        schedule_export_with_debounce(
            course_key,
            lambda: get_publisher_username(modulestore().get_course(course_key)),
        )


def clear_stale_git_lock(git_url):
    """
    Remove a stale .git/index.lock file for the local clone of git_url, if present.

    A stale lock file can be left behind when a worker process is killed mid-operation.
    Only a lock older than STALE_GIT_LOCK_AGE is removed: a younger one may
    belong to a live git process, such as Studio's own Export to Git page,
    which bypasses the export lock.

    Returns:
        bool: True if no lock remains, False if one too young to remove is
            still there, so git would fail against it.
    """
    git_repo_export_dir = getattr(
        settings, "GIT_REPO_EXPORT_DIR", "/openedx/export_course_repos"
    )
    rdir = git_url.rsplit("/", 1)[-1].rsplit(".git", 1)[0]
    index_lock = Path(git_repo_export_dir) / rdir / ".git" / "index.lock"
    try:
        age = time.time() - index_lock.stat().st_mtime
    except FileNotFoundError:
        return True
    if age < STALE_GIT_LOCK_AGE:
        log.warning("Leaving %s, only %ds old, for repo %s", index_lock, age, git_url)
        return False
    log.warning("Removing stale .git/index.lock for repo %s at %s", git_url, index_lock)
    index_lock.unlink(missing_ok=True)
    return True


def _get_library_publisher(library_key):
    """
    Return the username that published the library, or None for v1 libraries.
    """
    if not isinstance(library_key, LibraryLocatorV2):
        return None
    try:
        return get_library(library_key).published_by or None
    except ContentLibraryNotFound:
        # Only the author is lost: the burst still exports, with user=None.
        # Later signals lose the slot, so they never re-resolve it either.
        log.warning("Library %s not found; exporting without a publisher", library_key)
        return None


def export_library_to_git(library_key):
    """
    Export the library to a Git repository.

    Args:
        library_key (LibraryLocator | LibraryLocatorV2): The library key to export.
    """
    if is_auto_export_enabled(is_library=True):
        log.info(
            "Library updated with auto-export enabled. Starting export... (library id: %s)",  # noqa: E501
            library_key,
        )
        schedule_export_with_debounce(
            library_key, lambda: _get_library_publisher(library_key)
        )
    else:
        log.info(
            "Library auto-export is disabled. Skipping export for library: %s",
            library_key,
        )


def export_content_to_git(content_key, dry_run=False):  # noqa: FBT002
    """
    Queue a git export for a course or library, outside any publish event.

    Args:
        content_key (LearningContextKey): The course or library key to export.
        dry_run (bool): Only report whether the export would be queued.

    Returns:
        bool: False if auto-export is disabled for this content type. True
            also covers content whose pending export absorbs this one.

    Raises:
        ContentNotFoundError: If the content no longer exists.
        Exception: If the export could not be queued.
    """
    is_library = isinstance(content_key, (LibraryLocator, LibraryLocatorV2))
    if not is_auto_export_enabled(is_library=is_library):
        return False
    # Rows outlive deleted content; the task would only log and drop it.
    content_module = get_content_info(content_key)["content_module"]
    if dry_run:
        return True
    # Not via on_commit: robust hooks log and swallow a failed queue, and
    # there is no pending write here to wait for.
    queue_debounced_export(
        content_key,
        lambda: (
            _get_library_publisher(content_key)
            if is_library
            else get_publisher_username(content_module)
        ),
    )
    return True


def queue_git_exports(key_strings, dry_run=False):  # noqa: FBT002
    """
    Queue on-demand git exports for courses and libraries with export enabled.

    Args:
        key_strings (iterable[str]): Course or library keys.
        dry_run (bool): Only report what would be queued.

    Returns:
        tuple: Queued keys, then skipped and errored (key, reason) pairs.
    """
    queued, skipped, errored = [], [], []
    parsed = []
    for key_str in dict.fromkeys(key_strings):
        try:
            parsed.append(LearningContextKey.from_string(key_str))
        except InvalidKeyError:
            errored.append((key_str, "invalid key"))

    export_enabled = dict(
        ContentGitRepository.objects.filter(content_key__in=parsed).values_list(
            "content_key", "is_export_enabled"
        )
    )
    for key in parsed:
        if key not in export_enabled:
            skipped.append((key, "no ContentGitRepository"))
            continue
        if not export_enabled[key]:
            skipped.append((key, "export disabled"))
            continue
        try:
            if export_content_to_git(key, dry_run=dry_run):
                queued.append(key)
            else:
                skipped.append((key, "auto-export disabled in settings"))
        except ContentNotFoundError:
            skipped.append((key, "content not found"))
        except Exception as exc:
            log.exception("On-demand git export failed for %s", key)
            errored.append((key, str(exc) or repr(exc)))
    return queued, skipped, errored


def is_auto_export_enabled(is_library=False):  # noqa: FBT002
    """
    Check if automatic Git export is enabled.

    Args:
        is_library (bool): Whether checking for library (True) or course (False).

    Returns:
        bool: True if automatic Git export is enabled, False otherwise.
    """
    git_export_enabled = settings.FEATURES.get("ENABLE_EXPORT_GIT")
    if is_library:
        return git_export_enabled and settings.FEATURES.get(
            ENABLE_GIT_AUTO_LIBRARY_EXPORT, False
        )

    return git_export_enabled and settings.FEATURES.get(ENABLE_GIT_AUTO_EXPORT, False)


def is_auto_repo_creation_enabled(is_library=False):  # noqa: FBT002
    """
    Check if automatic GitHub repository creation is enabled.

    Args:
        is_library (bool): Whether checking for library (True) or course (False).

    Returns:
        bool: True if automatic GitHub repository creation is enabled, False otherwise.

    Raises:
        ImproperlyConfigured: If GITHUB_ORG_API_URL or GITHUB_ACCESS_TOKEN is not set.
    """
    # Check library-specific flag first if it's a library
    if is_library:
        library_repo_enabled = settings.FEATURES.get(
            ENABLE_AUTO_GITHUB_LIBRARY_REPO_CREATION, False
        )
        if not library_repo_enabled:
            log.info(
                "GitHub library repo creation is disabled. "
                "Skipping library repo creation ...",
            )
            return False
    elif not settings.FEATURES.get(ENABLE_AUTO_GITHUB_REPO_CREATION, False):
        log.info(
            "GitHub repo creation is disabled. Skipping GitHub repo creation ...",
        )
        return False

    if not (settings.GITHUB_ORG_API_URL and settings.GITHUB_ACCESS_TOKEN):
        error_msg = "GITHUB_ORG_API_URL or GITHUB_ACCESS_TOKEN is not set in settings. Skipping GitHub repo creation."  # noqa: E501
        raise ImproperlyConfigured(error_msg)

    return True


def record_export_result(  # noqa: PLR0913
    content_key,
    status,
    *,
    user=None,
    git_url="",
    error_message="",
    git_output="",
    exc=None,
):
    """
    Store the result of an export run: on the row track_export started for
    this task, else on a new ContentGitExportLog row.

    exc, if given, appends its traceback; an empty error_message becomes
    repr(exc).

    Never raises: a failed write must not change the export's own outcome.
    """
    try:
        if exc is not None:
            trace = "".join(traceback.format_exception(exc))
            error_message = f"{error_message or repr(exc)}\n\n{trace}"
        task_id = _task_id()
        fields = {
            "status": status,
            "user": user or "",
            "celery_task_id": task_id,
            "git_url": redact_credentials(git_url or ""),
            "error_message": redact_credentials(error_message),
            # The tail holds git's actual error.
            "git_output": redact_credentials(git_output)[-20000:],
        }
        run = _tracked_run.get()
        # An eagerly run nested task (repo creation) has its own id and row.
        if run is not None and run.celery_task_id == task_id:
            _tracked_run.set(None)
            if not git_url:
                del fields["git_url"]  # keep the one track_export stored
            ContentGitExportLog.objects.filter(pk=run.pk).update(
                **fields, modified=timezone.now()
            )
        else:
            ContentGitExportLog.objects.create(
                content_key=LearningContextKey.from_string(str(content_key)), **fields
            )
    except Exception:
        log.exception("Failed to record %s export result for %s", status, content_key)
    _delete_old_rows()


# export_to_git requires user:password in an http(s) URL; git's errors and
# CalledProcessError's message repeat the URL.
# Greedy, so a password containing "@" is covered up to the host.
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/\s]+@")


def redact_credentials(text):
    """Replace the user:password of any URL in text with ***."""
    return _URL_CREDENTIALS.sub("***@", text)


def close_dead_runs(content_key):
    """
    Mark the content's in_progress rows failed. Call only while holding its
    export lock: the lock outlives the export's time limit, so their runs are
    dead.
    """
    try:
        ContentGitExportLog.objects.filter(
            content_key=LearningContextKey.from_string(str(content_key)),
            status=ExportStatus.IN_PROGRESS,
        ).update(
            status=ExportStatus.FAILED,
            error_message=(
                "The worker stopped mid-run; its last log line is the step it was in."
            ),
            modified=timezone.now(),
        )
    except Exception:
        log.exception("Failed to close dead export runs for %s", content_key)


def _delete_old_rows():
    """
    Delete rows older than EXPORT_LOG_RETENTION_DAYS, except each content's
    newest result, which keeps its last status however old it gets.

    An in_progress row doesn't count as a newer result, so a run killed
    mid-export never costs its content the previous result. An old
    in_progress row goes once any newer row exists.
    """
    try:
        cutoff = timezone.now() - timedelta(days=EXPORT_LOG_RETENTION_DAYS)
        newer = ContentGitExportLog.objects.filter(
            content_key=OuterRef("content_key"), created__gt=OuterRef("created")
        )
        newer_result = newer.exclude(status=ExportStatus.IN_PROGRESS)
        replaced = Q(Exists(newer_result)) | Q(
            Exists(newer), status=ExportStatus.IN_PROGRESS
        )
        # pks first: MySQL can't DELETE from a table its subquery reads.
        # shortcut: 1000 per result; a bigger backlog takes several results.
        stale = list(
            ContentGitExportLog.objects.filter(
                replaced, created__lt=cutoff
            ).values_list("pk", flat=True)[:1000]
        )
        if stale:
            ContentGitExportLog.objects.filter(pk__in=stale).delete()
    except Exception:
        log.exception("Failed to delete old export rows")


def _task_id():
    # A direct (non-Celery) call has a request with no id.
    return getattr(getattr(current_task, "request", None), "id", None) or ""


# The in_progress row of the export running in this context, until its result.
_tracked_run = ContextVar("tracked_export_run", default=None)


class _RunLogHandler(logging.Handler):
    """Append each log line to a run's row as it is logged."""

    def __init__(self, pk):
        super().__init__()
        self.pk = pk

    def emit(self, record):
        try:
            when = datetime.fromtimestamp(record.created, tz=UTC)
            message = redact_credentials(record.getMessage())[:2000]
            line = f"{when:%H:%M:%SZ} {record.levelname} {message}\n"
            ContentGitExportLog.objects.filter(pk=self.pk).update(
                log=Concat("log", Value(line), output_field=TextField()),
                modified=timezone.now(),
            )
        except Exception:  # noqa: BLE001
            self.handleError(record)


@contextmanager
def track_export(content_key, user, *loggers, git_url=""):
    """
    Record an export as in_progress before it runs, with what loggers (and
    this module) log during it, until record_export_result stores its result.

    A run killed mid-export keeps in_progress, and its last log line is the
    last step it started.
    """
    run = None
    try:
        run = ContentGitExportLog.objects.create(
            content_key=LearningContextKey.from_string(str(content_key)),
            status=ExportStatus.IN_PROGRESS,
            user=user or "",
            celery_task_id=_task_id(),
            git_url=redact_credentials(git_url or ""),
        )
    except InvalidKeyError:
        pass  # unstorable; _export logs it
    except Exception:
        log.exception("Failed to record the start of the %s export", content_key)
    if run is None:
        yield
        return

    handler = _RunLogHandler(run.pk)
    handler.setLevel(logging.INFO)  # DEBUG lines hold full commands and output
    loggers = (*loggers, log)
    # shortcut: handlers are process-wide, fine for prefork workers (one task
    # per process); a pool running tasks concurrently in one process would
    # need a per-run filter.
    levels = {logger: logger.level for logger in loggers}
    for logger in loggers:
        logger.addHandler(handler)
        # The trail needs INFO lines, whatever level the worker logs at.
        if logger.getEffectiveLevel() > logging.INFO:
            logger.setLevel(logging.INFO)
    token = _tracked_run.set(run)
    try:
        yield
    except BaseException as exc:
        # e.g. SystemExit, which export code doesn't catch or record.
        if _tracked_run.get() is run:
            record_export_result(content_key, ExportStatus.FAILED, user=user, exc=exc)
        raise
    finally:
        _tracked_run.reset(token)
        for logger, level in levels.items():
            logger.removeHandler(handler)
            logger.setLevel(level)
        try:
            # Still in_progress: the result's write failed (see the log) or
            # a path skipped record_export_result. Either way, not killed.
            ContentGitExportLog.objects.filter(
                pk=run.pk, status=ExportStatus.IN_PROGRESS
            ).update(
                status=ExportStatus.FAILED,
                error_message=(
                    "No result was recorded for this run; see its log or the "
                    "worker log."
                ),
                modified=timezone.now(),
            )
        except Exception:
            log.exception("Failed to close the %s export record", content_key)


def max_file_size():
    """GIT_AUTO_EXPORT_MAX_FILE_SIZE in bytes; 0 means no limit."""
    # int: a quoted YAML value would never match Mongo's numeric length.
    return int(settings.GIT_AUTO_EXPORT_MAX_FILE_SIZE or 0)


def get_oversized_assets(content_key):
    """
    Return (name, size in bytes) for each asset over
    GIT_AUTO_EXPORT_MAX_FILE_SIZE, which git hosts reject on push.
    """
    limit = max_file_size()
    # v2 libraries keep their files in Learning Core, not the contentstore.
    if not limit or isinstance(content_key, LibraryLocatorV2):
        return []
    assets, _ = contentstore().get_all_content_for_course(
        content_key, filter_params={"length": {"$gt": limit}}
    )
    return [(asset["displayname"], asset["length"]) for asset in assets]
