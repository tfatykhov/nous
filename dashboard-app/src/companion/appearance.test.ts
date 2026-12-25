import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import Appearance from './Appearance.svelte';
import { parseThemes } from './testing/themes';
import { contrast } from './testing/color';

const root = document.documentElement;
const key = 'nous.companion.appearance';
const html = readFileSync(resolve(__dirname, '../../companion.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)![1];
const boot = new Function('document', 'localStorage', 'matchMedia', script);
let media: EventTarget & { matches: boolean };

beforeEach(() => {
  media = Object.assign(new EventTarget(), { matches: true });
  vi.stubGlobal('matchMedia', () => media);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  localStorage.removeItem(key);
  delete root.dataset.preference;
  delete root.dataset.appearance;
  root.style.removeProperty('color-scheme');
});

it('sets the saved scheme before mounting and follows the device only when asked', async () => {
  localStorage.setItem(key, 'light');
  boot(document, localStorage, matchMedia);
  expect(root.style.colorScheme).toBe('light');
  render(Appearance);
  await fireEvent.click(screen.getByText('Appearance', { selector: 'summary' }));
  expect((screen.getByLabelText('Light') as HTMLInputElement).checked).toBe(true);
  await fireEvent.click(screen.getByLabelText('Dark'));
  expect(localStorage.getItem(key)).toBe('dark');
  expect(document.querySelector('details')!.open).toBe(false);
  expect(document.activeElement).toBe(document.querySelector('summary'));
  media.matches = false;
  media.dispatchEvent(new Event('change'));
  expect(root.dataset.appearance).toBe('dark');
  await fireEvent.click(document.querySelector('summary')!);
  await fireEvent.click(screen.getByLabelText('Same as device'));
  expect(root.dataset.appearance).toBe('light');
  media.matches = true;
  media.dispatchEvent(new Event('change'));
  expect(root.dataset.appearance).toBe('dark');
  await fireEvent.click(document.querySelector('summary')!);
  await fireEvent.keyDown(window, { key: 'Escape' });
  expect(document.querySelector('details')!.open).toBe(false);
  expect(document.activeElement).toBe(document.querySelector('summary'));
});

it.each(['Enter', ' '])('applies arrow choices without closing until confirmation with %j', async (confirmKey) => {
  render(Appearance);
  const trigger = document.querySelector('summary')!;
  await fireEvent.click(trigger);
  const device = screen.getByLabelText('Same as device');
  device.focus();
  await fireEvent.keyDown(device, { key: 'ArrowDown' });
  expect(root.dataset.appearance).toBe('light');
  expect(document.activeElement).toBe(screen.getByLabelText('Light'));
  await fireEvent.keyDown(document.activeElement!, { key: 'ArrowRight' });
  expect(localStorage.getItem(key)).toBe('dark');
  expect(document.querySelector('details')!.open).toBe(true);
  await fireEvent.keyDown(screen.getByLabelText('Dark'), { key: confirmKey });
  expect(document.querySelector('details')!.open).toBe(false);
  expect(document.activeElement).toBe(trigger);
});

it('uses the device on first paint and still allows a choice with storage disabled', async () => {
  const denied = () => { throw new Error('Storage disabled'); };
  vi.spyOn(Storage.prototype, 'getItem').mockImplementation(denied);
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(denied);
  boot(document, localStorage, matchMedia);
  expect(root.dataset.preference).toBe('device');
  expect(root.style.colorScheme).toBe('dark');
  render(Appearance);
  await fireEvent.click(document.querySelector('summary')!);
  await fireEvent.click(screen.getByLabelText('Light'));
  expect(root.dataset.appearance).toBe('light');
  await fireEvent.click(document.querySelector('summary')!);
  await fireEvent.click(document.body);
  expect(document.querySelector('details')!.open).toBe(false);
  expect(document.activeElement).toBe(document.querySelector('summary'));
});

const css = readFileSync(resolve(__dirname, 'companion.css'), 'utf8');
const day = parseThemes(css);
const night = parseThemes(css.replace(":root[data-appearance='dark']", ':root'));

it('keeps text, chart series and fields legible on the dark page, cards and tiles', () => {
  const colors = night.resolved('nous-default');
  expect(colors['--bg']).toBe('#0b1521');
  for (const bg of ['--bg', '--surface', '--surface-hover']) {
    for (const ink of ['--text', '--muted', '--chat-link', '--ok', '--warn', '--crit', '--chart-axis']) {
      expect(contrast(colors[ink], colors[bg]), ink + ' on ' + bg).toBeGreaterThanOrEqual(4.5);
    }
    for (const mark of ['--series-1', '--series-2', '--series-3', '--series-4', '--field-border']) {
      expect(contrast(colors[mark], colors[bg]), mark + ' on ' + bg).toBeGreaterThanOrEqual(3);
    }
  }
  for (const ground of ['--tab-active-bg', '--rail', '--surface']) {
    expect(contrast(colors['--accent'], colors[ground]), ground).toBeGreaterThanOrEqual(3);
  }
  for (const tone of ['--rail-ink', '--ok', '--warn', '--crit']) {
    expect(contrast(colors[tone], colors['--rail-lift']), tone).toBeGreaterThanOrEqual(4.5);
  }
  for (const kind of ['decision', 'fact', 'episode', 'procedure', 'chunk']) {
    const node = colors['--node-' + kind];
    for (const ground of ['--surface', '--nested-bg']) {
      expect(contrast(node, colors[ground]), kind + ' on ' + ground).toBeGreaterThanOrEqual(3);
    }
  }
  expect(contrast(colors['--on-accent'], colors['--accent'])).toBeGreaterThanOrEqual(4.5);
});

it.each(day.ids)('retains the colours declared by a %s card', (id) => {
  const light = day.resolved(id);
  const dark = night.resolved(id);
  for (const token of Object.keys(day.declared(id))) {
    if (token.startsWith('--')) expect(dark[token], token).toBe(light[token]);
  }
});
