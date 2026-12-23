import { describe, it, expect, beforeEach } from 'vitest';
import { render } from '@testing-library/svelte';
import Text from './Text.svelte';
import { store } from '../store.svelte';

// Render-level companion to markdown.test.ts. The parser tests prove the AST
// is right; these prove the AST reaches the DOM as real elements — and, in
// particular, that MarkdownInline leaks no whitespace. Paragraphs render with
// `white-space: pre-wrap`, so a newline between two inline nodes in the
// template would show up as a visible gap mid-sentence; that is invisible to
// an AST test and obvious here.

const SURFACE = 'text-test-surface';

function renderText(text: unknown, extra: Record<string, unknown> = {}) {
  store.reset();
  store.apply(null, {
    version: 'v1.0',
    createSurface: { surfaceId: SURFACE, catalogId: 'basic', components: [], dataModel: { who: 'Ada' } },
  } as never);
  return render(Text, {
    props: { surfaceId: SURFACE, comp: { id: 't', component: 'Text', text, ...extra } },
  });
}

describe('Text — markdown rendering', () => {
  beforeEach(() => store.reset());

  it('renders bold and italic without inserting stray whitespace', () => {
    const { container } = renderText('This is **bold** text and *italic* text.');
    const p = container.querySelector('p')!;
    expect(p.querySelector('strong')?.textContent).toBe('bold');
    expect(p.querySelector('em')?.textContent).toBe('italic');
    expect(p.textContent).toBe('This is bold text and italic text.');
  });

  it('renders headings at the right level', () => {
    expect(renderText('# One').container.querySelector('h1')?.textContent).toBe('One');
    expect(renderText('### Markdown Rendering').container.querySelector('h3')?.textContent).toBe(
      'Markdown Rendering',
    );
  });

  it('renders a bullet list as a real ul/li', () => {
    const { container } = renderText('- List item 1\n- List item 2');
    const items = Array.from(container.querySelectorAll('ul li')).map((li) => li.textContent);
    expect(items).toEqual(['List item 1', 'List item 2']);
  });

  it('counts a numbered list on after a blank line', () => {
    const { container } = renderText('1. Stop\n\n2. Copy\n\n3. Start');
    expect(Array.from(container.querySelectorAll('ol')).map((ol) => ol.start)).toEqual([1, 2, 3]);
  });

  it('renders an allowed link with target and rel', () => {
    const { container } = renderText('[Link to Google](https://google.com)');
    const a = container.querySelector('a')!;
    expect(a.getAttribute('href')).toBe('https://google.com');
    expect(a.getAttribute('target')).toBe('_blank');
    expect(a.getAttribute('rel')).toBe('noopener noreferrer');
    expect(a.textContent).toBe('Link to Google');
  });

  it('renders a javascript: link as text, emitting no anchor at all', () => {
    const { container } = renderText('[click](javascript:alert)');
    expect(container.querySelector('a')).toBeNull();
    expect(container.textContent).toContain('click');
  });

  it('never emits raw HTML from the text body', () => {
    const { container } = renderText('<img src=x onerror=alert(1)> plain');
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('lets no address or picture bring in markup, a script or another scheme', () => {
    const hostile = [
      '![<img src=x onerror=alert(1)>](https://a.b/"onmouseover="alert(1))',
      '![x](javascript:alert(1)) [y](data:text/html,<script>alert(1)</script>) ![](vbscript:x)',
      'https://a.b/"><script>alert(1)</script> javascript:https://a.b view-source:x',
      '[<b>z</b>](https://a.b/<script>)',
    ];
    const { container } = renderText(hostile.join('\n\n'));
    expect(container.querySelector('img, script, b')).toBeNull();
    const links = Array.from(container.querySelectorAll('a'));
    expect(links.length).toBeGreaterThan(2);
    for (const a of links) {
      expect(a.getAttribute('href')).toMatch(/^https:\/\/a\.b/);
      expect(['class', 'href', 'rel', 'target']).toEqual(expect.arrayContaining(a.getAttributeNames()));
    }
    expect(container.textContent).toContain('x (javascript:alert(1))');
    expect(container.textContent).toContain('<script>alert(1)</script>');
  });

  it('renders inline code and fenced code blocks', () => {
    expect(renderText('use `npm run test`').container.querySelector('code')?.textContent).toBe(
      'npm run test',
    );
    expect(renderText('```\nx = 1\n```').container.querySelector('pre code')?.textContent).toBe(
      'x = 1',
    );
  });

  it('leaves a quote mark in a card as written, and a text block there as the code block it was', () => {
    const { container } = renderText('> 90 % for five minutes\n\n```text\nHi\n```');
    expect(container.querySelector('blockquote')).toBeNull();
    expect(container.querySelector('p')?.textContent).toBe('> 90 % for five minutes');
    expect(container.querySelector('pre code')?.textContent).toBe('Hi');
    expect(container.querySelector('button')).toBeNull();
  });

  it('draws a quote in a reply of the chat', () => {
    const { container } = render(Text, {
      props: { surfaceId: '', tables: true, comp: { id: 't', component: 'Text', text: '> Said **so**\n> - one' } },
    });
    expect(container.querySelector('blockquote p strong')?.textContent).toBe('so');
    expect(container.querySelector('blockquote li')?.textContent).toBe('one');
  });

  it('resolves a DynamicString binding before parsing it as markdown', () => {
    const { container } = renderText({ call: 'formatString', args: { value: '**${/who}**' } });
    expect(container.querySelector('strong')?.textContent).toBe('Ada');
  });

  it('applies the caption variant to the block wrapper', () => {
    const { container } = renderText('small print', { variant: 'caption' });
    expect(container.querySelector('.md')?.classList.contains('caption')).toBe(true);
  });
});
