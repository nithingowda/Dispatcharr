"""Relay JioTV-Go DASH playback without publishing its upstream URLs."""

import os
import re
import secrets
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree

import requests
from django.core.cache import cache
from django.http import HttpResponse, StreamingHttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from apps.m3u.drm import drm_default_profile
from dispatcharr.utils import get_client_ip, network_access_allowed

TOKEN_TTL = 7 * 24 * 60 * 60
MEDIA_TTL = 30 * 60
MAX_METADATA = 2 * 1024 * 1024
LICENSE_PROPERTY = "#KODIPROP:inputstream.adaptive.license_key="
WIDEVINE_PROPERTY = "#KODIPROP:inputstream.adaptive.license_type=com.widevine.alpha"
DASH_NS = "urn:mpeg:dash:schema:mpd:2011"
LIVE_MANIFEST = re.compile(r"/live/mpd/([0-9]+)")
MEDIA_BASE = re.compile(r"/render\.dash/host/[^/]+/path/[^/]+(?:/hdnea/[^/]+)?/(?:dash/)?")


def _origin(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"} and parts.hostname
            and parts.username is None and parts.password is None
        ):
            return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def relay_origin():
    return _origin(os.environ.get("DISPATCHARR_DRM_JIOTV_ORIGIN", ""))


def _store(kind, value, ttl):
    token = secrets.token_urlsafe(24)
    cache.set(f"drm-relay:{kind}:{token}", value, ttl)
    return token


def relay_playlist_entry(request, base_url, source, origin):
    manifest, directives = source
    if not origin or _origin(manifest) != origin:
        return source
    match = LIVE_MANIFEST.fullmatch(urlsplit(manifest).path)
    licenses = [line[len(LICENSE_PROPERTY):] for line in directives if line.startswith(LICENSE_PROPERTY)]
    if not match or WIDEVINE_PROPERTY not in directives or len(licenses) != 1:
        return None

    license_url = licenses[0]
    if _origin(license_url) != origin or urlsplit(license_url).path != f"/live/key/{match[1]}":
        return None

    client_ip = get_client_ip(request)
    if not client_ip:
        return None
    token = _store("session", (manifest, license_url, client_ip), TOKEN_TTL)
    url = reverse("output:drm-relay", kwargs={"token": token, "resource": "manifest.mpd"})
    license_path = reverse("output:drm-relay", kwargs={"token": token, "resource": "license"})
    return base_url + url, [
        LICENSE_PROPERTY + base_url + license_path if line.startswith(LICENSE_PROPERTY) else line
        for line in directives
    ]


def _upstream(method, url, origin, *, redirect_path=None, headers=None, data=None):
    for _ in range(3):
        if _origin(url) != origin:
            raise ValueError("Unexpected DRM upstream origin")
        response = requests.request(
            method, url, headers=headers, data=data,
            timeout=(5, 20), stream=True, allow_redirects=False,
        )
        if response.status_code < 300 or response.status_code >= 400:
            return response
        location = response.headers.get("Location", "")
        response.close()
        url = urljoin(url, location)
        if not location or redirect_path is None or urlsplit(url).path != redirect_path:
            raise ValueError("Unexpected DRM upstream redirect")
    raise ValueError("Too many DRM upstream redirects")


def _read_metadata(response):
    data = bytearray()
    for chunk in response.iter_content(65536):
        data.extend(chunk)
        if len(data) > MAX_METADATA:
            raise ValueError("DRM metadata exceeds maximum size")
    return bytes(data)


def _relative_media_path(value):
    path = unquote(value)
    return (
        path and not path.startswith("/") and not any(c in path for c in "\\:%?#\x00")
        and all(part not in {"", ".", ".."} for part in path.split("/"))
    )


def _rewrite_manifest(xml, upstream_url, origin, client_ip):
    if re.search(rb"<!\s*(DOCTYPE|ENTITY)", xml, re.IGNORECASE) or b"\x00" in xml:
        raise ValueError("Unsupported DASH XML")
    document = ElementTree.fromstring(xml)
    if document.tag != f"{{{DASH_NS}}}MPD":
        raise ValueError("Unexpected DASH manifest")
    bases = list(document.iter(f"{{{DASH_NS}}}BaseURL"))
    parents = {child: parent for parent in document.iter() for child in parent}
    if not bases or any(
        parents[base].tag not in {document.tag, f"{{{DASH_NS}}}Period"}
        for base in bases
    ):
        raise ValueError("Unsupported DASH base URLs")
    if any(parents[base] is document for base in bases) and any(
        parents[base] is not document for base in bases
    ):
        raise ValueError("Unsupported nested DASH base URLs")

    for element in document.iter():
        tag = element.tag.rsplit("}", 1)[-1]
        if tag in {"Location", "PatchLocation"}:
            raise ValueError("Unsupported DASH redirect")
        for name, value in element.attrib.items():
            attribute = name.rsplit("}", 1)[-1]
            if attribute in {"href", "base"}:
                raise ValueError("Unsupported DASH link")
            if attribute in {"media", "initialization", "index", "sourceURL"} and not _relative_media_path(value):
                raise ValueError("Unsupported DASH segment reference")
            if attribute.lower() in {"licenseurl", "laurl"}:
                raise ValueError("Unsupported embedded DASH license URL")
        if tag.lower() == "laurl" and (element.text or "").strip():
            raise ValueError("Unsupported embedded DASH license URL")

    for base_node in bases:
        base = urljoin(upstream_url, (base_node.text or "").strip())
        parts = urlsplit(base)
        if _origin(base) != origin or not MEDIA_BASE.fullmatch(parts.path) or parts.query or parts.fragment:
            raise ValueError("Unexpected DASH media base")
        token = _store("media", (base, client_ip), MEDIA_TTL)
        sample = reverse("output:drm-relay-media", kwargs={"token": token, "path": "segment"})
        base_node.text = sample.removesuffix("segment")

    for timing in document.iter(f"{{{DASH_NS}}}UTCTiming"):
        scheme = timing.get("schemeIdUri", "")
        if ":http-" not in scheme:
            if ":direct:" not in scheme:
                raise ValueError("Unsupported DASH timing scheme")
            continue
        url = urljoin(upstream_url, timing.get("value", ""))
        if _origin(url) != origin or urlsplit(url).path != "/dashtime":
            raise ValueError("Unexpected DASH timing endpoint")
        token = _store("clock", (url, client_ip), MEDIA_TTL)
        timing.set("value", reverse("output:drm-relay", kwargs={"token": token, "resource": "clock"}))

    ElementTree.register_namespace("", DASH_NS)
    return ElementTree.tostring(document, encoding="utf-8", xml_declaration=True)


def _session(request, kind, token):
    if not network_access_allowed(request, "M3U_EPG") or not network_access_allowed(request, "STREAMS"):
        return None
    record = cache.get(f"drm-relay:{kind}:{token}")
    if not record or record[-1] != get_client_ip(request) or drm_default_profile() is None:
        return None
    return record


def _private(response):
    response["Cache-Control"] = "private, no-store"
    return response


@csrf_exempt
@require_http_methods(["GET", "POST"])
def drm_relay(request, token, resource):
    origin = relay_origin()
    kind = "clock" if resource == "clock" else "session"
    session = _session(request, kind, token) if origin else None
    if session is None:
        return HttpResponse(status=404)
    try:
        if resource == "clock":
            if request.method != "GET":
                return HttpResponse(status=405)
            with _upstream("GET", session[0], origin) as response:
                if response.status_code != 200:
                    return HttpResponse(status=502)
                return _private(HttpResponse(_read_metadata(response), content_type="text/plain"))

        manifest, license_url, client_ip = session
        if resource == "license" and request.method == "POST":
            # Bound the request even when the caller omits Content-Length.
            challenge = request.read(MAX_METADATA + 1)
            if len(challenge) > MAX_METADATA:
                return HttpResponse(status=413)
            with _upstream("POST", license_url, origin, data=challenge, headers={
                "Content-Type": request.content_type or "application/octet-stream",
            }) as response:
                if response.status_code != 200:
                    return HttpResponse(status=502)
                body = _read_metadata(response)
                return _private(HttpResponse(body, content_type="application/octet-stream"))

        if resource == "manifest.mpd" and request.method == "GET":
            with _upstream("GET", manifest, origin, redirect_path="/render.mpd") as response:
                if response.status_code != 200:
                    return HttpResponse(status=502)
                body = _rewrite_manifest(_read_metadata(response), response.url, origin, client_ip)
                return _private(HttpResponse(body, content_type="application/dash+xml"))
    except (requests.RequestException, ValueError, ElementTree.ParseError):
        return HttpResponse(status=502)
    return HttpResponse(status=405)


class _MediaBody:
    def __init__(self, response):
        self.response = response

    def __iter__(self):
        return self.response.iter_content(65536)

    def close(self):
        self.response.close()


@require_http_methods(["GET", "HEAD"])
def drm_relay_media(request, token, path):
    origin = relay_origin()
    session = _session(request, "media", token) if origin else None
    if session is None or not _relative_media_path(path):
        return HttpResponse(status=404)
    base, _ = session
    headers = {"Accept-Encoding": "identity"}
    byte_range = request.headers.get("Range", "")
    if re.fullmatch(r"bytes=(?:[0-9]+-[0-9]*|-[0-9]+)", byte_range):
        headers["Range"] = byte_range
    try:
        upstream = _upstream(request.method, urljoin(base, path), origin, headers=headers)
    except (requests.RequestException, ValueError):
        return HttpResponse(status=502)
    if upstream.status_code not in {200, 206}:
        status = 416 if upstream.status_code == 416 else 502
        upstream.close()
        return HttpResponse(status=status)

    response = StreamingHttpResponse(
        _MediaBody(upstream), status=upstream.status_code, content_type="application/octet-stream",
    )
    for header in ("Content-Range", "Accept-Ranges"):
        if header in upstream.headers:
            response[header] = upstream.headers[header]
    if "Content-Length" in upstream.headers and not upstream.headers.get("Content-Encoding"):
        response["Content-Length"] = upstream.headers["Content-Length"]
    return _private(response)
