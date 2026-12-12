from django.utils import timezone
from rest_framework import serializers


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


def save_preview_stats(stream, payload):
    serializer = PlaybackStats(data=payload)
    serializer.is_valid(raise_exception=True)
    stats = dict(serializer.validated_data)
    stats.update(stats_source="shaka", resolution=f"{stats['width']}x{stats['height']}")
    stream.stream_stats = stats
    stream.stream_stats_updated_at = timezone.now()
    stream.save(update_fields=["stream_stats", "stream_stats_updated_at"])
