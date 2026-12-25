import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, it, expect } from 'vitest';
import { ALIGNED, parseInline, parseMarkdown, replyText, spokenText, type BlockNode, type InlineNode } from './markdown';
import type { Part } from './talk.svelte';

// Inlined rather than imported across the repo root: this is the exact `text`
// value of the `markdown_content` component in
// tests/fixtures/a2ui/examples/35_markdown-text.json.
const FIXTURE_35 =
  '# Heading 1\n\nThis is **bold** text and *italic* text.\n\n- List item 1\n- List item 2\n\n[Link to Google](https://google.com)';

// Annotated so the literal narrows to the 'text' member of the union rather
// than widening `type` to string.
const text = (value: string): InlineNode => ({ type: 'text', value });
const code = (value: string): InlineNode => ({ type: 'code', value });
const strong = (...children: InlineNode[]): InlineNode => ({ type: 'strong', children });
const em = (...children: InlineNode[]): InlineNode => ({ type: 'em', children });
const link = (href: string, label = href): InlineNode => ({ type: 'link', href, children: [text(label)] });

describe('parseMarkdown — conformance fixture 35', () => {
  const blocks = parseMarkdown(FIXTURE_35);

  it('produces the expected four blocks', () => {
    expect(blocks.map((b) => b.type)).toEqual(['heading', 'paragraph', 'list', 'paragraph']);
  });

  it('parses the whole fixture to the expected AST', () => {
    expect(blocks).toEqual([
      { type: 'heading', level: 1, children: [text('Heading 1')] },
      {
        type: 'paragraph',
        children: [
          text('This is '),
          { type: 'strong', children: [text('bold')] },
          text(' text and '),
          { type: 'em', children: [text('italic')] },
          text(' text.'),
        ],
      },
      {
        type: 'list',
        ordered: false,
        items: [[text('List item 1')], [text('List item 2')]],
      },
      {
        type: 'paragraph',
        children: [
          { type: 'link', href: 'https://google.com', children: [text('Link to Google')] },
        ],
      },
    ] satisfies BlockNode[]);
  });

  it('keeps the sibling title_text "### Markdown Rendering" as a level-3 heading', () => {
    expect(parseMarkdown('### Markdown Rendering')).toEqual([
      { type: 'heading', level: 3, children: [text('Markdown Rendering')] },
    ]);
  });
});

describe('parseMarkdown — blocks', () => {
  it('reads heading levels 1 through 6', () => {
    for (let level = 1; level <= 6; level++) {
      expect(parseMarkdown('#'.repeat(level) + ' T')).toEqual([
        { type: 'heading', level, children: [text('T')] },
      ]);
    }
  });

  it('requires a space after the hashes', () => {
    expect(parseMarkdown('#NotAHeading')[0].type).toBe('paragraph');
  });

  it('keeps soft line breaks inside one paragraph', () => {
    expect(parseMarkdown('one\ntwo')).toEqual([{ type: 'paragraph', children: [text('one\ntwo')] }]);
  });

  it('splits paragraphs on a blank line', () => {
    expect(parseMarkdown('one\n\ntwo').map((b) => b.type)).toEqual(['paragraph', 'paragraph']);
  });

  it('parses unordered lists with any bullet marker', () => {
    for (const marker of ['-', '*', '+']) {
      expect(parseMarkdown(`${marker} a\n${marker} b`)).toEqual([
        { type: 'list', ordered: false, items: [[text('a')], [text('b')]] },
      ]);
    }
  });

  it('parses ordered lists and marks them ordered', () => {
    expect(parseMarkdown('1. first\n2) second')).toEqual([
      { type: 'list', ordered: true, items: [[text('first')], [text('second')]] },
    ]);
  });

  it('shows the numbers of a list as they are written', () => {
    const numbers = (src: string) =>
      parseMarkdown(src).flatMap((b) => (b.type === 'list' ? b.items.map((_, k) => (b.start ?? 1) + k) : []));
    expect(numbers('1. Stop\n\n2. Copy\n\nLater:\n\n7. Start\n8. Check')).toEqual([1, 2, 7, 8]);
    expect(numbers('24. a\n26. b\n31. c')).toEqual([24, 26, 31]);
    expect(numbers('3. a\n2. b\n1. c')).toEqual([3, 2, 1]);
    expect(numbers('1. a\n   1. b\n   2. c\n2. d\n   1. e')).toEqual([1, 1, 2, 2, 1]);
    // Only the same number on every line counts by itself.
    expect(numbers('1. a\n1. b\n1. c')).toEqual([1, 2, 3]);
    // Ten digits and more are no list: a browser cannot count from there, so the number would be lost.
    expect(parseMarkdown('20261222101500. a')).toEqual([{ type: 'paragraph', children: [text('20261222101500. a')] }]);
  });

  it('parses inline markup inside list items', () => {
    expect(parseMarkdown('- has **bold**')).toEqual([
      {
        type: 'list',
        ordered: false,
        items: [[text('has '), { type: 'strong', children: [text('bold')] }]],
      },
    ]);
  });

  it('ends a list at the first non-item line', () => {
    expect(parseMarkdown('- a\nplain').map((b) => b.type)).toEqual(['list', 'paragraph']);
  });

  it('parses a fenced code block and keeps its body verbatim', () => {
    expect(parseMarkdown('```\nnot **bold** here\n```')).toEqual([
      { type: 'codeblock', value: 'not **bold** here' },
    ]);
  });

  it('records the fence language when present', () => {
    expect(parseMarkdown('```python\nx = 1\n```')).toEqual([
      { type: 'codeblock', value: 'x = 1', lang: 'python' },
    ]);
  });

  it('reads a fence line with a further backtick as text with code in it', () => {
    expect(parseMarkdown('Run:\n```npm i```\nThen wait.\n\n- one')).toEqual([
      { type: 'paragraph', children: [text('Run:\n'), code(''), code('npm i'), code(''), text('\nThen wait.')] },
      { type: 'list', ordered: false, items: [[text('one')]] },
    ]);
  });

  it('ends a code block at a line of backticks only, at least as many as began it', () => {
    expect(parseMarkdown('```\na\n```bash\n```b```\n```\nc')).toEqual([
      { type: 'codeblock', value: 'a\n```bash\n```b```' },
      { type: 'paragraph', children: [text('c')] },
    ]);
    expect(parseMarkdown('````\n```bash\nnpm i\n```\n````\nafter')).toMatchObject([
      { type: 'codeblock', value: '```bash\nnpm i\n```' },
      { type: 'paragraph' },
    ]);
  });

  it('takes ~~~ as a fence only where tables are drawn, closed by its own marks', () => {
    const src = '~~~md\n```\nA | B\n~~~~\nafter';
    expect(parseMarkdown(src, { tables: true })).toEqual([
      { type: 'codeblock', value: '```\nA | B', lang: 'md', text: true },
      { type: 'paragraph', children: [text('after')] },
    ]);
    expect(parseMarkdown('~~~\na\n~~~')).toEqual([{ type: 'paragraph', children: [text('~~~\na\n~~~')] }]);
  });

  it('closes an unterminated fence at end of input', () => {
    expect(parseMarkdown('```\ndangling')).toEqual([{ type: 'codeblock', value: 'dangling' }]);
  });

  it('returns no blocks for empty or whitespace-only input', () => {
    expect(parseMarkdown('')).toEqual([]);
    expect(parseMarkdown('\n\n')).toEqual([]);
  });
});

describe('parseMarkdown — quotes', () => {
  const p = (value: string): BlockNode => ({ type: 'paragraph', children: [text(value)] });
  const quote = (...children: BlockNode[]): BlockNode => ({ type: 'quote', children });
  const table = '> | a | b |\n> |---|---|\n> | 1 | 2 |';

  // The same cases as in the app's MarkdownTest.kt.
  const cases: [string, BlockNode[]][] = [
    ['> one', [quote(p('one'))]],
    ['>one', [quote(p('one'))]],
    ['   > one', [quote(p('one'))]],
    ['    > one', [p('    > one')]],
    ['>  one', [quote(p(' one'))]],
    ['He said:\n> one\n> two\nafter', [p('He said:'), quote(p('one\ntwo')), p('after')]],
    ['> one\r\n>\r\n> two', [quote(p('one'), p('two'))]],
    ['> one\n\n> two', [quote(p('one')), quote(p('two'))]],
    ['> - a\n> - b', [quote({ type: 'list', ordered: false, items: [[text('a')], [text('b')]] })]],
    ['> a\n> > b', [quote(p('a'), quote(p('b')))]],
    ['a > b', [p('a > b')]],
    ['```\n> one\n```', [{ type: 'codeblock', value: '> one' }]],
    ['> ```\n> x\nafter', [quote({ type: 'codeblock', value: 'x' }), p('after')]],
    ['>', [quote()]],
    ['> 100', [p('> 100')]],
    ['At most:\n> 5 %', [p('At most:\n> 5 %')]],
    ['>= 100 days', [p('>= 100 days')]],
    ['> 1\n> 2', [quote(p('1\n2'))]],
  ];
  for (const [src, blocks] of cases) {
    it(`reads ${JSON.stringify(src)}`, () => {
      expect(parseMarkdown(src, { tables: true })).toEqual(blocks);
    });
  }

  it('has none in a card, and at most four in one another', () => {
    expect(parseMarkdown('> one\n> two')).toEqual([p('> one\n> two')]);
    expect(parseMarkdown('>'.repeat(50_000), { tables: true })).toEqual([quote(quote(quote(quote(p('>'.repeat(49_996))))))]);
  });

  it('holds a table, and waits for one while the reply grows', () => {
    expect(parseMarkdown(table, { tables: true })).toMatchObject([{ type: 'quote', children: [{ type: 'table' }] }]);
    for (const src of ['> | a | b |', '> | a | b |\n']) {
      expect(parseMarkdown(src, { tables: true, streaming: true })).toEqual([{ ...quote(), open: true }]);
      expect(parseMarkdown(src, { tables: true })).toEqual([quote(p('| a | b |'))]);
    }
  });
});

describe('parseMarkdown — text blocks of the chat', () => {
  const long = 'Hello Alex, thank you for the notes, the plan for next week looks good to me so far.';
  const isText = (body: string, lang = '') => {
    const [block] = parseMarkdown('```' + lang + '\n' + body + '\n```', { tables: true });
    return block.type === 'codeblock' && block.value === body && block.text === true;
  };

  it('is text by its language, or without one by a line longer than 80 characters', () => {
    for (const lang of ['text', 'txt', 'plain', 'plaintext', 'markdown', 'md', 'email', 'Text']) {
      expect(isText('Hi', lang), lang).toBe(true);
    }
    expect(isText(`${long}\n\n  See **you**`)).toBe(true);
    expect(isText('x'.repeat(81))).toBe(true);
    expect(isText('x'.repeat(80))).toBe(false);
    expect(isText(long, 'bash')).toBe(false);
  });

  it('is code when something in it is aligned', () => {
    for (const line of ['a\tb', '└ a', 'Name  Price']) {
      expect(isText(`${long}\n${line}`), line).toBe(false);
      expect(isText(line, 'text'), line).toBe(false);
    }
  });

  it('takes two spaces after a sentence as text', () => {
    for (const line of ['One.  Two', 'One!  Two', 'One?  Two', 'Place:  here']) {
      expect(isText(line, 'text'), line).toBe(true);
    }
    expect(isText('One.  Two  three', 'text')).toBe(false);
  });

  it('is never marked in a card', () => {
    expect(parseMarkdown('```text\n' + long + '\n```')).toEqual([{ type: 'codeblock', value: long, lang: 'text' }]);
  });

  const growing: Record<string, string> = {
    'a drafted message': '```\n' + long + '\n\nBest\n```\nDone.',
    'a drafted message with a language': '```text\n' + long + '\n```\nDone.',
    'a command': '```\nnpm run build\n```\nDone.',
    'code with a language': '```python\nprint("a  b")\n```\nDone.',
    'a table after a long line': '```\n' + long + '\nName  Price\n```\nDone.',
    'a quote that begins with a number': '> 1 big step\n> and more\n\nDone.',
    'a limit': '> 100\nDone.',
    'a limit with =': '>= 100\nDone.',
    'a fence in a quote': '> ```\n> npm run build\n> ```\n\nDone.',
  };
  for (const [name, src] of Object.entries(growing)) {
    it(`changes the look of ${name} once at most while the reply grows`, () => {
      const look = (block: BlockNode | undefined): string =>
        !block ? '' : block.type === 'quote' ? `quote ${look(block.children[0])}`.trim() :
        block.type === 'codeblock' ? (block.text ? 'text' : ALIGNED.test(block.value) ? 'aligned' : 'code') : block.type;
      const looks: string[] = [];
      for (let end = 1; end <= src.length; end += 1) {
        const now = look(parseMarkdown(src.slice(0, end), { tables: true, streaming: true })[0]);
        // Nothing yet, or a quote with nothing in it yet, is no look of its own.
        if (now && now !== 'quote' && now !== looks.at(-1)) looks.push(now);
      }
      expect(looks.length, looks.join(' > ')).toBeLessThanOrEqual(2);
      expect(looks.at(-1)).toBe(look(parseMarkdown(src, { tables: true })[0]));
    });
  }

  it('is open until its closing mark is there, and does not show half of that mark', () => {
    const growing = (src: string) => parseMarkdown(src, { tables: true, streaming: true });
    expect(growing('```te')).toEqual([]);
    for (const end of ['', '\n`', '\n``']) {
      expect(growing('```\nHi' + end)).toEqual([{ type: 'codeblock', value: 'Hi', text: true, open: true }]);
    }
    expect(growing('```\nHi\n```')).toEqual([{ type: 'codeblock', value: 'Hi' }]);
    expect(parseMarkdown('```\nHi', { tables: true })).toEqual([{ type: 'codeblock', value: 'Hi' }]);
    expect(growing('> ```text\n> Hi\n\nNext')).toMatchObject([
      { children: [{ type: 'codeblock', value: 'Hi', lang: 'text', text: true }] }, { type: 'paragraph' },
    ]);
  });
});

describe('parseInline', () => {
  it('parses inline code and does not look for markup inside it', () => {
    expect(parseInline('use `a **b** c` now')).toEqual([
      text('use '),
      { type: 'code', value: 'a **b** c' },
      text(' now'),
    ]);
  });

  it('nests inline code inside strong', () => {
    expect(parseInline('**bold and `code`**')).toEqual([
      {
        type: 'strong',
        children: [text('bold and '), { type: 'code', value: 'code' }],
      },
    ]);
  });

  it('parses *** as strong wrapping em', () => {
    expect(parseInline('***both***')).toEqual([
      { type: 'strong', children: [{ type: 'em', children: [text('both')] }] },
    ]);
  });

  // Documented limitation: mixed-width nesting needs CommonMark's delimiter
  // stack. It must degrade to visible asterisks, never to dropped content.
  it('keeps all text when mixed-width emphasis cannot be resolved', () => {
    const flat = JSON.stringify(parseInline('**bold *and italic***'));
    expect(flat).toContain('bold');
    expect(flat).toContain('and italic');
  });

  it('leaves an unmatched marker as literal text', () => {
    expect(parseInline('2 * 3 = 6')).toEqual([text('2 * 3 = 6')]);
    expect(parseInline('**unclosed')).toEqual([text('**unclosed')]);
    expect(parseInline('`unclosed')).toEqual([text('`unclosed')]);
  });

  it('keeps every star beside a space or between two digits', () => {
    for (const src of [
      '0 9 * * 1-5',
      '2 * 3 * 4 = 24',
      'x ** 2 + y ** 2',
      '*.py and *.ts',
      '** not bold **',
      '20* per month\n*without tax',
      '30*20*10 cm',
      '2**10 and 2**20',
      'f(*args, **kwargs) calls g(*args)',
    ]) {
      expect(parseInline(src)).toEqual([text(src)]);
    }
    expect(parseInline('**2*3** and *4*')).toEqual([strong(text('2*3')), text(' and '), em(text('4'))]);
  });

  it('lets the nearest star open, and reads bold words inside italic ones', () => {
    expect(parseInline('*.py and *.ts, *not* the docs')).toEqual([text('*.py and *.ts, '), em(text('not')), text(' the docs')]);
    expect(parseInline('*see **this** now*')).toEqual([em(text('see '), strong(text('this')), text(' now'))]);
    expect(parseInline('**a*** b*')).toEqual([strong(text('a')), text('* b*')]);
  });

  it('pairs code before bold text and before a link', () => {
    expect(parseInline('**`src/**/*.py`** and *`count(*)` is slow*')).toEqual([
      strong(code('src/**/*.py')),
      text(' and '),
      em(code('count(*)'), text(' is slow')),
    ]);
    expect(parseInline('[`a](https://a.b) is **b** and `c`')).toEqual([
      text('['),
      code('a](https://a.b) is **b** and '),
      text('c`'),
    ]);
    expect(parseInline('[`a](https://a.b) **b**')).toEqual([link('https://a.b', '`a'), text(' '), strong(text('b'))]);
  });

  const emphasis: { input: string; expected: InlineNode[] }[] = JSON.parse(
    readFileSync(join(__dirname, '../../../tests/fixtures/chat/emphasis.json'), 'utf8'),
  );
  it.each(emphasis)('handles single underscores in $input', ({ input, expected }) => {
    expect(parseInline(input)).toEqual(expected);
  });

  it('leaves a bracket run that is not a link alone', () => {
    expect(parseInline('[just brackets]')).toEqual([text('[just brackets]')]);
  });
});

describe('parseInline — link scheme allowlist', () => {
  it('keeps http, https and mailto links', () => {
    for (const href of ['https://example.com', 'http://example.com', 'mailto:a@b.co']) {
      expect(parseInline(`[go](${href})`)).toEqual([
        { type: 'link', href, children: [text('go')] },
      ]);
    }
  });

  it('renders a javascript: link as plain text, never as a link node', () => {
    const nodes = parseInline('[click](javascript:alert)');
    expect(nodes).toEqual([text('click'), text(' (javascript:alert)')]);
    expect(nodes.some((n) => n.type === 'link')).toBe(false);
  });

  it('rejects data: and relative hrefs too', () => {
    for (const href of ['data:text/html,<script>', '/local/path', 'file:///etc/passwd']) {
      const nodes = parseInline(`[x](${href})`);
      expect(nodes.some((n) => n.type === 'link')).toBe(false);
    }
  });

  it('drops no label content when the scheme is rejected', () => {
    expect(parseInline('before [**bold label**](javascript:x) after')).toEqual([
      text('before '),
      { type: 'strong', children: [text('bold label')] },
      text(' (javascript:x) after'),
    ]);
  });

  it('rejects a scheme hidden behind leading whitespace', () => {
    expect(parseInline('[x](  javascript:alert)').some((n) => n.type === 'link')).toBe(false);
  });
});

describe('parseInline — addresses', () => {
  it('links a bare address, without the signs behind it', () => {
    for (const end of ['.', ',', ')', ']', '}', '>', ').', '"', '!', '?!', ':', '…', ' x', '\nx']) {
      expect(parseInline(`see https://a.b/c?d=1${end}`)).toEqual([text('see '), link('https://a.b/c?d=1'), text(end)]);
    }
    for (const whole of ['https://a.b/c/', 'https://a.b/?q=', 'https://a.b/c++', 'https://a.b/c_']) {
      expect(parseInline(whole)).toEqual([link(whole)]);
    }
    for (const src of ['https://', 'https://...', 'HTTP://A.B', 'ftp://a.b', 'mailto:a@b.co', '`https://a.b`']) {
      expect(parseInline(src).some((n) => n.type === 'link')).toBe(false);
    }
  });

  it('keeps one pair of brackets in an address', () => {
    const href = 'https://en.wikipedia.org/wiki/Foo_(bar)';
    expect(parseInline(`[Foo](${href}) is it`)).toEqual([link(href, 'Foo'), text(' is it')]);
    expect(parseInline(`(see ${href})`)).toEqual([text('(see '), link(href), text(')')]);
  });

  it('shows a picture as a link, and the address when there is no label', () => {
    expect(parseInline('Oh![A cat](https://a.b/c.png)')).toEqual([text('Oh'), link('https://a.b/c.png', 'A cat')]);
    expect(parseInline('![](https://a.b/c.png)')).toEqual([link('https://a.b/c.png')]);
    expect(parseInline('[](https://a.b/c.png)')).toEqual([link('https://a.b/c.png')]);
    expect(parseInline('![](/c.png)')).toEqual([text('(/c.png)')]);
  });

  it('shows the address of a link that is not opened only when it says something new', () => {
    expect(parseInline('[code](nous/api.py)')).toEqual([text('code'), text(' (nous/api.py)')]);
    expect(parseInline('[a.py](a.py)')).toEqual([text('a.py')]);
    expect(parseInline('[`a.py`](a.py)')).toEqual([code('a.py')]);
    expect(parseInline('[empty]()')).toEqual([text('empty')]);
  });

  it('puts no link inside a link', () => {
    expect(parseInline('[**https://a.b**](https://c.d)')).toEqual([
      { type: 'link', href: 'https://c.d', children: [strong(text('https://a.b'))] },
    ]);
  });
});

describe('reading time stays in step with the length of the text', () => {
  const N = 50_000;
  const texts: Record<string, string> = {
    brackets: '['.repeat(N),
    'brackets then close': '['.repeat(N - 1) + ']',
    'open links': '[a '.repeat(N / 3),
    'links without close': '[a](b'.repeat(N / 5),
    'links with open paren': '[a](('.repeat(N / 5),
    'bracket and star': '*['.repeat(N / 2),
    'list marker, spaces, line break': '-' + ' '.repeat(N) + 'x\r',
    'heading marker, spaces, line break': '#' + ' '.repeat(N) + 'x\r',
    stars: '*a **b '.repeat(N / 7),
    'code marks': '`a '.repeat(N / 3),
    'open fence': '```\n' + 'x\n'.repeat(N / 2),
    'stars before a word': '*'.repeat(N - 1) + 'a',
    'bold in open italic': '*a **b** '.repeat(N / 9),
    'stars and code': '[a](b`c) ' + '*a `x` '.repeat(N / 7),
    'marks of quotes': '>'.repeat(N),
    'quoted lines': '> a\n'.repeat(N / 4),
    'spaces in a block': '```\n' + 'a' + ' '.repeat(N - 5),
    'signs in an address': 'https://a' + ']'.repeat(N - 10) + 'b',
  };
  for (const [name, src] of Object.entries(texts)) {
    it(`reads 50,000 characters of ${name} within the time limit`, () => {
      const start = performance.now();
      parseMarkdown(src.slice(0, N), { tables: true, streaming: true });
      parseMarkdown(src.slice(0, N));
      expect(performance.now() - start).toBeLessThan(500);
    });
  }

  it('links text and addresses of any length, as the app does', () => {
    const href = `https://x/${'b'.repeat(5_000)}`;
    expect(parseInline(`[${'a'.repeat(1_000)}](${href})`)).toEqual([link(href, 'a'.repeat(1_000))]);
    // Twice as many parts as fit into the arguments of one call.
    expect(parseInline(`[${'`a`b'.repeat(130_000)}](x)`).length).toBe(260_001);
  });

  it('reads a list item and a heading that follow odd spaces as before', () => {
    expect(parseMarkdown('-  \u2028 x')).toEqual([
      { type: 'list', ordered: false, items: [[text('x')]] },
    ]);
    expect(parseMarkdown('#   a')).toEqual([{ type: 'heading', level: 1, children: [text('a')] }]);
  });
});

describe('spokenText', () => {
  const cases = JSON.parse(readFileSync(join(__dirname, '../../../tests/fixtures/chat/spoken.json'), 'utf8')) as
    { name: string; parts: Part[]; spoken: string[] }[];
  it.each(cases)('$name', ({ parts, spoken }) => expect(spokenText(parts)).toEqual(spoken));

  it('says Link for a name that is the address in short, and keeps any other name', () => {
    const said = (text: string) => spokenText([{ type: 'text', text }]);
    expect(said('[example.com/a](https://example.com/a) and [www.example.com](https://example.com/b)')).toEqual(['Link and Link']);
    expect(said('[**Opening** times](https://example.com/a)')).toEqual(['Opening times']);
  });

  it('announces again after words, and one card after another only once', () => {
    const code = '```sh\nls\n```';
    expect(spokenText([{ type: 'text', text: `${code}\n\n${code}\n\nThen\n\n${code}` }, { type: 'surface' }, { type: 'file' }, { type: 'card' }]))
      .toEqual(['Code on screen.', 'Then', 'Code on screen.', 'Card on screen.']);
  });
});

describe('replyText', () => {
  it('preserves reading order and tabs, plain words, drafts and web links', () => {
    const words = replyText([
      { type: 'text', text: '# First\n\n> Use [this](https://example.org) **today**.' },
      { type: 'web_media', kind: 'picture', title: 'Route', url: 'https://example.org/map' },
      { type: 'text', text: '| Stop | Time |\n| --- | --- |\n| *Park* | 10:00 |' },
      { type: 'text', text: '```text\nKeep **these** marks.\n```' },
      { type: 'web_media', kind: 'video', title: 'Walk', url: 'https://example.org/walk.webm' },
    ]);
    expect(words).toBe('First\n\nUse this (https://example.org) today.\n\nRoute\nhttps://example.org/map\n\nStop\tTime\nPark\t10:00\n\nKeep **these** marks.\n\nWalk\nhttps://example.org/walk.webm');
  });

  it('skips empty text, cards, charts, attachments and unknown parts', () => {
    const skipped = ['file', 'image', 'video', 'card', 'surface', 'chart', 'other'].map(type => ({ type, text: 'skip', title: 'skip' }));
    expect(replyText([...skipped, { type: 'text', text: '   ' }])).toBe('');
    expect(replyText([{ type: 'text', text: 'A' }, ...skipped, { type: 'text', text: 'B' }])).toBe('A\n\nB');
  });
});
