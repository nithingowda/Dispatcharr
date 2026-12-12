const codecs = {
  avc1: 'h264',
  avc3: 'h264',
  hev1: 'hevc',
  hvc1: 'hevc',
  av01: 'av1',
  mp4a: 'aac',
  'ac-3': 'ac3',
  'ec-3': 'eac3',
};
const codec = (value) => value && (codecs[value.split('.')[0]] || value);

export function playbackStats(video, track, bytes, seconds) {
  if (
    !video.videoWidth ||
    !video.videoHeight ||
    !track ||
    video.currentTime <= 0
  )
    throw new Error('No decoded video');
  const channels = track.channelsCount;
  return {
    width: video.videoWidth,
    height: video.videoHeight,
    source_fps: track.frameRate || undefined,
    video_codec: codec(track.videoCodec) || undefined,
    audio_codec: codec(track.audioCodec) || undefined,
    audio_language:
      track.language && track.language !== 'und' ? track.language : undefined,
    audio_channels: channels
      ? { 1: 'mono', 2: 'stereo', 6: '5.1', 8: '7.1' }[channels] ||
        String(channels)
      : undefined,
    variant_kbps: track.bandwidth ? track.bandwidth / 1000 : undefined,
    downloaded_kbps:
      bytes && seconds > 0
        ? Math.round((bytes * 8) / seconds / 100) / 10
        : undefined,
  };
}

// Observe a single uninterrupted playback window. Never start or stop the player.
export function observePreview(player, video, segmentType, signal, save) {
  const engine = player.getNetworkingEngine();
  let timer,
    start,
    initial,
    bytes = 0;
  const count = (type, response) => {
    if (timer != null && type === segmentType && !response.fromCache)
      bytes += response.data?.byteLength || 0;
  };
  const reset = () => {
    clearTimeout(timer);
    timer = null;
    bytes = 0;
  };
  const stop = () => {
    reset();
    engine.unregisterResponseFilter(count);
    video.removeEventListener('playing', begin);
    for (const event of ['pause', 'waiting', 'seeking', 'ended'])
      video.removeEventListener(event, reset);
    signal.removeEventListener('abort', stop);
  };
  const begin = () => {
    if (timer != null || signal.aborted) return;
    initial = video.currentTime;
    start = performance.now();
    timer = setTimeout(() => {
      if (signal.aborted || video.paused || video.currentTime - initial < 1) {
        reset();
        return;
      }
      const track = player.getVariantTracks().find((item) => item.active);
      if (!track || !video.videoWidth || !video.videoHeight) {
        reset();
        begin();
        return;
      }
      const stats = playbackStats(
        video,
        track,
        bytes,
        (performance.now() - start) / 1000
      );
      stop();
      save(stats);
    }, 10000);
  };
  engine.registerResponseFilter(count);
  video.addEventListener('playing', begin);
  for (const event of ['pause', 'waiting', 'seeking', 'ended'])
    video.addEventListener(event, reset);
  signal.addEventListener('abort', stop, { once: true });
  if (!video.paused && video.readyState >= 3) begin();
}
