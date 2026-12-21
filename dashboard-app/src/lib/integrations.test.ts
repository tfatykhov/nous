import { describe, it, expect, vi, afterEach } from 'vitest';
import {
  CHANGED_TEXT, FORBIDDEN_TEXT, TOOL_FILTER_FROM, TOOL_SHOW, ceilingLines, createPayload, filterTools, headersBody,
  headersProblem, isConflict, isNoKey, keyLine, listGate, nameProblem, prettySchema, problemText, refreshLineText,
  refreshLines, serverPath, serverStatus, isHttp, shortName, signInHosts, signInHref, signInText, startSignIn, toolChange,
  toolCountText, toolStatus, toolStatusText, urlProblem, capText,
  type McpAuth, type McpServer, type McpTool,
} from './integrations';

const err = (status: number | undefined, body?: unknown, message = `HTTP ${status}`) =>
  Object.assign(new Error(message), { status, body });

const tool = (over: Partial<McpTool> = {}): McpTool => ({
  tool: 'ask_question', name: 'mcp__deepwiki__ask_question', permission: 'deny', registered: false,
  skip_reason: 'its permission is deny', blocked_by_ceiling: false, description: 'Ask.', schema: '{}', ...over,
});

const server = (over: Partial<McpServer> = {}): McpServer => ({
  name: 'deepwiki', url: 'https://mcp.deepwiki.com/mcp', enabled: true, background: false, background_in_effect: false,
  background_blocked_by_ceiling: false, images: false, call_timeout_seconds: 30, team_artifact_max_bytes: 0, file_operations: [], file_operations_revision: 'rev', file_operation_status: [], connected: false, blocked_by_ceiling: false,
  skip_reason: null, tools: [], auth: auth(), ...over,
});

const auth = (over: Partial<McpAuth> = {}): McpAuth => ({
  kind: 'none', header_names: [], updated_at: null, status: 'ok', reason: null, ...over,
});

describe('the name rule (config.SERVER_NAME and no "__")', () => {
  it.each(['a', 'deepwiki', '0x', 'my-server_2', 'a'.repeat(24), 'a_b-c'])('accepts %s', (name) => {
    expect(nameProblem(name)).toBeNull();
  });
  it.each(['', 'Deepwiki', '-a', '_a', 'a'.repeat(25), 'a__b', 'a b', 'a.b', 'é'])('refuses %j', (name) => {
    expect(nameProblem(name)).not.toBeNull();
  });
  it('says the rule in words', () => {
    expect(nameProblem('A')).toBe('A name is 1 to 24 lower-case letters, digits, - and _, starting with a letter or digit, with no __.');
    expect(nameProblem('')).toBe('Enter a name.');
  });
});

describe('the address rule (config.url_problem)', () => {
  it.each(['https://mcp.deepwiki.com/mcp', 'https://h:8443/x', 'https://[::1]/', 'http://192.168.1.127:8000/mcp', 'http://mcp.deepwiki.com/mcp'])('accepts %s', (url) => {
    expect(urlProblem(url)).toBeNull();
  });
  it.each([
    ['', "Enter the server's address."],
    ['mcp.deepwiki.com', 'This is not a valid address.'],
    ['https://h:99999/', 'This is not a valid address.'],
    ['ftp://h/', 'Only https and http addresses are accepted.'],
    ['ws://192.168.1.127:8000/mcp', 'Only https and http addresses are accepted.'],
    ['http://user:pw@192.168.1.127/', 'The address may not carry a user name or password.'],
    ['http://192.168.1.127/?key=1', 'The address may not carry a query string or fragment.'],
    ['https://user:pw@h/', 'The address may not carry a user name or password.'],
    ['https://user@h/', 'The address may not carry a user name or password.'],
    ['https://h/?key=1', 'The address may not carry a query string or fragment.'],
    ['https://h/#x', 'The address may not carry a query string or fragment.'],
  ])('refuses %j', (url, why) => {
    expect(urlProblem(url)).toBe(why);
  });
  it('knows an http address from every other one', () => {
    expect(['http://192.168.1.127:8000/mcp', 'HTTP://h/'].map(isHttp)).toEqual([true, true]);
    expect(['https://h/', 'ftp://h/', 'httpx://h/', 'h', ''].map(isHttp)).toEqual([false, false, false, false, false]);
  });
});

describe('the list states', () => {
  it('403 is the proxy state; 404 (routes not mounted) and 503 (no secret, no client) are "not available"', () => {
    expect(listGate(err(403))).toBe('forbidden');
    expect(listGate(err(404))).toBe('unavailable');
    expect(listGate(err(503, { error: 'the MCP client routes are not configured' }))).toBe('unavailable');
  });
  it('a 500, a network failure and no error are not a state: the error pattern or the list shows', () => {
    expect(listGate(err(500))).toBeNull();
    expect(listGate(new TypeError('Failed to fetch'))).toBeNull();
    expect(listGate(null)).toBeNull();
  });
});

describe('a refused request in words', () => {
  it("shows the route's own message as a sentence", () => {
    expect(problemText(err(400, { error: 'name: a server name is 1 to 24 of a-z' }))).toBe('Name: a server name is 1 to 24 of a-z.');
    expect(problemText(err(502, { error: "could not list the server's tools: ConnectError" })))
      .toBe("Could not list the server's tools: ConnectError.");
    expect(problemText(err(500, { error: 'the change was stored, but applying it failed: see the log' })))
      .toBe('The change was stored, but applying it failed: see the log.');
    expect(problemText(err(503, { error: 'the change was stored, but no MCP client is running to apply it' })))
      .toBe('The change was stored, but no MCP client is running to apply it.');
  });
  it('403 asks for the protected address, 415 says JSON; a missing body or a network failure has a fixed sentence', () => {
    expect(problemText(err(403, { error: 'forbidden' }))).toBe(FORBIDDEN_TEXT);
    expect(problemText(err(415, { error: 'Content-Type must be application/json' }))).toBe('The request was not sent as JSON, so it was refused.');
    expect(problemText(err(503))).toBe('MCP servers are not available here.');
    expect(problemText(err(404))).toBe('Not found: the MCP client may be switched off.');
    expect(problemText(err(500, 'not json'))).toBe('The request failed (HTTP 500).');
    expect(problemText(err(undefined, undefined, 'Failed to fetch'))).toBe('No answer from Nous (Failed to fetch).');
    expect(problemText(err(200))).toBe('The answer could not be read: it is not JSON (HTTP 200).');
  });
  it('409 is a conflict', () => {
    expect(isConflict(err(409, { error: 'changed', definitions_sha256: 'b'.repeat(64) }))).toBe(true);
    expect(isConflict(err(400))).toBe(false);
    expect(CHANGED_TEXT).toMatch(/^The server's tools changed since you checked it\./);
  });
  it('a 409 with no new hash is the missing key file, not a changed listing', () => {
    const noKey = err(409, { error: 'no key file is configured on the host (NOUS_MCP_CLIENT_KEY_FILE)' });
    expect(isConflict(noKey)).toBe(false);
    expect(isNoKey(noKey)).toBe(true);
    expect(isNoKey(err(409, { error: 'changed', definitions_sha256: 'b'.repeat(64) }))).toBe(false);
    expect(isNoKey(err(400))).toBe(false);
    expect(problemText(noKey)).toBe('No key file is configured on the host (NOUS_MCP_CLIENT_KEY_FILE).');
  });
});

describe('status words', () => {
  // The reasons are manager.plan's own texts; the words come from the fields, never from matching them.
  it('a registered tool is in use', () => {
    expect(toolStatusText(tool({ permission: 'allow', registered: true, skip_reason: null }))).toBe('in use');
  });
  it('a tool the owner did not allow is not allowed, whatever skipped it first (a stored "ask" too)', () => {
    expect(toolStatusText(tool())).toBe('not allowed');
    expect(toolStatusText(tool({ skip_reason: 'the server is disabled' }))).toBe('not allowed');
    expect(toolStatusText(tool({ permission: 'ask', skip_reason: 'its permission is ask, which is not offered yet' }))).toBe('not allowed');
  });
  it('a tool not allowed that could not be offered anyway (no schema) says why', () => {
    const broken = tool({ name: null, description: null, schema: null, skip_reason: 'the input schema is not an object' });
    expect(toolStatusText(broken)).toBe('not allowed: the input schema is not an object');
  });
  it('an allowed tool that does not register is skipped, with the reason', () => {
    for (const reason of ['the server is disabled', "it is not in its server's pin (NOUS_MCP_CLIENT_PINNED_SERVERS)",
      'a tool of that name is already registered', 'over the 60-tool cap', 'it is not pinned (NOUS_MCP_CLIENT_PINNED_SERVERS)']) {
      expect(toolStatusText(tool({ permission: 'allow', skip_reason: reason }))).toBe(`skipped: ${reason}`);
    }
    expect(toolStatus(tool({ permission: 'allow', skip_reason: null })).detail).toBe('it is not registered');
    // A switched-off server's tools: the server's "disabled" is said in the screen's words (from the field, not the text).
    expect(toolStatusText(tool({ permission: 'allow', skip_reason: 'the server is disabled' }), false)).toBe('skipped: the server is switched off');
    expect(toolStatusText(tool({ permission: 'allow', registered: false, skip_reason: 'the server is disabled' }), true))
      .toBe('skipped: the server is disabled');
    expect(toolStatus(tool({ permission: 'allow', skip_reason: 'x' })).tone).toBe('warn');
  });
  it('a server is switched off, connected or connects on first use (the owner read "not connected yet" as a fault)', () => {
    expect(serverStatus(server({ enabled: false, connected: true })).word).toBe('switched off');
    expect(serverStatus(server({ connected: true })).word).toBe('connected');
    expect(serverStatus(server()).word).toBe('connects on first use');
  });
  it('a key that cannot be read here, or that the server refused, is said before the connection, in words', () => {
    const unreadable = serverStatus(server({ connected: true, auth: auth({ kind: 'headers', status: 'unavailable', reason: 'no key file' }) }));
    expect(unreadable).toEqual({ word: 'key cannot be read on this host', detail: 'no key file', tone: 'warn' });
    const refused = serverStatus(server({ connected: true, auth: auth({ kind: 'headers', status: 'credentials_refused' }) }));
    expect(refused).toEqual({ word: 'the server refused the key', detail: null, tone: 'warn' });
    const forbidden = serverStatus(server({
      auth: auth({ kind: 'headers', status: 'credentials_refused', reason: 'the server answered 403 (forbidden)' }),
    }));
    expect(forbidden).toEqual({ word: 'the server refused the key', detail: 'the server answered 403 (forbidden)', tone: 'warn' });
    expect(serverStatus(server({ auth: auth({ status: 'credentials_refused' }) })).word).toBe('the server asks for a key');
    expect(serverStatus(server({ enabled: false, auth: auth({ status: 'unavailable', reason: 'x' }) })).word).toBe('switched off');
  });
  it('the host limits in effect, in words, and none when neither is set', () => {
    expect(ceilingLines({ pinned_servers: false, background_servers: false })).toEqual([]);
    expect(ceilingLines({ pinned_servers: true, background_servers: true })).toEqual([
      'Only the servers and tools pinned on the host (NOUS_MCP_CLIENT_PINNED_SERVERS) can be used, whatever is allowed here.',
      'Background work can use only the servers listed on the host (NOUS_MCP_CLIENT_BACKGROUND_SERVERS).',
    ]);
  });
});

describe('the add request', () => {
  const probe = {
    tools: [
      { tool: 'ask_question', name: 'mcp__deepwiki__ask_question', description: 'Ask.', schema: '{}', skip_reason: null },
      { tool: 'read_wiki', name: 'mcp__deepwiki__read_wiki', description: 'Read.', schema: '{}', skip_reason: null },
      { tool: 'bad', name: null, description: null, schema: null, skip_reason: 'the schema is not an object' },
    ],
    definitions_sha256: 'a'.repeat(64),
  };
  it('names every probed tool by its own name, allowed only when ticked, with the probe\'s hash', () => {
    const allowed = new Map([['read_wiki', true], ['ask_question', false]]);
    expect(createPayload('deepwiki', 'https://mcp.deepwiki.com/mcp', probe, allowed)).toEqual({
      name: 'deepwiki',
      url: 'https://mcp.deepwiki.com/mcp',
      tools: { ask_question: 'deny', read_wiki: 'allow', bad: 'deny' },
      expected_definitions_sha256: 'a'.repeat(64),
    });
  });
  it('nothing ticked is nothing allowed', () => {
    expect(Object.values(createPayload('d', 'https://h/', probe, new Map()).tools)).toEqual(['deny', 'deny', 'deny']);
  });

  // Review B1: a tool named like a member of Object.prototype was read from the prototype (truthy) and sent as allow.
  const HOSTILE = ['constructor', 'toString', 'valueOf', 'hasOwnProperty', '__proto__', 'plain'];
  const hostile = {
    tools: HOSTILE.map((tool) => ({ tool, name: `mcp__x__${tool}`, description: 'd', schema: '{}', skip_reason: null })),
    definitions_sha256: 'a'.repeat(64),
  };
  it('a tool named like a prototype member is not allowed unless ticked, and every name is an own key of the body', () => {
    const body = JSON.stringify(createPayload('x', 'https://h/', hostile, new Map()).tools);
    expect(body).toBe('{"constructor":"deny","toString":"deny","valueOf":"deny","hasOwnProperty":"deny","__proto__":"deny","plain":"deny"}');
  });
  it('only true ticks a tool, and a ticked __proto__ is sent as a key, not set as a prototype', () => {
    const allowed = new Map<string, boolean>([['__proto__', true], ['constructor', true], ['plain', 'yes' as unknown as boolean]]);
    const tools = createPayload('x', 'https://h/', hostile, allowed).tools;
    expect(Object.getPrototypeOf(tools)).toBe(Object.prototype);
    expect(JSON.stringify(tools)).toBe('{"constructor":"allow","toString":"deny","valueOf":"deny","hasOwnProperty":"deny","__proto__":"allow","plain":"deny"}');
  });
  it('a tool change names the tool as an own key, whatever its name', () => {
    expect(JSON.stringify(toolChange('__proto__', true))).toBe('{"tools":{"__proto__":"allow"}}');
    expect(JSON.stringify(toolChange('constructor', false))).toBe('{"tools":{"constructor":"deny"}}');
    expect(toolChange('read_wiki', true)).toEqual({ tools: { read_wiki: 'allow' } });
  });
});

describe('a server\'s route', () => {
  it('encodes the name as one path segment; a valid name passes unchanged', () => {
    expect(serverPath('my_srv-1')).toBe('/integrations/mcp/servers/my_srv-1');
    expect(serverPath('a/b?c#d %')).toBe('/integrations/mcp/servers/a%2Fb%3Fc%23d%20%25');
    expect(serverPath('..')).toBe('/integrations/mcp/servers/..'); // the name rule refuses it; the path builder is not the guard
  });
});

describe('what a refresh changed', () => {
  it('names the new, removed and redefined tools apart from the words; a redefined one keeps its permission', () => {
    const lines = refreshLines({ added: ['a', 'b'], removed: ['c'], changed: ['d'] });
    expect(lines).toEqual([
      { lead: 'New, not allowed until you allow them:', tools: ['a', 'b'], tail: '' },
      { lead: 'No longer listed by the server, now not allowed:', tools: ['c'], tail: '' },
      { lead: 'Definition changed, permission kept:', tools: ['d'], tail: 'Read them again below.' },
    ]);
    expect(lines.map(refreshLineText)).toEqual([
      'New, not allowed until you allow them: a, b.',
      'No longer listed by the server, now not allowed: c.',
      'Definition changed, permission kept: d. Read them again below.',
    ]);
  });
  it('says when nothing changed', () => {
    expect(refreshLines({ added: [], removed: [], changed: [] }).map(refreshLineText)).toEqual(['No change: the server lists the same tools.']);
  });
});

describe("a server's tools in the list", () => {
  const allowed = tool({ tool: 'read_wiki', permission: 'allow', registered: true, skip_reason: null, description: 'Reads the WIKI pages.' });
  const denied = tool({ tool: 'ask_question', description: 'Ask a question.' });
  const asked = tool({ tool: 'search', permission: 'ask', description: null }); // a stored "ask" is not allowed
  const all = [allowed, denied, asked];

  it('says how many are allowed, of how many', () => {
    expect(toolCountText([])).toBe('no tools');
    expect(toolCountText([denied, asked])).toBe('0 of 2 allowed');
    expect(toolCountText(all)).toBe('1 of 3 allowed');
    expect(toolCountText([allowed, { ...allowed, tool: 'other' }])).toBe('2 of 2 allowed');
  });

  it('says what the cap does from the fields, only when it skips a tool', () => {
    const inUse = tool({ permission: 'allow', registered: true, skip_reason: null, skip_kind: null });
    const over = tool({ permission: 'allow', registered: false, skip_reason: 'over the 3-tool cap', skip_kind: 'cap' });
    expect(capText([inUse, inUse, inUse, over, over, denied], 3)).toBe('3 in use, 2 skipped: over the 3-tool cap');
    expect(capText([inUse, denied], 3)).toBeNull();
    expect(capText([inUse, over], undefined)).toBeNull(); // an older listing without the cap
    // From the kind, never the text: a reason that only reads like the cap is not counted.
    expect(capText([tool({ permission: 'allow', skip_reason: 'over the 3-tool cap', skip_kind: 'collision' })], 3)).toBeNull();
  });

  it('shows all, the allowed or the not allowed; an unknown choice shows all', () => {
    expect(filterTools(all, 'all', '')).toEqual(all);
    expect(filterTools(all, 'allowed', '')).toEqual([allowed]);
    expect(filterTools(all, 'denied', '')).toEqual([denied, asked]);
    expect(filterTools(all, 'something else', '')).toEqual(all);
    expect(filterTools(all, '', '')).toEqual(all);
    expect(filterTools([], 'allowed', 'x')).toEqual([]);
  });

  it("finds the query in a tool's own name or its description, without case or the spaces around it", () => {
    expect(filterTools(all, 'all', 'read')).toEqual([allowed]); // its name
    expect(filterTools(all, 'all', 'a question')).toEqual([denied]); // its description
    expect(filterTools(all, 'all', 'wiki pages')).toEqual([allowed]); // a description in another case
    expect(filterTools(all, 'all', '  SEARCH ')).toEqual([asked]); // a null description is no match, the name still is
    expect(filterTools(all, 'all', 'null')).toEqual([]); // a missing description is not the text "null"
    expect(filterTools(all, 'all', '   ')).toEqual(all); // only spaces: no query
    expect(filterTools(all, 'all', 'mcp__deepwiki')).toEqual([]); // the offered name is not searched
  });

  it('applies the choice and the query together', () => {
    expect(filterTools(all, 'allowed', 'a')).toEqual([allowed]);
    expect(filterTools(all, 'denied', 'a')).toEqual([denied, asked]);
    expect(filterTools(all, 'denied', 'wiki')).toEqual([]);
  });

  it('the choices, in order, and the size from which a server gets the search and the filter', () => {
    expect(TOOL_SHOW).toEqual([
      { value: 'all', label: 'All' },
      { value: 'allowed', label: 'Allowed' },
      { value: 'denied', label: 'Not allowed' },
    ]);
    expect(TOOL_FILTER_FROM).toBe(9);
  });
});

describe('text helpers', () => {
  it('cuts a very long raw name at 80 characters', () => {
    expect(shortName('read_wiki')).toBe('read_wiki');
    expect(shortName('x'.repeat(80))).toBe('x'.repeat(80));
    expect(shortName('x'.repeat(200))).toBe(`${'x'.repeat(79)}…`);
  });
  it('indents a schema, and shows a non-JSON one as given', () => {
    expect(prettySchema('{"type":"object"}')).toBe('{\n  "type": "object"\n}');
    expect(prettySchema('not json')).toBe('not json');
  });
});

// F112 PR 2c: the rules the server holds for a key's headers (config.validate_headers), checked before sending.
describe('a stored key', () => {
  const VALUE = 'Bearer test-key-0000000000000000';
  const row = (name: string, value: string) => ({ name, value });

  it('accepts the usual shapes', () => {
    expect(headersProblem([row('Authorization', VALUE)])).toBeNull();
    expect(headersProblem([row('X-API-Key', 'test-key-1111'), row("x!#$%&'*+.^_`|~-y", 'ab cd ef gh')])).toBeNull();
    // Punctuation anywhere, as much as a long base64 key holds, once the value has 8 letters or digits.
    expect(headersProblem([row('X-Key', `${'-'.repeat(4088)}abcd1234`), row('Authorization', `Bearer ${'+/='.repeat(1000)}abcd1234`)])).toBeNull();
  });
  it.each([
    [[], 'Give 1 to 8 headers.'],
    [Array.from({ length: 9 }, (_, i) => row(`X-H${i}`, 'v')), 'Give 1 to 8 headers.'],
    [[row('', 'v')], 'Header 1: a name is 1 to 64 letters'],
    [[row('Bad Name', 'v')], 'Header 1: a name is 1 to 64 letters'],
    [[row('X-Ok', 'test-key-aaaa'), row('x'.repeat(65), 'v')], 'Header 2: a name is 1 to 64 letters'],
    [[row('Host', 'v')], 'Header 1: Nous sets this header itself'],
    [[row('X-Nous-Proxy-Secret', 'v')], 'Header 1: Nous sets this header itself'],
    ...['Content-Encoding', 'expect', 'TRAILER', 'Keep-Alive', 'Proxy-Connection', 'Origin', 'User-Agent'].map(
      (name) => [[row(name, 'test-key-cccc')], 'Header 1: Nous sets this header itself'] as [{ name: string; value: string }[], string],
    ),
    [[row('X-Key', 'test-key-aaaa'), row('x-key', 'test-key-bbbb')], 'Header 2: this name is used twice'],
    [[row('X-Key', '')], 'Header 1: enter its value.'],
    [[row('X-Key', 'abc1234')], 'Header 1: a value is 8 to 4096 characters'], // it could never be withheld
    [[row('X-Key', 'v'.repeat(4097))], 'Header 1: a value is at most 4096 printable ASCII characters'],
    [[row('X-Key', 'test\nkey')], 'Header 1: a value is at most 4096 printable ASCII characters'],
    [[row('X-Key', 'test-"key"')], 'Header 1: a value is at most 4096 printable ASCII characters'],
    [[row('X-Key', 'test\\key')], 'Header 1: a value is at most 4096 printable ASCII characters'],
    [[row('X-Key', ' test-key')], 'Header 1: a value may not start or end with a space.'],
    [[row('X-Key', '-_.~+/=!-_.~+/=!')], 'Header 1: a value needs at least 8 letters or digits.'],
    [[row('X-Key', '--ab--cd--ef--g--')], 'Header 1: a value needs at least 8 letters or digits.'], // 7 in all
  ] as [{ name: string; value: string }[], string][])('refuses %j, naming the header by its place, never the value', (rows, why) => {
    const problem = headersProblem(rows) ?? '';
    expect(problem.startsWith(why), problem).toBe(true);
    for (const r of rows) if (r.value.length > 2) expect(problem).not.toContain(r.value.trim());
  });
  it('the body names every header as an own key, whatever it is called', () => {
    const body = headersBody([row('__proto__', 'test-key-2222'), row('constructor', 'test-key-3333')]);
    expect(Object.getPrototypeOf(body)).toBe(Object.prototype);
    expect(JSON.stringify(body)).toBe('{"__proto__":"test-key-2222","constructor":"test-key-3333"}');
  });
  it('the add request names headers only when some were typed', () => {
    const probe = { tools: [], definitions_sha256: 'a'.repeat(64) };
    expect('headers' in createPayload('x', 'https://h/', probe, new Map())).toBe(false);
    expect(createPayload('x', 'https://h/', probe, new Map(), { Authorization: VALUE }).headers).toEqual({ Authorization: VALUE });
  });
  it("the card's line names the headers, never a value", () => {
    expect(keyLine(auth({ kind: 'headers', header_names: ['Authorization', 'X-API-Key'] }))).toBe('Key set: Authorization, X-API-Key');
    expect(keyLine(auth())).toBe('No key stored.');
  });
});

describe('OAuth sign-in (F112 PR 2d)', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('the sign-in address is a link only when it is an https address', () => {
    expect(signInHref('https://auth.example.com/authorize?client_id=c&state=s')).toBe('https://auth.example.com/authorize?client_id=c&state=s');
    for (const url of ['http://auth.example.com/authorize', 'data:text/plain,hello', 'not an address', '']) {
      expect(signInHref(url)).toBeNull();
    }
  });

  it('says where the owner signs in and where the tokens come from, and warns when the two differ', () => {
    expect(signInHosts({ authorization_host: 'auth.example.com', token_host: 'auth.example.com' })).toEqual({
      line: 'You will sign in at auth.example.com. Tokens are fetched from auth.example.com.', warning: null,
    });
    expect(signInHosts({ authorization_host: 'auth.example.com', token_host: 'tokens.example.net' }).warning).toBe(
      'The token host is not the sign-in host: continue only if you trust tokens.example.net.',
    );
  });

  it('a finished, failed or expired sign-in in words', () => {
    expect(signInText({ status: 'complete', reason: null, stored: false })).toBe('Signed in.');
    expect(signInText({ status: 'expired', reason: null, stored: false })).toBe('The sign-in expired: sign in again.');
    expect(signInText({ status: 'failed', reason: 'the provider said the request was denied', stored: false })).toBe(
      'The sign-in did not complete: the provider said the request was denied. Sign in again.',
    );
  });

  it('Sign in sends only the advanced fields that were typed, and a secret only with its client id', async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit = {}) => {
      bodies.push(JSON.parse(String(init.body)));
      return new Response('{}', { status: 200 });
    }));
    await startSignIn('alpha', 'https://alpha.example.com/mcp');
    await startSignIn('alpha', 'https://alpha.example.com/mcp', { client_id: '  ', client_secret: 'test-secret-0000', scope: '' });
    await startSignIn('alpha', 'https://alpha.example.com/mcp', { client_id: ' my-app ', client_secret: 'test-secret-0000', scope: ' read ' });
    expect(bodies).toEqual([
      { name: 'alpha', url: 'https://alpha.example.com/mcp' },
      { name: 'alpha', url: 'https://alpha.example.com/mcp' },
      { name: 'alpha', url: 'https://alpha.example.com/mcp', client_id: 'my-app', client_secret: 'test-secret-0000', scope: 'read' },
    ]);
  });

  it('the add request names the finished sign-in, and never with headers', () => {
    const probe = { tools: [{ tool: 't', name: null, description: null, schema: null, skip_reason: null }], definitions_sha256: 'h' };
    expect(createPayload('a', 'https://a.example.com/mcp', probe, new Map(), undefined, 'flow-1').oauth_flow_id).toBe('flow-1');
    const both = createPayload('a', 'https://a.example.com/mcp', probe, new Map(), { 'X-Api-Key': 'test-key-00000000' }, 'flow-1');
    expect(both.oauth_flow_id).toBeUndefined();
  });

  it('a server that needs a new sign-in, or whose sign-in was refused, says so', () => {
    const needs = server({ auth: auth({ kind: 'oauth', status: 'needs_sign_in' }) });
    expect(serverStatus(needs)).toEqual({ word: 'needs sign-in', detail: 'the sign-in could not be renewed', tone: 'warn' });
    expect(keyLine(needs.auth)).toBe('Needs sign-in: sign in again.');
    expect(serverStatus(server({ auth: auth({ kind: 'oauth', status: 'credentials_refused' }) })).word).toBe('the server refused the sign-in');
    expect(keyLine(auth({ kind: 'oauth' }))).toBe('Signed in with OAuth.');
    const held = server({ auth: auth({ kind: 'oauth', status: 'provider_unreachable' }) });
    expect(serverStatus(held)).toEqual({ word: 'sign-in provider unreachable', detail: 'Nous tries again within a minute', tone: 'warn' });
    expect(keyLine(held.auth)).toBe('Signed in with OAuth.'); // the sign-in still stands
  });

  it('where the card offers Sign in, a server with no credential is said to be not signed in', () => {
    expect(keyLine(auth(), true)).toBe('No key stored and not signed in.');
    expect(keyLine(auth(), false)).toBe('No key stored.');
    expect(keyLine(auth({ kind: 'oauth' }), true)).toBe('Signed in with OAuth.');
    expect(keyLine(auth({ kind: 'oauth', status: 'needs_sign_in' }), true)).toBe('Needs sign-in: sign in again.');
    expect(keyLine(auth({ kind: 'headers', header_names: ['Authorization'] }), true)).toBe('Key set: Authorization');
  });
});
