"""
Find a video's original upload on OVS CloudFront.

OVS keeps each original in its main bucket as ``<hexkey>/video<ext>`` and
serves that bucket through CloudFront, the same host its transcoded files
(the VAL URLs) come from. So no OVS bucket access is needed: the original is
read over HTTPS, and the extension is found with HEAD requests.
"""

import logging
import re

import requests

logger = logging.getLogger(__name__)

OVS_TRANSCODED = re.compile(r"^(https://[^/]+)/transcoded/([0-9a-f]{32})/")
# Extensions OVS accepts for uploads, most common first.
# OVS keeps the uploaded extension's case (video.MOV), so try both.
_EXTENSIONS = (".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".mpg")
ORIGINAL_EXTENSIONS = (*_EXTENSIONS, *(e.upper() for e in _EXTENSIONS))
HEAD_TIMEOUT_S = 10
HTTP_OK = 200


def find_original_url(
    urls: list[str | None], session: requests.Session | None = None
) -> str | None:
    """
    Return the HTTPS URL of the OVS original for a video, or None.

    ``urls`` are the video's VAL URLs; the first one served from OVS's
    ``/transcoded/<hexkey>/`` path gives the CloudFront host and video key.
    Network errors count as "not found", so the caller falls back to the
    transcoded mp4 rather than failing the dub.
    """
    match = next(filter(None, (OVS_TRANSCODED.match(u or "") for u in urls)), None)
    if not match:
        return None
    host, hexkey = match.groups()
    session = session or requests.Session()
    for extension in ORIGINAL_EXTENSIONS:
        url = f"{host}/{hexkey}/video{extension}"
        try:
            response = session.head(url, timeout=HEAD_TIMEOUT_S, allow_redirects=False)
        except requests.RequestException as error:
            logger.warning("Could not check OVS original %s: %s", url, error)
            return None
        if response.status_code == HTTP_OK:
            return url
    return None
