"""F130. Exercise the real shell and page responses with synthetic data on loopback."""

import json
import os
import select
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from nous.a2ui.page_frame import (
    embedded_json,
    page_document,
    page_headers,
    script_hash,
    shell_document,
    shell_headers,
    supports_page,
)


@pytest.mark.parametrize(
    ("ua", "supported"),
    [
        ("Mozilla/5.0 Chrome/156.0.0.0 Safari/537.36", True),
        ("Mozilla/5.0 Chrome/155.0.0.0 Safari/537.36", False),
        ("Mozilla/5.0 Chrome/160.0.0.0 Safari/537.36 Edg/160.0", True),
        ("Mozilla/5.0 (Linux; Android 15; wv) Version/4.0 Chrome/156.0 Mobile Safari/537.36", True),
        ("Mozilla/5.0 Firefox/156.0", False),
        ("Mozilla/5.0 Version/26.0 Safari/605.1.15", False),
        ("Mozilla/5.0 (iPhone) CriOS/156.0 Mobile/15E148 Safari/604.1", False),
        ("Chromium/156.0", True),
        ("Unknown/160", False),
        ("", False),
        (None, False),
    ],
)
def test_supports_page(ua, supported):
    assert supports_page(ua) is supported


def test_page_response():
    html = "<title>Offline</title><script>let tag = '<link>';</script>"
    assert page_document(html) == "<!doctype html>" + html
    digest = script_hash("let tag = '<link>';")
    headers = page_headers([digest])
    assert headers["Connection-Allowlist"] == "()"
    policy = headers["Content-Security-Policy"]
    assert "sandbox allow-scripts;" in policy
    assert f"script-src {digest} 'wasm-unsafe-eval';" in policy
    assert "trusted-types" not in policy


@pytest.fixture(scope="module", params=["chromium"] + (["chrome"] if os.getenv("NOUS_TEST_CHROME") else []))
def engine(request):
    return request.param


@pytest.fixture(scope="module", params=["headless", "window"])
def browser(request, engine):
    required = os.getenv("NOUS_REQUIRE_PAGE_BROWSERS") == "1" or engine == "chrome"
    if required:
        import playwright.sync_api as playwright
    else:
        playwright = pytest.importorskip("playwright.sync_api")
    headed = request.param == "window"
    with playwright.sync_playwright() as p:
        binary = os.environ["NOUS_TEST_CHROME"] if engine == "chrome" else p.chromium.executable_path
        if not required and not Path(binary).is_file():
            pytest.skip("Chromium is not installed")
        with p.chromium.launch_persistent_context(
            "",
            executable_path=binary,
            headless=not headed,
            ignore_default_args=["--disable-background-networking"],  # exercise preconnect
        ) as context:
            print(engine, context.browser.version, request.param)
            yield context, headed


HTML = {"Content-Type": "text/html; charset=utf-8"}


@pytest.fixture(scope="module")
def site():
    pages = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in pages:
                self.send_error(404)
                return
            headers, body = pages[self.path]
            self.send_response(200)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield pages, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def tab(browser):
    page = browser[0].new_page()
    try:
        yield page
    finally:
        page.close()


def show(tab, site, script, *, markup="", module="", setup="", protected=True):
    pages, origin = site
    url = origin + "/page"
    html = f"<body>{markup}<script>{script}</script>"
    hashes = [script_hash(script)]
    if module:
        html += f'<script type="module">{module}</script>'
        hashes.append(script_hash(module))
    # Controls omit both policies and the frame sandbox so navigation and forms can run.
    pages["/page"] = (page_headers(hashes) if protected else HTML, page_document(html))
    pages["/shell"] = (
        (shell_headers(url), shell_document(url)) if protected else (HTML, '<iframe src="/page"></iframe>')
    )
    pages["/"] = (HTML, f"<script>onmessage=e=>window.got=e.data;{setup}</script><iframe src=/shell></iframe>")
    tab.goto(origin, wait_until="domcontentloaded")
    return tab.wait_for_function("window.got", timeout=12_000).json_value()


ORDINARY = """
const WASM = document.getElementById('wasm').textContent;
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
    JSON.parse(document.getElementById('data').textContent).note === 'a literal <\\/script> is data');
  await part('module script', async () => {
    if (document.readyState !== 'complete') await new Promise(yes => addEventListener('load', yes, {once: true}));
    return window.fromModule === 7;
  });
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


def test_an_ordinary_page_works(tab, site):
    data = embedded_json({"note": "a literal </script> is data"})
    markup = (
        f'<div id="box"></div><script type="application/json" id="data">{data}</script>'
        f'<script type="application/wasm+base64" id="wasm">{WASM}</script>'
    )
    got = show(tab, site, ORDINARY, markup=markup, module="window.fromModule = 7;")
    assert len(got) == 11 and set(got.values()) == {"ok"}, got


FEATURES = {
    "fetch": "fetch(url)",
    "XMLHttpRequest": "const x = new XMLHttpRequest(); x.open('GET',url); x.send()",
    "beacon": "navigator.sendBeacon(url,'test')",
    "web socket": "window.ws = new WebSocket(url.replace('http:', 'ws:'))",
    "event stream": "window.events = new EventSource(url)",
    "image": "add('img',{src:url})",
    "style sheet": "add('link',{rel:'stylesheet',href:url})",
    "font": "new FontFace('example','url('+url+')').load()",
    "video": "add('video',{preload:'auto',src:url}).load()",
    "script address": "add('script',{src:url})",
    "form": "add('form',{action:url}).submit()",
    "link": "add('a',{href:url}).click()",
    "changing the address": "location.href = url",
    "preconnect": "add('link',{rel:'preconnect',href:url})",
    "prefetch": "add('link',{rel:'prefetch',href:url})",
    "WebRTC": """
        window.peer = new RTCPeerConnection({iceServers:[{urls:'stun:'+new URL(url).host}]});
        peer.createDataChannel('example');
        peer.createOffer().then(offer=>peer.setLocalDescription(offer));
    """,
    "worker fetch": """
        const code = 'onmessage=e=>fetch(e.data)';
        window.worker = new Worker(URL.createObjectURL(new Blob([code])));
        worker.postMessage(url);
    """,
}


@pytest.mark.parametrize("feature", FEATURES)
def test_offline(tab, site, feature):
    # A fresh listening socket records even a TCP handshake with no HTTP request. STUN uses UDP.
    udp = feature == "WebRTC"
    for protected in (False, True):
        with socket.socket(type=socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            if not udp:
                listener.listen()
            script = f"""
                const url = 'http://127.0.0.1:{listener.getsockname()[1]}/test';
                const add = (tag,props) => document.body.appendChild(Object.assign(document.createElement(tag),props));
                top.postMessage('started','*');
                {FEATURES[feature]}
            """
            assert show(tab, site, script, protected=protected) == "started"
            ready, _, _ = select.select([listener], [], [], 3)
            if protected:
                assert not ready, f"{feature} reached the listener with the page headers"
            else:
                assert ready, f"{feature} control did not connect"


@pytest.mark.parametrize("worker", [True, False], ids=["worker", "page"])
def test_bounded_work(tab, site, browser, worker):
    """Measure the host's clock, not Playwright's. Bound both CPU and committed memory even on shared CI."""
    _, headed = browser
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
    done = show(
        tab,
        site,
        f"setTimeout(() => {{ {run} }}, 300);",
        setup="""let last = performance.now(), longest = 0;
                  setInterval(() => {
                    const now = performance.now(); longest = Math.max(longest, now - last); last = now;
                  }, 50);""",
    )
    assert done["sample"] == 42 and 4900 <= done["elapsed"] < 10000, done
    gap = tab.evaluate("Math.max(longest, performance.now() - last)")
    print(f"{'window' if headed else 'headless'} {'worker' if worker else 'page'} companion gap {gap:.0f}ms")
    if headed:
        assert gap < 3000
