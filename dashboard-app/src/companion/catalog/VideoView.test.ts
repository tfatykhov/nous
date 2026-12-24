import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, fireEvent } from '@testing-library/svelte';
import VideoView from './VideoView.svelte';
import { registry } from './index';
import Renderer from '../Renderer.svelte';
import { store } from '../store.svelte';
import { transport } from '../transport';

// Render-level companion to video.test.ts: the classifier's verdict reaches
// the DOM as exactly one media element (or a quiet placeholder), every src
// comes from the verdict rather than the raw url, and the iframe attributes
// are the fixed ones.

const SURFACE = 'video-test-surface';
const YT_EMBED = 'https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ';
// Exact, so an added capability (allow-forms, camera, autoplay…) fails a test.
const SANDBOX = 'allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox';
const ALLOW = 'encrypted-media; picture-in-picture; fullscreen';

function renderVideo(props: Record<string, unknown>, dataModel: Record<string, unknown> = {}) {
  store.reset();
  store.apply(null, {
    version: 'v1.0',
    createSurface: { surfaceId: SURFACE, catalogId: 'basic', components: [], dataModel },
  } as never);
  return render(VideoView, {
    props: { surfaceId: SURFACE, comp: { id: 'v', component: 'Video', ...props } },
  });
}

// Nous's own address is the test page's origin; any other host waits for a press.
async function press(container: HTMLElement) {
  const button = container.querySelector('button')!;
  await fireEvent.click(button);
}

describe('VideoView', () => {
  beforeEach(() => store.reset());

  it('renders a <video> for an overlay file', () => {
    const { container } = renderVideo({ url: '/dashboard/v2/trip/a.mp4', posterUrl: '/dashboard/v2/trip/p.jpg' });
    const videos = container.querySelectorAll('video');
    expect(videos).toHaveLength(1);
    const video = videos[0];
    expect(video.getAttribute('src')).toBe('/dashboard/v2/trip/a.mp4');
    expect(video.getAttribute('poster')).toBe('/dashboard/v2/trip/p.jpg');
    expect(video.hasAttribute('controls')).toBe(true);
    expect(video.hasAttribute('playsinline')).toBe(true);
    expect(video.getAttribute('preload')).toBe('metadata');
    expect(video.hasAttribute('autoplay')).toBe(false);
    expect(video.getAttribute('aria-label')).toBe('Video');
    expect(container.querySelector('iframe')).toBeNull();
  });

  it('renders a <video> for an https mp4 after one press', async () => {
    const { container } = renderVideo({ url: 'https://cdn.example.com/v/clip.mp4' });
    expect(container.querySelector('video')).toBeNull();
    await press(container);
    const video = container.querySelector('video')!;
    expect(video.getAttribute('src')).toBe('https://cdn.example.com/v/clip.mp4');
    expect(video.hasAttribute('poster')).toBe(false);
  });

  it.each([
    ['a video', { url: 'https://cdn.example.com/v/clip.mp4' }],
    ['its preview picture', { url: '/dashboard/v2/trip/a.mp4', posterUrl: 'https://cdn.example.com/p.jpg' }],
  ])('the press that shows %s leaves the Button around it alone', async (_, video) => {
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: 'sent' });
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'basic',
        components: [
          { id: 'root', component: 'Button', child: 'v', action: { event: { name: 'send' } } },
          { id: 'v', component: 'Video', ...video },
        ],
        dataModel: {},
      },
    } as never);
    const { container } = render(Renderer, { props: { surfaceId: SURFACE, componentId: 'root' } });
    await fireEvent.click(container.querySelector('button.gate')!);
    expect(container.querySelector('video')).not.toBeNull();
    expect(post).not.toHaveBeenCalled();
    post.mockRestore();
  });

  it('drops a poster that fails the url check', () => {
    const { container } = renderVideo({ url: '/dashboard/v2/trip/a.mp4', posterUrl: 'javascript:alert(1)' });
    expect(container.querySelector('video')!.hasAttribute('poster')).toBe(false);
  });

  it.each([
    'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
    'https://youtu.be/dQw4w9WgXcQ',
    'https://www.youtube.com/shorts/dQw4w9WgXcQ',
  ])('YouTube watch, youtu.be and shorts all render the nocookie iframe after a press (%s)', async (url) => {
    const { container } = renderVideo({ url });
    expect(container.querySelector('iframe')).toBeNull();
    await press(container);
    const frames = container.querySelectorAll('iframe');
    expect(frames).toHaveLength(1);
    const frame = frames[0];
    expect(frame.getAttribute('src')).toBe(YT_EMBED);
    expect(frame.getAttribute('referrerpolicy')).toBe('strict-origin-when-cross-origin');
    expect(frame.getAttribute('sandbox')).toBe(SANDBOX);
    expect(frame.getAttribute('allow')).toBe(ALLOW);
    expect(container.querySelector('video')).toBeNull();
  });

  it('Vimeo renders the player iframe after a press', async () => {
    const { container } = renderVideo({ url: 'https://vimeo.com/76979871' });
    await press(container);
    const frame = container.querySelector('iframe')!;
    expect(frame.getAttribute('src')).toBe('https://player.vimeo.com/video/76979871?dnt=1');
    expect(frame.getAttribute('sandbox')).toBe(SANDBOX);
    expect(frame.getAttribute('allow')).toBe(ALLOW);
    expect(frame.getAttribute('referrerpolicy')).toBe('strict-origin-when-cross-origin');
  });

  it.each([
    'javascript:alert(1)',
    'http://youtu.be/dQw4w9WgXcQ',
    'data:video/mp4;base64,AA',
    'https://evil.com/x',
    '/dashboard/v2/../a2ui/x.mp4',
  ])('unsafe or unknown urls render no media element (%s)', (url) => {
    const { container } = renderVideo({ url });
    expect(container.querySelector('video, iframe, source')).toBeNull();
    expect(container.textContent).toContain('Video unavailable');
    expect(container.textContent).not.toContain(url);
  });

  it('empty url renders nothing', () => {
    const { container } = renderVideo({ url: '' });
    expect(container.textContent).toBe('');
    expect(container.querySelector('video, iframe, .ph')).toBeNull();
  });

  it('a bound url resolves from the data model', async () => {
    const embed = renderVideo({ url: { path: '/clip' } }, { clip: 'https://youtu.be/dQw4w9WgXcQ' });
    await press(embed.container);
    expect(embed.container.querySelector('iframe')!.getAttribute('src')).toBe(YT_EMBED);
    embed.unmount();

    const unsafe = renderVideo({ url: { path: '/clip' } }, { clip: 'javascript:1' });
    expect(unsafe.container.querySelector('video, iframe')).toBeNull();
    expect(unsafe.container.textContent).toContain('Video unavailable');
  });

  it('a video from another address loads nothing and names the host until pressed', async () => {
    const { container } = renderVideo({
      url: 'https://cdn.example.com/v/clip.mp4',
      posterUrl: 'https://img.example.org/p.jpg',
    });
    expect(container.querySelector('video, iframe, img, source')).toBeNull();
    const button = container.querySelector('button')!;
    expect(button.getAttribute('type')).toBe('button');
    expect(button.textContent!.trim()).toBe('Play video from cdn.example.com and img.example.org');
    await fireEvent.click(button);
    expect(container.querySelector('button')).toBeNull();
    expect(container.querySelector('video')!.getAttribute('poster')).toBe('https://img.example.org/p.jpg');
  });

  it('only loads a local preview and falls back to the same button on an older server', async () => {
    const { container } = renderVideo({ url: 'https://youtu.be/Abcd1234_ef?t=7', title: 'Sky' });
    const button = container.querySelector('button')!;
    expect(button.getAttribute('aria-label')).toBe('Play video from YouTube: Sky');
    const img = button.querySelector('img')!;
    expect(img.getAttribute('src')).toBe('/companion/previews/youtube-Abcd1234_ef');
    expect(img.getAttribute('loading')).toBe('lazy');
    expect(container.querySelector('iframe, video')).toBeNull();
    await fireEvent.error(img);
    expect(button.classList.contains('preview')).toBe(false);
    expect(button.textContent!.trim()).toBe('Play video from YouTube');
    await fireEvent.click(button);
    expect(container.querySelector('iframe')!.src).toBe('https://www.youtube-nocookie.com/embed/Abcd1234_ef');
  });

  it('leaves all thirty Vimeo previews to native lazy loading', () => {
    for (let i = 1; i <= 30; i++) {
      const { container } = renderVideo({ url: 'https://vimeo.com/' + i });
      expect(container.querySelector('img[loading="lazy"]')?.getAttribute('src')).toBe('/companion/previews/vimeo-' + i);
      expect(container.querySelector('iframe')).toBeNull();
    }
  });

  it('uses the actual host for a direct clip even when the host also serves embeds', () => {
    const { container } = renderVideo({ url: 'https://player.vimeo.com/trip.mp4' });
    expect(container.querySelector('button')!.textContent!.trim()).toBe('Play video from player.vimeo.com');
  });

  it('an own-address clip with a foreign poster still asks, and names only the poster host', () => {
    const { container } = renderVideo({ url: '/dashboard/v2/trip/a.mp4', posterUrl: 'https://img.example.org/p.jpg' });
    expect(container.querySelector('video')).toBeNull();
    expect(container.querySelector('button')!.textContent!.trim()).toBe('Play video from img.example.org');
  });

  it('a new address asks again; the press is not kept', async () => {
    const first = renderVideo({ url: 'https://cdn.example.com/v/clip.mp4' });
    await press(first.container);
    expect(first.container.querySelector('video')).not.toBeNull();
    first.unmount();
    const again = renderVideo({ url: 'https://cdn.example.com/v/clip.mp4' });
    expect(again.container.querySelector('video')).toBeNull();
    expect(again.container.querySelector('button')).not.toBeNull();
  });

  it('a unregistered-fallback guard: Video is registered, AudioPlayer is not', () => {
    expect(registry.Video).toBeDefined();
    expect(registry.AudioPlayer).toBeUndefined();
  });
});
