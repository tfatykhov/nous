import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/svelte';
import GoalFiles from './GoalFiles.svelte';
import { fileBase64, filesFailedText, kindWord, sizeText, type GoalAttachment } from '../../lib/goals';

// The files attached to a goal, over a stubbed POST and DELETE /goals/{ref}/attachments. Every value is made up.

const MOCK: GoalAttachment = {
  id: 'a1b2c3d4e5f60718', name: 'mock up.png', media_type: 'image/png', bytes: 120 * 1024,
  path: 'goals/1/attachments/a1b2c3d4e5f60718.png', added_at: '2026-12-09T10:00:00+00:00',
};
let calls: { url: string; method: string; body: unknown }[] = [];
let refuse: Record<string, string> = {};
const onChanged = vi.fn(async () => {});

beforeEach(() => {
  calls = [];
  refuse = {};
  onChanged.mockClear();
  vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit = {}) => {
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : undefined;
    calls.push({ url, method: init.method ?? 'GET', body });
    const why = body && refuse[(body as { name: string }).name];
    return why
      ? new Response(JSON.stringify({ error: why }), { status: 400 })
      : new Response(JSON.stringify({ enabled: true }), { status: init.method === 'POST' ? 201 : 200 });
  }));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const pick = (names: string[]) => {
  const input = document.getElementById('goal-u.G-0007') as HTMLInputElement;
  const files = names.map((n) => new File([new Uint8Array([137, 80, 78, 71])], n, { type: 'image/png' }));
  Object.defineProperty(input, 'files', { value: files, configurable: true });
  return fireEvent.change(input);
};

describe('GoalFiles', () => {
  it('lists each file by its name, kind and size, and says so when there are none', () => {
    render(GoalFiles, { ref: 'G-0007', files: [MOCK], canAdd: true, onChanged });
    expect(screen.getByText('mock up.png')).toBeTruthy();
    expect(screen.getByText('PNG image, 120 KB')).toBeTruthy();
    cleanup();
    render(GoalFiles, { ref: 'G-0007', files: [], canAdd: true, onChanged });
    expect(screen.getByText('No files yet.')).toBeTruthy();
  });

  it('sends each chosen file as JSON with its name and base64, then reads the goal again', async () => {
    render(GoalFiles, { ref: 'G-0007', files: [], canAdd: true, onChanged });
    await pick(['a.png', 'b.png']);
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('2 files attached.'));
    expect(calls.map((c) => [c.method, c.url])).toEqual([['POST', '/goals/G-0007/attachments'], ['POST', '/goals/G-0007/attachments']]);
    expect(calls[0].body).toEqual({ name: 'a.png', data_base64: 'iVBORw==' });
    expect(onChanged).toHaveBeenCalledTimes(1);
  });

  it('names a refused file with the server\'s sentence and still sends the others', async () => {
    refuse = { 'page.html': 'This kind of file cannot be attached.' };
    render(GoalFiles, { ref: 'G-0007', files: [], canAdd: true, onChanged });
    await pick(['page.html', 'b.png']);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('1 attached. Not attached:');
    expect(alert.textContent).toContain('page.html: This kind of file cannot be attached.');
    expect(calls).toHaveLength(2);
  });

  it('removes a file by its id', async () => {
    render(GoalFiles, { ref: 'G-0007', files: [MOCK], canAdd: true, onChanged });
    await fireEvent.click(screen.getByRole('button', { name: 'Remove mock up.png' }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(calls).toEqual([{ url: '/goals/G-0007/attachments/a1b2c3d4e5f60718', method: 'DELETE', body: undefined }]);
  });

  it('offers no picker for a finished goal', () => {
    render(GoalFiles, { ref: 'G-0007', files: [MOCK], canAdd: false, onChanged });
    expect(document.getElementById('goal-u.G-0007')).toBeNull();
    expect(screen.getByRole('button', { name: 'Remove mock up.png' })).toBeTruthy();
  });
});

describe('file words', () => {
  it('says a size and a kind in words', () => {
    expect([sizeText(900), sizeText(2048), sizeText(3 * 1024 * 1024 + 300_000)]).toEqual(['900 bytes', '2 KB', '3.3 MB']);
    expect([kindWord('application/pdf'), kindWord('text/csv'), kindWord('application/zip')]).toEqual(['PDF', 'CSV', 'File']);
  });

  it('encodes bytes as base64, past one chunk too', async () => {
    const big = new Uint8Array(0x8000 * 2 + 5).map((_, i) => i % 256);
    const decoded = Uint8Array.from(atob(await fileBase64(new Blob([big]))), (c) => c.charCodeAt(0));
    expect(decoded).toEqual(big);
  });

  it('says what the create form made when a file was not attached', () => {
    expect(filesFailedText('G-0002', ['a.exe: No.'], true)).toBe(
      'G-0002 was made as a draft and not started, but not every file was attached. a.exe: No. Add them on its page.',
    );
  });
});
