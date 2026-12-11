"""Relay DASH manifests and Widevine licenses for selected streams."""
from urllib.parse import urlencode, urljoin, urlsplit
from xml.etree import ElementTree

import requests
from django.core import signing
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST, require_safe

from apps.channels.models import Stream
from apps.m3u.drm import drm_default_profile, drm_directives
from core.http_security import get_with_validated_redirects, http_origin, post_ssrf_safe
from core.models import CoreSettings
from core.utils import build_absolute_uri_with_port
from dispatcharr.utils import network_access_allowed

SALT = "dispatcharr.widevine-license"
LICENSE_LIMIT = 128 * 1024
MANIFEST_LIMIT = 2 * 1024 * 1024
DASH = "urn:mpeg:dash:schema:mpd:2011"
DASHIF = "urn:dashif:dash264:2011"
CENC = "urn:mpeg:cenc:2013"
WIDEVINE_UUID = "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
KEY_DIRECTIVE = "#KODIPROP:inputstream.adaptive.license_key="
WIDEVINE_TYPE = "#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha"
DASH_DIRECTIVE = "#KODIPROP:inputstream.adaptive.manifest_type="


# Some DASH parsers compare literal element names (for example, "MPD").
# Keep DASH in the default namespace instead of emitting ns0:MPD.
ElementTree.register_namespace("", DASH)
ElementTree.register_namespace("dashif", DASHIF)
ElementTree.register_namespace("cenc", CENC)


def _trusted_private_origin():
    value = CoreSettings.get_stream_settings().get("drm_trusted_origin")
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        parsed = urlsplit(value)
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            return None
        return http_origin(value)
    except ValueError:
        return None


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


def _is_dash(url, directives):
    return (
        DASH_DIRECTIVE + "mpd" in directives
        or DASH_DIRECTIVE + "dash" in directives
        or urlsplit(url).path.endswith(".mpd")
    )


def _relay_url(origin, route, token):
    return origin + reverse(route) + "?" + urlencode({"stream": token})


def relay_drm_source(origin, drm):
    """Point the playlist at Dispatcharr's manifest and license routes."""
    if drm is None or not getattr(drm, "stream_id", None) or not _license_url(drm.directives):
        return drm

    token = signing.dumps(drm.stream_id, salt=SALT)
    license_url = _relay_url(origin, "widevine_license", token)
    manifest_url = drm.url
    if drm.manifest_matches_source and _is_dash(drm.url, drm.directives):
        manifest_url = _relay_url(origin, "widevine_manifest", token)
    return drm._replace(url=manifest_url, directives=[
        KEY_DIRECTIVE + license_url if line.startswith(KEY_DIRECTIVE) else line
        for line in drm.directives
    ])


def _get_stream(request):
    try:
        stream_id = signing.loads(request.GET.get("stream", ""), salt=SALT)
    except signing.BadSignature:
        return None
    if type(stream_id) is not int or not drm_default_profile():
        return None
    return (
        Stream.objects.filter(pk=stream_id)
        .exclude(m3u_account__is_active=False)
        .only("url", "custom_properties")
        .first()
    )


def _read_limited(upstream, limit):
    body = bytearray()
    for chunk in upstream.iter_content(64 * 1024):
        body.extend(chunk)
        if len(body) > limit:
            raise ValueError("Upstream response exceeded the body limit")
    return bytes(body)


def _rewrite_manifest(body, upstream_url, manifest_url, license_url):
    lowered = body.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered or b"\x00" in body:
        raise ValueError("Unsupported DASH XML")
    root = ElementTree.fromstring(body)
    namespace, _, name = root.tag.rpartition("}")
    if name != "MPD":
        raise ValueError("Invalid DASH manifest root")
    namespace = namespace + "}" if namespace else ""
    bases = root.findall(namespace + "BaseURL")
    if bases:
        for base in bases:
            base.text = urljoin(upstream_url, (base.text or "").strip())
    else:
        base = ElementTree.Element(namespace + "BaseURL")
        base.text = upstream_url
        root.insert(0, base)

    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if name == "Location":
            element.text = manifest_url
        elif name == "UTCTiming" and ":http-" in element.get("schemeIdUri", ""):
            element.set("value", urljoin(upstream_url, element.get("value", "")))
        elif name == "ContentProtection" and element.get("schemeIdUri", "").lower() == WIDEVINE_UUID:
            for child in list(element):
                if child.tag.rsplit("}", 1)[-1].lower() == "laurl":
                    element.remove(child)
            ElementTree.SubElement(element, f"{{{DASHIF}}}Laurl").text = license_url
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


@require_safe
def widevine_manifest(request):
    if not network_access_allowed(request, "STREAMS"):
        return HttpResponse(status=403)
    stream = _get_stream(request)
    if not stream or not stream.url:
        return HttpResponse(status=404)
    directives = drm_directives(stream.custom_properties)
    if not _license_url(directives) or not _is_dash(stream.url, directives):
        return HttpResponse(status=404)

    try:
        with get_with_validated_redirects(
            stream.url, timeout=(5, 15), max_redirects=3, stream=True,
            trusted_private_origin=_trusted_private_origin(),
        ) as upstream:
            if upstream.status_code != 200 or not upstream.url:
                return HttpResponse(status=502)
            token = request.GET["stream"]
            origin = build_absolute_uri_with_port(request, "")
            body = _rewrite_manifest(
                _read_limited(upstream, MANIFEST_LIMIT), upstream.url,
                _relay_url(origin, "widevine_manifest", token),
                _relay_url(origin, "widevine_license", token),
            )
    except (ValueError, requests.RequestException, ElementTree.ParseError):
        return HttpResponse(status=502)
    return HttpResponse(
        body, content_type="application/dash+xml",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@csrf_exempt
@require_POST
def widevine_license(request):
    if not network_access_allowed(request, "STREAMS"):
        return HttpResponse(status=403)
    stream = _get_stream(request)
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
            trusted_private_origin=_trusted_private_origin(),
        ) as upstream:
            if 300 <= upstream.status_code < 400:
                return HttpResponse(status=502)
            return HttpResponse(
                _read_limited(upstream, LICENSE_LIMIT),
                status=upstream.status_code,
                content_type="application/octet-stream",
                headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
            )
    except RequestDataTooBig:
        return HttpResponse(status=413)
    except (ValueError, requests.RequestException):
        return HttpResponse(status=502)
