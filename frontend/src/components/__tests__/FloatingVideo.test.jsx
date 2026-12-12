import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
} from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import FloatingVideo from '../FloatingVideo';
import useVideoStore from '../../store/useVideoStore';
import useAuthStore from '../../store/auth';

// Mock the video store
vi.mock('../../store/useVideoStore');

// Mock mpegts.js
vi.mock('mpegts.js', () => ({
  default: {
    createPlayer: vi.fn(),
    getFeatureList: vi.fn(),
    Events: {
      LOADING_COMPLETE: 'loading_complete',
      METADATA_ARRIVED: 'metadata_arrived',
      ERROR: 'error',
      MEDIA_INFO: 'media_info',
    },
  },
}));

const shakaPlayer = vi.hoisted(() => ({
  attach: vi.fn(),
  load: vi.fn(),
  configure: vi.fn(),
  destroy: vi.fn(),
  addEventListener: vi.fn(),
  registerRequestFilter: vi.fn(),
  registerResponseFilter: vi.fn(),
  unregisterResponseFilter: vi.fn(),
}));
vi.mock('shaka-player', () => ({
  default: {
    Player: class {
      static isBrowserSupported = () => true;
      constructor() {
        return { ...shakaPlayer, getNetworkingEngine: () => shakaPlayer };
      }
    },
    net: { NetworkingEngine: { RequestType: { SEGMENT: 1 } } },
    polyfill: { installAll: vi.fn() },
    util: { Error: { Code: {}, Severity: { CRITICAL: 2 } } },
  },
}));
vi.mock('../../store/auth', () => ({
  default: {
    getState: vi.fn(() => ({ accessToken: 'test-token' })),
  },
}));

// Import the mocked module after mocking
const mpegts = (await import('mpegts.js')).default;
// Mock react-draggable
vi.mock('react-draggable', () => ({
  default: ({ children, nodeRef }) => <div ref={nodeRef}>{children}</div>,
}));

// Mock Mantine components
vi.mock('@mantine/core', async () => {
  return {
    CloseButton: ({ onClick, onTouchEnd }) => (
      <button
        data-testid="close-button"
        onClick={onClick}
        onTouchEnd={onTouchEnd}
      >
        Close
      </button>
    ),
    Flex: ({ children, ...props }) => <div {...props}>{children}</div>,
    Box: ({ children, ...props }) => <div {...props}>{children}</div>,
    Loader: () => <div data-testid="loader">Loading...</div>,
    Text: ({ children, ...props }) => <div {...props}>{children}</div>,
  };
});

describe('FloatingVideo', () => {
  const mockHideVideo = vi.fn();
  let mockPlayer;

  beforeEach(async () => {
    vi.clearAllMocks();
    // Mock HTMLVideoElement methods
    HTMLVideoElement.prototype.load = vi.fn();
    HTMLVideoElement.prototype.play = vi.fn(() => Promise.resolve());
    HTMLVideoElement.prototype.pause = vi.fn();

    mockPlayer = {
      attachMediaElement: vi.fn(),
      load: vi.fn(),
      play: vi.fn(() => Promise.resolve()),
      pause: vi.fn(),
      destroy: vi.fn(),
      on: vi.fn(),
    };

    mpegts.createPlayer.mockReturnValue(mockPlayer);
    mpegts.getFeatureList.mockReturnValue({ mseLivePlayback: true });

    useVideoStore.mockImplementation((selector) => {
      const state = {
        isVisible: false,
        streamUrl: null,
        contentType: 'live',
        metadata: null,
        hideVideo: mockHideVideo,
      };
      return selector ? selector(state) : state;
    });
  });

  function openPreview(streamUrl, contentType = 'live', metadata = null) {
    useVideoStore.mockImplementation((selector) =>
      selector({
        isVisible: true,
        streamUrl,
        contentType,
        metadata,
        hideVideo: mockHideVideo,
      })
    );
    return render(<FloatingVideo />);
  }
  it('requests HLS with the selected profile and scopes the token to the proxy', async () => {
    const view = openPreview('/proxy/ts/stream/abc?output_profile=5');
    await waitFor(() => expect(shakaPlayer.load).toHaveBeenCalled());
    const [url, start, mime] = shakaPlayer.load.mock.calls[0];
    expect(new URL(url).searchParams.get('output_format')).toBe('hls');
    expect(url).toContain('output_profile=5');
    expect(start).toBeUndefined();
    expect(mime).toBe('application/x-mpegurl');
    const filter = shakaPlayer.registerRequestFilter.mock.calls[0][0];
    for (const uri of [
      url,
      'https://provider.example/seg.ts',
      '/proxy/hls/key/index.m3u8',
    ]) {
      const request = { uris: [uri], headers: {} };
      filter(0, request);
      expect(request.headers.Authorization).toBe(
        uri === url ? 'Bearer test-token' : undefined
      );
    }
    view.unmount();
    expect(shakaPlayer.destroy).toHaveBeenCalledOnce();
  });
  it.each([
    [
      'catchup-hls',
      'https://provider.example/archive',
      'application/x-mpegurl',
    ],
    [
      'catchup-dash',
      'https://provider.example/archive.mpd',
      'application/dash+xml',
    ],
    ['vod', 'https://provider.example/movie.mp4', undefined],
  ])(
    'opens %s from the beginning without credentials',
    async (type, url, mime) => {
      openPreview(url, type);
      await waitFor(() =>
        expect(shakaPlayer.load).toHaveBeenCalledWith(url, 0, mime)
      );
      expect(shakaPlayer.registerRequestFilter).not.toHaveBeenCalled();
    }
  );
  it('starts recording playlists at zero', async () => {
    const url = '/api/channels/recordings/4/hls/index.m3u8';
    openPreview(url, 'vod');
    await waitFor(() =>
      expect(shakaPlayer.load).toHaveBeenCalledWith(
        url,
        0,
        'application/x-mpegurl'
      )
    );
    expect(shakaPlayer.registerRequestFilter).toHaveBeenCalledOnce();
  });
  it('ignores an interrupted load after teardown', async () => {
    let reject;
    shakaPlayer.load.mockReturnValueOnce(
      new Promise((_, fail) => {
        reject = fail;
      })
    );
    const view = openPreview('/proxy/ts/stream/abc');
    await waitFor(() => expect(shakaPlayer.load).toHaveBeenCalled());
    view.unmount();
    await act(async () => reject(new Error('interrupted')));
    expect(HTMLVideoElement.prototype.play).not.toHaveBeenCalled();
  });
  it('supports raw archive sessions without sending JWTs', async () => {
    openPreview('/proxy/catchup/abc?session_id=archive', 'catchup-ts');
    await waitFor(() =>
      expect(mpegts.createPlayer).toHaveBeenCalledWith(
        expect.objectContaining({ type: 'mpegts', isLive: false })
      )
    );
  });
  it('loads Widevine in Shaka before the provider fallback', async () => {
    const manifest_url = 'https://provider.example/live/mpd/619';
    const license_url = 'https://provider.example/live/key/619';
    useAuthStore.getState.mockReturnValueOnce({
      accessToken: 'test-token',
      user: { user_level: 10 },
    });
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        status: 200,
        ok: true,
        json: async () => ({
          manifest_url,
          stream_id: 619,
          license_url,
          player_url: 'https://provider.example/mpd/619',
        }),
      })
    );
    Object.defineProperty(navigator, 'requestMediaKeySystemAccess', {
      configurable: true,
      value: vi.fn(),
    });
    try {
      openPreview('/proxy/ts/stream/abc');
      await waitFor(() =>
        expect(shakaPlayer.load).toHaveBeenCalledWith(
          manifest_url,
          undefined,
          'application/dash+xml'
        )
      );
      expect(shakaPlayer.registerResponseFilter).toHaveBeenCalledOnce();
      expect(shakaPlayer.configure).toHaveBeenCalledWith({
        drm: { servers: { 'com.widevine.alpha': license_url } },
      });
      expect(shakaPlayer.registerRequestFilter).not.toHaveBeenCalled();
    } finally {
      delete navigator.requestMediaKeySystemAccess;
      vi.unstubAllGlobals();
    }
  });
  it('opens the provider Widevine player instead of the MPEG-TS proxy', async () => {
    useAuthStore.getState.mockReturnValueOnce({
      accessToken: 'test-token',
      user: { user_level: 10 },
    });
    useVideoStore.mockImplementation((selector) =>
      selector({
        isVisible: true,
        streamUrl: '/proxy/ts/stream/channel-id?output_format=mpegts',
        contentType: 'live',
        hideVideo: mockHideVideo,
      })
    );
    const playerUrl = 'https://provider.example/mpd/619?pm=hd';
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ player_url: playerUrl }),
    });
    vi.stubGlobal('fetch', fetchMock);
    vi.stubGlobal('isSecureContext', true);
    try {
      render(<FloatingVideo />);
      const frame = await screen.findByTitle('Widevine channel preview');
      expect(frame.getAttribute('src')).toBe(playerUrl);
      const openPlayer = screen.getByRole('link', { name: 'Open in JioTV Go' });
      expect(openPlayer.getAttribute('href')).toBe(playerUrl);
      expect(openPlayer.getAttribute('target')).toBe('_blank');
      expect(frame.getAttribute('allow')).toContain('encrypted-media');
      expect(fetchMock.mock.calls[0][0].pathname).toBe(
        '/proxy/ts/preview-drm/channel-id'
      );
      expect(mpegts.createPlayer).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  describe('Visibility', () => {
    it('should not render when isVisible is false', () => {
      const { container } = render(<FloatingVideo />);
      expect(container.firstChild).toBeNull();
    });

    it('should not render when streamUrl is null', () => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: null,
            contentType: 'live',
            metadata: null,
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });

      const { container } = render(<FloatingVideo />);
      expect(container.firstChild).toBeNull();
    });

    it('should render when isVisible is true and streamUrl is provided', () => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: 'http://example.com/stream',
            contentType: 'live',
            metadata: null,
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });

      render(<FloatingVideo />);
      expect(screen.getByTestId('close-button')).toBeInTheDocument();
    });
  });

  describe('VOD Player', () => {
    beforeEach(() => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: 'http://example.com/video.mp4',
            contentType: 'vod',
            metadata: {
              name: 'Test Movie',
              year: '2024',
              logo: { url: 'http://example.com/poster.jpg' },
            },
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });
    });

    it('should show metadata overlay', () => {
      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      // Simulate video loaded and canplay events to clear loading state and show overlay
      fireEvent.loadedData(video);
      fireEvent.canPlay(video);

      expect(screen.getAllByText('Test Movie').length).toBeGreaterThanOrEqual(
        1
      );
      expect(screen.getByText('2024')).toBeInTheDocument();
    });

    it('should hide overlay after 4 seconds', () => {
      vi.useFakeTimers();

      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      fireEvent.loadedData(video);
      fireEvent.canPlay(video);

      expect(screen.getAllByText('Test Movie').length).toBeGreaterThanOrEqual(
        1
      );

      vi.advanceTimersByTime(4000);

      waitFor(() => {
        // After overlay hides, only the header title remains
        expect(screen.getAllByText('Test Movie').length).toBe(1);
      });

      vi.useRealTimers();
    });

    it('should show overlay on mouse enter', () => {
      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      fireEvent.loadedData(video);
      fireEvent.canPlay(video);

      const videoContainer = video.parentElement;

      fireEvent.mouseEnter(videoContainer);

      expect(screen.getAllByText('Test Movie').length).toBeGreaterThanOrEqual(
        1
      );
    });

    it('should hide overlay on mouse leave', () => {
      vi.useFakeTimers();

      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      fireEvent.loadedData(video);
      fireEvent.canPlay(video);

      const videoContainer = video.parentElement;

      fireEvent.mouseEnter(videoContainer);
      fireEvent.mouseLeave(videoContainer);

      vi.advanceTimersByTime(4000);

      waitFor(() => {
        // After overlay hides, only the header title remains
        expect(screen.getAllByText('Test Movie').length).toBe(1);
      });

      vi.useRealTimers();
    });
  });

  describe('Close functionality', () => {
    beforeEach(() => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: 'http://example.com/stream.ts',
            contentType: 'live',
            metadata: null,
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });
    });

    it('should call hideVideo when close button is clicked', () => {
      vi.useFakeTimers();

      render(<FloatingVideo />);

      fireEvent.click(screen.getByTestId('close-button'));

      vi.advanceTimersByTime(50);

      waitFor(() => {
        expect(mockHideVideo).toHaveBeenCalled();
      });

      vi.useRealTimers();
    });
  });

  describe('Error handling', () => {
    beforeEach(() => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: 'http://example.com/video.mp4',
            contentType: 'vod',
            metadata: null,
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });
    });

    it('should display video error messages', () => {
      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      Object.defineProperty(video, 'error', {
        value: { code: 3, message: 'MEDIA_ERR_DECODE' },
        writable: true,
      });

      fireEvent.error(video);

      expect(screen.getByText(/MEDIA_ERR_DECODE/i)).toBeInTheDocument();
    });

    it('should handle network errors', () => {
      const { container } = render(<FloatingVideo />);
      const video = container.querySelector('video');

      Object.defineProperty(video, 'error', {
        value: { code: 2, message: 'MEDIA_ERR_NETWORK' },
        writable: true,
      });

      fireEvent.error(video);

      expect(screen.getByText(/MEDIA_ERR_NETWORK/i)).toBeInTheDocument();
    });
  });

  describe('Resize functionality', () => {
    beforeEach(() => {
      useVideoStore.mockImplementation((selector) => {
        {
          const state = {
            isVisible: true,
            streamUrl: 'http://example.com/stream.ts',
            contentType: 'live',
            metadata: null,
            hideVideo: mockHideVideo,
          };
          return selector ? selector(state) : state;
        }
      });
    });

    it('should render resize handles', () => {
      const { container } = render(<FloatingVideo />);
      const handles = container.querySelectorAll(
        '[class*="floating-video-no-drag"]'
      );

      // Should have 4 resize handles plus video element
      expect(handles.length).toBeGreaterThanOrEqual(4);
    });
  });
});
