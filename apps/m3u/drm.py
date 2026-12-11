import re
from typing import NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

#It checks whether DRM passthrough is enabled and whether the default and channel stream profiles allow it. It then returns the original provider URL and #KODIPROP DRM directives from the same stream, while respecting the user’s allowed M3U profiles.
from core.models import CoreSettings, StreamProfile


def drm_default_profile():
    settings = CoreSettings.get_stream_settings()
    profile_id = settings.get("default_stream_profile")
    if settings.get("drm_passthrough") is not True or not profile_id:
        return None

    profile = StreamProfile.objects.filter(pk=profile_id).first()
    if profile and (profile.is_proxy() or profile.is_redirect()):
        return profile
    return None


def drm_directives(properties):
    if not isinstance(properties, dict):
        return []
    directives = properties.get("kodi_props")
    if not isinstance(directives, list):
        return []
    directives = [
        line for line in directives
        if isinstance(line, str)
        and line.startswith("#KODIPROP:inputstream.adaptive.")
        and "\n" not in line and "\r" not in line
    ]
    if any(line.split("=", 1)[0].startswith((
        "#KODIPROP:inputstream.adaptive.license_",
        "#KODIPROP:inputstream.adaptive.drm",
    )) for line in directives):
        return directives
    return []


class DRMSource(NamedTuple):
    url: str
    directives: list[str]
    properties: dict
    stream_id: int
    manifest_matches_source: bool = True


def drm_source(channel, default_profile, allowed_profiles, *, ordered_streams=None):
    """Return the provider URL, player directives, and metadata for the selected source."""
    if default_profile is None:
        return None
    profile = getattr(channel, "effective_stream_profile_obj", None) or default_profile
    if not (profile.is_proxy() or profile.is_redirect()):
        return None

    from apps.proxy.live_proxy.url_utils import _resolve_live_stream_url

    if ordered_streams is None:
        ordered_streams = channel.streams.all()

    for stream in ordered_streams:
        url = stream.url
        if allowed_profiles is not None:
            profiles = allowed_profiles.get(stream.m3u_account_id) or []
            if not profiles:
                continue
            account = profiles[0].m3u_account or stream.m3u_account
            if account is None:
                continue
            url = _resolve_live_stream_url(stream, account, profiles[0])
            if not url:
                continue

        # Only the selected source can supply the directives for this URL.
        properties = stream.custom_properties
        if url and url.startswith(("http://", "https://")):
            directives = drm_directives(properties)
            if directives:
                return DRMSource(url, directives, properties, stream.pk, url == stream.url)
        return None
    return None

def browser_drm_source(drm):
    """Translate a Widevine DASH source into browser preview settings."""
    manifest_url, directives, _ = drm[:3]
    prefix = "#KODIPROP:inputstream.adaptive."
    properties = dict(line[len(prefix):].split("=", 1) for line in directives if "=" in line)
    if properties.get("license_type") != "com.widevine.alpha":
        return None

    license_url = properties.get("license_key", "")
    try:
        manifest = urlsplit(manifest_url)
        license_server = urlsplit(license_url)
    except ValueError:
        return None
    if (
        "|" in license_url
        or any(char.isspace() for char in license_url)
        or any(url.scheme not in ("http", "https") or not url.hostname for url in (manifest, license_server))
    ):
        return None

    # JioTV Go redirects the IPTV manifest to its CDN. Its own browser
    # player handles manifest and segment routing on the provider origin.
    jio = re.fullmatch(r"(.*)/live/mpd/(\d+)", manifest.path)
    if (
        jio
        and (manifest.scheme, manifest.netloc) == (license_server.scheme, license_server.netloc)
        and license_server.path == f"{jio[1]}/live/key/{jio[2]}"
    ):
        path = f"{jio[1]}/mpd/{jio[2]}"
        query = dict(parse_qsl(manifest.query))
        query["pm"] = "hd"
        player_url = urlunsplit((manifest.scheme, manifest.netloc, path, urlencode(query), ""))
        return {"player_url": player_url}

    if properties.get("manifest_type") not in ("mpd", "dash") and not manifest.path.endswith(".mpd"):
        return None
    return {"manifest_url": manifest_url, "license_url": license_url}
