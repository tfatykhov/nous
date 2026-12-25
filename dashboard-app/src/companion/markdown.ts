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
// Single underscores at word boundaries can mark emphasis. Identifiers stay literal.

import type { Part } from './talk.svelte';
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
  // `start`: the number of the first item, when it is not 1.
  | { type: 'list'; ordered: boolean; items: InlineNode[][]; start?: number }
  // `text`: words to be used elsewhere, such as a drafted message; only where the chat asks.
  // `open`: the end of the block is still to come.
  | { type: 'codeblock'; value: string; lang?: string; text?: true; open?: true }
  | { type: 'quote'; children: BlockNode[]; open?: true };

function plainWords(nodes: InlineNode[]): string {
  return nodes.map(node => {
    if ('value' in node) return node.value;
    const words = plainWords(node.children);
    return node.type === 'link' && node.href !== words ? words + ' (' + node.href + ')' : words;
  }).join('');
}

/** Copy what the reader sees, without the quote marks, formatting or any buttons. */
export function plainText(blocks: BlockNode[]): string {
  return blocks.map(block => {
    switch (block.type) {
      case 'quote': return plainText(block.children);
      case 'codeblock': return block.value;
      case 'list':
        return block.items.map((line, i) =>
          (block.ordered ? (block.start ?? 1) + i + '. ' : '- ') + plainWords(line)
        ).join('\n');
      case 'table':
        return [block.header, ...block.cells].map(row =>
          row.map(cell => plainWords(parseInline(cell))).join('\t')
        ).join('\n');
      default: return plainWords(block.children);
    }
  }).join('\n\n');
}

/** Only the reply's words and web links belong on the clipboard. */
export function replyText(parts: readonly Part[]): string {
  return parts.map(part => {
    if (part.type === 'text') return plainText(parseMarkdown(part.text ?? '', { tables: true }));
    if (part.type === 'web_media') return `${part.title}\n${part.url}`;
    return '';
  }).filter(words => words.trim()).join('\n\n');
}

// Emoji are not read. The same list as in the app, so that both say the same.
const EMOJI = /[\u{1F000}-\u{1FAFF}\u2600-\u27BF\u2B00-\u2BFF\u2300-\u23FF\u200D\uFE0F\u20E3]/gu;
const WORDS_LANG = /^(?:text|txt|markdown|md|email|mail)$/i;
const ON_SCREEN: Record<string, string> = {
  table: 'Table on screen.', codeblock: 'Code on screen.', chart: 'Chart on screen.', card: 'Card on screen.', surface: 'Card on screen.',
};

const withoutEmoji = (words: string) => words.replace(EMOJI, ' ').replace(/ {2,}/g, ' ').trim();
const bareAddress = (words: string) => words.trim().replace(/^https?:\/\//i, '').replace(/\/$/, '');

function spokenWords(nodes: InlineNode[]): string {
  return nodes.map(node => {
    if ('value' in node) return node.value;
    const words = spokenWords(node.children);
    if (node.type !== 'link') return words;
    return /^\s*(?:https?:\/\/|www\.)\S+\s*$/i.test(words) || bareAddress(words) === bareAddress(node.href) ? 'Link' : words;
  }).join('');
}

function spokenBlocks(blocks: BlockNode[]): string[] {
  return blocks.flatMap(block => {
    switch (block.type) {
      case 'quote': return spokenBlocks(block.children);
      case 'table': return ON_SCREEN.table;
      case 'codeblock': return WORDS_LANG.test(block.lang ?? '') ? withoutEmoji(block.value) : ON_SCREEN.codeblock;
      case 'list': return block.items.map((line, i) => {
        const words = withoutEmoji(spokenWords(line));
        return words && block.ordered ? (block.start ?? 1) + i + '. ' + words : words;
      });
      default: return withoutEmoji(spokenWords(block.children));
    }
  });
}

/** What Read aloud says, one text per paragraph, heading or list item. Empty when only the screen has it.
 * The examples in tests/fixtures/chat/spoken.json are shared with the app. */
export function spokenText(parts: readonly Part[]): string[] {
  const onScreen = new Set(Object.values(ON_SCREEN));
  const texts = parts
    .flatMap(part => part.type === 'text' ? spokenBlocks(parseMarkdown(part.text ?? '', { tables: true })) : (ON_SCREEN[part.type] ?? ''))
    .filter(Boolean)
    .filter((words, i, all) => words !== all[i - 1] || !onScreen.has(words));
  return texts.every(words => onScreen.has(words)) ? [] : texts;
}

// Reading time stays in step with the length of the text: `(?!\s)` keeps
// `\s+` from scanning the same spaces again.
const UNORDERED = /^\s*[-*+]\s+(?!\s)(.*)$/;
// Ten digits or more are no number of a list: a browser cannot count from there.
const ORDERED = /^\s*(\d{1,9})[.)]\s+(?!\s)(.*)$/;
const HEADING = /^(#{1,6})\s+(?!\s)(.*)$/;
const FENCE = /^\s*```(.*)$/;
// Code, and stars between two digits (30*20*10): a star in there is no mark.
const PLAIN_STARS = /`[^`]*`|\d\*{1,99}(?=\d)/g;
// It may hold one pair of brackets: https://en.wikipedia.org/wiki/Foo_(bar)
const ADDRESS = /^[^\s()<>"`]*(?:\([^\s()<>"`]*\)[^\s()<>"`]*)?/;
// What an address can end with; other signs behind it belong to the sentence.
const ADDRESS_END = /[\p{L}\p{Nd}/)=&#+\-_~]/u;

// A further backtick makes the line text with code in it (```npm i```), not a
// fence. FENCE itself stays the wider rule: the server keeps model text inside
// a card's code block by escaping every line FENCE matches (card_text).
function fenceOf(line: string): RegExpExecArray | null {
  const match = FENCE.exec(line);
  return match && !/[^`]`/.test(match[1]) ? match : null;
}

// The last line of a growing text that may become the mark of a fence.
const HALF_FENCE = /^\s*(?:`{1,2}|~{1,2})$/;
const TEXT_LANG = /^(?:text|txt|plain|plaintext|markdown|md|email)$/i;
// A tab, a line of a drawing, or a gap between words that does not follow a sentence: the columns need
// one width for every sign, and lines that do not wrap.
export const ALIGNED = /\t|[\u2500-\u257f]|[^\s.!?:] {2,}\S/;

// `open`: the block is still being written. Without a language it is text until something in it says
// code, so that it changes its look once at most.
function isText(lang: string, value: string, open: boolean): boolean {
  if (ALIGNED.test(value)) return false;
  return lang ? TEXT_LANG.test(lang) : open || /[^\n]{81}/.test(value);
}

// A line of a quote; ">=" is a limit. The same rules as in the app's reader (Markdown.kt).
const QUOTE = /^ {0,3}>(?!=) ?(.*)$/;

function starsEnd(s: string, from: number): number {
  let at = from;
  while (s[at] === '*') at += 1;
  return at;
}

const spaceAt = (s: string, at: number) => at >= s.length || /\s/.test(s[at]);

// Where the star `mark` at `from` closes, or -1. A star after a space closes
// nothing: it is plain (`2 * 3`), or it opens something itself.
function closing(s: string, mark: string, from: number): number {
  let end = s.indexOf(mark, from + mark.length);
  while (end > 0 && spaceAt(s, end - 1)) {
    let after = starsEnd(s, end);
    if (!spaceAt(s, after)) {
      // A longer mark, bold inside italic, is passed over as a whole. The same
      // mark once more leaves this one open (`*.py` before a later *word*).
      const run = after - end;
      const inner = run > mark.length && run <= 3 ? closing(s, s.slice(end, after), end) : -1;
      if (inner < 0) return -1;
      after = inner + run;
    }
    end = s.indexOf(mark, after);
  }
  return end;
}

// Pair single underscores in one pass, including when a streaming reply is still incomplete.
// Code is already blanked in marks. Hide address underscores too, even from an opener before the address.
function underscores(marks: string): Map<number, number> {
  const pairs = new Map<number, number>();
  if (!marks.includes('_')) return pairs;
  const masked = marks.replace(/https?:\/\/[^\s<>"\x60]+|\]\([^)\n]*\)/gi, address => address.replaceAll('_', '.'));
  let start = -1;
  for (const match of masked.matchAll(/_+/g)) {
    const at = match.index;
    if (match[0].length > 1) {
      start = -1;
      continue;
    }
    const before = masked[at - 1] ?? '';
    const after = masked[at + 1] ?? '';
    if (start >= 0 && !/\s/.test(before) && !/[\p{L}\p{Nd}]/u.test(after)) {
      const inside = marks.slice(start + 1, at);
      if (!inside.includes('_') || /\s/.test(inside)) pairs.set(start, at);
      start = -1;
    } else if (after && !/\s/.test(after) && !/[\p{L}\p{Nd}]/u.test(before)) {
      start = at;
    }
  }
  return pairs;
}

function withoutOuterBackticks(s: string): string {
  let from = 0;
  let to = s.length;
  while (s[from] === '`') from += 1;
  while (to > from && s[to - 1] === '`') to -= 1;
  return s.slice(from, to);
}

// `inLabel`: `src` is the label of a link; an address in it is no link of its own.
export function parseInline(src: string, inLabel = false): InlineNode[] {
  // `src` with its code and its plain stars blanked out: here the marks are found.
  const marks = src.replace(PLAIN_STARS, (m) => '.'.repeat(m.length));
  const slants = underscores(marks);
  const out: InlineNode[] = [];
  let buffer = '';
  const flush = () => {
    if (buffer !== '') {
      out.push({ type: 'text', value: buffer });
      buffer = '';
    }
  };

  // The next `]` and `)`, or the end of the text, and the end of the stars at
  // `i`. Kept until passed, so that no mark is searched twice.
  const next = (mark: string, from: number) => {
    const at = src.indexOf(mark, from);
    return at < 0 ? src.length : at;
  };
  let bracket = -1;
  let paren = -1;
  let stars = -1;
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

    if (src[i] === '[') {
      if (bracket < i) bracket = next(']', i);
      if (paren < bracket) paren = next(')', bracket);
      // A link does not end inside code: there `marks` has no bracket.
      if (src[bracket + 1] === '(' && marks[paren] === ')') {
        // A picture is shown as a link and never loaded; its `!` goes.
        if (buffer !== '' && src[i - 1] === '!') buffer = buffer.slice(0, -1);
        flush();
        const text = src.slice(i + 1, bracket);
        const label = parseInline(text, true);
        const paired = bracket + 2 + ADDRESS.exec(src.slice(bracket + 2))![0].length;
        const end = src[paired] === ')' ? paired : paren;
        const href = src.slice(bracket + 2, end).trim();
        // Scheme gate at PARSE time: a javascript:/data: href never becomes a
        // link node at all, so no renderer can accidentally honour it.
        if (isSafeUrl(href)) {
          if (label.length === 0) label.push({ type: 'text', value: href });
          out.push({ type: 'link', href, children: label });
        } else {
          // One by one: a very long label would not fit into one call.
          for (const node of label) out.push(node);
          if (href !== '' && href !== withoutOuterBackticks(text)) {
            buffer = label.length > 0 ? ` (${href})` : `(${href})`;
          }
        }
        i = end + 1;
        continue;
      }
    }

    // A bare address is a link too, except in a label, which is one already.
    const scheme = inLabel ? null : /^https?:\/\//.exec(rest);
    if (scheme) {
      let end = ADDRESS.exec(rest)![0].length;
      while (!ADDRESS_END.test(rest[end - 1])) end -= 1;
      if (end > scheme[0].length) {
        flush();
        const href = rest.slice(0, end);
        out.push({ type: 'link', href, children: [{ type: 'text', value: href }] });
        i += end;
        continue;
      }
    }

    const close = slants.get(i);
    if (close !== undefined) {
      flush();
      out.push({ type: 'em', children: parseInline(src.slice(i + 1, close), inLabel) });
      i = close + 1;
      continue;
    }

    // Stars before a space open nothing, nor do plain ones.
    if (src[i] === '*') {
      if (stars <= i) stars = starsEnd(src, i);
      if (spaceAt(src, stars) || marks[i] !== '*') {
        buffer += src.slice(i, stars);
        i = stars;
        continue;
      }
    }

    // `***both***` is handled as its own opener. MIXED nesting of the two
    // emphasis widths (`**bold *and italic***`) is NOT supported: resolving it
    // needs CommonMark's delimiter-run stack, which is far more machinery than
    // agent-authored status text warrants. Such input degrades to literal
    // asterisks rather than being dropped.
    if (rest.startsWith('***')) {
      const end = closing(marks, '***', i);
      if (end > i + 3) {
        flush();
        out.push({
          type: 'strong',
          children: [{ type: 'em', children: parseInline(src.slice(i + 3, end), inLabel) }],
        });
        i = end + 3;
        continue;
      }
    }

    if (rest.startsWith('**')) {
      const end = closing(marks, '**', i);
      if (end > i + 2) {
        flush();
        out.push({ type: 'strong', children: parseInline(src.slice(i + 2, end), inLabel) });
        i = end + 2;
        continue;
      }
    }

    // A star behind a plain star opens nothing.
    if (src[i] === '*' && (buffer === '' || src[i - 1] !== '*')) {
      const end = closing(marks, '*', i);
      if (end > i + 1) {
        flush();
        out.push({ type: 'em', children: parseInline(src.slice(i + 1, end), inLabel) });
        i = end + 1;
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

// `tables`: a reply of the chat, with tables, text blocks and quotes. `quotes`: how many may stand in one
// another; beyond that the mark is text, as in a card, where "> 90 % for five minutes" is a limit.
export function parseMarkdown(
  src: string,
  { tables = false, streaming = false, quotes = tables ? 4 : 0 }: { tables?: boolean; streaming?: boolean; quotes?: number } = {},
): BlockNode[] {
  const lines = src.split(/\r?\n/);
  if (streaming && HALF_FENCE.test(lines.at(-1)!)) lines.pop();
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

    // Where tables are drawn, ~~~ is a fence too, as the server reads it.
    const fence = (tables && /^\s*~~~(.*)$/.exec(line)) || fenceOf(line);
    if (fence) {
      flushParagraph();
      if (streaming && i === lines.length - 1) break; // its language is still being written
      const body: string[] = [];
      const ticks = /^(`+|~+)/.exec(line.trim())![0];
      // Only the same marks end it, at least as many as began it: "```bash" in
      // between is a line of the block.
      const closes = (s: string) => s.startsWith(ticks) && s === ticks[0].repeat(s.length);
      i += 1;
      while (i < lines.length && !closes(lines[i].trim())) {
        body.push(lines[i]);
        i += 1;
      }
      const lang = fence[1].trim();
      const value = body.join('\n');
      const open = streaming && i === lines.length;
      const text = tables && isText(lang, value, open);
      i += 1; // consume the closing fence (or run off the end unterminated)
      blocks.push({ type: 'codeblock', value, ...(lang ? { lang } : {}), ...(text ? { text } : {}), ...(open ? { open } : {}) });
      continue;
    }

    if (quotes > 0 && QUOTE.test(line)) {
      const inside: string[] = [];
      let next = i;
      for (let m; next < lines.length && (m = QUOTE.exec(lines[next])); next += 1) inside.push(m[1]);
      const open = streaming && (next === lines.length || (next === lines.length - 1 && lines[next] === ''));
      // A figure alone is a limit, not a quote: "> 100", "> 5 %".
      if (open || inside.length > 1 || !NUMBER.test(inside[0].trim())) {
        flushParagraph();
        const children = parseMarkdown(inside.join('\n'), { tables, streaming: open, quotes: quotes - 1 });
        blocks.push({ type: 'quote', children, ...(open ? { open } : {}) });
        i = next;
        continue;
      }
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
      let start = 1;
      while (i < lines.length) {
        const match = (ordered ? ORDERED : UNORDERED).exec(lines[i]);
        if (!match) break;
        const item = match.at(-1)!;
        if (ordered) {
          const number = Number(match[1]);
          // Numbers are shown as written: one that does not count on starts a
          // list of its own. Only "1. 1. 1." counts by itself.
          const mark = lines[i].slice(0, lines[i].length - item.length);
          if (items.length === 0) start = number;
          else if (
            number !== start + items.length &&
            (number !== start || !lines[i - 1].startsWith(mark))
          )
            break;
        }
        items.push(parseInline(item));
        i += 1;
      }
      blocks.push({ type: 'list', ordered, items, ...(start !== 1 ? { start } : {}) });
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
