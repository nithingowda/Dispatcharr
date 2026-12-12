"""Short-lived browser measurements share the FFmpeg worker's Redis lock."""
import secrets

from django.utils import timezone
from rest_framework import serializers
from rest_framework.response import Response

from .measurement import LOCK, QUEUE


class PlaybackStats(serializers.Serializer):
    width = serializers.IntegerField(min_value=1, max_value=32768)
    height = serializers.IntegerField(min_value=1, max_value=32768)
    source_fps = serializers.FloatField(min_value=0.01, max_value=1000, required=False)
    video_codec = serializers.RegexField(r"^[a-zA-Z0-9. _-]{1,64}$", required=False)
    audio_codec = serializers.RegexField(r"^[a-zA-Z0-9. _-]{1,64}$", required=False)
    audio_channels = serializers.RegexField(r"^[a-z0-9. ]{1,16}$", required=False)
    audio_language = serializers.RegexField(r"^[a-zA-Z0-9-]{1,32}$", required=False)
    variant_kbps = serializers.FloatField(min_value=0, max_value=1e8, required=False)
    downloaded_kbps = serializers.FloatField(min_value=0, max_value=1e8, required=False)


def browser_measurement(request, channel, stream, redis):
    prefix = f"browser:{request.user.pk}:{channel.pk}:{stream.pk}:"
    if "lease" in request.data:
        lease = request.data["lease"]
        if not isinstance(lease, str) or not lease.startswith(prefix) or redis.get(LOCK) != lease:
            return Response({"state": "expired"}, status=409)
        try:
            if "stats" not in request.data:
                return Response({"state": "cancelled"})
            serializer = PlaybackStats(data=request.data["stats"])
            serializer.is_valid(raise_exception=True)
            stats = dict(serializer.validated_data)
            stats.update(stats_source="shaka", resolution=f"{stats['width']}x{stats['height']}")
            stream.stream_stats = stats
            stream.stream_stats_updated_at = timezone.now()
            stream.save(update_fields=["stream_stats", "stream_stats_updated_at"])
            return Response({"state": "done"})
        finally:
            redis.eval("if redis.call('get',KEYS[1]) == ARGV[1] then return redis.call('del',KEYS[1]) end return 0",
                       1, LOCK, lease)

    from apps.m3u.drm import browser_drm_source, drm_default_profile, drm_source
    from apps.m3u.utils import get_allowed_m3u_profiles

    source = drm_source(channel, drm_default_profile(), get_allowed_m3u_profiles(request.user),
                        ordered_streams=[stream]) if stream.m3u_account and stream.m3u_account.is_active else None
    config = browser_drm_source(source) if source else None
    if not config or not config.get("manifest_url"):
        return Response({"state": "unsupported"})
    lease = prefix + secrets.token_hex(24)
    if redis.zcard(QUEUE) or not redis.set(LOCK, lease, nx=True, ex=75):
        return Response({"state": "busy"})
    return Response({"state": "browser", "lease": lease, "manifest_url": config["manifest_url"],
                     "license_url": config["license_url"]}, headers={"Cache-Control": "no-store"})
