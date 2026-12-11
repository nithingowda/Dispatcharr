"""Relay JioTV Go live DASH and Widevine requests through a configured origin."""
import os
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from xml.etree import ElementTree

import requests
from django.core import signing
from django.core.exceptions import RequestDataTooBig
from django.http import HttpResponse, HttpResponseForbidden, StreamingHttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt

from dispatcharr.utils import network_access_allowed

SALT = "dispatcharr.jiotv-drm-relay"
MANIFEST_LIMIT = 2 * 1024 * 1024
LICENSE_LIMIT = 128 * 1024
WIDEVINE = "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
DASHIF = "urn:dashif:dash264:2011"
PATH = re.compile(r"/[A-Za-z0-9_./~%+=-]*")
SEGMENT_NAME = re.compile(r"[A-Za-z0-9_./~+=-]+")


def _configured_provider():
    value = os.environ.get("DISPATCHARR_JIOTV_DRM_RELAY_URL", "").rstrip("/")
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname
            and parsed.username is None
            and not parsed.query
            and not parsed.fragment
            and (parsed.port is None or parsed.port > 0)
            and PATH.fullmatch(parsed.path or "/")
            and "%" not in parsed.path
            and all(part not in (".", "..") for part in parsed.path.split("/"))
        ):
            return parsed
    except ValueError:
        pass
    return None


def _same_origin(left, right):
    return (left.scheme, left.netloc) == (right.scheme, right.netloc)


def _upstream_path(provider, url):
    upstream = urlsplit(url)
    if not _same_origin(provider, upstream) or upstream.fragment:
        raise ValueError("Unexpected upstream origin")
    if not upstream.path.startswith(provider.path + "/"):
        raise ValueError("Unexpected upstream prefix")
    path = upstream.path[len(provider.path):]
    if (
        not PATH.fullmatch(path)
        or re.search(r"%(?![0-9a-fA-F]{2})|%(?:2e|2f|25|5c|00)", path, re.IGNORECASE)
        or any(part in (".", "..") for part in path.split("/"))
    ):
        raise ValueError("Invalid upstream path")
    return path, upstream.query


def _signed_url(origin, provider, kind, path, query=""):
    token = signing.dumps([provider.geturl(), kind, path, query], salt=SALT)
    url = origin + reverse("proxy:drm_relay", kwargs={"token": token})
    return url + "/manifest.mpd" if kind == "manifest" else url


def relay_drm_source(origin, drm):
    """Rewrite the live URL and license directive for the opted-in JioTV source."""
    provider = _configured_provider()
    if provider is None or drm is None:
        return drm
    manifest, directives, properties = drm
    prefix = "#KODIPROP:inputstream.adaptive."
    try:
        path, query = _upstream_path(provider, manifest)
        channel = re.fullmatch(r"/live/mpd/(\d+)", path)
        if not channel or prefix + "license_type=com.widevine.alpha" not in directives:
            return drm
        license_path = f"/live/key/{channel[1]}"
        key = prefix + "license_key="
        license_url = next((line[len(key):] for line in directives if line.startswith(key)), "")
        license_source, license_query = _upstream_path(provider, license_url)
        if license_source != license_path:
            return drm
    except ValueError:
        return drm

    quality = dict(parse_qsl(query)).get("q", "")
    query = urlencode({"q": quality}) if re.fullmatch(r"[a-zA-Z0-9_-]+", quality) else ""
    if dict(parse_qsl(license_query)).get("q", "") not in ("", quality):
        return drm
    license_relay = _signed_url(origin, provider, "license", license_path, query)
    return (
        _signed_url(origin, provider, "manifest", path, query),
        [key + license_relay if line.startswith(key) else line for line in directives],
        properties,
    )


def _request(provider, path, query, *, method="GET", headers=None, body=None):
    # The request never follows upstream redirects automatically.
    url = f"{provider.geturl()}{path}"
    if query:
        url += "?" + query
    return requests.request(
        method, url, headers=headers, data=body, stream=True, timeout=(5, 15),
        allow_redirects=False,
    )


def _limited_body(upstream, limit):
    body = bytearray()
    for chunk in upstream.iter_content(64 * 1024):
        body.extend(chunk)
        if len(body) > limit:
            raise ValueError("Upstream response too large")
    return bytes(body)


def _rewrite_manifest(raw, provider, origin, license_url, manifest_url):
    if b"<!doctype" in raw.lower() or b"<!entity" in raw.lower():
        raise ValueError("Unsupported DASH XML")
    root = ElementTree.fromstring(raw)
    if root.tag.rsplit("}", 1)[-1] != "MPD":
        raise ValueError("Expected a DASH manifest")
    has_segments = False
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1]
        if name in ("BaseURL", "Location"):
            target = urljoin(manifest_url, element.text or "")
            path, query = _upstream_path(provider, target)
            if name == "BaseURL" and not query and re.fullmatch(
                r"/render\.dash/host/[^/]+/path/[^/]+(?:/hdnea/[^/]+)?/(?:dash/)?", path,
            ):
                element.text = _signed_url(origin, provider, "segment", path, query) + "/"
                has_segments = True
            else:
                raise ValueError("Unsupported DASH URL")
        elif name == "UTCTiming" and ":http-" in element.get("schemeIdUri", ""):
            element.set("value", _signed_url(origin, provider, "clock", "/dashtime"))
        elif name == "ContentProtection" and element.get("schemeIdUri", "").lower() == WIDEVINE:
            for child in list(element):
                if child.tag.rsplit("}", 1)[-1].lower() == "laurl":
                    element.remove(child)
            ElementTree.SubElement(element, f"{{{DASHIF}}}Laurl").text = license_url
        elif name in ("SegmentTemplate", "SegmentURL", "Initialization"):
            for attr in ("media", "initialization", "index", "sourceURL"):
                target = element.get(attr)
                if target:
                    target_path = urlsplit(target)
                    if target_path.scheme or target.startswith("/") or ".." in target_path.path.split("/"):
                        raise ValueError("Unsupported DASH segment URL")
    if not has_segments:
        raise ValueError("Expected JioTV Go segment base URLs")
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def _relay_manifest(provider, path, query):
    channel = re.fullmatch(r"/live/mpd/(\d+)", path)
    if not channel:
        return HttpResponse(status=404)
    manifest_url = f"{provider.geturl()}{path}"
    with _request(provider, path, query) as initial:
        if initial.status_code not in (301, 302, 307, 308):
            return HttpResponse(status=502)
        location = initial.headers.get("Location")
        if not location:
            return HttpResponse(status=502)
        manifest_url = urljoin(manifest_url, location)
        render_path, render_query = _upstream_path(provider, manifest_url)
        if render_path != "/render.mpd":
            return HttpResponse(status=502)
    with _request(provider, render_path, render_query) as upstream:
        if upstream.status_code != 200:
            return HttpResponse(status=502)
        body = _limited_body(upstream, MANIFEST_LIMIT)
    # Relative links keep the playlist's externally visible origin, even
    # when Dispatcharr itself is behind a TLS reverse proxy.
    license_url = _signed_url("", provider, "license", f"/live/key/{channel[1]}", query)
    rewritten = _rewrite_manifest(body, provider, "", license_url, manifest_url)
    return HttpResponse(rewritten, content_type="application/dash+xml")


def _relay_bytes(request, provider, kind, path, query, tail):
    if kind == "license":
        if tail or not re.fullmatch(r"/live/key/\d+", path):
            return HttpResponse(status=404)
        if request.method != "POST":
            return HttpResponse(status=405, headers={"Allow": "POST"})
        if int(request.META.get("CONTENT_LENGTH") or 0) > LICENSE_LIMIT:
            return HttpResponse(status=413)
        body = request.body
        if len(body) > LICENSE_LIMIT:
            return HttpResponse(status=413)
        with _request(provider, path, query, method="POST", body=body, headers={
            "Content-Type": "application/octet-stream",
        }) as upstream:
            if 300 <= upstream.status_code < 400:
                return HttpResponse(status=502)
            return HttpResponse(
                _limited_body(upstream, LICENSE_LIMIT),
                status=upstream.status_code,
                content_type="application/octet-stream",
            )
    if request.method not in ("GET", "HEAD"):
        return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
    if kind == "segment":
        if not tail or not SEGMENT_NAME.fullmatch(tail) or any(
            part in ("", ".", "..") for part in tail.split("/")
        ):
            return HttpResponse(status=404)
        path += tail
        # JioTV Go also accepts host/path query overrides. Never forward
        # player-supplied query parameters to the provider.
    elif kind != "clock" or tail or path != "/dashtime":
        return HttpResponse(status=404)
    headers = {"Accept-Encoding": "identity"}
    if request.headers.get("Range"):
        headers["Range"] = request.headers["Range"]
    upstream = _request(provider, path, query, method=request.method, headers=headers)
    if 300 <= upstream.status_code < 400:
        upstream.close()
        return HttpResponse(status=502)

    # iter_content is a bound generator and the response object is separately
    # registered as a closer, including when the viewer disconnects mid-body.
    content_type = upstream.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if kind == "clock":
        content_type = "text/plain"
    elif not content_type.startswith(("audio/", "video/")):
        content_type = "application/octet-stream"
    response = StreamingHttpResponse(
        upstream.iter_content(64 * 1024), status=upstream.status_code,
        content_type=content_type,
    )
    response._resource_closers.append(upstream.close)
    for name in ("Content-Range", "Accept-Ranges"):
        if name in upstream.headers:
            response[name] = upstream.headers[name]
    return response


@csrf_exempt
def drm_relay(request, token, tail=""):
    provider = _configured_provider()
    if provider is None:
        return HttpResponse(status=404)
    if not network_access_allowed(request, "STREAMS"):
        return HttpResponseForbidden()
    try:
        origin, kind, path, query = signing.loads(token, salt=SALT)
        if origin != provider.geturl():
            return HttpResponse(status=404)
        if kind == "manifest":
            if tail != "manifest.mpd":
                return HttpResponse(status=404)
            if request.method not in ("GET", "HEAD"):
                return HttpResponse(status=405, headers={"Allow": "GET, HEAD"})
            response = _relay_manifest(provider, path, query)
        else:
            response = _relay_bytes(request, provider, kind, path, query, tail)
    except signing.BadSignature:
        return HttpResponse(status=404)
    except RequestDataTooBig:
        return HttpResponse(status=413)
    except (requests.RequestException, ElementTree.ParseError, ValueError):
        return HttpResponse(status=502)

    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
