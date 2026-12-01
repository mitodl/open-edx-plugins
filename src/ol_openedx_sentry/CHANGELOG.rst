Change Log
##########

..
   All enhancements and patches to ol_openedx_sentry will be documented
   in this file.  It adheres to the structure of https://keepachangelog.com/ ,
   but in reStructuredText instead of Markdown (for ease of incorporation into
   Sphinx documentation and the PyPI description).

   This project adheres to Semantic Versioning (https://semver.org/).

.. There should always be an "Unreleased" section for changes pending release.

Unreleased
**********

*

[0.7.0] - 2026-11-30
********************

Changed
=======

* Require ``sentry-sdk>=3.0.2,<4``. The next major release is excluded until
  this plugin is checked against it, because 3.0 removed ``send_default_pii``,
  so the plugin's ``sentry_sdk.init`` call raised ``TypeError`` at settings
  load.
* ``SENTRY_SEND_DEFAULT_PII`` now sets the SDK's ``data_collection`` option,
  which replaced ``send_default_pii`` in sentry-sdk 3. With it off, the
  plugin withholds the same categories of data as sentry-sdk 2: user and
  client IP, cookies, client-IP proxy headers (``Fastly-Client-IP`` too,
  which sentry-sdk 2 sent), database query parameters, Celery task arguments,
  GraphQL documents and variables, and LLM inputs and outputs. sentry-sdk 3
  filters some of them differently (headers by substring, Celery arguments
  omitted rather than ``[Filtered]``), and its own defaults collect all of
  them. Database query parameters are withheld with it on too, because
  sentry-sdk 3 would put SQL parameters in query breadcrumbs, which
  sentry-sdk 2 did not. That also stops the Redis and pymongo arguments
  sentry-sdk 2 sent with PII on.
* ``SENTRY_SEND_DEFAULT_PII`` must be a boolean. Any other value is logged
  and leaves PII off. Previously any truthy value, including a quoted
  ``"false"``, turned PII on.
* Values under secret-like keys (``password``, ``token``, ``api_key``,
  ``session`` and the rest of sentry-sdk 2's default denylist) are replaced
  with ``[Filtered]`` again, with PII on or off. sentry-sdk 3 removed the
  default ``EventScrubber`` that did this, so ``before_send`` now filters
  those keys anywhere in the event, including stack-frame locals, extras,
  breadcrumb data and request bodies, and ``before_send_span`` filters them in
  span attributes (sending the span with no attributes if that fails). Names
  are matched whole, as in sentry-sdk 2, so locals such as ``course_key`` stay
  visible.
* ``LoggingIntegration`` passes ``level=None`` and ``breadcrumb_level=INFO``.
  sentry-sdk 3 renamed the breadcrumb threshold to ``breadcrumb_level`` and
  made ``level`` the Sentry Logs threshold, so the old ``level=INFO`` would
  have sent every INFO record to Sentry Logs.
* With ``SENTRY_USER_HASH_KEY`` set, the SDK's user is removed from spans by
  ``before_send_span``. sentry-sdk 3 removed ``before_send_transaction``.

[0.6.2] - 2026-11-24
********************

Fixed
=====

* Cap ``sentry-sdk`` below 3. sentry-sdk 3.0.0 removed the ``send_default_pii``
  option, so ``sentry_sdk.init`` raised ``TypeError: Unknown option
  'send_default_pii'`` at settings load.
