"""Run ``plugin_settings`` against the installed SDK, not a mocked ``init``.

A mocked ``sentry_sdk.init`` accepts any keyword, so it cannot catch an option
the installed SDK has removed.  sentry-sdk 3.0 removed ``send_default_pii``,
and every Open edX management command then failed at settings load with
``TypeError: Unknown option 'send_default_pii'``.  These tests also pin the
privacy defaults, because sentry-sdk 3's own ``data_collection`` defaults send
user identity and cookies.
"""

import json
import logging
import types
from wsgiref.util import setup_testing_defaults

import pytest
import sentry_sdk
from django.core.handlers.wsgi import WSGIHandler
from django.db import connection
from django.db.backends.utils import CursorWrapper
from ol_openedx_sentry.settings import sentry
from sentry_sdk.integrations.django import DjangoIntegration

from . import helpers
from .helpers import RecordingTransport

CLIENT_IP = "192.0.2.1"
SESSION_COOKIE = "sessionid=not-a-real-session"
FILTERED = "[Filtered]"


@pytest.fixture
def real_init(mocker):
    """Route ``plugin_settings``'s own init kwargs into the real SDK.

    Only the transport and integration discovery change: auto-enabling
    integrations would patch whatever happens to be installed into the test
    process for the rest of the run, so Django is enabled explicitly instead.
    """
    transport = RecordingTransport()
    init = sentry_sdk.init

    def init_with_transport(**kwargs):
        kwargs["integrations"] = [*kwargs["integrations"], DjangoIntegration()]
        return init(**kwargs, transport=transport, auto_enabling_integrations=False)

    mocker.patch.object(sentry.sentry_sdk, "init", side_effect=init_with_transport)
    yield transport
    sentry_sdk.get_global_scope().set_client(None)


def _plugin_settings(**tokens):
    app_settings = types.SimpleNamespace(
        ENV_TOKENS={"SENTRY_DSN": "https://k@o0.ingest.sentry.io/0", **tokens},
        MIDDLEWARE=[],
    )
    sentry.plugin_settings(app_settings)


def _request_error_event(settings, transport):
    """Serve a failing request through ``WSGIHandler`` and return its event.

    Django's test ``Client`` bypasses ``WSGIHandler``, which is where the SDK
    attaches the request headers, environment and client IP, so it would make
    the header assertions below vacuous.  Open edX is served over WSGI.
    """
    settings.ROOT_URLCONF = helpers.__name__
    settings.MIDDLEWARE = []
    settings.ALLOWED_HOSTS = ["*"]
    environ = {
        "PATH_INFO": "/fails/",
        "REMOTE_ADDR": CLIENT_IP,
        "HTTP_COOKIE": SESSION_COOKIE,
        "HTTP_X_FORWARDED_FOR": CLIENT_IP,
        "HTTP_X_REAL_IP": CLIENT_IP,
        "HTTP_FASTLY_CLIENT_IP": CLIENT_IP,
    }
    setup_testing_defaults(environ)
    with sentry_sdk.isolation_scope():
        WSGIHandler()(environ, lambda _status, _headers: None)
    sentry_sdk.flush()
    (event,) = transport.payloads("event")
    return event


def _headers(event):
    return {key.lower(): value for key, value in event["request"]["headers"].items()}


IP_HEADERS = ("x-forwarded-for", "x-real-ip", "fastly-client-ip")


class TestPluginSettingsAgainstTheSdk:
    """``plugin_settings`` produces options the installed SDK accepts."""

    @pytest.mark.usefixtures("real_init")
    def test_default_tokens_initialize_the_client(self):
        _plugin_settings()
        assert sentry_sdk.get_client().is_active()

    @pytest.mark.usefixtures("real_init")
    def test_every_token_set_initializes_the_client(self):
        _plugin_settings(
            SENTRY_ENVIRONMENT="ci",
            SENTRY_TRACES_SAMPLE_RATE=0.5,
            SENTRY_SEND_DEFAULT_PII=True,
            SENTRY_RELEASE_SPECIFIER="edx-platform@test",
            SENTRY_SEND_HTTP_REQUEST_BODIES="small",
            SENTRY_USER_HASH_KEY="test-hash-key",  # pragma: allowlist secret
            SENTRY_LOG_EVENT_LEVEL="ERROR",
        )
        assert sentry_sdk.get_client().is_active()

    @pytest.mark.usefixtures("real_init")
    @pytest.mark.parametrize(
        ("tokens", "expected"),
        [
            (
                {},
                {
                    "user_info": False,
                    "cookies": {"mode": "off"},
                    "http_headers": {
                        "request": {
                            "mode": "denylist",
                            "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                        }
                    },
                    "http_bodies": ["incoming_request"],
                    "url_query_params": {"mode": "denylist"},
                    "graphql": {"document": False, "variables": False},
                    "gen_ai": {"inputs": False, "outputs": False},
                    "mcp": {"inputs": False, "outputs": False},
                    "database_query_data": False,
                    "queues": False,
                    "stack_frame_variables": True,
                    "frame_context_lines": 5,
                },
            ),
            (
                {"SENTRY_SEND_DEFAULT_PII": True},
                {
                    "user_info": True,
                    "cookies": {"mode": "denylist"},
                    "http_headers": {"request": {"mode": "denylist"}},
                    "http_bodies": ["incoming_request"],
                    "url_query_params": {"mode": "denylist"},
                    "graphql": {"document": True, "variables": True},
                    "gen_ai": {"inputs": True, "outputs": True},
                    "mcp": {"inputs": True, "outputs": True},
                    "database_query_data": False,
                    "queues": True,
                    "stack_frame_variables": True,
                    "frame_context_lines": 5,
                },
            ),
        ],
        ids=["pii-off", "pii-on"],
    )
    def test_resolved_data_collection(self, tokens, expected):
        """Pin the options the SDK resolves, SDK defaults included."""
        _plugin_settings(**tokens)
        assert sentry_sdk.get_client().options["data_collection"] == expected

    def test_info_logs_are_breadcrumbs_not_sentry_logs(self, real_init, caplog):
        # Open edX logs at INFO; the test runner's root logger is at WARNING,
        # where an INFO record would never reach the integration at all.
        caplog.set_level(logging.INFO, logger="ol_openedx_sentry.tests")
        _plugin_settings()
        logging.getLogger("ol_openedx_sentry.tests").info("an ordinary log line")
        sentry_sdk.capture_exception(RuntimeError("boom"))
        sentry_sdk.flush()

        assert real_init.payloads("log") == []
        (event,) = real_init.payloads("event")
        messages = [crumb.get("message") for crumb in event["breadcrumbs"]["values"]]
        assert "an ordinary log line" in messages


class TestPrivacyDefaults:
    """With ``SENTRY_SEND_DEFAULT_PII`` unset, a request error carries no identity."""

    @pytest.fixture
    def event(self, settings, real_init):
        _plugin_settings()
        return _request_error_event(settings, real_init)

    def test_no_user(self, event):
        assert "user" not in event

    def test_no_cookies(self, event):
        assert "cookies" not in event["request"]
        assert _headers(event)["cookie"] == FILTERED

    def test_client_ip_headers_are_filtered(self, event):
        headers = _headers(event)
        for header in IP_HEADERS:
            assert headers[header] == FILTERED

    def test_no_remote_addr(self, event):
        assert "REMOTE_ADDR" not in event["request"].get("env", {})


def test_client_ip_headers_are_filtered_on_request_spans(settings, real_init):
    """Header span attributes are filtered by the SDK, not by ``before_send``."""
    _plugin_settings(SENTRY_TRACES_SAMPLE_RATE=1.0)
    _request_error_event(settings, real_init)

    (attributes,) = [
        span["attributes"]
        for payload in real_init.payloads("span")
        for span in payload["items"]
        if span["name"] == "/fails/"
    ]
    for header in IP_HEADERS:
        assert attributes[f"http.request.header.{header}"]["value"] == [FILTERED]


# Built at runtime: the SDK sends source lines around each frame, and a literal
# here would reach the event through those instead of through any field.
SECRET = "-".join(("hunter2", "not", "a", "real", "value"))  # noqa: FLY002


COURSE_KEY = "course-v1:MITx+6.00x+2026_Fall"


def _fail_holding_a_secret(password, course_key):
    raise RuntimeError(len(password) + len(course_key))


class TestSecretsAreScrubbed:
    """Values under secret-like keys never leave, with PII on or off.

    sentry-sdk 2.x ran a default EventScrubber over every event; 3.x removed it
    and collects frame locals, extras and breadcrumb data unfiltered.
    """

    @pytest.fixture(params=[False, True], ids=["pii-off", "pii-on"])
    def event(self, request, real_init):
        _plugin_settings(SENTRY_SEND_DEFAULT_PII=request.param)
        with sentry_sdk.isolation_scope() as scope:
            scope.set_extra("api_key", SECRET)
            scope.set_extra("X-Api-Key", SECRET)
            scope.set_extra("x_forwarded_for", SECRET)
            sentry_sdk.add_breadcrumb(
                message="calling the provider",
                data={"token": SECRET, "request": {"password": SECRET}},
            )
            try:
                _fail_holding_a_secret(SECRET, COURSE_KEY)
            except RuntimeError as error:
                sentry_sdk.capture_exception(error)
        sentry_sdk.flush()
        (event,) = real_init.payloads("event")
        return event

    def test_secret_appears_nowhere(self, event):
        assert SECRET not in json.dumps(event)

    def test_frame_local_is_filtered(self, event):
        frames = event["exception"]["values"][0]["stacktrace"]["frames"]
        (frame,) = [f for f in frames if f["function"] == "_fail_holding_a_secret"]
        assert frame["vars"]["password"] == FILTERED

    def test_frame_local_containing_key_is_kept(self, event):
        """2.x matched whole names; 3.x's own denylist would hide this."""
        frames = event["exception"]["values"][0]["stacktrace"]["frames"]
        (frame,) = [f for f in frames if f["function"] == "_fail_holding_a_secret"]
        assert COURSE_KEY in frame["vars"]["course_key"]

    def test_extra_and_breadcrumb_data_are_filtered(self, event):
        assert event["extra"]["api_key"] == FILTERED
        assert event["extra"]["X-Api-Key"] == FILTERED
        assert event["extra"]["x_forwarded_for"] == FILTERED
        (crumb,) = [
            c
            for c in event["breadcrumbs"]["values"]
            if c.get("message") == "calling the provider"
        ]
        assert crumb["data"] == {"token": FILTERED, "request": {"password": FILTERED}}


@pytest.mark.parametrize(
    ("pii", "expected"),
    [(False, FILTERED), (True, CLIENT_IP)],
    ids=["pii-off", "pii-on"],
)
def test_ip_keys_are_filtered_only_with_pii_off(real_init, pii, expected):
    _plugin_settings(SENTRY_SEND_DEFAULT_PII=pii)
    with sentry_sdk.isolation_scope() as scope:
        scope.set_extra("ip_address", CLIENT_IP)
        scope.set_extra("Remote-Addr", CLIENT_IP)
        sentry_sdk.add_breadcrumb(category="log", data={"remoteip": CLIENT_IP})
        sentry_sdk.capture_message("client address")
    sentry_sdk.flush()

    (event,) = real_init.payloads("event")
    assert event["extra"]["ip_address"] == expected
    assert event["extra"]["Remote-Addr"] == expected
    (crumb,) = [c for c in event["breadcrumbs"]["values"] if c.get("category") == "log"]
    assert crumb["data"]["remoteip"] == expected


@pytest.mark.parametrize("pii", [False, True], ids=["pii-off", "pii-on"])
def test_span_attribute_secrets_are_filtered(real_init, pii):
    """sentry-sdk 3 streams spans past before_send; before_send_span filters them."""
    _plugin_settings(SENTRY_TRACES_SAMPLE_RATE=1.0, SENTRY_SEND_DEFAULT_PII=pii)
    with sentry_sdk.start_span(name="call the provider") as span:
        span.set_attribute("token", SECRET)
        span.set_attribute("course_key", COURSE_KEY)
    sentry_sdk.flush()

    spans = [
        span
        for payload in real_init.payloads("span")
        for span in payload["items"]
        if span["name"] == "call the provider"
    ]
    (attributes,) = [span["attributes"] for span in spans]
    assert attributes["token"]["value"] == FILTERED
    assert attributes["course_key"]["value"] == COURSE_KEY


def test_span_hook_failure_does_not_send_the_original_span(real_init, mocker):
    """sentry-sdk 3 resends the unscrubbed span when ``before_send_span`` raises."""
    _plugin_settings(SENTRY_TRACES_SAMPLE_RATE=1.0)
    mocker.patch.object(sentry, "_scrub_sensitive_keys", side_effect=RuntimeError)
    with sentry_sdk.start_span(name="call the provider") as span:
        span.set_attribute("token", SECRET)
    sentry_sdk.flush()

    (span,) = [
        span
        for payload in real_init.payloads("span")
        for span in payload["items"]
        if span["name"] == "call the provider"
    ]
    assert SECRET not in json.dumps(span)


class _NoDatabaseCursor:
    """A DB-API cursor that runs nothing, so no test database is needed."""

    def execute(self, sql, params=None):
        pass


@pytest.mark.parametrize("pii", [False, True], ids=["pii-off", "pii-on"])
def test_sql_parameters_stay_out_of_breadcrumbs(real_init, pii):
    """sentry-sdk 3 records SQL parameters in query breadcrumbs unless told not to.

    The query goes through Django's ``CursorWrapper``, which is what the SDK's
    Django integration patches.
    """
    _plugin_settings(SENTRY_SEND_DEFAULT_PII=pii)
    with sentry_sdk.isolation_scope():
        CursorWrapper(_NoDatabaseCursor(), connection).execute(
            "SELECT %s", [helpers.LEARNER_EMAIL]
        )
        sentry_sdk.capture_message("after a query")
    sentry_sdk.flush()

    (event,) = real_init.payloads("event")
    queries = [
        crumb
        for crumb in event["breadcrumbs"]["values"]
        if crumb.get("category") == "query"
    ]
    assert queries
    assert helpers.LEARNER_EMAIL not in json.dumps(event)
