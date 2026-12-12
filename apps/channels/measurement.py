"""Short stream-copy measurements. Never persist provider URLs or raw FFmpeg logs."""
import logging
import re
import subprocess
import time
from urllib.parse import urlsplit

from apps.proxy.live_proxy.services.log_parsers import (
    FFmpegLogParser, merge_audio_track, select_best_audio_track,
)

logger = logging.getLogger(__name__)
QUEUE = "channels:measure:pending"
LOCK = "channels:measure:worker"


def measure(url, agent):
    if not url or urlsplit(url).scheme not in {"http", "https"}:
        return {}
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-progress", "pipe:2",
        "-protocol_whitelist", "http,https,tcp,tls,crypto", "-rw_timeout", "8000000",
        "-user_agent", agent or "Dispatcharr", "-i", url,
        "-t", "6", "-map", "0:v:0?", "-map", "0:a?", "-c", "copy",
        "-f", "mpegts", "-",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=22,
        text=True, errors="replace")
    return parse_sample(result.stderr)


def parse_sample(log):
    parser = FFmpegLogParser()
    stats, tracks = {}, []
    for line in log.split("Stream mapping:", 1)[0].splitlines():
        if not line.strip().startswith("Stream #"):
            continue
        if "Video:" in line and not stats:
            stats.update(parser.parse_video_stream(line) or {})
        if "Audio:" in line:
            audio = parser.parse_audio_stream(line)
            if audio:
                tracks = merge_audio_track(tracks, audio["audio_track"])
    if tracks:
        stats["audio_streams"] = tracks
        stats.update({k: v for k, v in select_best_audio_track(tracks).items() if k != "index"})
    rates = re.findall(r"^bitrate=\s*([\d.]+)kbits/s", log, re.M)
    if stats and rates and "progress=end" in log:
        stats["ffmpeg_output_bitrate"] = round(float(rates[-1]), 1)
    return stats


def scan(stream_id, redis):
    from .models import Stream
    from apps.m3u.connection_pool import reserve_profile_slot, release_profile_slot
    from apps.proxy.live_proxy.url_utils import _resolve_live_stream_url
    from apps.proxy.live_proxy.services.channel_service import ChannelService

    stream = Stream.objects.filter(pk=stream_id, channels__isnull=False).first()
    if not stream or not stream.m3u_account or not stream.m3u_account.is_active:
        return False
    account = stream.m3u_account
    for profile in account.profiles.filter(is_active=True).order_by("-is_default", "id"):
        url = _resolve_live_stream_url(stream, account, profile)
        if not url or not reserve_profile_slot(profile, redis)[0]:
            continue
        try:
            stats = measure(url, account.get_user_agent_string())
        finally:
            release_profile_slot(profile.id, redis)
        return bool(stats and ChannelService.flush_probe_stats(stream_id, stats))
    return False


def enqueue(stream_id):
    """Only the administrator's explicit refresh action submits a stream."""
    from core.utils import RedisClient
    from .tasks import measure_next_stream

    redis = RedisClient.get_client()
    # Keep the original queue position on repeated requests.
    redis.zadd(QUEUE, {str(stream_id): time.time()}, nx=True)
    measure_next_stream.delay()


def process_one(redis):
    # Keep the member queued during measurement so repeated requests coalesce.
    lock = redis.lock(LOCK, timeout=90, blocking=False)
    if not lock.acquire():
        return False
    try:
        items = redis.zrange(QUEUE, 0, 0)
        if items:
            sid = int(items[0])
            ok = False
            try:
                ok = scan(sid, redis)
            except Exception:
                logger.warning("Stream measurement failed for stream %s", sid)
            with redis.pipeline() as pipe:
                pipe.set(f"{QUEUE}:result:{sid}", "done" if ok else "failed", ex=600)
                pipe.zrem(QUEUE, sid)
                pipe.execute()
    finally:
        lock.release()
    return True
