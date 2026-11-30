"""Test doubles shared by the ol_openedx_sentry test suites.

Also a URLconf: tests that serve a request through Django point
``ROOT_URLCONF`` at this module to reach ``failing_view``.
"""

import types

from django.urls import path
from sentry_sdk.transport import Transport

USER_PK = 4217
LEARNER_EMAIL = "learner@example.invalid"
LEARNER_USERNAME = "learner-username"


class RecordingTransport(Transport):
    """Collect every outgoing envelope item instead of sending it."""

    def __init__(self):
        super().__init__()
        self.items = []

    def capture_envelope(self, envelope):
        self.items.extend(envelope.items)

    def payloads(self, item_type):
        """Return the JSON payloads of the captured items of one type."""
        return [item.payload.json for item in self.items if item.type == item_type]

    @property
    def events(self):
        """The captured error events."""
        return self.payloads("event")


def learner():
    """Return an authenticated user stub with identifying fields set."""
    return types.SimpleNamespace(
        pk=USER_PK,
        is_authenticated=True,
        email=LEARNER_EMAIL,
        username=LEARNER_USERNAME,
        get_username=lambda: LEARNER_USERNAME,
    )


def failing_view(request):
    """Authenticate as the learner, then fail, as a view erroring mid-request."""
    request.user = learner()
    raise RuntimeError("boom")  # noqa: EM101


urlpatterns = [path("fails/", failing_view)]
