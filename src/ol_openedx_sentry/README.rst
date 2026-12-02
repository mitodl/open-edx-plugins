OL OpenedX Sentry
#################

A Django app plugin that configures the `Sentry <https://sentry.io/>`_ SDK for
Open edX (both the LMS and the CMS). The plugin initializes the SDK from
``ENV_TOKENS`` when a DSN is present; when no DSN is configured it is a complete
no-op, so it is safe to install everywhere and enable per deployment.

On top of a bare ``sentry_sdk.init``, the plugin adds a fail-open ``before_send``
filter that drops operator-configured exception types and message regexes,
stamps OpenTelemetry trace context onto every event so Sentry issues correlate
with the structured logs shipped by ``ol_openedx_logging``, and configures the
``LoggingIntegration`` so ordinary log records do not turn into duplicate,
noisy Sentry issues.


Version Compatibility
======================

For this plugin's compatibility with Open edX, see the
`Open edX Release Compatibility table <../../docs#open-edx-release-compatibility>`_.

Installation
============

Install the wheel into the LMS/CMS Python environment:

.. code-block:: bash

    pip install ol-openedx-sentry

or, with `uv <https://docs.astral.sh/uv/>`_:

.. code-block:: bash

    uv pip install ol-openedx-sentry

The plugin registers itself through the Open edX plugin system via the
``lms.djangoapp`` and ``cms.djangoapp`` entry points. There is no need to edit
``INSTALLED_APPS`` or wire up settings by hand; the plugin's ``plugin_settings``
hook runs automatically during settings resolution and initializes Sentry when a
DSN is present.


Configuration
=============

All configuration is read from ``ENV_TOKENS`` (typically populated from your
deployment's ``lms.yml`` / ``cms.yml`` or equivalent). ``SENTRY_DSN`` is the
master switch: if it is empty or unset, no other setting is read and the SDK is
never initialized.

.. list-table::
   :header-rows: 1
   :widths: 30 15 55

   * - ``ENV_TOKENS`` key
     - Default
     - Meaning
   * - ``SENTRY_DSN``
     - ``""``
     - Sentry Data Source Name. Required to enable the plugin. When empty the
       plugin is a no-op and nothing else below is read.
   * - ``SENTRY_ENVIRONMENT``
     - ``None``
     - Sentry environment name (e.g. ``production``, ``staging``). Passed
       straight to ``sentry_sdk.init(environment=...)``.
   * - ``SENTRY_TRACES_SAMPLE_RATE``
     - ``0``
     - Performance-tracing sample rate (0.0-1.0). ``0`` disables performance
       tracing; operators opt in per deployment.
   * - ``SENTRY_RELEASE_SPECIFIER``
     - ``None``
     - Release identifier, passed to ``sentry_sdk.init(release=...)`` for
       associating events with a build.
   * - ``SENTRY_SEND_HTTP_REQUEST_BODIES``
     - ``"never"``
     - Maps to the SDK's ``max_request_body_size`` (``"never"``, ``"small"``,
       ``"medium"``, ``"always"``). Request bodies are *not* gated on
       ``SENTRY_SEND_DEFAULT_PII`` -- the plugin always lists incoming request
       bodies in ``data_collection`` and this is the only control -- so it
       defaults to ``"never"``. ``"small"`` still admits 1,000-byte bodies, which is
       enough for a graded xblock submission; operators opt in per
       deployment.
   * - ``SENTRY_SEND_DEFAULT_PII``
     - ``False``
     - When ``True``, attaches identifying data (user id, username, client IP)
       to events. Off by default for FERPA/privacy reasons; operators opt in
       per deployment. sentry-sdk 3 has no ``send_default_pii`` option, so the
       plugin translates this into the SDK's ``data_collection`` setting. Off,
       it withholds what ``send_default_pii=False`` withheld in sentry-sdk 2:
       user identity and client IP, cookies, the proxy headers that carry the
       client IP (any name containing ``forwarded``, ``-ip``, ``remote-``,
       ``via`` or ``-user``, which covers ``X-Forwarded-For``, ``X-Real-IP``
       and ``Fastly-Client-IP``), database query parameters (SQL, Redis and
       other database integrations), Celery task arguments, GraphQL documents
       and variables, and LLM prompts and responses. On, it uses the SDK's
       defaults, except that only incoming request bodies are collected, so
       GraphQL response bodies are not sent, and database query parameters
       are still withheld. sentry-sdk 3 would otherwise put SQL parameters in
       query breadcrumbs, which sentry-sdk 2 did not do; Redis and pymongo
       arguments, which sentry-sdk 2 sent with PII on, are withheld too.
       Secret-like keys are filtered either way; see the behavior notes. Only
       a boolean is honored: any other value, including the string
       ``"false"``, is logged and leaves PII off.
   * - ``SENTRY_USER_HASH_KEY``
     - unset
     - Secret key for the hashed user id. When set, the plugin appends
       ``SentryUserHashMiddleware`` to ``MIDDLEWARE`` and every event from an
       authenticated request carries ``user.id`` = the first 16 hex characters
       of ``HMAC-SHA256(key, user primary key)``, and no other user field. See
       the behavior note below before setting or rotating it.
   * - ``SENTRY_IGNORED_EXCEPTION_CLASSES``
     - ``[]``
     - List of dotted import paths (e.g. ``requests.exceptions.HTTPError``) or
       builtin names (e.g. ``ValueError``) of exception classes to drop.
       Matching uses ``issubclass``, so subclasses are dropped too. Paths that
       cannot be resolved to a ``BaseException`` subclass are logged and
       skipped, never blackholing reporting.
   * - ``SENTRY_IGNORED_EXCEPTION_MESSAGES``
     - ``[]``
     - List of regexes matched with ``re.search`` against the exception message
       *and* against log-only event messages. Each entry may be a single string
       or a list/tuple of strings (each element is treated as its own pattern,
       which tolerates configs that split a message into adjacent YAML
       fragments). Invalid regexes are logged and skipped.
   * - ``SENTRY_LOG_EVENT_LEVEL``
     - ``None``
     - Controls ``LoggingIntegration.event_level``. The default of ``None``
       means log records never become standalone Sentry issues (they remain
       breadcrumbs only). Set to a level name such as ``"ERROR"`` to restore
       log-as-event capture. An unrecognized value is logged and treated as
       ``None``.

Example ``ENV_TOKENS`` fragment:

.. code-block:: yaml

    SENTRY_DSN: "https://examplekey@o0.ingest.sentry.io/0"
    SENTRY_ENVIRONMENT: "production"
    SENTRY_RELEASE_SPECIFIER: "edx-platform@2026.07.15"
    SENTRY_TRACES_SAMPLE_RATE: 0.05
    SENTRY_SEND_DEFAULT_PII: false
    SENTRY_USER_HASH_KEY: "<from your secret store>"
    SENTRY_IGNORED_EXCEPTION_CLASSES:
      - "django.http.Http404"
      - "requests.exceptions.HTTPError"
    SENTRY_IGNORED_EXCEPTION_MESSAGES:
      - "Broken pipe"
      - "Connection reset by peer"


Behavior notes / design decisions
=================================

**``before_send`` is fail-open.** The event filter drops events whose raised
exception is a subclass of an ignored class, or whose message matches an ignored
regex. If the filter itself raises for any reason, the error is logged and the
event is returned rather than dropped. A bug in filtering can never silently
blackhole error reporting. The privacy controls (the hashed user, the
secret-key filter below and the Postgres ``DETAIL`` scrub) are the exception.
They run before anything else can raise, so a fail-open return is still a
scrubbed event, and if one of them raises, the error is logged and the event is
dropped. A privacy control that fails open is not one. Relatedly, ignored classes and
message regexes are resolved and compiled once at init time (not per event), so
a bad import path or invalid regex is reported once and skipped rather than
raising inside ``before_send``.

**Values under secret-like keys are filtered.** sentry-sdk 2 ran a default
``EventScrubber`` that replaced the values of keys such as ``password``,
``token``, ``api_key``, ``session`` and ``authorization`` with ``[Filtered]``
in request data, extras, breadcrumb data, stack-frame locals and span data.
sentry-sdk 3 removed it. The plugin restores it in ``before_send``, for the same
keys anywhere in the event, nested values included, and in
``before_send_span`` for span attributes, which ``before_send`` never sees in
sentry-sdk 3. Names are matched whole, as in
sentry-sdk 2. The plugin does not use ``data_collection``'s
``stack_frame_variables`` denylist because it matches any part of a name and
includes ``key``, which would hide ``course_key`` and ``usage_key``.
``x_forwarded_for`` is filtered in both modes, as in sentry-sdk 2.70. With
``SENTRY_SEND_DEFAULT_PII`` off, ``ip_address``, ``remote_addr`` and
``x_real_ip`` are filtered too, as in sentry-sdk 2, and so is ``remoteip``,
which edx-platform attaches to log records and which therefore reaches log
breadcrumbs. A client IP inside a log message string is not filtered.

**Query parameters are filtered by sentry-sdk 3's own denylist.** sentry-sdk 3
replaces the value of any query parameter whose name contains one of its
built-in terms (``key``, ``sid``, ``token``, ``session`` and others) with
``[Filtered]``, in the event's ``query_string`` and in the ``http.query`` and
``url.full`` span attributes, with PII on or off. That includes ``course_key``
and ``usage_key``. No ``data_collection`` setting avoids it (``allowlist`` mode
applies the same built-in terms), while sentry-sdk 2 sent query strings
unfiltered. Keys in the URL path are not affected.

**LoggingIntegration is configured explicitly with ``event_level=None``.**
sentry-sdk 2 promoted ``ERROR``-and-above log records into standalone issues by
default (sentry-sdk 3 defaults ``event_level`` to ``None``). Because Open edX
(via ``ol_openedx_logging``) emits structured structlog/stdlib logs heavily,
that produced duplicate and noisy Sentry issues. This plugin therefore installs
``LoggingIntegration(level=None, breadcrumb_level=INFO, event_level=None)`` so
log records become breadcrumbs only. Uncaught exceptions
are still captured by the Django integration, so real errors are not lost.
Operators who want the old log-as-event behavior can set
``SENTRY_LOG_EVENT_LEVEL``.

**OpenTelemetry trace context is stamped onto every event.** When a valid,
recording span is active, the event filter tags each event with ``trace_id`` and
``span_id`` using the same formatting that ``ol_openedx_logging`` applies to its
structured logs. Sentry issues and the corresponding logs in Loki therefore
correlate on identical values. ``opentelemetry`` is a soft dependency: if it is
not installed (or there is no active recording span) the tagging is simply
skipped. The plugin deliberately does not import ``ol_openedx_logging`` so the
two plugins stay independent.

**``SENTRY_USER_HASH_KEY`` restores "users affected" without identity.** With
``SENTRY_SEND_DEFAULT_PII`` off the SDK attaches no user to an event, so Sentry
cannot count the users an issue affects or rank issues by impact. Turning the
flag on is a poor way to get that back: besides user id, email and username it
sends the client IP, the whole cookie jar (session ids and JWT cookies included)
and unredacted ``Authorization`` headers. Setting ``SENTRY_USER_HASH_KEY``
instead sends one field, ``user.id``, holding a keyed hash of the user's
primary key.

* The key is the privacy property. User primary keys are small sequential
  integers, so anyone holding the key can enumerate them and reverse every
  hash. Keep it in a secret store, one key per deployment, and never in an
  image or in plain configuration.
* The LMS and the CMS of one deployment share a user table, so give them the
  same key and a user hashes to the same id in both.
* Rotating the key makes every user look new. Unique-user counts are
  discontinuous across a rotation, so rotate deliberately.
* The user is read when an event is sent, not when the request arrives, so
  requests that DRF authenticates inside the view (JWT, OAuth2) are covered.
* With the key set, an event's ``user`` is either the hashed id or absent. The
  plugin removes whatever user the SDK attached before it looks for one to
  hash. Events sent where no user can be read carry none: anonymous requests,
  Celery tasks, code running outside the plugin's middleware (an outer
  middleware, a streaming response body), or a request whose user can't be
  loaded.
* Performance spans carry no user. A request's spans can finish after the
  plugin's middleware has returned, so the plugin only removes the SDK's
  ``user.*`` attributes from them. The hashed id is on error events.
* That holds if ``SENTRY_SEND_DEFAULT_PII`` is also on, but cookies, headers
  and the ``REMOTE_ADDR`` request field are still governed by that flag. Leave
  it off.

**Sentry's structured Logs feature is intentionally left OFF.** In sentry-sdk 3
the ``LoggingIntegration``'s ``level`` option is the Sentry Logs threshold and
defaults to ``INFO``, with no separate switch, so the plugin passes
``level=None``. Application logs
already ship to Loki via ``ol_openedx_logging``, so enabling Sentry Logs would
double-ingest the same records. Sentry is used for error and (optionally)
performance data; Loki remains the system of record for logs.
