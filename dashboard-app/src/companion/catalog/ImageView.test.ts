import { describe, it, expect, beforeEach, vi } from 'vitest';
import { render, fireEvent } from '@testing-library/svelte';
import ImageView from './ImageView.svelte';
import Renderer from '../Renderer.svelte';
import { store } from '../store.svelte';
import { transport } from '../transport';

// A picture from Nous's own address loads at once; one from any other host
// loads nothing until its button is pressed, once per address.

const SURFACE = 'image-test-surface';

function renderImage(props: Record<string, unknown>, dataModel: Record<string, unknown> = {}) {
  store.reset();
  store.apply(null, {
    version: 'v1.0',
    createSurface: { surfaceId: SURFACE, catalogId: 'basic', components: [], dataModel },
  } as never);
  return render(ImageView, {
    props: { surfaceId: SURFACE, comp: { id: 'i', component: 'Image', ...props } },
  });
}

describe('ImageView', () => {
  beforeEach(() => store.reset());

  it.each([
    '/dashboard/v2/trip/a.png',
    'a.png',
    `${location.origin}/dashboard/v2/a.png`,
    'data:image/png;base64,AA',
    'blob:http://localhost:3000/1234',
  ])('loads at once from Nous itself or from bytes inside the page (%s)', (url) => {
    const { container } = renderImage({ url, description: 'A trip' });
    expect(container.querySelector('button')).toBeNull();
    expect(container.querySelector('img')!.getAttribute('src')).toBe(url);
  });

  it.each([
    ['https://example.com/a.png', 'example.com'],
    ['http://example.com:8080/a.png?q=abc123', 'example.com'],
    ['//cdn.example.com/a.png', 'cdn.example.com'],
    ['\\\\cdn.example.com\\a.png', 'cdn.example.com'],
    ['  https://example.com/a.png', 'example.com'],
    ['https://user:zz9@example.com/a.png', 'example.com'],
  ])('another address shows a button and no <img> (%s)', (url, host) => {
    const { container } = renderImage({ url, description: 'A trip' });
    expect(container.querySelector('img')).toBeNull();
    const button = container.querySelector('button')!;
    expect(button.getAttribute('type')).toBe('button');
    expect(button.textContent!.trim()).toBe(`Show picture from ${host}`);
    expect(button.getAttribute('aria-label')).toBe(`Show picture from ${host}: A trip`);
    // Only the host is shown, never the rest of the address.
    expect(container.textContent).not.toContain('abc123');
    expect(container.textContent).not.toContain('zz9');
  });

  it('one press shows the picture, with its alt text, and moves focus to it', async () => {
    const { container } = renderImage({ url: 'https://example.com/a.png', description: 'A trip' });
    await fireEvent.click(container.querySelector('button')!);
    const img = container.querySelector('img')!;
    expect(img.getAttribute('src')).toBe('https://example.com/a.png');
    expect(img.getAttribute('alt')).toBe('A trip');
    expect(img.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(container.querySelector('button')).toBeNull();
    expect(document.activeElement).toBe(img);
  });

  it('the press shows the picture and leaves the Button around it alone', async () => {
    const post = vi.spyOn(transport, 'postAction').mockResolvedValue({ ok: true, message: 'sent' });
    store.apply(null, {
      version: 'v1.0',
      createSurface: {
        surfaceId: SURFACE,
        catalogId: 'basic',
        components: [
          { id: 'root', component: 'Button', child: 'pic', action: { event: { name: 'send' } } },
          { id: 'pic', component: 'Image', url: 'https://example.com/a.png' },
        ],
        dataModel: {},
      },
    } as never);
    const { container } = render(Renderer, { props: { surfaceId: SURFACE, componentId: 'root' } });
    await fireEvent.click(container.querySelector('button.gate')!);
    expect(container.querySelector('img')).not.toBeNull();
    expect(post).not.toHaveBeenCalled();

    await fireEvent.click(container.querySelector('img')!);
    expect(post).toHaveBeenCalledTimes(1);
    post.mockRestore();
  });

  it('a bound address that changes asks again', async () => {
    const { container } = renderImage({ url: { path: '/pic' } }, { pic: 'https://example.com/a.png' });
    await fireEvent.click(container.querySelector('button')!);
    expect(container.querySelector('img')).not.toBeNull();
    store.apply(null, { version: 'v1.0', updateDataModel: { surfaceId: SURFACE, path: '/pic', value: 'https://other.example.net/b.png' } } as never);
    await Promise.resolve();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('button')!.textContent!.trim()).toBe('Show picture from other.example.net');
  });

  it('the button holds the size of the picture it stands for', () => {
    const { container } = renderImage({ url: 'https://example.com/a.png', variant: 'header' });
    expect(container.querySelector('button')!.classList.contains('header')).toBe(true);
  });

  it('a small picture has a short button that still names the host', () => {
    const { container } = renderImage({ url: 'https://example.com/a.png', variant: 'avatar' });
    const button = container.querySelector('button')!;
    expect(button.textContent!.trim()).toBe('Show');
    expect(button.getAttribute('aria-label')).toBe('Show picture from example.com');
    expect(button.title).toBe('Show picture from example.com');
  });

  it('an empty address renders nothing', () => {
    const { container } = renderImage({ url: '' });
    expect(container.querySelector('button, img')).toBeNull();
  });
});
