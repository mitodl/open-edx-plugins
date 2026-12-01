"""Sentry configuration for Open edX (ol_openedx_sentry plugin).

The plugin initializes the Sentry SDK from ``ENV_TOKENS`` when a DSN is
configured and installs a ``before_send`` filter that drops events matching
operator-configured exception types or message regexes.

Design notes
------------
* ``before_send`` is *fail-open*: any unexpected error in the ignore rules or
  tagging is logged and the event is returned rather than dropped, so a bug in
  the filter can never silently blackhole error reporting.  The privacy
  controls (hashed user, secret-key and DETAIL scrubs) are the exception: they
  run first, so even a fail-open return is scrubbed, and if one of them raises
  the event is logged and dropped.
* Ignored exception classes and message regexes are resolved/compiled once at
  init time (not per event), so a bad import path or invalid regex is reported
  once and skipped rather than raising inside ``before_send``.
* ``LoggingIntegration`` is configured explicitly with ``event_level=None`` and
  ``level=None`` so that stdlib/structlog log records become breadcrumbs only,
  never standalone Sentry issues or Sentry Logs.  Uncaught exceptions are still
  captured by the Django integration.
* ``SENTRY_SEND_DEFAULT_PII`` selects the SDK's ``data_collection`` settings.
  Off, it keeps what ``send_default_pii=False`` withheld in sentry-sdk 2.x: no
  user or client IP, no cookies, IP-bearing proxy headers filtered, and no
  database query parameters, Celery task arguments, GraphQL payloads or LLM
  prompts and responses.
* Values under secret-like keys (``password``, ``token``, ...) are replaced
  with ``[Filtered]`` in both PII modes, restoring what sentry-sdk 2.x's
  default ``EventScrubber`` did before 3.x removed it.
* Postgres ``DETAIL:`` lines are truncated out of every string in the event
  before send.  They echo the offending row verbatim -- learner name, email,
  external UUID -- and no SDK privacy option covers exception text.
* OpenTelemetry ``trace_id``/``span_id`` are stamped onto every event as tags
  using the same formatting as ``ol_openedx_logging`` so Sentry issues and the
  structured logs in Loki correlate on identical values.  ``opentelemetry`` is
  a soft dependency; this module deliberately does not import
  ``ol_openedx_logging``.
* ``SENTRY_USER_HASH_KEY`` installs ``SentryUserHashMiddleware`` and makes
  ``before_send`` set ``user.id`` to an HMAC of the user's primary key.  That
  restores "users affected" counts while ``SENTRY_SEND_DEFAULT_PII`` stays off.
"""

from __future__ import annotations

import builtins
import importlib
import logging
import re
from functools import partial
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from ol_openedx_sentry.middleware import apply_hashed_user

logger = logging.getLogger(__name__)

USER_HASH_MIDDLEWARE = "ol_openedx_sentry.middleware.SentryUserHashMiddleware"

# Soft OpenTelemetry import — mirrors ``ol_openedx_logging.processors`` so the
# plugins stay independent.  Names are always defined so tests can patch them
# regardless of whether opentelemetry is installed.
try:
    from opentelemetry import trace as _otel_trace
    from opentelemetry.trace.span import format_span_id as _format_span_id
    from opentelemetry.trace.span import format_trace_id as _format_trace_id

    _OTEL_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via patching in tests
    _otel_trace = None
    _format_span_id = None
    _format_trace_id = None
    _OTEL_AVAILABLE = False


def _load_exception_class(import_specifier: str) -> type[BaseException] | None:
    """Resolve a dotted import path (or builtin name) to an exception class.

    :param import_specifier: Full import path for an exception class, e.g.
        ``'ValueError'`` or ``'requests.exceptions.HTTPError'``.

    :returns: The exception class, or ``None`` (with a warning logged) when the
        path cannot be resolved or does not name a ``BaseException`` subclass.
        Returning ``None`` instead of raising ensures a config typo cannot
        blackhole error reporting.
    """
    try:
        module_name, _, class_name = import_specifier.rpartition(".")
        if not module_name:
            candidate = getattr(builtins, import_specifier, None)
        else:
            candidate = getattr(importlib.import_module(module_name), class_name, None)
    except (ImportError, AttributeError, ValueError):
        logger.warning(
            "ol_openedx_sentry: could not import ignored exception class %r; "
            "skipping it",
            import_specifier,
        )
        return None
    if isinstance(candidate, type) and issubclass(candidate, BaseException):
        return candidate
    logger.warning(
        "ol_openedx_sentry: ignored exception class %r did not resolve to a "
        "BaseException subclass; skipping it",
        import_specifier,
    )
    return None


def _compile_patterns(ignored_messages: Any) -> list[re.Pattern[str]]:
    """Compile the ignored-message regexes once at init.

    Each entry may be a string (a single pattern) or a list/tuple of strings
    (each element becomes its own pattern).  The list/tuple form tolerates
    deployment configs that express a message as adjacent string fragments,
    which serialize to a YAML sequence.  Non-string fragments and invalid
    regexes are logged and skipped rather than raising.
    """
    # A bare string is a common misconfiguration (the token expects a list):
    # iterating it directly would compile one regex per character and drop
    # unrelated events, so treat it as a single entry.
    if isinstance(ignored_messages, (str, bytes)):
        ignored_messages = [ignored_messages]
    patterns: list[re.Pattern[str]] = []
    for entry in ignored_messages or []:
        fragments = entry if isinstance(entry, (list, tuple)) else [entry]
        for fragment in fragments:
            if not isinstance(fragment, str):
                logger.warning(
                    "ol_openedx_sentry: ignored-message pattern %r is not a "
                    "string; skipping",
                    fragment,
                )
                continue
            try:
                patterns.append(re.compile(fragment))
            except re.error:
                logger.warning(
                    "ol_openedx_sentry: invalid ignored-message regex %r; skipping",
                    fragment,
                )
    return patterns


def _event_messages(event: dict[str, Any], exception_value: object) -> list[str]:
    """Collect candidate message strings to match ignored-message regexes.

    Covers exception events (``str(exc)``) and log-only events (the
    ``logentry`` message/formatted string and any top-level ``message``), so the
    message filter applies whether or not the event carries an exception.
    """
    candidates: list[str] = []
    if exception_value:
        candidates.append(str(exception_value))
    logentry = event.get("logentry") or {}
    for key in ("formatted", "message"):
        value = logentry.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    top_message = event.get("message")
    if isinstance(top_message, str) and top_message:
        candidates.append(top_message)
    return candidates


# Postgres appends a DETAIL line to constraint violations that echoes the whole
# offending row verbatim -- on a users table that is the learner's name, email
# and external UUID.  psycopg surfaces it as part of str(exc), so it reaches
# Sentry inside the exception value and the log message, where no SDK privacy
# setting applies: data_collection governs user/cookie/header capture and
# max_request_body_size governs request bodies, neither of which touches the
# exception text.  Measured on mitxonline MITXONLINE-6PK, where a SCIM PATCH
# IntegrityError reproduced a learner email address three times per event across
# 46,764 occurrences.
#
# The newline is matched both raw and as a literal backslash-n: the SDK repr()s
# frame locals and non-string logging params during serialization, so there the
# DETAIL line arrives as "...constraint\\nDETAIL: ..." inside a repr string.
_PG_DETAIL_RE = re.compile(r"(\n|\\n)DETAIL:.*", re.DOTALL)


def _scrub_pg_detail(text: str) -> str:
    """Truncate a Postgres error string at its ``DETAIL:`` line.

    Keeps the primary message, which is what identifies the failure, and drops
    the row echo that follows it.  Also removes any HINT/CONTEXT that Postgres
    appends after DETAIL -- those are diagnostic only and can quote row data
    too.
    """
    return _PG_DETAIL_RE.sub(
        lambda match: match.group(1) + "DETAIL:  [scrubbed by ol_openedx_sentry]",
        text,
        count=1,
    )


def _scrub_pg_details(event: dict[str, Any]) -> dict[str, Any]:
    """Truncate Postgres ``DETAIL`` lines everywhere in a Sentry event.

    The row echo reaches Sentry through more fields than the exception value:
    ``LoggingIntegration`` puts the log message in a breadcrumb
    (``BreadcrumbHandler._breadcrumb_from_record``),
    ``logger.error("...: %s", exc)`` puts it in ``logentry.params``
    (``EventHandler._emit``), and captured stack-frame locals carry it in frame
    ``vars`` because ``data_collection``'s ``stack_frame_variables`` defaults
    to ``True`` (``serialize_frame``).  Walking the whole event covers those without
    enumerating them, and does not go stale when the SDK grows another such
    field.

    Safe to walk naively because ``Client._prepare_event`` serializes the event
    before calling ``before_send``, so every leaf here is already a JSON
    primitive -- there are no live exception objects left to coerce.
    """
    return _scrub_node(event)


def _scrub_node(node: Any) -> Any:
    """Recurse through the serialized event, rewriting strings in place."""
    if isinstance(node, str):
        return _scrub_pg_detail(node)
    if isinstance(node, dict):
        for key, value in node.items():
            node[key] = _scrub_node(value)
        return node
    if isinstance(node, list):
        node[:] = [_scrub_node(item) for item in node]
        return node
    return node


# sentry-sdk 2.x ran an EventScrubber on every event by default, replacing the
# values of these keys in request data, extras, breadcrumb data and frame
# locals.  sentry-sdk 3 removed it (MIGRATION_GUIDE.md, "The event_scrubber
# option and the sentry_sdk.scrubber module ... were removed"), so without
# this a frame local, extra or breadcrumb field named e.g. ``password`` or
# ``token`` is sent in clear text.  The lists are sentry-sdk 2.70's
# DEFAULT_DENYLIST (the version main locked before this upgrade) and, when
# SENTRY_SEND_DEFAULT_PII is off, DEFAULT_PII_DENYLIST.  2.70 still listed
# x_forwarded_for in the first, so it is filtered with PII on too; 2.77 moved
# it to the PII list only.  Keys are compared the way 2.77 compares them:
# lowercased, with "-" read as "_", whole key only.
_SENSITIVE_KEYS = frozenset(
    key.lower().replace("-", "_")
    for key in (
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "auth",
        "credentials",
        "mysql_pwd",
        "privatekey",
        "private_key",
        "token",
        "session",
        "csrftoken",
        "sessionid",
        "x_csrftoken",
        "x_forwarded_for",
        "set_cookie",
        "cookie",
        "authorization",
        "proxy-authorization",
        "x_api_key",
        "aiohttp_session",
        "connect.sid",
        "csrf_token",
        "csrf",
        "_csrf",
        "_csrf_token",
        "PHPSESSID",
        "_session",
        "symfony",
        "user_session",
        "_xsrf",
        "XSRF-TOKEN",
    )
)
# remoteip is not in 2.x's list.  edx-platform's log config attaches the client
# IP to log records under it (edx_django_utils.logging.RemoteIpFilter), and
# LoggingIntegration copies record attributes into breadcrumb data.
_PII_KEYS = frozenset(
    ("x_forwarded_for", "x_real_ip", "ip_address", "remote_addr", "remoteip")
)
_PII_OFF_SENSITIVE_KEYS = _SENSITIVE_KEYS | _PII_KEYS
_FILTERED = "[Filtered]"


def _sensitive_keys(*, send_default_pii: bool) -> frozenset[str]:
    """Return the keys whose values ``before_send`` replaces with ``[Filtered]``.

    :param send_default_pii: The ``SENTRY_SEND_DEFAULT_PII`` token.
    :returns: 2.x's default denylist, plus its PII denylist when PII is off.
    """
    return _SENSITIVE_KEYS if send_default_pii else _PII_OFF_SENSITIVE_KEYS


def _scrub_sensitive_keys(node: Any, sensitive_keys: frozenset[str]) -> Any:
    """Replace the value of every denylisted key in the serialized event.

    2.x scrubbed only the top level of request data, extras, breadcrumb data
    and frame locals.  This walks the whole event instead, so a denylisted key
    nested inside a dict-valued local or extra is caught too.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and key.lower().replace("-", "_") in sensitive_keys:
                node[key] = _FILTERED
            else:
                _scrub_sensitive_keys(value, sensitive_keys)
    elif isinstance(node, list):
        for item in node:
            _scrub_sensitive_keys(item, sensitive_keys)
    return node


def _tag_otel_context(event: dict[str, Any]) -> dict[str, Any]:
    """Stamp the active OTel ``trace_id``/``span_id`` onto the event as tags.

    Uses the same formatting as ``ol_openedx_logging`` so Sentry issues and the
    structured logs shipped to Loki can be joined on identical values.  A no-op
    when opentelemetry is unavailable or there is no valid recording span.
    """
    if not _OTEL_AVAILABLE:
        return event
    span = _otel_trace.get_current_span()
    ctx = span.get_span_context()
    if not ctx.is_valid or not span.is_recording():
        return event
    tags = event.setdefault("tags", {})
    tags.setdefault("trace_id", _format_trace_id(ctx.trace_id))
    tags.setdefault("span_id", _format_span_id(ctx.span_id))
    return event


def _scrub_span(
    span: dict[str, Any],
    _hint: dict[str, Any],
    *,
    sensitive_keys: frozenset[str],
    drop_user: bool,
) -> dict[str, Any]:
    """``before_send_span`` hook: filter secret-like attributes, maybe drop the user.

    ``before_send`` never sees sentry-sdk 3's streamed spans, and 2.x's default
    scrubber also covered span data, so denylisted attribute names are
    filtered here with the same rules as ``_scrub_sensitive_keys``.

    With ``drop_user`` (``SENTRY_USER_HASH_KEY`` set) the SDK's ``user.*``
    attributes are removed.  The SDK only copies the scope's user onto a span
    when ``user_info`` collection is on, i.e. with ``SENTRY_SEND_DEFAULT_PII``
    set.  A span can end after the Django handler has returned, when
    ``SentryUserHashMiddleware`` no longer holds the request, so a span carries
    no user rather than a hashed one.  ``before_send_span`` cannot drop a span,
    only rewrite it.

    Fails closed: if the hook raised, sentry-sdk 3 would send the original
    span and log nothing unless ``debug`` is on (``Client._capture_telemetry``),
    so on error the span keeps its name and loses every attribute.
    """
    try:
        attributes = _scrub_sensitive_keys(span.get("attributes") or {}, sensitive_keys)
        if drop_user:
            attributes = {
                key: value
                for key, value in attributes.items()
                if not key.startswith("user.")
            }
    except Exception:
        logger.warning(
            "ol_openedx_sentry: could not scrub span attributes; sending the "
            "span without any",
            exc_info=True,
        )
        attributes = {}
    span["attributes"] = attributes
    return span


def _apply_hashed_user_or_none(event: dict[str, Any], user_hash_key: bytes) -> None:
    """Apply the hashed user; on failure leave the event without a user.

    ``apply_hashed_user`` drops the SDK's user before anything in it can
    raise, so catching here costs the hash and nothing else, and the ignore
    rules below still run.
    """
    try:
        apply_hashed_user(event, user_hash_key)
    except Exception:
        logger.warning(
            "ol_openedx_sentry: could not read the user to hash; sending the "
            "event without one",
            exc_info=True,
        )


def sentry_event_filter(  # noqa: PLR0913 - keyword-only options bound by partial
    event: dict[str, Any],
    hint: dict[str, Any],
    *,
    ignored_classes: tuple[type[BaseException], ...] = (),
    ignored_patterns: tuple[re.Pattern[str], ...] = (),
    user_hash_key: bytes | None = None,
    sensitive_keys: frozenset[str] = _PII_OFF_SENSITIVE_KEYS,
) -> dict[str, Any] | None:
    """``before_send`` hook: drop ignored events, else tag and pass through.

    Drops the event (returns ``None``) when the raised exception is a subclass
    of an ignored type, or when any candidate message matches an ignored regex.
    Otherwise scrubs Postgres ``DETAIL`` row echoes and the values of
    denylisted keys, replaces the user with a hashed id when ``user_hash_key``
    is given, stamps OTel trace context, and returns the event.

    Fail-open, except for the privacy controls: any unexpected error in the
    ignore rules or tagging is logged and the event is returned, so a bug
    there can never silently drop error reporting.  The user and scrub steps
    run first, so that path still returns a scrubbed event, and if one of them
    raises the event is logged and dropped instead.

    :param event: Sentry event payload.
    :param hint: Sentry event hint (may contain ``exc_info``).
        https://docs.sentry.io/platforms/python/configuration/filtering/hints/
    :param ignored_classes: Exception classes to drop, resolved at init.
    :param ignored_patterns: Compiled message regexes to drop, built at init.
    :param user_hash_key: HMAC key for the hashed user id, or ``None`` to leave
        the event's user alone.
    :param sensitive_keys: Keys whose values are replaced with ``[Filtered]``,
        from ``_sensitive_keys``.  Defaults to the PII-off set.
    :returns: The (possibly tagged) event, or ``None`` to drop it.
    """
    # The privacy controls run before anything else can raise: the fail-open
    # handler below returns this same dict, and a privacy control must not fail
    # open, so a failure here drops the event.  The user goes first because
    # dropping it cannot fail, while the scrubs walk the whole event.
    try:
        if user_hash_key:
            _apply_hashed_user_or_none(event, user_hash_key)
        _scrub_sensitive_keys(event, sensitive_keys)
        _scrub_pg_details(event)
    except Exception:
        logger.warning(
            "ol_openedx_sentry: could not scrub the event; dropping it",
            exc_info=True,
        )
        return None
    try:
        exception_info = hint.get("exc_info")
        exception_value: object = ""
        if exception_info:
            exception_class, exception_value = exception_info[0], exception_info[1]
            if (
                ignored_classes
                and isinstance(exception_class, type)
                and issubclass(exception_class, ignored_classes)
            ):
                return None
        messages = _event_messages(event, exception_value)
        for pattern in ignored_patterns:
            if any(pattern.search(message) for message in messages):
                return None
        return _tag_otel_context(event)
    except Exception:
        logger.warning(
            "ol_openedx_sentry: sentry_event_filter raised; passing the event "
            "through unfiltered",
            exc_info=True,
        )
        return event


def _coerce_log_event_level(value: Any) -> int | None:
    """Map a ``SENTRY_LOG_EVENT_LEVEL`` token to a logging level, or ``None``.

    ``None`` (the default) disables turning log records into Sentry events.
    Accepts an int level or a level name (e.g. ``"ERROR"``).  An unknown name
    is logged and treated as ``None``.
    """
    if value is None:
        return None
    if isinstance(value, int):
        return value
    level = logging.getLevelName(str(value).upper())
    if isinstance(level, int):
        return level
    logger.warning(
        "ol_openedx_sentry: unknown SENTRY_LOG_EVENT_LEVEL %r; disabling log-as-event",
        value,
    )
    return None


# The header terms sentry-sdk 2.70 maps send_default_pii=False to
# (data_collection._map_from_send_default_pii).  3.x's built-in denylist matches
# none of the proxy headers that carry the client IP, and 2.x's exact-name list
# (SENSITIVE_ENV_KEYS) missed Fastly-Client-IP.  Terms match as
# case-insensitive substrings, so "-ip" covers X-Real-IP and Fastly-Client-IP,
# and "forwarded" covers X-Forwarded-For and the standard Forwarded header.
_IP_HEADER_DENY_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]


def _data_collection(*, send_default_pii: bool) -> dict[str, Any]:
    """Build the SDK's ``data_collection`` option from ``SENTRY_SEND_DEFAULT_PII``.

    sentry-sdk 3 replaced ``send_default_pii`` with ``data_collection``, whose
    defaults collect user identity, cookies, database query parameters (SQL,
    Redis, pymongo, asyncpg, aiomysql and ClickHouse), Celery task arguments,
    GraphQL documents and variables, and LLM inputs and outputs.  With PII off,
    this withholds each of those, which is what ``send_default_pii=False``
    withheld in 2.x.

    Database query parameters are withheld with PII on too.  sentry-sdk 3's
    Django integration otherwise puts SQL parameters in the query breadcrumbs
    of every event (``record_sql_queries``), which 2.x did only under the
    ``record_sql_params`` experiment.  The same flag gates Redis and pymongo
    arguments, which 2.x sent with PII on, so PII on no longer sends those.

    Request bodies stay governed by ``max_request_body_size`` alone, as in 2.x.
    Only incoming request bodies are listed, and the outgoing body types are
    left out on purpose in both modes.  Only the Ariadne and Strawberry
    GraphQL integrations read them, for response bodies, which 2.x did collect
    with PII on, so PII on no longer sends those.

    Stack-frame locals are left to ``before_send`` rather than this option's
    ``stack_frame_variables`` denylist.  That denylist matches any part of a
    name and includes ``key`` and ``sid``, so it would hide Open edX's
    ``course_key`` and ``usage_key`` in every event; ``_scrub_sensitive_keys``
    applies 2.x's whole-name rules to frame locals instead.

    :param send_default_pii: The ``SENTRY_SEND_DEFAULT_PII`` token.
    :returns: A ``data_collection`` dict for ``sentry_sdk.init``.
    """
    common = {"http_bodies": ["incoming_request"], "database_query_data": False}
    if send_default_pii:
        return common
    return {
        **common,
        "user_info": False,
        "cookies": {"mode": "off"},
        "http_headers": {
            "request": {"mode": "denylist", "terms": _IP_HEADER_DENY_TERMS}
        },
        "queues": False,
        "graphql": {"document": False, "variables": False},
        "gen_ai": {"inputs": False, "outputs": False},
        "mcp": {"inputs": False, "outputs": False},
    }


def _coerce_send_default_pii(value: Any) -> bool:
    """Map a ``SENTRY_SEND_DEFAULT_PII`` token to a bool, failing closed.

    Only a real boolean is honored.  ``bool("false")`` is ``True``, so a quoted
    YAML value would otherwise turn PII on; anything that is not a bool is
    logged and treated as ``False``.
    """
    if isinstance(value, bool):
        return value
    logger.warning(
        "ol_openedx_sentry: SENTRY_SEND_DEFAULT_PII must be a boolean, got %r; "
        "leaving PII off",
        value,
    )
    return False


def _load_env_tokens(app_settings) -> dict[str, Any]:
    """Return the ``ENV_TOKENS`` mapping, or an empty dict when absent."""
    return getattr(app_settings, "ENV_TOKENS", {})


def plugin_settings(app_settings):
    """Initialize the Sentry SDK when a DSN is configured in ``ENV_TOKENS``."""
    env_tokens = _load_env_tokens(app_settings)
    sentry_dsn = env_tokens.get("SENTRY_DSN")
    if not sentry_dsn:
        return

    class_specs = env_tokens.get("SENTRY_IGNORED_EXCEPTION_CLASSES", [])
    # Guard the same bare-string misconfiguration as _compile_patterns: a plain
    # string would otherwise be iterated character by character.
    if isinstance(class_specs, str):
        class_specs = [class_specs]
    ignored_classes = tuple(
        cls
        for cls in (_load_exception_class(spec) for spec in class_specs)
        if cls is not None
    )
    ignored_patterns = tuple(
        _compile_patterns(env_tokens.get("SENTRY_IGNORED_EXCEPTION_MESSAGES", []))
    )
    log_event_level = _coerce_log_event_level(env_tokens.get("SENTRY_LOG_EVENT_LEVEL"))
    send_default_pii = _coerce_send_default_pii(
        env_tokens.get("SENTRY_SEND_DEFAULT_PII", False)
    )
    sensitive_keys = _sensitive_keys(send_default_pii=send_default_pii)

    user_hash_token = env_tokens.get("SENTRY_USER_HASH_KEY")
    # str() because an all-digit key is loaded from YAML as an int.
    user_hash_key = str(user_hash_token).encode() if user_hash_token else None
    if user_hash_key:
        app_settings.OL_OPENEDX_SENTRY_USER_HASH_KEY = user_hash_key
        # Appended, so it runs inside the authentication middleware.  Open edX
        # applies plugin settings once per settings layer (common, then
        # production), hence the membership check.
        if USER_HASH_MIDDLEWARE not in app_settings.MIDDLEWARE:
            app_settings.MIDDLEWARE.append(USER_HASH_MIDDLEWARE)

    sentry_sdk.init(
        dsn=sentry_dsn,
        environment=env_tokens.get("SENTRY_ENVIRONMENT"),
        # Performance tracing is off by default; operators opt in per deployment.
        traces_sample_rate=env_tokens.get("SENTRY_TRACES_SAMPLE_RATE", 0),
        # PII (user id/username/IP) is opt-in — FERPA-sensitive by default.
        data_collection=_data_collection(send_default_pii=send_default_pii),
        release=env_tokens.get("SENTRY_RELEASE_SPECIFIER"),
        # HTTP request bodies are NOT gated on SENTRY_SEND_DEFAULT_PII -- the SDK
        # sets request.data whenever data_collection lists incoming_request
        # bodies, in RequestExtractor.extract_into_event, and the only size
        # control is max_request_body_size, in request_body_within_bounds.  On
        # Open edX the write endpoints that actually error are xblock handler
        # POSTs, i.e. graded problem submissions, and those are routinely under
        # the 1,000 bytes that "small" still admits.  Default to "never" here;
        # operators can widen it per deployment.
        max_request_body_size=env_tokens.get(
            "SENTRY_SEND_HTTP_REQUEST_BODIES", "never"
        ),
        # Explicit LoggingIntegration: log records are breadcrumbs only
        # (event_level=None) so structlog/stdlib logs don't become duplicate,
        # noisy Sentry issues.  Uncaught exceptions are still captured by the
        # Django integration.  Operators can restore log-as-event via
        # SENTRY_LOG_EVENT_LEVEL.  level=None because sentry-sdk 3 renamed the
        # breadcrumb level to breadcrumb_level and made level the Sentry Logs
        # threshold, which defaults to INFO and has no other off switch; logs
        # already ship to Loki.
        integrations=[
            LoggingIntegration(
                level=None,
                breadcrumb_level=logging.INFO,
                event_level=log_event_level,
            ),
        ],
        before_send=partial(
            sentry_event_filter,
            ignored_classes=ignored_classes,
            ignored_patterns=ignored_patterns,
            user_hash_key=user_hash_key,
            sensitive_keys=sensitive_keys,
        ),
        # before_send does not see spans.
        before_send_span=partial(
            _scrub_span,
            sensitive_keys=sensitive_keys,
            drop_user=bool(user_hash_key),
        ),
    )
