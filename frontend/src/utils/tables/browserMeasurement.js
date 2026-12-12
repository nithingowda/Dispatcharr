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

export async function samplePlayback(config, signal) {
  signal.throwIfAborted();
  if (
    config.license_url &&
    (!window.isSecureContext || !navigator.requestMediaKeySystemAccess)
  )
    throw new Error('Widevine unavailable');
  const { default: shaka } = await import('shaka-player');
  signal.throwIfAborted();
  shaka.polyfill.installAll();
  const video = document.createElement('video');
  video.muted = true;
  video.playsInline = true;
  video.hidden = true;
  document.body.appendChild(video);
  const player = new shaka.Player();
  let timeout,
    timer,
    cancel,
    stopped = false;
  const interruption = new Promise((_, reject) => {
    cancel = () => reject(new Error('Measurement stopped'));
    signal.addEventListener('abort', cancel, { once: true });
    timeout = setTimeout(cancel, 40000);
    player.addEventListener('error', (event) => {
      if (event.detail.severity === shaka.util.Error.Severity.CRITICAL)
        cancel();
    });
  });
  const play = async () => {
    await player.attach(video);
    if (stopped) return;
    player.configure({
      streaming: { bufferingGoal: 5, rebufferingGoal: 1 },
      ...(config.license_url
        ? { drm: { servers: { 'com.widevine.alpha': config.license_url } } }
        : {}),
    });
    let bytes = 0;
    player.getNetworkingEngine().registerResponseFilter((type, response) => {
      if (
        type === shaka.net.NetworkingEngine.RequestType.SEGMENT &&
        !response.fromCache
      )
        bytes += response.data.byteLength;
    });
    await player.load(config.manifest_url, undefined, 'application/dash+xml');
    if (stopped) return;
    await video.play();
    if (stopped) return;
    const initial = video.currentTime;
    bytes = 0;
    const start = performance.now();
    await new Promise((resolve) => {
      timer = setTimeout(resolve, 10000);
    });
    if (stopped || video.currentTime - initial < 1)
      throw new Error('Playback stalled');
    return playbackStats(
      video,
      player.getVariantTracks().find((track) => track.active),
      bytes,
      (performance.now() - start) / 1000
    );
  };
  try {
    return await Promise.race([play(), interruption]);
  } finally {
    stopped = true;
    clearTimeout(timer);
    clearTimeout(timeout);
    signal.removeEventListener('abort', cancel);
    video.pause();
    video.remove();
    await player.destroy();
  }
}
