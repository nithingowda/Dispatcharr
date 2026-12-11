"""Relay Widevine license challenges for already selected streams."""
from urllib.parse import urlencode, urlsplit

import requests
from django.core import signing
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.channels.models import Stream
from apps.m3u.drm import drm_default_profile, drm_directives
from core.http_security import post_ssrf_safe
from dispatcharr.utils import network_access_allowed

SALT = "dispatcharr.widevine-license"
LICENSE_LIMIT = 128 * 1024
KEY_DIRECTIVE = "#KODIPROP:inputstream.adaptive.license_key="
WIDEVINE_TYPE = "#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha"


def _license_url(directives):
    if WIDEVINE_TYPE not in directives:
        return None
    url = next((line[len(KEY_DIRECTIVE):] for line in directives if line.startswith(KEY_DIRECTIVE)), "")
    # Kodi also accepts pipe-delimited license settings. Those need their
    # own header and body translation, so leave them to the existing player.
    if not url or "|" in url or any(char.isspace() for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None and not parsed.fragment:
            return url
    except ValueError:
        pass
    return None


def relay_drm_source(origin, drm):
    """Keep the manifest URL and rewrite the selected stream's license URL."""
    if drm is None or not getattr(drm, "stream_id", None) or not _license_url(drm.directives):
        return drm

    token = signing.dumps(drm.stream_id, salt=SALT)
    url = origin + reverse("widevine_license") + "?" + urlencode({"stream": token})
    return drm._replace(directives=[
        KEY_DIRECTIVE + url if line.startswith(KEY_DIRECTIVE) else line
        for line in drm.directives
    ])


@csrf_exempt
@require_POST
def widevine_license(request):
    if not network_access_allowed(request, "STREAMS"):
        return HttpResponse(status=403)
    try:
        stream_id = signing.loads(request.GET.get("stream", ""), salt=SALT)
    except signing.BadSignature:
        return HttpResponse(status=404)
    if type(stream_id) is not int or not drm_default_profile():
        return HttpResponse(status=404)

    stream = (
        Stream.objects.filter(pk=stream_id)
        .exclude(m3u_account__is_active=False)
        .only("custom_properties")
        .first()
    )
    url = _license_url(drm_directives(stream.custom_properties)) if stream else None
    if not url:
        return HttpResponse(status=404)

    try:
        if int(request.META.get("CONTENT_LENGTH") or 0) > LICENSE_LIMIT:
            return HttpResponse(status=413)
        challenge = request.body
        if len(challenge) > LICENSE_LIMIT:
            return HttpResponse(status=413)

        with post_ssrf_safe(
            url,
            body=challenge,
            headers={"Content-Type": "application/octet-stream"},
            timeout=(5, 15),
            stream=True,
        ) as upstream:
            if 300 <= upstream.status_code < 400:
                return HttpResponse(status=502)
            license_response = bytearray()
            for chunk in upstream.iter_content(64 * 1024):
                license_response.extend(chunk)
                if len(license_response) > LICENSE_LIMIT:
                    return HttpResponse(status=502)
            return HttpResponse(
                bytes(license_response),
                status=upstream.status_code,
                content_type="application/octet-stream",
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
            )
    except RequestDataTooBig:
        return HttpResponse(status=413)
    except (ValueError, requests.RequestException):
        return HttpResponse(status=502)
