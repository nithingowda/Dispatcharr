import { it, expect, vi, afterEach } from 'vitest';
import { observePreview } from '../../drmPreviewStats';

afterEach(() => vi.useRealTimers());

function sample() {
  vi.useFakeTimers();
  const video = Object.assign(new EventTarget(), {
    currentTime: 1,
    paused: false,
    videoWidth: 1280,
    videoHeight: 720,
  });
  const controller = new AbortController();
  const save = vi.fn();
  const engine = {
    registerResponseFilter: vi.fn(),
    unregisterResponseFilter: vi.fn(),
  };
  observePreview(
    {
      getNetworkingEngine: () => engine,
      getVariantTracks: () => [
        { active: true, videoCodec: 'avc1.123', bandwidth: 1000000 },
      ],
    },
    video,
    1,
    controller.signal,
    save
  );
  video.dispatchEvent(new Event('playing'));
  return {
    controller,
    video,
    save,
    filter: engine.registerResponseFilter.mock.calls[0][0],
  };
}
it('counts only uncached segment bytes once', () => {
  const { video, save, filter } = sample();
  filter(1, { data: { byteLength: 1000000 } });
  filter(2, { data: { byteLength: 5000 } });
  filter(1, { fromCache: true, data: { byteLength: 5000 } });
  video.currentTime = 11;
  vi.advanceTimersByTime(10000);
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({
      video_codec: 'h264',
      variant_kbps: 1000,
      downloaded_kbps: 800,
    })
  );
  video.dispatchEvent(new Event('playing'));
  vi.advanceTimersByTime(10000);
  expect(save).toHaveBeenCalledOnce();
});
it('cancels an incomplete sample on close', () => {
  const { video, save, controller } = sample();
  video.currentTime = 9;
  controller.abort();
  vi.advanceTimersByTime(10000);
  expect(save).not.toHaveBeenCalled();
});
