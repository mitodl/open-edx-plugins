"""Where a request came from, for audit events."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.http import HttpRequest


def request_addresses(request: HttpRequest | None) -> dict[str, str | None]:
    """Return the request's addresses, or ``None`` values without a request.

    ``x_forwarded_for`` is the whole header, unparsed: a client can put its own values
    first, and only the ones our proxies add at the end can be trusted.
    """
    meta = request.META if request else {}
    return {
        "remote_addr": meta.get("REMOTE_ADDR"),
        "x_forwarded_for": meta.get("HTTP_X_FORWARDED_FOR"),
    }
