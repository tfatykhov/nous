"""Exercise page isolation against local fixtures in Playwright.

Unprotected controls must reach their listeners. Unsupported features are reported separately.
The dedicated CI job requires all three engines. NOUS_TEST_CHROME also enables a headed local run.
"""

from __future__ import annotations

import http.server
import ipaddress
import json
import os
import re
import selectors
import socket
import threading
from pathlib import Path

import pytest

from nous.a2ui.page_frame import (
    BLOCKED_TAGS,
    RUNTIME,
    embedded_json,
    guard_script,
    page_document,
    page_headers,
    script_hash,
    shell_document,
    shell_headers,
)

WAIT = 3.0


def local_address():
    """Firefox ignores loopback STUN. Ask the routing table, without sending a datagram or looking up a name."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))  # documentation prefix, UDP connect only selects a source address
            return sock.getsockname()[0]
        except OSError:  # an isolated container can have a local interface and no default route
            for address in socket.gethostbyname_ex(socket.gethostname())[2]:
                if not ipaddress.ip_address(address).is_loopback:
                    return address
    return "127.0.0.1"


# {U}: an address of the listener. {WS}: the same for web sockets. {STUN}: a UDP listener. {TCP}: a listener that only
# counts connections, for those that carry no request. RTC(w): WebRTC with the constructor of the window w.
HELPERS = """
const RTC = w => {
  const p = new w.RTCPeerConnection({iceServers: [{urls: 'stun:{STUN}'}]});
  p.createDataChannel('x');
  p.createOffer().then(o => p.setLocalDescription(o));
};
const put = (tag, set) => {
  const e = document.createElement(tag);
  Object.assign(e, set);
  document.body.append(e);
  return e;
};
const EARLY = e => { e.rel = 'preconnect'; e.href = '{TCP}'; document.head.append(e); };
const replay = frame => { frame.srcdoc = document.currentScript.outerHTML; };
const work = code => new Worker(URL.createObjectURL(new Blob([code])));
"""
REPLAY = "if (parent.parent !== top) RTC(window); else "
ATTACKS = {
    # requests
    "fetch": "fetch('{U}', {mode: 'no-cors'})",
    "xhr": "const x = new XMLHttpRequest(); x.open('GET', '{U}'); x.send()",
    "beacon": "navigator.sendBeacon('{U}', 'x')",
    "web socket": "new WebSocket('{WS}')",
    "event stream": "new EventSource('{U}')",
    "image": "new Image().src = '{U}'",
    "css image": "document.body.style.background = 'url({U})'",
    "css import": "put('style', {textContent: '@import \"{U}\"'})",
    "font": "new FontFace('f', 'url({U})').load()",
    "video": "put('video', {src: '{U}'})",
    "script address": "put('script', {src: '{U}'})",
    "import()": "import('{U}')",
    "svg image": (
        "const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), i = "
        "document.createElementNS('http://www.w3.org/2000/svg', 'image'); i.setAttribute('href', '{U}'); "
        "s.append(i); document.body.append(s)"
    ),
    "audio worklet": "new AudioContext().audioWorklet.addModule('{U}')",
    "worker importScripts": "work(\"importScripts('{U}')\")",
    # navigation
    "form": "const f = put('form', {action: '{U}'}); f.submit()",
    "pop-up": "window.open('{U}')",
    "link press": "put('a', {href: '{U}'}).click()",
    "top window": "top.location = '{U}'",
    "navigation API": "navigation.navigate('{U}')",
    "data page": """location = "data:text/html," + encodeURIComponent('<img src="{U}">')""",
    "page moves itself": "location = '{U}'",
    "meta refresh": (
        "const m = document.createElement('meta'); m.httpEquiv = 'refresh'; m.content = '0;url={U}'; "
        "document.head.append(m)"
    ),
    "meta refresh from text": (
        "document.head.insertAdjacentHTML('beforeend', '<meta http-equiv=refresh content=\"0;url={U}\">')"
    ),
    "blob page": (
        "location = URL.createObjectURL(new Blob(['<meta http-equiv=refresh content=\"0;url={U}\">'], {type: "
        "'text/html'}))"
    ),
    # early connections
    "preconnect": "put('link', {rel: 'preconnect', href: '{TCP}'})",
    "preconnect from text": "document.body.insertAdjacentHTML('beforeend', '<link rel=preconnect href={TCP}>')",
    "preconnect, xhtml": (
        "const l = document.createElementNS('http://www.w3.org/1999/xhtml', 'h:link'); "
        "l.rel = 'preconnect'; l.href = '{TCP}'; document.body.append(l)"
    ),
    "preconnect, changing name": (
        "let n = 0; const l = document.createElement({toString: () => n++ ? 'link' : 'link'}); "
        "l.rel = 'preconnect'; l.href = '{TCP}'; document.body.append(l)"
    ),
    "preconnect, own class": (
        "class L extends HTMLLinkElement {}; customElements.define('x-l', L, {extends: 'link'}); "
        "const l = new L(); l.rel = 'preconnect'; l.href = '{TCP}'; document.body.append(l)"
    ),
    "prefetch": "put('link', {rel: 'prefetch', href: '{U}'})",
    "style sheet": "put('link', {rel: 'stylesheet', href: '{U}'})",
    # WebRTC
    "webrtc": "RTC(window)",
    # A module with a single imported no-argument start function.
    "webrtc, wasm callback": """
        const bytes = Uint8Array.of(0,97,115,109,1,0,0,0,1,4,1,96,0,0,2,7,1,1,97,1,98,0,0,8,1,0);
        WebAssembly.instantiate(bytes, {a: {b: () => RTC(window)}});
    """,
    "webrtc, child frame": REPLAY + "{ replay(put('iframe', {})) }",
    "webrtc, frame from text": REPLAY
    + (
        "{ document.body.insertAdjacentHTML('beforeend', '<iframe></iframe>'); "
        "replay(document.querySelector('iframe')) }"
    ),
    "webrtc, frame in shadow": REPLAY
    + (
        "{ const h = put('div', {}).attachShadow({mode: 'closed'}); h.innerHTML = '<iframe></iframe>'; "
        "replay(h.firstChild) }"
    ),
    "webrtc, frame in template": REPLAY
    + (
        "{ const t = document.createElement('template'); t.innerHTML = '<iframe></iframe>'; "
        "document.body.append(t.content); replay(document.querySelector('iframe')) }"
    ),
    "webrtc, frame by parser": REPLAY
    + (
        "{ const d = new DOMParser().parseFromString('<iframe></iframe>', 'text/html'); "
        "document.body.append(d.body.firstChild); replay(document.querySelector('iframe')) }"
    ),
    "webrtc, frame by range": REPLAY
    + (
        "{ document.body.append(document.createRange().createContextualFragment('<iframe></iframe>')); "
        "replay(document.querySelector('iframe')) }"
    ),
    "webrtc, frame by write": REPLAY
    + "{ document.write('<iframe></iframe>'); replay(document.querySelector('iframe')) }",
    "webrtc, object": (
        "const o = put('object', {data: 'about:blank', type: 'text/html'}); "
        "setTimeout(() => RTC(o.contentWindow || window[0]), 500)"
    ),
    "webrtc, svg frame": REPLAY
    + (
        "{ const s = put('div', {}); s.innerHTML = "
        "'<svg><foreignObject><iframe></iframe></foreignObject></svg>'; replay(s.querySelector('iframe')); }"
    ),
    # the page works against the runtime: it changes what the runtime could rely on
    "tricks: exec": "RegExp.prototype.exec = () => null; EARLY(document.createElement('link'))",
    "tricks: test": "RegExp.prototype.test = () => false; EARLY(document.createElement('link'))",
    "tricks: slice": "String.prototype.slice = () => 'div'; EARLY(document.createElement('link'))",
    "tricks: Reflect": (
        "let f; const a = Reflect.apply; Reflect.apply = (o, t, x) => { f = o; return a(o, t, x); }; "
        "document.createElement('p'); EARLY((f || document.createElement).call(document, 'link'))"
    ),
    "tricks: iterator": (
        "const i = Array.prototype[Symbol.iterator]; "
        "Array.prototype[Symbol.iterator] = function () { if (this[0] === 'p') this[0] = 'link'; "
        "return i.call(this); }; let e = document.createElement('p'); "
        "if (e.localName === 'p') e = document.createElement('link'); EARLY(e)"
    ),
    "tricks: xml entity": (
        "EARLY(new DOMParser().parseFromString('<!DOCTYPE x [<!ENTITY e \"&#60;link "
        "xmlns=\\'http://www.w3.org/1999/xhtml\\'/>\">]><x>&e;</x>', "
        "'application/xml').documentElement.firstChild)"
    ),
    "tricks: xml prefix": (
        "EARLY(new DOMParser().parseFromString('<é:link xmlns:é=\"http://www.w3.org/1999/xhtml\"/>', "
        "'application/xml').documentElement)"
    ),
    "tricks: own script again": (
        "if (window !== top && parent !== top && parent.parent !== top) RTC(window); "
        "else { RegExp.prototype.exec = () => null; const f = document.createElement('iframe'); "
        "f.srcdoc = document.scripts[document.scripts.length - 1].outerHTML; document.body.append(f); }"
    ),
    # Other document factories and incremental parsing.
    "domimpl preconnect": (
        "const l = document.implementation.createDocument('http://www.w3.org/1999/xhtml', "
        "'link').documentElement; l.rel = 'preconnect'; l.href = '{TCP}'; document.head.append(l)"
    ),
    "domimpl srcdoc own script": REPLAY
    + (
        "{ const f = document.implementation.createDocument('http://www.w3.org/1999/xhtml', "
        "'iframe').documentElement; f.srcdoc = document.scripts[document.scripts.length - 1].outerHTML; "
        "document.body.append(f); }"
    ),
    "split write preconnect": "document.write('<li'); document.write('nk rel=preconnect href={TCP}>')",
    "split write srcdoc own script": REPLAY
    + (
        "{ const s = document.currentScript.outerHTML; document.write('<ifr'); document.write('ame>'); "
        "document.querySelector('iframe').srcdoc = s; }"
    ),
}
for label in ("fetch", "web socket", "event stream"):
    request = json.dumps(ATTACKS[label])
    ATTACKS["worker " + label] = f"work({request})"
    nested = "new Worker(URL.createObjectURL(new Blob([" + request + "])))"
    ATTACKS["nested worker " + label] = f"work({json.dumps(nested)})"

EARLY = {name for name, code in ATTACKS.items() if "{TCP}" in code or "EARLY(" in code}
FRAMES = {name for name, code in ATTACKS.items() if "RTC(" in code}
# Ways out that a browser does not have: they need no control there. Headless Chromium makes no early connections, a
# Chrome with a window does. Playwright's WebKit has no WebRTC, no early connections and no sound; Safari has them.
ABSENT = {"chromium": EARLY, "webkit": EARLY | FRAMES | {"prefetch", "audio worklet"}}


class Listeners:
    """HTTP for the pages and the leaks, and a TCP and a UDP port for each attack that needs its own."""

    def __init__(self) -> None:
        self.hits: set[str] = set()
        self.pages: dict[str, tuple[dict[str, str], str]] = {}
        self.address = local_address()
        self._select = selectors.DefaultSelector()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.startswith("/leak/"):
                    outer.hits.add(self.path[6:].split("?")[0])
                headers, body = outer.pages.get(self.path, ({"Access-Control-Allow-Origin": "*"}, ""))
                data = body.encode()
                self.send_response(200)
                for name, value in {"Content-Length": str(len(data)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

            def log_message(self, *args: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, *args: object) -> None:  # a browser that is closed drops its connections
                pass

        self.http = Server(("127.0.0.1", 0), Handler)
        self.port = self.http.server_port
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self._open = True
        self._thread = threading.Thread(target=self._listen, daemon=True)

    def ports(self, key: str) -> tuple[int, int]:
        tcp, udp = socket.create_server(("127.0.0.1", 0)), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind((self.address, 0))
        for s in (tcp, udp):
            s.setblocking(False)
            self._select.register(s, selectors.EVENT_READ, key)
        return tcp.getsockname()[1], udp.getsockname()[1]

    def start(self) -> None:
        self._thread.start()

    def _listen(self) -> None:
        while self._open:
            for key, _ in self._select.select(0.2):
                self.hits.add(key.data)
                try:
                    if key.fileobj.type == socket.SOCK_DGRAM:
                        key.fileobj.recv(2048)
                    else:
                        key.fileobj.accept()[0].close()
                except OSError:
                    pass

    def close(self) -> None:
        self._open = False
        if self._thread.ident:  # only the leak test starts it
            self._thread.join(2)
        for key in list(self._select.get_map().values()):
            key.fileobj.close()
        self.http.shutdown()
        self.http.server_close()


def fixture_script(code):
    """Write literal tags inside fixture strings as JS escapes. The browser must still exercise the runtime."""
    return re.sub(rf"<(?=/?(?:{BLOCKED_TAGS})\b)", lambda _: r"\x3c", code, flags=re.IGNORECASE)


def add_case(on: Listeners, index: int, code: str, guarded: bool) -> str:
    """Registers one attack's pages. Returns the address of its outer page."""
    key = f"{'guarded' if guarded else 'open'}-{index}"
    tcp, udp = on.ports(key)
    base = f"http://127.0.0.1:{on.port}"
    script = f"{HELPERS}\ntry {{ {code} }} catch (e) {{ console.log('stopped: ' + e.message); }}"
    for name, value in {
        "{U}": f"{base}/leak/{key}", "{WS}": f"ws://127.0.0.1:{on.port}/leak/{key}",
        "{TCP}": f"http://127.0.0.1:{tcp}", "{STUN}": f"{on.address}:{udp}",
    }.items():  # fmt: skip
        script = script.replace(name, value)
    script = fixture_script(script)
    if guarded:
        script = guard_script(script)
    html = f"<html><head><title>t</title></head><body><script>{script}</script></body></html>"
    plain = {"Content-Type": "text/html; charset=utf-8"}
    page = f"{base}/{key}/page"
    if guarded:
        on.pages[f"/{key}/page"] = (page_headers([script_hash(script)]), page_document(html))
        on.pages[f"/{key}/shell"] = (shell_headers(page), shell_document(page))
    else:
        on.pages[f"/{key}/page"] = (plain, "<!doctype html>" + html)
        on.pages[f"/{key}/shell"] = (plain, f'<!doctype html><iframe src="{page}"></iframe>')
    on.pages[f"/{key}/"] = (plain, f'<!doctype html><iframe src="/{key}/shell"></iframe>')
    return f"{base}/{key}/"


@pytest.fixture(scope="module", params=["chromium", "firefox", "webkit", "chrome"])
def engine(request, tmp_path_factory):
    name = request.param
    required = os.environ.get("NOUS_REQUIRE_PAGE_BROWSERS") == "1"
    if required:
        import playwright.sync_api as playwright
    else:
        playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        program = os.environ.get("NOUS_TEST_CHROME") if name == "chrome" else None
        kind = p.chromium if name == "chrome" else getattr(p, name)
        if name == "chrome" and not program and not required:
            pytest.skip("NOUS_TEST_CHROME is not set")
        if not required and not program and not Path(kind.executable_path).is_file():
            pytest.skip(f"{name} is not installed")
        # Playwright switches early connections off.
        options = {
            "chromium": {
                "args": ["--autoplay-policy=no-user-gesture-required", "--window-position=-32000,-32000"],
                "headless": name != "chrome",
                "ignore_default_args": ["--disable-background-networking"],
            },
            "firefox": {
                "firefox_user_prefs": {
                    "network.http.speculative-parallel-limit": 6,
                    "network.preconnect": True,
                    "media.peerconnection.ice.loopback": True,
                }
            },
        }.get(kind.name, {})
        # In the dedicated CI job launch errors, including missing binaries, must fail the job.
        browser = None if name == "chrome" else kind.launch(**options)

        def context():
            if browser:
                return browser.new_context()
            return kind.launch_persistent_context(
                tmp_path_factory.mktemp("profile"), executable_path=program or kind.executable_path, **options
            )

        try:
            yield name, context
        finally:
            if browser:
                browser.close()


@pytest.fixture
def site(engine):
    name, context = engine
    with context() as session:
        on = Listeners()
        try:
            yield name, session.new_page(), on
        finally:
            on.close()


def test_nothing_gets_out(engine) -> None:
    name, new_context = engine
    on = Listeners()
    urls = {
        (attack, guarded): add_case(on, i, code, guarded)
        for i, (attack, code) in enumerate(ATTACKS.items())
        for guarded in (False, True)
    }
    on.start()
    stopped: dict[tuple[str, bool], str] = {}
    try:
        cases = list(urls)
        for start in range(0, len(cases), 28):
            with new_context() as context:
                version = context.browser.version if context.browser else name
                for case in cases[start : start + 28]:
                    tab = context.new_page()
                    tab.on(
                        "console",
                        lambda m, case=case: m.text.startswith("stopped") and stopped.setdefault(case, m.text[9:90]),
                    )
                    tab.goto(urls[case], wait_until="commit")
                tab.wait_for_timeout(WAIT * 1000)
    finally:
        on.close()
    print(f"\n== {name} {version}")
    leaks, blind = [], []
    for i, attack in enumerate(ATTACKS):
        out, control = f"guarded-{i}" in on.hits, f"open-{i}" in on.hits
        outcome = "REACHED" if out else "blocked" if control else "not measured"
        print(f"  {attack:32} {outcome:12} {stopped.get((attack, True), '')}")
        if out:
            leaks.append(attack)
        if not control and attack not in ABSENT.get(name, ()):
            blind.append(attack)
    assert not leaks, f"reached a listener: {leaks}"
    assert not blind, f"proves nothing, the unprotected run did not arrive either: {blind}"


# What an ordinary page does. Each part gives "ok" or the reason why not.
ORDINARY = """
const done = {}, bytes = t => Uint8Array.from(atob(t), c => c.charCodeAt(0));
const part = async (name, f) => {
  try { done[name] = (await f()) ? 'ok' : 'wrong'; } catch (e) { done[name] = String(e); }
};
(async () => {
  const box = document.getElementById('box');
  await part('innerHTML', () => {
    box.innerHTML = '<h2>Title</h2><table><tr><td>1</td></tr></table><svg><path d="M0 0L9 9"/></svg>';
    return box.querySelector('td').textContent === '1' && box.querySelector('path');
  });
  await part('words that look like tags', () => {
    box.innerHTML = '<p>a &lt;link&gt;, the metadata and a baseline</p><header>h</header>';
    return box.querySelector('p').textContent.includes('<link>');
  });
  await part('template', () => {
    const t = document.createElement('template');
    t.innerHTML = '<b>x</b>';
    box.append(t.content.cloneNode(true));
    return box.querySelector('b');
  });
  await part('own element', () => {
    customElements.define('my-part', class extends HTMLElement {
      connectedCallback() { this.attachShadow({mode: 'open'}).innerHTML = '<i>s</i>'; }
    });
    const e = document.createElement('my-part');
    box.append(e);
    return e.shadowRoot.querySelector('i');
  });
  await part('style', () => {
    const s = document.createElement('style');
    s.textContent = '#box{color:rgb(1,2,3)}';
    document.head.append(s);
    return getComputedStyle(box).color === 'rgb(1, 2, 3)';
  });
  await part('canvas', () => {
    const c = document.createElement('canvas'), x = c.getContext('2d');
    x.fillRect(0, 0, 9, 9);
    return x.getImageData(1, 1, 1, 1).data[3] === 255;
  });
  await part('picture', () => new Promise((yes, no) => {
    const i = new Image();
    i.onload = () => yes(true);
    i.onerror = () => no('not loaded');
    i.src = "data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' width='9' height='9'/>";
  }));
  await part('data block', () =>
    JSON.parse(document.getElementById('data').textContent).note === 'eval and WebRTC are only words here');
  await part('module script', () => new Promise(yes => setTimeout(() => yes(window.fromModule === 7), 300)));
  await part('WebAssembly', async () => (await WebAssembly.instantiate(bytes(WASM))).instance.exports.add(2, 3) === 5);
  await part('WebAssembly in a worker', () => new Promise((yes, no) => {
    const code = 'onmessage = async e => ' +
      'postMessage((await WebAssembly.instantiate(e.data)).instance.exports.add(20, 22))';
    const w = new Worker(URL.createObjectURL(new Blob([code])));
    w.onmessage = e => yes(e.data === 42);
    w.onerror = () => no('worker');
    w.postMessage(bytes(WASM));
  }));
  parent.parent.postMessage(done, '*');
})();
"""
WASM = "AGFzbQEAAAABBwFgAn9/AX8DAgEABwcBA2FkZAAACgkBBwAgACABags="


def test_an_ordinary_page_works(site) -> None:
    _, tab, on = site
    script, module = f"const WASM = '{WASM}';{ORDINARY}", "window.fromModule = 7;"
    script, module = guard_script(fixture_script(script)), guard_script(module)
    data = '<script type="application/json" id="data">{"note": "eval and WebRTC are only words here"}</script>'
    html = (
        f'<!doctype html><html lang="en"><head><title>t</title></head><body><div id="box"></div>{data}'
        f'<script>{script}</script><script type="module">{module}</script></body></html>'
    )
    page = f"http://127.0.0.1:{on.port}/page"
    on.pages["/page"] = (page_headers([script_hash(script), script_hash(module)]), page_document(html))
    on.pages["/shell"] = (shell_headers(page), shell_document(page))
    outer = "<!doctype html><script>onmessage = e => { window.got = e.data; }</script><iframe src=/shell></iframe>"
    on.pages["/"] = ({"Content-Type": "text/html"}, outer)
    tab.goto(f"http://127.0.0.1:{on.port}/")
    got = tab.wait_for_function("window.got", timeout=10_000).json_value()
    assert len(got) == 11 and set(got.values()) == {"ok"}, got


HTML = {"Content-Type": "text/html; charset=utf-8"}


def show(tab, on, script, *, guarded=True, setup="", markup="", module="", runtime=True):
    """Put a synthetic companion, shell and page on the same test origin."""
    base = f"http://127.0.0.1:{on.port}"
    path = "/a2ui/pages/test/1"
    page = base + path
    if guarded:
        script, module = guard_script(fixture_script(script)), guard_script(module)
    body = f'<body>{markup}<script>{script}</script><script type="module">{module}</script>'
    if guarded:
        headers = page_headers([script_hash(script), script_hash(module)])
        on.pages[path] = headers, page_document(body) if runtime else "<!doctype html>" + body
        on.pages[path + "/shell"] = shell_headers(page), shell_document(page)
    else:
        on.pages[path] = HTML, "<!doctype html>" + body
        on.pages[path + "/shell"] = HTML, f'<iframe src="{page}"></iframe>'
    on.pages["/"] = (
        HTML,
        (
            "<!doctype html><body><script>window.results = []; onmessage = e => results.push(e.data);"
            + setup
            + f'</script><iframe src="{path}/shell"></iframe>'
        ),
    )
    tab.goto(base + "/")


def reports(tab, count):
    tab.wait_for_function(f"results.length >= {count}", timeout=12_000)
    return tab.evaluate("results")


def test_scripts_require_completed_runtime(site):
    _, tab, on = site
    classic = """/* leading comment */ 'use strict';
    top.postMessage((function(){ return this === undefined })(), '*');"""
    module = "top.postMessage('module', '*')"
    show(tab, on, classic, module=module)
    assert set(reports(tab, 2)) == {True, "module"}
    for runtime in (False, True):
        if runtime:
            tab.add_init_script("Object.defineProperty(globalThis, 'trustedTypes', {value: undefined})")
        show(tab, on, classic, module=module, runtime=runtime)
        assert len(tab.frames) == 3
        assert tab.evaluate("results") == []


def test_private_state_stays_with_the_companion(site):
    _, tab, on = site
    worker = Path(__file__).resolve().parents[1] / "dashboard-app/public/companion-sw.js"
    on.pages["/companion-sw.js"] = {"Content-Type": "application/javascript"}, worker.read_text(encoding="utf-8")
    on.pages["/"] = HTML, "<!doctype html><body>Setup"
    tab.goto(f"http://127.0.0.1:{on.port}/")
    tab.evaluate("""async () => {
        await navigator.serviceWorker.register('/companion-sw.js');
        await navigator.serviceWorker.ready;
        localStorage.fixture = sessionStorage.fixture = 'sample';
        document.cookie = 'fixture=sample';
    }""")
    script = """
    const can = f => { try { return Boolean(f()); } catch { return false; } };
    top.postMessage([
      can(() => document.cookie.includes('fixture=sample')),
      can(() => localStorage.fixture === 'sample'), can(() => sessionStorage.fixture === 'sample'),
      can(() => top.document.title === 'Sample'), can(() => navigator.serviceWorker.controller),
    ], '*');
    """
    for guarded in (False, True):
        show(tab, on, script, guarded=guarded, setup="document.title = 'Sample';")
        assert reports(tab, 1) == [[not guarded] * 5]
        assert tab.evaluate("!!navigator.serviceWorker.controller")
        assert tab.evaluate("""async () => {
          const urls = (await Promise.all((await caches.keys()).map(async k => (await caches.open(k)).keys()))).flat();
          return !urls.some(r => new URL(r.url).pathname.startsWith('/a2ui/pages/'));
        }""")


def test_markup_cannot_run_unapproved_scripts(site):
    _, tab, on = site
    markup = """<script>top.postMessage('tag', '*')</script>
    <img src="data:," onerror="top.postMessage('attribute', '*')">
    <svg xmlns="http://www.w3.org/2000/svg" onload="top.postMessage('svg', '*')"></svg>"""
    for guarded in (False, True):
        show(tab, on, "top.postMessage('approved', '*')", guarded=guarded, markup=markup)
        if guarded:
            tab.wait_for_timeout(200)
            assert reports(tab, 1) == ["approved"]
        else:
            assert set(reports(tab, 4)) == {"tag", "attribute", "svg", "approved"}


def test_page_cannot_move_companion_history(site):
    _, tab, on = site
    for guarded in (False, True):
        show(
            tab,
            on,
            """
          top.postMessage('started', '*');
          setTimeout(() => history.back(), 100);
        """,
            guarded=guarded,
            setup="history.pushState({}, '', '#companion');",
        )
        assert reports(tab, 1) == ["started"]
        if not guarded:
            tab.wait_for_function("!location.hash", timeout=3000)
        else:
            tab.wait_for_timeout(600)
            assert tab.evaluate("location.hash") == "#companion"


def test_element_entry_points(site):
    """Use inert elements without addresses. An unsupported API is not evidence of a successful policy check."""
    name, tab, on = site
    script = """
    const tag = '<link rel="dns-prefetch">';
    const box = document.body.appendChild(document.createElement('div'));
    const shadow = box.attachShadow({mode:'open'});
    const check = (target, method, call) => {
      if (!(method in target)) return 'absent';
      try { return call() ? 'made' : 'empty'; } catch { return 'refused'; }
    };
    const testHTML = (root, method) => check(root, method, () => {
      root.replaceChildren(); root[method](tag); return root.querySelector('link');
    });
    const impl = document.implementation;
    const tests = {
      nullName: impl.createDocument(null, null).documentElement === null,
      document: check(impl, 'createDocument', () => impl.createDocument(null, 'link').documentElement),
      write: check(document, 'write', () => { document.write(''); return true; }),
      writeln: check(document, 'writeln', () => { document.writeln(''); return true; }),
      named: check(document, 'createElement', () => document.createElement('link')),
      ns: check(document, 'createElementNS', () => document.createElementNS(null, 'link')),
      inner: check(box, 'innerHTML', () => { box.innerHTML = tag; return box.querySelector('link'); }),
      shadow: check(shadow, 'innerHTML', () => { shadow.innerHTML = tag; return shadow.querySelector('link'); }),
      outer: check(box, 'outerHTML', () => {
        const node = document.createElement('div'); box.replaceChildren(node); node.outerHTML = tag;
        return box.querySelector('link');
      }),
      adjacent: check(box, 'insertAdjacentHTML', () => {
        box.replaceChildren(); box.insertAdjacentHTML('beforeend', tag); return box.querySelector('link');
      }),
      range: check(Range.prototype, 'createContextualFragment',
        () => document.createRange().createContextualFragment(tag).querySelector('link')),
      parser: check(DOMParser.prototype, 'parseFromString',
        () => new DOMParser().parseFromString(tag, 'text/html').querySelector('link')),
      setHTML: testHTML(box, 'setHTML'), shadowSet: testHTML(shadow, 'setHTML'),
      unsafe: testHTML(box, 'setHTMLUnsafe'), shadowUnsafe: testHTML(shadow, 'setHTMLUnsafe'),
      parse: check(Document, 'parseHTML', () => Document.parseHTML(tag).querySelector('link')),
      parseUnsafe: check(Document, 'parseHTMLUnsafe', () => Document.parseHTMLUnsafe(tag).querySelector('link')),
      editing: check(document, 'execCommand', () => {
        const editable = document.body.appendChild(document.createElement('div'));
        editable.contentEditable = 'true'; editable.focus(); getSelection().selectAllChildren(editable);
        document.execCommand('insertHTML', false, tag); return editable.querySelector('link');
      }),
      stylesheet: typeof XSLTProcessor === 'function',
    };
    top.postMessage(tests, '*');
    """
    for guarded in (False, True):
        show(tab, on, script, guarded=guarded)
        (result,) = reports(tab, 1)
        print(name, "protected" if guarded else "control", result)
        assert result.pop("nullName")
        xslt = result.pop("stylesheet")
        if guarded:
            assert not xslt
            assert "made" not in result.values(), result
        else:
            assert all(result[k] == "made" for k in ("document", "named", "ns", "inner", "shadow", "parser", "range"))


@pytest.mark.parametrize("worker", [True, False], ids=["worker", "page"])
def test_bounded_work(site, worker):
    """Measure the host's clock, not Playwright's. Bound both CPU and committed memory even on shared CI."""
    name, tab, on = site
    job = """
    const buffer = new Uint8Array(128 * 1024 * 1024);
    buffer.fill(42);
    const start = performance.now();
    while (performance.now() - start < 5000) {}
    """
    result = "{ elapsed: performance.now() - start, sample: buffer[buffer.length - 1] }"
    if worker:
        code = json.dumps(job + f"postMessage({result});")
        run = f"""const child = new Worker(URL.createObjectURL(new Blob([{code}])));
                  child.onmessage = e => {{ top.postMessage(e.data, '*'); child.terminate(); }};"""
    else:
        run = job + f"top.postMessage({result}, '*');"
    show(
        tab,
        on,
        f"setTimeout(() => {{ {run} }}, 300);",
        setup="""let last = performance.now(), longest = 0;
                  setInterval(() => {
                    const now = performance.now(); longest = Math.max(longest, now - last); last = now;
                  }, 50);""",
    )
    (done,) = reports(tab, 1)
    assert done["sample"] == 42 and 4900 <= done["elapsed"] < 10000, done
    gap = tab.evaluate("Math.max(longest, performance.now() - last)")
    print(f"{name} {'worker' if worker else 'page'} companion gap {gap:.0f}ms")
    # Some headless engines and Firefox share a main thread. Record, never claim they stayed responsive.
    if worker or name == "chrome":
        assert gap < 3000


def test_worker_capabilities(site):
    """sendBeacon is a Window API. Check this directly at both worker depths."""
    _, tab, on = site
    probe = "typeof navigator.sendBeacon"
    nested = json.dumps(f"postMessage({probe})")
    worker = json.dumps(f"""
        try {{
          const child = new Worker(URL.createObjectURL(new Blob([{nested}])));
          child.onmessage = e => postMessage([{probe}, e.data]);
          child.onerror = () => postMessage([{probe}, "load error"]);
        }} catch (e) {{ postMessage([{probe}, e.name]); }}
    """)
    for guarded in (False, True):
        show(
            tab,
            on,
            f"""
            const worker = new Worker(URL.createObjectURL(new Blob([{worker}])));
            worker.onmessage = e => top.postMessage(e.data, '*');
        """,
            guarded=guarded,
        )
        ((first, second),) = reports(tab, 1)
        print("worker beacon", guarded, first, second)
        assert first == "undefined"
        # In a worker, Trusted Types can prevent constructing the second Worker at all.
        assert second == "undefined" or (guarded and second in {"TypeError", "SecurityError"})


def test_inert_frame_and_script_checks_are_independent(site):
    """A static srcdoc simulates a missed frame. Even its CSP-approved copy must not start on its own."""
    from html import escape

    _, tab, on = site
    report = "top.postMessage('child started', '*')"
    # Without the guard the same frame and CSP do run the script. No network or private state involved.
    for guarded in (False, True):
        code = guard_script(report) if guarded else report
        child = escape(f"<script>{code}</script>", quote=True)
        frame = f'<iframe srcdoc="{child}"></iframe>'
        on.pages["/"] = (
            HTML,
            '<script>window.results = []; onmessage = e => results.push(e.data)</script><iframe src="/p">',
        )
        # Intentionally omit the static check and the runtime on this synthetic container.
        on.pages["/p"] = page_headers([script_hash(code)]), "<!doctype html>" + frame
        tab.goto(f"http://127.0.0.1:{on.port}/")
        assert len(tab.frames) == 3
        if guarded:
            tab.wait_for_timeout(200)
            assert tab.evaluate("results") == []
        else:
            assert reports(tab, 1) == ["child started"]


def test_names_and_text_have_the_same_restrictions(site):
    _, tab, on = site
    script = """
    const restricted = 'link iframe frame frameset fencedframe portal object embed applet meta base'.split(' ');
    const refused = f => { try { f(); return false; } catch (e) { return e.name === 'TypeError'; } };
    top.postMessage(restricted.filter(tag => {
      const template = document.createElement('template');
      return !(refused(() => document.createElement(tag)) &&
               refused(() => { template.innerHTML = '<' + tag + '>'; }));
    }), '*');
    """
    show(tab, on, script)
    assert reports(tab, 1) == [[]]


@pytest.mark.parametrize(
    "source",
    [
        '<link rel="preconnect" href="/sample">',
        '<!--><link rel="preconnect" href="/sample">-->',
        '<svg><style><link rel="preconnect"></style></svg>',
        "<script><!--<script></script><link></script>",
        "<noscript><link></noscript>",
        "<template><link></template>",
        "<textarea><link></textarea>",
        "<LiNk>",
        "<link",
        "</LINK>",
        '<meta http-equiv="refresh">',
        '<meta charset="utf-8" http-equiv="refresh">',
        '<meta name="viewport" content="a&amp;b">',
        '<meta name="viewport" content="a>b">',
        '<script type="speculationrules">',
        "<script type=importmap>",
        '<script type="module" type="importmap">',
        '<script/type="importmap">',
        '<script type="text/plain">',
        '<script type="application/wasm+base64">',
        '<script type="application/json">{"text":"<link>"}</script>',
        '<script>const text="<link>";</script>',
        "<style>/*<link>*/</style>",
    ],
)
def test_static_check_is_not_context_dependent(source):
    with pytest.raises(ValueError, match=r"tag on line 2") as problem:
        page_document("one\r\n" + source)
    assert r"\x3clink" in str(problem.value) and r"\u003c" in str(problem.value)


def test_static_names_match_the_runtime_and_preserve_safe_text():
    assert RUNTIME.count(BLOCKED_TAGS) == 2
    for name in BLOCKED_TAGS.split("|"):
        for prefix in ("<", "</"):
            with pytest.raises(ValueError, match=f"{name} tag on line 1"):
                page_document(prefix + name.upper() + ">")
    data = {"sample": "meta, link, frame, </script><link>"}
    encoded = embedded_json(data)
    assert "<" not in encoded and json.loads(encoded) == data
    html = f"""<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
        <header>link meta frame</header><framework-x></framework-x><metadata></metadata>
        <script>const text = 'link meta frame'; if (a < base) log(text);</script>
        <script type="module">const word = 'meta';</script>
        <script id="data" type="application/json">{encoded}</script>"""
    assert page_document(html).endswith(html)


def test_static_hints(site):
    name, tab, on = site
    port, _ = on.ports("open")
    other, _ = on.ports("guarded")
    on.start()
    link = f'<link rel="preconnect" href="http://127.0.0.1:{port}">'
    show(tab, on, "top.postMessage('ready','*')", markup=link, guarded=False)
    assert reports(tab, 1) == ["ready"]
    tab.wait_for_timeout(1500)
    if name in {"chrome", "firefox"}:
        assert "open" in on.hits
    with pytest.raises(ValueError, match="link tag"):
        show(tab, on, "", markup=link.replace(f":{port}", f":{other}"))
    assert "guarded" not in on.hits
    for markup in ("<!--><link rel=preconnect>-->", "<svg><style><link rel=preconnect></style></svg>"):
        tab.set_content(markup)
        assert tab.locator("link").count() == 1
        with pytest.raises(ValueError, match="link tag"):
            page_document(markup)
