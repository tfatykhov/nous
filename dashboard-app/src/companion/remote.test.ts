import { describe, it, expect } from 'vitest';
import { foreignHost } from './remote';

describe('foreignHost', () => {
  it.each(['/a.png', 'a.png', '../a.png', '?x=1', '#x', `${location.origin}/a.png`, 'data:image/png;base64,AA', 'blob:http://x/1', 'javascript:1', ''])(
    'is null for Nous itself or an address that requests nothing (%s)',
    (raw) => expect(foreignHost(raw)).toBeNull(),
  );

  it.each([
    ['https://example.com/a', 'example.com'],
    ['http://localhost:9999/a', 'localhost'],
    ['//example.com/a', 'example.com'],
    ['https://EXAMPLE.com./a', 'example.com.'],
    ['https://[::1]/a', '[::1]'],
  ])('names the host of %s', (raw, host) => expect(foreignHost(raw)).toBe(host));
});
