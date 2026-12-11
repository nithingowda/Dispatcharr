"""Browser playback for archive URLs advertised by a provider M3U."""

import re
from datetime import timezone
from urllib.parse import urlsplit

from django.db.models.functions import Coalesce

from apps.accounts.models import User
from apps.channels.models import ChannelStream
from apps.m3u.catchup import provider_catchup_template
from apps.m3u.drm import browser_drm_source, drm_default_profile, drm_directives
from apps.m3u.models import M3UAccount
from apps.m3u.utils import get_allowed_m3u_profiles
from core.models import StreamProfile


def guide_provider_archives(user, channel_ids):
    """Yield supported archives without adding per-channel queries to the guide."""
    # Direct URLs can contain provider credentials, like existing DRM previews.
    if user.user_level < User.UserLevel.ADMIN:
        return
    links = ChannelStream.objects.filter(
        channel_id__in=channel_ids,
        stream__m3u_account__is_active=True,
        stream__m3u_account__account_type=M3UAccount.Types.STADNARD,
        stream__custom_properties__has_key="catchup-source",
    )
    allowed_profiles = get_allowed_m3u_profiles(user)
    if allowed_profiles is not None:
        links = links.filter(stream__m3u_account_id__in=allowed_profiles)

    default_drm_profile = drm_default_profile()
    drm_profiles = set()
    if default_drm_profile is not None:
        drm_profiles = {
            profile.pk for profile in StreamProfile.objects.filter(locked=True)
            if profile.is_proxy() or profile.is_redirect()
        }
        drm_profiles.add(None)  # Channels without an override use the default.

    rows = links.order_by("order", "id").annotate(
        profile_id=Coalesce("channel__override__stream_profile", "channel__stream_profile")
    ).values_list("channel_id", "stream__url", "stream__custom_properties", "profile_id")
    for channel_id, live_url, properties, profile_id in rows.iterator():
        archive = provider_catchup_template(live_url, properties)
        if archive is None:
            continue
        source, days = archive
        if "\\" in source:
            continue
        path = urlsplit(source).path
        directives = drm_directives(properties)
        if path.endswith(".m3u8") and not directives:
            yield channel_id, days, {"format": "hls", "playback_url": source}
        elif path.endswith(".mpd"):
            drm_enabled = profile_id in drm_profiles
            if directives and not drm_enabled:
                continue
            config = {"format": "dash", "playback_url": source}
            jio_archive = re.fullmatch(r"(.*)/catchup/iptv/(\d+)\.mpd", path)
            if jio_archive and urlsplit(live_url).path == f"{jio_archive[1]}/live/mpd/{jio_archive[2]}":
                # JioTV Go advertises the archive license in the MPD. The
                # live license URL from the M3U applies to a different stream.
                if not drm_enabled:
                    continue
                config["widevine"] = True
            elif directives:
                drm = browser_drm_source((source, directives, properties))
                if not drm or not drm.get("license_url"):
                    continue
                config.update(widevine=True, license_url=drm["license_url"])
            yield channel_id, days, config


def guide_provider_playback(user, channel, start, age_days):
    epoch = int(start.replace(tzinfo=timezone.utc).timestamp())
    for _, days, config in guide_provider_archives(user, [channel.pk]):
        if days < age_days:
            continue
        return {
            **config,
            "playback_url": config["playback_url"].replace("{utc}", str(epoch)),
        }
    return None
