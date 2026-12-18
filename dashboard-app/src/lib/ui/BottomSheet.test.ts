import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, screen } from '@testing-library/svelte';
import { tick } from 'svelte';
import BottomSheet from './BottomSheet.svelte';

// The sheet is portalled to <body>, outside <main>, so it carries the page ground (class page-ground) itself.
afterEach(async () => {
  // Bits UI releases the body scroll lock on a timer after the drawer unmounts.
  cleanup();
  await vi.runOnlyPendingTimersAsync();
  vi.useRealTimers();
});

describe('BottomSheet', () => {
  it('is the page ground (class page-ground), though portalled outside <main>', async () => {
    vi.useFakeTimers();
    render(BottomSheet, { props: { open: true, title: 'Node detail' } });
    await tick();
    const sheet = screen.getByLabelText('Node detail');
    expect(sheet.classList.contains('page-ground')).toBe(true);
    expect(sheet.classList.contains('nous-sheet')).toBe(true);
    expect(sheet.closest('main')).toBeNull(); // portalled: the route's <main> cannot hand it the tokens
  });
});
