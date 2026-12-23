// F092: markdown-lite parser for the basic catalog's Text component.
//
// Produces a small AST that Text.svelte renders with ordinary Svelte
// elements. There is deliberately no `{@html}` anywhere on this path: Text
// content is agent-authored and reaches us over the wire, so it is never
// trusted as markup.
//
// UPSTREAM CONTRADICTION: the basic catalog describes Text as supporting
// "simple Markdown formatting (i.e. without HTML, images, or links)", but the
// official conformance fixture 35_markdown-text.json renders
// "[Link to Google](https://google.com)". The fixture wins — we parse links,
// and gate them on the same scheme allowlist `openUrl` uses.
//
// Emphasis is `*…*` only, NOT `_…_`: agent text is full of snake_case
// identifiers (com_nous_nonce, surface_id) that `_` emphasis would shred.

import { isSafeUrl } from './functions';

export type InlineNode =
  | { type: 'text'; value: string }
  | { type: 'strong'; children: InlineNode[] }
  | { type: 'em'; children: InlineNode[] }
  | { type: 'code'; value: string }
  | { type: 'link'; href: string; children: InlineNode[] };

export interface TableBlock {
  type: 'table';
  header: string[];
  alignment: ('left' | 'right' | 'center')[];
  cells: string[][];
}

export type BlockNode =
  | TableBlock
  | { type: 'heading'; level: number; children: InlineNode[] }
  | { type: 'paragraph'; children: InlineNode[] }
  | { type: 'list'; ordered: boolean; items: InlineNode[][] }
  | { type: 'codeblock'; value: string; lang?: string };

// Reading time stays in step with the length of the text: `(?!\s)` keeps
// `\s+` from scanning the same spaces again.
const UNORDERED = /^\s*[-*+]\s+(?!\s)(.*)$/;
const ORDERED = /^\s*\d+[.)]\s+(?!\s)(.*)$/;
const HEADING = /^(#{1,6})\s+(?!\s)(.*)$/;
const FENCE = /^\s*```(.*)$/;

export function parseInline(src: string): InlineNode[] {
  const out: InlineNode[] = [];
  let buffer = '';
  const flush = () => {
    if (buffer !== '') {
      out.push({ type: 'text', value: buffer });
      buffer = '';
    }
  };

  let close = -2;
  let paren = -2;
  let i = 0;
  while (i < src.length) {
    const rest = src.slice(i);

    // Inline code wins over every other marker — nothing nests inside it.
    if (rest[0] === '`') {
      const end = rest.indexOf('`', 1);
      if (end > 0) {
        flush();
        out.push({ type: 'code', value: rest.slice(1, end) });
        i += end + 1;
        continue;
      }
    }

    // Link text up to 300 characters and address up to 2,000 (longer stays plain
    // text). The nearest `]` and `)` are remembered, so no mark is searched twice.
    if (src[i] === '[') {
      close = close === -1 || close > i ? close : src.indexOf(']', i + 1);
      if (close > 0 && close - i <= 301 && src[close + 1] === '(') {
        paren = paren === -1 || paren > close + 1 ? paren : src.indexOf(')', close + 2);
        if (paren > 0 && paren - close <= 2002) {
          flush();
          const label = parseInline(src.slice(i + 1, close));
          const href = src.slice(close + 2, paren).trim();
          // Scheme gate at PARSE time: a javascript:/data: href never becomes a
          // link node at all, so no renderer can accidentally honour it.
          if (isSafeUrl(href)) out.push({ type: 'link', href, children: label });
          else out.push(...label);
          i = paren + 1;
          continue;
        }
      }
    }

    // `***both***` is handled as its own opener. MIXED nesting of the two
    // emphasis widths (`**bold *and italic***`) is NOT supported: resolving it
    // needs CommonMark's delimiter-run stack, which is far more machinery than
    // agent-authored status text warrants. Such input degrades to literal
    // asterisks rather than being dropped.
    if (rest.startsWith('***')) {
      const end = rest.indexOf('***', 3);
      if (end > 3) {
        flush();
        out.push({
          type: 'strong',
          children: [{ type: 'em', children: parseInline(rest.slice(3, end)) }],
        });
        i += end + 3;
        continue;
      }
    }

    if (rest.startsWith('**')) {
      const end = rest.indexOf('**', 2);
      if (end > 2) {
        flush();
        out.push({ type: 'strong', children: parseInline(rest.slice(2, end)) });
        i += end + 2;
        continue;
      }
    }

    if (rest[0] === '*') {
      const end = rest.indexOf('*', 1);
      if (end > 1) {
        flush();
        out.push({ type: 'em', children: parseInline(rest.slice(1, end)) });
        i += end + 1;
        continue;
      }
    }

    // Unmatched marker: fall through and keep it as literal text.
    buffer += src[i];
    i += 1;
  }
  flush();
  return out;
}

// As in nous/tables_to_lists.py. An escaped pipe belongs to the cell, even at the end.
function cellsOf(line: string): string[] {
  const s = line.trim();
  const cells: string[] = [];
  let value = '';
  for (let i = s.startsWith('|') ? 1 : 0; i < s.length; i++) {
    if (s[i] === '\\' && s[i + 1] === '|') {
      value += '|';
      i++;
    } else if (s[i] === '|') {
      cells.push(value.trim());
      value = '';
    } else value += s[i];
  }
  if (value.trim() || !s.endsWith('|')) cells.push(value.trim());
  return cells;
}

const NUMBER = /^[+-]?\p{Sc}?\s*\d[\d.,]*(?:\s*(?:[%\u2030]|\p{Sc}|[\p{L}\u00b0]+(?:\/\p{L}+)?))?$/u;

function tableAt(lines: string[], index: number): { block: TableBlock; next: number } | null {
  if (!lines[index].includes('|') || !lines[index + 1]?.includes('|')) return null;
  const header = cellsOf(lines[index]);
  const rule = cellsOf(lines[index + 1]);
  if (!header.length || rule.length !== header.length || !rule.every((s) => s.includes('-') && /^[-:]+$/.test(s))) return null;
  const cells: string[][] = [];
  // Visit only actual cells. Padding every short row to a long header would cost width times height.
  const numeric: boolean[] = [];
  let next = index + 2;
  while (lines[next]?.includes('|')) {
    const row = cellsOf(lines[next++]);
    if (!row.some(Boolean)) continue;
    cells.push(row);
    row.forEach((cell, col) => {
      if (cell && numeric[col] !== false) numeric[col] = NUMBER.test(cell);
    });
  }
  const alignment = rule.map((s, col) => {
    if (numeric[col] || (s.endsWith(':') && !s.startsWith(':'))) return 'right';
    return s.startsWith(':') && s.endsWith(':') ? 'center' : 'left';
  });
  return { block: { type: 'table', header, alignment, cells }, next };
}

export function parseMarkdown(src: string, { tables = false, streaming = false } = {}): BlockNode[] {
  const lines = src.split(/\r?\n/);
  const blocks: BlockNode[] = [];
  // Locate the unfinished tail once. A real table or code block below still consumes its own lines.
  let tail = lines.length;
  if (tables && streaming) {
    while (tail && !lines[tail - 1].trim()) tail--;
    while (tail && lines[tail - 1].trimStart().startsWith('|')) tail--;
  }
  let paragraph: string[] = [];

  const flushParagraph = () => {
    if (paragraph.length === 0) return;
    // Soft line breaks are preserved (joined with \n, rendered pre-wrap)
    // rather than collapsed to spaces: agents lay text out deliberately.
    blocks.push({ type: 'paragraph', children: parseInline(paragraph.join('\n')) });
    paragraph = [];
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    const marker = tables && line.trimStart().startsWith('~~~') ? /^\s*~~~(.*)$/ : FENCE;
    const fence = marker.exec(line);
    if (fence) {
      flushParagraph();
      const body: string[] = [];
      i += 1;
      while (i < lines.length && !marker.test(lines[i])) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1; // consume the closing fence (or run off the end unterminated)
      const lang = fence[1].trim();
      blocks.push({ type: 'codeblock', value: body.join('\n'), ...(lang ? { lang } : {}) });
      continue;
    }

    if (tables) {
      const table = tableAt(lines, i);
      if (table) {
        flushParagraph();
        blocks.push(table.block);
        i = table.next;
        continue;
      }
      if (i >= tail) break;
    }

    const heading = HEADING.exec(line);
    if (heading) {
      flushParagraph();
      blocks.push({
        type: 'heading',
        level: heading[1].length,
        children: parseInline(heading[2].trim()),
      });
      i += 1;
      continue;
    }

    if (UNORDERED.test(line) || ORDERED.test(line)) {
      flushParagraph();
      const ordered = !UNORDERED.test(line);
      const items: InlineNode[][] = [];
      while (i < lines.length) {
        const match = (ordered ? ORDERED : UNORDERED).exec(lines[i]);
        if (!match) break;
        items.push(parseInline(match[1]));
        i += 1;
      }
      blocks.push({ type: 'list', ordered, items });
      continue;
    }

    if (line.trim() === '') {
      flushParagraph();
      i += 1;
      continue;
    }

    paragraph.push(line);
    i += 1;
  }
  flushParagraph();
  return blocks;
}
